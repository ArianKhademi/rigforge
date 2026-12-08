#!/usr/bin/env python3
"""Load, fault and comparison runs against the local stack with tracing on
(`make obs-up`). Every number it reports is measured by the run itself and
written, with the trace ids, to tmp/obs/<mode>-<timestamp>.json.

    scripts/obs_load.py load       30 jobs: short/medium/long clips at 360p to 2160p
    scripts/obs_load.py faults     corrupt and truncated video, worker killed
                                   mid-job, object-storage latency and errors
                                   (toxiproxy), Redis restart during processing
    scripts/obs_load.py s3retry    object storage resetting some connections:
                                   botocore's retries on the stage spans
                                   (--runs jobs, --toxicity share reset)
    scripts/obs_load.py compare    the sample clip natively and in the worker
                                   container, 5 runs each, per-stage times
    scripts/obs_load.py overhead   median end-to-end with OTEL off vs on
    scripts/obs_load.py ab         two worker images on the sample clip,
                                   alternating (--images before,after)
    scripts/obs_load.py cpulimit   the sample clip in the worker image under
                                   CPU limits (--cpus none,1,2,...), alternating,
                                   with the container's CFS throttling counters
    scripts/obs_load.py all        all of the above, in that order

The client is traced too (service.name rigforge-loadgen): each job's trace
starts at the client's "upload and process" span and carries the traceparent
through every api request, so the trace runs from the first upload request
to the last worker span.

Needs: the worker venv (it has the OpenTelemetry SDK and redis), ffmpeg, docker.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures as cf
import json
import os
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path

from opentelemetry import propagate, trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "tmp" / "obs"
CLIPS = OUT / "clips"
SAMPLE = ROOT / "docs" / "samples" / "power_jump.mp4"
BASE = os.environ.get("RIGFORGE_URL", "http://localhost:8081")
TEMPO = os.environ.get("TEMPO_URL", "http://localhost:3200")
TOXIPROXY = os.environ.get("TOXIPROXY_URL", "http://localhost:8474")
REDIS_URL = os.environ.get("RIGFORGE_REDIS_URL", "redis://localhost:56379/0")
COMPOSE = [
    "docker", "compose", "--env-file", "/dev/null",
    "-f", str(ROOT / "docker-compose.yml"), "-f", str(ROOT / "deploy/observability/compose.yml"),
]  # fmt: skip

# The worker's stage spans, in pipeline order, and the client's upload span.
STAGES = [
    "upload",
    "enqueue",
    "dequeue",
    "download",
    "transcode",
    "pose",
    "retarget",
    "export",
    "upload_outputs",
]
WORK_STAGES = ["download", "transcode", "pose", "retarget", "export", "upload_outputs"]

provider = TracerProvider(
    resource=Resource.create(
        {"service.name": "rigforge-loadgen", "deployment.environment": "local"}
    )
)
provider.add_span_processor(
    BatchSpanProcessor(OTLPSpanExporter(endpoint="http://localhost:4318/v1/traces"))
)
trace.set_tracer_provider(provider)
tracer = trace.get_tracer("rigforge.obs_load")


def log(*args) -> None:
    print(time.strftime("%H:%M:%S"), *args, flush=True)


# ---------------------------------------------------------------- clips


@dataclass(frozen=True)
class Clip:
    name: str
    length: str  # short | medium | long
    side: int  # pixels, square like the sample
    path: Path


def ffmpeg(*args: str) -> None:
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True
    )


def make_clips() -> list[Clip]:
    """Variants of the sample clip (5.2 s, 720x720, one person): short = the
    first 2.6 s, medium = all of it, long = looped 4 times (20.8 s); each at
    several sizes. Upscaled sizes add decode and encode work, not detail."""
    CLIPS.mkdir(parents=True, exist_ok=True)
    plan = [
        ("short", 360), ("short", 720), ("short", 1080), ("short", 2160),
        ("medium", 360), ("medium", 720), ("medium", 1080),
        ("long", 360), ("long", 720), ("long", 1080),
    ]  # fmt: skip
    clips = []
    for length, side in plan:
        path = CLIPS / f"{length}_{side}.mp4"
        if not path.exists():
            timing = {"short": ["-t", "2.6"], "medium": [], "long": []}[length]
            loop = ["-stream_loop", "3"] if length == "long" else []
            ffmpeg(*loop, "-i", str(SAMPLE), *timing, "-vf", f"scale={side}:{side}",
                   "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-an", str(path))  # fmt: skip
        clips.append(Clip(f"{length}_{side}", length, side, path))
    return clips


def corrupt_clips() -> dict[str, Path]:
    CLIPS.mkdir(parents=True, exist_ok=True)
    garbage = CLIPS / "garbage.mp4"
    if not garbage.exists():
        garbage.write_bytes(os.urandom(512 * 1024))
    truncated = CLIPS / "truncated.mp4"
    if not truncated.exists():
        data = (CLIPS / "medium_720.mp4").read_bytes()
        truncated.write_bytes(
            data[: len(data) * 2 // 5]
        )  # moov atom is at the end: unreadable
    return {"garbage": garbage, "truncated": truncated}


# ---------------------------------------------------------------- api client


class Api:
    def __init__(self, sub: str):
        self.token = self._json(
            "POST", f"{BASE}/issuer/token", {"sub": sub}, auth=False
        )["access_token"]

    def _request(
        self,
        method: str,
        url: str,
        body: bytes | None,
        headers: dict,
        timeout: float = 60,
    ):
        # The current span's context goes with every request.
        propagate.inject(headers)
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        return urllib.request.urlopen(req, timeout=timeout)

    def _json(self, method: str, path_or_url: str, payload=None, auth: bool = True):
        url = path_or_url if path_or_url.startswith("http") else f"{BASE}{path_or_url}"
        headers = {"Content-Type": "application/json"}
        if auth:
            headers["Authorization"] = f"Bearer {self.token}"
        body = json.dumps(payload).encode() if payload is not None else None
        with self._request(method, url, body, headers) as resp:
            raw = resp.read()
        return json.loads(raw) if raw else {}

    def upload(self, path: Path, name: str) -> dict:
        """Create, presign, PUT each part straight to the bucket, record,
        complete. Returns the complete response (assetId, jobId)."""
        size = path.stat().st_size
        created = self._json(
            "POST",
            "/api/uploads",
            {"filename": path.name, "size": size, "contentType": "video/mp4"},
        )
        upload_id, part_size, parts = (
            created["uploadId"],
            created["partSize"],
            created["partCount"],
        )
        urls = self._json(
            "POST",
            f"/api/uploads/{upload_id}/parts",
            {"partNumbers": list(range(1, parts + 1))},
        )
        with path.open("rb") as f:
            for part in urls["urls"]:
                n = part["partNumber"]
                f.seek((n - 1) * part_size)
                chunk = f.read(
                    part_size
                )  # test client: at most one 64 MiB part in memory
                attrs = {"aws.s3.part_number": n, "rigforge.bytes": len(chunk)}
                headers = {"Content-Length": str(len(chunk))}
                with (
                    tracer.start_as_current_span(
                        "PUT part", kind=trace.SpanKind.CLIENT, attributes=attrs
                    ),
                    self._request("PUT", part["url"], chunk, headers) as resp,
                ):
                    etag = resp.headers["ETag"].strip('"')
                self._json("PUT", f"/api/uploads/{upload_id}/parts/{n}", {"etag": etag})
        return self._json("POST", f"/api/uploads/{upload_id}/complete", {"name": name})

    def wait_job(self, job_id: str, timeout: float = 600) -> dict:
        """Follow the job's SSE stream until it is done or failed."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                headers = {
                    "Authorization": f"Bearer {self.token}",
                    "Accept": "text/event-stream",
                }
                with self._request(
                    "GET",
                    f"{BASE}/api/jobs/{job_id}/events",
                    None,
                    headers,
                    timeout=timeout,
                ) as resp:
                    for raw in resp:
                        line = raw.decode().strip()
                        if line.startswith("data:"):
                            job = json.loads(line[5:])
                            if job["status"] in ("done", "failed"):
                                return job
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                # The stream can drop (an api restart, a Redis restart); the
                # job row is the truth, so reconnect.
                log(f"  job {job_id[:8]}: event stream dropped ({exc}); reconnecting")
                time.sleep(1)
        raise TimeoutError(f"job {job_id} not finished after {timeout}s")

    def job(self, job_id: str) -> dict:
        return self._json("GET", f"/api/jobs/{job_id}")

    def delete_asset(self, asset_id: str) -> None:
        try:
            self._json("DELETE", f"/api/assets/{asset_id}")
        except urllib.error.HTTPError:
            pass


@dataclass
class Run:
    clip: str
    trace_id: str = ""
    job_id: str = ""
    asset_id: str = ""
    status: str = ""
    attempts: int = 0
    error: str | None = None
    upload_s: float = 0.0  # client: first upload request to complete returned
    client_e2e_s: float = 0.0  # client: first upload request to job finished
    server_e2e_s: float = 0.0  # job row: created_at to finished_at
    note: str = ""
    stages: dict[str, float] = field(default_factory=dict)  # seconds, from the trace
    slowest_stage: str = ""
    outcomes: list[str] = field(default_factory=list)  # settle spans, in order
    reclaimed: bool = False
    span_count: int = 0
    services: list[str] = field(default_factory=list)


def submit(api: Api, clip_name: str, path: Path, note: str = "", on_job=None) -> Run:
    run = Run(clip=clip_name, note=note)
    with tracer.start_as_current_span(
        "upload and process", attributes={"rigforge.clip": clip_name}
    ) as root:
        run.trace_id = format(root.get_span_context().trace_id, "032x")
        started = time.perf_counter()
        with tracer.start_as_current_span("upload", attributes={"app.stage": "upload"}):
            done = api.upload(path, f"obs {clip_name}")
        run.upload_s = time.perf_counter() - started
        run.job_id, run.asset_id = done["jobId"], done["assetId"]
        if on_job:
            on_job(run)
        job = api.wait_job(run.job_id)
        run.client_e2e_s = time.perf_counter() - started
    run.status, run.attempts, run.error = (
        job["status"],
        job["attempt"],
        job.get("error"),
    )
    job = api.job(run.job_id)
    if job.get("finishedAt"):
        run.server_e2e_s = iso_seconds(job["finishedAt"]) - iso_seconds(
            job["createdAt"]
        )
    return run


def iso_seconds(ts: str) -> float:
    from datetime import datetime

    return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()


# ---------------------------------------------------------------- traces


def b64_to_hex(value: str) -> str:
    if len(value) in (16, 32) and all(c in "0123456789abcdef" for c in value):
        return value
    return base64.b64decode(value).hex()


def fetch_trace(trace_id: str) -> list[dict]:
    with urllib.request.urlopen(f"{TEMPO}/api/traces/{trace_id}", timeout=30) as resp:
        data = json.load(resp)
    spans = []
    for batch in data.get("batches", data.get("resourceSpans", [])):
        res = {
            a["key"]: next(iter(a["value"].values()))
            for a in batch["resource"].get("attributes", [])
        }
        for scope in batch.get("scopeSpans", []):
            for s in scope["spans"]:
                attrs = {
                    a["key"]: next(iter(a["value"].values()), None)
                    for a in s.get("attributes", [])
                }
                spans.append({
                    "service": res.get("service.name"), "name": s["name"],
                    "span_id": b64_to_hex(s["spanId"]),
                    "parent": b64_to_hex(s["parentSpanId"]) if s.get("parentSpanId") else "",
                    "start": int(s["startTimeUnixNano"]), "end": int(s["endTimeUnixNano"]),
                    "attrs": attrs, "status": s.get("status", {}).get("code", ""),
                    "events": [
                        {"name": e.get("name", ""), "time": int(e.get("timeUnixNano", 0)),
                         "attrs": {a["key"]: next(iter(a["value"].values()), None)
                                   for a in e.get("attributes", [])}}
                        for e in s.get("events", [])
                    ],
                })  # fmt: skip
    return spans


def wait_trace(run: Run, settle: bool = True, timeout: float = 60) -> list[dict]:
    """Spans of run's trace, once the job's final settle span is in Tempo."""
    final = {"success", "dead_letter"}
    deadline = time.time() + timeout
    spans: list[dict] = []
    while time.time() < deadline:
        try:
            spans = fetch_trace(run.trace_id)
        except urllib.error.HTTPError:
            spans = []
        names = {s["name"] for s in spans}
        if "upload and process" in names and (not settle or names & final):
            return spans
        time.sleep(2)
    return spans


def analyse(run: Run, spans: list[dict], save: bool = True) -> None:
    stages: dict[str, float] = {}
    for s in spans:
        stage = s["attrs"].get("app.stage")
        if stage in STAGES and not (
            stage == "upload" and s["service"] != "rigforge-loadgen"
        ):
            stages[stage] = stages.get(stage, 0.0) + (s["end"] - s["start"]) / 1e9
    run.stages = {k: round(v, 4) for k, v in stages.items()}
    work = {k: v for k, v in stages.items() if k in WORK_STAGES}
    run.slowest_stage = max(work, key=work.get) if work else ""
    settles = sorted(
        (s for s in spans if s["attrs"].get("app.stage") == "settle"),
        key=lambda s: s["start"],
    )
    run.outcomes = [s["name"] for s in settles]
    run.reclaimed = any(
        s["attrs"].get("rigforge.job.reclaimed") is True
        for s in spans
        if s["name"] == "process job"
    )
    run.span_count = len(spans)
    run.services = sorted({s["service"] for s in spans})
    if save:
        (OUT / "traces").mkdir(parents=True, exist_ok=True)
        (OUT / "traces" / f"{run.trace_id}.json").write_text(
            json.dumps(spans, indent=1)
        )


# ---------------------------------------------------------------- statistics


def pct(values: list[float], p: float) -> float:
    """Nearest-rank percentile."""
    ordered = sorted(values)
    k = max(0, min(len(ordered) - 1, round(p / 100 * len(ordered) + 0.5) - 1))
    return ordered[k]


def summary(values: list[float]) -> dict:
    return {"n": len(values), "min": round(min(values), 3), "median": round(statistics.median(values), 3),
            "p95": round(pct(values, 95), 3), "max": round(max(values), 3)}  # fmt: skip


def stage_table(runs: list[Run]) -> dict:
    table = {}
    for stage in STAGES:
        values = [r.stages[stage] for r in runs if stage in r.stages]
        if values:
            table[stage] = summary(values)
    return table


def save(mode: str, payload: dict) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / f"{mode}-{time.strftime('%Y%m%d-%H%M%S')}.json"
    path.write_text(
        json.dumps(
            payload,
            indent=2,
            default=lambda o: (
                asdict(o) if hasattr(o, "__dataclass_fields__") else str(o)
            ),
        )
    )
    log(f"wrote {path.relative_to(ROOT)}")
    return path


# ---------------------------------------------------------------- docker helpers


def sh(*args: str, check: bool = True) -> str:
    return subprocess.run(
        args, check=check, capture_output=True, text=True
    ).stdout.strip()


def git_version() -> str:
    return sh("git", "-C", str(ROOT), "rev-parse", "--short", "HEAD")


def recreate(services: list[str], env: dict[str, str]) -> None:
    """Recreate app containers with a changed environment (no rebuild)."""
    full_env = {**os.environ, "RIGFORGE_VERSION": git_version(), **env}
    subprocess.run([*COMPOSE, "up", "-d", "--no-build", "--wait", *services], check=True, env=full_env,
                   capture_output=True)  # fmt: skip
    # nginx in the web container resolves the api's address once, at start;
    # a recreated api has a new one.
    subprocess.run(
        [*COMPOSE, "restart", "web"], check=True, env=full_env, capture_output=True
    )
    for _ in range(60):
        try:
            with urllib.request.urlopen(f"{BASE}/api/health", timeout=2):
                return
        except OSError:  # URLError, HTTPError and resets are all OSErrors
            time.sleep(1)


def worker_containers() -> list[str]:
    return sh(*COMPOSE, "ps", "-q", "worker").split()


def redis_client():
    import redis

    return redis.Redis.from_url(REDIS_URL, decode_responses=True)


def toxic(name: str, kind: str, attributes: dict, stream: str = "downstream") -> None:
    body = json.dumps(
        {"name": name, "type": kind, "stream": stream, "attributes": attributes}
    ).encode()
    req = urllib.request.Request(f"{TOXIPROXY}/proxies/minio/toxics", data=body, method="POST",
                                 headers={"Content-Type": "application/json"})  # fmt: skip
    urllib.request.urlopen(req, timeout=5).read()


def untoxic(name: str) -> None:
    req = urllib.request.Request(
        f"{TOXIPROXY}/proxies/minio/toxics/{name}", method="DELETE"
    )
    try:
        urllib.request.urlopen(req, timeout=5).read()
    except urllib.error.HTTPError:
        pass


def clear_toxics() -> None:
    with urllib.request.urlopen(f"{TOXIPROXY}/proxies/minio/toxics", timeout=5) as resp:
        for t in json.load(resp):
            untoxic(t["name"])


def wait_status(
    api: Api, job_id: str, statuses: set[str], timeout: float = 120
) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = api.job(job_id)
        if job["status"] in statuses:
            return job
        time.sleep(0.2)
    raise TimeoutError(f"job {job_id} never reached {statuses}")


# ---------------------------------------------------------------- modes


def mode_load(args) -> dict:
    clips = make_clips()
    order = [clips[i % len(clips)] for i in range(args.jobs)]
    api = Api("obs-load")
    log(
        f"load: {len(order)} jobs over {len(clips)} clips, {args.concurrency} in flight"
    )
    started = time.perf_counter()
    with cf.ThreadPoolExecutor(args.concurrency) as pool:
        runs = list(pool.map(lambda c: submit(api, c.name, c.path), order))
    wall = time.perf_counter() - started
    provider.force_flush()
    for run in runs:
        analyse(run, wait_trace(run))
        log(f"  {run.clip:12s} {run.status:6s} e2e {run.server_e2e_s:6.2f}s slowest={run.slowest_stage:10s} "
            f"spans={run.span_count} trace={run.trace_id}")  # fmt: skip
    for run in runs:
        api.delete_asset(run.asset_id)
    by_clip: dict[str, list[float]] = {}
    for r in runs:
        by_clip.setdefault(r.clip, []).append(r.server_e2e_s)
    slowest: dict[str, int] = {}
    for r in runs:
        slowest[r.slowest_stage] = slowest.get(r.slowest_stage, 0) + 1
    share = [
        r.stages.get(r.slowest_stage, 0) / sum(r.stages.get(s, 0) for s in WORK_STAGES)
        for r in runs
        if r.stages
    ]
    return {
        "mode": "load", "version": git_version(), "jobs": len(runs), "concurrency": args.concurrency,
        "wall_s": round(wall, 2), "outcomes": {s: sum(r.status == s for r in runs) for s in ("done", "failed")},
        "server_e2e": summary([r.server_e2e_s for r in runs]),
        "server_e2e_by_clip": {k: summary(v) for k, v in by_clip.items()},
        "stages": stage_table(runs),
        "stages_by_clip": {c.name: stage_table([r for r in runs if r.clip == c.name]) for c in clips},
        "slowest_stage_counts": slowest,
        "slowest_stage_share_of_work": summary(share) if share else {},
        "runs": runs,
    }  # fmt: skip


def mode_faults(args) -> dict:
    clips = {c.name: c for c in make_clips()}
    bad = corrupt_clips()
    api = Api("obs-faults")
    results = {}
    clear_toxics()

    # a) unreadable input: permanent error, dead-lettered on the first attempt
    for name, path in bad.items():
        log(f"fault a: {name} video")
        run = submit(api, name, path, note="corrupt input")
        provider.force_flush()
        analyse(run, wait_trace(run))
        results[f"a_{name}"] = run
        log(
            f"  {run.status} attempts={run.attempts} outcomes={run.outcomes} error={run.error!r}"
        )

    # b) the worker running the job is killed (SIGKILL) during pose extraction
    log("fault b: worker killed mid-job")
    r = redis_client()
    killed: dict = {}

    def kill_when_extracting(run: Run) -> None:
        wait_status(api, run.job_id, {"extracting"})
        time.sleep(1.0)
        pending = r.xpending_range("jobs", "workers", "-", "+", 10)
        owner = next(p["consumer"] for p in pending)
        container = owner.rsplit("-", 1)[
            0
        ]  # consumer name = hostname-pid; hostname = container id
        killed.update(consumer=owner, container=container, at=time.time())
        log(f"  killing {container} (consumer {owner}) while it extracts")
        sh("docker", "kill", container)

    run = submit(
        api,
        "long_720",
        clips["long_720"].path,
        note="worker SIGKILLed mid-job",
        on_job=kill_when_extracting,
    )
    provider.force_flush()
    analyse(run, wait_trace(run, timeout=90))
    run.note += f"; killed {killed.get('container')}; finished {run.client_e2e_s:.1f}s after upload start"
    results["b_worker_killed"] = run
    log(
        f"  {run.status} attempts={run.attempts} reclaimed={run.reclaimed} outcomes={run.outcomes}"
    )
    sh("docker", "start", killed["container"])

    # c1) object storage slow: 300 ms (+-100) on every response from MinIO
    log("fault c1: object-storage latency 300 ms")
    toxic("latency", "latency", {"latency": 300, "jitter": 100})
    try:
        runs = [
            submit(api, n, clips[n].path, note="S3 +300ms")
            for n in ("short_720", "medium_1080", "short_2160")
        ]
    finally:
        untoxic("latency")
    provider.force_flush()
    for run in runs:
        analyse(run, wait_trace(run))
        log(f"  {run.clip} {run.status} download={run.stages.get('download', 0):.2f}s "
            f"upload_outputs={run.stages.get('upload_outputs', 0):.2f}s slowest={run.slowest_stage}")  # fmt: skip
    results["c1_s3_latency"] = runs

    # c2) object storage refuses connections until the first attempt has failed
    log("fault c2: object-storage connections reset")
    toxic("reset", "reset_peer", {"timeout": 0})

    def heal_after_first_failure(run: Run) -> None:
        def watch():
            try:
                wait_status(api, run.job_id, {"queued"}, timeout=5)  # not yet running
            except TimeoutError:
                pass
            deadline = time.time() + 180
            while time.time() < deadline:
                job = api.job(run.job_id)
                if job.get("error"):
                    log(
                        f"  attempt {job['attempt'] - 1} failed: {job['error'][:100]!r}; healing storage"
                    )
                    break
                time.sleep(0.3)
            untoxic("reset")

        cf.ThreadPoolExecutor(1).submit(watch)

    run = submit(
        api,
        "short_720",
        clips["short_720"].path,
        note="S3 connection reset",
        on_job=heal_after_first_failure,
    )
    untoxic("reset")
    provider.force_flush()
    analyse(run, wait_trace(run, timeout=90))
    results["c2_s3_errors"] = run
    log(f"  {run.status} attempts={run.attempts} outcomes={run.outcomes}")

    # d) Redis restarted while jobs are running
    log("fault d: Redis restart during processing")
    names = ["medium_720", "long_360", "medium_360"]
    restarted: dict = {}

    def restart_redis_when_extracting(run: Run) -> None:
        if restarted:
            return
        wait_status(api, run.job_id, {"extracting"})
        restarted["at"] = time.time()
        log("  restarting redis")
        sh("docker", "restart", "rigforge-redis-1")

    with cf.ThreadPoolExecutor(3) as pool:
        futures = [pool.submit(submit, api, n, clips[n].path, "redis restarted mid-job",
                               restart_redis_when_extracting if i == 0 else None)
                   for i, n in enumerate(names)]  # fmt: skip
        runs = [f.result() for f in futures]
    provider.force_flush()
    for run in runs:
        analyse(run, wait_trace(run, timeout=120))
        log(f"  {run.clip} {run.status} attempts={run.attempts} reclaimed={run.reclaimed} outcomes={run.outcomes} "
            f"e2e={run.server_e2e_s:.1f}s")  # fmt: skip
    results["d_redis_restart"] = runs

    dead = r.xrange("jobs:dead", "-", "+")
    for group in results.values():
        for run in group if isinstance(group, list) else [group]:
            api.delete_asset(run.asset_id)
    return {"mode": "faults", "version": git_version(), "results": results, "dead_letter_entries": len(dead),
            "killed": killed, "redis_restarted_at": restarted.get("at")}  # fmt: skip


def worker_image() -> str:
    """The image docker-compose builds for the worker service. (`config
    --images worker` is not it: that also lists the service's dependencies,
    redis first, and the order is not guaranteed.)"""
    config = json.loads(
        sh("docker", "compose", "--env-file", "/dev/null", "-f", str(ROOT / "docker-compose.yml"),
           "config", "--format", "json")
    )  # fmt: skip
    # A service with only `build:` gets compose's default name, <project>-<service>.
    return config["services"]["worker"].get("image") or f"{config['name']}-worker"


def run_in_container(
    image: str,
    name: str,
    network: str,
    runtime: str,
    docker_args: tuple[str, ...] = (),
    cpu_stat: bool = False,
) -> str:
    """`rigforge-worker run` on the sample clip in a fresh container of
    `image`; returns its stdout (the JSON report). With cpu_stat, the
    container's cgroup cpu.stat (CFS throttling counters) follows the report."""
    subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)
    command = ["run", "/tmp/power_jump.mp4", "--out", "/tmp/out"]
    if cpu_stat:
        script = "rigforge-worker run /tmp/power_jump.mp4 --out /tmp/out && echo CPU_STAT && cat /sys/fs/cgroup/cpu.stat"
        command = ["--entrypoint", "sh", image, "-c", script]
    else:
        command = [image, *command]
    sh("docker", "create", "--name", name, "--network", network,
       "-e", "OTEL_EXPORTER_OTLP_ENDPOINT=http://otel-collector:4318",
       "-e", f"OTEL_RESOURCE_ATTRIBUTES=rigforge.runtime={runtime}",
       *docker_args, *command)  # fmt: skip
    sh("docker", "cp", str(SAMPLE), f"{name}:/tmp/power_jump.mp4")
    try:
        proc = subprocess.run(
            ["docker", "start", "-a", name], capture_output=True, text=True, check=False
        )
        if proc.returncode:
            raise RuntimeError(
                f"{name} exited {proc.returncode}: {proc.stderr[-2000:]}{proc.stdout[-500:]}"
            )
        return proc.stdout
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)


def mode_ab(args) -> dict:
    """Two worker images on the sample clip, alternating, args.runs times
    each (a before/after measurement of a worker change). Alternating puts
    both under the same background load."""
    a, b = args.images.split(",")
    results: dict[str, list[dict]] = {a: [], b: []}
    for i in range(args.runs):
        for image in (a, b):
            stdout = run_in_container(
                image, f"rigforge-ab-{i}", "rigforge_default", image
            )
            result = json.loads(stdout[stdout.index("{") :])
            results[image].append(result)
            log(
                f"  {image:28s} run {i + 1}: total {result['total_seconds']:.2f}s {result['timings']}"
            )

    def stats_of(image: str, key: str) -> dict:
        if key == "total":
            values = [r["total_seconds"] for r in results[image]]
        else:
            values = [r["timings"][key] for r in results[image]]
        return {"values": values, "median": round(statistics.median(values), 3)}

    summary = {
        img: {
            k: stats_of(img, k)
            for k in ("total", "transcoding", "extracting", "writing")
        }
        for img in results
    }
    change = {
        k: round(
            100
            * (summary[b][k]["median"] - summary[a][k]["median"])
            / summary[a][k]["median"],
            2,
        )
        for k in ("total", "extracting")
    }
    log(
        f"  median total {summary[a]['total']['median']}s -> {summary[b]['total']['median']}s ({change['total']:+}%)"
    )
    log(f"  median extracting {summary[a]['extracting']['median']}s -> {summary[b]['extracting']['median']}s "
        f"({change['extracting']:+}%)")  # fmt: skip
    return {"mode": "ab", "version": git_version(), "images": [a, b], "runs": args.runs, "summary": summary,
            "change_pct": change, "results": results}  # fmt: skip


def mode_cpulimit(args) -> dict:
    """The sample clip in the worker image under each CPU limit in
    args.cpus ("none" = unlimited), alternating, args.runs times each.
    `docker --cpus` sets the same CFS quota a Kubernetes CPU limit does, so
    this shows what a limit costs the pipeline before it goes into the
    manifests, and how often the kernel throttled the container."""
    image = worker_image()
    limits = args.cpus.split(",")
    results: dict[str, list[dict]] = {limit: [] for limit in limits}
    for i in range(args.runs):
        for limit in limits:
            extra = () if limit == "none" else ("--cpus", limit)
            stdout = run_in_container(image, f"rigforge-cpulimit-{i}", "rigforge_default", f"cpus={limit}",
                                      extra, cpu_stat=True)  # fmt: skip
            report, _, stat = stdout.partition("CPU_STAT")
            result = json.loads(report[report.index("{") :])
            result["cpu_stat"] = {
                k: int(v)
                for k, v in (line.split() for line in stat.strip().splitlines())
            }
            results[limit].append(result)
            cs = result["cpu_stat"]
            log(f"  cpus={limit:5s} run {i + 1}: total {result['total_seconds']:.2f}s "
                f"extracting {result['timings']['extracting']:.2f}s cpu {cs['usage_usec'] / 1e6:.2f}s "
                f"throttled {cs.get('nr_throttled', 0)}/{cs.get('nr_periods', 0)} periods, "
                f"{cs.get('throttled_usec', 0) / 1e6:.2f}s")  # fmt: skip

    def med(limit: str, get) -> float:
        return round(statistics.median(get(r) for r in results[limit]), 3)

    summary = {
        limit: {
            "total_s": med(limit, lambda r: r["total_seconds"]),
            "extracting_s": med(limit, lambda r: r["timings"]["extracting"]),
            "cpu_s": med(limit, lambda r: r["cpu_stat"]["usage_usec"] / 1e6),
            "throttled_periods": med(limit, lambda r: r["cpu_stat"].get("nr_throttled", 0)),
            "throttled_s": med(limit, lambda r: r["cpu_stat"].get("throttled_usec", 0) / 1e6),
            "extracting_range_s": [min(r["timings"]["extracting"] for r in results[limit]),
                                   max(r["timings"]["extracting"] for r in results[limit])],
        }
        for limit in limits
    }  # fmt: skip
    for limit, row in summary.items():
        log(f"  cpus={limit}: median total {row['total_s']}s, extracting {row['extracting_s']}s "
            f"(range {row['extracting_range_s']}), throttled {row['throttled_s']}s")  # fmt: skip
    return {"mode": "cpulimit", "version": git_version(), "image": image, "runs": args.runs, "limits": limits,
            "summary": summary, "results": results}  # fmt: skip


def mode_compare(args) -> dict:
    """The sample clip through `rigforge-worker run`, natively and in the
    worker image, alternating, args.runs times each."""
    image = worker_image()
    network = "rigforge_default"
    results: dict[str, list[dict]] = {"native": [], "container": []}
    for i in range(args.runs):
        for where in ("native", "container"):
            out = OUT / "compare" / f"{where}-{i}"
            if where == "native":
                env = {**os.environ, "OTEL_EXPORTER_OTLP_ENDPOINT": "http://localhost:4318",
                       "OTEL_RESOURCE_ATTRIBUTES": "rigforge.runtime=native"}  # fmt: skip
                cli = [
                    str(ROOT / "worker/.venv/bin/rigforge-worker"),
                    "run",
                    str(SAMPLE),
                    "--out",
                    str(out),
                ]
                proc = subprocess.run(
                    cli, capture_output=True, text=True, env=env, check=True
                )
                stdout = proc.stdout
            else:
                stdout = run_in_container(
                    image, f"rigforge-compare-{i}", network, "container"
                )
            result = json.loads(stdout[stdout.index("{") :])
            results[where].append(result)
            total = result["total_seconds"]
            log(
                f"  {where:9s} run {i + 1}: total {total:.2f}s {result['timings']} trace={result.get('trace_id')}"
            )
    time.sleep(8)
    for runs in results.values():
        for result in runs:
            tid = result.get("trace_id")
            if not tid:
                continue
            spans = []
            for _ in range(15):
                try:
                    spans = fetch_trace(tid)
                    if spans:
                        break
                except urllib.error.HTTPError:
                    pass
                time.sleep(2)
            result["spans"] = {
                s["name"]: round((s["end"] - s["start"]) / 1e9, 4) for s in spans
            }
            (OUT / "traces").mkdir(parents=True, exist_ok=True)
            (OUT / "traces" / f"{tid}.json").write_text(json.dumps(spans, indent=1))

    def med(where: str, key: str) -> float:
        values = [
            r["spans"].get(key) if key in r.get("spans", {}) else None
            for r in results[where]
        ]
        values = [v for v in values if v is not None]
        return round(statistics.median(values), 3) if values else float("nan")

    span_names = ["run local", "transcode", "extract pose", "retarget", "export gltf"]
    medians = {w: {k: med(w, k) for k in span_names} for w in results}
    medians_total = {
        w: round(statistics.median(r["total_seconds"] for r in results[w]), 3)
        for w in results
    }
    return {"mode": "compare", "version": git_version(), "image": image, "runs": args.runs,
            "median_total_s": medians_total, "median_span_s": medians, "results": results}  # fmt: skip


def mode_overhead(args) -> dict:
    """Median end-to-end (job created to finished, from the job row) with
    tracing off and on, in alternating blocks, one job at a time."""
    clip = next(c for c in make_clips() if c.name == "medium_720")
    samples: dict[str, list[float]] = {"off": [], "on": []}
    client: dict[str, list[float]] = {"off": [], "on": []}
    blocks = ["off", "on"] * args.blocks
    for block in blocks:
        log(f"overhead: tracing {block}, {args.per_block} jobs")
        recreate(
            ["api", "worker"],
            {"OTEL_SDK_DISABLED": "true" if block == "off" else "false"},
        )
        api = Api("obs-overhead")
        submit(
            api, clip.name, clip.path, note="warm-up"
        )  # first job after a restart loads the model
        for _ in range(args.per_block):
            run = submit(api, clip.name, clip.path)
            samples[block].append(run.server_e2e_s)
            client[block].append(run.client_e2e_s)
            api.delete_asset(run.asset_id)
    recreate(["api", "worker"], {"OTEL_SDK_DISABLED": "false"})
    off, on = statistics.median(samples["off"]), statistics.median(samples["on"])
    test = median_difference_test(samples["off"], samples["on"])
    log(f"  median off {off:.3f}s, on {on:.3f}s ({(on - off) / off * 100:+.2f}%); "
        f"95% CI of the difference {test['ci95_s']}, permutation p={test['p_value']}")  # fmt: skip
    return {"mode": "overhead", "version": git_version(), "clip": clip.name,
            "blocks": args.blocks, "per_block": args.per_block,
            # Profiling is not part of OTEL_SDK_DISABLED; run with
            # PYROSCOPE_SERVER_ADDRESS= to keep it off in both blocks.
            "pyroscope": os.environ.get("PYROSCOPE_SERVER_ADDRESS", "compose default (on)"),
            "server_e2e_off": summary(samples["off"]), "server_e2e_on": summary(samples["on"]),
            "client_e2e_off": summary(client["off"]), "client_e2e_on": summary(client["on"]),
            "overhead_pct_median": round((on - off) / off * 100, 2), "noise_test": test,
            "samples": samples}  # fmt: skip


def median_difference_test(
    off: list[float], on: list[float], rounds: int = 20_000
) -> dict:
    """Is the difference between two medians more than run-to-run noise?

    Two answers, both from resampling the measured runs (no assumption that
    the times are normally distributed):
    - a 95% bootstrap interval for median(on) - median(off): if it contains
      0, the data cannot tell the two apart;
    - a two-sided permutation test: how often a random relabelling of the
      runs into "on" and "off" gives a median difference at least as large as
      the observed one. Seeded, so a rerun on the same samples gives the same
      numbers.
    """
    import random

    rng = random.Random(0)
    observed = statistics.median(on) - statistics.median(off)
    boot = sorted(
        statistics.median(rng.choices(on, k=len(on)))
        - statistics.median(rng.choices(off, k=len(off)))
        for _ in range(rounds)
    )
    ci = [round(boot[int(0.025 * rounds)], 3), round(boot[int(0.975 * rounds) - 1], 3)]
    pooled, extreme = off + on, 0
    for _ in range(rounds):
        rng.shuffle(pooled)
        diff = statistics.median(pooled[len(off) :]) - statistics.median(
            pooled[: len(off)]
        )
        extreme += abs(diff) >= abs(observed) - 1e-12
    return {"median_diff_s": round(observed, 3), "ci95_s": ci, "p_value": round(extreme / rounds, 4),
            "rounds": rounds}  # fmt: skip


def mode_s3retry(args) -> dict:
    """Object storage that resets some connections: botocore's own retries
    inside one storage call, recorded on the stage span (rigforge.s3.*
    attributes, s3.attempt_failed events), not the job-level retry of c2."""
    clips = {c.name: c for c in make_clips()}
    api = Api("obs-s3retry")
    clear_toxics()
    # Each new connection through the proxy is reset with this probability;
    # botocore opens a new one for the next attempt, which rolls again.
    toxicity = args.toxicity
    log(f"s3retry: reset_peer on {toxicity:.0%} of object-storage connections")
    body = json.dumps({"name": "flaky", "type": "reset_peer", "stream": "downstream",
                       "toxicity": toxicity, "attributes": {"timeout": 0}}).encode()  # fmt: skip
    req = urllib.request.Request(f"{TOXIPROXY}/proxies/minio/toxics", data=body, method="POST",
                                 headers={"Content-Type": "application/json"})  # fmt: skip
    urllib.request.urlopen(req, timeout=5).read()
    try:
        runs = [
            submit(
                api,
                "short_720",
                clips["short_720"].path,
                note=f"S3 reset {toxicity:.0%}",
            )
            for _ in range(args.runs)
        ]
    finally:
        untoxic("flaky")
    provider.force_flush()
    storage_spans = {}
    for run in runs:
        spans = wait_trace(run, timeout=120)
        analyse(run, spans)
        rows = []
        for sp in spans:
            a = sp["attrs"]
            if "rigforge.s3.attempts" not in a:
                continue
            rows.append({
                "span": sp["name"], "service": sp["service"],
                "duration_s": round((sp["end"] - sp["start"]) / 1e9, 4),
                **{k: a[k] for k in sorted(a) if k.startswith("rigforge.s3.")},
                "events": [e for e in sp["events"] if e["name"] == "s3.attempt_failed"],
            })  # fmt: skip
        storage_spans[run.trace_id] = rows
        retried = [r for r in rows if int(r.get("rigforge.s3.retries", 0)) > 0]
        log(f"  {run.trace_id} {run.status} job attempts={run.attempts} outcomes={run.outcomes} "
            + "; ".join(f"{r['span']}: {r['rigforge.s3.attempts']} attempts / "
                        f"{r['rigforge.s3.calls']} calls" for r in rows))  # fmt: skip
        if not retried:
            log("    (no storage retry on this job)")
    for run in runs:
        api.delete_asset(run.asset_id)
    return {"mode": "s3retry", "version": git_version(), "toxicity": toxicity,
            "results": runs, "storage_spans": storage_spans}  # fmt: skip


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "mode",
        choices=[
            "load",
            "faults",
            "s3retry",
            "compare",
            "overhead",
            "ab",
            "cpulimit",
            "all",
        ],
        nargs="?",
        default="all",
    )
    parser.add_argument("--jobs", type=int, default=30)
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument(
        "--runs", type=int, default=5, help="compare, ab: runs per side; s3retry: jobs"
    )
    parser.add_argument(
        "--images",
        default="rigforge-worker:before,rigforge-worker",
        help="ab: two worker images, before,after",
    )
    parser.add_argument(
        "--cpus",
        default="none,1,1.5,2,4",
        help="cpulimit: CPU limits to compare, 'none' = unlimited",
    )
    parser.add_argument(
        "--blocks", type=int, default=2, help="overhead: off/on block pairs"
    )
    parser.add_argument(
        "--toxicity",
        type=float,
        default=0.5,
        help="s3retry: share of object-storage connections reset",
    )
    parser.add_argument(
        "--per-block", type=int, default=5, help="overhead: jobs per block"
    )
    args = parser.parse_args()
    modes = (
        ["load", "faults", "compare", "overhead"] if args.mode == "all" else [args.mode]
    )
    for mode in modes:
        result = globals()[f"mode_{mode}"](args)
        save(mode, result)
    provider.shutdown()


if __name__ == "__main__":
    sys.exit(main())
