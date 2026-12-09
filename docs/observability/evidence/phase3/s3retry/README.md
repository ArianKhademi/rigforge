# Object-storage fault: botocore retries on the stage spans (2026-12-08)

The first real fault run for the `rigforge.s3.*` attributes and `s3.attempt_failed`
events added before the merge (`worker/rigforge_worker/storage.py`); until now only
the unit test in `worker/tests/test_storage.py` had exercised them.

## Setup

- `make obs-up` at `0b66c09` plus this change (worker image built from the tree),
  two workers, object storage through toxiproxy as in the earlier fault runs.
- Fault: toxiproxy `reset_peer` (timeout 0) with `toxicity` p on the MinIO proxy,
  so each connection, existing or new, is reset with probability p. botocore
  opens a new connection for its next attempt, which draws again. Pooled
  connections that drew "no reset" keep working, so a job sees a retry only
  when its storage call lands on a reset connection.
- `worker/.venv/bin/python scripts/obs_load.py s3retry --runs 3 --toxicity 0.5`, then
  the same with `--toxicity 0.8`; the `short_720` clip each time.
- Docker VM (Docker Desktop 29.10.1, 13,958 MiB): 4,687 MiB available and
  438 of 1,024 MiB swap used at 14:52 UTC before the stack started; 3,383 MiB
  available and 710 MiB swap used after the runs. Signalyard's kind node,
  Supabase (Resolve) and Splatbox containers were running idle alongside.
  Times are not compared with anything here; the run is about what the trace
  records.

## Results

| trace | p | job | stage span | calls | attempts | retries | max attempt | `s3.attempt_failed` events |
|---|---|---|---|---|---|---|---|---|
| `e688749c…` | 0.5 | done, 1 job attempt | download source (0.358 s) | 1 | 2 | 1 | 2 | GetObject, ConnectionClosedError (attempt 1) |
| `ce46ddb0…`, `d24ff8b7…` | 0.5 | done, 1 job attempt | all | n | n | 0 | 1 | none (no reset hit) |
| `d831c5f3…` | 0.8 | done, 1 job attempt | download source (2.345 s) | 1 | 3 | 2 | 3 | GetObject, ConnectionClosedError (attempts 1, 2) |
| `afcbd3bb…` | 0.8 | done after a job-level retry (`retry`, `success`) | download source, job attempt 1 (17.343 s, error) | 1 | 6 | 5 | 6 | GetObject, ConnectionClosedError (attempts 1–6) |
| | | | download source, job attempt 2 (0.931 s) | 1 | 3 | 2 | 3 | attempts 1, 2 |
| `e874fc45…` | 0.8 | done, 1 job attempt | all | n | n | 0 | 1 | none |

`upload outputs` made 4 calls with 4 attempts in every job: its connections came
from the pool after the download had found working ones.

- Without the attributes, `d831c5f3…` would show a 2.3 s download (the normal one is
  0.003–0.016 s) and nothing else; the job never failed.
- `afcbd3bb…` answers the open question in THICKNESS_REPORT finding 4 ("none of
  those attempts are visible"): the failed call made **6** HTTP attempts, not 5.
  botocore reads `retries={"max_attempts": 5}` in a client `Config` as the number
  of retries and sets `total_max_attempts = 6` (botocore 1.43.108,
  `botocore/args.py`); only `AWS_MAX_ATTEMPTS` and the config file count the first
  attempt. The client was in standard mode already (its resolved config was
  `{'mode': 'standard', 'total_max_attempts': 6}`), so the extra attempt was
  not legacy mode. The follow-up below sets the budget explicitly.

TraceQL `{ span.rigforge.s3.retries > 0 }` over the last 15 minutes in Tempo
returned exactly the three traces with retries (`d831c5f3…` 2, `afcbd3bb…` 5 and 2,
`e688749c…` 1) and none of the three without.

Tempo's JSON gives int attributes as strings (`"6"`); they are ints on the span.

## Follow-up: an explicit attempt budget (2026-12-09)

The storage client now sets `retries={"mode": "standard", "total_max_attempts": 5}`
(`TOTAL_ATTEMPTS` in `storage.py`): at most 5 HTTP attempts per call, the first
request included, with standard mode's random backoff (up to 1, 2, 4, 8 s)
between them. `total_max_attempts` counts the first request in a client
`Config`; `max_attempts` there would count only retries, in any mode.

- `make obs-up` at `69b4b7f` plus this change, without Grafana (another app held
  port 3000; nothing here needs it). Docker VM (Docker Desktop 29.10.1,
  13,958 MiB): 3,953 MiB available and 565 of 1,024 MiB swap used after the runs,
  Signalyard's kind node and open-webui running alongside.
- `obs_load.py s3retry --runs 1 --toxicity 1.0`: every object-storage connection
  reset, so every call fails.

| trace | job | stage span | calls | attempts | retries | max attempt | `s3.attempt_failed` events |
|---|---|---|---|---|---|---|---|
| `606c0cf9…` | dead-lettered (`retry`, `retry`, `dead_letter`) | download source, job attempt 1 (12.570 s, error) | 1 | 5 | 4 | 5 | GetObject, ConnectionClosedError (attempts 1–5) |
| | | job attempt 2 (9.333 s, error) | 1 | 5 | 4 | 5 | attempts 1–5 |
| | | job attempt 3 (5.217 s, error) | 1 | 5 | 4 | 5 | attempts 1–5 |

Each call stopped at 5 attempts, as set; the job-level retry then took over and
dead-lettered the job after its third attempt. TraceQL
`{ span.rigforge.s3.max_attempt = 5 }` over the last hour returned only this
trace. A run at `--toxicity 0.9` just before (3 jobs) hit only single retries:
once a pooled connection survives the draw, later calls reuse it.

The unit tests in `worker/tests/test_storage.py` check the same budget against
a local S3 stand-in: the client's retry config, and a download that fails every
time stopping after `TOTAL_ATTEMPTS` requests.

## Files

- `s3retry-20261208-095346.json`, `s3retry-20261208-095441.json`: the script's
  output (per job: status, attempts, stages, storage spans with their events).
- `s3retry-20261209-173754.json`, `trace-606c0cf9c4d26a2492a5fecceb05a5a4.json`:
  the follow-up run and its trace.
- `trace-<id>.json`: every span of the three traces with retries, from Tempo.
- `../s3-retry-trace-anonymous-explore.jpg`: `d831c5f3…` in Grafana Explore as the
  anonymous Viewer, `download source` expanded: the span attributes and both events.
- `../trace-to-logs-anonymous-explore.jpg`: the same span's "Logs for this span"
  link, opened as the anonymous Viewer: Loki, 3 worker lines with that trace id.

## Grafana: Explore for the anonymous Viewer

`GF_USERS_VIEWERS_CAN_EDIT=true` on Grafana 13.0.14 (`grafana server -v`: commit
5950a95f). Compared with the same image without it, side by side on this machine:

| | flag off (port 3001) | flag on (the stack) |
|---|---|---|
| `GET /explore`, anonymous | 302 to the login page | 200 |
| anonymous permissions (`/api/access-control/user/permissions`) | 25 actions | the same 25 plus `datasources:explore` |

With the flag on, the anonymous visitor still got 403 for saving a dashboard,
creating a data source, an annotation, a folder, an alert rule or a service
account, reading admin settings, and listing the org's users. It could already
query every data source before (`datasources:query`, which the dashboards need), so
Explore lets it ask new questions of data it could already read, and nothing more.
