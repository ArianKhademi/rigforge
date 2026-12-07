# Tempo 2.10 (single binary). The 3.x line changed its architecture; 2.10 is
# the last line whose monolithic mode is the documented local setup.
FROM grafana/tempo:2.10.10
COPY tempo.yaml /etc/tempo.yaml
CMD ["-config.file=/etc/tempo.yaml"]
