package telemetry

import (
	"context"
	"encoding/pem"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/stretchr/testify/require"
	collectorMetrics "go.opentelemetry.io/proto/otlp/collector/metrics/v1"
	collector "go.opentelemetry.io/proto/otlp/collector/trace/v1"
	"google.golang.org/grpc"
)

func TestTracingSelection(t *testing.T) {
	for _, test := range []struct {
		name    string
		env     map[string]string
		enabled bool
		err     string
	}{
		{name: "defaults", enabled: true},
		{name: "disabled skips validation", env: map[string]string{"OTEL_SDK_DISABLED": "true", "OTEL_TRACES_EXPORTER": "console"}},
		{name: "no exporter", env: map[string]string{"OTEL_TRACES_EXPORTER": "none"}},
		{name: "trace protocol takes precedence", env: map[string]string{"OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf", "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "grpc"}, enabled: true},
		{name: "unsupported protocol", env: map[string]string{"OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf"}, err: "OTEL_EXPORTER_OTLP_PROTOCOL"},
	} {
		t.Run(test.name, func(t *testing.T) {
			enabled, err := IsTracingEnabled(func(key string) string { return test.env[key] })
			if test.err != "" {
				require.ErrorContains(t, err, test.err)
				return
			}
			require.NoError(t, err)
			require.Equal(t, test.enabled, enabled)
		})
	}
}

type receiver struct {
	collector.UnimplementedTraceServiceServer
	requests chan *collector.ExportTraceServiceRequest
}

func (r *receiver) Export(_ context.Context, request *collector.ExportTraceServiceRequest) (*collector.ExportTraceServiceResponse, error) {
	r.requests <- request
	return &collector.ExportTraceServiceResponse{}, nil
}

type metricsReceiver struct {
	collectorMetrics.UnimplementedMetricsServiceServer
	requests chan *collectorMetrics.ExportMetricsServiceRequest
}

func (r *metricsReceiver) Export(_ context.Context, request *collectorMetrics.ExportMetricsServiceRequest) (*collectorMetrics.ExportMetricsServiceResponse, error) {
	r.requests <- request
	return &collectorMetrics.ExportMetricsServiceResponse{}, nil
}

func TestProvidersExportOverConfiguredTLSOnShutdown(t *testing.T) {
	for _, entry := range os.Environ() {
		name, _, _ := strings.Cut(entry, "=")
		if strings.HasPrefix(name, "OTEL_") {
			t.Setenv(name, "")
		}
	}
	r := &receiver{requests: make(chan *collector.ExportTraceServiceRequest, 1)}
	server := grpc.NewServer()
	collector.RegisterTraceServiceServer(server, r)
	metrics := &metricsReceiver{requests: make(chan *collectorMetrics.ExportMetricsServiceRequest, 1)}
	collectorMetrics.RegisterMetricsServiceServer(server, metrics)
	defer server.Stop()
	httpServer := httptest.NewUnstartedServer(server)
	httpServer.EnableHTTP2 = true
	httpServer.StartTLS()
	defer httpServer.Close()

	certPath := filepath.Join(t.TempDir(), "collector.pem")
	cert := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: httpServer.Certificate().Raw})
	require.NoError(t, os.WriteFile(certPath, cert, 0o600))
	t.Setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://ignored.invalid:4317")
	t.Setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", httpServer.URL)
	t.Setenv("OTEL_EXPORTER_OTLP_TRACES_CERTIFICATE", certPath)
	t.Setenv("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", httpServer.URL)
	t.Setenv("OTEL_EXPORTER_OTLP_METRICS_CERTIFICATE", certPath)
	t.Setenv("OTEL_SERVICE_NAME", "custom-worker")

	providers, err := NewProviders(t.Context(), true, true)
	require.NoError(t, err)
	_, span := providers.Traces.Tracer("test").Start(t.Context(), "call")
	span.End()
	loads := 0
	require.NoError(t, ObserveLoad(providers.Metrics.Meter("test"), "gpu", 123, func() (int32, int64) {
		loads++
		return 0, 0
	}))
	ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
	defer cancel()
	require.NoError(t, providers.Shutdown(ctx))
	var instanceID string
	select {
	case request := <-r.requests:
		require.Len(t, request.ResourceSpans, 1)
		attrs := make(map[string]string)
		for _, attr := range request.ResourceSpans[0].Resource.Attributes {
			attrs[attr.Key] = attr.Value.GetStringValue()
		}
		require.Equal(t, "custom-worker", attrs["service.name"])
		instanceID = attrs["service.instance.id"]
		require.NotEmpty(t, instanceID)
	default:
		t.Fatal("shutdown did not export the queued span")
	}
	select {
	case request := <-metrics.requests:
		require.Equal(t, 1, loads, "one snapshot for all three observations")
		require.Len(t, request.ResourceMetrics, 1)
		res := request.ResourceMetrics[0]
		attrs := make(map[string]string)
		for _, attr := range res.Resource.Attributes {
			attrs[attr.Key] = attr.Value.GetStringValue()
		}
		require.Equal(t, instanceID, attrs["service.instance.id"])
		require.Equal(t, "custom-worker", attrs["service.name"])
		points := map[string]int64{}
		for _, m := range res.ScopeMetrics[0].Metrics {
			points[m.Name] = m.GetSum().GetDataPoints()[0].GetAsInt()
		}
		require.Equal(t, map[string]int64{
			"readie.worker.memory.capacity": 123, "readie.worker.memory.reserved": 0, "readie.worker.executors.active": 0,
		}, points)
	default:
		t.Fatal("shutdown did not export worker load")
	}
}
