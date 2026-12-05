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

func TestProviderExportsOverConfiguredTLSOnShutdown(t *testing.T) {
	for _, entry := range os.Environ() {
		name, _, _ := strings.Cut(entry, "=")
		if strings.HasPrefix(name, "OTEL_") {
			t.Setenv(name, "")
		}
	}
	r := &receiver{requests: make(chan *collector.ExportTraceServiceRequest, 1)}
	server := grpc.NewServer()
	collector.RegisterTraceServiceServer(server, r)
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
	t.Setenv("OTEL_SERVICE_NAME", "custom-worker")

	enabled, err := IsTracingEnabled(os.Getenv)
	require.NoError(t, err)
	provider, err := NewProvider(t.Context(), enabled)
	require.NoError(t, err)
	_, span := provider.Tracer("test").Start(t.Context(), "call")
	span.End()
	ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
	defer cancel()
	require.NoError(t, provider.Shutdown(ctx))
	select {
	case request := <-r.requests:
		require.Len(t, request.ResourceSpans, 1)
		attrs := make(map[string]string)
		for _, attr := range request.ResourceSpans[0].Resource.Attributes {
			attrs[attr.Key] = attr.Value.GetStringValue()
		}
		require.Equal(t, "custom-worker", attrs["service.name"])
	default:
		t.Fatal("shutdown did not export the queued span")
	}
}
