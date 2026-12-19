"""Execution span attributes and status over a real client-to-router gRPC call."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass

import grpc
import pytest
import pytest_asyncio
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from readie_router.app import App, Deps
from readie_router.clock import FakeClock
from readie_router.config import Settings
from readie_router.proto import proxy_pb2, proxy_pb2_grpc, registry_pb2, registry_pb2_grpc
from readie_router.proto import resources_pb2 as resources
from tests.fakes.worker import FakeWorker
from tests.integration.conftest import Harness
from tests.integration.test_proxy_service import chunk, execute, header


@dataclass(slots=True)
class TracedRouter:
    harness: Harness
    exporter: InMemorySpanExporter

    def execution_span(self) -> ReadableSpan:
        [span] = [
            span
            for span in self.exporter.get_finished_spans()
            if span.name == "ProxyService/RequestExecution"
        ]
        return span


@pytest_asyncio.fixture
async def traced_router(
    settings: Settings, worker: FakeWorker, clock: FakeClock
) -> AsyncIterator[TracedRouter]:
    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    try:
        async with (
            App(
                settings, Deps(clock=clock, executions=worker, tracer=provider.get_tracer("test"))
            ) as app,
            grpc.aio.insecure_channel(f"127.0.0.1:{app.port}") as channel,
        ):
            harness = Harness(
                app=app,
                worker=worker,
                clock=clock,
                proxy=proxy_pb2_grpc.ProxyServiceStub(channel),
                registry=registry_pb2_grpc.RegistryServiceStub(channel),
            )
            await harness.registry.PostWorkerStatus(
                registry_pb2.WorkerStatus(
                    worker_id="worker-1",
                    worker_uri="worker-1:50052",
                    status=registry_pb2.STATUS_READY,
                    flavor="gpu",
                ),
                metadata=(("readie-provision-header", "1"),),
            )
            yield TracedRouter(harness, exporter)
    finally:
        provider.shutdown()


async def test_budgets_export_as_parallel_lists_and_success_leaves_status_unset(
    traced_router: TracedRouter,
) -> None:
    # Pins a past bug: a nested budget attribute was dropped on every request.
    config = proxy_pb2.ExecutionConfig(
        budgets=[
            resources.ResourceBudget(kind=resources.RESOURCE_KIND_GPU_MEMORY, alloc=7, max=13),
            resources.ResourceBudget(kind=resources.RESOURCE_KIND_MEMORY, alloc=0, max=19),
        ],
        gpu=True,
    )
    await execute(
        traced_router.harness, proxy_pb2.ClientExecutionRequest(request_id="request", config=config)
    )

    span = traced_router.execution_span()
    assert span.attributes is not None
    assert span.attributes["config.budgets.kind"] == (2, 1)
    assert span.attributes["config.budgets.alloc"] == (7, 0)
    assert span.attributes["config.budgets.max"] == (13, 19)
    assert span.status.status_code is StatusCode.UNSET
    assert span.attributes["rpc.grpc.status_code"] == grpc.StatusCode.OK.value[0]


@pytest.mark.parametrize(
    ("worker_code", "reason", "span_status"),
    [
        (grpc.StatusCode.RESOURCE_EXHAUSTED, None, StatusCode.ERROR),
        (grpc.StatusCode.RESOURCE_EXHAUSTED, "provisioning_failed", StatusCode.UNSET),
        (grpc.StatusCode.UNAVAILABLE, None, StatusCode.ERROR),
    ],
)
async def test_failed_call_records_its_classified_code_on_the_span(
    traced_router: TracedRouter,
    worker_code: grpc.StatusCode,
    reason: str | None,
    span_status: StatusCode,
) -> None:
    trailer = grpc.aio.Metadata()
    if reason is not None:
        trailer.add("readie-failure-reason", reason)
    traced_router.harness.worker.error = grpc.aio.AioRpcError(
        code=worker_code,
        initial_metadata=grpc.aio.Metadata(),
        trailing_metadata=trailer,
        details="private worker failure details",
    )
    with pytest.raises(grpc.aio.AioRpcError) as caught:
        await execute(traced_router.harness, header(), chunk(b"body"))

    # A write racing the rejection can erase the worker's status and trailers.
    assert not traced_router.harness.worker.calls[0].payload
    span = traced_router.execution_span()
    assert span.attributes is not None
    assert span.attributes["rpc.grpc.status_code"] == worker_code.value[0]
    assert span.status.status_code is span_status
    # Pins a past bug: the SDK replaced the classified status with a generic one.
    if span_status is StatusCode.ERROR:
        assert span.attributes["error.type"] == worker_code.name
        assert span.status.description == caught.value.details()
