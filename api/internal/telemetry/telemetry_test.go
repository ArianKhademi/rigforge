package telemetry

import (
	"context"
	"testing"

	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
)

func TestEnabled(t *testing.T) {
	for _, tc := range []struct {
		endpoint, disabled string
		want               bool
	}{
		{"", "", false},
		{"http://collector:4318", "", true},
		{"http://collector:4318", "true", false},
		{"http://collector:4318", "TRUE", false},
	} {
		t.Setenv("OTEL_EXPORTER_OTLP_ENDPOINT", tc.endpoint)
		t.Setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "")
		t.Setenv("OTEL_SDK_DISABLED", tc.disabled)
		if got := Enabled(); got != tc.want {
			t.Errorf("endpoint=%q disabled=%q: Enabled() = %v", tc.endpoint, tc.disabled, got)
		}
	}
}

// Off means off: Setup installs neither a provider nor a propagator.
func TestSetupDisabledInstallsNothing(t *testing.T) {
	t.Setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "")
	t.Setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "")
	prevProvider, prevProp, prevMeters := otel.GetTracerProvider(), otel.GetTextMapPropagator(), otel.GetMeterProvider()
	shutdown, enabled, err := Setup(context.Background(), "rigforge-api", "test", false)
	if err != nil || enabled {
		t.Fatalf("Setup = %v, %v", enabled, err)
	}
	if otel.GetTracerProvider() != prevProvider || otel.GetTextMapPropagator() != prevProp ||
		otel.GetMeterProvider() != prevMeters {
		t.Fatal("Setup changed the globals with telemetry off")
	}
	if err := shutdown(context.Background()); err != nil {
		t.Fatal(err)
	}
}

// The resource carries the shared convention's keys (docs/conventions.md).
func TestResourceAttributes(t *testing.T) {
	t.Setenv("RIGFORGE_ENVIRONMENT", "staging")
	t.Setenv("K8S_NAMESPACE", "rigforge")
	t.Setenv("K8S_POD_NAME", "api-123")
	t.Setenv("K8S_CONTAINER_NAME", "api")
	t.Setenv("OTEL_RESOURCE_ATTRIBUTES", "")
	res, err := Resource(context.Background(), "rigforge-api", "1.2.3")
	if err != nil {
		t.Fatal(err)
	}
	got := map[attribute.Key]string{}
	for _, kv := range res.Attributes() {
		got[kv.Key] = kv.Value.Emit()
	}
	for key, want := range map[attribute.Key]string{
		"service.name":           "rigforge-api",
		"service.version":        "1.2.3",
		"deployment.environment": "staging",
		"k8s.namespace.name":     "rigforge",
		"k8s.pod.name":           "api-123",
		"k8s.container.name":     "api",
	} {
		if got[key] != want {
			t.Errorf("%s = %q, want %q", key, got[key], want)
		}
	}
}

func TestOperation(t *testing.T) {
	for sql, want := range map[string]string{
		"\n\t\tSELECT id FROM jobs": "SELECT",
		"update jobs set x = 1":     "UPDATE",
		"":                          "query",
	} {
		if got := operation(sql); got != want {
			t.Errorf("operation(%q) = %q, want %q", sql, got, want)
		}
	}
}
