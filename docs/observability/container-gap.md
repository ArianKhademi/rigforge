# Why the worker is 2× slower in a container

Phase 1 found that the same clip takes 4.299 s natively and 8.822 s in the
worker image (median of 5 each), and that the whole gap is in the
`extract pose` span: 3.982 s vs 8.479 s
([THICKNESS_REPORT.md](../../THICKNESS_REPORT.md), criterion 6). This page
records what was checked to explain that, what was changed, and what the
change measured. Raw numbers are in
[evidence/container-gap/](evidence/container-gap/).

## Setup and a caveat about noise

Apple M4 (4 performance + 6 efficiency cores), Docker Desktop VM with 10
vCPUs. The investigation below first ran on a busy VM (this section); the
key measurements were then repeated on a clean one
([Rerun on a clean VM](#rerun-on-a-clean-vm)), and they hold.

During the first pass the VM had 7.75 GiB and another project's kind
cluster ran in it. Its node held about 4.4 GiB and about one CPU even when idle.
The VM's 1 GiB swap was full (1000 of 1024 MB used, 84 MB free). Container
timings in this window are slower and noisier than in Phase 1: the same run
ranged from 10.7 s to 15.7 s, and one run during a concurrent load took
120 s. Every comparison below alternates its two sides so both see the
same background.

## What `extract pose` is made of

`scripts/pose_bench.py` splits the stage into importing MediaPipe, loading
the model, decoding every frame through ffmpeg, and per-frame inference. It
also records CPU time, thread count and a fixed pure-Python loop. Three
runs each, sample clip (156 frames, 720×720):

| | native | container |
| --- | --- | --- |
| model load (s) | 0.141–0.495 | 0.202–0.323 |
| decode all frames (s) | 0.126–0.201 | 0.323–0.389 |
| inference, all frames (s) | 3.257–3.567 | 9.921–10.963 |
| inference per frame, median (ms) | 19.06–20.27 | 58.21–61.20 |
| CPU time ÷ wall time during inference | 0.99–1.01 | 0.98–1.02 |
| threads in the process | 17–18 | 28–29 |
| 5M-iteration Python loop (s) | 0.149–0.205 | 0.193–0.200 |

Inference is the gap: about 3× per frame, 6.4–7.7 s on this clip (the
difference between the two inference ranges).
Loading the model, decoding and the interpreter account for under half a
second between them.

## Hypotheses

| Hypothesis | Check | Result |
| --- | --- | --- |
| CPU limit / CFS throttling | worker has no CPU limit in compose or in `deploy/k8s/base/worker.yaml`; `/sys/fs/cgroup/cpu.max` in the container is `max 100000` | ruled out |
| emulated architecture | `docker image inspect` → `arm64`; `uname -m` in the container → `aarch64` | ruled out |
| container sees fewer cores | `nproc` and `os.cpu_count()` → 10 in both | ruled out |
| model load time | 0.2–0.3 s in the container, 0.1–0.5 s natively | ruled out |
| frame decode | 0.32–0.39 s vs 0.13–0.20 s for all 156 frames | small: at most ~0.2 s of the gap |
| more threads (oversubscription) | container has 28–29 threads vs 17–18; inference CPU/wall is ~1.0 in both, so one core does the work either way. `OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1` left 29 threads and 71.64 ms/frame vs 72.80 ms without it (same window) | ruled out |
| missing SIMD features in the VM | the VM's `/proc/cpuinfo` lists `fphp asimdhp asimddp i8mm bf16`, the M4's FP16, dot-product, I8MM and BF16; `CPU part` is `0x000` (the VM does not identify the core) | features present; the unidentified core is a lead, not a finding |
| vCPUs run on efficiency cores | native run forced to efficiency cores (`taskpolicy -b`): 66.23 ms/frame, Python loop 0.631 s. Sustained 30× Python loop: native median 0.269 s, container 0.395 s (max 1.609 s) | **partly**: under sustained load the VM's vCPU is ~1.5× slower than a native process; the 3× in inference is more than that |
| MediaPipe build differences | the macOS wheel and the Linux aarch64 wheel are the same version (1.0.0) but different binaries; with the same cores and features, inference is 3× slower in the Linux one | **most likely remainder**, not proven: the Python profiler cannot see into it (below) |

## What profiling could and could not show

Pyroscope's Python agent samples Python threads only. MediaPipe runs
inference on its own native threads behind a ctypes call, so a 30-minute
worker profile attributes almost nothing to pose inference. The biggest
self-time frames were import machinery and `Condition.wait`: the Python
thread waiting for MediaPipe's dispatch thread. To go further would need a
native profiler (`perf` with symbols for MediaPipe's shared library) in the
VM. That was not done.

MediaPipe 1.0's Python API also exposes no XNNPACK thread count, so
inference cannot be spread over more cores from this code.

## The change that was made

Frame decode now runs ahead on a background thread, two frames at a time
(`media.prefetch`), so ffmpeg's next frame is read while MediaPipe works
on the current one. Outputs are byte-identical: `motion.glb` and
`motion.bvh` from the sample clip match the previous build's with `cmp`.
Memory stays at three frames.

Before/after, worker image without and with the change, alternating, 5
runs each (`scripts/obs_load.py ab`,
`evidence/container-gap/ab-20261207-161316.json`):

| | before median (s) | after median (s) | change |
| --- | --- | --- | --- |
| total | 13.306 | 12.594 | −5.35% |
| extract pose | 11.970 | 11.655 | −2.63% |

Before, extract pose: 12.334, 15.718, 11.970, 11.729, 10.713 s.
After: 11.655, 15.369, 11.330, 10.694, 11.808 s.

**This is not a measurable improvement.** The two sets overlap almost
entirely, and the change is smaller than the run-to-run spread. The
decode-only pass bounds the possible gain at ~0.3–0.4 s. An earlier
attempt at the same A/B ran while the other project's load was active. Its
"before" runs took 17–128 s, and its −31% median is noise, kept in
`ab-20261207-161018.json` only as an example of what the contention does.

## Rerun on a clean VM

Docker Desktop later restarted its VM (an engine update, 29.9.3 to
29.10.1, and a resize to 14 GiB). Everything above was measured before
that, with swap full. So the benchmark, the stage comparison and the A/B
were repeated with the other project's cluster stopped: 12.3 GiB free and
23 MiB of swap in use at the start
([evidence/container-gap/vm-state-clean.txt](evidence/container-gap/vm-state-clean.txt)).
Native and container runs alternate.

`scripts/pose_bench.py`, 3 runs each
(`bench-native-clean.jsonl`, `bench-container-clean.jsonl`):

| | native | container |
| --- | --- | --- |
| model load (s) | 0.267–0.341 | 0.106–0.404 |
| decode all frames (s) | 0.100–0.121 | 0.155–0.448 |
| inference, all frames (s) | 2.657–2.683 | 7.896–8.002 |
| inference per frame, median (ms) | 16.66–16.89 | 50.35–50.59 |
| CPU time ÷ wall time during inference | 1.04–1.05 | 1.02 |
| threads in the process | 17 | 28–29 |
| 5M-iteration Python loop (s) | 0.155–0.164 | 0.191–0.193 |

Both sides are faster than on the busy VM, and the ratio is unchanged:
inference is 3.0× slower per frame in the container.

`scripts/obs_load.py compare`, 5 runs each
(`compare-clean-20261207-230237.json`): total 4.26–4.34 s natively and
8.71–8.89 s in the container, extracting 3.895–3.975 s vs 8.395–8.551 s.
That reproduces Phase 1 (4.299 s vs 8.822 s medians) to within a few
hundredths of a second.

Prefetch A/B, 5 runs each, alternating
(`ab-clean-20261207-230421.json`):

| | before median (s) | after median (s) | change |
| --- | --- | --- | --- |
| total | 8.962 | 8.904 | −0.65% |
| extract pose | 8.620 | 8.549 | −0.82% |

Before, extract pose: 9.047, 8.618, 8.620, 8.659, 8.544 s.
After: 8.549, 8.561, 8.572, 8.492, 8.516 s.

With the noise gone, the effect is visible but small: about 0.07 s on a
3.9 s gap, under 1%. That fits the decode-only bound above (decode is
0.16–0.45 s for the whole clip in the container). The busy-VM A/B's −2.63%
was mostly noise.

## Conclusion

The container gap is pose inference, on one core, about 3× slower per frame.
Neither throttling, emulation, core count, model load, decode, thread pools
nor missing CPU features explains it. Two causes remain. On this hybrid-core
Mac, the VM's vCPUs run measurably slower than a native process under
sustained load. And MediaPipe's Linux aarch64 build is very likely slower
than its macOS build on the same cores. Neither can be fixed from this
repository. Options that could: run workers on Linux hosts, where there is
no VM (the hosted k3s VM has the same VM issue); a MediaPipe build tuned for
the target; or a GPU delegate. The prefetch change is kept because it is
correct and costs nothing, but on a clean VM it removed under 1% of the
stage time and closed none of the gap that matters.
