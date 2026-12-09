"""S3 retries are visible in traces: botocore retries inside one API call,
and ObjectStorage records how many attempts each call took on the stage span.

A tiny local HTTP server plays S3 and fails the first requests with 503, the
way R2 or MinIO does when overloaded; botocore's standard retry mode retries
them.
"""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from botocore.exceptions import ClientError
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from rigforge_worker import storage as storage_mod
from rigforge_worker.storage import ObjectStorage

BODY = b"motion"


class FlakyS3(BaseHTTPRequestHandler):
    failures_left = 0  # set per test: how many requests to fail before answering
    requests: list[str] = []

    def _fail_or_none(self) -> bool:
        FlakyS3.requests.append(self.command)
        if FlakyS3.failures_left > 0:
            FlakyS3.failures_left -= 1
            self.send_response(503)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return True
        return False

    def do_HEAD(self):
        if self._fail_or_none():
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(BODY)))
        self.send_header("ETag", '"abc"')
        self.end_headers()

    def do_GET(self):
        if self._fail_or_none():
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(BODY)))
        self.send_header("ETag", '"abc"')
        self.end_headers()
        self.wfile.write(BODY)

    def do_PUT(self):
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        if self._fail_or_none():
            return
        self.send_response(200)
        self.send_header("ETag", '"abc"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_args):
        pass


@pytest.fixture
def s3():
    server = ThreadingHTTPServer(("127.0.0.1", 0), FlakyS3)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    FlakyS3.requests = []
    store = ObjectStorage(f"http://127.0.0.1:{server.server_port}", "auto", "bucket", "key", "secret")
    yield store
    server.shutdown()


@pytest.fixture
def tracer():
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return provider.get_tracer("test"), exporter


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch):
    # botocore waits up to a few seconds between attempts; not needed here.
    monkeypatch.setattr("botocore.retries.standard.ExponentialBackoff.delay_amount", lambda *_a, **_k: 0)


def test_retried_download_records_attempts_on_the_stage_span(s3, tracer, tmp_path):
    tracer, exporter = tracer
    FlakyS3.failures_left = 2  # the first two requests fail, then everything succeeds
    with tracer.start_as_current_span("download source"):
        s3.download("uploads/a.mp4", tmp_path / "a.mp4")

    assert (tmp_path / "a.mp4").read_bytes() == BODY
    [span] = exporter.get_finished_spans()
    a = span.attributes
    assert a[storage_mod.CALLS] == 1  # one GetObject (s3transfer skips HeadObject for small objects)
    assert a[storage_mod.ATTEMPTS] == 3
    assert a[storage_mod.RETRIES] == 2
    assert a[storage_mod.MAX_ATTEMPT] == 3
    failed = [e for e in span.events if e.name == "s3.attempt_failed"]
    assert [e.attributes["rigforge.s3.attempt"] for e in failed] == [1, 2]
    assert all(e.attributes["http.response.status_code"] == 503 for e in failed)
    assert all(e.attributes["rigforge.s3.operation"] == "GetObject" for e in failed)


def test_uploads_in_one_stage_add_up(s3, tracer, tmp_path):
    tracer, exporter = tracer
    for name in ("motion.glb", "motion.bvh"):
        (tmp_path / name).write_bytes(BODY)
    with tracer.start_as_current_span("upload outputs"):
        s3.upload(tmp_path / "motion.glb", "assets/1/motion.glb")
        FlakyS3.failures_left = 1
        s3.upload(tmp_path / "motion.bvh", "assets/1/motion.bvh")

    [span] = exporter.get_finished_spans()
    a = span.attributes
    assert (a[storage_mod.CALLS], a[storage_mod.ATTEMPTS], a[storage_mod.RETRIES]) == (2, 3, 1)
    assert a[storage_mod.MAX_ATTEMPT] == 2


def test_no_retries_and_no_tracing(s3, tmp_path):
    # Without a recording span nothing is recorded and nothing breaks.
    s3.download("uploads/a.mp4", tmp_path / "a.mp4")
    assert FlakyS3.requests == ["GET"]


def test_client_uses_standard_mode_with_the_stated_attempt_budget(s3):
    assert s3.client.meta.config.retries == {"mode": "standard", "total_max_attempts": storage_mod.TOTAL_ATTEMPTS}


def test_a_failing_download_stops_after_the_attempt_budget(s3, tracer, tmp_path):
    tracer, exporter = tracer
    FlakyS3.failures_left = 100  # every request fails
    with pytest.raises(ClientError), tracer.start_as_current_span("download source"):
        s3.download("uploads/a.mp4", tmp_path / "a.mp4")

    assert FlakyS3.requests == ["GET"] * storage_mod.TOTAL_ATTEMPTS
    [span] = exporter.get_finished_spans()
    a = span.attributes
    assert (a[storage_mod.CALLS], a[storage_mod.ATTEMPTS]) == (1, storage_mod.TOTAL_ATTEMPTS)
    assert a[storage_mod.MAX_ATTEMPT] == storage_mod.TOTAL_ATTEMPTS
    failed = [e for e in span.events if e.name == "s3.attempt_failed"]
    assert len(failed) == storage_mod.TOTAL_ATTEMPTS
