FROM prom/prometheus:v3.16.0
COPY prometheus.yml /etc/prometheus/prometheus.yml
COPY rules /etc/prometheus/rules
# Exemplars link histogram buckets to traces; native OTLP is not used (the
# collector exposes a scrape endpoint). The remote-write receiver takes the
# samples an in-cluster agent Collector scrapes (deploy/observability/agent).
CMD ["--config.file=/etc/prometheus/prometheus.yml", "--storage.tsdb.path=/prometheus", "--enable-feature=exemplar-storage", "--web.enable-remote-write-receiver"]
