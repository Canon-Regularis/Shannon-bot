"""The worker process, assembled as `python -m shannon.worker` assembles it. Issue #215.

No database or network is touched, for the reasons `test_build_app.py` gives.
"""

from __future__ import annotations

import logging
import runpy
from socket import gethostname

import pytest
import uvicorn
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy.pool import QueuePool

import shannon.worker
from shannon.api.app import create_app
from shannon.config import Settings
from shannon.container import Container, build_container
from shannon.db.session import DELIVERY_CONNECTIONS, WORKER_SPARE_CONNECTIONS
from shannon.discord_bot.rest_client import RestThreadGateway, SignedInClient
from shannon.main import HTTP_GRACE_SECONDS
from shannon.worker import build_worker_app, run

SETTINGS = Settings(
    github_webhook_secret=SecretStr("x"), discord_token=SecretStr("a-token"), worker_concurrency=2
)


async def test_health_and_the_numbers_are_all_it_answers() -> None:
    """The proxy sends everything else to the main process. An address answered here as well would
    be a second way in that nobody looks after."""
    addresses = [
        (method.upper(), path)
        for path, methods in create_app(settings=SETTINGS).openapi()["paths"].items()
        for method in methods
    ]
    # Not in the description, because it is for a reader on the server alone (#218).
    addresses.append(("GET", "/metrics"))
    app = build_worker_app(SETTINGS)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        answered = [
            (method, path)
            for method, path in addresses
            if (await client.request(method, path)).status_code != 404
        ]
        for path in ("/docs", "/redoc", "/openapi.json"):
            assert (await client.get(path)).status_code == 404

    assert ("POST", "/webhooks/github") in addresses, "read wrong, so nothing was checked"
    assert answered == [("GET", "/health"), ("GET", "/metrics")]


def test_without_a_token_it_refuses_to_start() -> None:
    """It would take every delivery and fail it, while the main process could have posted it."""
    settings = Settings(github_webhook_secret=SecretStr("x"))

    with pytest.raises(SystemExit, match="SHANNON_DISCORD_TOKEN"):
        build_worker_app(settings)


def test_it_talks_to_discord_with_no_connection_and_waits_until_it_can(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: list[Container] = []
    handed: dict[str, object] = {}

    def remember(**kwargs: object) -> Container:
        handed.update(kwargs)
        built.append(build_container(**kwargs))  # type: ignore[arg-type]
        return built[0]

    monkeypatch.setattr(shannon.worker, "build_container", remember)

    build_worker_app(SETTINGS)

    threads = handed["threads"]
    assert isinstance(threads, RestThreadGateway)
    assert isinstance(threads._client, SignedInClient)
    workers = built[0].workers
    assert len(workers._workers) == 2
    assert workers._gateway_wait is None, "it would work the queue without Discord"
    assert built[0].worker._settings.gateway_wait is None
    pool = built[0].engine.pool
    assert isinstance(pool, QueuePool)
    assert (pool.size(), pool._max_overflow) == (
        DELIVERY_CONNECTIONS * SETTINGS.worker_concurrency,
        WORKER_SPARE_CONNECTIONS,
    ), "several of these and one Postgres would run out of connections"


def test_the_main_process_still_goes_ahead_after_a_while() -> None:
    container = build_container(threads=RestThreadGateway(SignedInClient()), settings=SETTINGS)

    assert container.workers._gateway_wait is not None


def test_the_log_tells_the_processes_apart() -> None:
    """Issue #216. One main process, and any number of these, each in a container of its own."""
    main = build_container(threads=RestThreadGateway(SignedInClient()), settings=SETTINGS)
    worker = build_container(
        threads=RestThreadGateway(SignedInClient()), settings=SETTINGS, needs_discord=True
    )

    assert main.workers._process == "main"
    assert worker.workers._process == f"worker@{gethostname()}"


class TestStartingTheProcess:
    def test_it_is_served_the_way_the_main_process_is(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        served: dict[str, object] = {}
        levels: list[object] = []

        def fake_run(app: object, **kwargs: object) -> None:
            served.update(kwargs)
            served["app"] = app

        monkeypatch.setattr("shannon.worker.uvicorn.run", fake_run)
        monkeypatch.setattr("shannon.worker.get_settings", lambda: SETTINGS)
        monkeypatch.setattr("shannon.worker.configure_logging", levels.append)

        run()

        assert isinstance(served.pop("app"), FastAPI)
        assert served == {
            "host": SETTINGS.api_host,
            "port": SETTINGS.api_port,
            "timeout_graceful_shutdown": HTTP_GRACE_SECONDS,
            "log_config": None,
            "reset_contextvars": True,
        }
        assert levels == [SETTINGS]

    def test_python_dash_m_starts_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The documented way in, and nothing else executes the guard at the bottom of the file.
        By path, for the reason the same test of `shannon.main` gives."""
        started: list[object] = []
        monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: started.append(app))
        monkeypatch.setattr(logging, "basicConfig", lambda **kwargs: None)
        monkeypatch.setattr("shannon.config.get_settings", lambda: SETTINGS)

        runpy.run_path(shannon.worker.__file__, run_name="__main__")

        assert len(started) == 1
