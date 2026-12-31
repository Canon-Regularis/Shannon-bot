from __future__ import annotations

import logging
from typing import TypedDict, Unpack

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from shannon.api.app import create_app
from shannon.config import Settings
from tests.fakes.liveness import FakeLiveness


class SettingsOverrides(TypedDict, total=False):
    """The settings a test here may set. One left out keeps its default in `Settings`."""

    build: str


def client_with(liveness: object | None, **overrides: Unpack[SettingsOverrides]) -> AsyncClient:
    """Overrides passed through rather than named with defaults of their own.

    `build` has a default in `Settings` and giving this one to match would mean every test that
    reads it back is asserting the value written here. Which is what happened: changing the real
    default to an empty string went green.
    """
    app = create_app(settings=Settings(github_webhook_secret=SecretStr("x"), **overrides))
    app.state.liveness = liveness
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_a_working_process_reports_healthy() -> None:
    async with client_with(FakeLiveness()) as client:
        response = await client.get("/health")

    assert response.status_code == 200
    assert response.json() == {
        "healthy": True,
        "database": True,
        "worker": True,
        "bot": True,
        "poller": True,
        "flusher": True,
        "reminders": True,
        "role": "main",
        "version": "unknown",
    }


async def test_a_dead_board_poller_is_reported_without_failing_the_check(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The first of the three things here that are said without being counted.

    This process is still doing its job without the board: webhooks arrive, threads are written,
    and only board movement stops. Failing the check would have an orchestrator restart a working
    process and throw away whatever the worker had in hand.

    Saying nothing is the other mistake and the one this exists to stop. Nothing is wired to halt
    the process when the poller dies, so it goes with one line in the log and everything afterwards
    answers that all is well.
    """
    with caplog.at_level(logging.WARNING, logger="shannon.api.routes.health"):
        async with client_with(FakeLiveness(poller=False)) as client:
            response = await client.get("/health")

    assert response.status_code == 200
    assert response.json()["healthy"] is True, "a dead board restarted a working process"
    assert response.json()["poller"] is False, "a dead board was not reported at all"
    assert "the board is no longer being read" in caplog.text


async def test_a_dead_transcript_flusher_is_reported_without_failing_the_check(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The second thing said without being counted, and its own line rather than folded into the
    board's: they fail for unrelated reasons and mean unrelated things. Issue #103.

    Not counted because the rest of the process is unharmed. Webhooks arrive, threads are written,
    and capture itself carries on into the table, so what is held there is published by the next
    process with a working flusher. Restarting over this would throw away a working worker's batch
    to fix something that is already waiting patiently.

    Said at all because nothing halts the process when this task dies, so without a line here it
    goes with one log entry while what people said piles up in a table for ever.
    """
    with caplog.at_level(logging.WARNING, logger="shannon.api.routes.health"):
        async with client_with(FakeLiveness(flusher=False)) as client:
            response = await client.get("/health")

    assert response.status_code == 200
    assert response.json()["healthy"] is True, "a dead flusher restarted a working process"
    assert response.json()["flusher"] is False, "a dead flusher was not reported at all"
    assert "captured conversations are no longer being published" in caplog.text


async def test_an_unhealthy_process_does_not_also_complain_about_the_flusher(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One line about what is actually wrong. A process whose database has gone reports that; the
    flusher being down as well is a consequence, not a second thing to go and look at."""
    with caplog.at_level(logging.WARNING, logger="shannon.api.routes.health"):
        async with client_with(FakeLiveness(database=False, flusher=False)) as client:
            response = await client.get("/health")

    assert response.status_code == 503
    assert response.json()["flusher"] is False
    assert "captured conversations are no longer being published" not in caplog.text


async def test_an_unhealthy_process_does_not_also_complain_about_the_board(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The same rule for the board as for the flusher and the reminder sender (#266)."""
    with caplog.at_level(logging.WARNING, logger="shannon.api.routes.health"):
        async with client_with(FakeLiveness(bot=False, poller=False)) as client:
            response = await client.get("/health")

    assert response.status_code == 503
    assert response.json()["poller"] is False
    assert "the board is no longer being read" not in caplog.text


async def test_a_dead_reminder_sender_is_reported_without_failing_the_check(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The third thing said without being counted, for the flusher's reasons. Issue #229.

    Webhooks still arrive and threads are still written, and a reminder not sent waits in its table
    for the next process with a working sender, so restarting over it would throw away a working
    worker's batch. Said at all, and in a line of its own, because nothing halts the process when
    the sender dies and a reminder that never arrives says nothing to anybody.
    """
    with caplog.at_level(logging.WARNING, logger="shannon.api.routes.health"):
        async with client_with(FakeLiveness(reminders=False)) as client:
            response = await client.get("/health")

    assert response.status_code == 200
    assert response.json()["healthy"] is True, "a dead sender restarted a working process"
    assert response.json()["reminders"] is False, "a dead sender was not reported at all"
    assert "reminders are no longer being sent" in caplog.text


async def test_an_unhealthy_process_does_not_also_complain_about_reminders(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="shannon.api.routes.health"):
        async with client_with(FakeLiveness(worker=False, reminders=False)) as client:
            response = await client.get("/health")

    assert response.status_code == 503
    assert response.json()["reminders"] is False
    assert "reminders are no longer being sent" not in caplog.text


async def test_a_dead_worker_makes_the_process_unhealthy(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The whole point: the port is open and deliveries are accepted, but nothing acts on them.

    The log line is the one that says which of the counted checks failed, so it is pinned too.
    """
    with caplog.at_level(logging.WARNING, logger="shannon.api.routes.health"):
        async with client_with(FakeLiveness(worker=False)) as client:
            response = await client.get("/health")

    assert response.status_code == 503
    assert response.json()["worker"] is False
    assert (
        "shannon.api.routes.health",
        logging.WARNING,
        "reporting unhealthy: database=True worker=False bot=True",
    ) in caplog.record_tuples


async def test_an_unreachable_database_makes_the_process_unhealthy() -> None:
    async with client_with(FakeLiveness(database=False)) as client:
        response = await client.get("/health")

    assert response.status_code == 503
    assert response.json()["database"] is False


async def test_with_nothing_wired_in_it_only_claims_to_be_listening() -> None:
    """How the route-level tests run. Claiming more than it knows would be worse than useless."""
    async with client_with(None) as client:
        response = await client.get("/health")

    assert response.status_code == 200
    assert response.json() == {
        "healthy": True,
        "database": True,
        "worker": True,
        "bot": True,
        "poller": True,
        "flusher": True,
        "reminders": True,
        "role": "main",
        "version": "unknown",
    }


async def test_a_worker_process_says_what_it_does_not_run(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Issue #215. True would say boards are read here and False that they stopped being, and
    either sends somebody to the wrong process."""
    worker = FakeLiveness(poller=None, flusher=None, reminders=None, role="worker")

    with caplog.at_level(logging.WARNING, logger="shannon.api.routes.health"):
        async with client_with(worker) as client:
            response = await client.get("/health")

    assert response.status_code == 200
    assert response.json() == {
        "healthy": True,
        "database": True,
        "worker": True,
        "bot": True,
        "poller": None,
        "flusher": None,
        "reminders": None,
        "role": "worker",
        "version": "unknown",
    }
    assert caplog.records == []


class TestWhichBuildIsAnswering:
    """The question `/health` could not answer, and the reason this field exists.

    A change that was merged and never deployed and a change that does not work look the same
    from outside: the thread renders without it either way. Telling them apart meant getting onto
    the box, and key auth was never set up on that one.
    """

    async def test_the_stamped_commit_is_reported(self) -> None:
        async with client_with(FakeLiveness(), build="e261061") as client:
            response = await client.get("/health")

        assert response.json()["version"] == "e261061"

    async def test_an_unstamped_image_says_so_rather_than_nothing(self) -> None:
        """An empty string reads as a bug in the reporting. `unknown` reads as what it is, which
        is an image somebody built on their laptop."""
        async with client_with(FakeLiveness()) as client:
            response = await client.get("/health")

        assert response.json()["version"] == "unknown"

    async def test_a_process_with_nothing_wired_in_still_says_which_build_it_is(self) -> None:
        """The route's other return, which claims the least it can about everything else. Which
        commit is running is not something it needs a worker to be able to say."""
        async with client_with(None, build="e261061") as client:
            response = await client.get("/health")

        assert response.json()["version"] == "e261061"

    async def test_an_unhealthy_process_still_says_which_build_it_is(self) -> None:
        """The answer is wanted most when something is wrong, and 503 takes the other return."""
        async with client_with(FakeLiveness(worker=False), build="e261061") as client:
            response = await client.get("/health")

        assert response.status_code == 503
        assert response.json()["version"] == "e261061"


async def test_a_dead_gateway_makes_the_process_unhealthy() -> None:
    """The worker only waits for the bot once, so a gateway that dies later leaves it leasing.

    Reporting only the worker would call that healthy while every Discord call fails.
    """
    async with client_with(FakeLiveness(bot=False)) as client:
        response = await client.get("/health")

    assert response.status_code == 503
    assert response.json()["bot"] is False
    assert response.json()["worker"] is True
