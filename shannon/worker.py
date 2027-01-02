"""A process that only works through the queue: `python -m shannon.worker`. Issue #215.

It runs beside the main process and shares its database. The main one still does everything,
deliveries included, so these are extra hands and can come and go: whatever one holds when it is
stopped goes back on the queue.

A command of its own rather than a setting of the main one. An image from before this existed would
ignore a setting it does not know, start as a second main process, and open a second connection to
Discord with the same token.
"""

from __future__ import annotations

import uvicorn
from fastapi import FastAPI

from shannon.api.app import create_worker_app
from shannon.config import Settings, get_settings
from shannon.container import build_container
from shannon.db.session import build_worker_engine
from shannon.discord_bot.rest_client import RestThreadGateway, SignedInClient
from shannon.main import HTTP_GRACE_SECONDS, configure_logging
from shannon.runtime.worker_lifespan import build_worker_lifespan


def build_worker_app(settings: Settings | None = None) -> FastAPI:
    """Assemble the worker behind an ASGI app that answers `/health` and `/metrics`, and no more.

    Refuses to without a Discord token. The main process can do without one, for trying things
    out; a worker would take every delivery and have nowhere to post it.
    """
    settings = settings or get_settings()
    if not settings.discord_token.get_secret_value():
        raise SystemExit("SHANNON_DISCORD_TOKEN is not set, and a worker can do nothing without it")

    bot = SignedInClient()
    container = build_container(
        threads=RestThreadGateway(bot),
        settings=settings,
        engine=build_worker_engine(
            settings.database_url.get_secret_value(), deliveries=settings.worker_concurrency
        ),
        needs_discord=True,
    )
    return create_worker_app(
        settings=settings, lifespan=build_worker_lifespan(bot, container, settings)
    )


def run() -> None:
    settings = get_settings()
    configure_logging(settings)
    # Under uvicorn like the main process: it owns the signals, and the clean stop hangs off them.
    uvicorn.run(
        build_worker_app(settings),
        host=settings.api_host,
        port=settings.api_port,
        timeout_graceful_shutdown=HTTP_GRACE_SECONDS,
        log_config=None,
        reset_contextvars=True,
    )


if __name__ == "__main__":
    run()
