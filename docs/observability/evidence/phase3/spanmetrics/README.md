# Span-metric buckets with units, and alert labels (2026-12-09)

Two gaps that came up when Pagerlane, another service that follows the same
telemetry conventions, was pointed at Rigforge's Compose stack. Both are fixed
in this change.

## 1. Span-metric histogram buckets

The Collector's `spanmetrics` connector reads its explicit buckets as
durations. The config listed bare numbers (`0.005 … 160`), which it took as
nanoseconds, so the bounds were 0 ns to 160 ns and every span landed in
`+Inf`. A p95 over `traces_span_metrics_duration_seconds` came out as the top
finite bound (0.00016 ms), while the job histogram gave about 10 s for the
same jobs. Nothing in Rigforge read that histogram (no dashboard or alert), so
it went unnoticed.

The buckets are now `[5ms, 10ms, 25ms, 50ms, 100ms, 250ms, 500ms, 1s, 2.5s, 5s,
10s, 20s, 40s, 80s, 160s, 320s, 640s]`, the same bounds as the worker's
`DURATION_BUCKETS`. The Kubernetes stack uses the same file, through the
kustomize config map.

### Check

- `make obs-up` at `69b4b7f` with the Collector and Prometheus rebuilt from
  this change; Grafana not started (another app held port 3000).
- `obs_load.py load --jobs 10 --concurrency 2`: one job per clip, short to long,
  360p to 1080p. Server end-to-end 4.74 s to 39.05 s (`load-20261209-174453.json`).
- Prometheus queries over the run's window, 116 s (`prometheus-20261209.json`):

All worker spans, cumulative count per bucket:

| le (s) | 0.005 | 0.01 | 0.025 | 0.05 | 0.25 | 0.5 | 1 | 2.5 | 5 | 10 | 40 | +Inf |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| spans | 36 | 45 | 59 | 61 | 64 | 68 | 70 | 72 | 80 | 86 | 92 | 92 |

Spans now spread from under 5 ms (settle, retarget) to the 20–40 s bucket
(pose on the long clips), and none land beyond 640 s. Counts are
`increase()` values, so they are fractional; they are rounded here.

p95, span metrics against the worker's own histograms (same window, same
bounds):

| | span metrics | worker histogram |
|---|---|---|
| job (`process job` / `rigforge_job_duration_seconds`) | 36.67 s | 36.67 s |
| pose | 36.67 s | 36.67 s |
| transcode | 2.125 s | 2.125 s |
| upload_outputs | 0.044 s | 0.044 s |
| export | 0.0225 s | 0.0225 s |
| download | 0.0212 s | 0.0225 s |
| retarget | 0.0175 s | 0.0175 s |

They agree, apart from download, where one span fell on the other side of a
bucket bound. With 10 jobs, 3 of them in the 20–40 s bucket, the p95 is an
interpolation inside that bucket. The three long jobs took 33.6, 34.3 and
39.1 s end to end.

## 2. Alert rules carry `service_name`

The rules set only `severity` and `owner`. Their series come from Redis, the
worker's stage histogram and kube-state-metrics, none of which have
`service_name`, so the alerts had no label linking them to a service's
telemetry ([docs/conventions.md](../../../../conventions.md) maps
`service.name` to `service_name`).

- The four pipeline rules set `service_name: rigforge-worker`, the job
  consumer each one is about.
- `RigforgeCrashLooping` takes it from the crashing container
  (`rigforge-<container>`), so an api crash loop is not filed under the worker.
  It also copies `namespace` and `pod` into `k8s_namespace` and `k8s_pod`.
- The promtool tests expect the new labels, and a new test checks that an api
  crash loop is labelled `rigforge-api`. The runbooks name the service.

### Check

Two jobs were dead-lettered with object storage resetting every connection
(`obs_load.py s3retry --runs 2 --toxicity 1.0`). `RigforgeDeadLetters` fired,
and Alertmanager's `/api/v2/alerts` returned it with the label
(`alertmanager-alerts-20261209.json`):

```
alertname=RigforgeDeadLetters owner=rigforge-pipeline service_name=rigforge-worker
severity=warning stream=jobs:dead (plus the exporter's db, instance, job)
```

## Environment

Docker Desktop 29.10.1, VM 13,958 MiB: 3,014 MiB available and 554 of
1,024 MiB swap used after the runs. Signalyard's kind node and open-webui were
running alongside. Times are only compared within this run.

## Files

- `prometheus-20261209.json`: every query above, with its expression and
  result.
- `alertmanager-alerts-20261209.json`: the firing alert as Alertmanager
  returned it.
- `load-20261209-174453.json`: the load script's output for the 10 jobs.
