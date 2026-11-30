"""Transports: the only modules that speak gRPC.

Two of them, sync and async, over the same ``RequestEncoder`` and
``ResponseAssembler``. They are separate implementations rather than one async
core with a thread bridge because gRPC provides both APIs natively, and a
blocking call that secretly runs a private event loop on a background thread is
a debugging problem the moment anything goes wrong.

Both are ``Protocol``-shaped seams, so the tests substitute in-memory doubles
and the client under test is the real one.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from concurrent.futures import Future
from contextlib import suppress
from typing import TYPE_CHECKING, Protocol, runtime_checkable

import grpc

from readie import _status
from readie._channels import AsyncChannelCache, SyncChannelCache
from readie._proto import proxy_pb2, proxy_pb2_grpc
from readie._reports import get_report_token
from readie.protocol import CallRef, Outcome, RequestEncoder, ResponseAssembler

if TYPE_CHECKING:
    from collections.abc import Callable

    from readie.budget import Budget
    from readie.config import Settings


_SYNC_REPORT_METADATA_WAIT = 0.05
# Lookups that may be pending or running at once across every thread sharing a
# transport. A read that outlives its wait keeps its slot until it returns, so
# stuck reads cannot grow the thread count past this.
_SYNC_REPORT_METADATA_LOOKUPS = 8


class _SyncReportMetadata:
    """Read metadata off caller threads, with bounded concurrent lookups and no backlog."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._pending: deque[tuple[Callable[[], object], Future[object]]] = deque()
        self._workers: list[threading.Thread] = []
        self._busy = 0  # workers between taking a lookup and finishing it
        self._lookups = 0  # lookups pending or running
        self._closed = False

    def get(self, read: Callable[[], object]) -> object:
        # Sync gRPC completes headers, messages and status in separate batches.
        # Neither iteration (even at EOF) nor done() guarantees headers are ready.
        deadline = time.monotonic() + _SYNC_REPORT_METADATA_WAIT
        result: Future[object] = Future()
        with self._condition:
            if self._closed or self._lookups >= _SYNC_REPORT_METADATA_LOOKUPS:
                return None
            self._lookups += 1
            self._pending.append((read, result))
            # Every worker that is not busy takes a pending lookup before it
            # waits, so start one only when they cannot cover the backlog. That
            # keeps the workers at or below the lookup limit (busy + pending).
            if len(self._workers) - self._busy < len(self._pending):
                worker = threading.Thread(
                    target=self._run, name="readie-report-metadata", daemon=True
                )
                self._workers.append(worker)
                worker.start()
            else:
                self._condition.notify()
        try:
            metadata = result.result(timeout=max(0.0, deadline - time.monotonic()))
            return metadata if time.monotonic() <= deadline else None
        except TimeoutError:
            return None
        finally:
            # Do not start an abandoned lookup. A running read can finish, but
            # only the execution caller can register its result.
            result.cancel()

    def _run(self) -> None:
        while True:
            with self._condition:
                while not self._pending:
                    if self._closed:
                        return
                    self._condition.wait()
                read, result = self._pending.popleft()
                self._busy += 1
            # A separate frame drops the call and metadata references while idle.
            self._lookup(read, result)
            del read, result

    def _lookup(self, read: Callable[[], object], result: Future[object]) -> None:
        running = result.set_running_or_notify_cancel()
        metadata = None
        if running:
            with suppress(Exception):
                metadata = read()
        # Free the slot before waking the caller, whose next call may need it.
        with self._condition:
            self._busy -= 1
            self._lookups -= 1
        if running:
            result.set_result(metadata)

    def close(self) -> None:
        with self._condition:
            self._closed = True
            for _, result in self._pending:
                result.cancel()
            self._lookups -= len(self._pending)
            self._pending.clear()
            self._condition.notify_all()


def _register_report_token(
    ref: CallRef, on_report_token: Callable[[CallRef, str], None], metadata: object
) -> None:
    if (token := get_report_token(metadata)) is not None:
        on_report_token(ref, token)


async def _register_ready_aio_report_token(
    call: grpc.aio.StreamStreamCall,
    ref: CallRef,
    on_report_token: Callable[[CallRef, str], None],
) -> bool:
    # grpc.aio prepares initial metadata before yielding a frame, and fills
    # in empty metadata on termination if needed. Guard against a pending getter.
    try:
        async with asyncio.timeout(0):
            metadata = await call.initial_metadata()
    except Exception:
        return False
    with suppress(Exception):
        _register_report_token(ref, on_report_token, metadata)
    return True


def _auth_metadata(settings: Settings) -> list[tuple[str, str]] | None:
    """Bearer-token call metadata for a router that requires one, or ``None``.

    Sent as ordinary metadata, not gRPC call credentials, so it works over a
    plaintext channel too (gRPC forbids call credentials on an insecure channel).
    """
    if not settings.auth_token:
        return None
    return [("authorization", f"Bearer {settings.auth_token}")]


@runtime_checkable
class Transport(Protocol):
    """Executes a call and blocks until it finishes."""

    def execute(
        self,
        ref: CallRef,
        payload: bytes,
        imports: tuple[str, ...],
        budgets: tuple[Budget, ...],
        *,
        timeout: float | None,
        on_log: Callable[[str], None] | None,
        gpu: bool = False,
        disable_optimized_execution: bool = False,
        packages: tuple[str, ...] = (),
        checkpoint_id: str = "",
    ) -> Outcome:
        """Run one call to completion."""
        ...

    def close(self) -> None:
        """Release the underlying connection."""
        ...


@runtime_checkable
class AsyncTransport(Protocol):
    """Executes a call on an event loop."""

    async def execute(
        self,
        ref: CallRef,
        payload: bytes,
        imports: tuple[str, ...],
        budgets: tuple[Budget, ...],
        *,
        timeout: float | None,  # noqa: ASYNC109 - the deadline is the gRPC call's, not a wrapper's
        on_log: Callable[[str], None] | None,
        gpu: bool = False,
        disable_optimized_execution: bool = False,
        packages: tuple[str, ...] = (),
        checkpoint_id: str = "",
    ) -> Outcome:
        """Run one call to completion."""
        ...

    async def aclose(self) -> None:
        """Release the underlying connection."""
        ...


class GrpcTransport:
    """Blocking transport over ``grpc.Channel``."""

    def __init__(
        self,
        settings: Settings,
        *,
        on_report_token: Callable[[CallRef, str], None] | None = None,
    ) -> None:
        self._settings = settings
        self._on_report_token = on_report_token
        self._channels = SyncChannelCache(settings)
        self._report_metadata = _SyncReportMetadata()
        self._encoder = RequestEncoder(chunk_size=settings.chunk_size)
        self._metadata = _auth_metadata(settings)

    def execute(
        self,
        ref: CallRef,
        payload: bytes,
        imports: tuple[str, ...],
        budgets: tuple[Budget, ...],
        *,
        timeout: float | None,
        on_log: Callable[[str], None] | None,
        gpu: bool = False,
        disable_optimized_execution: bool = False,
        packages: tuple[str, ...] = (),
        checkpoint_id: str = "",
    ) -> Outcome:
        """Stream the call to the router and assemble the response."""
        stub = proxy_pb2_grpc.ProxyServiceStub(self._channels.get())
        assembler = ResponseAssembler(on_log=on_log)
        on_report_token = self._on_report_token if self._settings.client_reports else None
        requests = self._encoder.encode(
            ref,
            payload,
            imports,
            budgets,
            gpu=gpu,
            disable_optimized_execution=disable_optimized_execution,
            packages=packages,
            checkpoint_id=checkpoint_id,
            client_reports=on_report_token is not None,
        )

        call = stub.RequestExecution(requests, timeout=timeout, metadata=self._metadata)
        rpc_error: grpc.RpcError | None = None
        try:
            responses = iter(call)
            while True:
                try:
                    response = next(responses)
                except StopIteration:
                    break
                except grpc.RpcError as exc:
                    rpc_error = exc
                    break
                assembler.accept(response)
        except BaseException:
            # Ctrl-C, or a log callback that raised. Tell the router rather than
            # leaving it holding a lease until the TTL sweeps it.
            call.cancel()
            raise

        if on_report_token is not None:
            with suppress(Exception):
                metadata = self._report_metadata.get(call.initial_metadata)
                _register_report_token(ref, on_report_token, metadata)
        if rpc_error is not None:
            raise _status.translate(rpc_error, target=self._settings.router_uri) from rpc_error

        return Outcome(
            payload=assembler.result(),
            logs=assembler.logs,
            attribution=assembler.attribution,
        )

    def close(self) -> None:
        """Close the channel and release any pending metadata read."""
        self._report_metadata.close()
        self._channels.close()


class AsyncGrpcTransport:
    """Transport over ``grpc.aio.Channel``."""

    def __init__(
        self,
        settings: Settings,
        *,
        on_report_token: Callable[[CallRef, str], None] | None = None,
    ) -> None:
        self._settings = settings
        self._on_report_token = on_report_token
        self._channels = AsyncChannelCache(settings)
        self._encoder = RequestEncoder(chunk_size=settings.chunk_size)
        self._metadata = _auth_metadata(settings)

    async def execute(
        self,
        ref: CallRef,
        payload: bytes,
        imports: tuple[str, ...],
        budgets: tuple[Budget, ...],
        *,
        timeout: float | None,  # noqa: ASYNC109 - the deadline is the gRPC call's, not a wrapper's
        on_log: Callable[[str], None] | None,
        gpu: bool = False,
        disable_optimized_execution: bool = False,
        packages: tuple[str, ...] = (),
        checkpoint_id: str = "",
    ) -> Outcome:
        """Stream the call to the router and assemble the response."""
        stub = proxy_pb2_grpc.ProxyServiceStub(self._channels.get())
        assembler = ResponseAssembler(on_log=on_log)
        on_report_token = self._on_report_token if self._settings.client_reports else None

        # The request iterator is synchronous and grpc.aio accepts that: chunking
        # an in-memory buffer never blocks, so an async generator would add a
        # scheduling hop per megabyte and buy nothing.
        requests = self._encoder.encode(
            ref,
            payload,
            imports,
            budgets,
            gpu=gpu,
            disable_optimized_execution=disable_optimized_execution,
            packages=packages,
            checkpoint_id=checkpoint_id,
            client_reports=on_report_token is not None,
        )

        call = stub.RequestExecution(requests, timeout=timeout, metadata=self._metadata)
        rpc_error: grpc.aio.AioRpcError | None = None
        first_response = True
        try:
            responses = aiter(call)
            while True:
                try:
                    response = await anext(responses)
                except StopAsyncIteration:
                    break
                except grpc.aio.AioRpcError as exc:
                    rpc_error = exc
                    break
                assembler.accept(response)
                if first_response and on_report_token is not None:
                    first_response = False
                    if await _register_ready_aio_report_token(call, ref, on_report_token):
                        on_report_token = None
        except BaseException:
            # Includes CancelledError: the caller's task was cancelled, and the
            # router must learn that now rather than when its lease expires.
            call.cancel()
            raise

        if on_report_token is not None:
            if rpc_error is None:
                await _register_ready_aio_report_token(call, ref, on_report_token)
            else:
                with suppress(Exception):
                    _register_report_token(ref, on_report_token, rpc_error.initial_metadata())
        if rpc_error is not None:
            raise _status.translate(rpc_error, target=self._settings.router_uri) from rpc_error

        return Outcome(
            payload=assembler.result(),
            logs=assembler.logs,
            attribution=assembler.attribution,
        )

    async def aclose(self) -> None:
        """Close the running loop's channel."""
        await self._channels.close()


def response(
    *,
    request_id: str = "",
    session_id: str = "",
    success: bool = True,
    payload: bytes | None = None,
    logs: str | None = None,
) -> proxy_pb2.ClientExecutionResponse:
    """Build a response message. Exported for tests and fake routers."""
    message = proxy_pb2.ClientExecutionResponse(
        request_id=request_id, session_id=session_id, success=success
    )
    if payload is not None:
        message.payload = payload
    elif logs is not None:
        message.logs = logs
    return message
