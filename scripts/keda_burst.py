#!/usr/bin/env python3
"""A burst of jobs against the kind deployment, with and without KEDA scaling
the workers (`make deploy-kind-keda` first). Every number is measured by the
run and written to tmp/obs/keda-<timestamp>.json.

    scripts/keda_burst.py fixed   KEDA's ScaledObject removed, 1 worker
    scripts/keda_burst.py keda    the ScaledObject applied (1 to 4 workers)
    scripts/keda_burst.py both    fixed, then keda

Each run uploads --jobs copies of one clip as fast as the uploads go, then
samples every 2 s until every job has finished:
  - the job stream's consumer-group lag (entries not yet handed to a worker)
    and pending entries (handed out, not yet acknowledged), from XINFO GROUPS
  - the worker Deployment's desired and ready replicas
  - how many jobs are done or failed (from the api)
Drain time is the first job's created_at to the last job's finished_at, from
the job rows.

Needs: the worker venv (for scripts/obs_load.py's api client), ffmpeg,
kubectl with the kind-rigforge context.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("RIGFORGE_URL", "http://localhost:8880")
sys.path.insert(0, str(ROOT / "scripts"))
import obs_load  # reads RIGFORGE_URL at import, so after the default above

CONTEXT = os.environ.get("RIGFORGE_KUBE_CONTEXT", "kind-rigforge")
OVERLAY = ROOT / "deploy/k8s/overlays/kind-autoscaling"
S3_PORT = os.environ.get("RIGFORGE_S3_PORT", "9900")


def kubectl(*args: str, stdin: str | None = None, check: bool = True) -> str:
    out = subprocess.run(
        ["kubectl", "--context", CONTEXT, *args],
        input=stdin, capture_output=True, text=True, check=False,
    )  # fmt: skip
    if check and out.returncode != 0:
        raise RuntimeError(f"kubectl {' '.join(args)}: {out.stderr.strip()}")
    return out.stdout


def stream_group() -> dict:
    """Lag and pending of the "workers" group on the "jobs" stream."""
    raw = kubectl(
        "-n", "rigforge", "exec", "deploy/redis", "--",
        "redis-cli", "--json", "XINFO", "GROUPS", "jobs",
    )  # fmt: skip
    for group in json.loads(raw):
        if group.get("name") == "workers":
            return {"lag": group.get("lag"), "pending": group.get("pending")}
    return {"lag": None, "pending": None}


def replicas() -> dict:
    raw = kubectl("-n", "rigforge", "get", "deployment", "worker", "-o", "json")
    d = json.loads(raw)
    return {
        "desired": d["spec"].get("replicas", 0),
        "ready": d["status"].get("readyReplicas", 0),
    }


def set_mode(mode: str) -> None:
    if mode == "fixed":
        kubectl(
            "-n", "rigforge", "delete", "scaledobject", "worker", "--ignore-not-found"
        )
        kubectl("-n", "rigforge", "scale", "deployment/worker", "--replicas=1")
    else:
        rendered = subprocess.run(
            ["kubectl", "kustomize", str(OVERLAY)],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.replace("http://localhost:9900", f"http://localhost:{S3_PORT}")
        kubectl("apply", "-f", "-", stdin=rendered)
        # KEDA takes the Deployment down to its minimum once the stream is idle.
    deadline = time.time() + 300
    while time.time() < deadline:
        r = replicas()
        if r["desired"] == 1 and r["ready"] == 1:
            return
        time.sleep(3)
    raise TimeoutError(f"{mode}: worker did not settle at 1 replica: {replicas()}")


def burst(mode: str, jobs: int, clip: Path, upload_concurrency: int) -> dict:
    obs_load.log(f"{mode}: settling at 1 worker")
    set_mode(mode)
    group = stream_group()
    if group["lag"]:
        raise RuntimeError(f"stream not idle before the burst: {group}")
    api = obs_load.Api(f"keda-{mode}")
    obs_load.log(f"{mode}: uploading {jobs} jobs ({clip.name})")
    started = time.time()
    with cf.ThreadPoolExecutor(upload_concurrency) as pool:
        done = list(
            pool.map(lambda i: api.upload(clip, f"keda {mode} {i}"), range(jobs))
        )
    uploaded = time.time()
    job_ids = [d["jobId"] for d in done]
    samples = []
    while True:
        states = [api.job(j)["status"] for j in job_ids]
        finished = sum(s in ("done", "failed") for s in states)
        sample = {
            "t": round(time.time() - started, 1),
            **stream_group(),
            **replicas(),
            "finished": finished,
        }
        samples.append(sample)
        obs_load.log(f"  t={sample['t']:6.1f}s lag={sample['lag']} pending={sample['pending']} "
                     f"replicas={sample['desired']}/{sample['ready']} finished={finished}/{jobs}")  # fmt: skip
        if finished == jobs:
            break
        if time.time() - started > 1800:
            raise TimeoutError(f"{mode}: {finished}/{jobs} finished after 30 min")
        time.sleep(2)
    rows = [api.job(j) for j in job_ids]
    created = [obs_load.iso_seconds(r["createdAt"]) for r in rows]
    finished_at = [obs_load.iso_seconds(r["finishedAt"]) for r in rows]
    for d in done:
        api.delete_asset(d["assetId"])
    return {
        "mode": mode,
        "jobs": jobs,
        "clip": clip.name,
        "upload_s": round(uploaded - started, 2),
        "drain_s": round(max(finished_at) - min(created), 2),
        "outcomes": {
            s: sum(r["status"] == s for r in rows) for s in ("done", "failed")
        },
        "max_lag": max((s["lag"] or 0) for s in samples),
        "max_desired_replicas": max(s["desired"] for s in samples),
        "max_ready_replicas": max(s["ready"] for s in samples),
        "samples": samples,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "mode", choices=["fixed", "keda", "both"], nargs="?", default="both"
    )
    parser.add_argument("--jobs", type=int, default=12)
    parser.add_argument(
        "--clip", default="medium_360", help="a clip from obs_load.make_clips()"
    )
    parser.add_argument("--upload-concurrency", type=int, default=4)
    args = parser.parse_args()
    clips = {c.name: c.path for c in obs_load.make_clips()}
    modes = ["fixed", "keda"] if args.mode == "both" else [args.mode]
    results = [
        burst(m, args.jobs, clips[args.clip], args.upload_concurrency) for m in modes
    ]
    for r in results:
        obs_load.log(f"{r['mode']:5s} drain {r['drain_s']}s, max lag {r['max_lag']}, "
                     f"max replicas {r['max_ready_replicas']}, outcomes {r['outcomes']}")  # fmt: skip
    path = obs_load.save("keda", {"version": obs_load.git_version(), "context": CONTEXT,
                                  "runs": results})  # fmt: skip
    obs_load.log(f"wrote {path}")
    obs_load.provider.shutdown()


if __name__ == "__main__":
    sys.exit(main())
