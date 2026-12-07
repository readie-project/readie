"""The public HTTP API: executions over SSE at ``/run``, MCP at ``/mcp``, usage at ``/stats``."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from readie import Settings

from readie_playground.config import PlaygroundSettings
from readie_playground.execution import Admission, ReadieExecutionRequest, Rejected
from readie_playground.limits import RateLimiter
from readie_playground.mcp_server import create_mcp_server, mcp_routes
from readie_playground.runner import Event, ReadieBackend, Runner
from readie_playground.stats import (
    PrometheusSource,
    StatsCache,
    StatsUnavailableError,
    prometheus_client,
)

__all__ = ["ReadieExecutionRequest", "create_app"]

logger = logging.getLogger(__name__)


def _frame(event: Event) -> str:
    if event.kind == "log":
        data: dict[str, object] = {"text": event.text}
    else:
        data = {
            "ok": event.ok,
            "duration_s": event.duration_s,
            "error": event.error,
            "truncated": event.truncated,
        }
    return f"event: {event.kind}\ndata: {json.dumps(data)}\n\n"


def _client_settings(settings: PlaygroundSettings) -> Settings:
    """Use the Readie client's own defaults unless the settings override them."""
    if settings.router_uri:
        return Settings(router_uri=settings.router_uri, tls=settings.router_tls)
    return Settings(tls=settings.router_tls)


def create_app(
    settings: PlaygroundSettings,
    runner: Runner | None = None,
    stats: StatsCache | None = None,
) -> FastAPI:
    """Build the app. Tests pass a ``Runner`` over a fake backend and a ``StatsCache``.

    Without a ``stats`` cache, ``/stats`` reads the Prometheus API that the settings name,
    and answers 404 when they name none.
    """
    if runner is None:
        backend = ReadieBackend(
            _client_settings(settings),
            Path(settings.workdir),
        )
        runner = Runner(backend, settings.max_output_chars)

    # One limiter for both front ends: a client gets the same budget over /run and /mcp.
    admission = Admission(
        settings, RateLimiter(settings.rate_limit_requests, settings.rate_limit_window_s)
    )
    mcp = create_mcp_server(admission, runner)

    metrics_client = None
    if stats is None and settings.stats_prometheus_url:
        metrics_client = prometheus_client(
            settings.stats_prometheus_url, settings.stats_prometheus_user, settings.stats_token
        )
        stats = StatsCache(PrometheusSource(metrics_client), settings.stats_ttl_s)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if stats is None:
            # A warning, so it prints even though nothing configures logging.
            logger.warning(
                "/stats is off: PLAYGROUND_STATS_PROMETHEUS_URL is not set, so it answers 404"
            )
        try:
            async with mcp.session_manager.run():
                yield
        finally:
            if stats is not None:
                await stats.close()
            if metrics_client is not None:
                await metrics_client.aclose()

    app = FastAPI(
        title="Readie playground",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.allowed_origins),
        allow_methods=["GET", "POST"],
        allow_headers=["content-type"],
    )

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/stats")
    async def usage() -> JSONResponse:
        # Runs no code and is cached, so it skips admission and its rate limit.
        if stats is None:
            raise HTTPException(404)
        try:
            snapshot = await stats.get()
        except StatsUnavailableError as exc:
            raise HTTPException(503, "usage statistics are unavailable") from exc
        return JSONResponse(dict(snapshot), headers={"Cache-Control": "public, max-age=300"})

    @app.post("/run")
    async def run(body: ReadieExecutionRequest, request: Request) -> StreamingResponse:
        try:
            options = admission.admit(body, request)
        except Rejected as exc:
            raise HTTPException(exc.status, exc.detail) from exc

        async def events() -> AsyncIterator[str]:
            async for event in runner.stream(body.code, options):
                yield _frame(event)

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    app.router.routes.extend(mcp_routes(mcp))
    return app
