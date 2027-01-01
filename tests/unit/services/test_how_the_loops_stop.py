"""How the delivery worker, the board poller, the transcript flusher and the reminder sender stop.

All four wait: for Discord, or for their next pass. A stop has to end either wait at once, and a
stop that comes first has to mean no pass at all. No database is behind any of them: each pass is
stood in for by a count, and the pass itself never yields, so once a test sees the count move the
loop has already gone on to its wait.

A wait a stop did not end is measured on `SkippingLoop`, whose clock skips every wait. It costs
the wait's whole length on that clock and no real time.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection, Coroutine, Sequence
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shannon.domain.enums import DeliveryStatus, Status
from shannon.domain.json import JsonObject
from shannon.domain.models import TrackedSnapshot
from shannon.github.errors import GitHubRateLimitError
from shannon.github.webhooks.events import WebhookOutcome
from shannon.services.delivery.queue import Delivery
from shannon.services.delivery.side_by_side import DeliveryWorkers
from shannon.services.delivery.worker import DeliveryWorker, WorkerSettings
from shannon.services.projects import ProjectPoller
from shannon.services.reminders.send import ReminderSender
from shannon.services.sync.items import SyncResult
from shannon.services.transcripts.flush import TranscriptFlusher
from shannon.services.transcripts.publish import TranscriptPublisher
from shannon.services.workflow import WorkflowOutcome
from tests.fakes.boards import FakeBoard
from tests.fakes.lead import FakeLead
from tests.fakes.threads import FakeThreadGateway
from tests.support.loops import SkippingLoop
from tests.support.waiting import until

# Far longer than any of them is ever given to stop in.
NEVER = timedelta(hours=1)
# How long a loop a stop has woken may take to end.
PROMPTLY = 2.0
# Never connected to: nothing here reaches the database, because every pass is stood in for.
NOWHERE: async_sessionmaker[AsyncSession] = async_sessionmaker()


def on_a_skipping_clock(scenario: Callable[[], Coroutine[Any, Any, None]]) -> None:
    with asyncio.Runner(loop_factory=SkippingLoop) as runner:
        runner.run(scenario())


class Passes:
    """A pass stood in for: counted, and answered without ever giving way to another task."""

    def __init__(self, *, fails_with: Exception | None = None) -> None:
        self.count = 0
        self._fails_with = fails_with

    async def __call__(self) -> int:
        self.count += 1
        if self._fails_with is not None and self.count == 1:
            raise self._fails_with
        return 0


class Gateway:
    """A wait for Discord that never ends, and remembers being cancelled."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.cancelled = False

    async def __call__(self) -> None:
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


async def connected() -> None:
    return None


async def stopped_while_waiting(
    run: Coroutine[Any, Any, None], stop: Callable[[], None], passes: Passes
) -> float:
    """How long, on the loop's clock, a loop takes to end once stopped inside its wait.

    The pass never yields, so once the count moves the loop is already parked in its wait.
    """
    task = asyncio.create_task(run)
    await until(lambda: passes.count == 1)
    clock = asyncio.get_running_loop().time
    started = clock()
    stop()
    await asyncio.wait({task}, timeout=NEVER.total_seconds())
    took = clock() - started
    await task
    assert passes.count == 1, "it ran another pass after being asked to stop"
    return took


async def never_connects() -> None:
    raise RuntimeError("the Discord bot stopped before it ever connected")


# The worker
# --------------------------------------------------------------------------------------------------


class Queue:
    """A queue that is always empty, and counts how often it was asked for a batch."""

    def __init__(self) -> None:
        self.leases = 0

    async def lease(self, *, limit: int, lease_for: timedelta) -> Sequence[Delivery]:
        self.leases += 1
        return ()

    async def release(self, deliveries: Sequence[Delivery]) -> Collection[int]:
        return ()

    async def finish(self, delivery: Delivery, status: DeliveryStatus) -> None: ...

    async def retry_later(self, delivery: Delivery, *, error: str, delay: timedelta) -> None: ...

    async def give_up(self, delivery: Delivery, *, error: str) -> None: ...

    async def prune(self, *, keep_for: timedelta) -> int:
        return 0


class Unrouted:
    async def dispatch(
        self, event: str, action: str | None, payload: JsonObject, arrived: int | None = None
    ) -> WebhookOutcome:
        raise AssertionError("the queue is empty, so nothing is dispatched")


def a_worker(queue: Queue) -> DeliveryWorker:
    return DeliveryWorker(queue, Unrouted(), WorkerSettings(poll_interval=NEVER))


class TestTheWorker:
    @pytest.mark.parametrize("ready", [None, connected], ids=["no gateway", "a gateway"])
    async def test_stopped_before_it_starts_it_leases_nothing(
        self, ready: Callable[[], Awaitable[None]] | None
    ) -> None:
        queue = Queue()
        worker = a_worker(queue)
        worker.stop()

        await asyncio.wait_for(worker.run_forever(ready), timeout=PROMPTLY)

        assert queue.leases == 0

    async def test_a_gateway_failure_and_a_stop_together_raise_the_failure(self) -> None:
        """Giving up quietly on a stop must not become giving up quietly on a failure."""
        queue = Queue()
        worker = a_worker(queue)
        worker.stop()

        with pytest.raises(RuntimeError, match="before it ever connected"):
            await asyncio.wait_for(worker.run_forever(never_connects), timeout=PROMPTLY)

        assert queue.leases == 0

    async def test_a_stop_during_the_gateway_wait_ends_it_and_says_so(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        queue = Queue()
        worker = a_worker(queue)
        gateway = Gateway()

        with caplog.at_level(logging.INFO, logger="shannon.services.delivery.worker"):
            task = asyncio.create_task(worker.run_forever(gateway))
            await asyncio.wait_for(gateway.started.wait(), timeout=PROMPTLY)
            worker.stop()
            await asyncio.wait_for(task, timeout=PROMPTLY)

        assert queue.leases == 0
        assert [
            (one.levelno, one.getMessage())
            for one in caplog.records
            if one.name == "shannon.services.delivery.worker"
        ] == [
            (logging.INFO, "waiting for Discord before working through the queue"),
            (logging.INFO, "asked to stop before Discord ever connected"),
        ]
        await until(lambda: gateway.cancelled)

    @pytest.mark.parametrize("several", [False, True], ids=["one", "as a process runs them"])
    def test_with_no_deadline_it_waits_for_as_long_as_the_gateway_takes(
        self, several: bool
    ) -> None:
        """Issue #215. A worker process has the main one beside it, which goes on handling what
        this one would only fail."""

        async def scenario() -> None:
            queue = Queue()
            settings = WorkerSettings(poll_interval=NEVER, gateway_wait=None)
            worker: DeliveryWorker | DeliveryWorkers
            worker = DeliveryWorker(queue, Unrouted(), settings)
            if several:
                worker = DeliveryWorkers([worker], gateway_wait=settings.gateway_wait)
            gateway = Gateway()
            loop = asyncio.get_running_loop()
            started = loop.time()
            loop.call_later(86_400, worker.stop)

            await worker.run_forever(gateway)

            assert loop.time() - started == pytest.approx(86_400)
            assert queue.leases == 0, "it went ahead without Discord"

        on_a_skipping_clock(scenario)


# The poller
# --------------------------------------------------------------------------------------------------


class Unsynced:
    async def sync(
        self,
        snapshot: TrackedSnapshot,
        *,
        settles_the_lock: bool = True,
        arrived: int | None = None,
        read_after: int | None = None,
    ) -> SyncResult:
        raise AssertionError("every pass is stood in for, so nothing is synced")


class Unmoved:
    async def set_status(
        self, *, thread_id: int, status: Status | None, column: str = "", acting: int | None = None
    ) -> WorkflowOutcome:
        raise AssertionError("every pass is stood in for, so nothing is moved")


def a_poller(
    passes: Passes,
    monkeypatch: pytest.MonkeyPatch,
    *,
    interval: float,
    lead: FakeLead | None = None,
) -> ProjectPoller:
    poller = ProjectPoller(
        NOWHERE,
        FakeBoard(),
        Unsynced(),
        Unmoved(),
        FakeThreadGateway(),
        lead or FakeLead(),
        interval=interval,
    )
    monkeypatch.setattr(poller, "run_once", passes)
    return poller


class TestThePoller:
    async def test_stopped_before_it_starts_it_reads_no_board(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        passes = Passes()
        poller = a_poller(passes, monkeypatch, interval=600.0)
        poller.stop()

        await asyncio.wait_for(poller.run_forever(), timeout=PROMPTLY)

        assert passes.count == 0

    def test_a_stop_ends_the_interval(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def scenario() -> None:
            passes = Passes()
            poller = a_poller(passes, monkeypatch, interval=600.0)

            assert await stopped_while_waiting(poller.run_forever(), poller.stop, passes) < 1

        on_a_skipping_clock(scenario)

    def test_a_stop_ends_a_rate_limit_wait(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Up to an hour, which is far past what a shutdown is given."""

        async def scenario() -> None:
            passes = Passes(fails_with=GitHubRateLimitError("spent", retry_after=3600))
            poller = a_poller(passes, monkeypatch, interval=0.01)

            assert await stopped_while_waiting(poller.run_forever(), poller.stop, passes) < 1

        on_a_skipping_clock(scenario)

    def test_a_stop_ends_the_wait_of_a_copy_that_stands_by(self) -> None:
        """Issue #214. It waits the interval between tries like any other pass."""

        async def scenario() -> None:
            lead = FakeLead(leads=False)
            poller = ProjectPoller(
                NOWHERE,
                FakeBoard(),
                Unsynced(),
                Unmoved(),
                FakeThreadGateway(),
                lead,
                interval=600.0,
            )
            task = asyncio.create_task(poller.run_forever())
            await until(lambda: lead.taken == 1)
            clock = asyncio.get_running_loop().time
            started = clock()

            poller.stop()
            await task

            assert clock() - started < 1
            assert lead.taken == 1, "it stood for the lead again after being asked to stop"

        on_a_skipping_clock(scenario)

    async def test_the_lead_is_given_back_when_it_stops(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lead = FakeLead()
        passes = Passes()
        poller = a_poller(passes, monkeypatch, interval=600.0, lead=lead)
        task = asyncio.create_task(poller.run_forever())
        await until(lambda: passes.count == 1)
        assert lead.given_back == 0

        poller.stop()
        await asyncio.wait_for(task, timeout=PROMPTLY)

        assert lead.given_back == 1

    async def test_the_lead_is_given_back_when_it_is_cancelled(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lead = FakeLead()
        passes = Passes()
        task = asyncio.create_task(
            a_poller(passes, monkeypatch, interval=600.0, lead=lead).run_forever()
        )
        await until(lambda: passes.count == 1)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert lead.given_back == 1

    def test_it_says_it_is_stopping_once_asked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        poller = a_poller(Passes(), monkeypatch, interval=600.0)
        assert poller.stopping is False

        poller.stop()

        assert poller.stopping is True


# The flusher
# --------------------------------------------------------------------------------------------------


class Uncommented:
    async def add_comment(self, owner: str, name: str, number: int, body: str) -> None:
        raise AssertionError("every pass is stood in for, so nothing is published")


def a_flusher(passes: Passes, monkeypatch: pytest.MonkeyPatch) -> TranscriptFlusher:
    flusher = TranscriptFlusher(
        NOWHERE,
        TranscriptPublisher(Uncommented()),
        FakeThreadGateway(),
        quiet_gap=NEVER,
        tick=NEVER,
        held_through_outage=NEVER,
    )
    monkeypatch.setattr(flusher, "flush_once", passes)
    return flusher


class TestTheFlusher:
    async def test_stopped_before_it_starts_it_asks_for_nothing_pending(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        passes = Passes()
        flusher = a_flusher(passes, monkeypatch)
        flusher.stop()

        await asyncio.wait_for(flusher.run_forever(), timeout=PROMPTLY)

        assert passes.count == 0

    def test_a_stop_ends_the_tick(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Shutdown asks rather than cancels, so a tick measured in minutes would hold it there."""

        async def scenario() -> None:
            passes = Passes()
            flusher = a_flusher(passes, monkeypatch)

            assert await stopped_while_waiting(flusher.run_forever(), flusher.stop, passes) < 1

        on_a_skipping_clock(scenario)


# The sender
# --------------------------------------------------------------------------------------------------


class Unshut:
    async def after_posting_in(self, *, channel_id: int) -> None:
        raise AssertionError("every pass is stood in for, so nothing is posted")


def a_sender(passes: Passes, monkeypatch: pytest.MonkeyPatch) -> ReminderSender:
    sender = ReminderSender(NOWHERE, FakeThreadGateway(), Unshut(), tick=NEVER)
    monkeypatch.setattr(sender, "send_due", passes)
    return sender


class TestTheSender:
    async def test_stopped_before_it_starts_it_claims_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        passes = Passes()
        sender = a_sender(passes, monkeypatch)
        sender.stop()

        await asyncio.wait_for(sender.run_forever(connected), timeout=PROMPTLY)

        assert passes.count == 0

    def test_a_stop_ends_the_tick(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def scenario() -> None:
            passes = Passes()
            sender = a_sender(passes, monkeypatch)

            took = await stopped_while_waiting(sender.run_forever(connected), sender.stop, passes)
            assert took < 1

        on_a_skipping_clock(scenario)

    async def test_a_gateway_failure_and_a_stop_together_raise_the_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        passes = Passes()
        sender = a_sender(passes, monkeypatch)
        sender.stop()

        with pytest.raises(RuntimeError, match="before it ever connected"):
            await asyncio.wait_for(sender.run_forever(never_connects), timeout=PROMPTLY)

        assert passes.count == 0

    def test_it_waits_for_the_gateway_past_the_workers_deadline_and_ends_on_a_stop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No deadline, unlike the worker's: nothing can be posted while the gateway is down, so
        going ahead without it would only spend every overdue reminder's attempts on refusals."""
        gateway_wait = WorkerSettings().gateway_wait
        assert gateway_wait is not None
        deadline = gateway_wait.total_seconds()

        async def scenario() -> None:
            passes = Passes()
            sender = a_sender(passes, monkeypatch)
            gateway = Gateway()
            loop = asyncio.get_running_loop()
            started = loop.time()
            loop.call_later(deadline + 1, sender.stop)

            await asyncio.wait_for(sender.run_forever(gateway), timeout=NEVER.total_seconds())

            assert loop.time() - started == pytest.approx(deadline + 1)
            assert passes.count == 0, "it went ahead without Discord"
            await until(lambda: gateway.cancelled)

        on_a_skipping_clock(scenario)
