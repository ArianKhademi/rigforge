package telemetry

import (
	"os"
	"runtime"

	"github.com/grafana/pyroscope-go"
)

// ProfilingEnabled reports whether a Pyroscope server is configured.
func ProfilingEnabled() bool { return os.Getenv("PYROSCOPE_SERVER_ADDRESS") != "" }

// StartProfiling starts continuous profiling (CPU, allocations, in-use
// memory, goroutines, mutex and block contention) if PYROSCOPE_SERVER_ADDRESS
// is set. The returned function stops it; it is a no-op when profiling is
// off. Tags use the Prometheus label names from docs/conventions.md.
func StartProfiling(service, version string) (stop func() error, enabled bool, err error) {
	noop := func() error { return nil }
	if !ProfilingEnabled() {
		return noop, false, nil
	}
	tags := map[string]string{"service_version": version}
	if v := os.Getenv("K8S_NAMESPACE"); v != "" {
		tags["k8s_namespace"] = v
	}
	if v := os.Getenv("K8S_POD_NAME"); v != "" {
		tags["k8s_pod"] = v
	}
	// Mutex and block profiles are only collected when a rate is set. 5 means
	// one in five events, which keeps their cost negligible.
	runtime.SetMutexProfileFraction(5)
	runtime.SetBlockProfileRate(5)
	p, err := pyroscope.Start(pyroscope.Config{
		ApplicationName: service,
		ServerAddress:   os.Getenv("PYROSCOPE_SERVER_ADDRESS"),
		Tags:            tags,
		ProfileTypes: []pyroscope.ProfileType{
			pyroscope.ProfileCPU,
			pyroscope.ProfileAllocObjects,
			pyroscope.ProfileAllocSpace,
			pyroscope.ProfileInuseObjects,
			pyroscope.ProfileInuseSpace,
			pyroscope.ProfileGoroutines,
			pyroscope.ProfileMutexCount,
			pyroscope.ProfileMutexDuration,
			pyroscope.ProfileBlockCount,
			pyroscope.ProfileBlockDuration,
		},
	})
	if err != nil {
		return noop, false, err
	}
	return p.Stop, true, nil
}
