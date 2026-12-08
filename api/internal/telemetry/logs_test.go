package telemetry

import (
	"bytes"
	"context"
	"encoding/json"
	"log/slog"
	"testing"

	"go.opentelemetry.io/otel/trace"
)

func TestLogHandlerFollowsTheConventions(t *testing.T) {
	var buf bytes.Buffer
	log := slog.New(NewLogHandler(&buf, "rigforge-api")).With("component", "test")

	traceID, _ := trace.TraceIDFromHex("4bf92f3577b34da6a3ce929d0e0e4736")
	spanID, _ := trace.SpanIDFromHex("00f067aa0ba902b7")
	ctx := trace.ContextWithSpanContext(context.Background(), trace.NewSpanContext(trace.SpanContextConfig{
		TraceID: traceID, SpanID: spanID, TraceFlags: trace.FlagsSampled,
	}))
	log.InfoContext(ctx, "request", "status", 200)
	log.Warn("no span")

	lines := bytes.Split(bytes.TrimSpace(buf.Bytes()), []byte("\n"))
	if len(lines) != 2 {
		t.Fatalf("got %d lines", len(lines))
	}
	var with, without map[string]any
	if err := json.Unmarshal(lines[0], &with); err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(lines[1], &without); err != nil {
		t.Fatal(err)
	}
	for key, want := range map[string]any{
		"body": "request", "severity_text": "INFO", "service.name": "rigforge-api", "component": "test",
		"trace_id": "4bf92f3577b34da6a3ce929d0e0e4736", "span_id": "00f067aa0ba902b7", "status": float64(200),
	} {
		if with[key] != want {
			t.Errorf("%s = %v, want %v", key, with[key], want)
		}
	}
	if _, ok := with["timestamp"]; !ok {
		t.Error("no timestamp")
	}
	if _, ok := without["trace_id"]; ok {
		t.Error("trace_id on a line logged without a span")
	}
	if without["severity_text"] != "WARN" {
		t.Errorf("severity_text = %v", without["severity_text"])
	}
}

func TestProfilingOffWithoutAServer(t *testing.T) {
	t.Setenv("PYROSCOPE_SERVER_ADDRESS", "")
	stop, enabled, err := StartProfiling("rigforge-api", "test")
	if err != nil || enabled {
		t.Fatalf("StartProfiling = %v, %v", enabled, err)
	}
	if err := stop(); err != nil {
		t.Fatal(err)
	}
}
