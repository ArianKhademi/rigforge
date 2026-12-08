package job

import (
	"context"
	"strconv"

	"github.com/redis/go-redis/v9"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/metric"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/trace"

	"github.com/ArianKhademi/rigforge/api/internal/store"
	"github.com/ArianKhademi/rigforge/api/internal/telemetry"
)

const (
	// Stream is the Redis stream the workers read with consumer group "workers".
	Stream = "jobs"
	// eventChannelPrefix + jobID is the pub/sub channel a worker publishes to
	// whenever it changes a job row.
	eventChannelPrefix = "job-events:"
)

// RedisQueue is the producer side of the job queue. Retries, acks, dead
// lettering and reclaiming all live in the worker (worker/rigforge_worker/queue.py).
type RedisQueue struct {
	Client *redis.Client
}

func (q *RedisQueue) Enqueue(ctx context.Context, j *store.Job) error {
	ctx, span := telemetry.Tracer().Start(ctx, "jobs publish",
		trace.WithSpanKind(trace.SpanKindProducer),
		trace.WithAttributes(
			attribute.String("messaging.system", "redis"),
			attribute.String("messaging.operation.type", "send"),
			attribute.String("messaging.destination.name", Stream),
			attribute.String("rigforge.job.id", j.ID),
			attribute.Int("rigforge.job.attempt", j.Attempt),
			telemetry.StageKey.String(telemetry.StageEnqueue),
		))
	defer span.End()
	values := messageValues(ctx, j)
	id, err := q.Client.XAdd(ctx, &redis.XAddArgs{Stream: Stream, Values: values}).Result()
	if err != nil {
		telemetry.RecordError(span, err)
		enqueued.Add(ctx, 1, metric.WithAttributes(attribute.String("result", "error")))
		return err
	}
	span.SetAttributes(attribute.String("messaging.message.id", id))
	enqueued.Add(ctx, 1, metric.WithAttributes(attribute.String("result", "ok")))
	return nil
}

// enqueued counts XADDs to the jobs stream. A failed one is not lost: the
// dispatcher retries rows that were never enqueued.
var enqueued, _ = telemetry.Meter().Int64Counter("rigforge.jobs.enqueued",
	metric.WithUnit("{job}"),
	metric.WithDescription("Jobs added to the jobs stream by the api, by result (ok, error)"))

// messageValues is the stream entry for a job. The message is deliberately
// tiny: ids only. The worker reads everything else from the job row, so a
// message can never go stale. With tracing on, the W3C trace context of ctx
// rides along as a "traceparent" field so the worker's spans join the trace
// of the request that created the job; with tracing off no propagator is
// installed and the field is never written.
func messageValues(ctx context.Context, j *store.Job) map[string]any {
	values := map[string]any{
		"jobId":   j.ID,
		"assetId": j.AssetID,
		"type":    j.Type,
		"attempt": strconv.Itoa(j.Attempt),
	}
	carrier := propagation.MapCarrier{}
	otel.GetTextMapPropagator().Inject(ctx, carrier)
	for k, v := range carrier {
		values[k] = v
	}
	return values
}

// RedisEvents subscribes to a job's pub/sub channel.
type RedisEvents struct {
	Client *redis.Client
}

// Subscribe returns a channel that receives a tick whenever the worker
// publishes for jobID, and a function that ends the subscription. The
// subscription is confirmed by Redis before Subscribe returns, so a caller
// that reads the job row afterwards cannot miss an update in between.
func (e *RedisEvents) Subscribe(ctx context.Context, jobID string) (<-chan struct{}, func(), error) {
	sub := e.Client.Subscribe(ctx, eventChannelPrefix+jobID)
	if _, err := sub.Receive(ctx); err != nil {
		_ = sub.Close()
		return nil, nil, err
	}
	wake := make(chan struct{}, 1)
	go func() {
		for range sub.Channel() {
			// Non-blocking send: the payload is irrelevant (the handler
			// re-reads the row), so several quick updates collapse into one tick.
			select {
			case wake <- struct{}{}:
			default:
			}
		}
	}()
	return wake, func() { _ = sub.Close() }, nil
}
