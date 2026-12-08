// Package telemetry sets up OpenTelemetry tracing and metrics, Pyroscope
// profiling and the conventions log format for the api.
//
// Tracing and metrics are off unless an OTLP endpoint is configured
// (OTEL_EXPORTER_OTLP_ENDPOINT or OTEL_EXPORTER_OTLP_TRACES_ENDPOINT) and
// OTEL_SDK_DISABLED is not "true". When it is off nothing is installed: the
// global tracer provider stays the no-op default, no propagator is set (so no
// traceparent is ever written to a stream message), and the HTTP middleware
// is not added. The api then behaves exactly as it did without this package.
//
// Resource attributes follow docs/conventions.md: service.name,
// service.version, deployment.environment and, on Kubernetes, the
// k8s.namespace.name / k8s.pod.name / k8s.container.name the pod spec passes
// in through the downward API.
package telemetry

import (
	"context"
	"errors"
	"log/slog"
	"os"
	"strings"

	"go.opentelemetry.io/contrib/bridges/otelslog"
	"go.opentelemetry.io/contrib/instrumentation/runtime"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/exporters/otlp/otlplog/otlploghttp"
	"go.opentelemetry.io/otel/exporters/otlp/otlpmetric/otlpmetrichttp"
	"go.opentelemetry.io/otel/exporters/otlp/otlptrace/otlptracehttp"
	"go.opentelemetry.io/otel/log/global"
	"go.opentelemetry.io/otel/metric"
	"go.opentelemetry.io/otel/propagation"
	sdklog "go.opentelemetry.io/otel/sdk/log"
	sdkmetric "go.opentelemetry.io/otel/sdk/metric"
	"go.opentelemetry.io/otel/sdk/resource"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/trace"

	otelpyroscope "github.com/grafana/otel-profiling-go"
)

// ScopeName is the instrumentation scope of every span the api creates itself.
const ScopeName = "github.com/ArianKhademi/rigforge/api"

// StageKey is the custom attribute naming the pipeline stage a span belongs
// to (docs/conventions.md lists the values).
const StageKey = attribute.Key("app.stage")

// Stage values used by the api.
const (
	StageUpload  = "upload"
	StageEnqueue = "enqueue"
)

// Meter returns the api's meter. Instruments created from it before Setup
// installs a provider start reporting once it does.
func Meter() metric.Meter { return otel.Meter(ScopeName) }

// Tracer returns the api's tracer. It reads the global provider on every
// call, so it is the no-op tracer when tracing is off.
func Tracer() trace.Tracer { return otel.Tracer(ScopeName) }

// Enabled reports whether the environment asks for tracing.
func Enabled() bool {
	if strings.EqualFold(os.Getenv("OTEL_SDK_DISABLED"), "true") {
		return false
	}
	return os.Getenv("OTEL_EXPORTER_OTLP_ENDPOINT") != "" || os.Getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT") != ""
}

// Resource builds the resource every span of this process carries.
// OTEL_RESOURCE_ATTRIBUTES and OTEL_SERVICE_NAME still apply on top.
func Resource(ctx context.Context, service, version string) (*resource.Resource, error) {
	attrs := []attribute.KeyValue{
		attribute.String("service.name", service),
		attribute.String("service.version", version),
		attribute.String("deployment.environment", envOr("RIGFORGE_ENVIRONMENT", "development")),
	}
	for key, env := range map[string]string{
		"k8s.namespace.name": "K8S_NAMESPACE",
		"k8s.pod.name":       "K8S_POD_NAME",
		"k8s.container.name": "K8S_CONTAINER_NAME",
	} {
		if v := os.Getenv(env); v != "" {
			attrs = append(attrs, attribute.String(key, v))
		}
	}
	// No schema URL: these keys are the shared convention, and
	// deployment.environment is deliberately the older name.
	base := resource.NewWithAttributes("", attrs...)
	fromEnv, err := resource.New(ctx, resource.WithFromEnv())
	if err != nil {
		return nil, err
	}
	return resource.Merge(base, fromEnv)
}

// Setup installs the tracer, meter and logger providers and the W3C
// propagator if
// telemetry is enabled. The returned function flushes and stops them; it is
// a no-op when telemetry is off.
//
// profiling says whether StartProfiling is running, in which case spans are
// tagged with profile ids.
func Setup(ctx context.Context, service, version string, profiling bool) (shutdown func(context.Context) error, enabled bool, err error) {
	noop := func(context.Context) error { return nil }
	if !Enabled() {
		return noop, false, nil
	}
	res, err := Resource(ctx, service, version)
	if err != nil {
		return noop, false, err
	}
	// The exporter reads endpoint, headers, protocol and timeout from the
	// standard OTEL_EXPORTER_OTLP_* variables.
	exporter, err := otlptracehttp.New(ctx)
	if err != nil {
		return noop, false, err
	}
	provider := sdktrace.NewTracerProvider(
		sdktrace.WithBatcher(exporter),
		sdktrace.WithResource(res),
	)
	var tp trace.TracerProvider = provider
	if profiling {
		tp = otelpyroscope.NewTracerProvider(provider)
	}
	otel.SetTracerProvider(tp)
	otel.SetTextMapPropagator(propagation.NewCompositeTextMapPropagator(propagation.TraceContext{}, propagation.Baggage{}))

	// OTEL_METRIC_EXPORT_INTERVAL (ms) overrides the reader's 60 s default.
	metricExporter, err := otlpmetrichttp.New(ctx)
	if err != nil {
		return noop, false, errors.Join(err, provider.Shutdown(ctx))
	}
	meters := sdkmetric.NewMeterProvider(
		sdkmetric.WithReader(sdkmetric.NewPeriodicReader(metricExporter)),
		sdkmetric.WithResource(res),
	)
	otel.SetMeterProvider(meters)
	// Go runtime: heap, GC, goroutines, CPU time.
	if err := runtime.Start(runtime.WithMeterProvider(meters)); err != nil {
		return noop, false, errors.Join(err, provider.Shutdown(ctx), meters.Shutdown(ctx))
	}

	// Logs: OTLPLogHandler sends slog records here, with the trace context
	// of the ctx they were logged with.
	logExporter, err := otlploghttp.New(ctx)
	if err != nil {
		return noop, false, errors.Join(err, provider.Shutdown(ctx), meters.Shutdown(ctx))
	}
	logs := sdklog.NewLoggerProvider(
		sdklog.WithProcessor(sdklog.NewBatchProcessor(logExporter)),
		sdklog.WithResource(res),
	)
	global.SetLoggerProvider(logs)
	return func(ctx context.Context) error {
		return errors.Join(provider.ForceFlush(ctx), provider.Shutdown(ctx), meters.Shutdown(ctx), logs.Shutdown(ctx))
	}, true, nil
}

// OTLPLogHandler is a slog handler that sends records to the global logger
// provider Setup installs (a no-op one when telemetry is off).
func OTLPLogHandler() slog.Handler { return otelslog.NewHandler(ScopeName) }

// RecordError marks the span as failed with err. A nil err does nothing.
func RecordError(span trace.Span, err error) {
	if err == nil {
		return
	}
	span.RecordError(err)
	span.SetStatus(codes.Error, err.Error())
}

func envOr(key, fallback string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return fallback
}
