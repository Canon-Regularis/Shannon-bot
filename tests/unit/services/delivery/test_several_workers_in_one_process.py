"""Several delivery workers behind one start and one stop. Issue #215.

Real workers over a stand-in for the queue, so what is held here is how they start, stop and die
together. That they share a real queue without breaking an item's order is held beside the queue,
in `test_one_items_deliveries_keep_their_order.py`.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Collection, Sequence
from datetime import UTC, datetime, timedelta

import pytest

from shannon.domain.enums import DeliveryStatus
from shannon.domain.json import JsonObject
from shannon.github.webhooks.events import WebhookOutcome
from shannon.services.delivery.queue import Delivery
from shannon.services.delivery.side_by_side import DeliveryWorkers
from shannon.services.delivery.worker import DeliveryWorker, WorkerSettings
from tests.support.waiting import until

PROMPTLY = 5
NEVER = timedelta(hours=1)
HELD_UNTIL = datetime(2026, 8, 11, 12, tzinfo=UTC)
LOGGER = "shannon.services.delivery.side_by_side"


class Broken(BaseException):
    """What gets past a worker's own `except Exception` and ends its loop."""


def a_delivery(number: int) -> Delivery:
    return Delivery(
        id=number,
        delivery_id=f"delivery-{number}",
        event_type="issues",
        payload={"action": "opened"},
        attempts=0,
        held_until=HELD_UNTIL,
    )


class Queue:
    """Hands out what it is given, one delivery a lease, and remembers what came of each."""

    def __init__(self, *deliveries: Delivery) -> None:
        self.waiting = list(deliveries)
        self.finished: list[int] = []
        self.released: list[int] = []
        self.pruned = 0
        self.release_fails = False

    async def lease(self, *, limit: int, lease_for: timedelta) -> Sequence[Delivery]:
        return (self.waiting.pop(0),) if self.waiting else ()

    async def release(self, deliveries: Sequence[Delivery]) -> Collection[int]:
        if self.release_fails:
            raise ConnectionError("the database went away")
        moved = [delivery.id for delivery in deliveries]
        self.released.extend(moved)
        return moved

    async def finish(self, delivery: Delivery, status: DeliveryStatus) -> None:
        self.finished.append(delivery.id)

    async def retry_later(self, delivery: Delivery, *, error: str, delay: timedelta) -> None: ...

    async def give_up(self, delivery: Delivery, *, error: str) -> None: ...

    async def prune(self, *, keep_for: timedelta) -> int:
        self.pruned += 1
        return 0


class Handler:
    """Holds every delivery until told how it ends, so the test decides what is in hand."""

    def __init__(self) -> None:
        self.in_hand: dict[int, asyncio.Future[None]] = {}

    async def dispatch(
        self, event: str, action: str | None, payload: JsonObject, arrived: int | None = None
    ) -> WebhookOutcome:
        assert arrived is not None
        self.in_hand[arrived] = asyncio.get_running_loop().create_future()
        await self.in_hand[arrived]
        return WebhookOutcome.PROCESSED


def workers_over(
    queue: Queue, handler: Handler, *, count: int = 2, gateway_wait: timedelta = NEVER
) -> DeliveryWorkers:
    settings = WorkerSettings(poll_interval=NEVER, gateway_wait=gateway_wait)
    return DeliveryWorkers(
        [DeliveryWorker(queue, handler, settings, sweeps=n == 0) for n in range(count)],
        gateway_wait=settings.gateway_wait,
    )


class Dies(DeliveryWorker):
    """A worker whose loop ends the way it is told to, whatever the queue holds."""

    def __init__(self, ending: BaseException | None) -> None:
        super().__init__(Queue(), Handler())
        self._ending = ending

    async def run_once(self) -> int:
        if self._ending is None:
            self.stop()
            return 1
        raise self._ending


def beside_one_that_dies(
    queue: Queue, handler: Handler, ending: BaseException | None
) -> DeliveryWorkers:
    healthy = DeliveryWorker(queue, handler, WorkerSettings(poll_interval=NEVER))
    return DeliveryWorkers([healthy, Dies(ending)], gateway_wait=NEVER)


async def test_each_takes_a_delivery_of_its_own() -> None:
    queue, handler = Queue(a_delivery(1), a_delivery(2), a_delivery(3)), Handler()
    workers = workers_over(queue, handler)

    running = asyncio.create_task(workers.run_forever())
    await until(lambda: len(handler.in_hand) == 2)
    handler.in_hand[2].set_result(None)
    await until(lambda: 3 in handler.in_hand)

    assert queue.finished == [2], "the second waited for the first"

    workers.stop()
    for number in (1, 3):
        handler.in_hand[number].set_result(None)
    await asyncio.wait_for(running, timeout=PROMPTLY)
    assert sorted(queue.finished) == [1, 2, 3]


async def test_only_one_of_them_clears_out_the_tables() -> None:
    queue = Queue()
    workers = workers_over(queue, Handler(), count=4)

    running = asyncio.create_task(workers.run_forever())
    await until(lambda: queue.pruned > 0)
    await asyncio.sleep(0)
    workers.stop()
    await asyncio.wait_for(running, timeout=PROMPTLY)

    assert queue.pruned == 1


class TestStopping:
    async def test_every_delivery_in_hand_is_finished(self) -> None:
        queue, handler = Queue(a_delivery(1), a_delivery(2)), Handler()
        workers = workers_over(queue, handler)
        running = asyncio.create_task(workers.run_forever())
        await until(lambda: len(handler.in_hand) == 2)

        workers.stop()
        handler.in_hand[1].set_result(None)
        await until(lambda: queue.finished == [1])
        assert not running.done(), "it did not wait for the other one"

        handler.in_hand[2].set_result(None)
        await asyncio.wait_for(running, timeout=PROMPTLY)
        assert queue.finished == [1, 2]
        assert queue.released == []

    async def test_a_stop_says_nothing_alarming(self, caplog: pytest.LogCaptureFixture) -> None:
        workers = workers_over(Queue(), Handler())
        running = asyncio.create_task(workers.run_forever())
        await asyncio.sleep(0)

        with caplog.at_level(logging.INFO, logger=LOGGER):
            workers.stop()
            await asyncio.wait_for(running, timeout=PROMPTLY)

        assert [record for record in caplog.records if record.name == LOGGER] == []

    async def test_a_cancel_hands_every_delivery_back_once(self) -> None:
        queue, handler = Queue(a_delivery(1), a_delivery(2)), Handler()
        running = asyncio.create_task(workers_over(queue, handler).run_forever())
        await until(lambda: len(handler.in_hand) == 2)

        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(running, timeout=PROMPTLY)

        assert sorted(queue.released) == [1, 2]
        assert queue.finished == []

    async def test_a_cancel_after_a_stop_hands_back_what_is_still_in_hand(self) -> None:
        """What shutdown does with a delivery that outlasts the grace."""
        queue, handler = Queue(a_delivery(1), a_delivery(2)), Handler()
        workers = workers_over(queue, handler)
        running = asyncio.create_task(workers.run_forever())
        await until(lambda: len(handler.in_hand) == 2)
        workers.stop()
        handler.in_hand[1].set_result(None)
        await until(lambda: queue.finished == [1])

        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(running, timeout=PROMPTLY)

        assert queue.released == [2]

    async def test_a_cancel_ends_them_though_the_database_is_away(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The failure to hand back took the place of the cancel, and the loop carried on."""
        queue, handler = Queue(a_delivery(1)), Handler()
        queue.release_fails = True
        running = asyncio.create_task(workers_over(queue, handler).run_forever())
        await until(lambda: len(handler.in_hand) == 1)

        with caplog.at_level(logging.ERROR):
            running.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(running, timeout=PROMPTLY)

        assert "could not hand back what a cancelled worker still held" in caplog.text


class TestWaitingForDiscord:
    async def test_it_is_waited_for_once(self) -> None:
        asked = 0
        queue, handler = Queue(a_delivery(1), a_delivery(2)), Handler()
        workers = workers_over(queue, handler)

        async def connected() -> None:
            nonlocal asked
            asked += 1
            assert handler.in_hand == {}

        running = asyncio.create_task(workers.run_forever(connected))
        await until(lambda: len(handler.in_hand) == 2)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running

        assert asked == 1

    async def test_a_stop_ends_the_wait_and_nothing_is_taken(self) -> None:
        queue, handler = Queue(a_delivery(1)), Handler()
        workers = workers_over(queue, handler)
        waiting = asyncio.Event()

        async def never() -> None:
            waiting.set()
            await asyncio.Event().wait()

        running = asyncio.create_task(workers.run_forever(never))
        await asyncio.wait_for(waiting.wait(), timeout=PROMPTLY)
        workers.stop()
        await asyncio.wait_for(running, timeout=PROMPTLY)

        assert handler.in_hand == {}

    async def test_they_go_ahead_without_it_once_the_wait_is_over(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The main process: a Discord that never answers must not take the queue with it."""
        queue, handler = Queue(a_delivery(1)), Handler()
        workers = workers_over(queue, handler, gateway_wait=timedelta(milliseconds=20))

        async def never() -> None:
            await asyncio.Event().wait()

        running = asyncio.create_task(workers.run_forever(never))
        await until(lambda: 1 in handler.in_hand)
        workers.stop()
        handler.in_hand[1].set_result(None)
        await asyncio.wait_for(running, timeout=PROMPTLY)

        assert caplog.text.count("working the queue without it") == 1

    async def test_a_bot_that_stopped_trying_is_reported(self) -> None:
        async def never_connects() -> None:
            raise RuntimeError("the Discord bot stopped before it ever connected")

        with pytest.raises(RuntimeError, match="before it ever connected"):
            await workers_over(Queue(), Handler()).run_forever(never_connects)


class TestWhenOneDies:
    async def test_the_other_finishes_first_and_then_the_error_is_raised(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        queue, handler = Queue(a_delivery(1), a_delivery(2)), Handler()
        workers = beside_one_that_dies(queue, handler, Broken("out of memory"))

        with caplog.at_level(logging.ERROR, logger=LOGGER):
            running = asyncio.create_task(workers.run_forever())
            await until(lambda: "stopping the others" in caplog.text)
            await until(lambda: 1 in handler.in_hand)

            assert "the delivery worker 2 died of Broken: out of memory" in caplog.text
            assert not running.done(), "the delivery in hand was not waited for"

            handler.in_hand[1].set_result(None)
            with pytest.raises(Broken, match="out of memory"):
                await asyncio.wait_for(running, timeout=PROMPTLY)

        assert queue.finished == [1]
        assert [delivery.id for delivery in queue.waiting] == [2], "it took another one"

    async def test_one_that_just_returns_ends_the_rest_too(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Nothing makes a worker do this. If one did, fewer would carry on without a word."""
        workers = beside_one_that_dies(Queue(), Handler(), None)

        with caplog.at_level(logging.ERROR, logger=LOGGER):
            await asyncio.wait_for(workers.run_forever(), timeout=PROMPTLY)

        assert "delivery worker 2 ended without an error, stopping the others" in caplog.text

    async def test_one_cancelled_by_nobody_is_a_failure_and_not_a_shutdown(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A cancel that leaks out of a library ends the task as cancelled, which the process
        reads as a stop it asked for: it would run on with no worker at all."""
        workers = beside_one_that_dies(Queue(), Handler(), asyncio.CancelledError())

        with (
            caplog.at_level(logging.ERROR, logger=LOGGER),
            pytest.raises(RuntimeError, match="delivery worker 2 was cancelled by nobody"),
        ):
            await asyncio.wait_for(workers.run_forever(), timeout=PROMPTLY)

        assert "was cancelled by nobody, stopping the others" in caplog.text
