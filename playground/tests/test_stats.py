import asyncio
from datetime import UTC, datetime, timedelta

import httpx

from readie_playground.app import create_app
from readie_playground.config import PlaygroundSettings
from readie_playground.runner import Runner
from readie_playground.stats import Series, StatsCache
from tests.fakes import FakeBackend, FakeMetrics

NOW = datetime(2026, 12, 4, 15, 30, tzinfo=UTC)
OPENED = NOW - timedelta(hours=24)


def answer(query: str) -> float | None:
    """Latencies that encode their quantile: the router's p50 is 0.5 s, the worker's 0.05 s."""
    q = float(query.removeprefix("histogram_quantile(").split(",")[0])
    return q if "readie-router" in query else q / 10


# 9 successful requests (2 in the first hour, 7 in the last) and 3 server errors.
CALLS = [
    Series(
        {"status_code": "STATUS_CODE_UNSET"},
        [
            (OPENED, 40),
            (OPENED + timedelta(minutes=31), 42),
            (NOW - timedelta(minutes=30), 42),
            (NOW - timedelta(minutes=29), 49),
        ],
    ),
    Series({"status_code": "STATUS_CODE_ERROR"}, [(NOW - timedelta(minutes=20), 3)]),
]


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def make_cache(source: FakeMetrics, clock: Clock) -> StatsCache:
    return StatsCache(source, ttl_s=600, clock=clock, now=lambda: NOW)


async def test_stats_route_returns_requests_success_rate_and_latency() -> None:
    cache = make_cache(FakeMetrics(answer, CALLS), Clock())
    app = create_app(PlaygroundSettings(), Runner(FakeBackend(), 1000), cache)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        res = await client.get("/stats")

    assert res.status_code == 200
    assert res.headers["cache-control"] == "public, max-age=300"
    stats = res.json()
    assert stats["requests"]["total"] == 12
    assert stats["requests"]["hourly"][0]["count"] == 2
    assert stats["requests"]["hourly"][-1]["count"] == 10
    assert stats["success_rate"] == 0.75
    assert stats["latency_ms"] == {
        "end_to_end": {"p50": 500.0, "p95": 950.0, "p99": 990.0},
        "sandbox_ready": {"p50": 50.0, "p95": 95.0, "p99": 99.0},
    }


async def test_stats_are_cached_within_their_lifetime() -> None:
    source, clock = FakeMetrics(answer, CALLS), Clock()
    cache = make_cache(source, clock)
    first = await cache.get()
    asked = len(source.queries)
    clock.t = 599
    assert await cache.get() is first
    assert len(source.queries) == asked


async def test_stale_stats_are_served_while_one_refresh_runs() -> None:
    source, clock = FakeMetrics(answer, CALLS), Clock()
    cache = make_cache(source, clock)
    first = await cache.get()
    asked = len(source.queries)
    clock.t = 600
    assert await cache.get() is first
    for _ in range(20):
        await asyncio.sleep(0)
    assert len(source.queries) == 2 * asked
    assert await cache.get() is not first
