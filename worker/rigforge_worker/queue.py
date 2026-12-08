"""Job queue on Redis Streams.

Why Streams and not a list or Celery: a consumer group gives every message an
owner and a pending-entries list (PEL), so "which worker has this job and for
how long" is state Redis keeps for us. Everything else (retries, backoff,
dead-lettering, reclaiming) is the ~200 lines below and fully explainable.

Keys
    jobs           stream; the api XADDs {jobId, assetId, type, attempt}, plus
                   a W3C "traceparent" when tracing is on (telemetry.py)
    workers        consumer group on that stream
    jobs:delayed   sorted set of retries waiting out their backoff, scored by
                   the unix time they become due
    jobs:dead      stream of jobs that will not be retried, with the last error

Life of a message
    XADD (api) -> XREADGROUP (worker; message is now pending, owned by it)
      success            -> XACK + XDEL
      transient failure  -> ZADD jobs:delayed + XACK + XDEL, later promoted
                            back onto the stream with attempt + 1
      attempts exhausted, or a permanent failure
                         -> XADD jobs:dead + XACK + XDEL
      worker shutting down, message not started
                         -> XADD a copy + XACK + XDEL (handed straight back)
      worker dies        -> message stays pending; once it has been idle longer
                            than the visibility timeout another worker takes it
                            over with XAUTOCLAIM

Consumers
    Every worker process is a consumer in the group, named after its pod (or
    host and pid). Redis never forgets a consumer on its own, so each pod
    restart or scale-down leaves one behind. Workers prune consumers that have
    been silent for stale_consumer_ms (prune_consumers), after moving any
    pending entries they still own to a live worker.

Delivery is at-least-once: a job can run twice (a worker finishing just as its
message is reclaimed), never zero times. The pipeline is idempotent per job id,
so a duplicate run only overwrites the same output files.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

import redis

from . import telemetry


@dataclass(frozen=True)
class QueueConfig:
    stream: str = "jobs"
    group: str = "workers"
    delayed_key: str = "jobs:delayed"
    dead_stream: str = "jobs:dead"
    # A job is dead-lettered after this many failed attempts.
    max_attempts: int = 3
    # Seconds to wait after failed attempt 1, 2, 3, ... With max_attempts = 3
    # only the first two delays are ever used; the third applies if
    # max_attempts is raised.
    backoff_seconds: tuple[float, ...] = (60, 300, 900)
    # A pending message whose owner has not heartbeated for this long is
    # considered abandoned and may be claimed by another worker.
    visibility_timeout_ms: int = 60_000
    # How long XREADGROUP blocks waiting for a new message.
    block_ms: int = 2_000
    # A message that has been delivered more often than this keeps killing
    # workers before they can report a failure (e.g. out-of-memory). It is
    # dead-lettered instead of being reclaimed forever.
    max_deliveries: int = 5
    # A consumer that has not touched the group for this long belongs to a
    # worker that is gone: a live one polls every block_ms and heartbeats
    # every few seconds while working. Far above visibility_timeout_ms, so a
    # crashed worker's job is reclaimed the normal way long before this.
    stale_consumer_ms: int = 3_600_000
    # How often a worker looks for stale consumers.
    prune_interval_s: float = 300.0


@dataclass(frozen=True)
class Message:
    id: str  # stream entry id, e.g. "1717171717171-0"
    job_id: str
    asset_id: str
    type: str
    attempt: int  # 1-based
    reclaimed: bool = False  # True if taken over from another consumer
    fields: dict[str, str] = field(default_factory=dict, compare=False)


@dataclass(frozen=True)
class RetryDecision:
    dead: bool  # True: moved to the dead-letter stream, no more attempts
    next_attempt: int = 0
    retry_at: float = 0.0  # unix time the retry becomes due


# Atomically move due retries from the delayed set onto the stream. A Lua
# script runs as one uninterruptible unit in Redis, so with several workers
# calling it concurrently each retry is promoted exactly once, and a retry can
# never be removed from the set without also being added to the stream.
_PROMOTE_LUA = """
local due = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', ARGV[1], 'LIMIT', 0, 100)
for _, member in ipairs(due) do
    local job = cjson.decode(member)
    local fields = {'jobId', job.jobId, 'assetId', job.assetId, 'type', job.type, 'attempt', job.attempt}
    -- Trace context, if the retry was scheduled with tracing on.
    for _, key in ipairs({'traceparent', 'tracestate'}) do
        if job[key] then
            table.insert(fields, key)
            table.insert(fields, job[key])
        end
    end
    redis.call('XADD', KEYS[2], '*', unpack(fields))
    redis.call('ZREM', KEYS[1], member)
end
return #due
"""


class JobQueue:
    def __init__(self, client: redis.Redis, consumer: str, config: QueueConfig | None = None):
        """client must be created with decode_responses=True."""
        self.r = client
        self.consumer = consumer
        self.cfg = config or QueueConfig()
        self._promote = self.r.register_script(_PROMOTE_LUA)
        self._next_prune = 0.0

    # ---- setup and producing ----

    def ensure_group(self) -> None:
        """Create the stream and consumer group if they do not exist.

        The group starts at id 0, not $, so jobs enqueued before the first
        worker ever started are still delivered.
        """
        try:
            self.r.xgroup_create(self.cfg.stream, self.cfg.group, id="0", mkstream=True)
        except redis.ResponseError as exc:
            if "BUSYGROUP" not in str(exc):  # BUSYGROUP = already exists
                raise

    def enqueue(self, job_id: str, asset_id: str, job_type: str = "process_video", attempt: int = 1) -> str:
        """Add a job. The api does this in production; tests use it directly."""
        fields = {"jobId": job_id, "assetId": asset_id, "type": job_type, "attempt": str(attempt)}
        return self.r.xadd(self.cfg.stream, telemetry.inject(fields))

    # ---- consuming ----

    def next(self) -> Message | None:
        """Return the next job for this consumer, or None if nothing arrived
        within block_ms."""
        self.promote_due()
        if time.monotonic() >= self._next_prune:
            self._next_prune = time.monotonic() + self.cfg.prune_interval_s
            self.prune_consumers()
        # Abandoned work first: it has already waited a full visibility timeout.
        reclaimed = self._reclaim()
        if reclaimed is not None:
            return reclaimed
        # ">" means "messages never delivered to any consumer in the group".
        reply = self.r.xreadgroup(
            self.cfg.group, self.consumer, {self.cfg.stream: ">"}, count=1, block=self.cfg.block_ms
        )
        if not reply:
            return None
        _stream, entries = reply[0]
        entry_id, fields = entries[0]
        return self._message(entry_id, fields, reclaimed=False)

    def _reclaim(self) -> Message | None:
        """Take over one pending message whose owner stopped heartbeating."""
        # XAUTOCLAIM scans the group's pending list for entries idle for at
        # least min_idle_time, transfers ownership to this consumer and resets
        # their idle clock, all atomically, so two workers cannot both win.
        reply = self.r.xautoclaim(
            self.cfg.stream,
            self.cfg.group,
            self.consumer,
            min_idle_time=self.cfg.visibility_timeout_ms,
            start_id="0-0",
            count=1,
        )
        entries = reply[1]
        if not entries:
            return None
        entry_id, fields = entries[0]
        if fields is None:
            # The entry was deleted from the stream but is still in the pending
            # list; nothing to process, just clear it.
            self.r.xack(self.cfg.stream, self.cfg.group, entry_id)
            return None
        msg = self._message(entry_id, fields, reclaimed=True)

        # Redis counts deliveries per pending entry. A message that has gone
        # through many owners is a poison pill; stop the cycle.
        pending = self.r.xpending_range(self.cfg.stream, self.cfg.group, entry_id, entry_id, 1)
        deliveries = pending[0]["times_delivered"] if pending else 1
        if deliveries > self.cfg.max_deliveries:
            self.dead_letter(msg, f"abandoned by {deliveries - 1} workers without a result (crash loop)")
            return None
        return msg

    def prune_consumers(self) -> list[str]:
        """Delete consumers that have been idle longer than stale_consumer_ms.

        XGROUP DELCONSUMER drops the consumer's pending entries with it, which
        would lose those jobs. So its pending entries are first moved to this
        consumer with XCLAIM, keeping their idle time (IDLE) and delivery count
        (JUSTID does not increment it): they stay exactly as overdue as they
        were, and the normal reclaim path (XAUTOCLAIM in _reclaim) picks them
        up, on this worker or another. A consumer is only deleted once it owns
        nothing. Returns the names of the deleted consumers.
        """
        deleted = []
        for info in self.r.xinfo_consumers(self.cfg.stream, self.cfg.group):
            name = info["name"]
            if name == self.consumer or int(info["idle"]) < self.cfg.stale_consumer_ms:
                continue
            if int(info["pending"]):
                entries = self.r.xpending_range(
                    self.cfg.stream, self.cfg.group, "-", "+", int(info["pending"]), consumername=name
                )
                for entry in entries:
                    # One XCLAIM per entry, so each keeps its own idle time.
                    # min_idle_time guards against the entry having been
                    # touched (claimed or heartbeated) since it was listed.
                    self.r.xclaim(
                        self.cfg.stream,
                        self.cfg.group,
                        self.consumer,
                        min_idle_time=entry["time_since_delivered"],
                        message_ids=[entry["message_id"]],
                        idle=entry["time_since_delivered"],
                        justid=True,
                    )
                still_pending = self.r.xpending_range(self.cfg.stream, self.cfg.group, "-", "+", 1, consumername=name)
                if still_pending:
                    continue  # it came back to life, or a claim lost a race; try next time
            self.r.xgroup_delconsumer(self.cfg.stream, self.cfg.group, name)
            deleted.append(name)
        return deleted

    def _message(self, entry_id: str, fields: dict[str, str], reclaimed: bool) -> Message:
        return Message(
            id=entry_id,
            job_id=fields.get("jobId", ""),
            asset_id=fields.get("assetId", ""),
            type=fields.get("type", ""),
            attempt=int(fields.get("attempt", "1")),
            reclaimed=reclaimed,
            fields=fields,
        )

    def heartbeat(self, msg: Message) -> None:
        """Tell Redis this consumer is still working on msg.

        XCLAIM-ing our own message with min-idle-time 0 resets its idle clock
        without changing owner; JUSTID avoids incrementing the delivery count.
        A worker heartbeats every few seconds, so a long video never looks
        abandoned while a crashed worker's job does after visibility_timeout.
        """
        self.r.xclaim(
            self.cfg.stream, self.cfg.group, self.consumer, min_idle_time=0, message_ids=[msg.id], justid=True
        )

    # ---- finishing a message: every exit path acks and deletes it ----

    def ack(self, msg: Message) -> None:
        """Success. XDEL after XACK keeps the stream holding only outstanding
        jobs, which makes XLEN a usable queue-depth metric."""
        pipe = self.r.pipeline(transaction=True)
        pipe.xack(self.cfg.stream, self.cfg.group, msg.id)
        pipe.xdel(self.cfg.stream, msg.id)
        pipe.execute()

    def release(self, msg: Message) -> None:
        """Give a message back, untouched, for another worker to take now.

        Streams have no "nack". Leaving the message pending would work, but it
        would sit there until the visibility timeout; re-adding it and removing
        the original in one transaction hands it over immediately. The attempt
        number is unchanged: nothing was attempted.
        """
        pipe = self.r.pipeline(transaction=True)
        fields = {"jobId": msg.job_id, "assetId": msg.asset_id, "type": msg.type, "attempt": str(msg.attempt)}
        pipe.xadd(self.cfg.stream, _with_context(fields, msg))
        pipe.xack(self.cfg.stream, self.cfg.group, msg.id)
        pipe.xdel(self.cfg.stream, msg.id)
        pipe.execute()

    def retry(self, msg: Message, error: str, now: float | None = None) -> RetryDecision:
        """Handle a failed attempt: schedule the next one, or dead-letter if
        the attempt budget is spent."""
        if msg.attempt >= self.cfg.max_attempts:
            self.dead_letter(msg, error)
            return RetryDecision(dead=True)

        now = time.time() if now is None else now
        schedule = self.cfg.backoff_seconds
        delay = schedule[min(msg.attempt - 1, len(schedule) - 1)]
        retry_at = now + delay
        job = {"jobId": msg.job_id, "assetId": msg.asset_id, "type": msg.type, "attempt": str(msg.attempt + 1)}
        member = json.dumps(_with_context(job, msg), sort_keys=True)
        # MULTI/EXEC: the retry is scheduled and the failed delivery removed in
        # one transaction, so the job cannot be lost or doubled between the two.
        pipe = self.r.pipeline(transaction=True)
        pipe.zadd(self.cfg.delayed_key, {member: retry_at})
        pipe.xack(self.cfg.stream, self.cfg.group, msg.id)
        pipe.xdel(self.cfg.stream, msg.id)
        pipe.execute()
        return RetryDecision(dead=False, next_attempt=msg.attempt + 1, retry_at=retry_at)

    def dead_letter(self, msg: Message, error: str) -> None:
        """Park the job on jobs:dead with its last error for inspection."""
        pipe = self.r.pipeline(transaction=True)
        entry = {
            "jobId": msg.job_id,
            "assetId": msg.asset_id,
            "type": msg.type,
            "attempt": str(msg.attempt),
            "error": error[:2000],
            "failedAt": f"{time.time():.3f}",
            "consumer": self.consumer,
        }
        # The traceparent lets whoever inspects jobs:dead open the job's trace.
        pipe.xadd(self.cfg.dead_stream, _with_context(entry, msg))
        pipe.xack(self.cfg.stream, self.cfg.group, msg.id)
        pipe.xdel(self.cfg.stream, msg.id)
        pipe.execute()

    def promote_due(self, now: float | None = None) -> int:
        """Move retries whose backoff has elapsed back onto the stream."""
        now = time.time() if now is None else now
        return int(self._promote(keys=[self.cfg.delayed_key, self.cfg.stream], args=[now]))


def _with_context(fields: dict[str, str], msg: Message) -> dict[str, str]:
    """Trace context for a message derived from msg (a retry, a hand-back, a
    dead letter): the worker's current span if tracing is on, otherwise
    whatever context msg itself carried, so a worker with tracing off does
    not cut the trace of a deployment whose api has it on."""
    telemetry.inject(fields)
    for key in telemetry.CONTEXT_FIELDS:
        if key not in fields and msg.fields.get(key):
            fields[key] = msg.fields[key]
    return fields
