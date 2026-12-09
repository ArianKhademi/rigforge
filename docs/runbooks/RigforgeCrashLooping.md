# RigforgeCrashLooping

**Owner:** rigforge-pipeline · **Service:** the crashing container's, `rigforge-<container>` (`rigforge-api`, `rigforge-worker`, ...) · **Severity:** critical

The alert also carries `k8s_namespace` and `k8s_pod`, the names the logs use
(see Check below).

## What fired

A container in the `rigforge` namespace restarted 3+ times in 15 minutes,
or is in `CrashLoopBackOff`, for 5 minutes (kube-state-metrics; Kubernetes
only).

## Impact

Depends on the container. api: uploads and the UI fail. worker: the queue
backs up (`RigforgeQueueBacklog` follows). Postgres or Redis: everything
stops.

## Check

```bash
kubectl -n rigforge get pods
kubectl -n rigforge describe pod <pod>          # last state, exit code, events
kubectl -n rigforge logs <pod> --previous       # the crash itself
```

In Grafana: Loki `{k8s_namespace="rigforge", k8s_pod="<pod>"}` around the
restart times. The **Kubernetes throttling** dashboard shows memory against
the limit.

## Known causes on this deployment

| Symptom | Cause | Fix |
| --- | --- | --- |
| `OOMKilled`, worker | a long or high-resolution clip during pose (limit 3 GiB) | raise the limit or cap upload size/duration |
| Postgres crash-loops on the self-hosted k3s cluster (Lima VM) | containerd's AppArmor profile blocks signals between the container's processes (fixed in af3f5c3) | `make hosted-up` reinstalls the fixed profile |
| api exits `waiting for dependency` timeout | Postgres or Redis not ready within 60 s | fix the dependency first |
| exit 1 right after an image change | bad release | `kubectl -n rigforge rollout undo deploy/<name>` |
