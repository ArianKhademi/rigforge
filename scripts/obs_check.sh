#!/usr/bin/env bash
# Static checks for the observability config, no running stack needed:
#   - Prometheus alert rules parse and pass their unit tests (promtool)
#   - both Prometheus configs (compose and in-cluster) load
#   - both Collector configs (compose/full stack and in-cluster agent) are
#     valid for the pinned Collector version
#   - the dashboards match their generator
#   - the compose overlay resolves
#   - every Kubernetes variant renders with kustomize
# Files go into throwaway containers with `docker cp`, not bind mounts.
set -euo pipefail
cd "$(dirname "$0")/.."

run_in() { # image, entrypoint, script, source dir, target dir
  local name="rigforge-obs-check-$$"
  docker rm -f "$name" >/dev/null 2>&1 || true
  docker create --name "$name" --entrypoint "$2" "$1" -c "$3" >/dev/null
  docker cp "$4" "$name:$5"
  local status=0
  docker start -a "$name" || status=$?
  docker rm -f "$name" >/dev/null
  return "$status"
}

prom_image=$(sed -n 's/^FROM //p' deploy/observability/prometheus/Dockerfile)
collector_image=$(sed -n 's/^FROM //p' deploy/observability/collector/Dockerfile)

echo "== alert rules ($prom_image)"
run_in "$prom_image" sh \
  'cd /rules && promtool check rules rigforge.yml && promtool test rules rigforge_test.yml' \
  deploy/observability/prometheus/rules /rules

check_prom_config() { # config file, label
  echo "== prometheus config: $2"
  local dir; dir=$(mktemp -d)
  cp -r deploy/observability/prometheus/rules "$dir/rules"
  cp "$1" "$dir/prometheus.yml"
  chmod -R a+rX "$dir" # mktemp makes it 0700; promtool runs as nobody
  # The in-cluster config reads the pod's service account files; stand-ins
  # are enough for promtool.
  run_in "$prom_image" sh \
    'mkdir -p /tmp/p /var/run/secrets/kubernetes.io/serviceaccount 2>/dev/null; cp -r /cfg/rules /tmp/p/ && sed "s#/etc/prometheus/#/tmp/p/#; s#/var/run/secrets/kubernetes.io/serviceaccount/#/tmp/p/sa/#" /cfg/prometheus.yml > /tmp/p/prometheus.yml && mkdir -p /tmp/p/sa && touch /tmp/p/sa/ca.crt /tmp/p/sa/token && promtool check config /tmp/p/prometheus.yml' \
    "$dir" /cfg
  rm -rf "$dir"
}
check_prom_config deploy/observability/prometheus/prometheus.yml compose
check_prom_config deploy/observability/k8s/prometheus.yml in-cluster

check_collector_config() { # config file, label
  echo "== collector config: $2 ($collector_image)"
  local name="rigforge-obs-check-$$"
  docker rm -f "$name" >/dev/null 2>&1 || true
  docker create --name "$name" \
    -e UPSTREAM_OTLP_ENDPOINT=http://upstream:4318 \
    -e UPSTREAM_PROMETHEUS_WRITE=http://upstream:9090/api/v1/write \
    "$collector_image" validate --config=/etc/otelcol-contrib/config.yaml >/dev/null
  docker cp "$1" "$name:/etc/otelcol-contrib/config.yaml"
  # The agent's scrape config reads the pod's service account files; empty
  # stand-ins are enough for validation.
  local sa; sa=$(mktemp -d)
  mkdir -p "$sa/var/run/secrets/kubernetes.io/serviceaccount"
  touch "$sa/var/run/secrets/kubernetes.io/serviceaccount/token" "$sa/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"
  chmod -R a+rX "$sa"
  docker cp "$sa/." "$name:/"
  rm -rf "$sa"
  local status=0
  docker start -a "$name" || status=$?
  docker rm -f "$name" >/dev/null
  [ "$status" -eq 0 ] && echo "collector config valid"
  return "$status"
}
check_collector_config deploy/observability/collector/config.yaml "compose and full stack"
check_collector_config deploy/observability/agent/config.yaml "in-cluster agent"

echo "== dashboards generated from dashboards.py"
python3 deploy/observability/grafana/dashboards.py --check

echo "== compose overlay"
docker compose -f docker-compose.yml -f deploy/observability/compose.yml config -q && echo "compose config valid"

echo "== kubernetes manifests (kustomize)"
# The app overlays read git-ignored inputs (secrets, keys, the R2 endpoint)
# that deploy scripts write. Where one is missing, an empty stand-in is
# created for the render and removed afterwards.
placeholders=()
cleanup() { [ ${#placeholders[@]} -eq 0 ] || rm -f "${placeholders[@]}"; }
trap cleanup EXIT
for f in deploy/k8s/overlays/kind/secret.env deploy/k8s/overlays/kind/issuer-key.pem \
         deploy/k8s/overlays/tunnel/secret.env deploy/k8s/overlays/tunnel/issuer-key.pem \
         deploy/k8s/overlays/tunnel/config.env; do
  [ -e "$f" ] || { : > "$f"; placeholders+=("$f"); }
done
for dir in deploy/observability deploy/observability/agent deploy/k8s/overlays/kind \
           deploy/k8s/overlays/kind-observability deploy/k8s/overlays/kind-autoscaling deploy/k8s/overlays/tunnel \
           deploy/k8s/overlays/tunnel-observability; do
  kubectl kustomize "$dir" >/dev/null && echo "$dir renders"
done
# Objects a component adds land in "default" unless the overlay that uses
# the component sets the namespace; catch that for the app overlays.
for dir in deploy/k8s/overlays/kind-observability deploy/k8s/overlays/kind-autoscaling deploy/k8s/overlays/tunnel-observability; do
  kubectl kustomize "$dir" | python3 -c '
import sys
cluster_scoped = ("Namespace", "ClusterRole", "ClusterRoleBinding", "IngressClass")
bad = []
for doc in sys.stdin.read().split("\n---\n"):
    kind = next((l.split(": ", 1)[1] for l in doc.splitlines() if l.startswith("kind: ")), "")
    if kind and kind not in cluster_scoped and "\n  namespace: " not in doc:
        bad.append(kind)
if bad:
    sys.exit(f"objects without a namespace: {bad}")
' && echo "$dir: every namespaced object has a namespace"
done
