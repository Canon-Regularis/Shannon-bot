"""What a worker process starts, and what ends it. Issue #215.

Stand-ins that write what happened to them into one list, as in `test_lifespan_order.py`. The real
client and the real queue are in `tests/integration/test_a_worker_process.py`.
"""

from __future__ import annotations

import asyncio
from contextlib import AbstractAsyncContextManager

import pytest
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from shannon.config import Settings
from shannon.runtime import worker_lifespan as worker_lifespan_module
from shannon.runtime.liveness import ProcessLiveness
from shannon.runtime.worker_lifespan import build_worker_lifespan
from shannon.services.stopping import ReadyCheck
from tests.support.waiting import until

# Never connected to: building an engine opens nothing, and the startup check is stood in for.
NOWHERE = "postgresql+asyncpg://nobody:nobody@127.0.0.1:1/nothing"


class Client:
    """Signs in when the test says so, and runs until it is closed or signed out."""

    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.token: str | None = None
        self.signed_in = asyncio.Event()
        self.over = asyncio.Event()
        self.error: Exception | None = None

    async def start(self, token: str) -> None:
        self.token = token
        self.events.append("signing in")
        await self.over.wait()
        if self.error is not None:
            raise self.error

    async def wait_until_ready(self) -> None:
        await self.signed_in.wait()

    def gateway_is_up(self) -> bool:
        return self.signed_in.is_set()

    def dies(self, error: Exception) -> None:
        self.error = error
        self.over.set()

    async def close(self) -> None:
        self.events.append("client closed")
        self.over.set()


class Workers:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.over = asyncio.Event()
        self.error: Exception | None = None

    async def run_forever(self, wait_for_ready: ReadyCheck | None = None) -> None:
        assert wait_for_ready is not None, "the workers were not told to wait for Discord"
        await wait_for_ready()
        self.events.append("working")
        await self.over.wait()
        self.events.append("workers ended")
        if self.error is not None:
            raise self.error

    def stop(self) -> None:
        self.events.append("workers asked to stop")
        self.over.set()


class Process:
    def __init__(self) -> None:
        self.events: list[str] = []
        self.client = Client(self.events)
        self.workers = Workers(self.events)
        self.engine = create_async_engine(NOWHERE)
        self.app = FastAPI()
        self.halts = 0

    async def aclose(self) -> None:
        self.events.append("container closed")

    def halt(self) -> None:
        self.halts += 1

    @property
    def liveness(self) -> ProcessLiveness:
        liveness = self.app.state.liveness
        assert isinstance(liveness, ProcessLiveness)
        return liveness

    def lifespan(self) -> AbstractAsyncContextManager[None]:
        settings = Settings(
            github_webhook_secret=SecretStr("x"), discord_token=SecretStr("a-token")
        )
        return build_worker_lifespan(self.client, self, settings, self.halt)(self.app)


@pytest.fixture
def process(monkeypatch: pytest.MonkeyPatch) -> Process:
    async def answers(engine: AsyncEngine) -> None:
        return None

    monkeypatch.setattr(worker_lifespan_module, "prove_the_database", answers)
    return Process()


async def test_it_works_once_signed_in_and_stops_in_order(process: Process) -> None:
    async with process.lifespan():
        await until(lambda: process.client.token is not None)
        assert process.events == ["signing in"], "it took deliveries before it was signed in"
        assert process.client.token == "a-token"

        process.client.signed_in.set()
        await until(lambda: "working" in process.events)

    # The last delivery may still have to reach Discord and the database, so each outlives it.
    assert process.events == [
        "signing in",
        "working",
        "workers asked to stop",
        "workers ended",
        "client closed",
        "container closed",
    ]
    assert process.halts == 0


async def test_it_reports_what_it_runs_and_nothing_else(process: Process) -> None:
    async with process.lifespan():
        assert process.liveness.role == "worker"
        assert process.liveness.bot_connected() is False
        assert process.liveness.worker_running() is True
        assert process.liveness.poller_running() is None
        assert process.liveness.flusher_running() is None
        assert process.liveness.reminders_running() is None

        process.client.signed_in.set()
        assert process.liveness.bot_connected() is True


async def test_being_signed_out_stops_the_process(process: Process) -> None:
    async with process.lifespan():
        process.client.signed_in.set()
        await until(lambda: "working" in process.events)

        process.client.dies(RuntimeError("the token was reset"))
        await until(lambda: process.halts == 1)

        assert process.liveness.bot_connected() is False


async def test_a_sign_in_that_fails_stops_the_process_with_nothing_taken(
    process: Process, caplog: pytest.LogCaptureFixture
) -> None:
    async with process.lifespan():
        process.client.dies(RuntimeError("improper token"))
        # Once for the client, and once for the workers that were waiting for it.
        await until(lambda: process.halts == 2)

    assert "working" not in process.events
    assert "the Discord client stopped: improper token" in caplog.text


async def test_workers_that_die_stop_the_process(process: Process) -> None:
    async with process.lifespan():
        process.client.signed_in.set()
        process.workers.error = RuntimeError("they fell over")
        process.workers.over.set()

        await until(lambda: process.halts == 1)
        assert process.liveness.worker_running() is False


async def test_a_database_it_cannot_reach_stops_it_before_it_signs_in(
    process: Process, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refuses(engine: AsyncEngine) -> None:
        raise ConnectionRefusedError

    monkeypatch.setattr(worker_lifespan_module, "prove_the_database", refuses)

    with pytest.raises(ConnectionRefusedError):
        async with process.lifespan():
            raise AssertionError("it started")

    assert process.events == []
