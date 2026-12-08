package upload_test

import (
	"context"
	"fmt"
	"net/http"
	"testing"

	"go.opentelemetry.io/otel"
	sdkmetric "go.opentelemetry.io/otel/sdk/metric"
	"go.opentelemetry.io/otel/sdk/metric/metricdata"

	"github.com/ArianKhademi/rigforge/api/internal/apitest"
)

// The global meter provider can be set only once per process, and the
// upload package's instruments were created against the global delegate at
// init, so they report to this reader from here on.
var reader = func() *sdkmetric.ManualReader {
	r := sdkmetric.NewManualReader()
	otel.SetMeterProvider(sdkmetric.NewMeterProvider(sdkmetric.WithReader(r)))
	return r
}()

func sum(t *testing.T, name string) int64 {
	t.Helper()
	var rm metricdata.ResourceMetrics
	if err := reader.Collect(context.Background(), &rm); err != nil {
		t.Fatal(err)
	}
	for _, sm := range rm.ScopeMetrics {
		for _, m := range sm.Metrics {
			if m.Name == name {
				var total int64
				for _, dp := range m.Data.(metricdata.Sum[int64]).DataPoints {
					total += dp.Value
				}
				return total
			}
		}
	}
	return 0
}

func TestCompletedUploadsCountBytesAndReportedRetries(t *testing.T) {
	bytesBefore, retriesBefore := sum(t, "rigforge.upload.bytes"), sum(t, "rigforge.upload.part.retries")
	e := apitest.New(t)
	up := create(t, e)
	upload(t, e, up.UploadID, 1)
	// Part 2 took the client three attempts; part 3 one (no attempt field,
	// as an older client sends it).
	etag := putPart(t, e, up.UploadID, 2, chunk(2))
	apitest.WantStatus(t, e.Do(user, http.MethodPut, fmt.Sprintf("/api/uploads/%s/parts/2", up.UploadID),
		map[string]any{"etag": etag, "attempt": 3}), http.StatusOK)
	upload(t, e, up.UploadID, 3)
	apitest.WantStatus(t, e.Do(user, http.MethodPost, "/api/uploads/"+up.UploadID+"/complete", nil), http.StatusCreated)

	if got := sum(t, "rigforge.upload.part.retries") - retriesBefore; got != 2 {
		t.Errorf("part retries = %d, want 2", got)
	}
	if got := sum(t, "rigforge.upload.bytes") - bytesBefore; got != int64(len(content)) {
		t.Errorf("upload bytes = %d, want %d", got, len(content))
	}
}
