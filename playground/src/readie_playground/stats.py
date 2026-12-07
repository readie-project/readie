"""Usage statistics for the docs stats page, read from span metrics in Prometheus.

The numbers come from the span metrics that Grafana's metrics-generator derives from the
router's and worker's traces. The service queries them on demand and caches the result, so
the number of queries depends on the cache lifetime, not on the number of visitors. The
token it uses needs only to read metrics: span metrics carry no request or session IDs.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any, Protocol, TypedDict

import httpx

__all__ = [
    "SCHEMA_VERSION",
    "MetricsSource",
    "PrometheusSource",
    "Series",
    "Snapshot",
    "StatsCache",
    "StatsQueryError",
    "StatsUnavailableError",
    "build_snapshot",
    "prometheus_client",
]

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
WINDOW = timedelta(hours=24)
BUCKET = timedelta(hours=1)

# Metric and label names as Grafana's metrics-generator writes them. Latency is a native
# histogram in seconds, so it has no _bucket series and quantiles take no "by (le)".
CALLS = "traces_spanmetrics_calls_total"
LATENCY = "traces_spanmetrics_latency"
STATUS_LABEL = "status_code"
ERROR_STATUS = "STATUS_CODE_ERROR"

# One request through the router, from the request header to the last response frame. The
# router marks it as an error only for failures on Readie's side, not for invalid requests.
REQUEST_SPAN = 'service="readie-router", span_name="ProxyService/RequestExecution"'
# The worker getting a sandbox ready: reusing a warm container, restoring a checkpoint, or
# starting a new container.
SANDBOX_SPAN = 'service="readie-worker", span_name="container acquire"'

QUANTILES = {"p50": 0.5, "p95": 0.95, "p99": 0.99}

# A series whose first sample comes this long after the window opens started inside the
# window, so its first value counts too. Grafana writes span metrics about once a minute.
SERIES_START_GRACE = timedelta(minutes=2)


class StatsQueryError(Exception):
    """A query to the metrics backend failed."""


class StatsUnavailableError(Exception):
    """No statistics have been fetched yet, and the last attempt failed."""


class HourlyCount(TypedDict):
    """Requests in one hour of the window."""

    start: str
    count: int


class Requests(TypedDict):
    """Requests served in the window."""

    total: int
    hourly: list[HourlyCount]


class Percentiles(TypedDict):
    """Latency percentiles, in milliseconds."""

    p50: float
    p95: float
    p99: float


class Latency(TypedDict):
    """The two latency measurements. Either is ``None`` when it has no data."""

    end_to_end: Percentiles | None
    sandbox_ready: Percentiles | None


class Snapshot(TypedDict):
    """The JSON document that ``/stats`` returns. A section without data is ``None``."""

    version: int
    generated_at: str
    window_hours: int
    requests: Requests | None
    success_rate: float | None
    latency_ms: Latency


@dataclass(frozen=True, slots=True)
class Series:
    """The stored samples of one series, oldest first."""

    labels: Mapping[str, str]
    points: Sequence[tuple[datetime, float]]


class MetricsSource(Protocol):
    """Runs PromQL queries."""

    async def instant(self, query: str, at: datetime) -> float | None:
        """The single value of ``query`` at ``at``, or ``None`` when it matched no data."""
        ...

    async def samples(self, selector: str, window: timedelta, at: datetime) -> list[Series]:
        """The stored samples of every series that ``selector`` matches in ``window`` to ``at``."""
        ...


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _number(raw: Any) -> float | None:
    """A sample value as Prometheus encodes it, a string, or ``None`` for NaN."""
    value = float(raw)
    return None if math.isnan(value) or math.isinf(value) else value


def _duration(window: timedelta) -> str:
    return f"{int(window.total_seconds())}s"


class PrometheusSource:
    """Queries a Prometheus HTTP API, such as Grafana Cloud's, through ``client``.

    ``client`` carries the base URL (the one that ``/api/v1/query`` is appended to) and the
    credentials; see ``prometheus_client``.
    """

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    async def instant(self, query: str, at: datetime) -> float | None:
        """The single value of ``query`` at ``at``, or ``None`` when it matched no data."""
        result = await self._query(query, at)
        if not result:
            return None
        if len(result) > 1:
            msg = f"expected one series, got {len(result)}: {query}"
            raise StatsQueryError(msg)
        return _number(result[0]["value"][1])

    async def samples(self, selector: str, window: timedelta, at: datetime) -> list[Series]:
        """The stored samples of every series that ``selector`` matches in ``window`` to ``at``.

        A range selector in an instant query returns the samples as stored, without the
        extrapolation of ``increase``, so the counts built from them are exact.
        """
        result = await self._query(f"{selector}[{_duration(window)}]", at)
        series: list[Series] = []
        for item in result:
            points = [
                (datetime.fromtimestamp(float(t), UTC), value)
                for t, raw in item["values"]
                if (value := _number(raw)) is not None
            ]
            series.append(Series(labels=item["metric"], points=points))
        return series

    async def _query(self, query: str, at: datetime) -> list[dict[str, Any]]:
        try:
            res = await self._client.get(
                "api/v1/query", params={"query": query, "time": at.timestamp()}
            )
            res.raise_for_status()
            body = res.json()
        except (httpx.HTTPError, ValueError) as exc:
            msg = f"metrics query failed: {exc}"
            raise StatsQueryError(msg) from exc
        if body.get("status") != "success":
            msg = f"metrics query failed: {body.get('error', 'unknown error')}"
            raise StatsQueryError(msg)
        result: list[dict[str, Any]] = body["data"]["result"]
        return result


def prometheus_client(
    url: str, user: str, token: str, transport: httpx.AsyncBaseTransport | None = None
) -> httpx.AsyncClient:
    """An HTTP client for a Prometheus API at ``url`` with basic authentication."""
    return httpx.AsyncClient(
        base_url=url.rstrip("/") + "/",
        auth=(user, token) if user or token else None,
        timeout=10.0,
        transport=transport,
    )


def _quantile(selector: str, q: float) -> str:
    return f"histogram_quantile({q}, sum(increase({LATENCY}{{{selector}}}[{_duration(WINDOW)}])))"


def _percentiles(values: Sequence[float | None]) -> Percentiles | None:
    if any(v is None for v in values):
        return None
    p50, p95, p99 = (round(v * 1000, 1) for v in values if v is not None)
    return Percentiles(p50=p50, p95=p95, p99=p99)


def _increments(series: Series, opened: datetime) -> list[tuple[datetime, float]]:
    """How much a counter grew, and when, from its stored samples.

    A drop is a reset, after which the counter counts from zero again. A series whose first
    sample comes well after ``opened`` started inside the window, so its first value counts.
    """
    points = series.points
    if not points:
        return []
    increments: list[tuple[datetime, float]] = []
    first_at, first = points[0]
    if first > 0 and first_at - opened > SERIES_START_GRACE:
        increments.append((first_at, first))
    for (_, before), (at, after) in pairwise(points):
        grown = after - before if after >= before else after
        if grown > 0:
            increments.append((at, grown))
    return increments


def _requests(
    series: list[Series], now: datetime, hours: int
) -> tuple[Requests | None, float | None]:
    """Requests per hour of the window, and the share of them that did not fail."""
    opened = now - hours * BUCKET
    counts = [0.0] * hours
    errors = 0.0
    for one in series:
        for at, grown in _increments(one, opened):
            # Hour i covers (opened + i hours, opened + i + 1 hours].
            index = min(hours - 1, max(0, math.ceil((at - opened) / BUCKET) - 1))
            counts[index] += grown
            if one.labels.get(STATUS_LABEL) == ERROR_STATUS:
                errors += grown
    total = sum(counts)
    if not total:
        return None, None
    requests = Requests(
        total=round(total),
        hourly=[
            HourlyCount(start=_iso(opened + i * BUCKET), count=round(count))
            for i, count in enumerate(counts)
        ],
    )
    return requests, round(1 - errors / total, 4)


async def _attempt[T](work: Awaitable[T]) -> T | StatsQueryError:
    """The result of ``work``, or the query error it raised, so one failure spares the rest."""
    try:
        return await work
    except StatsQueryError as exc:
        return exc


async def build_snapshot(source: MetricsSource, now: datetime) -> Snapshot:
    """Query the last 24 hours ending at ``now``.

    A section whose query fails, or that has no data, is ``None``, and the rest are still
    returned. Raises ``StatsQueryError`` only if every query fails, so that a cache keeps
    its last good copy rather than replacing it with an empty one.
    """
    now = now.replace(microsecond=0)
    hours = int(WINDOW / BUCKET)
    queries = [
        _quantile(span, q) for span in (REQUEST_SPAN, SANDBOX_SPAN) for q in QUANTILES.values()
    ]
    calls, quantiles = await asyncio.gather(
        _attempt(source.samples(f"{CALLS}{{{REQUEST_SPAN}}}", WINDOW, now)),
        asyncio.gather(*(_attempt(source.instant(query, now)) for query in queries)),
    )
    failures = [o for o in (calls, *quantiles) if isinstance(o, StatsQueryError)]
    if len(failures) == 1 + len(quantiles):
        raise failures[0]
    for failure in failures:
        logger.warning("%s", failure)

    requests, success_rate = (
        (None, None) if isinstance(calls, StatsQueryError) else _requests(calls, now, hours)
    )
    values = [None if isinstance(q, StatsQueryError) else q for q in quantiles]

    count = len(QUANTILES)
    return Snapshot(
        version=SCHEMA_VERSION,
        generated_at=_iso(now),
        window_hours=hours,
        requests=requests,
        success_rate=success_rate,
        latency_ms=Latency(
            end_to_end=_percentiles(values[:count]),
            sandbox_ready=_percentiles(values[count:]),
        ),
    )


class StatsCache:
    """Builds a snapshot on demand and keeps it for ``ttl_s`` seconds.

    A stale copy is returned at once while one refresh runs in the background, so a visitor
    waits only for the very first query. Only one refresh runs at a time, and after a
    failure the next starts no sooner than ``retry_s`` seconds later, so the number of
    queries does not depend on the number of visitors.
    """

    def __init__(
        self,
        source: MetricsSource,
        ttl_s: float,
        *,
        retry_s: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._source = source
        self._ttl = ttl_s
        self._retry = retry_s
        self._clock = clock
        self._now = now
        self._value: Snapshot | None = None
        self._fetched_at = 0.0
        self._failed_at: float | None = None
        self._task: asyncio.Task[None] | None = None

    async def get(self) -> Snapshot:
        """The cached snapshot, fetching it first if there is none."""
        if self._value is None:
            if self._task is None and self._may_retry():
                self._task = asyncio.create_task(self._refresh())
            if self._task is not None:
                # Shielded: a visitor who disconnects does not cancel the shared refresh.
                await asyncio.shield(self._task)
            return self._current()
        stale = self._clock() - self._fetched_at >= self._ttl
        if stale and self._task is None and self._may_retry():
            self._task = asyncio.create_task(self._refresh())
        return self._value

    async def close(self) -> None:
        """Cancel a refresh that is still running."""
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    def _current(self) -> Snapshot:
        if self._value is None:
            raise StatsUnavailableError
        return self._value

    def _may_retry(self) -> bool:
        return self._failed_at is None or self._clock() - self._failed_at >= self._retry

    async def _refresh(self) -> None:
        try:
            value = await build_snapshot(self._source, self._now())
        except Exception:
            self._failed_at = self._clock()
            logger.exception("could not refresh usage statistics")
        else:
            self._value = value
            self._fetched_at = self._clock()
            self._failed_at = None
        finally:
            self._task = None
