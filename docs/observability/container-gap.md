# Why the worker is 3× slower at pose inference in a container

Phase 1 found that the same clip takes 4.299 s natively and 8.822 s in the
worker image (median of 5 each), and that the whole gap is in the
`extract pose` span: 3.982 s vs 8.479 s
([THICKNESS_REPORT.md](../../THICKNESS_REPORT.md), criterion 6). This page
records what was checked to explain that, what was ruled out, and the root
cause that was eventually found. Raw numbers are in
[evidence/container-gap/](evidence/container-gap/).

## Summary

- **Symptom.** Pose inference takes 16.7 ms per frame natively on the M4 and
  50 ms in the worker container on the same Mac. That costs 8.5 s instead of
  4.0 s for `extract pose` on the sample clip.
- **Root cause.** On macOS, MediaPipe's XNNPACK runs the model's matrix
  multiplications on the M4's SME2 matrix unit, through Arm's KleidiAI
  kernels. Docker Desktop's Linux kernel is built without SVE/SME
  (`# CONFIG_ARM64_SVE is not set`), so inside its VM the CPU reports no
  SME and XNNPACK falls back to NEON. That is about 3× slower per frame for
  this model.
- **Evidence.** With SME hidden from a native process (a small
  `sysctlbyname` interposer), native inference drops to the container's
  speed: 51.1–51.5 ms vs 49.8–50.5 ms per frame, 5 runs each. Profiles
  show `kai_*_sme2_mopa` kernels natively and
  `xnn_f32_gemm_minmax_ukernel_*_neonfma` in the container and in the
  SME-hidden native run. [Root cause: SME2](#root-cause-sme2).
- **Fix or limitation.** Nothing inside the container can enable an
  instruction set the kernel does not support. Linux VMs on this Mac with an
  SVE/SME kernel do get SME: the Lima VM (Ubuntu kernel) that runs the self-hosted single-node k3s cluster lists
  `sme2`. Production Linux servers available today do not have SME, so they
  would run the NEON (Arm) or AVX (x86) path. See
  [What other machines would see](#what-other-machines-would-see).
- **Ruled out.** CPU limits and throttling, emulation, core count, model
  load, frame decode, thread pools, missing NEON/FP16/I8MM features, a
  GPU/Metal delegate (both sides log the XNNPACK CPU delegate), library
  versions (same mediapipe 1.0.0 and numpy 2.4.6). On a clean VM, slower
  vCPUs are ruled out too: container ≈ native without SME.

The sections below are in the order the investigation happened. The early
ones record hypotheses that were later superseded.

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
| vCPUs run on efficiency cores | native run forced to efficiency cores (`taskpolicy -b`): 66.23 ms/frame, Python loop 0.631 s. Sustained 30× Python loop: native median 0.269 s, container 0.395 s (max 1.609 s) | **partly**, on the busy VM only; on a clean VM the container matches native once SME is hidden ([Root cause](#root-cause-sme2)) |
| MediaPipe build differences | the macOS wheel and the Linux aarch64 wheel are the same version (1.0.0) but different binaries; with the same cores and features, inference is 3× slower in the Linux one | superseded: the difference is not the build but SME2, which the macOS build can use and the container's kernel cannot ([Root cause](#root-cause-sme2)) |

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

## Root cause: SME2

The last open hypothesis was a difference between the MediaPipe builds. A
round on a clean VM (the other project's cluster stopped, 12.3 GiB available, 442 MiB of
swap left over from earlier;
[vm-state.txt](evidence/container-gap/sme/vm-state.txt)) tested it
directly. Evidence is in [evidence/container-gap/sme/](evidence/container-gap/sme/).

**Which backend runs.** `pose_bench.py` now records what MediaPipe and
TensorFlow Lite print while the landmarker starts (`backend_log`) and the
wheel versions (`versions`). Both sides log `Created TensorFlow Lite XNNPACK
delegate for CPU.` The native process also creates a GL context (`GL
version: 2.1 (2.1 Metal - 90.5), renderer: Apple M4`), which MediaPipe uses
for image plumbing; inference does not run there. The worker already
requests `Delegate.CPU` (`worker/rigforge_worker/pose.py`), so "forcing CPU
natively" was the state all along. Versions: mediapipe 1.0.0 and numpy
2.4.6 on both sides; opencv-contrib-python 5.0.0.93 natively vs 5.1.0.95 in
the image (not on the inference path).

**What the CPU offers.** The M4 reports SME and SME2
(`sysctl hw.optional.arm.FEAT_SME2: 1`). Docker Desktop's VM lists NEON,
FP16, dot product, I8MM and BF16 but no `sme`, and its kernel config
explains why: `# CONFIG_ARM64_SVE is not set`. Linux's SME support depends
on SVE, so this kernel cannot hand SME to any process. Docker Desktop
and the Lima VM of the self-hosted k3s cluster both run on Apple's Virtualization.framework. The
Lima VM's Ubuntu kernel has `CONFIG_ARM64_SVE=y` and `CONFIG_ARM64_SME=y`,
and its `/proc/cpuinfo` lists `sme2`
([cpu-features.txt](evidence/container-gap/sme/cpu-features.txt)). So the
hypervisor does pass SME through, and the Docker Desktop kernel is the
piece that drops it.

**Profiles.** macOS `sample` on the native run (5 s of inference each):

| | hottest MediaPipe frames |
| --- | --- |
| native | `xnn_f32_dwconv_*__neonfma` (depthwise convolutions, 1,724 of 2,782 MediaPipe samples), then KleidiAI's SME kernels: `kai_kernel_lhs_pack_f32p2vlx1_f32_sme`, `kai_kernel_lhs_imatmul_pack_x32p2vlx1_x32p_sme`, `kai_kernel_matmul_clamp_f32_f32p2vlx1_f32p2vlx1biasf32_sme2_mopa`, and unsymbolised frames next to them |
| native, SME hidden | `xnn_f32_gemm_minmax_ukernel_6x8__asm_aarch64_neonfma_ld128`: 3,248 of 4,159 MediaPipe samples |

`perf` in a privileged copy of the worker image (`linux-perf` added):
`xnn_f32_gemm_minmax_ukernel_7x8__asm_aarch64_neonfma_ld128_2` takes 54.99%
of all samples, then the same two depthwise kernels (8.96%, 7.87%).
([sample-native-sme.txt](evidence/container-gap/sme/sample-native-sme.txt),
[sample-native-nosme.txt](evidence/container-gap/sme/sample-native-nosme.txt),
[perf-container.txt](evidence/container-gap/sme/perf-container.txt).)
The matrix multiplications are the model's bulk. With SME they run as
outer products on the matrix unit (`mopa`); without it, on NEON.

**The decisive test.** [`scripts/hide_sme/hide_sme.c`](../../scripts/hide_sme/hide_sme.c)
interposes `sysctlbyname` and answers 0 for every `hw.optional.arm.*SME*`
query. Loaded with `DYLD_INSERT_LIBRARIES`, it takes SME away from a native
process and changes nothing else: same cores, same macOS, no VM. It logged
seven SME queries from the process (`FEAT_SME`, `FEAT_SME2`, ...). Then
`pose_bench.py`, 5 runs of each, alternating
(`bench-native.jsonl`, `bench-native-nosme.jsonl`, `bench-container.jsonl`):

| | inference per frame, median (ms) | inference, all 156 frames (s) | CPU ÷ wall | 5M-iteration Python loop (s) |
| --- | --- | --- | --- | --- |
| native | 16.66–16.89 | 2.640–2.747 | 1.04–1.05 | 0.142–0.156 |
| native, SME hidden | 51.13–51.52 | 8.076–8.212 | 1.01–1.02 | 0.141–0.169 |
| container | 49.77–50.48 | 7.860–8.317 | 1.02–1.03 | 0.158–0.173 |

Hiding SME alone makes native inference 3.1× slower and puts it at the
container's speed: the container is in fact 2–3% faster than SME-less
native. The whole gap is SME2. Nothing else about the VM, the Linux build
or the container costs anything measurable here. The vCPU slowdown seen in
the first pass (1.5× on a sustained Python loop) was a property of the busy
VM. On the clean VM the Python loop differs by about 10%, and inference not
at all once SME is out of the picture.

### Fix inside the container?

None that keeps the output identical. The container cannot use an
instruction the kernel does not enable. MediaPipe 1.0's Python API does
not expose XNNPACK's thread count or FP16 inference. Inference uses one
core either way (CPU ÷ wall ≈ 1.0).

The one lever is the model. The smaller `pose_landmarker_full` model in the
same container: 12.85–12.95 ms per frame, 2.05–2.10 s for the clip (3 runs,
`bench-container-fullmodel.jsonl`), faster than native `heavy` with SME.
But it is a different model, and its landmarks are not the same. The
worker pins `heavy` by checksum because the model decides what motion comes
out (`worker/Dockerfile`). Switching is a quality decision that needs the
retargeting evaluation, not a performance fix, so it was not made.

Running the container on a kernel that enables SME is the real fix on this
Mac. Lima's VM does, and so does the self-hosted single-node k3s cluster that runs in it.
For Docker Desktop that would need an SVE/SME kernel from Docker.

### What other machines would see

Not measured here, so stated as what the profiles imply, not as numbers:

- **Production Linux on Arm** (AWS Graviton 2/3/4, Ampere, Azure Cobalt,
  Google Axion): none of these CPUs implement SME, so XNNPACK takes the
  same NEON/SVE path as this container. Expect the container's profile:
  GEMM-bound, one core per job, at that core's NEON speed.
- **Production Linux on x86**: XNNPACK's AVX2/AVX-512 kernels, also
  without a matrix unit for FP32. Same shape, different constant.
- **With a GPU**: MediaPipe's GPU delegate on Linux needs OpenGL ES through
  EGL inside the container, with the GPU and its driver exposed. The worker
  uses the CPU delegate on purpose (`pose.py`). Docker Desktop on a Mac
  cannot give a container the Apple GPU at all. A GPU node would move pose
  off the CPU entirely; whether it is faster for one person at 720p was not
  measured.
- **Apple silicon, native or in a Linux VM with an SME kernel**: the fast
  path measured above. The self-hosted k3s cluster runs in such a VM on this Mac. After the merge,
  the fastest `extract pose` span there was 3.968 s for the sample clip,
  against 8.4–8.6 s on Docker Desktop's NEON path. That is a time the NEON
  path cannot reach on these cores, so the SME kernels are in use there. The
  other five jobs took 7.7–34.0 s, because another project's load test was
  using the same Mac at the time. Treat this as evidence of the code path,
  not as a benchmark ([evidence/phase3/hosted-after-merge.txt](evidence/phase3/hosted-after-merge.txt)).

## Conclusion

The container gap is pose inference, on one core, about 3× slower per frame.
The cause is one CPU feature. Natively the M4's SME2 matrix unit runs the
model's matrix multiplications. Docker Desktop's linuxkit kernel is built
without SVE/SME, so in the container XNNPACK uses NEON. Hiding SME from a
native run reproduces the container's speed to within 3%.

The earlier hypotheses fall away:
- throttling, emulation, core count, model load, decode, threads, missing
  NEON features: checked and ruled out (table above);
- slower vCPUs: real on the busy VM, not on a clean one;
- "the Linux build of MediaPipe is slower": only in that the macOS build
  can see SME.

The prefetch change is kept because it is correct and costs nothing, but on
a clean VM it removed under 1% of the stage time and closed none of the gap.
