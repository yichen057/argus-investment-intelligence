"""One opt-in portfolio refresh per local backend start, independent of browsers."""

import asyncio
import logging
from pathlib import Path
from time import monotonic

from fastapi import FastAPI

from investment_agent.api.portfolio import import_robinhood_positions
from investment_agent.integrations.robinhood import (
    ProviderError,
    ProviderErrorCode,
    RobinhoodReadOnlyGateway,
)
from investment_agent.storage import session_scope

logger = logging.getLogger(__name__)
MARKER = Path("/run/argus/robinhood-startup")


async def wait_for_sidecar(gateway: RobinhoodReadOnlyGateway) -> bool:
    deadline = monotonic() + 60
    while True:
        try:
            health = await asyncio.to_thread(gateway.source_status)
            return (
                health.get("status") == "ready"
                and health.get("business_reads_enabled") is True
            )
        except ProviderError as error:
            if error.code not in {
                ProviderErrorCode.UNAVAILABLE,
                ProviderErrorCode.TIMEOUT,
            }:
                return False
        if monotonic() >= deadline:
            return False
        await asyncio.sleep(2)


def _refresh(app: FastAPI) -> None:
    with session_scope(app.state.session_factory) as session:
        import_robinhood_positions(app.state.robinhood_gateway, session)


async def _run(app: FastAPI) -> None:
    outcome = "failed"
    try:
        # Local Compose mounts a per-container-start tmpfs. Never persist credentials,
        # account data or exception text here. Outside Compose, use the app lifetime.
        marker = MARKER if MARKER.parent.is_dir() else None
        if marker and marker.exists():
            if marker.read_text() == "success":
                outcome = "success"
            return
        ready = await wait_for_sidecar(app.state.robinhood_gateway)
        if marker:
            # Reserve this attempt before reading positions, even across hot reloads.
            marker.touch(exist_ok=False)
        if ready:
            await asyncio.to_thread(_refresh, app)
            outcome = "success"
            if marker:
                marker.write_text(outcome)
        logger.info("Robinhood startup sync: %s", outcome)
    except Exception:
        logger.warning(
            "Robinhood startup sync failed; manual refresh remains available."
        )
    finally:
        app.state.robinhood_startup_sync = outcome


def configure_startup_sync(app: FastAPI) -> None:
    settings = app.state.settings
    app.state.robinhood_startup_sync = "disabled"
    if not (
        settings.robinhood_sync_on_startup
        and settings.enable_external_market_data
        and settings.enable_robinhood
        and settings.market_data_provider_key == "robinhood"
        and app.state.robinhood_gateway is not None
    ):
        return

    async def start() -> None:
        app.state.robinhood_startup_sync = "pending"
        app.state.robinhood_sync_task = asyncio.create_task(_run(app))

    async def stop() -> None:
        task = app.state.robinhood_sync_task
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    app.router.add_event_handler("startup", start)
    app.router.add_event_handler("shutdown", stop)
