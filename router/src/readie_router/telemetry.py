"""Build and shut down the router's process-owned OpenTelemetry provider."""

from __future__ import annotations

import logging
import os
import threading
from typing import Annotated, Literal

from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ALWAYS_OFF
from pydantic import AliasChoices, Field, StringConstraints
from pydantic_settings import BaseSettings, SettingsConfigDict


class TracingConfig(BaseSettings):
    """OTLP/gRPC settings, loaded from the process environment when enabled."""

    model_config = SettingsConfigDict(case_sensitive=True, frozen=True)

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

    @property
    def timeout_seconds(self) -> float:
        """Convert standard OTLP milliseconds to the Python exporter's seconds."""
        return self.timeout_ms / 1000


def get_tracing_config() -> TracingConfig | None:
    """Resolve tracing options from the same process environment as the SDK."""
    if os.getenv("OTEL_SDK_DISABLED", "").strip().lower() == "true":
        return None

    traces_exporter = os.getenv("OTEL_TRACES_EXPORTER", "").strip().lower() or "otlp"
    if traces_exporter == "none":
        return None
    if traces_exporter != "otlp":
        raise ValueError(
            "Environment variable OTEL_TRACES_EXPORTER has invalid value "
            f'{traces_exporter}. Must be either "otlp" or "none"'
        )

    return TracingConfig()


def create_tracer_provider(tracing_config: TracingConfig | None) -> TracerProvider:
    """Build a provider without setting it globally; ``None`` disables tracing."""
    if tracing_config is None:
        return TracerProvider(sampler=ALWAYS_OFF, shutdown_on_exit=False)
    exporter = OTLPSpanExporter(
        endpoint=tracing_config.endpoint, timeout=tracing_config.timeout_seconds
    )
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(BatchSpanProcessor(exporter))
    return provider


def shutdown_tracer(provider: TracerProvider, timeout: float = 5.0) -> None:
    """Try to send all buffered messages, then shut down `TracerProvider`."""

    def shutdown() -> None:
        try:
            provider.shutdown()
        except Exception:
            logging.getLogger(__name__).exception("OpenTelemetry shutdown failed")

    thread = threading.Thread(target=shutdown, name="otel-shutdown", daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        logging.getLogger(__name__).warning("OpenTelemetry shutdown exceeded its budget")
