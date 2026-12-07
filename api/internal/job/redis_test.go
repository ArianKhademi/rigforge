package job

import (
	"context"
	"os"
	"strings"
	"testing"

	"github.com/redis/go-redis/v9"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/propagation"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"

	"github.com/ArianKhademi/rigforge/api/internal/store"
)

func testJob() *store.Job {
	return &store.Job{ID: "job-1", AssetID: "asset-1", Type: store.JobTypeProcessVideo, Attempt: 1}
}

// With tracing off (the default global propagator is a no-op) the message is
// exactly the four fields it always was.
func TestMessageValuesWithoutTracing(t *testing.T) {
	values := messageValues(context.Background(), testJob())
	if len(values) != 4 {
		t.Fatalf("message has %d fields, want 4: %v", len(values), values)
	}
	if _, ok := values["traceparent"]; ok {
		t.Fatal("traceparent written with tracing off")
	}
}

// installTracing sets up an in-memory tracer provider and the W3C propagator
// for one test, as telemetry.Setup does with an exporter.
func installTracing(t *testing.T) *tracetest.SpanRecorder {
	t.Helper()
	recorder := tracetest.NewSpanRecorder()
	provider := sdktrace.NewTracerProvider(sdktrace.WithSpanProcessor(recorder))
	prevProvider, prevProp := otel.GetTracerProvider(), otel.GetTextMapPropagator()
	otel.SetTracerProvider(provider)
	otel.SetTextMapPropagator(propagation.TraceContext{})
	t.Cleanup(func() {
		otel.SetTracerProvider(prevProvider)
		otel.SetTextMapPropagator(prevProp)
	})
	return recorder
}

// With tracing on, the message carries the trace context of the caller.
func TestMessageValuesCarryTraceparent(t *testing.T) {
	installTracing(t)
	ctx, span := otel.Tracer("test").Start(context.Background(), "request")
	defer span.End()

	values := messageValues(ctx, testJob())
	tp, _ := values["traceparent"].(string)
	traceID := span.SpanContext().TraceID().String()
	if !strings.Contains(tp, traceID) {
		t.Fatalf("traceparent %q does not carry trace %s", tp, traceID)
	}
}

// Against a real Redis: the stream entry carries the traceparent of the
// publish span, which is a child of the request span.
func TestEnqueueWritesTraceparentToStream(t *testing.T) {
	url := os.Getenv("RIGFORGE_TEST_REDIS_URL")
	if url == "" {
		t.Skip("RIGFORGE_TEST_REDIS_URL not set")
	}
	opts, err := redis.ParseURL(url)
	if err != nil {
		t.Fatal(err)
	}
	// A database of its own: the integration tests use the "jobs" stream of
	// the configured database concurrently (Go runs packages in parallel).
	opts.DB = 12
	client := redis.NewClient(opts)
	defer client.Close()
	ctx := context.Background()
	if err := client.Del(ctx, Stream).Err(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { client.Del(context.Background(), Stream) })

	recorder := installTracing(t)
	reqCtx, req := otel.Tracer("test").Start(ctx, "request")
	if err := (&RedisQueue{Client: client}).Enqueue(reqCtx, testJob()); err != nil {
		t.Fatal(err)
	}
	req.End()

	entries, err := client.XRange(ctx, Stream, "-", "+").Result()
	if err != nil || len(entries) != 1 {
		t.Fatalf("stream entries: %v, %v", entries, err)
	}
	tp, _ := entries[0].Values["traceparent"].(string)

	var publish sdktrace.ReadOnlySpan
	for _, s := range recorder.Ended() {
		if s.Name() == "jobs publish" {
			publish = s
		}
	}
	if publish == nil {
		t.Fatal("no publish span")
	}
	if publish.Parent().SpanID() != req.SpanContext().SpanID() {
		t.Fatal("publish span is not a child of the request span")
	}
	want := "00-" + publish.SpanContext().TraceID().String() + "-" + publish.SpanContext().SpanID().String() + "-01"
	if tp != want {
		t.Fatalf("traceparent = %q, want %q", tp, want)
	}
}
