#!/usr/bin/env python3
"""Rigforge's Grafana dashboards, as code.

    python3 deploy/observability/grafana/dashboards.py          # write the JSON
    python3 deploy/observability/grafana/dashboards.py --check  # fail if stale

Writes one JSON file per dashboard into dashboards/, which Grafana loads at
start (provisioning/dashboards/rigforge.yaml). Edit this file, not the JSON:
the --check mode (run by scripts/obs_check.sh) fails when they differ.

    overview      jobs, stage latency, uploads, api, worker resources, logs
    queue         the jobs stream: lag, pending, retries, dead letters, Redis
    job           one job: its trace, spans and logs, by job id or trace id
    kubernetes    CPU throttling, memory against limits, restarts, replicas
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

OUT = Path(__file__).parent / "dashboards"
PROM = {"type": "prometheus", "uid": "prometheus"}
LOKI = {"type": "loki", "uid": "loki"}
TEMPO = {"type": "tempo", "uid": "tempo"}

_next_id = 0


def _id() -> int:
    global _next_id
    _next_id += 1
    return _next_id


def target(expr: str, legend: str = "", ds=PROM, **extra) -> dict:
    t = {"datasource": ds, "refId": chr(ord("A") + extra.pop("index", 0))}
    if ds is PROM:
        t.update({"expr": expr, "legendFormat": legend or "__auto", "exemplar": extra.pop("exemplar", False)})
    elif ds is LOKI:
        t.update({"expr": expr, "queryType": "range"})
    else:
        t.update(extra.pop("tempo", {}))
    t.update(extra)
    return t


def panel(title: str, kind: str, targets: list[dict], x: int, y: int, w: int = 12, h: int = 8, **opts) -> dict:
    for i, t in enumerate(targets):
        t["refId"] = chr(ord("A") + i)
    p = {
        "id": _id(),
        "type": kind,
        "title": title,
        "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "datasource": targets[0]["datasource"],
        "targets": targets,
        "fieldConfig": {"defaults": {"unit": opts.pop("unit", "short")}, "overrides": []},
        "options": opts.pop("options", {}),
    }
    if "description" in opts:
        p["description"] = opts.pop("description")
    if "thresholds" in opts:
        p["fieldConfig"]["defaults"]["thresholds"] = {"mode": "absolute", "steps": opts.pop("thresholds")}
    p["fieldConfig"]["defaults"].update(opts)
    return p


def row(title: str, y: int) -> dict:
    return {"id": _id(), "type": "row", "title": title, "collapsed": False, "gridPos": {"x": 0, "y": y, "w": 24, "h": 1}}


def dashboard(uid: str, title: str, panels: list[dict], variables: list[dict] | None = None, **extra) -> dict:
    return {
        "uid": uid,
        "title": title,
        "tags": ["rigforge"],
        "timezone": "browser",
        "schemaVersion": 41,
        "time": {"from": "now-1h", "to": "now"},
        "refresh": "30s",
        "templating": {"list": variables or []},
        "links": [
            {"type": "dashboards", "tags": ["rigforge"], "asDropdown": True, "title": "Rigforge", "includeVars": False}
        ],
        "panels": panels,
        **extra,
    }


RATE = "$__rate_interval"
STAGES = 'app_stage!="dequeue"'
RED, AMBER, GREEN = "red", "orange", "green"


def overview() -> dict:
    p = [
        row("Jobs", 0),
        panel(
            "Jobs per minute by outcome",
            "timeseries",
            [target(f"sum by (outcome) (rate(rigforge_jobs_total[{RATE}])) * 60", "{{outcome}}")],
            0,
            1,
            unit="short",
        ),
        panel(
            "Success ratio",
            "stat",
            [
                target(
                    f'sum(rate(rigforge_jobs_total{{outcome="success"}}[{RATE}])) '
                    f'/ sum(rate(rigforge_jobs_total{{outcome=~"success|dead_letter|retry"}}[{RATE}]))'
                )
            ],
            12,
            1,
            w=4,
            unit="percentunit",
            thresholds=[{"color": RED, "value": None}, {"color": AMBER, "value": 0.9}, {"color": GREEN, "value": 0.99}],
        ),
        panel(
            "Queue lag (jobs waiting)",
            "stat",
            [target('max(redis_stream_group_lag{stream="jobs"})')],
            16,
            1,
            w=4,
            thresholds=[{"color": GREEN, "value": None}, {"color": AMBER, "value": 1}, {"color": RED, "value": 6}],
        ),
        panel(
            "Dead letters (15 min)",
            "stat",
            [target('delta(redis_stream_length{stream="jobs:dead"}[15m])')],
            20,
            1,
            w=4,
            thresholds=[{"color": GREEN, "value": None}, {"color": RED, "value": 2}],
        ),
        panel(
            "Job duration p50 / p95 (successful deliveries)",
            "timeseries",
            [
                target(
                    "histogram_quantile(0.5, sum by (le) "
                    f'(rate(rigforge_job_duration_seconds_bucket{{outcome="success"}}[{RATE}])))',
                    "p50",
                ),
                target(
                    "histogram_quantile(0.95, sum by (le) "
                    f'(rate(rigforge_job_duration_seconds_bucket{{outcome="success"}}[{RATE}])))',
                    "p95",
                ),
            ],
            12,
            5,
            w=12,
            h=4,
            unit="s",
        ),
        row("Stages", 9),
        panel(
            "Stage p95 (click a dot for a trace)",
            "timeseries",
            [
                target(
                    "histogram_quantile(0.95, sum by (le, app_stage) "
                    f"(rate(rigforge_job_stage_duration_seconds_bucket{{{STAGES}}}[{RATE}])))",
                    "{{app_stage}}",
                    exemplar=True,
                )
            ],
            0,
            10,
            unit="s",
            description="Exemplars link each bucket to a trace that landed in it.",
        ),
        panel(
            "Share of work time by stage",
            "piechart",
            [
                target(
                    f"sum by (app_stage) (increase(rigforge_job_stage_duration_seconds_sum{{{STAGES}}}[$__range]))",
                    "{{app_stage}}",
                    instant=True,
                )
            ],
            12,
            10,
            w=6,
            unit="s",
            options={"reduceOptions": {"calcs": ["lastNotNull"]}, "pieType": "donut", "legend": {"placement": "right"}},
        ),
        panel(
            "Queue wait p95 (dequeue)",
            "timeseries",
            [
                target(
                    "histogram_quantile(0.95, sum by (le) "
                    f'(rate(rigforge_job_stage_duration_seconds_bucket{{app_stage="dequeue"}}[{RATE}])))',
                    "p95 wait",
                )
            ],
            18,
            10,
            w=6,
            unit="s",
        ),
        row("Uploads and api", 18),
        panel(
            "Upload throughput",
            "timeseries",
            [target(f"sum(rate(rigforge_upload_bytes_total[{RATE}]))", "bytes/s")],
            0,
            19,
            w=8,
            unit="Bps",
        ),
        panel(
            "Part retries reported by clients",
            "timeseries",
            [
                target(f"sum(increase(rigforge_upload_part_retries_total[{RATE}]))", "retries"),
                target(f"sum(increase(rigforge_uploads_completed_total[{RATE}]))", "uploads completed"),
            ],
            8,
            19,
            w=8,
        ),
        panel(
            "api p95 by route",
            "timeseries",
            [
                target(
                    "histogram_quantile(0.95, sum by (le, http_route) "
                    f"(rate(http_server_request_duration_seconds_bucket[{RATE}])))",
                    "{{http_route}}",
                )
            ],
            16,
            19,
            w=8,
            unit="s",
        ),
        row("Worker resources", 27),
        panel(
            "Worker CPU (cores)",
            "timeseries",
            [
                target(
                    f'sum by (exported_instance) (rate(process_cpu_time_seconds_total{{service_name="rigforge-worker"}}[{RATE}]))',
                    "{{exported_instance}}",
                )
            ],
            0,
            28,
            w=8,
        ),
        panel(
            "Worker resident memory",
            "timeseries",
            [
                target(
                    'process_memory_usage_bytes{service_name="rigforge-worker"}',
                    "{{exported_instance}}",
                )
            ],
            8,
            28,
            w=8,
            unit="bytes",
        ),
        panel(
            "Worker threads (native included)",
            "timeseries",
            [target('process_thread_count{service_name="rigforge-worker"}', "{{exported_instance}}")],
            16,
            28,
            w=8,
        ),
        row("Logs", 36),
        panel(
            "Warnings and errors",
            "logs",
            [target('{service_name=~"rigforge-.*"} | severity_text=~"WARN|WARNING|ERROR|CRITICAL"', ds=LOKI)],
            0,
            37,
            w=24,
            h=10,
            options={"showTime": True, "wrapLogMessage": True, "enableLogDetails": True, "sortOrder": "Descending"},
        ),
    ]
    return dashboard("rigforge-overview", "Rigforge / Overview", p)


def queue() -> dict:
    p = [
        panel(
            "Lag: entries no worker has read",
            "timeseries",
            [target('redis_stream_group_lag{stream="jobs"}', "lag ({{group}})")],
            0,
            0,
            description="RigforgeQueueBacklog fires above 5 for 10 minutes.",
        ),
        panel(
            "Pending: delivered, not yet acknowledged",
            "timeseries",
            [
                target('redis_stream_group_messages_pending{stream="jobs"}', "pending ({{group}})"),
                target('redis_stream_group_consumer_messages_pending{stream="jobs"}', "{{consumer}}"),
            ],
            12,
            0,
        ),
        panel(
            "Delayed retries waiting out their backoff",
            "timeseries",
            [target('redis_key_size{key="jobs:delayed"}', "jobs:delayed")],
            0,
            8,
            w=8,
        ),
        panel(
            "Dead-letter stream length",
            "timeseries",
            [target('redis_stream_length{stream="jobs:dead"}', "jobs:dead")],
            8,
            8,
            w=8,
        ),
        panel(
            "Arrivals vs completions (per minute)",
            "timeseries",
            [
                target(f'sum(rate(rigforge_jobs_enqueued_total{{result="ok"}}[{RATE}])) * 60', "enqueued"),
                target(f"sum(rate(rigforge_jobs_total[{RATE}])) * 60", "settled"),
            ],
            16,
            8,
            w=8,
        ),
        panel(
            "Consumers and their idle time",
            "timeseries",
            [target('redis_stream_group_consumer_idle_seconds{stream="jobs"}', "{{consumer}}")],
            0,
            16,
            unit="s",
            description="A consumer whose idle time keeps growing while lag grows is stuck; "
            "a busy worker's idle resets at every heartbeat.",
        ),
        panel(
            "Queue wait p50 / p95",
            "timeseries",
            [
                target(
                    "histogram_quantile(0.5, sum by (le) "
                    f'(rate(rigforge_job_stage_duration_seconds_bucket{{app_stage="dequeue"}}[{RATE}])))',
                    "p50",
                ),
                target(
                    "histogram_quantile(0.95, sum by (le) "
                    f'(rate(rigforge_job_stage_duration_seconds_bucket{{app_stage="dequeue"}}[{RATE}])))',
                    "p95",
                ),
            ],
            12,
            16,
            unit="s",
        ),
        panel(
            "Redis up / uptime",
            "timeseries",
            [target("redis_uptime_in_seconds", "uptime"), target("redis_up", "up")],
            0,
            24,
            w=12,
            unit="s",
            description="Uptime dropping to zero is a restart (RigforgeRedisRestarted).",
        ),
        panel(
            "Worker replicas (Kubernetes / KEDA)",
            "timeseries",
            [
                target('kube_deployment_status_replicas{namespace="rigforge", deployment="worker"}', "replicas"),
                target(
                    'kube_horizontalpodautoscaler_status_desired_replicas{namespace="rigforge"}',
                    "desired ({{horizontalpodautoscaler}})",
                ),
            ],
            12,
            24,
            w=12,
        ),
    ]
    return dashboard("rigforge-queue", "Rigforge / Queue health", p)


def job() -> dict:
    variables = [
        {"name": "job_id", "label": "Job id", "type": "textbox", "query": "", "current": {"text": "", "value": ""}},
        {
            "name": "trace_id",
            "label": "Trace id",
            "type": "textbox",
            "query": "",
            "current": {"text": "", "value": ""},
        },
    ]
    p = [
        panel(
            "Traces for this job (every attempt)",
            "table",
            [
                target(
                    "",
                    ds=TEMPO,
                    tempo={"queryType": "traceql", "query": '{ span.rigforge.job.id = "$job_id" }', "limit": 20},
                )
            ],
            0,
            0,
            w=24,
            h=6,
            description="Enter a job id; click a trace id to open it.",
        ),
        panel(
            "Trace",
            "traces",
            [target("", ds=TEMPO, tempo={"queryType": "traceql", "query": "$trace_id"})],
            0,
            6,
            w=24,
            h=16,
            description="Enter a trace id (from the table above, a dead-letter entry, or a log line).",
        ),
        panel(
            "Stage times for this trace",
            "table",
            [
                target(
                    "",
                    ds=TEMPO,
                    tempo={
                        "queryType": "traceql",
                        "query": '{ trace:id = "$trace_id" && span.app.stage != nil } | select(span.app.stage)',
                        "tableType": "spans",
                        "limit": 100,
                        "spss": 100,
                    },
                )
            ],
            0,
            22,
            w=12,
            h=10,
        ),
        panel(
            "Logs for this trace",
            "logs",
            [target('{service_name=~"rigforge-.*"} | trace_id="$trace_id"', ds=LOKI)],
            12,
            22,
            w=12,
            h=10,
            options={"showTime": True, "wrapLogMessage": True, "enableLogDetails": True, "sortOrder": "Ascending"},
        ),
        panel(
            "Logs mentioning this job id",
            "logs",
            [target('{service_name=~"rigforge-.*"} |= "$job_id"', ds=LOKI)],
            0,
            32,
            w=24,
            h=8,
            options={"showTime": True, "wrapLogMessage": True, "enableLogDetails": True, "sortOrder": "Ascending"},
        ),
    ]
    return dashboard("rigforge-job", "Rigforge / Job drill-down", p, variables, time={"from": "now-24h", "to": "now"})


def kubernetes() -> dict:
    ns = 'namespace="rigforge", container!="", container!="POD"'
    p = [
        row("Kubernetes (kubelet cAdvisor, kube-state-metrics)", 0),
        panel(
            "CPU throttled (share of CFS periods)",
            "timeseries",
            [
                target(
                    f"sum by (pod, container) (rate(container_cpu_cfs_throttled_periods_total{{{ns}}}[{RATE}])) "
                    f"/ sum by (pod, container) (rate(container_cpu_cfs_periods_total{{{ns}}}[{RATE}]))",
                    "{{pod}}/{{container}}",
                )
            ],
            0,
            1,
            unit="percentunit",
            description="Only containers with a CPU limit have CFS periods. The worker has none by design.",
        ),
        panel(
            "CPU used vs limit (cores)",
            "timeseries",
            [
                target(
                    f"sum by (pod, container) (rate(container_cpu_usage_seconds_total{{{ns}}}[{RATE}]))",
                    "{{pod}}/{{container}}",
                ),
                target(
                    'kube_pod_container_resource_limits{namespace="rigforge", resource="cpu"}',
                    "limit {{pod}}/{{container}}",
                ),
            ],
            12,
            1,
        ),
        panel(
            "Memory working set vs limit",
            "timeseries",
            [
                target(f"sum by (pod, container) (container_memory_working_set_bytes{{{ns}}})", "{{pod}}/{{container}}"),
                target(
                    'kube_pod_container_resource_limits{namespace="rigforge", resource="memory"}',
                    "limit {{pod}}/{{container}}",
                ),
            ],
            0,
            9,
            unit="bytes",
        ),
        panel(
            "Container restarts (15 min)",
            "timeseries",
            [
                target(
                    'increase(kube_pod_container_status_restarts_total{namespace="rigforge"}[15m])',
                    "{{pod}}/{{container}}",
                )
            ],
            12,
            9,
            description="RigforgeCrashLooping fires at 3 in 15 minutes.",
        ),
        panel(
            "Deployment replicas",
            "timeseries",
            [target('kube_deployment_status_replicas{namespace="rigforge"}', "{{deployment}}")],
            0,
            17,
            w=24,
        ),
        row("Docker Compose (cAdvisor)", 25),
        panel(
            "CPU by container (cores)",
            "timeseries",
            [target(f'sum by (name) (rate(container_cpu_usage_seconds_total{{name=~"rigforge-.*"}}[{RATE}]))', "{{name}}")],
            0,
            26,
        ),
        panel(
            "Memory working set by container",
            "timeseries",
            [target('container_memory_working_set_bytes{name=~"rigforge-.*"}', "{{name}}")],
            12,
            26,
            unit="bytes",
        ),
    ]
    return dashboard("rigforge-kubernetes", "Rigforge / Kubernetes throttling and resources", p)


def build() -> dict[str, str]:
    global _next_id
    out = {}
    for name, make in (("overview", overview), ("queue", queue), ("job", job), ("kubernetes", kubernetes)):
        _next_id = 0
        out[f"{name}.json"] = json.dumps(make(), indent=2) + "\n"
    return out


def main() -> None:
    files = build()
    if "--check" in sys.argv:
        stale = [n for n, text in files.items() if not (OUT / n).exists() or (OUT / n).read_text() != text]
        if stale:
            sys.exit(f"dashboards out of date, run {Path(__file__).name}: {', '.join(stale)}")
        print("dashboards up to date")
        return
    OUT.mkdir(exist_ok=True)
    for name, text in files.items():
        (OUT / name).write_text(text)
        print(f"wrote {OUT / name}")


if __name__ == "__main__":
    main()
