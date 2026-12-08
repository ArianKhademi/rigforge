package upload

import (
	"go.opentelemetry.io/otel/metric"

	"github.com/ArianKhademi/rigforge/api/internal/telemetry"
)

// Upload metrics. The bytes themselves go from the browser straight to the
// bucket, so the api counts what it can see: the size of each assembled
// object, and the retries clients report when they record a part. A part
// whose every attempt failed is never recorded, so it is not in the count.
var (
	meter = telemetry.Meter()

	uploadBytes, _ = meter.Int64Counter("rigforge.upload.bytes",
		metric.WithUnit("By"),
		metric.WithDescription("Bytes of completed uploads (the assembled source objects)"))
	uploadsCompleted, _ = meter.Int64Counter("rigforge.uploads.completed",
		metric.WithUnit("{upload}"),
		metric.WithDescription("Uploads completed and turned into an asset and a job"))
	partRetries, _ = meter.Int64Counter("rigforge.upload.part.retries",
		metric.WithUnit("{retry}"),
		metric.WithDescription("Extra PUT attempts clients needed for parts that were then recorded"))
)
