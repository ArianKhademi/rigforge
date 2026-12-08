# Worker autoscaling with KEDA

The workers scale on the backlog of the `jobs` stream: a KEDA
`ScaledObject` (`deploy/k8s/components/autoscaling/scaledobject.yaml`)
with the `redis-streams` scaler, 1 to 4 replicas.

## What it scales on

The `workers` consumer group has two numbers. **Pending** is entries a
worker has read and not yet acknowledged. A worker takes one job at a time,
so pending is the number of busy workers. It can never exceed the replica
count, so it can never ask for more replicas. **Lag** is entries no worker
has read yet: the real backlog. The trigger targets lag, one waiting job per
replica (`lagCount: "1"`). That needs Redis 7 or newer; the deployment runs
`redis:7-alpine`.

Scale-down is deliberate: the HPA waits 60 s after the last
above-target reading, then removes at most one pod every 30 s. A worker
being removed gets SIGTERM, finishes its job (grace period 120 s) and
exits; a job it could not finish is reclaimed from the stream by another
worker.

## Burst run

`scripts/keda_burst.py both` (`make keda-burst`) on the kind cluster with
`make deploy-kind-keda`, on 2026-12-08:
- **Machine:** Docker Desktop VM with 10 vCPUs and 14 GiB, nothing else
  running in it.
- **Burst:** 12 uploads of the same clip (`medium_360`: 5.2 s, 360×360),
  submitted as fast as the uploads go, 4 at a time. They took 0.17–0.18 s
  in total.
- **Sampling:** every 2 s it read the stream's lag and pending (`XINFO
  GROUPS`), the worker Deployment's replicas and the number of finished
  jobs.
- **Drain time:** from the first job's `created_at` to the last job's
  `finished_at`, from the job rows.

| | fixed, 1 worker | KEDA, 1–4 workers |
| --- | --- | --- |
| jobs done / failed | 12 / 0 | 12 / 0 |
| max lag | 11 | 11 |
| max replicas | 1 | 4 |
| more than one worker ready | never | 15.2 s after the burst |
| drain time | **104.08 s** | **43.22 s** (−58.5%) |

Raw samples: [evidence/phase2/keda-20261207-232335.json](evidence/phase2/keda-20261207-232335.json).

With one worker, the lag falls by one about every 8.6 s, the time of one
job. With KEDA, the HPA's scale event came 13 s into the burst ("New
size: 4", external metric above target). All four workers were ready
2 s later: the image is already on the node, so a new pod only has to
start. The lag was 0 by 35 s.

The drain is 2.4× faster, not 4×. The first job ran alone for ~13 s before
the scale-up. Four workers on one node also share its CPUs with each other
and with the rest of the stack.

Scale-down, from the HPA's events:

| time (UTC) | event |
| --- | --- |
| 04:23:04 | New size: 4 (lag above target) |
| 04:23:35 | last job finished |
| 04:24:04 | New size: 3 |
| 04:24:34 | New size: 2 |
| 04:25:04 | New size: 1 |

Back at one worker 89 s after the last job finished.

## Limits of this run

- One clip, one burst size, one run per side; the numbers show the
  mechanism working, not a capacity model.
- Every replica runs on the same single kind node. On a real cluster, new
  workers would bring their own CPU and the speed-up would be closer to
  the replica count; they would also need to pull the image, so scale-up
  would take longer than 15 s.
- The self-hosted single-node k3s cluster (a 4 GB Lima VM) does not use the autoscaling component: it has room
  for one worker.
