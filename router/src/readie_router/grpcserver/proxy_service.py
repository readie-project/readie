"""The client-facing bridge.

Relays one client stream to one worker stream and back. Everything that makes
this correct is about lifetimes: the placement must be released exactly once,
the worker call must be cancelled if the client disappears, and the session's
turn must be given back even when the handler is torn down abruptly.

Written as a coroutine using ``context.write`` rather than as an async
generator. A generator being closed raises ``GeneratorExit`` at the yield
point, which makes awaiting during cleanup fraught; a coroutine can hold a
``TaskGroup`` and can await in ``finally``.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import cast

import grpc
import structlog
from opentelemetry import metrics, trace
from opentelemetry.context import Context
from opentelemetry.util.types import AttributeValue

from readie_router import instrument
from readie_router.client_reports import METADATA_KEY, ClientReports, ReportError
from readie_router.errors import InvalidRequestError, RouterError
from readie_router.grpcserver.session_gate import SessionGate
from readie_router.grpcserver.status import request_outcome, to_status
from readie_router.instrument import (
    KEY_CHECKPOINT_ID,
    KEY_CONTAINER_ID,
    KEY_ERROR,
    KEY_REQUEST_ID,
    KEY_SESSION_ID,
    KEY_WORKER_ID,
)
from readie_router.proto import execution_pb2, proxy_pb2, proxy_pb2_grpc, resources_pb2
from readie_router.scheduling.models import (
    RESOURCE_GPU_MEMORY,
    RESOURCE_MEMORY,
    Budget,
    Demand,
    Outcome,
    Placement,
)
from readie_router.scheduling.packages import normalize_packages
from readie_router.scheduling.scheduler import ProvisionRequest, Scheduler
from readie_router.telemetry import REQUEST_DURATION
from readie_router.workers.ports import ExecutionClient, ExecutionStream


@dataclass(slots=True)
class _Relay:
    """Mutable per-request bookkeeping shared by the two pumps."""

    bound: bool = False
    responses: int = 0
    payload_bytes: int = 0


@dataclass(slots=True)
class _Completion:
    """The originating outcome, retained even if abort itself is interrupted."""

    result: tuple[str, str | None] | None = None


class ProxyService(proxy_pb2_grpc.ProxyServiceServicer):
    """Accepts client executions and relays them to a worker."""

    def __init__(
        self,
        scheduler: Scheduler,
        executions: ExecutionClient,
        gate: SessionGate,
        *,
        execution_timeout: float,
        default_memory: int,
        reports: ClientReports,
        tracer: trace.Tracer | None = None,
        meter: metrics.Meter | None = None,
    ) -> None:
        self._log = instrument.get_logger("grpcserver.proxy")
        self._trace = tracer or trace.get_tracer("router.grpcserver.proxy")
        meter = meter if meter is not None else metrics.NoOpMeter("router.grpcserver.proxy")
        self._requests = meter.create_counter("readie.requests", unit="1")
        self._duration = meter.create_histogram(REQUEST_DURATION, unit="s")
        self._reports = reports
        self._scheduler = scheduler
        self._executions = executions
        self._gate = gate
        self._execution_timeout = execution_timeout
        self._default_memory = default_memory

    async def RequestExecution(  # noqa: N802 - the generated interface names it
        self,
        request_iterator: AsyncIterator[proxy_pb2.ClientExecutionRequest],
        context: grpc.aio.ServicerContext,
    ) -> None:
        """Run one execution on the client's behalf."""
        completion = _Completion()
        started = time.monotonic()
        with self._trace.start_as_current_span(
            "ProxyService/RequestExecution",
            context=Context(),  # public callers cannot choose trace identity or sampling
            kind=trace.SpanKind.SERVER,
            # `context.abort` raises after the failure has already been classified.
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            try:
                await self._execute_request(request_iterator, context, span, completion)
            except grpc.aio.AbortError:
                # `_execute_request` already classified the failure before aborting.
                raise
            except asyncio.CancelledError as exc:
                if completion.result is None:
                    completion.result = request_outcome(exc, context)
                    if completion.result[1] == "timeout":
                        _record_status(span, grpc.StatusCode.DEADLINE_EXCEEDED, "deadline expired")
                    else:
                        _record_status(span, grpc.StatusCode.CANCELLED, "the call was cancelled")
                raise
            except Exception as exc:
                if completion.result is None:
                    completion.result = request_outcome(exc, context)
                    # The server turns an escaping exception into UNKNOWN. Record only
                    # the class: the message can carry worker or payload details.
                    _record_status(span, grpc.StatusCode.UNKNOWN, "internal router error")
                    span.set_attribute(
                        "error.type", f"{type(exc).__module__}.{type(exc).__qualname__}"
                    )
                raise
            else:
                completion.result = ("success", None)
                _record_status(span, grpc.StatusCode.OK, "")
            finally:
                elapsed = time.monotonic() - started
                outcome, reason = completion.result or ("error", "internal")
                self._duration.record(elapsed, {"outcome": outcome})
                attrs: dict[str, AttributeValue] = {"outcome": outcome}
                if reason is not None:
                    attrs["reason"] = reason
                self._requests.add(1, attrs)

    async def _execute_request(
        self,
        request_iterator: AsyncIterator[proxy_pb2.ClientExecutionRequest],
        context: grpc.aio.ServicerContext,
        span: trace.Span,
        completion: _Completion,
    ) -> None:
        try:
            header = await self._read_header(request_iterator)
        except InvalidRequestError as exc:
            # grpc.aio also returns EOF when the peer disappears before the
            # header. Only a clean half-close can receive the rejection. If
            # sending it fails, classify the disconnect or expired deadline.
            code, message = to_status(exc)
            try:
                await context.abort(code, str(exc))
            except grpc.aio.AbortError:
                completion.result = request_outcome(exc, context)
                _record_status(span, code, message)
                raise
            except grpc.aio.InternalError as send_error:
                raise asyncio.CancelledError from send_error

        config = header.config
        span.set_attributes(
            {
                "request_id": header.request_id,
                "session_id": header.session_id,
                "config.imports": list(config.imports),
                "config.gpu": config.gpu,
                "config.disable_optimized_execution": config.disable_optimized_execution,
            }
        )
        if config.budgets:
            span.set_attributes(
                {
                    "config.budgets.kind": [budget.kind for budget in config.budgets],
                    "config.budgets.alloc": [budget.alloc for budget in config.budgets],
                    "config.budgets.max": [budget.max for budget in config.budgets],
                }
            )
        with (
            self._reports.grant_report_token(span, header) as client_report_token,
            structlog.contextvars.bound_contextvars(
                **{KEY_REQUEST_ID: header.request_id, KEY_SESSION_ID: header.session_id}
            ),
        ):
            if client_report_token:
                await context.send_initial_metadata(((METADATA_KEY, client_report_token),))
            try:
                # An empty session_id means "not part of any session" - there is
                # no affinity to read and no one else who could ever share this
                # key, so gating it would only make every such call queue behind
                # every other one on the same "" lock for nothing.
                if header.session_id:
                    # Serialise per session before placing: the placement decision
                    # reads the session's affinity, and a concurrent request must
                    # not observe it mid-flight.
                    async with self._gate.hold(header.session_id):
                        await self._run(header, request_iterator, context)
                else:
                    await self._run(header, request_iterator, context)
            except (BaseExceptionGroup, RouterError, grpc.aio.AioRpcError) as exc:
                # Use the same originating failure for the wire status and metrics.
                # The relay's TaskGroup can include cancellation of the sibling pump.
                if isinstance(exc, BaseExceptionGroup):
                    failure = _representative(exc)
                    event = "execution failed"
                else:
                    failure = exc
                    event = "execution rejected"
                completion.result = request_outcome(failure, context)
                code, message = to_status(failure)

                self._log.warning(event, **{KEY_ERROR: str(failure)}, code=code.name)
                _record_status(span, code, message, reason=completion.result[1])
                await context.abort(code, message)

    async def SubmitClientReport(  # noqa: N802 - generated interface
        self,
        request: proxy_pb2.SubmitClientReportRequest,
        context: grpc.aio.ServicerContext,
    ) -> proxy_pb2.SubmitClientReportResponse:
        """Accept a bounded client assertion, independently of execution."""
        try:
            self._reports.submit(request)
        except ReportError as exc:
            await context.abort(exc.status, "client report rejected")
        return proxy_pb2.SubmitClientReportResponse()

    async def _read_header(
        self, request_iterator: AsyncIterator[proxy_pb2.ClientExecutionRequest]
    ) -> proxy_pb2.ClientExecutionRequest:
        """Consume and validate the first message.

        The previous implementation returned an empty, successful stream when
        the first message was not a config header, so a client that got the
        protocol wrong saw an empty result rather than an error.
        """
        try:
            header: proxy_pb2.ClientExecutionRequest = await anext(aiter(request_iterator))
        except StopAsyncIteration as exc:
            msg = "the request stream closed before sending anything"
            raise InvalidRequestError(msg) from exc

        if header.WhichOneof("data") != "config":
            msg = "the first message must carry the execution config"
            raise InvalidRequestError(msg)
        if not header.request_id:
            msg = "request_id is required"
            raise InvalidRequestError(msg)
        return header

    async def _run(
        self,
        header: proxy_pb2.ClientExecutionRequest,
        request_iterator: AsyncIterator[proxy_pb2.ClientExecutionRequest],
        context: grpc.aio.ServicerContext,
    ) -> None:
        """Place the request, then relay it."""
        placement = self._scheduler.provision(
            ProvisionRequest(
                request_id=header.request_id,
                session_id=header.session_id,
                demand=self._to_demand(header.config),
            )
        )

        placement_attrs: dict[str, int | str | bool] = {
            KEY_WORKER_ID: placement.worker_id,
            KEY_CHECKPOINT_ID: placement.checkpoint_id,
            KEY_CONTAINER_ID: placement.container_id,
            "warm": placement.warm,
        }
        span = trace.get_current_span()
        span.add_event("execution placed", placement_attrs)
        with structlog.contextvars.bound_contextvars(**placement_attrs):
            self._log.info("execution placed")
            if placement.ignored_packages:
                self._log.info(
                    "packages already in the base image were not installed",
                    request_id=placement.request_id,
                    ignored_packages=list(placement.ignored_packages),
                    installed_versions=dict(placement.ignored_versions),
                )

            outcome = Outcome.FAILURE  # zero value: fail safe, as the worker does
            relay = _Relay()
            try:
                await self._relay(
                    placement,
                    request_iterator=request_iterator,
                    context=context,
                    relay=relay,
                )
                outcome = Outcome.SUCCESS
            finally:
                # Synchronous, so it cannot deadlock or be skipped on teardown.
                self._scheduler.release(placement.request_id, outcome)

                execution_attrs: dict[str, int | str] = {
                    "outcome": outcome.name.lower(),
                    "responses": relay.responses,
                    "payload_bytes": relay.payload_bytes,
                }
                span.add_event("execution finished", execution_attrs)
                self._log.info("execution finished", **execution_attrs)

    async def _relay(
        self,
        placement: Placement,
        *,
        request_iterator: AsyncIterator[proxy_pb2.ClientExecutionRequest],
        context: grpc.aio.ServicerContext,
        relay: _Relay,
    ) -> None:
        """Pump the client stream to the worker and the worker's back."""
        stream = self._executions.open(placement.worker_uri, timeout=self._execution_timeout)
        try:
            for spec in placement.ignored_packages:
                # The client asked for something the base image already has, and
                # it will not be installed. Say so, since a different pinned
                # version is otherwise silently not the one that runs.
                #
                # success=True is load-bearing: the client treats any message
                # with success=False as a failed execution, and the default for
                # a bool is False, so leaving it unset made this note fail the call.
                installed = placement.ignored_versions.get(spec)
                suffix = f" (version {installed})" if installed else ""
                await context.write(
                    proxy_pb2.ClientExecutionResponse(
                        request_id=placement.request_id,
                        session_id=placement.session_id,
                        success=True,
                        worker_id=placement.worker_id,
                        logs=f"ignored {spec}: already provided by the base image{suffix}\n",
                    )
                )
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(self._pump_requests(placement, request_iterator, stream))
                tasks.create_task(
                    self._pump_responses(placement, stream, context=context, relay=relay)
                )
        finally:
            # Cancel is synchronous. If the client vanished mid-stream the
            # worker call would otherwise run to completion unobserved.
            stream.cancel()

    async def _pump_requests(
        self,
        placement: Placement,
        request_iterator: AsyncIterator[proxy_pb2.ClientExecutionRequest],
        stream: ExecutionStream,
    ) -> None:
        """Forward the client's payload chunks to the worker.

        The first message the worker sees carries the placement and the resource
        budgets. The worker reads its provisioning fields off the first message
        only and treats the rest as payload, and it tolerates an empty first
        chunk, so sending an explicit header keeps the mapping from client
        messages to worker messages one-to-one.
        """
        await stream.write(_worker_header(placement))
        # A concurrent write can replace a trailers-only rejection with a
        # synthetic INTERNAL in grpc.aio, even for the response reader. Let
        # acquisition finish first. The reader owns terminal status and trailers.
        if placement.provision_header:
            headers = await stream.initial_metadata()
            if ("readie-provisioned", "1") not in tuple(headers):
                return
        else:
            # Legacy workers may wait for the body before sending headers.
            # Allow prompt rejections, but never wait for them indefinitely.
            try:
                async with asyncio.timeout(min(0.05, self._execution_timeout / 10)):
                    await stream.initial_metadata()
            except TimeoutError:
                pass

        async for message in request_iterator:
            if stream.done():
                return
            if message.WhichOneof("data") != "payload":
                # A second config mid-stream is not part of the protocol. Skip
                # it rather than forwarding an empty payload frame, which is what
                # the previous implementation did.
                continue
            await stream.write(_worker_chunk(placement, message.payload))

        await stream.done_writing()

    async def _pump_responses(
        self,
        placement: Placement,
        stream: ExecutionStream,
        *,
        context: grpc.aio.ServicerContext,
        relay: _Relay,
    ) -> None:
        """Forward the worker's output to the client."""
        async for response in stream:
            if not relay.bound:
                relay.bound = True
                # The worker tells us which container it actually used, which
                # for a cold start is the first time anyone knows.
                self._scheduler.bind(
                    placement.request_id,
                    response.worker_id or placement.worker_id,
                    response.container_id,
                    response.checkpoint_id,
                )
                if response.container_id and response.container_id != placement.container_id:
                    self._log.debug(
                        "bound to container", **{KEY_CONTAINER_ID: response.container_id}
                    )

            relay.responses += 1
            kind = response.WhichOneof("data")
            if kind == "payload":
                relay.payload_bytes += len(response.payload)
            elif kind is None:
                # A provisioning-only frame carries no output; it has already
                # done its job above.
                continue

            await context.write(_client_response(placement, response))

    def _to_demand(self, config: proxy_pb2.ExecutionConfig) -> Demand:
        """Turn the client's config into a demand, applying per-kind defaults.

        A memory budget the client omits or leaves at 0 gets the cluster
        default; other kinds are forwarded as sent. Import hints are deduped and
        sorted for a stable worker-facing order. Packages are validated and
        deduped here, so an invalid requirement is rejected before placement.
        """
        budgets: list[Budget] = []
        has_memory = False
        for wire in config.budgets:
            alloc = wire.alloc
            if wire.kind == RESOURCE_MEMORY:
                has_memory = True
                if alloc <= 0:
                    alloc = self._default_memory
            budgets.append(Budget(kind=wire.kind, alloc=alloc, max=wire.max))
        if not has_memory:
            budgets.append(Budget(kind=RESOURCE_MEMORY, alloc=self._default_memory, max=0))

        if config.checkpoint_id and config.disable_optimized_execution:
            msg = "checkpoint_id cannot be combined with disable_optimized_execution"
            raise InvalidRequestError(msg)

        imports = tuple(sorted({name for name in config.imports if name}))
        # A request is GPU if it says so or if it carries any GPU-memory budget.
        gpu = config.gpu or any(b.kind == RESOURCE_GPU_MEMORY for b in budgets)
        return Demand(
            budgets=tuple(budgets),
            resources=imports,
            flavor="gpu" if gpu else "cpu",
            disable_optimized_execution=config.disable_optimized_execution,
            packages=normalize_packages(config.packages),
            checkpoint_id=config.checkpoint_id,
        )


def _representative(group: BaseExceptionGroup) -> BaseException:
    """Pick the most informative leaf of a (possibly nested) exception group.

    A worker failure and the cancellation it causes in the sibling pump arrive
    together; the worker failure is the one worth reporting, so cancellations
    are considered last.
    """
    leaves: list[BaseException] = []

    def walk(exc: BaseException) -> None:
        if isinstance(exc, BaseExceptionGroup):
            for nested in exc.exceptions:
                walk(nested)
        else:
            leaves.append(exc)

    walk(group)

    def priority(leaf: BaseException) -> int:
        if isinstance(leaf, grpc.aio.AioRpcError):
            return 2 if leaf.code() is grpc.StatusCode.CANCELLED else 0
        if isinstance(leaf, RouterError):
            return 0
        if isinstance(leaf, asyncio.CancelledError):
            return 3
        return 1

    return min(leaves, key=priority, default=group)


def _worker_budgets(placement: Placement) -> list[resources_pb2.ResourceBudget]:
    """The placement's budgets as wire messages, for the worker."""
    return [
        resources_pb2.ResourceBudget(
            # kind is a RESOURCE_* int; the proto enum agrees by value.
            kind=cast("resources_pb2.ResourceKind", b.kind),
            alloc=b.alloc,
            max=b.max,
        )
        for b in placement.budgets
    ]


def _worker_header(placement: Placement) -> execution_pb2.WorkerExecutionRequest:
    """Build the first message sent to the worker.

    ``resources`` (import hints), ``budgets`` and ``packages`` are populated
    here: the worker reads its provisioning fields off this first message,
    uses the imports for checkpoint selection and installs the packages before
    the payload runs.
    """
    return execution_pb2.WorkerExecutionRequest(
        request_id=placement.request_id,
        session_id=placement.session_id,
        worker_id=placement.worker_id,
        container_id=placement.container_id,
        checkpoint_id=placement.checkpoint_id,
        budgets=_worker_budgets(placement),
        resources=list(placement.resources),
        packages=list(placement.packages),
        payload=b"",
    )


def _worker_chunk(placement: Placement, payload: bytes) -> execution_pb2.WorkerExecutionRequest:
    """Build a payload message for the worker."""
    return execution_pb2.WorkerExecutionRequest(
        request_id=placement.request_id,
        session_id=placement.session_id,
        worker_id=placement.worker_id,
        container_id=placement.container_id,
        checkpoint_id=placement.checkpoint_id,
        budgets=_worker_budgets(placement),
        payload=payload,
    )


def _client_response(
    placement: Placement, response: execution_pb2.WorkerExecutionResponse
) -> proxy_pb2.ClientExecutionResponse:
    """Translate a worker response for the client.

    ``success`` is carried through. The previous implementation never set it,
    so every client response claimed failure regardless of what happened.

    Attribution is forwarded too: a client cannot choose a worker, but knowing
    which one ran a slow call is the difference between "the platform is slow"
    and "one worker is slow".
    """
    message = proxy_pb2.ClientExecutionResponse(
        request_id=response.request_id or placement.request_id,
        session_id=response.session_id or placement.session_id,
        success=response.success,
        worker_id=response.worker_id or placement.worker_id,
        container_id=response.container_id or placement.container_id,
    )
    kind = response.WhichOneof("data")
    if kind == "payload":
        message.payload = response.payload
    elif kind == "logs":
        message.logs = response.logs
    return message


# OpenTelemetry's gRPC conventions mark a server span as failed only for these
# codes. The others describe the caller's request (a bad argument, a busy
# session, an expired one), so the span status stays UNSET for them.
_SERVER_ERROR_CODES = frozenset(
    {
        grpc.StatusCode.UNKNOWN,
        grpc.StatusCode.DEADLINE_EXCEEDED,
        grpc.StatusCode.UNIMPLEMENTED,
        grpc.StatusCode.INTERNAL,
        grpc.StatusCode.UNAVAILABLE,
        grpc.StatusCode.DATA_LOSS,
    }
)


def _record_status(
    span: trace.Span, code: grpc.StatusCode, message: str, *, reason: str | None = None
) -> None:
    """Record the RPC's final status on its server span.

    ``message`` must be the classified, client-visible message, never an
    exception's text, which can carry worker or payload details.
    """
    span.set_attribute("rpc.grpc.status_code", code.value[0])
    if code is grpc.StatusCode.OK:
        return
    span.set_attribute("readie.status_message", message)
    if reason == "no_capacity":
        span.set_attribute("error.type", grpc.StatusCode.RESOURCE_EXHAUSTED.name)
        span.set_status(trace.StatusCode.ERROR, message)
    elif code in _SERVER_ERROR_CODES:
        span.set_attribute("error.type", code.name)
        span.set_status(trace.StatusCode.ERROR, message)
