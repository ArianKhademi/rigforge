# Metric and log labels

Every label below is bounded: there are no job, asset or user ids, trace
ids or URLs on any metric. Those stay on spans and logs, where Tempo and
Loki store them as span attributes and structured metadata. The names
follow [docs/conventions.md](../conventions.md).

## Convention labels (every app metric and log stream)

The Collector's `transform/labels` (metrics) and `transform/loglabels`
(logs) processors set these from the OTel resource. See
`deploy/observability/collector/config.yaml`.

| Label | From | Values |
| --- | --- | --- |
| `service_name` | `service.name` | `rigforge-api`, `rigforge-worker`, `rigforge-worker-cli`, `rigforge-loadgen` |
| `deployment_environment` | `deployment.environment` (`RIGFORGE_ENVIRONMENT`) | `local`, `development`, `production` |
| `k8s_namespace` | `k8s.namespace.name` (downward API) | `rigforge` (Kubernetes only) |
| `k8s_pod` | `k8s.pod.name` (downward API) | pod name (Kubernetes only) |
| `app_stage` | span/metric attribute `app.stage` | `upload`, `enqueue`, `dequeue`, `download`, `transcode`, `pose`, `retarget`, `export`, `upload_outputs`, `settle` |

Prometheus also adds `job` and `instance` for the scrape target (the
Collector). The exporter's own `job` and `instance` become `exported_job`
(= `service_name`) and `exported_instance` (= `service.instance.id`, one
per process start). It also adds `otel_scope_name`.

## Application metrics

| Metric (Prometheus name) | Type | Labels | Emitted by |
| --- | --- | --- | --- |
| `rigforge_job_stage_duration_seconds` | histogram | `app_stage` | worker, per stage (`dequeue` is time in the stream) |
| `rigforge_job_duration_seconds` | histogram | `outcome` | worker, one delivery of a job |
| `rigforge_jobs_total` | counter | `outcome` = `success`, `retry`, `dead_letter`, `duplicate`, `dropped`, `error` | worker |
| `rigforge_jobs_enqueued_total` | counter | `result` = `ok`, `error` | api, XADD to the jobs stream |
| `rigforge_uploads_completed_total` | counter | | api |
| `rigforge_upload_bytes_total` | counter | | api, size of each assembled source object |
| `rigforge_upload_part_retries_total` | counter | | api, extra attempts the browser reports when it records a part |
| `process_cpu_time_seconds_total` | counter | `cpu_mode` = `user`, `system` | worker |
| `process_memory_usage_bytes` | gauge | | worker, resident memory |
| `process_thread_count` | gauge | | worker, native threads included |
| `go_*` | various | | api, Go runtime (heap, GC, goroutines) |
| `http_server_request_duration_seconds` | histogram | `http_route`, `http_request_method`, `http_response_status_code` | api (otelgin) |
| `traces_span_metrics_duration_seconds`, `traces_span_metrics_calls_total` | histogram, counter | `span_name`, `span_kind`, `status_code`, `app_stage`, `outcome` | Collector `spanmetrics`, from spans |

Histogram buckets (seconds): 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1,
2.5, 5, 10, 20, 40, 80, 160, 320, 640. They span retarget (milliseconds)
to pose on a long clip (tens of seconds) and a visibility-timeout queue
wait. The worker's histograms and the Collector's span metrics use the same
bounds; the Collector's config writes them as durations (`5ms` ... `640s`),
since it reads a bare number as nanoseconds.

## Infrastructure metrics

| Source | Metrics used | Labels kept |
| --- | --- | --- |
| redis_exporter (`--check-streams=jobs*`, `--check-single-keys=jobs:delayed`) | `redis_stream_length`, `redis_stream_group_lag`, `redis_stream_group_messages_pending`, `redis_stream_group_consumer_idle_seconds`, `redis_key_size`, `redis_up`, `redis_uptime_in_seconds` | `stream`, `group`, `consumer`, `key` |
| cAdvisor (compose) / kubelet cAdvisor (Kubernetes) | `container_cpu_usage_seconds_total`, `container_cpu_cfs_periods_total`, `container_cpu_cfs_throttled_periods_total`, `container_memory_working_set_bytes`, `container_spec_memory_limit_bytes` | `name` (compose) or `namespace`, `pod`, `container`, `node` (Kubernetes; only the `rigforge` and `observability` namespaces are kept) |
| kube-state-metrics (Kubernetes) | `kube_pod_container_status_restarts_total`, `kube_pod_container_status_waiting_reason`, `kube_deployment_status_replicas`, `kube_horizontalpodautoscaler_status_desired_replicas` (KEDA's HPA), `kube_pod_container_resource_limits` | `namespace`, `pod`, `container`, `deployment`, `horizontalpodautoscaler`, `reason`, `resource` |

In Kubernetes the scrape `job` is `redis`, `kube-state-metrics` or
`cadvisor`, from the in-cluster Prometheus (`deploy/observability/k8s/prometheus.yml`)
or, in the agent variant, from the in-cluster Collector's Prometheus
receiver, which remote-writes the samples to the outside Prometheus with
the same names and labels (`deploy/observability/agent/config.yaml`).

## Log labels (Loki)

Logs arrive over OTLP. Loki indexes `service_name`,
`deployment_environment`, `service_instance_id`, `k8s_namespace` and
`k8s_pod` as labels. Everything else is structured metadata: `trace_id`,
`span_id`, `severity_text`, `logger`, `scope_name`. Query by trace:

```logql
{service_name="rigforge-worker"} | trace_id="2e7ee9522dc17f9cc966c67678cbc280"
```

## Profile labels (Pyroscope)

`service_name` (the application name), `service_version`, and on
Kubernetes `k8s_namespace` and `k8s_pod`. Spans carry
`pyroscope.profile.id`, which Grafana uses to open the profile of one span.
