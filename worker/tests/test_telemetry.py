"""Tracing: trace context crosses the Redis Streams boundary, survives every
queue transition, and nothing changes when tracing is off.

An in-memory tracer provider stands in for the OTLP exporter. It is
installed once for the test session (the global provider can only be set
once); whether the worker *writes* trace context is governed by
telemetry.enabled(), which each test sets explicitly.
"""

from __future__ import annotations

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from rigforge_worker import telemetry
from rigforge_worker.errors import PermanentError

from test_queue import Harness

pytestmark = pytest.mark.redis

EXPORTER = InMemorySpanExporter()
_provider = TracerProvider()
_provider.add_span_processor(SimpleSpanProcessor(EXPORTER))
trace.set_tracer_provider(_provider)

# A traceparent as the api writes it: version, trace id, parent span id, flags.
TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
API_SPAN = "00f067aa0ba902b7"
TRACEPARENT = f"00-{TRACE_ID}-{API_SPAN}-01"


@pytest.fixture
def tracing(monkeypatch):
    monkeypatch.setattr(telemetry, "_enabled", True)
    EXPORTER.clear()
    yield EXPORTER
    EXPORTER.clear()


@pytest.fixture
def no_tracing(monkeypatch):
    monkeypatch.setattr(telemetry, "_enabled", False)


def submit_traced(h: Harness, job_id="job-1") -> str:
    """Submit a job as the api does with tracing on: with a traceparent."""
    h.store.create(job_id)
    h.rdb.xadd(
        h.cfg.stream, {"jobId": job_id, "assetId": "asset-1", "type": "process_video", "attempt": "1",
                       "traceparent": TRACEPARENT},
    )  # fmt: skip
    return job_id


def spans_by_name(exporter) -> dict[str, list]:
    out: dict[str, list] = {}
    for span in exporter.get_finished_spans():
        out.setdefault(span.name, []).append(span)
    return out


def test_wanted_follows_the_standard_variables(monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    assert telemetry.wanted() is False
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector:4318")
    assert telemetry.wanted() is True
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    assert telemetry.wanted() is False


def test_resource_attributes_follow_the_conventions(monkeypatch):
    monkeypatch.setenv("RIGFORGE_ENVIRONMENT", "staging")
    monkeypatch.setenv("K8S_NAMESPACE", "rigforge")
    monkeypatch.setenv("K8S_POD_NAME", "worker-abc")
    monkeypatch.setenv("K8S_CONTAINER_NAME", "worker")
    assert telemetry.resource_attributes("rigforge-worker", "1.2.3") == {
        "service.name": "rigforge-worker",
        "service.version": "1.2.3",
        "deployment.environment": "staging",
        "k8s.namespace.name": "rigforge",
        "k8s.pod.name": "worker-abc",
        "k8s.container.name": "worker",
    }


def test_worker_spans_join_the_trace_from_the_message(rdb, prefix, tracing):
    h = Harness(rdb, prefix)
    submit_traced(h)
    h.worker.run_once()

    spans = spans_by_name(tracing)
    [job] = spans["process job"]
    [dequeue] = spans["dequeue"]
    [success] = spans["success"]
    # The same trace as the api's request, across the stream.
    for span in (job, dequeue, success):
        assert format(span.context.trace_id, "032x") == TRACE_ID
    # The job span's parent is the api's publish span.
    assert format(job.parent.span_id, "016x") == API_SPAN
    assert job.attributes["rigforge.outcome"] == "success"
    assert dequeue.attributes["app.stage"] == "dequeue"
    assert success.parent.span_id == job.context.span_id
    assert success.attributes["app.stage"] == "settle"


def test_a_retry_carries_the_trace_to_the_next_attempt(rdb, prefix, tracing):
    h = Harness(rdb, prefix)
    h.outcomes = [RuntimeError("storage timeout"), None]
    job_id = submit_traced(h)
    h.worker.run_once()

    # The scheduled retry carries the context of the worker's "retry" span...
    [retry] = spans_by_name(tracing)["retry"]
    assert retry.status.status_code == trace.StatusCode.UNSET
    [(member, due)] = h.delayed()
    assert f"{retry.context.span_id:016x}" in member
    # ...and keeps it through the Lua promotion back onto the stream.
    assert h.queue.promote_due(now=due + 0.001) == 1
    [(_id, fields)] = rdb.xrange(h.cfg.stream)
    assert fields["traceparent"] == f"00-{TRACE_ID}-{retry.context.span_id:016x}-01"

    tracing.clear()
    h.worker.run_once()
    [job] = spans_by_name(tracing)["process job"]
    assert format(job.context.trace_id, "032x") == TRACE_ID
    assert job.parent.span_id == retry.context.span_id
    assert job.attributes["rigforge.job.attempt"] == 2
    assert h.store.row(job_id)["status"] == "done"


def test_a_dead_letter_records_the_error_and_keeps_the_trace(rdb, prefix, tracing):
    h = Harness(rdb, prefix)
    h.outcomes = [PermanentError("the uploaded file is not a readable video")]
    submit_traced(h)
    h.worker.run_once()

    spans = spans_by_name(tracing)
    [job] = spans["process job"]
    [dead_letter] = spans["dead_letter"]
    assert job.status.status_code == trace.StatusCode.ERROR
    assert job.attributes["rigforge.outcome"] == "dead_letter"
    assert any(event.name == "exception" for event in job.events)
    [entry] = h.dead()
    assert entry["traceparent"] == f"00-{TRACE_ID}-{dead_letter.context.span_id:016x}-01"


def test_with_tracing_off_messages_are_unchanged(rdb, prefix, no_tracing):
    """No traceparent is written anywhere the worker writes a message."""
    h = Harness(rdb, prefix)
    h.outcomes = [RuntimeError("storage timeout"), RuntimeError("storage timeout"), RuntimeError("again")]
    h.submit()
    [(_id, fields)] = rdb.xrange(h.cfg.stream)
    assert set(fields) == {"jobId", "assetId", "type", "attempt"}

    h.worker.run_once()
    [(member, due)] = h.delayed()
    assert "traceparent" not in member
    h.queue.promote_due(now=due + 0.001)
    [(_id, fields)] = rdb.xrange(h.cfg.stream)
    assert set(fields) == {"jobId", "assetId", "type", "attempt"}

    h.worker.run_once()
    [(_m, due)] = h.delayed()
    h.queue.promote_due(now=due + 0.001)
    h.worker.run_once()
    [entry] = h.dead()
    assert "traceparent" not in entry


def test_a_worker_with_tracing_off_passes_the_api_context_along(rdb, prefix, no_tracing):
    """A retry keeps the incoming traceparent, so an api with tracing on and
    a worker with it off do not cut the trace."""
    h = Harness(rdb, prefix)
    h.outcomes = [RuntimeError("storage timeout")]
    submit_traced(h)
    h.worker.run_once()
    [(member, _due)] = h.delayed()
    assert TRACEPARENT in member
