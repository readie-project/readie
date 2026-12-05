"""Bounded, process-local capabilities for untrusted client timing reports."""

from __future__ import annotations

import hashlib
import secrets
import time
import uuid
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass

import grpc
from opentelemetry import trace

from readie_router.clock import Clock
from readie_router.proto import proxy_pb2

METADATA_KEY = "readie-client-report-token"
MAX_REPORT_BYTES = 1024
TOKEN_LENGTH = 43
MAX_CORRELATION_LENGTH = 256
MAX_TIMESTAMP = (1 << 63) - 1
_NS_PER_SECOND = 1_000_000_000


class ReportError(Exception):
    """A rejected report, classified without retaining its payload."""

    def __init__(self, status: grpc.StatusCode) -> None:
        super().__init__(status.name)
        self.status = status


@dataclass(slots=True)
class _Grant:
    parent: trace.SpanContext
    execution_id: str
    request_id: str
    session_id: str
    issued_wall_ns: int
    issued_monotonic: float
    expires: float
    submission: bytes | None = None


class ClientReports:
    """Issues capabilities and exports at most one child per logical report.

    All methods run without awaiting on the router event loop. Acknowledgement
    means handed to the tracer, not durably delivered to the backend.
    """

    def __init__(
        self,
        clock: Clock,
        tracer: trace.Tracer,
        *,
        ttl: float,
        active_ttl: float,
        capacity: int,
        max_duration: float,
        start_window: float,
        clock_skew: float,
        wall_ns: Callable[[], int] = time.time_ns,
    ) -> None:
        self._clock = clock
        self._wall_ns = wall_ns
        self._tracer = tracer
        self._ttl = ttl
        self._active_ttl = active_ttl
        self._capacity = capacity
        self._max_duration_ns = int(max_duration * _NS_PER_SECOND)
        # How long before the router reads the header a client may have started
        # timing (serializing, connecting), and how far its wall clock may be off.
        self._start_window_ns = int(start_window * _NS_PER_SECOND)
        self._clock_skew_ns = int(clock_skew * _NS_PER_SECOND)
        self._grants: dict[bytes, _Grant] = {}

    @contextmanager
    def grant_report_token(
        self, span: trace.Span, header: proxy_pb2.ClientExecutionRequest
    ) -> Generator[str]:
        """Generate a client report token, associating it with the current parent span.

        After the router receives the request, the client has `self._active_ttl`
        seconds before the token expires. After the router sends its response,
        the client has `self._ttl` seconds before the token expires.
        """
        token = ""
        if header.config.client_reports:
            self.sweep()

        parent = span.get_span_context()
        if (
            header.config.client_reports
            and span.is_recording()
            and parent.is_valid
            and parent.trace_flags.sampled
            and len(self._grants) < self._capacity
        ):
            token = secrets.token_urlsafe(32)
            key = _token_key(token)
            execution_id = uuid.uuid4().hex
            span.set_attribute("readie.execution_id", execution_id)
            issued_monotonic = self._clock.now()
            issued_wall_ns = self._wall_ns()
            self._grants[key] = _Grant(
                parent=parent,
                execution_id=execution_id,
                request_id=header.request_id[:MAX_CORRELATION_LENGTH],
                session_id=header.session_id[:MAX_CORRELATION_LENGTH],
                issued_wall_ns=issued_wall_ns,
                issued_monotonic=issued_monotonic,
                expires=issued_monotonic + self._active_ttl,
            )
        try:
            yield token
        finally:
            if token:
                grant = self._grants.get(_token_key(token))
                if grant is not None:
                    grant.expires = min(grant.expires, self._clock.now() + self._ttl)

    def sweep(self) -> None:
        """Remove expired grants."""
        now = self._clock.now()
        # Can't use an iterator here because it will break as we delete keys
        for key in [key for key, grant in self._grants.items() if grant.expires <= now]:
            del self._grants[key]

    def submit(self, report: proxy_pb2.SubmitClientReportRequest) -> None:
        """Validate and synchronously accept a report or an identical retry."""
        if report.ByteSize() > MAX_REPORT_BYTES:
            raise ReportError(grpc.StatusCode.RESOURCE_EXHAUSTED)
        if len(report.token) != TOKEN_LENGTH or any(
            ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
            for ch in report.token
        ):
            raise ReportError(grpc.StatusCode.PERMISSION_DENIED)

        grant = self._grants.get(_token_key(report.token))
        now = self._clock.now()
        if grant is None or grant.expires <= now:
            raise ReportError(grpc.StatusCode.PERMISSION_DENIED)

        # Advance the issuance wall anchor without letting a wall-clock step move
        # the receipt window for this grant between submissions.
        receipt_ns = grant.issued_wall_ns + int((now - grant.issued_monotonic) * _NS_PER_SECOND)
        self._validate(report, issued_ns=grant.issued_wall_ns, receipt_ns=receipt_ns)
        # Construct a new message so hidden fields / state don't interfere with
        # report identification
        normalized_report = proxy_pb2.SubmitClientReportRequest(
            start_time_unix_ns=report.start_time_unix_ns,
            end_time_unix_ns=report.end_time_unix_ns,
            duration_ns=report.duration_ns,
            outcome=report.outcome,
            error=report.error,
        )
        request_hash = hashlib.sha256(
            normalized_report.SerializeToString(deterministic=True)
        ).digest()
        if grant.submission is not None:
            if request_hash != grant.submission:
                raise ReportError(grpc.StatusCode.ALREADY_EXISTS)
            return

        context = trace.set_span_in_context(trace.NonRecordingSpan(grant.parent))
        span = self._tracer.start_span(
            "client.reported_e2e",
            context=context,
            kind=trace.SpanKind.INTERNAL,
            start_time=report.start_time_unix_ns,
            attributes={
                "readie.telemetry.source": "client_report",
                "readie.execution_id": grant.execution_id,
                "request_id": grant.request_id,
                "session_id": grant.session_id,
                "readie.client.end_time_unix_ns": report.end_time_unix_ns,
                "readie.client.duration_ns": report.duration_ns,
                "readie.client.outcome": proxy_pb2.ClientReportOutcome.Name(report.outcome),
            },
        )

        # CLIENT_REPORT_ERROR_UNKNOWN means no error so we don't have to set an error
        if report.error != proxy_pb2.CLIENT_REPORT_ERROR_UNKNOWN:
            span.set_attribute(
                "readie.client.error", proxy_pb2.ClientReportError.Name(report.error)
            )
        if report.outcome != proxy_pb2.CLIENT_REPORT_OUTCOME_SUCCESS:
            span.set_status(trace.StatusCode.ERROR)

        span.end(end_time=report.start_time_unix_ns + report.duration_ns)
        grant.submission = request_hash

    def _validate(
        self, report: proxy_pb2.SubmitClientReportRequest, *, issued_ns: int, receipt_ns: int
    ) -> None:
        start_ns = report.start_time_unix_ns
        derived_end_ns = start_ns + report.duration_ns
        earliest_start_ns = issued_ns - self._start_window_ns - self._clock_skew_ns
        latest_start_ns = issued_ns + self._clock_skew_ns
        latest_end_ns = receipt_ns + self._clock_skew_ns
        if (
            start_ns <= 0
            or not earliest_start_ns <= start_ns <= latest_start_ns
            or not start_ns <= report.end_time_unix_ns <= latest_end_ns
            or report.duration_ns > self._max_duration_ns
            or derived_end_ns > min(MAX_TIMESTAMP, latest_end_ns)
        ):
            raise ReportError(grpc.StatusCode.INVALID_ARGUMENT)

        if report.outcome not in (
            proxy_pb2.CLIENT_REPORT_OUTCOME_SUCCESS,
            proxy_pb2.CLIENT_REPORT_OUTCOME_ERROR,
            proxy_pb2.CLIENT_REPORT_OUTCOME_CANCELLED,
        ):
            raise ReportError(grpc.StatusCode.INVALID_ARGUMENT)
        if report.error not in proxy_pb2.ClientReportError.values():
            raise ReportError(grpc.StatusCode.INVALID_ARGUMENT)

        no_error = report.error == proxy_pb2.CLIENT_REPORT_ERROR_UNKNOWN
        if no_error == (report.outcome == proxy_pb2.CLIENT_REPORT_OUTCOME_ERROR):
            raise ReportError(grpc.StatusCode.INVALID_ARGUMENT)


def _token_key(token: str) -> bytes:
    return hashlib.sha256(token.encode("ascii")).digest()
