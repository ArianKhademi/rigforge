#!/usr/bin/env bash
# Bring the whole of Rigforge up on a local kind (Kubernetes in Docker) cluster.
#
#   scripts/deploy_kind.sh          create the cluster if needed, build, deploy
#   scripts/deploy_kind.sh status   show the pods and the URL
#
# What it does, in order:
#   1. creates the kind cluster "rigforge" (deploy/kind/cluster.yaml)
#   2. builds the four images and loads them into the cluster's node
#   3. generates throwaway secrets for this cluster (git-ignored)
#   4. applies the manifests (deploy/k8s/overlays/kind)
#   5. waits for every workload to become ready and prints the URL
#
# Needs docker, kind, kubectl and openssl. Safe to run again: every step is
# idempotent, and a second run redeploys freshly built images.
#
# Environment
#   RIGFORGE_HTTP_PORT   host port for the web app and api (default 8880)
#   RIGFORGE_S3_PORT     host port for MinIO's S3 api (default 9900)
#   RIGFORGE_KIND_VARIANT
#     kind (default)      the app only, no telemetry
#     kind-observability  also the observability stack (deploy/observability)
#                         in its own namespace, with the api and worker
#                         sending traces, metrics, logs and profiles to it
#     kind-autoscaling    kind-observability plus KEDA, scaling the workers
#                         on the job stream's backlog
# Set these if the defaults are taken on your machine. They only take effect
# when the cluster is created; `make kind-down` first to change them.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CLUSTER="rigforge"
CONTEXT="kind-$CLUSTER"
# Secrets and the issuer key live in the kind overlay; the other variants
# build on it.
SECRETS="$ROOT/deploy/k8s/overlays/kind"
VARIANT="${RIGFORGE_KIND_VARIANT:-kind}"
case "$VARIANT" in
  kind | kind-observability | kind-autoscaling) ;;
  *) echo "unknown RIGFORGE_KIND_VARIANT: $VARIANT" >&2; exit 2 ;;
esac
OVERLAY="$ROOT/deploy/k8s/overlays/$VARIANT"
KEDA_VERSION="2.21.1"
HTTP_PORT="${RIGFORGE_HTTP_PORT:-8880}"
S3_PORT="${RIGFORGE_S3_PORT:-9900}"
URL="http://localhost:$HTTP_PORT"
IMAGES=(rigforge-api:dev rigforge-issuer:dev rigforge-worker:dev rigforge-web:dev)

k() { kubectl --context "$CONTEXT" "$@"; }

status() {
  k get pods -n rigforge -o wide
  echo
  echo "Rigforge is running at $URL"
  if k get namespace observability >/dev/null 2>&1; then
    echo "Grafana: kubectl --context $CONTEXT -n observability port-forward svc/grafana 3001:3000"
    echo "  (anonymous visitors can view and use Explore; admin password: scripts/grafana_admin.sh explains how to read it)"
  fi
}

if [ "${1:-}" = "status" ]; then
  status
  exit 0
fi

echo "==> 1/5 cluster"
if kind get clusters 2>/dev/null | grep -qx "$CLUSTER"; then
  echo "kind cluster \"$CLUSTER\" already exists"
  # A stopped node comes back with a new host port for its API server, and
  # other tools may have rewritten the kubeconfig: refresh this context.
  kind export kubeconfig --name "$CLUSTER" >/dev/null
else
  # The cluster config maps node ports to the host ports 8880 and 9900;
  # substitute the chosen ones (a no-op with the defaults).
  sed -e "s/hostPort: 8880/hostPort: $HTTP_PORT/" -e "s/hostPort: 9900/hostPort: $S3_PORT/" \
    "$ROOT/deploy/kind/cluster.yaml" | kind create cluster --config - --wait 120s
fi

echo "==> 2/5 images"
docker build -q -t rigforge-api:dev --target api "$ROOT/api"
docker build -q -t rigforge-issuer:dev --target issuer "$ROOT/api"
docker build -q -t rigforge-worker:dev "$ROOT/worker"
docker build -q -t rigforge-web:dev "$ROOT/web"
# kind's node has its own image store, separate from Docker's; this copies
# the images in, so the cluster needs no registry.
kind load docker-image "${IMAGES[@]}" --name "$CLUSTER"

echo "==> 3/5 secrets"
# Generated once per checkout and git-ignored. These are credentials for the
# Postgres and MinIO that live inside this throwaway cluster, nothing else.
if [ ! -f "$SECRETS/secret.env" ]; then
  (
    umask 077
    {
      echo "POSTGRES_PASSWORD=$(openssl rand -hex 16)"
      echo "S3_ACCESS_KEY_ID=rigforge"
      echo "S3_SECRET_ACCESS_KEY=$(openssl rand -hex 20)"
    } >"$SECRETS/secret.env"
  )
  echo "generated $SECRETS/secret.env"
fi
if [ ! -f "$SECRETS/issuer-key.pem" ]; then
  (umask 077 && openssl genrsa -out "$SECRETS/issuer-key.pem" 2048 2>/dev/null)
  echo "generated the dev issuer's signing key"
fi

echo "==> 4/5 manifests"
# Loading gigabytes of images keeps the single node busy; give the API server
# a moment to answer again before talking to it.
for _ in $(seq 1 60); do
  if k get --raw /readyz >/dev/null 2>&1; then break; fi
  sleep 2
done
if [ "$VARIANT" != kind ]; then
  "$ROOT/scripts/grafana_admin.sh" --context "$CONTEXT"
  k apply -k "$ROOT/deploy/observability"
fi
if [ "$VARIANT" = kind-autoscaling ]; then
  # KEDA's release manifest, applied server-side as its docs recommend
  # (the CRDs are too large for a client-side apply annotation).
  k apply --server-side --force-conflicts \
    -f "https://github.com/kedacore/keda/releases/download/v$KEDA_VERSION/keda-$KEDA_VERSION.yaml"
  k -n keda rollout status deployment/keda-operator --timeout=300s
fi
REDEPLOY=0
if k -n rigforge get deployment api >/dev/null 2>&1; then REDEPLOY=1; fi
# Presigned URLs must name the host port the browser can reach MinIO on.
kubectl kustomize "$OVERLAY" | sed "s#http://localhost:9900#http://localhost:$S3_PORT#g" | k apply -f -
if [ "$REDEPLOY" -eq 1 ]; then
  # The image tag (:dev) does not change between builds, so on a redeploy
  # the Deployments have to be told to pick up the freshly loaded images.
  k -n rigforge rollout restart deployment/api deployment/worker deployment/web deployment/issuer >/dev/null
fi

echo "==> 5/5 waiting for rollout"
for workload in statefulset/postgres deployment/redis deployment/minio deployment/traefik \
  deployment/issuer deployment/api deployment/worker deployment/web; do
  k -n rigforge rollout status "$workload" --timeout=300s
done
if [ "$VARIANT" != kind ]; then
  for workload in otel-collector tempo loki pyroscope prometheus alertmanager grafana \
    kube-state-metrics redis-exporter; do
    k -n observability rollout status "deployment/$workload" --timeout=300s
  done
fi

# The ingress is only useful once it actually routes: wait for the api's
# health endpoint through it.
for _ in $(seq 1 60); do
  if curl -fsS "$URL/api/health" >/dev/null 2>&1; then break; fi
  sleep 2
done
curl -fsS "$URL/api/health" >/dev/null || {
  echo "the api is not reachable through the ingress at $URL" >&2
  exit 1
}

echo
status
