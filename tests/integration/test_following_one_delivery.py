"""One search for a delivery's id finds everything that became of it. Issue #216.

Through the real route, queue and worker, and read from the log as it is written out.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from shannon.discord_bot.errors import DiscordPermissionError, SignedOutError
from shannon.domain.enums import DeliveryStatus
from shannon.github.webhooks.events import WebhookOutcome
from shannon.github.webhooks.router import EventRouter
from shannon.services.delivery.queue import Delivery, WebhookDeliveryQueue
from shannon.services.delivery.side_by_side import DeliveryWorkers
from shannon.services.delivery.worker import DeliveryWorker, WorkerSettings
from tests.fakes.threads import FakeThreadGateway
from tests.support import github_payloads as payloads
from tests.support.log_lines import Written, written
from tests.support.signing import post
from tests.support.stack import DeliveryClient, registered_stack
from tests.support.waiting import until

pytestmark = pytest.mark.integration

ID = "7c1e0a52-58b5-11ef-9d3c-0242ac120002"
WORKER = "shannon.services.delivery.worker"


@pytest.fixture
async def client(
    db_engine: AsyncEngine, db_session: AsyncSession, threads: FakeThreadGateway
) -> AsyncIterator[DeliveryClient]:
    async with registered_stack(db_engine, db_session, threads) as http_client:
        yield http_client


class Handler:
    """Does whatever it is told to for each delivery in turn, and then works."""

    def __init__(self, *errors: BaseException) -> None:
        self._errors = list(errors)
        self.started = asyncio.Event()

    async def __call__(
        self, action: str, payload: Mapping[str, Any], arrived: int | None = None
    ) -> WebhookOutcome:
        self.started.set()
        if self._errors:
            raise self._errors.pop(0)
        return WebhookOutcome.PROCESSED


class Hangs(Handler):
    async def __call__(
        self, action: str, payload: Mapping[str, Any], arrived: int | None = None
    ) -> WebhookOutcome:
        self.started.set()
        await asyncio.Event().wait()
        raise AssertionError("nothing ends this but a cancel")


def working(queue: WebhookDeliveryQueue, handler: Handler, **settings: Any) -> DeliveryWorkers:
    router = EventRouter()
    router.register("issues", handler)
    settings = {"poll_interval": timedelta(milliseconds=5), **settings}
    return DeliveryWorkers(
        [DeliveryWorker(queue, router, WorkerSettings(**settings))],
        gateway_wait=None,
        process="worker@box",
    )


async def worked_until(log: Written, words: str, workers: DeliveryWorkers) -> None:
    """Run the workers until the log has said something, and then stop them."""
    running = asyncio.create_task(workers.run_forever())
    await until(lambda: words in log.text)
    workers.stop()
    await asyncio.wait_for(running, timeout=5)


def about(log: Written, delivery: str = ID) -> list[dict[str, Any]]:
    """Ours and the server's. The client these tests post with runs in here too, and says so."""
    return [
        line
        for line in log.lines
        if line.get("delivery_id") == delivery and line["component"] != "httpx"
    ]


async def test_from_the_webhook_to_the_thread(client: DeliveryClient) -> None:
    with written() as log:
        # A task of its own, as uvicorn gives each request.
        await asyncio.create_task(
            post(client, "issues", payloads.issue_event("opened"), delivery=ID)
        )
        assert await client.worker.run_once() == 1

    lines = about(log)
    said = [line["message"] for line in lines]
    assert said[0].startswith("webhook issues.opened")
    assert said[1].startswith("started delivery")
    assert said[-1].startswith("handled delivery")
    assert said[-1].endswith("s: processed")
    assert len({(line["repository"], line["github_object"]) for line in lines}) == 1
    assert {(line["event"], line["action"]) for line in lines} == {("issues", "opened")}
    assert {line.get("attempt") for line in lines[1:]} == {1}
    # The services in between say what they did without being told which delivery it was for.
    assert {line["component"] for line in lines} > {"shannon.api.routes.webhooks", WORKER}


class TestWhenItDoesNotGoWell:
    @pytest.fixture
    async def waiting(self, queue: WebhookDeliveryQueue) -> WebhookDeliveryQueue:
        await queue.enqueue(ID, "issues", payloads.issue_event("opened"))
        return queue

    async def test_a_retry_and_the_attempt_after_it(self, waiting: WebhookDeliveryQueue) -> None:
        workers = working(
            waiting, Handler(RuntimeError("discord is down")), first_backoff=timedelta(0)
        )
        with written() as log:
            await worked_until(log, "handled delivery", workers)

        said = {
            words: line["attempt"]
            for line in about(log)
            for words in ("retrying in", "handled delivery")
            if words in line["message"]
        }
        assert said == {"retrying in": 1, "handled delivery": 2}
        assert {line["worker"] for line in about(log)} == {"worker@box/1"}

    async def test_giving_up(self, waiting: WebhookDeliveryQueue) -> None:
        workers = working(waiting, Handler(RuntimeError("no")), max_attempts=1)
        with written() as log:
            await worked_until(log, "giving up on delivery", workers)

        assert [line["level"] for line in about(log)] == ["INFO", "ERROR"]

    async def test_one_that_cannot_be_handled(self, waiting: WebhookDeliveryQueue) -> None:
        workers = working(waiting, Handler(DiscordPermissionError("not in that channel")))
        with written() as log:
            await worked_until(log, "cannot be handled", workers)

        assert about(log)[-1]["message"].endswith("cannot be handled: not in that channel")

    async def test_one_handed_back_for_a_token_that_was_reset(
        self, waiting: WebhookDeliveryQueue
    ) -> None:
        workers = working(
            waiting, Handler(SignedOutError("signed out")), poll_interval=timedelta(hours=1)
        )
        with written() as log:
            await worked_until(log, "handed a delivery back", workers)

        said = [line["message"] for line in about(log)]
        assert "handed a delivery back: signed out" in said
        assert any(line.startswith("handed delivery") for line in said)

    async def test_one_cut_off_by_a_cancel(self, waiting: WebhookDeliveryQueue) -> None:
        handler = Hangs()
        with written() as log:
            running = asyncio.create_task(working(waiting, handler).run_forever())
            await asyncio.wait_for(handler.started.wait(), timeout=5)
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)

        said = [line["message"] for line in about(log)]
        assert said[0].startswith("started delivery")
        assert said[-1].startswith("handed delivery")

    async def test_each_of_a_batch_handed_back_says_so_itself(
        self, waiting: WebhookDeliveryQueue
    ) -> None:
        await waiting.enqueue("another", "push", {"repository": {"full_name": "octo/other"}})
        handler = Hangs()
        with written() as log:
            running = asyncio.create_task(working(waiting, handler, batch_size=2).run_forever())
            await asyncio.wait_for(handler.started.wait(), timeout=5)
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)

        (other,) = about(log, "another")
        assert other["message"].startswith(
            "handed delivery another (push octo/other) back to the queue"
        )
        assert other["repository"] == "octo/other"
        assert "github_object" not in other, "it was given the number of the one in hand"
        assert "action" not in other

    async def test_an_outcome_that_could_not_be_written(
        self, waiting: WebhookDeliveryQueue, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def fails(delivery: Delivery, status: DeliveryStatus) -> None:
            raise ConnectionError("the database went away")

        monkeypatch.setattr(waiting, "finish", fails)
        workers = working(waiting, Handler(), poll_interval=timedelta(hours=1))
        with written() as log:
            await worked_until(log, "carrying on", workers)

        said = [line["message"] for line in about(log)]
        assert any("may not have been recorded: ConnectionError" in line for line in said)
        assert said[-1].startswith("handed delivery")

    async def test_a_lease_that_ran_out_meanwhile(self, waiting: WebhookDeliveryQueue) -> None:
        class Outlives(Handler):
            async def __call__(self, *args: Any, **kwargs: Any) -> WebhookOutcome:
                # What another worker does once the lease has run out.
                await waiting.lease(limit=1, lease_for=timedelta(minutes=5))
                return WebhookOutcome.PROCESSED

        workers = working(waiting, Outlives(), lease=timedelta(0))
        with written() as log:
            await worked_until(log, "no longer held by this worker", workers)

        assert "no longer held by this worker" in about(log)[-1]["message"]

    async def test_one_whose_outcome_was_written_after_all(
        self, waiting: WebhookDeliveryQueue, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The answer was lost and not the write, so it is not back in the queue at all."""
        finish = waiting.finish

        async def written_and_then_cut_off(delivery: Delivery, status: DeliveryStatus) -> None:
            await finish(delivery, status)
            raise ConnectionError("the database went away")

        monkeypatch.setattr(waiting, "finish", written_and_then_cut_off)
        workers = working(waiting, Handler(), poll_interval=timedelta(hours=1))
        with written() as log:
            await worked_until(log, "carrying on", workers)

        assert about(log)[-1]["message"].endswith(
            "was not held any more, so nothing was handed back"
        )
