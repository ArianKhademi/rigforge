#!/usr/bin/env bash
# Make sure the Secret Grafana's admin login comes from exists in the
# observability namespace (deploy/observability/k8s/backends.yaml reads it).
#
#     scripts/grafana_admin.sh [kubectl flags, e.g. --context kind-rigforge]
#
# On first use it generates a random password and stores it only in the
# cluster; it never prints it. Later runs leave an existing Secret alone, so
# redeploying does not change the password. To read it:
#
#     kubectl -n observability get secret grafana-admin \
#       -o jsonpath='{.data.admin-password}' | base64 -d
set -euo pipefail

# kubectl with the caller's flags. (An empty "${flags[@]}" is an unbound
# variable under set -u in macOS's bash 3.2, hence the length check.)
flags=("$@")
k() {
  if [ "${#flags[@]}" -gt 0 ]; then kubectl "${flags[@]}" "$@"; else kubectl "$@"; fi
}

k create namespace observability --dry-run=client -o yaml | k apply -f - >/dev/null
if k -n observability get secret grafana-admin >/dev/null 2>&1; then
  exit 0
fi
password="$(openssl rand -base64 33 | tr -d '/+=\n')"
k -n observability create secret generic grafana-admin \
  --from-literal=admin-user=admin \
  --from-literal=admin-password="$password" >/dev/null
echo "created secret observability/grafana-admin (user admin, random password)"
