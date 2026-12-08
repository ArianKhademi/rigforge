"""Metrics and logs: stage and job instruments record what happened, and the
JSON log format carries the trace context.

An in-memory metric reader stands in for the OTLP exporter. Like the tracer
provider in test_telemetry.py, it is installed once for the session (the
global provider can only be set once); the instruments in telemetry.py were
created against the global proxy at import and now report to it.
"""

from __future__ import annotations

import json
import logging

import pytest
from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from rigforge_worker import telemetry

from test_queue import Harness

READER = InMemoryMetricReader()
metrics.set_meter_provider(MeterProvider(metric_readers=[READER]))


def points(name: str) -> list:
    """The data points of one metric, by name, as of now. Cumulative
    temporality, so values only grow during the session."""
    data = READER.get_metrics_data()
    if data is None:
        return []
    found = []
    for rm in data.resource_metrics:
        for sm in rm.scope_metrics:
            for metric in sm.metrics:
                if metric.name == name:
                    found.extend(metric.data.data_points)
    return found


def histogram_count(name: str, **attrs) -> int:
    return sum(p.count for p in points(name) if all(p.attributes.get(k) == v for k, v in attrs.items()))


def counter_value(name: str, **attrs) -> int:
    return sum(p.value for p in points(name) if all(p.attributes.get(k) == v for k, v in attrs.items()))


def test_a_stage_records_its_duration_even_when_it_fails():
    before = histogram_count("rigforge.job.stage.duration", **{"app.stage": "transcode"})
    with telemetry.stage("transcode", telemetry.TRANSCODE):
        pass
    with pytest.raises(RuntimeError), telemetry.stage("transcode", telemetry.TRANSCODE):
        raise RuntimeError("ffmpeg exited 1")
    assert histogram_count("rigforge.job.stage.duration", **{"app.stage": "transcode"}) == before + 2


@pytest.mark.redis
def test_a_job_counts_its_outcome_and_queue_wait(rdb, prefix):
    h = Harness(rdb, prefix)
    success = counter_value("rigforge.jobs", **{"rigforge.outcome": "success"})
    retry = counter_value("rigforge.jobs", **{"rigforge.outcome": "retry"})
    waits = histogram_count("rigforge.job.stage.duration", **{"app.stage": "dequeue"})

    h.outcomes = [RuntimeError("storage timeout")]
    h.submit("job-1")
    h.worker.run_once()
    h.submit("job-2")
    h.worker.run_once()

    assert counter_value("rigforge.jobs", **{"rigforge.outcome": "retry"}) == retry + 1
    assert counter_value("rigforge.jobs", **{"rigforge.outcome": "success"}) == success + 1
    assert histogram_count("rigforge.job.duration", **{"rigforge.outcome": "success"}) >= 1
    assert histogram_count("rigforge.job.stage.duration", **{"app.stage": "dequeue"}) == waits + 2


def test_process_metrics_report_threads_and_memory():
    # Registered by setup(); called directly here so the test needs no
    # exporter. Each registration adds callbacks, so only check presence.
    telemetry._register_process_metrics()
    [threads, *_] = points("process.thread.count")
    assert threads.value >= 1
    assert {p.attributes["cpu.mode"] for p in points("process.cpu.time")} == {"user", "system"}


def log_line(formatter: logging.Formatter, message: str) -> dict:
    record = logging.LogRecord("rigforge.worker", logging.WARNING, __file__, 1, message, (), None)
    return json.loads(formatter.format(record))


def test_json_logs_follow_the_conventions_and_carry_the_trace():
    formatter = telemetry.JsonFormatter("rigforge-worker")
    outside = log_line(formatter, "no span")
    assert outside["severity_text"] == "WARNING"
    assert outside["body"] == "no span"
    assert outside["service.name"] == "rigforge-worker"
    assert "trace_id" not in outside

    # test_telemetry.py installs the SDK tracer provider for the session, but
    # this test may run alone, so make a recording span explicitly.
    from opentelemetry.sdk.trace import TracerProvider

    with TracerProvider().get_tracer("t").start_as_current_span("job") as span:
        inside = log_line(formatter, "in a span")
    ctx = span.get_span_context()
    assert inside["trace_id"] == format(ctx.trace_id, "032x")
    assert inside["span_id"] == format(ctx.span_id, "016x")
    assert trace.get_current_span() is not span


def test_log_format_is_text_unless_json_is_asked_for(monkeypatch):
    root = logging.getLogger()
    saved = root.handlers[:], root.level
    try:
        monkeypatch.delenv("LOG_FORMAT", raising=False)
        telemetry.configure_logging()
        assert not isinstance(root.handlers[0].formatter, telemetry.JsonFormatter)
        monkeypatch.setenv("LOG_FORMAT", "json")
        telemetry.configure_logging()
        assert isinstance(root.handlers[0].formatter, telemetry.JsonFormatter)
    finally:
        root.handlers[:], level = saved
        root.setLevel(level)


def test_profiling_is_off_without_a_server(monkeypatch):
    monkeypatch.delenv("PYROSCOPE_SERVER_ADDRESS", raising=False)
    assert telemetry.profiling_wanted() is False
    assert telemetry.setup_profiling() is False


def test_log_records_reach_the_otel_logger_with_the_trace():
    from opentelemetry.sdk.logs import LoggerProvider
    from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
    from opentelemetry.sdk.trace import TracerProvider

    exporter = InMemoryLogRecordExporter()
    provider = LoggerProvider()
    provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    log = logging.getLogger("rigforge.test.otlp")
    log.propagate = False
    log.addHandler(telemetry.OtlpLogHandler(provider))
    with TracerProvider().get_tracer("t").start_as_current_span("job") as span:
        log.warning("job %s slow", "j1")
    logging.getLogger("opentelemetry.exporter").addHandler(telemetry.OtlpLogHandler(provider))
    logging.getLogger("opentelemetry.exporter").warning("export failed")  # filtered out

    [record] = exporter.get_finished_logs()
    assert record.log_record.body == "job j1 slow"
    assert record.log_record.severity_text == "WARNING"
    assert record.log_record.trace_id == span.get_span_context().trace_id
    assert record.log_record.span_id == span.get_span_context().span_id
