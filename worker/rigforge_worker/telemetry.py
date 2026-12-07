"""OpenTelemetry tracing for the worker.

Off unless an OTLP endpoint is configured (OTEL_EXPORTER_OTLP_ENDPOINT or
OTEL_EXPORTER_OTLP_TRACES_ENDPOINT) and OTEL_SDK_DISABLED is not "true". When
it is off no SDK is installed: the OpenTelemetry API hands out non-recording
spans that cost a function call each, and the job's outputs, queue messages
and timings are exactly what they were without tracing.

Each job is one span ("process job") whose parent is the trace context the
api wrote into the stream message (the "traceparent" field), so the worker's
spans join the trace of the request that created the job, across the Redis
Streams boundary. Retries and hand-backs write the context of the worker's
own span into the new message, so a job's every attempt is in the same trace.

Resource attributes and the app.stage values follow docs/conventions.md.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, MutableMapping

from opentelemetry import context as otel_context
from opentelemetry import propagate, trace
from opentelemetry.trace import Span, Status, StatusCode

SCOPE = "rigforge_worker"
STAGE = "app.stage"

# app.stage values used by the worker (docs/conventions.md).
DEQUEUE = "dequeue"
DOWNLOAD = "download"
TRANSCODE = "transcode"
POSE = "pose"
RETARGET = "retarget"
EXPORT = "export"
UPLOAD_OUTPUTS = "upload_outputs"
SETTLE = "settle"  # ack, retry or dead-letter

# Fields of a stream message that are trace context, not job data.
CONTEXT_FIELDS = ("traceparent", "tracestate")

_enabled = False


def enabled() -> bool:
    return _enabled


def wanted() -> bool:
    """Whether the environment asks for tracing."""
    if os.environ.get("OTEL_SDK_DISABLED", "").lower() == "true":
        return False
    return bool(os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"))


def resource_attributes(service: str, version: str) -> dict[str, str]:
    attrs = {
        "service.name": service,
        "service.version": version,
        "deployment.environment": os.environ.get("RIGFORGE_ENVIRONMENT", "development"),
    }
    for key, env in (
        ("k8s.namespace.name", "K8S_NAMESPACE"),
        ("k8s.pod.name", "K8S_POD_NAME"),
        ("k8s.container.name", "K8S_CONTAINER_NAME"),
    ):
        if os.environ.get(env):
            attrs[key] = os.environ[env]
    return attrs


def setup(service: str = "rigforge-worker", version: str | None = None) -> bool:
    """Install the SDK and the OTLP/HTTP exporter if tracing is wanted.
    Returns whether it was installed."""
    global _enabled
    if _enabled or not wanted():
        return _enabled
    # Imported here so that, with tracing off, the SDK is never even loaded.
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    version = version or os.environ.get("RIGFORGE_VERSION", "dev")
    # Resource.create also merges OTEL_RESOURCE_ATTRIBUTES / OTEL_SERVICE_NAME.
    provider = TracerProvider(resource=Resource.create(resource_attributes(service, version)))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    _enabled = True
    return True


def shutdown() -> None:
    """Flush buffered spans (called on SIGTERM and at the end of a CLI run)."""
    provider = trace.get_tracer_provider()
    if hasattr(provider, "shutdown"):
        provider.shutdown()


def tracer() -> trace.Tracer:
    return trace.get_tracer(SCOPE)


def context_from_message(fields: Mapping[str, str]) -> otel_context.Context:
    """The trace context the producer wrote into a stream message."""
    return propagate.extract({k: fields[k] for k in CONTEXT_FIELDS if fields.get(k)})


def inject(fields: MutableMapping[str, str]) -> MutableMapping[str, str]:
    """Add the current trace context to an outgoing message. With tracing
    off nothing is added, so messages keep exactly their job fields."""
    if _enabled:
        propagate.inject(fields)
    return fields


def record_error(span: Span, exc: BaseException) -> None:
    span.record_exception(exc)
    span.set_status(Status(StatusCode.ERROR, f"{type(exc).__name__}: {exc}"[:500]))
