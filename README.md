# Rigforge

[![CI](https://github.com/ArianKhademi/rigforge/actions/workflows/ci.yml/badge.svg)](https://github.com/ArianKhademi/rigforge/actions/workflows/ci.yml)

Upload a video of a person moving; get back a glTF motion asset you can preview on a character and export.

Rigforge is a small but complete pipeline: a Go / Gin api that takes multi-gigabyte uploads straight into S3-compatible storage (Cloudflare R2, or MinIO locally) through presigned URLs, Python workers on a Redis Streams job queue that transcode the video, extract the pose and retarget it onto a rigged skeleton, and a React / TypeScript app to upload, browse, preview and export the result. It runs on docker-compose and on Kubernetes. A self-hosted instance runs on demand at `https://rigforge.khademi.tech`: a single-node Kubernetes (k3s) cluster in a Lima VM on a Mac mini, published through a Cloudflare Tunnel. It is not a cloud deployment ([details](#self-hosted-on-demand-single-node-k3s-in-a-lima-vm)).

![The motion playing on the default character next to the source video](docs/screenshots/preview.gif)

*Left: `motion.glb` produced by the pipeline, playing in the browser on the bundled mannequin. Right: the source clip. Both are driven by one clock. Recorded from the running app by [`web/e2e/docs.spec.ts`](web/e2e/docs.spec.ts).*

**Stack:** Go 1.26, Gin, jwkit, PostgreSQL, Redis Streams, Python 3.11, ffmpeg, MediaPipe Pose Landmarker, React 18, TypeScript, react-three-fiber, Docker, Kubernetes (kind, k3s).

## Contents

- [Quick start](#quick-start)
- [Architecture](#architecture)
- [Resumable uploads](#resumable-uploads)
- [The job queue](#the-job-queue)
- [The video worker](#the-video-worker)
- [The web app](#the-web-app)
- [Kubernetes](#kubernetes)
- [Observability](#observability)
- [Tests](#tests)
- [Measured numbers](#measured-numbers)
- [Limitations](#limitations)
- [Development notes](#development-notes)

## Quick start

Needs Docker. Everything else runs in containers.

```bash
git clone https://github.com/ArianKhademi/rigforge && cd rigforge
make dev            # build and start the whole stack
open http://localhost:8081
```

Sign in with any name (see [auth](#auth)), drop `docs/samples/power_jump.mp4` on the upload page and press **Create motion**.

| Command | What it does |
| --- | --- |
| `make dev` | the whole stack on docker-compose (web on :8081, api on :8080, MinIO on :9000) |
| `make test` | every unit and integration suite (starts Postgres, Redis and MinIO) |
| `make e2e` | Playwright against the full stack |
| `make resume-test` | the 2 GB resumable-upload test, [`scripts/upload_resume_test.sh`](scripts/upload_resume_test.sh) |
| `make deploy-kind` | create a local Kubernetes cluster and deploy everything to it |
| `make hosted-up` | the same on the self-hosted single-node Kubernetes (k3s) cluster in a Lima VM on this Mac, published through a Cloudflare Tunnel; `make hosted-down` turns it off |
| `make help` | the rest |

For native development (`make setup`, then run the api, worker and Vite dev server against `make infra`) see [docs/architecture.md](docs/architecture.md#running-natively).

## Architecture

```mermaid
flowchart LR
    B["Browser<br/>React app"]
    subgraph cluster["docker-compose / Kubernetes"]
        API["api ×2<br/>Go / Gin"]
        W["worker ×2<br/>Python"]
        R[("Redis<br/>jobs stream")]
        PG[("Postgres<br/>uploads, parts,<br/>assets, jobs")]
        ISS["dev issuer<br/>RS256 + JWKS"]
    end
    S3[("R2 / MinIO<br/>bucket")]

    B -- "JWT, JSON" --> API
    B -- "PUT parts, GET outputs<br/>(presigned URLs)" --> S3
    API -- "create / complete / abort<br/>multipart, sign URLs" --> S3
    API --> PG
    API -- "XADD job" --> R
    API -. "JWKS" .-> ISS
    R -- "XREADGROUP" --> W
    W -- "job + asset rows" --> PG
    W -- "source in, outputs out" --> S3
    W -. "pub/sub: job changed" .-> API
```

The api never touches video bytes. It hands the browser presigned URLs, and the browser sends the file to the bucket itself; the api only keeps the bookkeeping (which parts exist) and completes the upload. The browser never holds bucket credentials.

### Request flow for an upload

```mermaid
sequenceDiagram
    participant B as Browser
    participant A as api
    participant S as Bucket (R2 / MinIO)
    participant Q as Redis
    participant W as Worker

    B->>A: POST /api/uploads {filename, size, contentType}
    A->>S: CreateMultipartUpload
    A-->>B: {uploadId, partSize: 64 MiB, partCount}
    loop 4 parts at a time
        B->>A: POST /api/uploads/{id}/parts {partNumbers}
        A-->>B: presigned PUT URLs (15 min)
        B->>S: PUT part bytes
        S-->>B: ETag
        B->>A: PUT /api/uploads/{id}/parts/{n} {etag}
    end
    Note over B,A: after a crash or reload: POST /api/uploads/{id}/reconcile<br/>returns the parts the server has, and only the rest are sent
    B->>A: POST /api/uploads/{id}/complete {characterId}
    A->>S: CompleteMultipartUpload, then HeadObject (verify size)
    A->>A: one transaction: upload completed, asset row, job row
    A->>Q: XADD jobs {jobId, assetId, type, attempt}
    A-->>B: {assetId, jobId}
    Q->>W: XREADGROUP
    W->>S: download source, upload motion.glb / .bvh / preview / poster
    B->>A: GET /api/jobs/{id}/events (SSE) until done
```

More detail on every component, the data model and the reasoning behind the choices: [docs/architecture.md](docs/architecture.md).

### Auth

Every `/api/*` route except `/api/health` requires an RS256 JWT. Verification is done by [jwkit](https://github.com/ArianKhademi/jwkit), the owner's own JWT library: it fetches the issuer's JWKS (cached, refetched with a rate limit when a token names an unknown key id), allows only RS256/ES256 rather than trusting the token's `alg` header, binds each key to one algorithm, and checks issuer, audience and expiry in a fixed order. A rejected request gets a 401 whose `WWW-Authenticate` header names the failed check (`ErrExpired`, `ErrBadSignature`, ...) while the body stays generic. The user is the `sub` claim and every upload, asset, job and character is scoped to it; someone else's id is a 404, not a 403.

Tokens come from a tiny dev issuer in this repo ([`api/cmd/issuer`](api/cmd/issuer/main.go)) so the verification path is real without an external identity provider. It signs a token for any name it is given, so it is for demos only: point `JWT_JWKS_URL`, `JWT_ISSUER` and `JWT_AUDIENCE` at a real IdP to replace it.

## Resumable uploads

Files are cut into 64 MiB parts (R2 requires equal parts except the last, minimum 5 MiB). The client uploads four parts at a time with per-part retry and backoff, reports each part's ETag, and persists the upload id so that a reload, a crash or a dropped connection resumes instead of starting over.

What makes it resumable is that the **server's part list is the source of truth**. On resume the client calls `POST /api/uploads/{id}/reconcile`. The api asks the bucket which parts it actually holds, adopts any that arrived but were never reported (the client died between the PUT and the ETag report), and returns the list. The client sends only what is missing. Local storage remembers nothing but the upload id.

Other details worth knowing:

- `complete` is idempotent: a retry after a lost response returns the same asset and job. If the bucket completed but the database write did not, the retry notices and carries on.
- After completing, the api `HEAD`s the object and compares its size to the size the client declared.
- A reaper aborts uploads idle for 24 hours, so unfinished parts do not sit in the bucket (and on the bill) forever.
- The engine ([`web/src/upload/`](web/src/upload/)) has no browser dependencies. The web app runs it with a `File`, XHR and `localStorage`; the CLI ([`web/scripts/upload-cli.ts`](web/scripts/upload-cli.ts)) runs the same class with a file on disk, `fetch` and a JSON file.

### The 2 GB test

[`scripts/upload_resume_test.sh`](scripts/upload_resume_test.sh) generates a 2.1 GiB video, starts uploading it, kills the client with `SIGKILL` at about half way, restarts it, and then checks **from the bucket's own part list** (ETag and LastModified per part, before and after) that nothing was sent twice. The log of the run on this repo, [`docs/upload_resume_test.log`](docs/upload_resume_test.log):

```text
file:    tmp/resume-test/big_2254857830.mov
size:    2255235452 bytes (2.100 GiB, 2.255 GB)

-- run 1: upload, to be killed at ~50% --
plan:    34 parts of 67108864 bytes (64 MiB), last part 40642940 bytes
sent SIGKILL to the client (pid 91258) when the server had recorded 19 of 34 parts
client exit status: 137 (killed by signal 9); no client process left
  PUTs the client had finished:        19 parts
  PUTs in flight when it was killed:   [20,21,22,23]
bucket part list before restart: 19 of 34 parts, 1275068416 bytes (19 recorded by the api)

-- run 2: restart the client --
  parts found on the server and skipped: [1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19]
  parts PUT by run 2:                    [20,21,22,23,24,25,26,27,28,29,30,31,32,33,34]
bucket part list after restart:  34 of 34 parts, 2255235452 bytes

-- checks --
parts completed before the kill:              19
of those, re-sent after the restart:          0  []
parts whose ETag or LastModified changed:     0  []
parts missing before the restart:             15
parts sent after the restart:                 15
bytes in the bucket vs file size:             2255235452 = 2255235452
part ETag = MD5 of the file's bytes:          34 of 34 match

RESULT: PASS
```

The same test against the Kubernetes deployment: [`docs/upload_resume_test_kind.log`](docs/upload_resume_test_kind.log) (20 parts before the kill, 0 re-sent, 14 sent after).

The same test against a real **Cloudflare R2** bucket, from this machine over a home connection: [`docs/upload_resume_test_r2.log`](docs/upload_resume_test_r2.log). Killed at exactly 17 of 34 parts, 0 re-sent, 17 sent after the restart, and R2's part ETags turned out to be MD5s as well, so all 34 matched the file's bytes. The run took 6 min 25 s, almost all of it upload time (about 6 MB/s); the api, client and checks are the same as on MinIO. (The MinIO run above is kept because it is what `make resume-test` reproduces without an R2 account; [docs/r2-setup.md](docs/r2-setup.md) is the R2 path.)

### In the browser

The same thing with a 380 MiB, six-part file, recorded by the Playwright test [`web/e2e/resume.spec.ts`](web/e2e/resume.spec.ts). The test cuts the connection for parts 4 to 6 and asserts that after resuming exactly those three parts reach the bucket.

| 1. Uploading | 2. Connection cut | 3. Resumed |
| --- | --- | --- |
| ![Upload in progress](docs/screenshots/resume-1-uploading.png) | ![Connection lost with 3 of 6 parts uploaded](docs/screenshots/resume-2-connection-lost.png) | ![Resumed, 3 parts not sent again](docs/screenshots/resume-3-resumed.png) |

The part list from the api at step 2 (`GET /api/uploads/{id}?storage=true`), saved by the test as [`docs/screenshots/resume-part-list.json`](docs/screenshots/resume-part-list.json): `parts` is what the api recorded, `storageParts` is what the bucket reports.

```json
{
  "status": "uploading",
  "partSize": 67108864,
  "partCount": 6,
  "parts": [
    { "partNumber": 1, "etag": "…", "recordedAt": "…" },
    { "partNumber": 2, "etag": "…", "recordedAt": "…" },
    { "partNumber": 3, "etag": "…", "recordedAt": "…" }
  ],
  "storageParts": [
    { "partNumber": 1, "etag": "…", "size": 67108864, "lastModified": "…" },
    { "partNumber": 2, "etag": "…", "size": 67108864, "lastModified": "…" },
    { "partNumber": 3, "etag": "…", "size": 67108864, "lastModified": "…" }
  ]
}
```

A second test reloads the page mid-upload, picks the same file again and checks that the upload continues from the server's part list.

## The job queue

Jobs go on a Redis stream, `jobs`, read by the consumer group `workers`. Redis Streams rather than Celery or RQ, because a consumer group already tracks who owns each message and for how long, and the rest (retries, backoff, dead-lettering, reclaiming) is about 250 lines in [`worker/rigforge_worker/queue.py`](worker/rigforge_worker/queue.py) that can be read top to bottom.

```mermaid
stateDiagram-v2
    [*] --> queued: job row committed, XADD
    queued --> transcoding: XREADGROUP
    transcoding --> extracting
    extracting --> writing
    writing --> uploading
    uploading --> done: XACK + XDEL
    done --> [*]

    transcoding --> retry_wait: transient failure
    extracting --> retry_wait: transient failure
    writing --> retry_wait: transient failure
    uploading --> retry_wait: transient failure
    retry_wait --> queued: backoff over, attempt + 1

    transcoding --> failed: permanent error or 3rd failure
    extracting --> failed: permanent error or 3rd failure
    writing --> failed: permanent error or 3rd failure
    uploading --> failed: permanent error or 3rd failure
    failed --> [*]

    note right of retry_wait
        in jobs#colon;delayed for 1 min, then 5 min
        (job row shows "queued" with retryAt)
    end note
    note right of failed
        message moved to jobs#colon;dead
        with the last error
    end note
```

| Key | Type | Purpose |
| --- | --- | --- |
| `jobs` | stream | outstanding jobs: `{jobId, assetId, type, attempt}` |
| `workers` | consumer group | ownership and the pending-entries list |
| `jobs:delayed` | sorted set | retries waiting out their backoff, scored by due time |
| `jobs:dead` | stream | jobs that will not be retried, with the last error |

- **Retries.** A failed attempt is re-enqueued as `attempt + 1` after a backoff from the schedule 1 min, 5 min, 15 min. A job is dead-lettered after 3 failed attempts, so with the default limit the 1 and 5 minute delays are the ones used; the third applies if `JOB_MAX_ATTEMPTS` is raised. Scheduling the retry and removing the failed delivery happen in one `MULTI`; moving a due retry back onto the stream is a Lua script, so several workers can promote concurrently without doubling a job.
- **Permanent errors** (not a video, no person in frame, unknown character) skip the retries and go straight to `jobs:dead`. Retrying cannot fix the input.
- **Crashed workers.** A worker heartbeats its message every 15 s. If it dies, the message stays pending; once it has been idle for the visibility timeout (60 s) another worker takes it over with `XAUTOCLAIM`. A message that keeps killing workers is dead-lettered after 5 deliveries.
- **Idempotency.** Delivery is at-least-once. Outputs go to fixed keys under `assets/{assetId}/`, and the worker checks the job row before starting, so a duplicate delivery overwrites the same files or is acknowledged without work.
- **Stranded jobs.** The job row is committed before the `XADD`. If the api dies in between, a dispatcher loop finds queued rows with no `enqueued_at` and enqueues them.
- **Progress.** The worker writes status and percent to the job row and publishes a pub/sub nudge; the api's SSE endpoint re-reads the row and forwards it. Postgres stays the single source of truth, and any api replica can serve any stream.

Both failure paths, for real, on the Kubernetes deployment ([`scripts/retry_demo.sh`](scripts/retry_demo.sh), transcript in [`docs/retry_demo.log`](docs/retry_demo.log)). Object storage is scaled to zero while a job starts; the job fails, waits its minute, and succeeds on attempt 2. Then a video with nobody in it is dead-lettered on attempt 1:

```text
-- A. transient failure: storage disappears, the job is retried and recovers --
  t+  1s  status=transcoding attempt=1/3 retryAt=- error=-
  (storage restored: scaling MinIO back to 1)
  t+ 17s  status=queued attempt=2/3 retryAt=2026-10-05T09:09:21.788334Z error=EndpointConnectionError: Could not connect to the endpoint URL: …
  t+ 77s  status=transcoding attempt=2/3 retryAt=- error=EndpointConnectionError: …
  t+ 86s  status=done attempt=2/3 retryAt=- error=-

-- B. permanent failure: a video with nobody in it goes to the dead-letter stream --
  t+  3s  status=failed attempt=1/3 retryAt=- error=no person was detected for most of the video (only 5 of 60 frames); …
dead-letter stream: XLEN jobs:dead went from 0 to 1
```

## The video worker

Per job ([`worker/rigforge_worker/pipeline.py`](worker/rigforge_worker/pipeline.py)):

1. **Download** the source from the bucket to a temp dir, streamed to disk.
2. **Transcode** with ffmpeg in one pass: a working copy (H.264, constant 30 fps, short side at most 720 px) and a 480 px preview with the moov atom up front, then a poster frame.
3. **Extract the pose** with MediaPipe Pose Landmarker in video mode: 33 world landmarks per frame, read from an ffmpeg pipe one frame at a time. Gaps shorter than 10 frames are interpolated; longer ones are recorded and the pose is held. The track is smoothed with a One Euro filter run forwards and backwards, which cancels the lag.
4. **Retarget** the landmarks onto the 17-joint Rigforge skeleton ([`worker/rig/rigforge_skeleton.json`](worker/rig/rigforge_skeleton.json)). All of the maths is in [`worker/rigforge_worker/retarget.py`](worker/rigforge_worker/retarget.py):
   - every joint gets a world-space *delta* rotation from its bind pose (identity in the T-pose);
   - the torso comes from full frames built from the hip and shoulder lines, limbs from the shortest-arc swing of the parent's rotation onto the observed bone direction;
   - local rotations follow as `inverse(world[parent]) * world[joint]`, which also handles characters whose bones have their own axes (anything exported from Blender);
   - a tilted camera is estimated from the frames where the performer stands tall and rotated out;
   - root motion: sideways travel from the hips in the image, height from the feet in the image, and the rest from the character's own leg pose so that planted feet stay on the floor.
5. **Write** `motion.glb` with a hand-written glTF 2.0 writer ([`gltf.py`](worker/rigforge_worker/gltf.py)): skeleton nodes, skin, one animation with a rotation sampler per joint and a hips translation sampler, and the character mesh when one was selected. Also `motion.bvh`.
6. **Upload** `motion.glb`, `motion.bvh`, `preview.mp4`, `poster.jpg` to `assets/{assetId}/`.

**Characters.** The default is a mannequin generated by a Blender Python script, [`worker/rig/make_default_character.py`](worker/rig/make_default_character.py), so its origin is reproducible and its licence is not in question. Users can upload their own GLB; the api accepts it only if its skin has exactly the 17 Rigforge joints with the right parents and a mesh bound to them, and says precisely what is wrong otherwise. A "skeleton only" option produces the animated skeleton without a mesh.

**Sample.** Input: [`docs/samples/power_jump.mp4`](docs/samples/power_jump.mp4), 5.2 s of a public-domain U.S. Army fitness clip ([source and licence](docs/samples/README.md)). Output, exactly as the pipeline wrote it: [`docs/samples/output/`](docs/samples/output/) (`motion.glb`, `motion.bvh`, `preview.mp4`, `poster.jpg`). The GIF at the top of this page shows the two side by side.

## The web app

| Browse | Upload |
| --- | --- |
| ![Asset grid](docs/screenshots/browse.png) | ![Upload form with character picker](docs/screenshots/upload-form.png) |

| Preview (skeleton shown) | Export |
| --- | --- |
| ![3D preview with skeleton](docs/screenshots/preview-skeleton.png) | ![Export page](docs/screenshots/export.png) |

- **Upload:** drag and drop, character picker (built-in or your own GLB), per-part and overall progress, pause, resume, cancel.
- **Browse:** the user's assets with poster, duration, status badge, retry count and the error text of failed jobs; search and sort on the server.
- **Preview:** `motion.glb` in a react-three-fiber scene with orbit controls, next to the source preview video. One clock drives both (the video is the master when it can play); play, pause, scrub, loop, skeleton overlay.
- **Export:** `motion.glb` and `motion.bvh` through presigned GET URLs that live for two minutes; re-run the job with another character; delete.

Job progress arrives over server-sent events, read with `fetch` so the token goes in a header rather than the URL. The layout holds at 390 px wide.

## Kubernetes

```bash
make deploy-kind      # about two minutes; prints http://localhost:8880
scripts/smoke_test.sh # pushes the sample clip through the deployment with curl
make kind-down
```

[`scripts/deploy_kind.sh`](scripts/deploy_kind.sh) creates a [kind](https://kind.sigs.k8s.io) cluster, builds the four images and loads them into it, generates throwaway secrets, applies [`deploy/k8s/overlays/kind`](deploy/k8s/overlays/kind) and waits for the rollout. Output from that deployment ([`docs/kind-get-pods.txt`](docs/kind-get-pods.txt)):

```text
$ kubectl get pods -n rigforge
NAME                       READY   STATUS    RESTARTS   AGE
api-698848985d-9z2gx       1/1     Running   0          2m33s
api-698848985d-h8gdk       1/1     Running   0          2m33s
issuer-d65949fcc-r4hr8     1/1     Running   0          2m33s
minio-5cdd5d699b-w2kdl     1/1     Running   0          2m33s
postgres-0                 1/1     Running   0          2m33s
redis-56b67dcb96-pp74g     1/1     Running   0          2m33s
traefik-858678c76c-zpcn8   1/1     Running   0          2m33s
web-5c6c8c5855-bqz8b       1/1     Running   0          2m33s
web-5c6c8c5855-h5ckl       1/1     Running   0          2m33s
worker-6fbbfcb9f-crftm     1/1     Running   0          2m33s
worker-6fbbfcb9f-rvjd9     1/1     Running   0          2m33s
```

If port 8880 or 9900 is taken on your machine, choose others when creating the cluster: `RIGFORGE_HTTP_PORT=8881 RIGFORGE_S3_PORT=9901 make deploy-kind`.

What is in the manifests ([`deploy/k8s/base`](deploy/k8s/base)):

- **api** ×2 and **worker** ×2 as separate Deployments, so they scale independently. Workers share one consumer group, so adding replicas adds throughput with no coordination.
- **Postgres** as a StatefulSet with a volume claim; **Redis** with a PVC and AOF, so queued jobs survive a restart.
- An **Ingress** routing `/api` to the api and everything else to the web app, one origin for the browser.
- Liveness and readiness probes everywhere (the worker has no port; it touches a file its probe checks), resource requests and limits, non-root containers with read-only root filesystems where the image allows it, a `preStop` delay on api and web for clean rollouts, and a 120 s termination grace period on workers so a job can finish.
- **Secrets** are generated by kustomize from git-ignored files; [`secret.env.example`](deploy/k8s/base/secret.env.example) is the template.
- The **kind overlay** adds MinIO (standing in for R2) and Traefik as the ingress controller. The **tunnel overlay** ([`deploy/k8s/overlays/tunnel`](deploy/k8s/overlays/tunnel)) is the self-hosted deployment below (one k3s node in a Lima VM): R2 as the bucket, the images from GHCR and a host-based Ingress with no certificate, because the cluster is published through a Cloudflare Tunnel: TLS terminates at Cloudflare's edge, `cloudflared` on the host carries the requests to the ingress, and the machine opens no ports. The [`production` overlay](deploy/k8s/overlays/production) (the same for an always-on VPS, with a Let's Encrypt certificate from cert-manager) is written but has not been run; [docs/production.md](docs/production.md) covers both.

### Self-hosted, on demand: single-node k3s in a Lima VM

```bash
make hosted-up        # a k3s VM on this machine running the newest images, smoke-tested; https://rigforge.khademi.tech while it runs
make hosted-status
make hosted-down      # stops the VM; the URL goes offline, the data stays
```

[`scripts/hosted.sh`](scripts/hosted.sh) creates a 4 CPU / 4 GB [Lima](https://lima-vm.io) VM from its `k3s` template, writes the overlay's config and secrets from `.env`, applies it, rolls the app Deployments so they pull the images CI published last, waits for the rollout and runs the smoke test against the cluster's ingress on the port Lima forwards to the host, with the public host name so the Ingress rule matches; that is the same path the tunnel's traffic takes. Output ([`docs/k3s-get-pods.txt`](docs/k3s-get-pods.txt)):

```text
$ kubectl get pods -n rigforge
NAME                      READY   STATUS    RESTARTS   AGE
api-76d9885b95-lww45      1/1     Running   0          3m54s
api-76d9885b95-mwvpd      1/1     Running   0          3m57s
issuer-748c5fb696-h6lsb   1/1     Running   0          3m57s
postgres-0                1/1     Running   0          29m
redis-6fb44c585c-szf8n    1/1     Running   0          29m
web-5888886899-2fssg      1/1     Running   0          3m46s
web-5888886899-kxxkb      1/1     Running   0          3m57s
worker-5dff779794-jnvm8   1/1     Running   0          3m57s
```

The images are built for `linux/amd64` and `linux/arm64` by CI, which is what lets the same manifests run on an Intel VPS and on this Apple Silicon machine. This is one machine, not a cloud deployment: one k3s node, no redundancy, and the Mac's memory shared with whatever else runs on it. The URL is deliberately not up 24/7: it answers while the VM runs, and the repository is the durable artefact. While the VM is off, [`scripts/maintenance.sh`](scripts/maintenance.sh) can serve a static maintenance page on the port the tunnel points at, without the VM and without touching DNS or the tunnel ([docs/production.md](docs/production.md#maintenance-page)).

Verified on the kind cluster: the smoke test, the full Playwright suite, the 2.1 GiB resume test and the retry demo. Verified on the k3s VM against R2: the smoke test from inside the machine and again from outside through Cloudflare, `https://rigforge.khademi.tech`, the sample clip queued to done in 6 s both times ([`docs/hosted_smoke_test.log`](docs/hosted_smoke_test.log)). Worker autoscaling with KEDA is in [Observability](#observability).

CI ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) lints and tests all three components against real Postgres, Redis and MinIO, runs the glTF-Validator smoke test, runs the Playwright suite on the compose stack, builds and pushes the images to GHCR on `main`, and has a gated deploy-on-tag job. All of it is green on GitHub's Linux runners, including the end-to-end job.

## Observability

Traces, metrics, logs and continuous profiles for the api and the worker, all through one OpenTelemetry Collector, with alerts, runbooks, dashboards as code and KEDA autoscaling on the queue. It is optional. Without an OTLP endpoint the apps install no telemetry and behave exactly as before; a test checks that.

```mermaid
flowchart LR
  subgraph apps
    api[Go api<br/>otelgin, pgx, S3, XADD spans<br/>slog JSON, runtime metrics]
    worker[Python worker<br/>stage spans + histograms<br/>JSON logs, process metrics]
  end
  api -- OTLP --> col[OTel Collector]
  worker -- OTLP --> col
  api -- pyroscope-go --> pyro[(Pyroscope)]
  worker -- pyroscope-io --> pyro
  col -- traces --> tempo[(Tempo)]
  col -- span metrics + app metrics --> prom[(Prometheus)]
  col -- logs --> loki[(Loki)]
  rexp[Redis exporter] --> prom
  cad[cAdvisor / kubelet] --> prom
  ksm[kube-state-metrics] --> prom
  prom -- rules --> am[Alertmanager<br/>routes by owner]
  prom -. lag .-> keda[KEDA] -. scales .-> worker
  graf[Grafana] --- tempo & prom & loki & pyro & am
```

**Signals.** A job is one trace from the browser's first upload request to the last worker span, carried across Redis Streams in the message. The same code paths record a stage-duration histogram (`app_stage` label), job outcomes, upload bytes and part retries reported by the browser. Logs are JSON with `trace_id` and `span_id` and go to Loki over OTLP. Profiles go to Pyroscope, and spans carry `pyroscope.profile.id`. Grafana links in every direction: trace to logs, profile and metrics; log line to trace; histogram exemplar to trace. Every label is bounded, with no job or user ids on metrics. The schema is in [docs/observability/labels.md](docs/observability/labels.md).

**Loki, not OpenSearch.** The logs are only ever looked up by service, pod and trace id. Loki indexes just those labels and keeps the rest as structured metadata, so it runs as one small process next to Tempo with the same storage model. OpenSearch would bring a JVM with a 1 GiB default heap and a full-text index, on a 4 GB hosted VM, for queries this pipeline never makes.

**Alerts.** Each alert has an `owner` label that Alertmanager routes on, a `service_name` label naming the service it is about (the label [conventions](docs/conventions.md) maps `service.name` to, so a tool can join an alert to that service's telemetry), and a runbook ([docs/runbooks](docs/runbooks)). All have promtool unit tests in CI.

| Alert | Fires when |
| --- | --- |
| RigforgeDeadLetters | 2+ jobs dead-lettered in 15 min |
| RigforgeQueueBacklog | stream lag above 5 for 10 min |
| RigforgeStageLatencyRegression | a stage's 15-min p95 is 1.5× its p95 from 6 h earlier |
| RigforgeRedisRestarted | Redis uptime resets, or the exporter cannot reach it |
| RigforgeCrashLooping | 3+ restarts in 15 min, or CrashLoopBackOff |

**Dashboards as code.** [`deploy/observability/grafana/dashboards.py`](deploy/observability/grafana/dashboards.py) generates overview, queue health, per-job drill-down and Kubernetes (CPU throttling, memory against limits, restarts, replicas). CI fails if the committed JSON is stale.

| | |
| --- | --- |
| ![One job's trace](docs/observability/img/trace-load-short.png) *One job, 47 spans, three services* | ![api CPU flame graph](docs/observability/img/flamegraph-api.png) *api CPU profile in Pyroscope* |
| ![Overview dashboard](docs/observability/img/overview-dashboard.png) *Overview during the load and fault run* | ![Firing alerts](docs/observability/img/alert-firing.png) *Dead letters and the Redis restart, firing* |

**How to run it.**

```bash
make obs-up          # the compose stack plus the observability stack; Grafana on http://localhost:3000
make obs-load        # load, faults, native vs container, tracing overhead (writes tmp/obs/)
make obs-check       # rule tests, config validation, dashboards, kustomize renders (also in make test and CI)
make deploy-kind-keda && make keda-burst   # in-cluster stack, KEDA, burst with and without autoscaling
```

On Kubernetes, `kubectl apply -k deploy/observability` runs the whole stack in its own namespace. The self-hosted k3s cluster runs it next to the app, `RIGFORGE_IMAGE_TAG=sha-<commit> RIGFORGE_HOSTED_OBSERVABILITY=full make hosted-up`, and Grafana is reached with `kubectl -n observability port-forward svc/grafana 3000`. [`deploy/observability/agent`](deploy/observability/agent) runs only a Collector in the cluster and sends to a stack elsewhere. Components in [`deploy/k8s/components`](deploy/k8s/components) switch telemetry, profiling and autoscaling on per overlay.

**Results.** All from runs on this machine. The raw files are under [docs/observability/evidence](docs/observability/evidence).

| What | Result | Source |
| --- | --- | --- |
| One trace per job | 47 spans across loadgen, api and worker for a short clip | [THICKNESS_REPORT.md](THICKNESS_REPORT.md) |
| Where the time goes | pose is the slowest stage in 30/30 jobs, median 94.8% of work time | `evidence/phase2/load-…json` |
| Faults detected | 5 of 5. The Redis restart, invisible in traces, now fires an alert 7 s after it happens | `evidence/phase2/faults-…json` |
| Container gap, root cause | pose inference 49.8–50.5 ms/frame in the container vs 16.7–16.9 ms natively (3.0×). Cause: the M4's SME2 matrix unit, which Docker Desktop's kernel does not enable; hiding SME natively gives 51.1–51.5 ms/frame | [container-gap.md](docs/observability/container-gap.md), `evidence/container-gap/sme/` |
| Fix attempted for it | decode prefetch: −0.82% on the pose stage, median of 5 vs 5. Not a meaningful gain, reported as such | same |
| KEDA on queue lag, 12-job burst | drained in 43.22 s with 1→4 workers vs 104.08 s with 1 fixed (−58.5%); back to 1 worker 89 s after the queue emptied | [autoscaling.md](docs/observability/autoscaling.md) |
| Live on the self-hosted single-node k3s cluster (4 GB Lima VM) | public smoke test passes (queued to done in 6 s, R2 bucket); the stack's pods use about 650 MiB and the VM kept at least 1,530 MiB available during a job; traces, logs with `trace_id`, profiles and kubelet/kube-state metrics all arrive | `evidence/phase2/hosted-*.txt` |
| Tracing overhead | not measurable: OTEL on 8.969 s vs off 9.077 s median, 20 jobs each on a clean VM; 95% interval for the difference −0.277 to +0.238 s (at most +2.6%), permutation p = 0.52 | `evidence/phase3/overhead-…json`, THICKNESS_REPORT.md |
| Worker CPU limit | request 1, limit 3 CPUs: pose 8.787 s vs 8.763 s unlimited (median of 5); a limit of 1 CPU costs pose 11% and transcode 6.5× | [cpu-limits.md](docs/observability/cpu-limits.md) |
| S3 retries in traces | a connection-reset fault on object storage (toxiproxy) puts botocore's retries on the stage span: a 2.35 s `download source` with 3 attempts and 2 `s3.attempt_failed` events, in a job that never failed; a call that did fail made 6 attempts, because a client `Config`'s `max_attempts: 5` counts retries. The client now sets standard mode with `total_max_attempts: 5`, and with every connection reset each download call stopped at exactly 5 attempts. TraceQL `{ span.rigforge.s3.retries > 0 }` returned exactly the 3 retried traces out of 6 | [`evidence/phase3/s3retry/`](docs/observability/evidence/phase3/s3retry/README.md) |

**Known gaps.**
- A worker killed with SIGKILL loses the spans it had buffered. The reclaim shows up as queue wait and `reclaimed=true`; the killed attempt's own work doesn't.
- Python profiles can't see MediaPipe's native inference threads.
- Grafana gives anonymous visitors the Viewer role with Explore (`viewers_can_edit`), so the links from a trace to its logs, metrics and profiles, which all open in Explore, work without a login (checked for logs). Anyone who can reach Grafana can run any query against its data sources. That is acceptable only because Grafana is reachable through port-forward (locally, on 127.0.0.1) and nowhere else. Saving a dashboard or changing a data source needs the admin login, whose password is generated into a Kubernetes Secret by `scripts/grafana_admin.sh` ([access](docs/observability/grafana-access.md)).

**Debugging story: why pose ran 3× slower in the container.**

1. *Symptom.* The worker took 8.8 s per clip in its container and 4.3 s natively on the same Mac.
2. *Traces and profiles narrowed it to pose inference.* The trace put the whole gap in one span, `extract pose`, not in download, transcode or upload. The Python profiler saw nothing inside it: MediaPipe runs inference on native threads behind one ctypes call, so the profile only showed the Python thread waiting. A micro-benchmark split the stage into import, model load, decode and per-frame inference, and the gap was all in inference: 49.8–50.5 ms per frame in the container against 16.7–16.9 ms natively, on one core either way. CFS throttling, emulation, core count, thread oversubscription and missing NEON features were each checked against cgroup files, `/proc/cpuinfo` and controlled runs, and ruled out.
3. *GPU ruled out.* The obvious suspect was a GPU path natively and a CPU path in the container. Logging what MediaPipe prints at start-up showed both sides creating the same `XNNPACK delegate for CPU`. The native process also opens a Metal GL context, but only for image plumbing; the worker asks for the CPU delegate on both sides.
4. *perf found the kernel that differed.* The CPU flags gave the lead: the M4 has SME2, a matrix unit, and Docker Desktop's Linux kernel is built without SVE/SME, so the container cannot use it. The container's `perf` profile spent 55% of its samples in XNNPACK's NEON GEMM (`xnn_f32_gemm_minmax_ukernel_7x8__asm_aarch64_neonfma_ld128_2`). Native profiles showed Arm's KleidiAI `sme2_mopa` matrix kernels doing the same work.
5. *Hiding SME reproduced it.* A small `sysctlbyname` interposer ([`scripts/hide_sme`](scripts/hide_sme/hide_sme.c)) tells a native process the CPU has no SME and changes nothing else. Native inference went from 16.7 to 51.1–51.5 ms per frame, the container's speed to within 3%. So the whole gap is one CPU feature.
6. *What production servers would see.* Not measured, but implied by the profiles: the Arm server CPUs on offer (Graviton, Ampere, Cobalt, Axion) have no SME, so they would run the same NEON path as this container. x86 servers would run XNNPACK's AVX2/AVX-512 kernels, which also have no FP32 matrix unit, so the profile would look the same with a different constant. The container's number, not the Mac's native one, is the one to plan capacity with. A GPU node would move pose off the CPU entirely; that was not measured. Nothing inside the container can fix this. The smaller `full` model runs at 12.9 ms per frame there, but it changes the output, so it is a quality decision, not a performance fix. The Lima VM that runs the self-hosted k3s cluster on this Mac has an SME kernel and gets the fast path.

An earlier change, overlapping frame decode with inference, measured −0.8% on a clean VM and is reported as no meaningful gain. The write-up is in [docs/observability/container-gap.md](docs/observability/container-gap.md).

## Tests

| Suite | What it covers | Count |
| --- | --- | --- |
| Go unit (`api/internal/...`) | JWT rejection cases, the upload state machine through the real router (parts out of order, duplicate ETag reports, complete with missing parts, size mismatch, abort, reaper), SSE stream, asset and character endpoints, rig validation | 41 |
| Go store conformance | one behavioural suite run against both the in-memory store and Postgres | 9 cases × 2 |
| Go integration | real presigned PUTs to MinIO, resume via reconcile, wrong ETag at complete, abort | 4 |
| Python (`worker/tests`) | queue on a real Redis: success, retry with backoff to dead-letter after 3 attempts, kill a consumer process mid-job and reclaim; retargeting maths on synthetic performers; glTF and BVH read back with an independent evaluator; the worker's SQL on the real schema; the pipeline on the sample clip with the Khronos validator; telemetry metrics, logs and frame prefetch | 99 |
| Web unit and component (Vitest) | uploader reducer and engine against a fake server (resume, pause, retries, expired URLs), browse grid, upload progress | 50 |
| End to end (Playwright) | upload, process, preview, export, delete on desktop and at 390 px; a dropped connection; a reload mid-upload; a rejected character | 6 |

Two of the tests named in the spec, as they exist in [`worker/tests/test_retarget.py`](worker/tests/test_retarget.py): a T-pose yields identity local rotations on every joint, and a 90 degree elbow bend yields a 90 degree rotation of the elbow about the vertical axis and nothing elsewhere, within half a degree.

## Measured numbers

All on one machine: Apple M4 (10 cores), 24 GB RAM, macOS 26.6.

| What | Result |
| --- | --- |
| Sample clip, native (ffmpeg 8.1.1, MediaPipe 1.0.0, heavy model, CPU) | **3.9 s** median of three runs (4.21, 3.92, 3.92 s) for 5.2 s / 156 frames |
| ... of which pose extraction | 3.6 s, about 23 ms per frame |
| ... of which transcode | 0.3 s |
| Sample clip in the worker container (linux/arm64 under Docker Desktop) | 8.2 s |
| Sample clip on the kind cluster, queued to done | about 9 s |
| Sample clip on the k3s VM with R2 as the bucket, queued to done | 6 s |
| 2.1 GiB resume test, whole script (file already generated), local MinIO | 28 s |
| 2.1 GiB resume test against Cloudflare R2 over a home connection | 6 min 25 s, upload-bound |

These are measurements of one short clip on one machine. Nothing here is extrapolated to other lengths, resolutions or hardware.

## Limitations

- **One person.** The pose model tracks a single performer; other people in frame are ignored or confuse it.
- **No fingers, no face.** 17 joints: hips, spine, chest, neck, head, shoulders, elbows, wrists, hip joints, knees, ankles.
- **Monocular depth is a guess.** Travel towards or away from the camera is not recovered (root depth stays at zero), and MediaPipe tends to report slightly bent knees for a straight-legged stance.
- **Twist is not observed.** A single bone direction cannot tell how a limb is rolled about its own axis. Limbs take the shortest-arc rotation; on the mannequin's round limbs this is invisible, on a detailed character forearm roll would be missing.
- **Two calibrations assume the performer stands upright at some point** in the clip: the camera-tilt estimate and the neutral head pitch. A clip of someone sitting throughout would be levelled wrongly.
- **Static camera, roughly constant distance** for root motion. No foot locking: planted feet can slide by a few centimetres.
- **Retargeting to arbitrary third-party rigs is out of scope.** A user character must use the Rigforge joint names and hierarchy; proportions and bone axes are free.
- **The dev issuer is not a login system.** Anyone who can reach it gets a token for any name. On the self-hosted instance's public URL that means anyone can upload into the bucket and use the worker's CPU. Cloudflare Access would not fit (it needs a list of allowed visitors, and a portfolio link has none), so the limits are a Cloudflare rate-limiting rule on upload creation, the api's own size cap, and the fact that the URL is only up while the VM is ([docs/production.md](docs/production.md)).
- **The `production` overlay (always-on VPS, Let's Encrypt) is written but unexercised.** The self-hosted k3s cluster runs the `tunnel` overlay instead; the two differ only in how TLS and the public host name are provided.

## Development notes

Mistakes that were made along the way and what caught them. Each is the kind of bug that passes a casual look.

1. **The resume test passed without killing anything.** Its first version launched the client through a shell function, so `$!` was a wrapper shell: `SIGKILL` left the uploader running, and the second client and the first finished the upload together. The assertions only looked at the second client's log, so the result was a green `PASS`. Reading the first client's log showed a `result` line that should not exist. The script now `exec`s the client so the pid is the uploader's, and asserts exit status 137, no `result` line and PUTs left in flight before it goes on.
2. **A paused upload could not be resumed.** Each upload run has an `AbortController`. A worker promise from a paused run, still unwinding, called `this.abort.abort()` after `resume()` had already installed the next run's controller, cancelling the new run with the old run's "paused" error. The pause-and-resume unit test failed on it; the fix is for each run to hold its own controller.
3. **A test suite that deleted another suite's rows.** The store conformance test truncated its tables between cases, in the same database the integration tests were using. Go runs test packages in parallel, so now and then an upload vanished mid-test and the api answered 404. It only showed when all packages ran together; the store test now works in a schema of its own.
4. **Camera-tilt estimate skewed by the pose.** Measuring "how far the body leans" from the midpoint of the ankles gave 8 degrees of false tilt for someone standing on one leg, and using a single ankle gave 4 degrees for someone seen in profile. Both came out of the synthetic-performer tests; the estimate now uses the straighter leg, shifted onto the body's midline.
5. **Deleted assets were filed as failures.** Deleting an asset while its job ran removed the source object, the job failed with "source object does not exist", and that landed in the dead-letter stream. Found by looking at `jobs:dead` on the cluster after the end-to-end tests, which delete what they upload. A failure of a job that no longer exists is now dropped.
6. **A part sent after the upload had stopped.** The browser transport honoured the abort signal with an `abort` event listener, which only sees aborts that happen *after* the request starts. A worker that was waiting for its presigned URL when the upload was interrupted therefore sent its whole 64 MiB part anyway, discarded the result, and left an unreported part in the bucket; the next resume adopted it through reconcile and said "4 parts were already on the server" where the test expected 3. It showed once in CI, in the end-to-end resume test, after passing many times. The transport now refuses an already-aborted signal and the engine re-checks the signal between getting the URL and sending; a unit test holds the URL back until after the interruption.
7. **A reboot, weeks after a kernel update.** Ubuntu's unattended upgrades installed a new kernel in the Lima VM that runs the self-hosted k3s cluster; nothing changed until the Mac was restarted and the VM booted into it. Postgres then came up without a single log line, was restarted by its probe every minute, and the api crash-looped behind it. The kernel log had the cause: under that kernel's `kernel.apparmor_restrict_unprivileged_unconfined=1`, runc's change into containerd's AppArmor profile becomes a stacked label, which the profile's rule for signals between a container's processes did not match. Go programs send themselves a signal for `setuid`, so Postgres's `gosu` hung before `postgres` ever ran. containerd fixed the profile in 2.3.8; k3s had not picked it up, so `make hosted-up` installs the fixed profile in the VM ([`deploy/hosted/cri-containerd.apparmor.d`](deploy/hosted/cri-containerd.apparmor.d)).

Decisions that were open in the brief and how they were settled are listed in [docs/architecture.md](docs/architecture.md#decisions).
