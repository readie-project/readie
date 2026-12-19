"""Mapping domain errors onto gRPC status codes.

One function, at the transport boundary, so the scheduling layer never imports
gRPC and every handler reports the same code for the same condition.
"""

from __future__ import annotations

import asyncio

import grpc

from readie_router.errors import (
    CheckpointConflictError,
    InvalidPackageError,
    InvalidRequestError,
    NoCapacityError,
    NoWorkersForFlavorError,
    NoWorkersRegisteredError,
    OptimizedExecutionConflictError,
    SessionBusyError,
    SessionExpiredError,
    UnknownCheckpointError,
    WorkerUnavailableError,
)

#: Codes that mean "try again", as opposed to "this request is wrong".
_MAPPING: tuple[tuple[type[BaseException], grpc.StatusCode, str], ...] = (
    # Matched first-wins by isinstance, so the specific subclass precedes its base.
    # INVALID_ARGUMENT and not NOT_FOUND: the client reads NOT_FOUND as an expired session.
    (UnknownCheckpointError, grpc.StatusCode.INVALID_ARGUMENT, "unknown checkpoint"),
    (InvalidRequestError, grpc.StatusCode.INVALID_ARGUMENT, "invalid execution request"),
    (NoWorkersRegisteredError, grpc.StatusCode.UNAVAILABLE, "no workers are available"),
    (NoCapacityError, grpc.StatusCode.RESOURCE_EXHAUSTED, "no worker can accept this request"),
    (SessionBusyError, grpc.StatusCode.RESOURCE_EXHAUSTED, "the session is busy"),
    (
        OptimizedExecutionConflictError,
        grpc.StatusCode.FAILED_PRECONDITION,
        "the session is already running optimized execution",
    ),
    (
        CheckpointConflictError,
        grpc.StatusCode.FAILED_PRECONDITION,
        "the session is not running on the requested checkpoint",
    ),
    # Distinct from a session_id that has simply never been seen, which is
    # not an error at all - only a *known*, expired one lands here.
    (SessionExpiredError, grpc.StatusCode.NOT_FOUND, "the session has expired"),
    (WorkerUnavailableError, grpc.StatusCode.UNAVAILABLE, "the assigned worker is unreachable"),
    (TimeoutError, grpc.StatusCode.DEADLINE_EXCEEDED, "the execution timed out"),
)


def to_status(exc: BaseException) -> tuple[grpc.StatusCode, str]:
    """Return the code and client-facing message for an error.

    Messages stay generic on purpose. The specifics belong in the log line
    keyed by ``request_id``, not on a wire the router does not control - a
    client has no use for a worker's internal address, and leaking it invites
    it to be depended upon.
    """
    if isinstance(exc, grpc.aio.AioRpcError):
        # A failure from the worker keeps its own code: a worker reporting
        # RESOURCE_EXHAUSTED means something different from the router being
        # unable to place the request at all.
        return exc.code(), "the worker could not complete the execution"

    for exc_type, code, message in _MAPPING:
        if isinstance(exc, exc_type):
            return code, message

    return grpc.StatusCode.INTERNAL, "internal router error"


_WORKER_REASON_KEY = "readie-failure-reason"
_WORKER_REASONS = frozenset(
    {"invalid_config", "no_capacity", "timeout", "worker_unavailable", "provisioning_failed"}
)


_LOCAL_OUTCOMES = (
    (InvalidPackageError, "invalid", "invalid_package"),
    (SessionExpiredError, "invalid", "session_expired"),
    (SessionBusyError, "invalid", "session_busy"),
    (InvalidRequestError, "invalid", "invalid_config"),
    (CheckpointConflictError, "invalid", "invalid_config"),
    (OptimizedExecutionConflictError, "invalid", "invalid_config"),
    (NoWorkersForFlavorError, "error", "no_workers"),
    (NoWorkersRegisteredError, "error", "no_workers"),
    (NoCapacityError, "error", "no_capacity"),
    (TimeoutError, "error", "timeout"),
    (WorkerUnavailableError, "error", "worker_unavailable"),
)


def request_outcome(
    exc: BaseException, context: grpc.aio.ServicerContext
) -> tuple[str, str | None]:
    """Classify the originating failure, not the status returned to the caller."""
    if isinstance(exc, grpc.aio.AioRpcError):
        return _worker_outcome(exc, context)
    if isinstance(exc, asyncio.CancelledError):
        return _cancellation(context, from_worker=False)
    for error_type, outcome, reason in _LOCAL_OUTCOMES:
        if isinstance(exc, error_type):
            return outcome, reason
    return "error", "internal"


def _worker_outcome(
    exc: grpc.aio.AioRpcError, context: grpc.aio.ServicerContext
) -> tuple[str, str | None]:
    # AioRpcError comes from an outbound client RPC, not the inbound
    # server context. Never read this key from invocation metadata.
    for key, reason in exc.trailing_metadata() or ():
        if key == _WORKER_REASON_KEY and reason in _WORKER_REASONS:
            return ("invalid" if reason == "invalid_config" else "error"), reason
    code = exc.code()
    if code is grpc.StatusCode.CANCELLED:
        return _cancellation(context, from_worker=True)
    return "error", {
        grpc.StatusCode.RESOURCE_EXHAUSTED: "no_capacity",
        grpc.StatusCode.FAILED_PRECONDITION: "provisioning_failed",
        grpc.StatusCode.DEADLINE_EXCEEDED: "timeout",
        grpc.StatusCode.UNAVAILABLE: "worker_unavailable",
    }.get(code, "internal")


def _cancellation(
    context: grpc.aio.ServicerContext, *, from_worker: bool
) -> tuple[str, str | None]:
    remaining = context.time_remaining()
    if remaining is not None and remaining <= 0:
        return "error", "timeout"
    if from_worker and not context.cancelled():
        return "error", "worker_unavailable"
    return "cancelled", None
