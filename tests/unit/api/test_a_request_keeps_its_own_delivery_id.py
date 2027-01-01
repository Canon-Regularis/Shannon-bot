"""Which delivery uvicorn's own lines are about, over a real socket. Issue #216.

Uvicorn writes the access line, and the traceback of a route that crashed, after the route is done.
And it reads the next request of a connection from inside the one before, which gave a large
delivery's id to whatever came after it.
"""

from __future__ import annotations

import asyncio
import json
import selectors
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import uvicorn
from pydantic import SecretStr

import shannon.main
from shannon.api.app import create_app
from shannon.config import Settings
from shannon.github.webhooks.router import EventRouter
from tests.fakes.handlers import RecordingHandler
from tests.support.log_lines import Written, written
from tests.support.signing import SECRET, post
from tests.support.waiting import until

pytestmark = pytest.mark.unit

SETTINGS = Settings(github_webhook_secret=SecretStr(SECRET))


class Inbox:
    """A queue that takes a delivery, or fails the way a broken database does."""

    def __init__(self) -> None:
        self.broken = False

    async def enqueue(self, delivery_id: str, event_type: str, payload: Any) -> bool:
        if self.broken:
            raise RuntimeError("the database said no")
        return True


@pytest.fixture
def served_with(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """What the main process hands uvicorn, so this tests that and not a copy of it."""
    handed: dict[str, Any] = {}
    monkeypatch.setattr("shannon.main.uvicorn.run", lambda app, **kwargs: handed.update(kwargs))
    monkeypatch.setattr("shannon.main.get_settings", lambda: SETTINGS)
    monkeypatch.setattr("shannon.main.configure_logging", lambda settings: None)
    monkeypatch.setattr("shannon.main.build_app", lambda settings: None)
    shannon.main.run()
    return {name: handed[name] for name in ("log_config", "reset_contextvars")}


def issue(number: int, *, padding: int = 0) -> bytes:
    return json.dumps(
        {
            "action": "opened",
            "issue": {"number": number},
            "repository": {"full_name": "octo/app"},
            "padding": "x" * padding,
        }
    ).encode()


def on_a_selector_loop(work: Any) -> None:
    """The loop the server runs on. Windows' own does not read ahead this way."""
    with asyncio.Runner(
        loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector())
    ) as runner:
        runner.run(work)


@pytest.fixture(params=["h11", "httptools"])
def log(request: pytest.FixtureRequest, served_with: dict[str, Any]) -> Iterator[Written]:
    """The log of three requests on one connection: a large delivery, a probe and a crash."""
    inbox = Inbox()
    router = EventRouter()
    router.register("issues", RecordingHandler())
    app = create_app(settings=SETTINGS, event_router=router, queue=inbox)
    config = uvicorn.Config(
        app, host="127.0.0.1", port=0, http=request.param, lifespan="off", **served_with
    )
    server = uvicorn.Server(config)

    async def ask() -> None:
        serving = asyncio.create_task(server.serve())
        await until(lambda: server.started)
        port = server.servers[0].sockets[0].getsockname()[1]
        one_connection = httpx.Limits(max_connections=1, max_keepalive_connections=1)
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", limits=one_connection
        ) as client:
            await post(client, "issues", body=issue(1, padding=3_000_000), delivery="large-one")
            await client.get("/health/nothing-here")
            inbox.broken = True
            await post(client, "issues", body=issue(2), delivery="crashed-one")
        server.should_exit = True
        await serving

    with written() as lines:
        on_a_selector_loop(ask())
        yield lines


def the_access_line(log: Written, path: str, status: int) -> dict[str, Any]:
    (line,) = [
        line
        for line in log.lines
        if line["component"] == "uvicorn.access" and path in line["message"]
        if line["message"].endswith(f" {status}")
    ]
    return line


def test_each_line_is_about_its_own_request(log: Written) -> None:
    large = the_access_line(log, "/webhooks/github", 200)
    assert large["delivery_id"] == "large-one"
    assert (large["repository"], large["github_object"]) == ("octo/app", "#1")
    assert (large["event"], large["action"]) == ("issues", "opened")

    probe = the_access_line(log, "/health/nothing-here", 404)
    assert "delivery_id" not in probe, "it was given the delivery before it"

    crashed = the_access_line(log, "/webhooks/github", 500)
    assert (crashed["delivery_id"], crashed["github_object"]) == ("crashed-one", "#2")
    (trace,) = [line for line in log.lines if "the database said no" in line.get("exception", "")]
    assert trace["component"] == "uvicorn.error"
    assert trace["delivery_id"] == "crashed-one"
