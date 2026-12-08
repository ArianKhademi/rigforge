# Worker CPU request and limit

Until this change no Rigforge container had a CPU limit. That meant the
Kubernetes dashboard's CPU-throttling panel had nothing to show
(`container_cpu_cfs_throttled_periods_total` only counts for a container
with a CFS quota). Before setting one, the cost of a limit was measured.

## Method

`scripts/obs_load.py cpulimit --cpus none,1,1.5,2,3 --runs 5` runs the
sample clip through `rigforge-worker run` in the worker image under
`docker run --cpus N`. That sets the same CFS quota (N × 100 ms per 100 ms
period) as a Kubernetes CPU limit of N. Limits alternate within each round,
so they share whatever background load there is. After each run it reads
the container's `/sys/fs/cgroup/cpu.stat`. Run on a clean VM (the other
project's cluster stopped), 2026-12-08 06:57–07:02 UTC (local clock in the
log: 01:57–02:02 EST).
Raw output: [evidence/phase3/cpulimit-20261208-020220.json](evidence/phase3/cpulimit-20261208-020220.json).

Each run is a fresh process, so it includes Python start-up, imports and
model load. A worker pod pays those once, not per job.

## Results

Medians of 5:

| CPU limit | total (s) | transcode (s) | extract pose (s) [range] | CPU time (s) | periods throttled | throttled time (s) |
| --- | --- | --- | --- | --- | --- | --- |
| none | 9.144 | 0.383 | 8.763 [8.603–9.027] | 13.19 | 0 of 0 | 0 |
| 3 | 9.461 | 0.622 | 8.787 [8.644–9.120] | 12.51 | 9 of 99 | 2.15 |
| 2 | 9.927 | 0.923 | 8.920 [8.654–8.984] | 12.39 | 13 of 105 | 3.47 |
| 1.5 | 10.510 | 1.603 | 8.891 [8.727–9.016] | 12.56 | 20 of 110 | 6.32 |
| 1 | 12.292 | 2.505 | 9.738 [9.363–9.882] | 12.77 | 121 of 129 | 11.83 |

"Throttled time" is the kernel's `throttled_usec`, summed over the CPUs the
container's threads were waiting for, so it can exceed wall time.

What it shows:

- **Pose needs one core, not more.** Inference keeps one core busy
  (CPU ÷ wall ≈ 1.0, [container-gap.md](container-gap.md)). From 1.5 CPUs
  up, the pose stage's range overlaps the unlimited one. At 1 CPU it is
  11% slower: everything else in the process (the frame-decoding ffmpeg,
  the prefetch thread) competes for the same core.
- **Transcode is what a limit costs.** ffmpeg uses many threads: 0.383 s
  unlimited, 0.622 s at 3 CPUs, 0.923 s at 2, 2.505 s at 1.
- **Start-up is bursty.** A run uses about 12.5–13.5 s of CPU in about
  9 s of wall time. The excess is mostly start-up: imports and model load
  run several threads at once. That is where the throttled periods at 2–3
  CPUs come from, not from pose.

## Choice

`deploy/k8s/base/worker.yaml`: request `cpu: "1"`, limit `cpu: "3"`.

- The **request** of one core matches what pose uses, so the scheduler
  does not place a worker on a node that cannot give it a core.
- The **limit** of 3 leaves pose where it was (8.787 vs 8.763 s median,
  within the run-to-run spread) and costs transcode about 0.24 s on this
  clip. A limit of 2 would cost pose 1.8% and transcode 0.54 s, so it was
  not used.

On the self-hosted single-node k3s cluster (a Lima VM with 4 vCPUs) the node had 1,285m of CPU requested before
the change. The worker's request going from 500m to 1 adds 500m.
