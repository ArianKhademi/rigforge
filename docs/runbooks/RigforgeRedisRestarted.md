# RigforgeRedisRestarted

**Owner:** rigforge-pipeline · **Service:** `rigforge-worker` (Redis is its job queue and sends no telemetry of its own) · **Severity:** warning

## What fired

`resets(redis_uptime_in_seconds[10m]) > 0 or redis_up == 0`: Redis
restarted in the last 10 minutes, or the exporter cannot reach it.

## Why this alert exists

In Phase 1's fault run (THICKNESS_REPORT.md, fault d), Redis was restarted
mid-job. Every job still finished, and no span recorded an error. The only
evidence was a worker log line: `WARNING rigforge.db could not publish job
event`. Without this alert, a restart is invisible.

## Impact

- With persistence (the compose file and the manifests use the Redis
  volume), the streams survive a restart.
- Job progress events published during the restart are lost. Browsers
  watching a job may miss a progress update; the SSE handler re-reads the
  job from Postgres on its next tick, so the final state still arrives.
- Without persistence (or after data loss), queued and delayed jobs are
  gone. The api's dispatcher re-enqueues job rows that were never
  enqueued. Rows that were enqueued but lost from the stream need a
  manual requeue.

## Check

1. Did it come back? `redis_up` in Prometheus, the **Queue health**
   dashboard, and `kubectl -n rigforge get pods -l app=redis` (restarts,
   OOMKilled).
2. Is the data there? `XLEN jobs`, `XLEN jobs:dead`, `ZCARD jobs:delayed`
   compared with the dashboard before the restart.
3. Is the consumer group intact? `XINFO GROUPS jobs` should list `workers`.
   Workers recreate it on start (`XGROUP CREATE ... MKSTREAM`).
4. Why did it restart? Pod events and the container's last state:
   OOMKilled points at the memory limit.

## Actions

If jobs were lost, find job rows in Postgres that are `queued` but not on
the stream and requeue them (idempotent by job id). If the restart was
OOM, raise Redis's limit or trim `jobs:dead`.
