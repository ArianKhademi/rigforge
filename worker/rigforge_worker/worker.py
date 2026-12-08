"""The worker loop: take a message, run the handler, and turn the outcome into
the right queue transition and job-row update.

The loop knows nothing about video. It is given a handler (the pipeline) and a
JobStore (Postgres in production, an in-memory fake in tests), which is what
lets the queue semantics be tested with a real Redis but without ffmpeg.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import redis
from opentelemetry import trace
from opentelemetry.trace import SpanKind

from . import telemetry
from .errors import PermanentError
from .queue import JobQueue, Message

log = logging.getLogger("rigforge.worker")

# Job statuses, shared with the api (api/internal/store/store.go).
QUEUED, DONE, FAILED = "queued", "done", "failed"


@dataclass(frozen=True)
class JobRow:
    id: str
    asset_id: str
    status: str
    character_id: str
    source_key: str
    error: str | None = None


class JobStore(Protocol):
    """The job and asset rows the worker reads and updates."""

    def load(self, job_id: str) -> JobRow | None: ...
    def begin_attempt(self, job_id: str, attempt: int) -> None: ...
    def set_stage(self, job_id: str, status: str, progress: int) -> bool:
        """Record progress. Returns False if the job row no longer exists."""
        ...

    def schedule_retry(self, job_id: str, next_attempt: int, retry_at: float, error: str) -> None: ...
    def fail(self, job_id: str, error: str) -> None: ...
    def complete(self, job_id: str, metadata: dict) -> None: ...


class JobGone(Exception):
    """The job row disappeared while the job was running: the user deleted
    the asset. The worker stops and drops the message; there is nobody left to
    produce outputs for."""


# A handler processes one job. It reports progress through the callback and
# returns asset metadata (duration, resolution, ...) to store on success.
ProgressFn = Callable[[str, int], None]
Handler = Callable[[JobRow, ProgressFn], dict]


class Heartbeat:
    """Context manager that heartbeats a message from a background thread
    while the (blocking, CPU-heavy) handler runs on the main thread."""

    def __init__(self, queue: JobQueue, msg: Message, interval: float, on_beat: Callable[[], None] | None = None):
        self._queue, self._msg, self._interval = queue, msg, interval
        self._on_beat = on_beat
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="heartbeat", daemon=True)

    def _run(self) -> None:
        # Event.wait returns False on timeout (keep beating) and True once
        # stop is set (exit), so the thread ends promptly when the job does.
        while not self._stop.wait(self._interval):
            try:
                self._queue.heartbeat(self._msg)
                if self._on_beat:
                    self._on_beat()
            except Exception:  # a missed beat is survivable; the next one retries
                log.exception("heartbeat failed for job %s", self._msg.job_id)

    def __enter__(self) -> Heartbeat:
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        self._thread.join(timeout=5)


class Worker:
    def __init__(
        self,
        queue: JobQueue,
        store: JobStore,
        handler: Handler,
        heartbeat_interval: float = 15.0,
        alive_file: Path | None = None,
    ):
        self.queue = queue
        self.store = store
        self.handler = handler
        self.heartbeat_interval = heartbeat_interval
        # Touched on every loop iteration and on every heartbeat during a job.
        # The Kubernetes liveness probe checks that the file is recent, which
        # catches a worker that is hung rather than crashed.
        self.alive_file = alive_file
        self._stopping = threading.Event()

    def _mark_alive(self) -> None:
        if self.alive_file is not None:
            self.alive_file.touch()

    def stop(self) -> None:
        """Finish the current job, then exit the loop (SIGTERM handler)."""
        self._stopping.set()

    def wait_for_queue(self, retry_seconds: float = 1.0) -> None:
        """Create the consumer group, waiting for Redis if it is not up yet.

        On Kubernetes nothing orders pod start-up: a worker can easily start
        before Redis accepts connections. Waiting here, instead of exiting and
        letting the pod crash-loop, keeps start-up quiet and restart counts
        meaningful.
        """
        while not self._stopping.is_set():
            try:
                self.queue.ensure_group()
                return
            except (redis.ConnectionError, redis.TimeoutError) as exc:
                log.info("waiting for redis: %s", exc)
                self._mark_alive()
                time.sleep(retry_seconds)

    def run_forever(self) -> None:
        self.wait_for_queue()
        log.info("worker %s consuming", self.queue.consumer)
        while not self._stopping.is_set():
            try:
                self._mark_alive()
                self.run_once()
            except Exception:
                # Redis or Postgres hiccup outside a job: log, back off, retry.
                log.exception("worker loop error")
                time.sleep(1.0)

    def run_once(self) -> bool:
        """Process at most one message. Returns True if one was handled."""
        msg = self.queue.next()
        if msg is None:
            return False
        if self._stopping.is_set():
            # SIGTERM arrived while this worker was waiting for work. Starting
            # a job now would likely be cut short when the pod is killed, so
            # hand the message back for a worker that is staying.
            self.queue.release(msg)
            return False
        self.process(msg)
        return True

    def process(self, msg: Message) -> None:
        """Run one message under a "process job" span that continues the
        trace the message carries (a no-op span with tracing off)."""
        parent = telemetry.context_from_message(msg.fields)
        tracer = telemetry.tracer()
        attrs = {
            "messaging.system": "redis",
            "messaging.destination.name": self.queue.cfg.stream,
            "messaging.message.id": msg.id,
            "messaging.consumer.group.name": self.queue.cfg.group,
            "rigforge.job.id": msg.job_id,
            "rigforge.job.attempt": msg.attempt,
            "rigforge.job.reclaimed": msg.reclaimed,
            "rigforge.worker": self.queue.consumer,
        }
        # The time the message sat in the stream, as its own span: from the
        # XADD (the stream id is its millisecond timestamp on the Redis
        # clock) to now. A reclaimed message waited for a visibility timeout.
        enqueued_ns = _stream_id_ns(msg.id)
        if enqueued_ns is not None:
            now_ns = time.time_ns()
            tracer.start_span(
                "dequeue",
                context=parent,
                kind=SpanKind.CONSUMER,
                start_time=min(enqueued_ns, now_ns),
                attributes={**attrs, telemetry.STAGE: telemetry.DEQUEUE, "messaging.operation.type": "receive"},
            ).end()
            telemetry.record_queue_wait((now_ns - enqueued_ns) / 1e9)
        started = time.perf_counter()
        outcome = "error"  # replaced unless _process raises
        try:
            with tracer.start_as_current_span(
                "process job",
                context=parent,
                kind=SpanKind.CONSUMER,
                attributes={**attrs, "messaging.operation.type": "process"},
            ) as span:
                outcome = self._process(msg)
                span.set_attribute(telemetry.OUTCOME, outcome)
        finally:
            telemetry.record_job(outcome, time.perf_counter() - started)

    def _settle(self, outcome: str, action: Callable[[], object]) -> str:
        """Run the queue transition that ends a message under a span."""
        with telemetry.tracer().start_as_current_span(
            outcome, attributes={telemetry.STAGE: telemetry.SETTLE, telemetry.OUTCOME: outcome}
        ):
            action()
        return outcome

    def _process(self, msg: Message) -> str:
        """Process msg; returns the outcome (success, retry, dead_letter,
        duplicate or dropped)."""
        job = self.store.load(msg.job_id)

        # Idempotency guards. A message can be delivered more than once (see
        # queue.py), so first check what the job row already says.
        if job is None:
            # The asset was deleted while the job was queued.
            log.info("job %s no longer exists; dropping message", msg.job_id)
            return self._settle("dropped", lambda: self.queue.ack(msg))
        if job.status == DONE:
            # A previous delivery finished the work but died before acking.
            log.info("job %s already done; acking duplicate delivery", msg.job_id)
            return self._settle("duplicate", lambda: self.queue.ack(msg))
        if job.status == FAILED:
            # A previous delivery marked the row failed but died before the
            # message reached the dead-letter stream. Finish that move.
            return self._settle("dead_letter", lambda: self.queue.dead_letter(msg, job.error or "failed"))

        log.info("job %s attempt %d starting%s", msg.job_id, msg.attempt, " (reclaimed)" if msg.reclaimed else "")
        self.store.begin_attempt(msg.job_id, msg.attempt)

        def progress(status: str, percent: int) -> None:
            # Every stage change doubles as a check that the job is still
            # wanted, so a deleted asset stops costing CPU at the next stage
            # boundary and never gets output files written for it.
            if self.store.set_stage(msg.job_id, status, percent) is False:
                raise JobGone(msg.job_id)

        span = trace.get_current_span()
        try:
            with Heartbeat(self.queue, msg, self.heartbeat_interval, on_beat=self._mark_alive):
                metadata = self.handler(job, progress)
        except JobGone:
            log.info("job %s was deleted while running; stopping", msg.job_id)
            return self._settle("dropped", lambda: self.queue.ack(msg))
        except Exception as exc:
            telemetry.record_error(span, exc)
            # Whatever went wrong, it does not matter if the job itself is
            # gone: deleting an asset removes its source object, so a running
            # job then fails with "source object does not exist". That is a
            # cancelled job, not a failure worth a dead-letter entry.
            if self.store.load(msg.job_id) is None:
                log.info("job %s was deleted while running (%s); dropping", msg.job_id, type(exc).__name__)
                return self._settle("dropped", lambda: self.queue.ack(msg))
            if isinstance(exc, PermanentError):
                # Retrying cannot help. Row first, then queue: if we die in
                # between, the FAILED guard above completes the move on redelivery.
                log.warning("job %s failed permanently: %s", msg.job_id, exc)
                reason = str(exc)
                self.store.fail(msg.job_id, reason)
                return self._settle("dead_letter", lambda: self.queue.dead_letter(msg, reason))
            error = f"{type(exc).__name__}: {exc}"
            log.exception("job %s attempt %d failed", msg.job_id, msg.attempt)
            if msg.attempt >= self.queue.cfg.max_attempts:
                self.store.fail(msg.job_id, error)
                return self._settle("dead_letter", lambda: self.queue.dead_letter(msg, error))

            def retry() -> None:
                decision = self.queue.retry(msg, error)
                self.store.schedule_retry(msg.job_id, decision.next_attempt, decision.retry_at, error)

            return self._settle("retry", retry)
        # Row first, then ack: if we die in between, the DONE guard above
        # acks the redelivered message without redoing the work.
        self.store.complete(msg.job_id, metadata)
        self._settle("success", lambda: self.queue.ack(msg))
        log.info("job %s done", msg.job_id)
        return "success"


def _stream_id_ns(entry_id: str) -> int | None:
    """The XADD time of a stream entry ("1717171717171-0") in nanoseconds."""
    millis, _, _ = entry_id.partition("-")
    return int(millis) * 1_000_000 if millis.isdigit() else None
