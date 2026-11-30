"""Execution streaming does not wait for report metadata to arrive."""

from __future__ import annotations

import asyncio
import threading
from collections import deque
from types import SimpleNamespace

import pytest

from readie import Settings
from readie.protocol import CallRef
from readie.transport import AsyncGrpcTransport, GrpcTransport, response

_REF = CallRef("request", "session")
_KEY = "readie-client-report-token"
_TOKEN = "a" * 43
_WATCHDOG = 3


class _Call:
    def __init__(self):
        self.frames = deque([response(logs="first"), response(payload=b"answer")])
        self.metadata: object = [(_KEY, _TOKEN)]
        self.events: list[str] = []

    def start(self, requests, *, timeout, metadata):
        assert next(requests).config.client_reports
        return self

    def cancel(self):
        self.events.append("cancel")

    def _next_frame(self):
        self.events.append("read")
        if self.frames:
            return self.frames.popleft()
        raise StopIteration


class _BlockingCall(_Call):
    def __init__(self):
        super().__init__()
        self.metadata_gate = threading.Event()
        self.metadata_gate.set()

    def __iter__(self):
        return self

    def __next__(self):
        return self._next_frame()

    def initial_metadata(self):
        self.events.append("metadata")
        self.metadata_gate.wait()
        return self.metadata


class _AioCall(_Call):
    def __init__(self):
        super().__init__()
        self.metadata_gate = asyncio.Event()
        self.metadata_gate.set()

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return self._next_frame()
        except StopIteration:
            raise StopAsyncIteration from None

    async def initial_metadata(self):
        self.events.append("metadata")
        await self.metadata_gate.wait()
        return self.metadata


def _stub(monkeypatch, start):
    monkeypatch.setattr(
        "readie.transport.proxy_pb2_grpc.ProxyServiceStub",
        lambda _: SimpleNamespace(RequestExecution=start),
    )


@pytest.mark.parametrize("call_type", [_BlockingCall, _AioCall])
@pytest.mark.parametrize("metadata_ready", [True, False])
async def test_responses_and_logs_are_read_before_metadata(monkeypatch, call_type, metadata_ready):
    # Pins a past bug: the client waited on initial metadata before reading
    # responses, which delayed the call when the router sent headers late.
    call = call_type()
    if not metadata_ready:
        call.metadata_gate.clear()
    tokens: list[tuple[CallRef, str]] = []
    transport_type = GrpcTransport if call_type is _BlockingCall else AsyncGrpcTransport
    transport = transport_type(
        Settings(client_reports=True),
        on_report_token=lambda ref, token: tokens.append((ref, token)),
    )
    monkeypatch.setattr(transport._channels, "get", lambda: None)
    _stub(monkeypatch, call.start)

    def on_log(line):
        call.events.append(f"log:{line}")

    try:
        async with asyncio.timeout(_WATCHDOG):
            if isinstance(transport, GrpcTransport):
                outcome = await asyncio.to_thread(
                    transport.execute, _REF, b"", (), (), timeout=None, on_log=on_log
                )
            else:
                outcome = await transport.execute(_REF, b"", (), (), timeout=None, on_log=on_log)
    finally:
        # Release a lookup still blocked on metadata so its thread can exit.
        call.metadata_gate.set()
        if isinstance(transport, GrpcTransport):
            transport.close()
        else:
            await transport.aclose()

    assert outcome.payload == b"answer"
    assert call.events[:2] == ["read", "log:first"]
    assert "cancel" not in call.events
    assert tokens == ([(_REF, _TOKEN)] if metadata_ready else [])


async def test_sync_calls_from_several_threads_each_register_their_token(monkeypatch):
    # Pins a regression: one lookup slot per transport dropped the token of
    # every call that finished while another call's lookup was in progress.
    threads = 4
    monkeypatch.setattr("readie.transport._SYNC_REPORT_METADATA_WAIT", _WATCHDOG)
    # Every lookup holds its slot until all of them are in progress at once.
    together = threading.Barrier(threads, timeout=_WATCHDOG)

    class _MeetingCall(_BlockingCall):
        def __init__(self, ref):
            super().__init__()
            self.metadata = [(_KEY, ref.request_id.ljust(43, "x"))]

        def initial_metadata(self):
            together.wait()
            return super().initial_metadata()

    refs = [CallRef(f"request-{i}", "session") for i in range(threads)]
    calls = {ref.request_id: _MeetingCall(ref) for ref in refs}
    tokens: list[tuple[CallRef, str]] = []
    transport = GrpcTransport(
        Settings(client_reports=True),
        on_report_token=lambda ref, token: tokens.append((ref, token)),
    )
    monkeypatch.setattr(transport._channels, "get", lambda: None)

    def start(requests, *, timeout, metadata):
        header = next(requests)
        return calls[header.request_id].start(iter([header]), timeout=timeout, metadata=metadata)

    _stub(monkeypatch, start)

    def execute(ref):
        return transport.execute(ref, b"", (), (), timeout=None, on_log=None)

    try:
        async with asyncio.timeout(_WATCHDOG * 2):
            outcomes = await asyncio.gather(*(asyncio.to_thread(execute, ref) for ref in refs))
    finally:
        together.abort()
        transport.close()
    assert [outcome.payload for outcome in outcomes] == [b"answer"] * threads
    assert len(tokens) == threads
    assert dict(tokens) == {ref: ref.request_id.ljust(43, "x") for ref in refs}
