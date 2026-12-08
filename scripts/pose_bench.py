#!/usr/bin/env python3
"""Where does "extract pose" spend its time? Splits the stage into its parts
and measures each, so a native run and a container run can be compared part
by part (THICKNESS_REPORT.md, criterion 6; docs/observability/container-gap.md).

    worker/.venv/bin/python scripts/pose_bench.py <video> [--model PATH] [--runs N]

Prints one JSON object:

    import_s        importing mediapipe
    load_s          creating the PoseLandmarker (reads the 30 MB model)
    decode_s        decoding every frame through ffmpeg, no inference
    detect_s        detect_for_video over every frame (decode excluded)
    detect_ms_p50   median per-frame inference time
    cpu_s           user+system CPU time during the detect pass
    parallelism     cpu_s / detect_s: how many cores inference kept busy
    threads         threads in the process during inference (native included)
    python_loop_s   a fixed pure-Python loop: interpreter speed on one core
    machine, cpus   platform.machine() and os.cpu_count()
    backend_log     what MediaPipe and TensorFlow Lite print to stderr while
                    the landmarker is created and runs its first frames (the
                    delegate actually used, e.g. "XNNPACK delegate for CPU",
                    and any GPU, Metal or OpenGL set-up)
    versions        mediapipe, numpy and opencv versions and the wheel tag

Frames are streamed, never held all at once (the project never loads a
whole video into memory).
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import statistics
import subprocess
import sys
import time
from pathlib import Path


def thread_count() -> int:
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("Threads:"):
                    return int(line.split()[1])
    except OSError:
        pass
    # macOS: one line per thread, plus a header.
    out = subprocess.run(
        ["ps", "-M", "-p", str(os.getpid())],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    return max(len(out.strip().splitlines()) - 1, 0)


class CaptureStderr:
    """Collect what native code writes to file descriptor 2. MediaPipe's C++
    side logs there directly, bypassing Python's sys.stderr."""

    def __enter__(self):
        import tempfile

        sys.stderr.flush()
        self._file = tempfile.TemporaryFile(mode="w+b")
        self._saved = os.dup(2)
        os.dup2(self._file.fileno(), 2)
        return self

    def __exit__(self, *_exc):
        sys.stderr.flush()
        os.dup2(self._saved, 2)
        os.close(self._saved)
        self._file.seek(0)
        self.text = self._file.read().decode(errors="replace")
        self._file.close()
        return False


def versions() -> dict:
    from importlib import metadata

    out = {}
    for dist in ("mediapipe", "numpy", "opencv-contrib-python", "opencv-python"):
        try:
            d = metadata.distribution(dist)
        except metadata.PackageNotFoundError:
            continue
        wheel = d.read_text("WHEEL") or ""
        tags = [
            line.split(":", 1)[1].strip()
            for line in wheel.splitlines()
            if line.startswith("Tag:")
        ]
        out[dist] = {"version": d.version, "tags": tags}
    return out


def python_loop() -> float:
    started = time.perf_counter()
    total = 0
    for i in range(5_000_000):
        total += i * i % 7
    return time.perf_counter() - started


def run_once(video: Path, model: Path) -> dict:
    from rigforge_worker import media

    started = time.perf_counter()
    import mediapipe as mp
    from mediapipe.tasks import python as mp_tasks
    from mediapipe.tasks.python import vision

    import_s = time.perf_counter() - started
    import numpy as np

    info = media.probe(video)

    started = time.perf_counter()
    frames = sum(1 for _ in media.read_frames(video, info.width, info.height))
    decode_s = time.perf_counter() - started

    options = vision.PoseLandmarkerOptions(
        base_options=mp_tasks.BaseOptions(
            model_asset_path=str(model), delegate=mp_tasks.BaseOptions.Delegate.CPU
        ),
        running_mode=vision.RunningMode.VIDEO,
        num_poses=1,
    )
    capture = CaptureStderr().__enter__()
    started = time.perf_counter()
    landmarker = vision.PoseLandmarker.create_from_options(options)
    load_s = time.perf_counter() - started

    per_frame, threads = [], 0
    cpu_before = os.times()
    with landmarker:
        for index, frame in enumerate(
            media.read_frames(video, info.width, info.height)
        ):
            image = mp.Image(
                image_format=mp.ImageFormat.SRGB, data=np.ascontiguousarray(frame)
            )
            t = time.perf_counter()
            landmarker.detect_for_video(image, round(index * 1000 / media.FPS))
            per_frame.append(time.perf_counter() - t)
            if index == 10:
                threads = thread_count()
            if index == 2:
                # The delegate is set up by the first inference; stop
                # capturing so the timed frames write to a real stderr.
                capture.__exit__(None, None, None)
    if capture._file and not capture._file.closed:
        capture.__exit__(None, None, None)
    cpu_after = os.times()
    detect_s = sum(per_frame)
    cpu_s = (cpu_after.user - cpu_before.user) + (cpu_after.system - cpu_before.system)
    return {
        "frames": frames,
        "import_s": round(import_s, 3),
        "load_s": round(load_s, 3),
        "decode_s": round(decode_s, 3),
        "detect_s": round(detect_s, 3),
        "detect_ms_p50": round(1000 * statistics.median(per_frame), 2),
        "cpu_s": round(cpu_s, 3),
        "parallelism": round(cpu_s / detect_s, 2) if detect_s else None,
        "threads": threads,
        "backend_log": [line for line in capture.text.splitlines() if line.strip()],
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("video")
    parser.add_argument(
        "--model",
        default=os.environ.get(
            "POSE_MODEL_PATH", "worker/models/pose_landmarker_heavy.task"
        ),
    )
    parser.add_argument(
        "--runs",
        type=int,
        default=1,
        help="repeat the pass in this process (first includes import)",
    )
    args = parser.parse_args()
    runs = [run_once(Path(args.video), Path(args.model)) for _ in range(args.runs)]
    print(
        json.dumps(
            {
                "machine": platform.machine(),
                "system": platform.system(),
                "python": sys.version.split()[0],
                "cpus": os.cpu_count(),
                "versions": versions(),
                "python_loop_s": round(python_loop(), 3),
                "runs": runs,
            }
        )
    )


if __name__ == "__main__":
    main()
