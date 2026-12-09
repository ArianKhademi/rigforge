"""Object storage for the worker: the same S3 API the api uses, pointed at
Cloudflare R2 (or MinIO in dev). Unlike the browser, the worker holds bucket
credentials: it runs inside the cluster and reads and writes objects directly.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError
from opentelemetry import trace

from .errors import PermanentError

# Span attributes set on the current span (the stage) after each storage call.
CALLS = "rigforge.s3.calls"  # S3 API calls made (HeadObject, GetObject, UploadPart, ...)
ATTEMPTS = "rigforge.s3.attempts"  # HTTP attempts, retries included
RETRIES = "rigforge.s3.retries"  # attempts beyond the first, over all calls
MAX_ATTEMPT = "rigforge.s3.max_attempt"  # the attempt the slowest-to-succeed call ended on

# HTTP attempts per storage call, the first included: 1 + 4 retries, with
# standard mode's backoff (random, up to 1, 2, 4, 8 s) between them, so a
# call gives up within about 15 s and the job-level retry takes over.
TOTAL_ATTEMPTS = 5

CONTENT_TYPES = {
    ".glb": "model/gltf-binary",
    ".bvh": "text/plain",
    ".mp4": "video/mp4",
    ".jpg": "image/jpeg",
}


class _AttemptLog:
    """Counts botocore's HTTP attempts so S3 retries show up in traces.

    botocore retries inside one API call (retries={"mode": "standard"}
    below), so without this a call that took three attempts looks like one
    slow call. botocore emits "needs-retry" after every attempt, with the
    attempt number; the handler counts attempts per call and adds a span event
    for each failed one. Transfers run their requests on s3transfer's own
    threads, where the stage span is not the current span, so the span is
    captured when the storage call starts and the counts are guarded by a
    lock.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._span: trace.Span | None = None
        self._calls: list[dict] = []  # botocore's per-call context dicts
        self._totals_span: trace.Span | None = None
        self._totals: list[int] = []  # final attempt number of each call made under _totals_span

    def on_attempt(self, attempts, response, caught_exception, request_dict, operation=None, **_kwargs):
        span = self._span
        if span is None:
            return None
        status = response[0].status_code if response else None
        context = request_dict.get("context", {})
        with self._lock:
            if "rigforge_attempts" not in context:
                self._calls.append(context)
            context["rigforge_attempts"] = attempts
        # The same test botocore's standard retry mode applies (it retries
        # connection errors, 5xx, 429 and throttling codes); 4xx answers such
        # as 404 are results, not failed attempts.
        if caught_exception is not None or (status is not None and (status >= 500 or status == 429)):
            attributes = {"rigforge.s3.attempt": attempts, "rigforge.s3.operation": getattr(operation, "name", "")}
            if status is not None:
                attributes["http.response.status_code"] = status
            else:
                attributes["error.type"] = type(caught_exception).__name__
            span.add_event("s3.attempt_failed", attributes)
        return None  # observe only: botocore's own handler decides whether to retry

    @contextmanager
    def record(self) -> Iterator[None]:
        span = trace.get_current_span()
        with self._lock:
            self._span, self._calls = span, []
        try:
            yield
        finally:
            with self._lock:
                attempts = [c["rigforge_attempts"] for c in self._calls]
                self._span, self._calls = None, []
            self._annotate(span, attempts)

    def _annotate(self, span: trace.Span, attempts: list[int]) -> None:
        if not attempts or not span.is_recording():
            return
        # Several storage calls in one stage (upload outputs uploads each
        # file) add up on that stage's span.
        if span is not self._totals_span:
            self._totals_span, self._totals = span, []
        self._totals.extend(attempts)
        total = self._totals
        span.set_attribute(CALLS, len(total))
        span.set_attribute(ATTEMPTS, sum(total))
        span.set_attribute(RETRIES, sum(total) - len(total))
        span.set_attribute(MAX_ATTEMPT, max(total))


class ObjectStorage:
    def __init__(self, endpoint: str, region: str, bucket: str, access_key_id: str, secret_access_key: str):
        self.bucket = bucket
        self.client = boto3.client(
            "s3",
            endpoint_url=endpoint,
            region_name=region,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            config=BotoConfig(
                s3={"addressing_style": "path"},
                # Standard retry mode, at most TOTAL_ATTEMPTS HTTP attempts per
                # call. total_max_attempts counts the first request; a client
                # Config's max_attempts would count only retries, in any mode
                # (docs/observability/evidence/phase3/s3retry).
                retries={"mode": "standard", "total_max_attempts": TOTAL_ATTEMPTS},
                # Same reason as in the api's S3 client: only send the newer
                # CRC checksums when an operation requires them (R2 compatibility).
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            ),
        )
        self._attempts = _AttemptLog()
        self.client.meta.events.register("needs-retry.s3", self._attempts.on_attempt, unique_id="rigforge-s3-attempts")

    def download(self, key: str, dest: Path) -> None:
        """Stream an object to disk. download_file reads the body in chunks
        (and in parallel ranges for big objects), so a multi-gigabyte source
        video never sits in memory."""
        try:
            with self._attempts.record():
                self.client.download_file(self.bucket, key, str(dest))
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                # The object is gone; no retry will bring it back.
                raise PermanentError(f"source object {key} does not exist") from exc
            raise

    def upload(self, src: Path, key: str) -> None:
        """Upload a file. upload_file streams from disk and switches to a
        multipart upload on its own for large files."""
        content_type = CONTENT_TYPES.get(src.suffix, "application/octet-stream")
        with self._attempts.record():
            self.client.upload_file(str(src), self.bucket, key, ExtraArgs={"ContentType": content_type})
