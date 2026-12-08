"""OpenTelemetry tracing, metrics and profiling for the worker, and its
log format.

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

Metrics go to the same OTLP endpoint: a duration histogram per pipeline
stage, a duration histogram and a counter per job outcome, and the process's
CPU time, memory and thread count. The instruments are created against the
global meter provider at import, so with telemetry off they are no-ops.

Profiling (Pyroscope) is separate and off unless PYROSCOPE_SERVER_ADDRESS is
set. With tracing on too, each "process job" span carries the id of the
profile taken while it ran, so Grafana can jump from a span to its flame
graph.

Logs are plain text unless LOG_FORMAT=json, in which case each line is one
JSON object with the trace and span id of the span that was current when it
was written.

Resource attributes, metric labels and the app.stage values follow
docs/conventions.md.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from collections.abc import Iterator, Mapping, MutableMapping
from contextlib import contextmanager

from opentelemetry import context as otel_context
from opentelemetry import metrics, propagate, trace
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

OUTCOME = "rigforge.outcome"

# Histogram buckets in seconds. Stages run from milliseconds (retarget) to
# minutes (pose on a long clip), and a job waits in the queue for anything
# from a millisecond to a visibility timeout.
DURATION_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 40, 80, 160, 320, 640)

_meter = metrics.get_meter(SCOPE)
_stage_duration = _meter.create_histogram(
    "rigforge.job.stage.duration",
    unit="s",
    description="Time spent in one stage of a job (app.stage); dequeue is the time the message waited in the stream",
    explicit_bucket_boundaries_advisory=DURATION_BUCKETS,
)
_job_duration = _meter.create_histogram(
    "rigforge.job.duration",
    unit="s",
    description="Time a worker spent on one delivery of a job, by outcome",
    explicit_bucket_boundaries_advisory=DURATION_BUCKETS,
)
_jobs = _meter.create_counter(
    "rigforge.jobs",
    unit="{job}",
    description="Deliveries processed, by outcome (success, retry, dead_letter, duplicate, dropped)",
)

_enabled = False
_profiling = False
_log_provider = None


def enabled() -> bool:
    return _enabled


def wanted() -> bool:
    """Whether the environment asks for tracing."""
    if os.environ.get("OTEL_SDK_DISABLED", "").lower() == "true":
        return False
    return bool(os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"))


def profiling_wanted() -> bool:
    return bool(os.environ.get("PYROSCOPE_SERVER_ADDRESS"))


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
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    version = version or os.environ.get("RIGFORGE_VERSION", "dev")
    # Resource.create also merges OTEL_RESOURCE_ATTRIBUTES / OTEL_SERVICE_NAME.
    resource = Resource.create(resource_attributes(service, version))
    provider = TracerProvider(resource=resource)
    if _start_profiling(service, version):
        # Tags each local root span with the id of the profile taken while it
        # ran (pyroscope.profile.id), which is what links a span to its flame
        # graph in Grafana.
        from pyroscope.otel import PyroscopeSpanProcessor

        provider.add_span_processor(PyroscopeSpanProcessor())
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    # OTEL_METRIC_EXPORT_INTERVAL (ms) overrides the reader's 60 s default.
    reader = PeriodicExportingMetricReader(OTLPMetricExporter())
    metrics.set_meter_provider(MeterProvider(resource=resource, metric_readers=[reader]))
    _register_process_metrics()
    _start_log_export(resource)
    _enabled = True
    return True


def _start_log_export(resource) -> None:
    """Send every log record to the collector as well as to stdout."""
    from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
    from opentelemetry.logs import set_logger_provider
    from opentelemetry.sdk.logs import LoggerProvider
    from opentelemetry.sdk.logs.export import BatchLogRecordProcessor

    global _log_provider
    _log_provider = LoggerProvider(resource=resource)
    _log_provider.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter()))
    set_logger_provider(_log_provider)
    logging.getLogger().addHandler(OtlpLogHandler(_log_provider))


def setup_profiling(service: str = "rigforge-worker", version: str | None = None) -> bool:
    """Start the Pyroscope profiler on its own, for when tracing is off."""
    return _start_profiling(service, version or os.environ.get("RIGFORGE_VERSION", "dev"))


def _start_profiling(service: str, version: str) -> bool:
    global _profiling
    if _profiling or not profiling_wanted():
        return _profiling
    import pyroscope

    tags = {"service_version": version}
    for key, attr in (("k8s_namespace", "k8s.namespace.name"), ("k8s_pod", "k8s.pod.name")):
        value = resource_attributes(service, version).get(attr)
        if value:
            tags[key] = value
    pyroscope.configure(
        application_name=service,
        server_address=os.environ["PYROSCOPE_SERVER_ADDRESS"],
        sample_rate=100,
        # MediaPipe and ffmpeg's Python callers release the GIL while native
        # code runs; sampling every thread, not just the GIL holder, keeps
        # that time in the profile.
        gil_only=False,
        oncpu=True,
        tags=tags,
    )
    _profiling = True
    return True


def _register_process_metrics() -> None:
    """CPU time, resident memory and thread count of this process. The
    thread count includes native threads (MediaPipe's inference pool), which
    threading.active_count() does not see; it comes from /proc on Linux."""

    def cpu(_options):
        t = os.times()
        yield metrics.Observation(t.user, {"cpu.mode": "user"})
        yield metrics.Observation(t.system, {"cpu.mode": "system"})

    def memory(_options):
        rss = _rss_bytes()
        if rss is not None:
            yield metrics.Observation(rss)

    def threads(_options):
        yield metrics.Observation(_thread_count())

    _meter.create_observable_counter("process.cpu.time", [cpu], unit="s", description="CPU time used by the process")
    _meter.create_observable_up_down_counter(
        "process.memory.usage", [memory], unit="By", description="Resident memory of the process"
    )
    _meter.create_observable_up_down_counter(
        "process.thread.count", [threads], unit="{thread}", description="Threads in the process, native included"
    )


def _rss_bytes() -> int | None:
    try:
        with open("/proc/self/statm") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except OSError:
        return None


def _thread_count() -> int:
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("Threads:"):
                    return int(line.split()[1])
    except OSError:
        pass
    return threading.active_count()


def shutdown() -> None:
    """Flush buffered spans and metrics (called on SIGTERM and at the end of
    a CLI run)."""
    for provider in (trace.get_tracer_provider(), metrics.get_meter_provider(), _log_provider):
        if hasattr(provider, "shutdown"):
            provider.shutdown()
    if _profiling:
        import pyroscope

        pyroscope.shutdown()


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


@contextmanager
def stage(name: str, stage_value: str, attributes: Mapping[str, object] | None = None) -> Iterator[Span]:
    """A span named `name` for one pipeline stage, whose duration also goes
    to the stage histogram (labelled app.stage=`stage_value`), whether the
    stage succeeds or raises."""
    started = time.perf_counter()
    try:
        with tracer().start_as_current_span(name, attributes={STAGE: stage_value, **(attributes or {})}) as span:
            yield span
    finally:
        _stage_duration.record(time.perf_counter() - started, {STAGE: stage_value})


def record_queue_wait(seconds: float) -> None:
    _stage_duration.record(max(seconds, 0.0), {STAGE: DEQUEUE})


def record_job(outcome: str, seconds: float) -> None:
    _jobs.add(1, {OUTCOME: outcome})
    _job_duration.record(seconds, {OUTCOME: outcome})


# ---- logs ----


class JsonFormatter(logging.Formatter):
    """One JSON object per line, in the shape docs/conventions.md describes:
    timestamp, severity_text, body, service.name, logger, and trace_id and
    span_id when a span is current."""

    def __init__(self, service: str):
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, object] = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + f".{int(record.msecs):03d}Z",
            "severity_text": record.levelname,
            "body": record.getMessage(),
            "service.name": self.service,
            "logger": record.name,
        }
        ctx = trace.get_current_span().get_span_context()
        if ctx.is_valid:
            entry["trace_id"] = format(ctx.trace_id, "032x")
            entry["span_id"] = format(ctx.span_id, "016x")
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


class OtlpLogHandler(logging.Handler):
    """Hands Python log records to an OpenTelemetry logger provider. The
    record carries the current context, so the collector (and Loki) get the
    trace and span id of the span the line was logged in."""

    SEVERITY = {"DEBUG": 5, "INFO": 9, "WARNING": 13, "ERROR": 17, "CRITICAL": 21}  # OTel SeverityNumber

    def __init__(self, provider, level: int = logging.INFO):
        super().__init__(level)
        self._logger = provider.get_logger(SCOPE)
        # The exporter logs its own failures; sending those back through the
        # exporter would only add to a backlog it cannot ship.
        self.addFilter(lambda record: not record.name.startswith("opentelemetry"))

    def emit(self, record: logging.LogRecord) -> None:
        from opentelemetry.logs import SeverityNumber

        try:
            self._logger.emit(
                timestamp=int(record.created * 1e9),
                context=otel_context.get_current(),
                severity_number=SeverityNumber(self.SEVERITY.get(record.levelname, 9)),
                severity_text=record.levelname,
                body=record.getMessage(),
                attributes={"logger": record.name},
                exception=record.exc_info[1] if record.exc_info else None,
            )
        except Exception:  # never let telemetry break the worker
            self.handleError(record)


def configure_logging(service: str = "rigforge-worker") -> None:
    """Log to stdout: JSON if LOG_FORMAT=json, otherwise the plain format the
    worker always used."""
    handler = logging.StreamHandler(sys.stdout)
    if os.environ.get("LOG_FORMAT", "").lower() == "json":
        handler.setFormatter(JsonFormatter(service))
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.INFO)
