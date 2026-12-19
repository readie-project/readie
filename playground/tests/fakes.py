"""Fakes: a backend that never runs anything, and a metrics source that answers from a function."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from readie import RemoteExecutionError, RemoteTimeoutError

from readie_playground.runner import ExecutionOptions
from readie_playground.stats import Series


@dataclass(frozen=True, slots=True)
class ExecutionCall:
    """One ``execute`` call as the backend received it."""

    source: str
    key: str
    options: ExecutionOptions


class FakeBackend:
    def __init__(
        self,
        *,
        hang: bool = False,
        gate: asyncio.Event | None = None,
        fail_execution: bool = False,
        timeout_execution: bool = False,
        crash_execution: bool = False,
        output: str = "",
    ) -> None:
        self.calls: list[ExecutionCall] = []
        self.cancelled = 0
        self.started = asyncio.Event()
        self.call_started: asyncio.Queue[None] = asyncio.Queue()
        self._hang = hang
        self._gate = gate
        self._fail_execution = fail_execution
        self._timeout_execution = timeout_execution
        self._crash_execution = crash_execution
        self._output = output

    async def execute(
        self,
        code: str,
        *,
        key: str,
        options: ExecutionOptions,
        on_log: Callable[[str], None],
    ) -> None:
        self.calls.append(ExecutionCall(code, key, options))
        self.started.set()
        self.call_started.put_nowait(None)
        try:
            if self._gate is not None:
                await self._gate.wait()
            if self._hang:
                await asyncio.sleep(3600)
            if self._output:
                on_log(self._output)
            if self._fail_execution:
                raise RemoteExecutionError("boom", remote_traceback="Traceback: ValueError")
            if self._timeout_execution:
                message = "deadline exceeded"
                raise RemoteTimeoutError(message)
            if self._crash_execution:
                message = "unexpected"
                raise RuntimeError(message)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise


class FakeMetrics:
    """A metrics source that answers from ``answer`` and ``calls`` and records the queries."""

    def __init__(self, answer: Callable[[str], float | None], calls: list[Series]) -> None:
        self.queries: list[str] = []
        self._answer = answer
        self._calls = calls

    async def instant(self, query: str, at: datetime) -> float | None:
        self.queries.append(query)
        return self._answer(query)

    async def samples(self, selector: str, window: timedelta, at: datetime) -> list[Series]:
        self.queries.append(selector)
        return [
            Series(s.labels, [(t, v) for t, v in s.points if at - window < t <= at])
            for s in self._calls
        ]
