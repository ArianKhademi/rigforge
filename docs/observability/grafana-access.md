# Grafana access

Grafana has no Ingress. It is reached through
`kubectl -n observability port-forward svc/grafana 3000` in a cluster, or
on `127.0.0.1:3000` from `make obs-up`, and nowhere else.

| Who | Can | Cannot |
| --- | --- | --- |
| Anyone who reaches it (anonymous, org role Viewer) | view the dashboards; use Explore, so the links from a trace to its logs, metrics and profiles work; query every data source | save a dashboard, create a folder, annotation, alert rule, data source or service account; read the admin settings or the user list |
| `admin` | everything | |

Explore comes from `GF_USERS_VIEWERS_CAN_EDIT=true`
([`k8s/backends.yaml`](../../deploy/observability/k8s/backends.yaml),
[`compose.yml`](../../deploy/observability/compose.yml)). On Grafana 13.0.14
it adds exactly one permission, `datasources:explore`, to the 25 the
anonymous Viewer already had; the dashboard edits it allows are temporary
and cannot be saved. The Viewer could already query every data source
(`datasources:query`, which the dashboards need), so Explore lets it ask new
questions of the same data and nothing more. Measured on 2026-12-08 against
the same image with the flag off and on
([evidence](evidence/phase3/s3retry/README.md#grafana-explore-for-the-anonymous-viewer)).

That is fine for a port-forward-only Grafana. Before giving Grafana a public
address, turn anonymous access off (`GF_AUTH_ANONYMOUS_ENABLED=false`), or at
least the flag: the data sources hold every log line and trace, with job ids,
file names and error messages.

The admin password:

- In a cluster it is generated once into the Secret `observability/grafana-admin`
  by [`scripts/grafana_admin.sh`](../../scripts/grafana_admin.sh) (run by
  `make deploy-kind` and `make hosted-up` whenever they deploy the stack) and never written to the repository.
  Read it with
  `kubectl -n observability get secret grafana-admin -o jsonpath='{.data.admin-password}' | base64 -d`.
- With `make obs-up` it is `GRAFANA_ADMIN_PASSWORD`, or `admin` (Grafana asks
  for a new one at the first login).
