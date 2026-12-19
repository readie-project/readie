from __future__ import annotations

import os
import threading
from collections.abc import AsyncIterator
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

import grpc
import pytest
from opentelemetry import trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import ExponentialHistogram, InMemoryMetricReader, Sum
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import ValidationError

from readie_router import telemetry
from readie_router.client_reports import ClientReports
from readie_router.errors import NoCapacityError
from readie_router.grpcserver.proxy_service import ProxyService
from readie_router.grpcserver.session_gate import SessionGate
from readie_router.proto import proxy_pb2
from readie_router.scheduling.scheduler import Scheduler
from tests.fakes.worker import FakeWorker


@pytest.fixture(autouse=True)
def clean_telemetry_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in os.environ:
        if name.startswith("OTEL_"):
            monkeypatch.delenv(name)


@pytest.mark.parametrize(
    "env",
    [
        {"OTEL_SDK_DISABLED": "true", "OTEL_TRACES_EXPORTER": "unsupported"},
        {"OTEL_TRACES_EXPORTER": "none"},
    ],
)
def test_disabled_tracing_skips_exporter_setup_even_with_a_sampled_parent(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_TIMEOUT", "")

    with patch.object(telemetry, "OTLPSpanExporter") as exporter:
        provider = telemetry.create_tracer_provider(telemetry.get_tracing_config())
        try:
            parent = trace.SpanContext(1, 2, True, trace.TraceFlags(trace.TraceFlags.SAMPLED))
            context = trace.set_span_in_context(trace.NonRecordingSpan(parent))
            with provider.get_tracer("test").start_as_current_span("call", context=context) as span:
                assert not span.is_recording()
            exporter.assert_not_called()
        finally:
            provider.shutdown()


def test_tracing_ignores_dotenv_and_requires_true_to_disable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        "OTEL_TRACES_EXPORTER=none\nOTEL_EXPORTER_OTLP_ENDPOINT=http://ignored:4317\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("otel_traces_exporter", "none")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "1")
    options = telemetry.get_tracing_config()
    assert options is not None
    assert options.endpoint == "https://localhost:4317"


def test_empty_trace_timeout_is_rejected_before_sdk_setup(monkeypatch: pytest.MonkeyPatch) -> None:
    # The Python SDK eagerly parses this variable even if passed an explicit timeout.
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TIMEOUT", "5000")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_TIMEOUT", "")
    with pytest.raises(ValidationError, match="OTEL_EXPORTER_OTLP_TRACES_TIMEOUT"):
        telemetry.get_tracing_config()


def test_provider_exports_on_shutdown_using_trace_specific_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://ignored:4317")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "https://collector:4317")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TIMEOUT", "9000")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_TIMEOUT", "250")
    exporter = InMemorySpanExporter()
    with patch.object(telemetry, "OTLPSpanExporter", return_value=exporter) as factory:
        provider = telemetry.create_tracer_provider(telemetry.get_tracing_config())
    try:
        factory.assert_called_once_with(endpoint="https://collector:4317", timeout=0.25)
        with provider.get_tracer("test").start_as_current_span("call"):
            pass
    finally:
        telemetry.shutdown_providers(provider)
    assert [span.name for span in exporter.get_finished_spans()] == ["call"]


def test_shutdown_stops_waiting_for_a_blocked_provider(caplog: pytest.LogCaptureFixture) -> None:
    release = threading.Event()
    provider = Mock(spec=TracerProvider, shutdown=release.wait)
    try:
        telemetry.shutdown_providers(provider, timeout=0.01)
        assert "shutdown exceeded" in caplog.text
    finally:
        release.set()


async def test_capacity_rejection_records_one_count_and_duration_with_tracing_off() -> None:
    traces = telemetry.create_tracer_provider(None)
    reader = InMemoryMetricReader()
    meters = MeterProvider(metric_readers=[reader], views=[telemetry.request_duration_view()])
    scheduler, reports = Mock(spec=Scheduler), Mock(spec=ClientReports)
    scheduler.provision.side_effect = NoCapacityError(candidates=1)
    reports.grant_report_token.return_value = nullcontext()
    proxy = ProxyService(
        scheduler,
        FakeWorker(),
        SessionGate(wait_timeout=1),
        execution_timeout=1,
        default_memory=1,
        reports=reports,
        tracer=traces.get_tracer("test"),
        meter=meters.get_meter("test"),
    )
    context = Mock(spec=grpc.aio.ServicerContext)
    context.abort.side_effect = grpc.aio.AbortError

    async def request() -> AsyncIterator[proxy_pb2.ClientExecutionRequest]:
        yield proxy_pb2.ClientExecutionRequest(
            request_id="test", config=proxy_pb2.ExecutionConfig()
        )

    try:
        with pytest.raises(grpc.aio.AbortError):
            await proxy.RequestExecution(request(), context)
        data = reader.get_metrics_data()
        assert data is not None
        [scope] = data.resource_metrics[0].scope_metrics
        by_name = {metric.name: metric.data for metric in scope.metrics}
        calls, duration = by_name["readie.requests"], by_name["readie.request.duration"]
        assert isinstance(calls, Sum)
        [count] = calls.data_points
        assert count.value == 1
        assert count.attributes == {"outcome": "error", "reason": "no_capacity"}
        assert isinstance(duration, ExponentialHistogram)
        [timing] = duration.data_points
        assert timing.count == 1
        assert timing.attributes == {"outcome": "error"}
    finally:
        telemetry.shutdown_providers(traces, meters)
