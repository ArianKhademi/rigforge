# Thickness report: is the Rigforge pipeline rich enough to observe?

Phase 1 asks one question before building dashboards, alerts and profiling:
does a Rigforge job produce traces with enough structure and enough variation
to tell a real debugging story? This report answers it with numbers from runs
on this machine. Every figure below comes from a file under `tmp/obs/` (raw
run output, not committed) or `docs/observability/evidence/` (exported Tempo
traces, committed). Nothing is estimated.

## Setup

| Item | Value |
| --- | --- |
| Host | Apple M4, 10 cores, 24 GB |
| Docker Desktop VM | 10 CPUs, ~8.3 GB |
| Code | branch `observability` on top of `af3f5c3` |
| Stack | `make obs-up`: app compose + OTel Collector 0.166.0, Tempo 2.10.10, Prometheus 3.16.0, Grafana 13.0.14, toxiproxy 2.13.0 |
| Load generator | `scripts/obs_load.py` (`load`, `faults`, `compare`, `overhead`) |

What is traced:

- **Load generator** (`rigforge-loadgen`): a root span per job (`upload and
  process`), an `upload` span, and one `PUT part` span per part. It sends a
  `traceparent` on every request, so the browser-side upload and the server
  share one trace.
- **Go api** (`rigforge-api`): otelgin server spans, `s3 <Op>` client spans
  around every object-store call, `postgres <VERB>` spans from a pgx
  `QueryTracer`, and a `jobs publish` producer span around the Redis Streams
  `XADD`. The `XADD` carries the W3C `traceparent` and `tracestate` as stream
  fields.
- **Python worker** (`rigforge-worker`): a `dequeue` span that starts at the
  stream entry's timestamp, so it measures queue wait. Then a `process job`
  consumer span whose parent is the message's `traceparent`. Under that:
  `download source`, `transcode`, `extract pose`, `retarget`, `export gltf`,
  `upload outputs`, and one settle span named after the outcome (`success`,
  `retry`, `dead_letter`, `duplicate`, `dropped`). Retries, releases and
  dead-letter entries are written with the current context, so a retried job
  stays in the same trace.

Conventions (resource attributes, `app.stage`, Prometheus labels) are in
[docs/conventions.md](docs/conventions.md).

Reproduce:

```bash
make obs-up
worker/.venv/bin/python scripts/obs_load.py all   # load, faults, compare, overhead
```

Raw outputs used here:

| File | What it holds |
| --- | --- |
| `tmp/obs/load-20261207-151739.json` | 30-job load run |
| `tmp/obs/faults-20261207-152028.json` | fault injection (a–d) |
| `tmp/obs/compare-20261207-152150.json` | native vs container, 5 runs each |
| `tmp/obs/overhead-20261207-152735.json` | tracing on vs off, 10 jobs each |

## Criteria

| # | Criterion | Result | Evidence |
| --- | --- | --- | --- |
| 1 | One trace covers upload through glTF export, 5+ spans across Go and Python | **PASS** | 47 spans, 3 services, trace `c01bc1ca0bf46e2badced15ff8dc431e` |
| 2 | The same trace ID on both sides of Redis | **PASS** | worker `dequeue`/`process job` are children of the api's `jobs publish` in every load trace |
| 3 | The slowest span changes with the input | **FAIL** | `extract pose` was slowest in 30/30 load jobs (median 95% of work time) |
| 4 | Each fault shows up as a retry, error or dead letter | **PARTIAL** | a, b, c: yes; d (Redis restart): not in traces at all |
| 5 | Latency varies; min/median/p95 per stage | **PASS** | table below |
| 6 | The native vs container gap sits in specific spans | **PASS** | entirely in `extract pose`: 3.982 s vs 8.479 s median |
| 7 | Tracing overhead < 5% (median e2e, on vs off) | **PASS** | re-measured on a clean VM, 20 jobs each: on 8.969 s vs off 9.077 s median (−1.19%); 95% interval for the difference −0.277 to +0.238 s, permutation p = 0.52: no measurable overhead, and at most +2.6% |

### 1. One trace from upload to export

Trace `c01bc1ca0bf46e2badced15ff8dc431e` (load run, `short_360`): 47 spans
from `rigforge-loadgen`, `rigforge-api` and `rigforge-worker`. The trace runs
`upload` → `POST /api/uploads` → `s3 CreateMultipartUpload` → `PUT part` →
`POST /api/uploads/:id/complete` → `s3 CompleteMultipartUpload` → `postgres
INSERT` → `jobs publish` → `dequeue` → `process job` → `download source` →
`transcode` → `extract pose` → `retarget` → `export gltf` → `upload outputs` →
`success`.

![trace of a short clip](docs/observability/img/trace-load-short.png)

Every one of the 30 load jobs produced a trace with all three services. The
span count was 47 for short clips and 113 for the long `long_1080` trace
(`0a739d6cfa81cb163732f33d02781ac3`). Long clips have more spans because the
SSE endpoint re-reads the job from Postgres on every progress event.

Exported: `docs/observability/evidence/load-short_360-c01bc1ca….json`,
`load-long_1080-0a739d6c….json`, `first-cross-service-38b75cf1….json` (the
first end-to-end trace, 21 spans, before the load generator existed).

### 2. Same trace ID across Redis

The api's `jobs publish` span (PRODUCER) writes `traceparent` into the stream
entry. The worker's `process job` (CONSUMER) is created with that context as
its parent. In the screenshot above, `rigforge-worker dequeue` and `process
job` sit directly under `rigforge-api jobs publish`. This held for all 30 load
jobs and for retries: in the S3-reset trace (criterion 4c) the second
`dequeue` / `process job` pair is in the same trace as the first.

Unit coverage: `api/internal/job/redis_test.go`
(`TestEnqueueWritesTraceparentToStream`, real Redis) and
`worker/tests/test_telemetry.py` (trace joins across the message, survives the
Lua retry promotion, reaches the dead-letter entry, and with tracing off the
messages are unchanged).

### 3. Does the slowest span change with the input? No.

Ten clip shapes (short 2.6 s, medium 5.2 s, long 20.8 s at 360p–2160p), three
jobs each, concurrency 2. `extract pose` was the slowest span in **30 of 30**
jobs. Its share of the job's work time (download through upload outputs):
min 0.874, median 0.952, p95 0.985.

Resolution moves `transcode` and leaves pose alone. Duration moves pose.

| Clip | transcode median (s) | extract pose median (s) |
| --- | --- | --- |
| short 360 | 0.143 | 4.226 |
| short 720 | 0.249 | 4.335 |
| short 1080 | 0.284 | 4.504 |
| short 2160 | 0.502 | 4.403 |
| medium 360 | 0.161 | 8.297 |
| medium 720 | 0.353 | 8.329 |
| medium 1080 | 0.436 | 8.352 |
| long 360 | 0.462 | 33.322 |
| long 720 | 1.155 | 32.859 |
| long 1080 | 1.622 | 33.436 |

Even with 300 ms of injected S3 latency (fault c1), pose stayed slowest. The
slowest span only changed under faults: `download source` (25.51 s) in the
S3-reset trace, and `transcode` / `download` for the corrupt inputs, which
fail in milliseconds. For valid input the answer is one stage, every time,
so this criterion fails as written.

This is the pipeline's design, not a gap in the instrumentation. Pose
inference is a CPU-bound ML model run once per frame, so its cost is set by
the frame count. Every other stage is I/O or arithmetic on a few kilobytes
of landmarks. That leaves little for the slowest span to vary with across
inputs. What this pipeline offers observability is fault detection
(criterion 4 and the Phase 2 alerts), the async boundary that one trace
spans across Redis (criteria 1 and 2), and the container-gap investigation
([docs/observability/container-gap.md](docs/observability/container-gap.md)).
It does not offer a different bottleneck per input.

### 4. Faults

| Fault | How | What the trace shows | Visible? |
| --- | --- | --- | --- |
| a. random bytes | `garbage.mp4` | `dead_letter` settle span; job `failed` on attempt 1 with "the uploaded file is not a readable video" (`5a97d1f92f724c79e5e13a139d7b2556`) | yes |
| a. truncated file | first 40% of `medium_720` | same outcome (`ff0825a5db2e931e5896733f3bce0c1c`) | yes |
| b. worker SIGKILL mid-job | `docker kill` on the consumer that owns the pending entry, during `extract pose` | a 20.40 s `dequeue` span (the visibility timeout) and `rigforge.job.reclaimed=true` on the second worker's `process job`. Job finished `done`, attempt 1, 54.21 s e2e (`25dc3b34d1c2751acb69a3a8a9f28e94`). **None of the killed worker's spans arrived.** | yes, indirectly |
| c1. S3 +300 ms ±100 ms | toxiproxy `latency` on the worker's S3 path | `download source` 0.40–0.41 s (normally 0.003–0.016 s), `upload outputs` 2.25–2.61 s (normally 0.015–0.040 s) over 3 jobs | yes |
| c2. S3 connection resets | toxiproxy `reset_peer`, healed after the first failure | `download source` errored after 25.51 s with `ConnectionClosedError`; `retry` span; second attempt 5.43 s later succeeded. Outcomes `['retry','success']`, 35.43 s e2e (`b8336f4435a29681d4ea14020d39ec06`) | yes |
| d. Redis restart | `docker restart rigforge-redis-1` while `medium_720` was in `extract pose` | 3/3 jobs `done`, no reclaim, no error span (`de539c43b6a76008160e885be4440a7a`). The only trace of it is a worker log line, `WARNING rigforge.db could not publish job event`. | **no** |

![S3 reset trace](docs/observability/img/trace-s3-reset-retry.png)
![worker killed trace](docs/observability/img/trace-worker-killed.png)

Dead-letter stream after the fault run: 3 entries. That is the two corrupt
inputs plus one entry from an earlier session. The pipeline behaved correctly
in every case. The traces made a, b and c explainable. They gave no signal
for d.

### 5. Latency per stage (30 jobs)

All 30 jobs `done`, 0 failed, wall time 236.92 s. Server-side e2e (job
created → done): min 4.373 s, median 8.682 s, p95 35.151 s, max 35.391 s.

| Stage | min (s) | median (s) | p95 (s) |
| --- | --- | --- | --- |
| upload (client, all parts + complete) | 0.017 | 0.024 | 0.054 |
| dequeue (queue wait) | 0.000 | 0.001 | 0.002 |
| download source | 0.003 | 0.004 | 0.013 |
| transcode | 0.097 | 0.433 | 1.622 |
| extract pose | 4.198 | 8.301 | 33.436 |
| retarget | 0.004 | 0.005 | 0.008 |
| export gltf | 0.003 | 0.005 | 0.018 |
| upload outputs | 0.015 | 0.019 | 0.034 |

p95 is nearest-rank.

### 6. Native vs container

The same `medium_720` clip ran 5 times through `rigforge-worker run` on the
host and 5 times in the `rigforge-worker` image. Runs alternated. Both
exported to the same Collector.

| Span | native median (s) | container median (s) |
| --- | --- | --- |
| run local (total) | 4.299 | 8.822 |
| extract pose | 3.982 | 8.479 |
| transcode | 0.349 | 0.312 |
| retarget | 0.005 | 0.005 |
| export gltf | 0.006 | 0.006 |

Native totals: 5.17, 4.21, 4.51, 4.22, 4.30 s. Container: 8.82, 8.87, 8.80,
8.74, 8.83 s. The repo notes quoted 3.9 s vs 8.2 s, the same shape. The
4.52 s gap is 4.50 s of `extract pose`. Transcode is no slower in the
container. Median traces exported as
`compare-native-9646ff22….json` and `compare-container-29a8b82b….json`.

The container runs at 8.48 s for pose, the same as the load run's
`medium_720` pose median (8.329 s). The load numbers above all carry this gap.

### 7. Tracing overhead

`medium_720`, sequential. Four alternating blocks of 5 jobs (off, on, off,
on). Each block recreated the api and worker with `OTEL_SDK_DISABLED` set
accordingly and ran one warm-up job first.

| | n | min (s) | median (s) | p95 (s) |
| --- | --- | --- | --- | --- |
| tracing off | 10 | 8.663 | 9.776 | 15.059 |
| tracing on | 10 | 8.885 | 9.172 | 11.363 |

The medians put tracing on 6.18% *faster*. That is noise, not a speed-up:
the off samples ranged 8.66–15.06 s, a spread far wider than any plausible
span-export cost. Off-run minimum vs on-run minimum is 8.663 s vs 8.885 s.
That first run could not put a number on the overhead, so it was repeated.

**Re-measured (2026-12-08, clean VM).** Same clip and method, but 8
alternating blocks of 5 (20 jobs per side), on a VM with nothing else
running. Profiling was off in both blocks (`PYROSCOPE_SERVER_ADDRESS=`), so
the only difference is `OTEL_SDK_DISABLED`: traces, metrics and log export
together. The run also tests the difference against noise by resampling
the measured jobs: a bootstrap 95% interval for median(on) − median(off), and
a permutation test
([evidence/phase3/overhead-20261208-015550.json](docs/observability/evidence/phase3/overhead-20261208-015550.json)):

| | n | min (s) | median (s) | middle half (s) | max (s) |
| --- | --- | --- | --- | --- | --- |
| OTEL off | 20 | 8.631 | 9.077 | 8.865–9.248 | 10.289 |
| OTEL on | 20 | 8.523 | 8.969 | 8.802–9.230 | 9.801 |

Median difference on − off: −0.108 s (−1.19%). 95% interval: −0.277 s to
+0.238 s. Permutation p = 0.52. **The difference is not distinguishable
from noise.** The interval bounds the overhead at +0.238 s, which is +2.6%
of the off median, at 95% confidence. That is under the 5% criterion, so it
passes on a measured bound rather than on "too noisy to tell". With a
clean VM the spread fell from 6.4 s (Phase 1, off) to 1.7 s, which is what
made the bound tight enough to state.

## Verdict: THICK ENOUGH

The pipeline produces one connected trace per job across three services and
a queue. Retries stay in their trace. Corrupt input lands in a dead-letter
span, and S3 trouble shows up as stage latency and an error span. That is the
structure an observability story needs. It fails criterion 3, but in a way
that is itself a finding: valid input always spends 87–99% of its work time
in one stage. Pose cost scales with clip duration, not resolution, and in
containers that stage is twice as slow. The gaps that remain are the classic
reasons traces alone are not enough. A killed process loses its buffered
spans, an SDK retries inside one span, and an infrastructure restart that
produces no failed request leaves no trace at all. Each is something
metrics, logs or profiles should catch, which is what Phase 2 is for. Seven
criteria: five pass (one of them noise-limited), one partial, one fail. (After
Phase 2 and the clean-VM re-measurement: six pass, one fail; see below.)

Real problems the traces exposed:

1. **Pose is the job.** `extract pose` is the slowest span in 30/30 jobs and
   a median 95% of work time. It is linear in clip length (~4.2 s / 8.3 s /
   33 s for 2.6 s / 5.2 s / 20.8 s clips) and flat across 360p–2160p. Any
   latency work that is not about pose is noise.
2. **The container is 2× slower, and only in pose.** 8.479 s vs 3.982 s
   median for the same clip; transcode, retarget and export are equal. That
   points at the inference runtime in the container, not I/O or ffmpeg.
3. **A SIGKILLed worker loses its spans.** The batch span processor buffers
   spans in memory, so the killed attempt's `process job` and `extract pose`
   never reached Tempo. The trace shows only the symptom: a 20.40 s `dequeue`
   span (the 20 s visibility timeout) and `reclaimed=true`.
4. **SDK retries hide inside one span.** With connection resets, `download
   source` took 25.51 s before failing. The worker's boto3 client is set to
   `max_attempts: 5` in standard retry mode, and none of those attempts are
   visible. Then the app-level retry added 5.43 s of backoff. A `short_720`
   job, 4.581 s median in the load run, took 35.43 s.
5. **A Redis restart is invisible.** No span errored and no job failed. The
   only evidence was one WARNING log line about a lost job event. That needs
   a metric or an alert on stream health, not a trace.
6. **Traces arrive in pieces.** The analysis of the truncated-video trace
   ran before the api's batch exporter flushed. It saw 8 spans from 2
   services, and a later fetch of the same trace had 33 spans from 3. Anyone
   reading a trace seconds after a failure can see an incomplete picture.

## Caveats

- One machine, Docker Desktop, concurrency 2. The latencies are this setup's,
  not production's (R2 over the internet would move download and upload).
- p95 over 3 samples per clip is the maximum.
- The fault runs used shortened backoff (`5,10,20` s) and visibility timeout
  (20 s) so they finish in minutes; production defaults are longer.
- The load generator's status polling during fault runs adds
  `GET /api/jobs/:id` spans to those traces. They are noise in the trace
  view, not part of the pipeline.

## Phase 2 rerun (2026-12-08)

Phase 2 added metrics, logs, profiles, alerts, dashboards and autoscaling
(see the README's Observability section). The load and fault runs were
then repeated on the finished stack: same scripts, same clips.

Between the two phases, Docker Desktop restarted its VM: an engine update,
29.9.3 to 29.10.1, and a resize from 7.75 to 14 GiB. The Phase 1 runs and the first
container-gap runs had shared the VM with another project's cluster, with
swap full at times. For this rerun that cluster was stopped, and the VM
had 12.3 GiB free and 23 MiB of swap in use
([evidence/phase2/vm-state.txt](docs/observability/evidence/phase2/vm-state.txt)).

Raw outputs, committed:
[load](docs/observability/evidence/phase2/load-20261207-230827.json),
[faults](docs/observability/evidence/phase2/faults-20261207-231112.json),
[native vs container](docs/observability/evidence/container-gap/compare-clean-20261207-230237.json).

| | Phase 1 | Phase 2 rerun |
| --- | --- | --- |
| load: jobs done / failed | 30 / 0 | 30 / 0 |
| load: wall time | 236.92 s | 235.36 s |
| load: e2e min / median / p95 | 4.373 / 8.682 / 35.151 s | 4.505 / 8.751 / 34.377 s |
| pose slowest span | 30/30, median share 0.952 | 30/30, median share 0.948 |
| native vs container, total (median of 5) | 4.299 vs 8.822 s | 4.26–4.34 vs 8.71–8.89 s (ranges) |

The clean VM reproduces Phase 1 to within about 1%. So the Phase 1
numbers were not distorted by the busy VM. Stage medians from the rerun:
transcode 0.432 s, extract pose 8.391 s, every other stage under 0.03 s.

Faults, rerun:

| Fault | Outcome | Phase 2 signal beyond the trace |
| --- | --- | --- |
| a. garbage and truncated video | both `failed`, `dead_letter` on attempt 1 | **RigforgeDeadLetters** firing at 04:08:37 UTC, the evaluation after the second dead letter; routed to Alertmanager under `owner=rigforge-pipeline` |
| b. worker SIGKILL during pose | `done`, `reclaimed=true`, 20.29 s `dequeue` (visibility timeout), 52.81 s e2e | the killed attempt's spans are still lost (same as Phase 1) |
| c1. S3 +300 ms | 3/3 `done`; `download` 0.404–0.418 s, `upload outputs` 2.491–2.608 s | stage p95 on the overview dashboard |
| c2. S3 connection resets | `retry` then `success`; `download` errored after 14.74 s; 24.98 s e2e | `rigforge_jobs_total{outcome="retry"}` |
| d. Redis restart during pose | 3/3 `done`, no reclaim | **RigforgeRedisRestarted** firing at 04:10:37 UTC, 7 s after the restart (04:10:30) |

Criterion 4 (each fault visible) now passes for every fault. That
includes the Redis restart, which Phase 1 could not see at all.

![firing alerts](docs/observability/img/alert-firing.png)

What Phase 2 did not fix:

- A SIGKILLed worker still loses its buffered spans. Metrics show the
  reclaim, through queue wait p95 and `reclaimed`. The killed attempt's
  own work stays invisible.
- SDK retries inside `download source` are still one span. In this run
  the reset case took 14.74 s before the app-level retry, against 25.51 s
  in Phase 1.
- Traces can still be read before every exporter has flushed.

## Follow-up before merging (2026-12-08)

Three open items from above were closed on a clean VM: the other project's
cluster stopped, 12.3 GiB available
([evidence/phase3/vm-state.txt](docs/observability/evidence/phase3/vm-state.txt)).

- **Criterion 6, root cause.** The native vs container gap is the M4's SME2
  matrix unit. Natively, MediaPipe's XNNPACK uses it through KleidiAI
  kernels. Docker Desktop's Linux kernel is built without SVE/SME, so the
  container falls back to NEON. Hiding SME from a native process reproduces
  the container's speed: 51.1–51.5 vs 49.8–50.5 ms per frame, 5 runs each.
  Details, profiles and what production machines would see:
  [container-gap.md](docs/observability/container-gap.md#root-cause-sme2).
- **Criterion 7, measured.** No measurable tracing overhead: −1.19%, 95%
  interval −0.277 to +0.238 s, p = 0.52, 20 jobs per side (section 7 above).
- **"SDK retries hide inside one span" (problem 4).** The worker now
  records botocore's attempts on the stage span (`rigforge.s3.attempts`,
  `rigforge.s3.retries`, `rigforge.s3.max_attempt`) and adds an
  `s3.attempt_failed` event per failed attempt
  ([docs/conventions.md](docs/conventions.md)). Covered by a test against a
  local S3 stand-in that answers 503. Seen in a fault run on 2026-12-08
  (toxiproxy resetting 50% or 80% of object-storage connections, 6 jobs):
  3 jobs show retries on `download source`, one of them a 2.35 s download
  with 3 attempts in a job that never failed. The call that did fail made 6
  attempts, not the 5 assumed in problem 4: the client was already in
  standard mode, but in a client `Config`, `max_attempts: 5` counts
  retries. It now sets `total_max_attempts: 5`, and a re-run on 2026-12-09
  with every connection reset stopped each download call at 5 attempts
  ([evidence/phase3/s3retry](docs/observability/evidence/phase3/s3retry/README.md)).

Verdict after the follow-up: six of seven criteria pass. Criterion 3 still
fails as written, for the reason given under it.
