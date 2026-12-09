# RigforgeQueueBacklog

**Owner:** rigforge-pipeline · **Service:** `rigforge-worker` · **Severity:** warning

## What fired

`redis_stream_group_lag{stream="jobs", group="workers"} > 5` for 10 minutes:
more than five jobs on the stream that no worker has picked up, for ten
minutes straight.

## Impact

New uploads wait. A job's `dequeue` span (time in the stream) grows by the
length of the backlog times the per-job time, about 4–35 s per job on the
local stack depending on clip length (THICKNESS_REPORT.md).

## Check

1. **Queue health** dashboard: lag, pending entries, delayed retries,
   consumers, and per-consumer idle time.
2. Are workers alive and consuming?
   ```bash
   kubectl -n rigforge get pods -l app=worker
   docker compose exec redis redis-cli XINFO CONSUMERS jobs workers
   ```
   A consumer whose `idle` keeps growing while lag grows is stuck. One that
   is missing has crashed (see `RigforgeCrashLooping`).
3. Is it load or slowness? Compare `rate(rigforge_jobs_enqueued_total[5m])`
   with `rate(rigforge_jobs_total[5m])`. If arrivals are normal, look at
   `rigforge_job_stage_duration_seconds` by stage; `RigforgeStageLatencyRegression`
   may be firing too.

## Actions

- **More load than workers.** On Kubernetes with KEDA
  (`deploy/k8s/observability/keda-scaledobject.yaml`), check the
  ScaledObject is active (`kubectl -n rigforge get scaledobject`) and not
  at `maxReplicaCount`. Without KEDA, scale by hand:
  `kubectl -n rigforge scale deploy/worker --replicas=N`.
- **Workers stuck.** Restart them. Pending messages are reclaimed by the
  next worker after the visibility timeout, and the trace shows
  `rigforge.job.reclaimed=true`.
- **Workers slow.** Treat as a latency regression: find the stage in the
  dashboard, then the flame graph in Pyroscope for that time window.
