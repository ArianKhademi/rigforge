# Telemetry conventions

These names are shared with my other repositories, so a dashboard, alert or
query written for one service works for the others. Code that emits
telemetry follows this page; when it cannot, the exception is written here.

## Resource attributes (every signal)

| Attribute | Value in Rigforge | Source |
| --- | --- | --- |
| `service.name` | `rigforge-api`, `rigforge-worker`, `rigforge-worker-cli` (the `run` command), `rigforge-loadgen` (scripts/obs_load.py) | code |
| `service.version` | git short sha of the build | `-X main.version` (api), `RIGFORGE_VERSION` (worker) |
| `deployment.environment` | `local`, `kind`, `hosted` (the self-hosted single-node k3s cluster in a Lima VM, not a cloud) | `RIGFORGE_ENVIRONMENT`, default `development` |
| `k8s.namespace.name` | `rigforge` | downward API, `K8S_NAMESPACE` |
| `k8s.pod.name` | the pod name | downward API, `K8S_POD_NAME` |
| `k8s.container.name` | `api`, `worker` | `K8S_CONTAINER_NAME` |

`deployment.environment` is deliberately the older key, not
`deployment.environment.name`: it is the key the other repositories use.
The `k8s.*` attributes are only set when the variables are, that is on
Kubernetes. `OTEL_RESOURCE_ATTRIBUTES` and `OTEL_SERVICE_NAME` still apply on
top.

## Span attributes

`app.stage` names the pipeline stage a span belongs to. Its values:

| `app.stage` | Spans | Emitted by |
| --- | --- | --- |
| `upload` | the client's `upload` span; the api's `s3 *` spans (presign, complete) | loadgen, api |
| `enqueue` | `jobs publish` (XADD to the `jobs` stream) | api |
| `dequeue` | `dequeue`: the time the message waited in the stream, from its XADD (the stream id's timestamp) to the worker reading it | worker |
| `download` | `download source` | worker |
| `transcode` | `transcode` (probe, the ffmpeg run, the poster frame) | worker |
| `pose` | `extract pose` (MediaPipe over every frame, gap filling, smoothing) | worker |
| `retarget` | `retarget` | worker |
| `export` | `export gltf` (the .glb and .bvh files) | worker |
| `upload_outputs` | `upload outputs` (the four output objects) | worker |
| `settle` | `success`, `retry`, `dead_letter`, `duplicate`, `dropped`: the queue transition that ends a delivery | worker |

Other attributes are namespaced `rigforge.*` (`rigforge.job.id`,
`rigforge.job.attempt`, `rigforge.job.reclaimed`, `rigforge.outcome`,
`rigforge.video.*`). Ids such as `rigforge.job.id` live on spans and log
lines only, never on metrics.

Object-storage retries happen inside botocore, below the stage span, so the
worker records them on that span (`worker/rigforge_worker/storage.py`):

| Attribute or event | Meaning |
| --- | --- |
| `rigforge.s3.calls` | S3 API calls the stage made (GetObject, PutObject, UploadPart, ...) |
| `rigforge.s3.attempts` | HTTP attempts over those calls, retries included |
| `rigforge.s3.retries` | `attempts - calls`: 0 when nothing was retried |
| `rigforge.s3.max_attempt` | the attempt number the call that needed most ended on (1 = no retry) |
| event `s3.attempt_failed` | one per failed attempt: `rigforge.s3.attempt`, `rigforge.s3.operation`, and `http.response.status_code` or `error.type` |

A TraceQL query for stages that needed retries: `{ span.rigforge.s3.retries > 0 }`.

## Prometheus labels

Resource and span attributes map one to one onto label names. The OTel
Collector does the mapping explicitly (the `transform/labels` processor in
`deploy/observability/collector/config.yaml`) rather than relying on the
exporter's own normalisation:

| Attribute | Label |
| --- | --- |
| `service.name` | `service_name` |
| `deployment.environment` | `deployment_environment` |
| `k8s.namespace.name` | `k8s_namespace` |
| `k8s.pod.name` | `k8s_pod` |
| `app.stage` | `app_stage` |
| `rigforge.outcome` | `outcome` |

Alert rules (`deploy/observability/prometheus/rules/rigforge.yml`) carry
`service_name` too, even when the series they read have none (Redis,
kube-state-metrics): set statically to the service the alert is about, or,
for a crash loop, from the container. A crash-loop alert also has
`k8s_namespace` and `k8s_pod`.

## Logs

Status: the target format. The api already logs JSON lines (Go `slog`) and
the worker plain text; both move to this shape with the structured-logging
work.

One JSON object per line, with at least:

| Field | Content |
| --- | --- |
| `trace_id` | 32 hex characters, empty outside a trace |
| `span_id` | 16 hex characters, empty outside a trace |
| `severity_text` | `DEBUG`, `INFO`, `WARN`, `ERROR` |
| `service.name` | as on the resource |
| `body` | the message |

## Trace context across the job queue

The api writes the W3C `traceparent` (and `tracestate`, if any) as extra
fields of the Redis Streams message. The worker starts its `process job`
span as a child of that context, so one trace runs from the upload requests
to the last output upload. Messages the worker writes itself (a retry
promoted from `jobs:delayed`, a message handed back on shutdown, a
`jobs:dead` entry) carry the context of the worker span that wrote them.
With tracing off nothing writes these fields.
