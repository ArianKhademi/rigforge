# RigforgeStageLatencyRegression

**Owner:** rigforge-pipeline · **Service:** `rigforge-worker` · **Severity:** warning

## What fired

For one pipeline stage (`app_stage`), the p95 of
`rigforge_job_stage_duration_seconds` over the last 15 minutes is more than
1.5× its p95 over the 6 hours before, with at least 5 jobs in the window.
It holds for 10 minutes before firing. Queue wait (`dequeue`) is excluded:
`RigforgeQueueBacklog` covers it.

## Impact

Jobs take longer. Pose is normally ~95% of a job's work time, so a
regression there moves end-to-end time almost one for one; a regression in
any other stage is a smaller absolute change.

## Check

1. **Overview** dashboard → stage p95 panel: which stage, since when.
2. Click an exemplar dot on the histogram panel, or search Tempo for slow
   spans of the stage:
   `{ span.app.stage = "pose" && duration > 20s }`.
3. From the slow span, open **Profiles for this span** (Pyroscope) and
   compare the flame graph with one from before the regression.
   The Python profiler does not see MediaPipe's native inference threads
   (docs/observability/container-gap.md), so a pose regression with an
   unchanged flame graph points at the runtime, not at Python code.
4. **Kubernetes throttling** dashboard: CPU throttling or memory pressure
   on the worker pods at the same time.

## Likely causes, from what this pipeline has shown

| Stage | Seen cause | Where it shows |
| --- | --- | --- |
| download, upload_outputs | object storage latency or connection resets: botocore retries inside one call (standard retry mode, at most 5 HTTP attempts per call: `total_max_attempts: 5` in the client config counts the first request) | the stage span's `rigforge.s3.retries` > 0 and its `s3.attempt_failed` events (status code or error type per attempt); TraceQL `{ span.rigforge.s3.retries > 0 }` |
| pose | CPU contention: another workload on the node; on a VM, vCPUs on slower cores | throttling dashboard, node CPU; a node whose kernel or CPU lacks SME runs inference about 3× slower than an M4 natively (docs/observability/container-gap.md) |
| transcode | larger or higher-resolution uploads (scales with pixels) | `rigforge.video.width/height` on the span |
| any | a new image | `service_version` label: compare before and after the rollout |

## Actions

Roll back a bad release (`kubectl -n rigforge rollout undo deploy/worker`),
move or limit the competing workload, or raise the threshold if the new
level is expected (and say why in the rule's comment).
