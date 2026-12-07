package storage

import (
	"context"
	"errors"
	"testing"
	"time"

	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/codes"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"
)

func TestTracedRecordsSpansAndPassesResultsThrough(t *testing.T) {
	recorder := tracetest.NewSpanRecorder()
	prev := otel.GetTracerProvider()
	otel.SetTracerProvider(sdktrace.NewTracerProvider(sdktrace.WithSpanProcessor(recorder)))
	t.Cleanup(func() { otel.SetTracerProvider(prev) })

	ctx := context.Background()
	store := Traced(NewFake())
	id, err := store.CreateMultipartUpload(ctx, "uploads/a/source", "video/mp4")
	if err != nil || id == "" {
		t.Fatalf("CreateMultipartUpload = %q, %v", id, err)
	}
	if url, err := store.PresignUploadPart(ctx, "uploads/a/source", id, 1, time.Minute); err != nil || url == "" {
		t.Fatalf("PresignUploadPart = %q, %v", url, err)
	}
	// "Not found" is an answer, not a failure of the call.
	if _, err := store.HeadObject(ctx, "missing"); !errors.Is(err, ErrNotFound) {
		t.Fatalf("HeadObject err = %v", err)
	}
	// A real failure is recorded on the span.
	if err := store.CompleteMultipartUpload(ctx, "uploads/a/source", "no-such-upload", nil); err == nil {
		t.Fatal("completing an unknown upload succeeded")
	}

	byName := map[string]sdktrace.ReadOnlySpan{}
	for _, s := range recorder.Ended() {
		byName[s.Name()] = s
	}
	for _, name := range []string{"s3 CreateMultipartUpload", "s3 PresignUploadPart", "s3 HeadObject", "s3 CompleteMultipartUpload"} {
		if byName[name] == nil {
			t.Fatalf("no span %q", name)
		}
	}
	if byName["s3 HeadObject"].Status().Code == codes.Error {
		t.Error("not-found HeadObject marked as an error")
	}
	if byName["s3 CompleteMultipartUpload"].Status().Code != codes.Error {
		t.Error("failed CompleteMultipartUpload not marked as an error")
	}
	stage := ""
	for _, kv := range byName["s3 PresignUploadPart"].Attributes() {
		if kv.Key == "app.stage" {
			stage = kv.Value.AsString()
		}
	}
	if stage != "upload" {
		t.Errorf("app.stage = %q, want upload", stage)
	}
}
