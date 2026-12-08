package storage

import (
	"context"
	"errors"
	"io"
	"time"

	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/trace"

	"github.com/ArianKhademi/rigforge/api/internal/telemetry"
)

// Traced wraps an ObjectStore so every call is a client span. Presigning is
// local (it signs a URL, no request goes out) but is traced too: it is the
// step that hands the browser access to the bucket.
func Traced(inner ObjectStore) ObjectStore { return traced{inner} }

type traced struct{ inner ObjectStore }

func start(ctx context.Context, op, key string, extra ...attribute.KeyValue) (context.Context, trace.Span) {
	attrs := append([]attribute.KeyValue{
		attribute.String("rpc.system", "s3"),
		attribute.String("rpc.method", op),
		attribute.String("aws.s3.key", key),
		telemetry.StageKey.String(telemetry.StageUpload),
	}, extra...)
	return telemetry.Tracer().Start(ctx, "s3 "+op, trace.WithSpanKind(trace.SpanKindClient), trace.WithAttributes(attrs...))
}

// end records err unless it is an expected "not found" answer.
func end(span trace.Span, err error) {
	if err != nil && !errors.Is(err, ErrNotFound) {
		telemetry.RecordError(span, err)
	}
	span.End()
}

func (t traced) CreateMultipartUpload(ctx context.Context, key, contentType string) (string, error) {
	ctx, span := start(ctx, "CreateMultipartUpload", key)
	id, err := t.inner.CreateMultipartUpload(ctx, key, contentType)
	end(span, err)
	return id, err
}

func (t traced) PresignUploadPart(ctx context.Context, key, uploadID string, partNumber int, ttl time.Duration) (string, error) {
	ctx, span := start(ctx, "PresignUploadPart", key, attribute.Int("aws.s3.part_number", partNumber))
	url, err := t.inner.PresignUploadPart(ctx, key, uploadID, partNumber, ttl)
	end(span, err)
	return url, err
}

func (t traced) ListParts(ctx context.Context, key, uploadID string) ([]StoredPart, error) {
	ctx, span := start(ctx, "ListParts", key)
	parts, err := t.inner.ListParts(ctx, key, uploadID)
	span.SetAttributes(attribute.Int("rigforge.parts", len(parts)))
	end(span, err)
	return parts, err
}

func (t traced) CompleteMultipartUpload(ctx context.Context, key, uploadID string, parts []CompletedPart) error {
	ctx, span := start(ctx, "CompleteMultipartUpload", key, attribute.Int("rigforge.parts", len(parts)))
	err := t.inner.CompleteMultipartUpload(ctx, key, uploadID, parts)
	end(span, err)
	return err
}

func (t traced) AbortMultipartUpload(ctx context.Context, key, uploadID string) error {
	ctx, span := start(ctx, "AbortMultipartUpload", key)
	err := t.inner.AbortMultipartUpload(ctx, key, uploadID)
	end(span, err)
	return err
}

func (t traced) HeadObject(ctx context.Context, key string) (ObjectInfo, error) {
	ctx, span := start(ctx, "HeadObject", key)
	info, err := t.inner.HeadObject(ctx, key)
	span.SetAttributes(attribute.Int64("rigforge.object.size", info.Size))
	end(span, err)
	return info, err
}

func (t traced) PresignGet(ctx context.Context, key string, ttl time.Duration, downloadFilename string) (string, error) {
	ctx, span := start(ctx, "PresignGet", key)
	url, err := t.inner.PresignGet(ctx, key, ttl, downloadFilename)
	end(span, err)
	return url, err
}

func (t traced) PutObject(ctx context.Context, key, contentType string, body io.Reader, size int64) error {
	ctx, span := start(ctx, "PutObject", key, attribute.Int64("rigforge.object.size", size))
	err := t.inner.PutObject(ctx, key, contentType, body, size)
	end(span, err)
	return err
}

func (t traced) DeletePrefix(ctx context.Context, prefix string) error {
	ctx, span := start(ctx, "DeletePrefix", prefix)
	err := t.inner.DeletePrefix(ctx, prefix)
	end(span, err)
	return err
}
