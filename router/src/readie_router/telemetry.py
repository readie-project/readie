"""Build and shut down the router's process-owned OpenTelemetry providers."""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Annotated, Literal, Protocol
from uuid import uuid4

from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.metrics import Counter, Histogram, MeterProvider
from opentelemetry.sdk.metrics.export import AggregationTemporality, PeriodicExportingMetricReader
from opentelemetry.sdk.metrics.view import ExponentialBucketHistogramAggregation, View
from opentelemetry.sdk.resources import OTELResourceDetector, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ALWAYS_OFF
from pydantic import AliasChoices, Field, StringConstraints
from pydantic_settings import BaseSettings, SettingsConfigDict

REQUEST_DURATION = "readie.request.duration"


class _OtlpConfig(BaseSettings):
    model_config = SettingsConfigDict(case_sensitive=True, frozen=True)

    timeout_ms: float

    @property
    def timeout_seconds(self) -> float:
        """Convert standard OTLP milliseconds to the Python exporter's seconds."""
        return self.timeout_ms / 1000


class TracingConfig(_OtlpConfig):
    """OTLP/gRPC settings, loaded from the process environment when enabled."""

    protocol: Literal["grpc"] = Field(
        default="grpc",
        validation_alias=AliasChoices(
            "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL", "OTEL_EXPORTER_OTLP_PROTOCOL"
        ),
    )
    # Python's SDK defaults to HTTP; match the worker's TLS default.
    endpoint: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] = Field(
        default="https://localhost:4317",
        validation_alias=AliasChoices(
            "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "OTEL_EXPORTER_OTLP_ENDPOINT"
        ),
    )
    # The SDK eagerly parses the trace-specific value even with an explicit
    # timeout, so an empty value must fail validation rather than be ignored.
    timeout_ms: float = Field(
        default=10_000,
        gt=0,
        allow_inf_nan=False,
        validation_alias=AliasChoices(
            "OTEL_EXPORTER_OTLP_TRACES_TIMEOUT", "OTEL_EXPORTER_OTLP_TIMEOUT"
        ),
    )


class MetricsConfig(_OtlpConfig):
    """OTLP/gRPC settings for independent metrics export."""

    protocol: Literal["grpc"] = Field(
        default="grpc",
        validation_alias=AliasChoices(
            "OTEL_EXPORTER_OTLP_METRICS_PROTOCOL", "OTEL_EXPORTER_OTLP_PROTOCOL"
        ),
    )
    endpoint: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] = Field(
        default="https://localhost:4317",
        validation_alias=AliasChoices(
            "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", "OTEL_EXPORTER_OTLP_ENDPOINT"
        ),
    )
    timeout_ms: float = Field(
        default=10_000,
        gt=0,
        allow_inf_nan=False,
        validation_alias=AliasChoices(
            "OTEL_EXPORTER_OTLP_METRICS_TIMEOUT", "OTEL_EXPORTER_OTLP_TIMEOUT"
        ),
    )


def _export_enabled(variable: str) -> bool:
    if os.getenv("OTEL_SDK_DISABLED", "").strip().lower() == "true":
        return False
    exporter = os.getenv(variable, "").strip().lower() or "otlp"
    if exporter not in {"otlp", "none"}:
        raise ValueError(f'{variable} must be either "otlp" or "none"')
    return exporter == "otlp"


def get_tracing_config() -> TracingConfig | None:
    """Resolve tracing options from the same process environment as the SDK."""
    return TracingConfig() if _export_enabled("OTEL_TRACES_EXPORTER") else None


def get_metrics_config() -> MetricsConfig | None:
    """Resolve metrics options independently of tracing."""
    return MetricsConfig() if _export_enabled("OTEL_METRICS_EXPORTER") else None


def create_resource() -> Resource:
    """Share one service and instance identity across both process providers."""
    service_name = OTELResourceDetector().detect().attributes.get("service.name")
    resource = Resource.create({"service.name": service_name or "readie-router"})
    if not resource.attributes.get("service.instance.id"):
        resource = resource.merge(Resource({"service.instance.id": str(uuid4())}))
    return resource


def create_tracer_provider(
    tracing_config: TracingConfig | None, resource: Resource | None = None
) -> TracerProvider:
    """Build a provider without setting it globally; ``None`` disables tracing."""
    if tracing_config is None:
        return TracerProvider(resource=resource, sampler=ALWAYS_OFF, shutdown_on_exit=False)
    provider = TracerProvider(resource=resource, shutdown_on_exit=False)
    exporter = None
    try:
        exporter = OTLPSpanExporter(
            endpoint=tracing_config.endpoint, timeout=tracing_config.timeout_seconds
        )
        provider.add_span_processor(BatchSpanProcessor(exporter))
    except Exception:
        if exporter is None:
            shutdown_providers(provider)
        else:
            shutdown_providers(provider, exporter)
        raise
    return provider


def request_duration_view() -> View:
    """Aggregate the request duration as a native base-2 histogram."""
    return View(
        instrument_name=REQUEST_DURATION,
        aggregation=ExponentialBucketHistogramAggregation(max_scale=8),
    )


def create_meter_provider(
    metrics_config: MetricsConfig | None, resource: Resource
) -> MeterProvider | None:
    """Build a periodic cumulative provider, or skip setup when disabled."""
    if metrics_config is None:
        return None
    exporter = OTLPMetricExporter(
        endpoint=metrics_config.endpoint,
        timeout=metrics_config.timeout_seconds,
        preferred_temporality={
            Counter: AggregationTemporality.CUMULATIVE,
            Histogram: AggregationTemporality.CUMULATIVE,
        },
    )
    shutdown: _Shutdown = exporter
    try:
        reader = PeriodicExportingMetricReader(exporter)
        shutdown = reader
        return MeterProvider(
            resource=resource,
            metric_readers=[reader],
            views=[request_duration_view()],
            shutdown_on_exit=False,
        )
    except Exception:
        shutdown_providers(shutdown)
        raise


class _Shutdown(Protocol):
    def shutdown(self) -> None: ...


def shutdown_providers(*providers: _Shutdown, timeout: float = 5.0) -> None:
    """Let both SDKs flush on shutdown within one shared process budget."""
    deadline = time.monotonic() + timeout

    def shutdown(provider: _Shutdown) -> None:
        try:
            if isinstance(provider, MeterProvider):
                provider.shutdown(timeout_millis=max(0, deadline - time.monotonic()) * 1000)
            else:
                provider.shutdown()
        except Exception:
            logging.getLogger(__name__).exception("OpenTelemetry shutdown failed")

    threads = [
        threading.Thread(target=shutdown, args=(provider,), name="otel-shutdown", daemon=True)
        for provider in providers
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(max(0, deadline - time.monotonic()))
    if any(thread.is_alive() for thread in threads):
        logging.getLogger(__name__).warning("OpenTelemetry shutdown exceeded its budget")
