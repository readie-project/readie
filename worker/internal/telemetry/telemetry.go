// Package telemetry sets up the worker's process-owned OpenTelemetry providers.
package telemetry

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"time"

	"github.com/google/uuid"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/exporters/otlp/otlpmetric/otlpmetricgrpc"
	"go.opentelemetry.io/otel/exporters/otlp/otlptrace/otlptracegrpc"
	"go.opentelemetry.io/otel/metric"
	metricnoop "go.opentelemetry.io/otel/metric/noop"
	sdkmetric "go.opentelemetry.io/otel/sdk/metric"
	"go.opentelemetry.io/otel/sdk/resource"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/trace"
	tracenoop "go.opentelemetry.io/otel/trace/noop"
)

// ShutdownTimeout bounds final export of both signals together.
const ShutdownTimeout = 5 * time.Second

// IsTracingEnabled examines the environment independently of metrics settings.
func IsTracingEnabled(getenv func(string) string) (bool, error) {
	return exportEnabled(getenv, "TRACES")
}

// IsMetricsEnabled examines the environment independently of trace settings.
func IsMetricsEnabled(getenv func(string) string) (bool, error) {
	return exportEnabled(getenv, "METRICS")
}

func exportEnabled(getenv func(string) string, signal string) (bool, error) {
	key := "OTEL_" + signal + "_EXPORTER"
	exporter := strings.ToLower(strings.TrimSpace(getenv(key)))
	if strings.EqualFold(strings.TrimSpace(getenv("OTEL_SDK_DISABLED")), "true") || exporter == "none" {
		return false, nil
	}
	if exporter != "" && exporter != "otlp" {
		return false, fmt.Errorf("%s must be either \"otlp\" or \"none\"", key)
	}

	protocolKey := "OTEL_EXPORTER_OTLP_" + signal + "_PROTOCOL"
	protocol := strings.TrimSpace(getenv(protocolKey))
	if protocol == "" {
		protocol = strings.TrimSpace(getenv("OTEL_EXPORTER_OTLP_PROTOCOL"))
	}
	if protocol != "" && !strings.EqualFold(protocol, "grpc") {
		return false, fmt.Errorf("%s / OTEL_EXPORTER_OTLP_PROTOCOL must be grpc", protocolKey)
	}

	return true, nil
}

// Providers share the process's resource but export independently.
type Providers struct {
	Traces  trace.TracerProvider
	Metrics metric.MeterProvider

	shutdowns []func(context.Context) error
}

// NewProviders constructs non-global providers. Callers shut them down after
// draining execution and executor report finalization.
func NewProviders(ctx context.Context, tracing, metrics bool) (Providers, error) {
	p := Providers{Traces: tracenoop.NewTracerProvider(), Metrics: metricnoop.NewMeterProvider()}
	if !tracing && !metrics {
		return p, nil
	}

	res, err := resource.New(ctx,
		resource.WithTelemetrySDK(),
		resource.WithAttributes(
			attribute.String("service.name", "readie-worker"),
			attribute.String("service.instance.id", uuid.NewString()),
		),
		resource.WithFromEnv(),
	)
	if err != nil {
		return Providers{}, fmt.Errorf("configure telemetry resource: %w", err)
	}
	// The exporters read signal-specific and generic OTLP settings from the environment.
	if tracing {
		exporter, traceErr := otlptracegrpc.New(ctx)
		if traceErr != nil {
			return Providers{}, fmt.Errorf("configure OTLP trace exporter: %w", traceErr)
		}
		provider := sdktrace.NewTracerProvider(sdktrace.WithResource(res), sdktrace.WithBatcher(exporter))
		p.Traces = provider
		p.shutdowns = append(p.shutdowns, provider.Shutdown)
	}
	if metrics {
		exporter, metricErr := otlpmetricgrpc.New(ctx,
			otlpmetricgrpc.WithTemporalitySelector(sdkmetric.DefaultTemporalitySelector))
		if metricErr != nil {
			flushCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), ShutdownTimeout)
			defer cancel()
			return Providers{}, errors.Join(
				fmt.Errorf("configure OTLP metric exporter: %w", metricErr), p.Shutdown(flushCtx))
		}
		provider := sdkmetric.NewMeterProvider(sdkmetric.WithResource(res),
			sdkmetric.WithReader(sdkmetric.NewPeriodicReader(exporter)), sdkmetric.WithView(ReadinessView()))
		p.Metrics = provider
		p.shutdowns = append(p.shutdowns, provider.Shutdown)
	}
	return p, nil
}

// Shutdown lets both SDKs flush within a single caller-supplied budget.
func (p Providers) Shutdown(ctx context.Context) error {
	results := make(chan error, len(p.shutdowns))
	for _, shutdown := range p.shutdowns {
		go func() { results <- shutdown(ctx) }()
	}
	var err error
	for range p.shutdowns {
		select {
		case result := <-results:
			err = errors.Join(err, result)
		case <-ctx.Done():
			return errors.Join(err, ctx.Err())
		}
	}
	return err
}

// ReadyDuration names the histogram from acquisition through executor dial.
const ReadyDuration = "readie.sandbox.ready.duration"

// ReadinessView aggregates executor-ready times as a native base-2 histogram.
func ReadinessView() sdkmetric.View {
	return sdkmetric.NewView(sdkmetric.Instrument{Name: ReadyDuration}, sdkmetric.Stream{
		Aggregation: sdkmetric.AggregationBase2ExponentialHistogram{MaxSize: 160, MaxScale: 8},
	})
}

// ObserveLoad publishes a consistent snapshot per collection, even when idle.
// The callback belongs to the process meter and the worker's only manager.
func ObserveLoad(meter metric.Meter, flavor string, capacity int64, load func() (int32, int64)) error {
	total, err := meter.Int64ObservableUpDownCounter("readie.worker.memory.capacity", metric.WithUnit("By"))
	if err != nil {
		return fmt.Errorf("register worker memory capacity: %w", err)
	}
	reserved, err := meter.Int64ObservableUpDownCounter("readie.worker.memory.reserved", metric.WithUnit("By"))
	if err != nil {
		return fmt.Errorf("register worker reserved memory: %w", err)
	}
	active, err := meter.Int64ObservableUpDownCounter("readie.worker.executors.active", metric.WithUnit("1"))
	if err != nil {
		return fmt.Errorf("register worker active executors: %w", err)
	}
	attrs := metric.WithAttributeSet(attribute.NewSet(attribute.String("flavor", flavor)))
	if _, err := meter.RegisterCallback(func(_ context.Context, observer metric.Observer) error {
		count, bytes := load()
		observer.ObserveInt64(total, capacity, attrs)
		observer.ObserveInt64(reserved, bytes, attrs)
		observer.ObserveInt64(active, int64(count), attrs)
		return nil
	}, total, reserved, active); err != nil {
		return fmt.Errorf("register worker load callback: %w", err)
	}
	return nil
}
