"""Process entry point."""

from __future__ import annotations

import asyncio
import signal
import sys

import structlog
from opentelemetry import trace

from readie_router import instrument, telemetry
from readie_router.app import App, Deps
from readie_router.config import Settings


async def _serve() -> None:
    """Build the router and run it until a signal arrives."""
    settings = Settings()
    instrument.configure_logging(level=settings.log_level, fmt=settings.log_format)
    tracing_config = telemetry.get_tracing_config()
    metrics_config = telemetry.get_metrics_config()
    resource = telemetry.create_resource()
    tracer = telemetry.create_tracer_provider(tracing_config, resource)
    meter = None
    try:
        meter = telemetry.create_meter_provider(metrics_config, resource)
        trace.set_tracer_provider(tracer)
        log = structlog.get_logger("main")
        log.info(
            "starting router",
            listen=settings.listen_addr,
            advertised=settings.advertised_addr,
        )

        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        # Without these the 5-second graceful stop never ran: `docker stop` sends
        # SIGTERM, Python's default handler is nothing for SIGTERM under asyncio,
        # and the container was SIGKILLed after the grace period instead.
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)

        await App(
            settings, Deps(meter=meter.get_meter("readie-router") if meter is not None else None)
        ).run(stop)
    finally:
        if meter is None:
            telemetry.shutdown_providers(tracer)
        else:
            telemetry.shutdown_providers(tracer, meter)


def main() -> int:
    """Run the router. Returns the process exit code."""
    try:
        asyncio.run(_serve())
    except KeyboardInterrupt:  # pragma: no cover - only from an interactive run
        return 130
    except Exception:
        structlog.get_logger("main").exception("router exited with an error")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
