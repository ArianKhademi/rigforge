# RigforgeDeadLetters

**Owner:** rigforge-pipeline · **Service:** `rigforge-worker` · **Severity:** warning

## What fired

`delta(redis_stream_length{stream="jobs:dead"}[15m]) >= 2`: at least two
jobs reached the dead-letter stream in 15 minutes. A job is dead-lettered
when it fails permanently (unreadable video, no person in the clip) or
fails three attempts (the queue's rule: failures go to `jobs:dead`
after 3 attempts). The rule reads Redis, so it works even if every worker is down.

## Impact

Those uploads produced no motion asset. Users see the job as failed with
the error from the dead-letter entry.

## Check

1. What failed and why. Each entry has the job id, attempt, error and the
   trace context:
   ```bash
   docker compose exec redis redis-cli XREVRANGE jobs:dead + - COUNT 10
   kubectl -n rigforge exec deploy/redis -- redis-cli XREVRANGE jobs:dead + - COUNT 10
   ```
2. Open the trace. The `traceparent` field's second part is the trace id.
   In Grafana → Explore → Tempo, the `dead_letter` span carries the error,
   and the `process job` span shows how many attempts there were
   (`rigforge.job.attempt`).
3. Is it one cause or many? In Loki:
   `{service_name="rigforge-worker"} |= "dead"`, or the **Overview**
   dashboard's outcome panel.

## Likely causes

| Error | Meaning | Action |
| --- | --- | --- |
| `the uploaded file is not a readable video` | user uploaded a non-video or a truncated file | none for one or two; many at once suggests the upload path corrupts files (check `rigforge_upload_part_retries_total` and the api's `size_mismatch` responses) |
| `no person was detected ...` | the clip has no full-body subject | none: input problem |
| anything else after attempt 3 | a dependency failed three times in a row (object storage, Postgres) | look at the `download source` / `upload outputs` span errors; check R2 status and the `RigforgeRedisRestarted` alert |

## After fixing a transient cause

Dead-lettered jobs are not retried automatically. A worker that receives a
job whose row says `failed` dead-letters it again, so requeueing takes two
steps:

1. Set the row back to queued:
   `UPDATE jobs SET status = 'queued', error = NULL WHERE id = '<job id>'`,
   and the asset's status back to `processing`.
2. Add the job's fields (`jobId`, `assetId`, `type`, `attempt` = 1) to the
   `jobs` stream with `XADD`.

Processing is idempotent by job id, so a job that actually finished is
acknowledged without running twice.
