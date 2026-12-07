// Package telemetry provides functions to set up tracing using the standard
// OpenTelemetry environment variables.
package telemetry

import (
	"context"
	"fmt"
	"strings"

	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/exporters/otlp/otlptrace/otlptracegrpc"
	"go.opentelemetry.io/otel/sdk/resource"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
)

// IsTracingEnabled examines OpenTelemetry environment variables to determine
// whether tracing is enabled.
func IsTracingEnabled(getenv func(string) string) (bool, error) {
	exporter := strings.ToLower(strings.TrimSpace(getenv("OTEL_TRACES_EXPORTER")))
	if exporter == "" {
		exporter = "otlp"
	}
	if strings.EqualFold(strings.TrimSpace(getenv("OTEL_SDK_DISABLED")), "true") || exporter == "none" {
		return false, nil
	}
	if exporter != "otlp" {
		return false, fmt.Errorf("OTEL_TRACES_EXPORTER must be either \"otlp\" or \"none\"")
	}

	protocol := strings.TrimSpace(getenv("OTEL_EXPORTER_OTLP_TRACES_PROTOCOL"))
	if protocol == "" {
		protocol = strings.TrimSpace(getenv("OTEL_EXPORTER_OTLP_PROTOCOL"))
	}
	if protocol != "" && !strings.EqualFold(protocol, "grpc") {
		return false, fmt.Errorf("OTEL_EXPORTER_OTLP_TRACES_PROTOCOL / OTEL_EXPORTER_OTLP_PROTOCOL must be grpc")
	}

	return true, nil
}

// NewProvider constructs a provider without setting the global provider. Callers
// must shut it down after draining execution and executor-report finalization.
func NewProvider(ctx context.Context, tracingEnabled bool) (*sdktrace.TracerProvider, error) {
	res, err := resource.New(ctx,
		resource.WithTelemetrySDK(),
		resource.WithAttributes(attribute.String("service.name", "readie-worker")),
		resource.WithFromEnv(),
	)
	if err != nil {
		return nil, fmt.Errorf("configure telemetry resource: %w", err)
	}
	if !tracingEnabled {
		return sdktrace.NewTracerProvider(sdktrace.WithResource(res), sdktrace.WithSampler(sdktrace.NeverSample())), nil
	}

	// `otlptracegrpc.New` reads environment variables for config.
	exporter, err := otlptracegrpc.New(ctx)
	if err != nil {
		return nil, fmt.Errorf("configure OTLP exporter: %w", err)
	}
	return sdktrace.NewTracerProvider(sdktrace.WithResource(res), sdktrace.WithBatcher(exporter)), nil
}
