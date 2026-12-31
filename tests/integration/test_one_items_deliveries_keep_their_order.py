"""One item's deliveries are handled in the order they arrived, however many workers there are.

Issue #215. The lease never gave one delivery to two workers, and that was all it promised. Two
deliveries about one pull request could go to two workers, and the later one finish first: a
comment handled before its item is there is ignored for good.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from shannon.db import locks
from shannon.db.models import MirroredNote, Repository, WebhookEvent
from shannon.db.stores.webhook_events import WebhookEventStore
from shannon.domain.enums import DeliveryStatus
from shannon.github.webhooks.events import WebhookOutcome
from shannon.services.delivery.queue import Delivery, WebhookDeliveryQueue
from shannon.services.delivery.side_by_side import DeliveryWorkers
from shannon.services.delivery.worker import DeliveryWorker, WorkerSettings
from tests.fakes.threads import FakeThreadGateway
from tests.support import github_payloads as payloads
from tests.support.db import blocked_on_a_row
from tests.support.signing import post
from tests.support.stack import build_http_client, build_stack
from tests.support.waiting import until

pytestmark = pytest.mark.integration

LEASE = timedelta(minutes=5)


def about(number: int, *, repository: int = 1) -> dict[str, Any]:
    return {"action": "edited", "repository": {"id": repository}, "issue": {"number": number}}


async def lease(queue: WebhookDeliveryQueue, limit: int = 10) -> list[str]:
    return ids(await queue.lease(limit=limit, lease_for=LEASE))


def ids(deliveries: Sequence[Delivery]) -> list[str]:
    return [delivery.delivery_id for delivery in deliveries]


async def change(session: AsyncSession, delivery_id: str, **values: Any) -> None:
    await session.execute(
        update(WebhookEvent).where(WebhookEvent.github_delivery_id == delivery_id).values(**values)
    )
    await session.commit()


class TestWhatALeaseLeavesAlone:
    async def test_a_second_worker_goes_past_an_item_the_first_one_has(
        self, queue: WebhookDeliveryQueue
    ) -> None:
        await queue.enqueue("a-1", "issues", about(1))
        await queue.enqueue("a-2", "issues", about(1))
        await queue.enqueue("b-1", "issues", about(2))

        assert await lease(queue, limit=1) == ["a-1"]
        assert await lease(queue) == ["b-1"]

    async def test_the_rest_follow_once_the_first_is_finished(
        self, queue: WebhookDeliveryQueue
    ) -> None:
        await queue.enqueue("a-1", "issues", about(1))
        await queue.enqueue("a-2", "issues", about(1))
        [first] = await queue.lease(limit=1, lease_for=LEASE)
        assert await lease(queue) == []

        await queue.finish(first, DeliveryStatus.PROCESSED)

        assert await lease(queue) == ["a-2"]

    async def test_one_worker_still_takes_a_whole_burst_in_order(
        self, queue: WebhookDeliveryQueue
    ) -> None:
        """It handles them one at a time, so nothing about them needs a lease each."""
        for name, number in (("a-1", 1), ("a-2", 1), ("b-1", 2), ("a-3", 1)):
            await queue.enqueue(name, "issues", about(number))

        assert await lease(queue) == ["a-1", "a-2", "b-1", "a-3"]

    async def test_a_comment_waits_for_the_pull_request_it_is_on(
        self, queue: WebhookDeliveryQueue
    ) -> None:
        """Different events, and GitHub names the pull request as an issue on the second."""
        comment = payloads.issue_comment_event(on=payloads.pull_request_as_issue())
        await queue.enqueue("opened", "pull_request", payloads.pull_request_event("opened"))
        await queue.enqueue("comment", "issue_comment", comment)

        assert await lease(queue, limit=1) == ["opened"]
        assert await lease(queue) == []

    async def test_the_same_number_in_two_repositories_is_two_items(
        self, queue: WebhookDeliveryQueue
    ) -> None:
        await queue.enqueue("here", "issues", about(5, repository=1))
        await queue.enqueue("there", "issues", about(5, repository=2))

        assert await lease(queue, limit=1) == ["here"]
        assert await lease(queue) == ["there"]

    async def test_deliveries_about_nothing_hold_nothing_up(
        self, queue: WebhookDeliveryQueue, db_session: AsyncSession
    ) -> None:
        """What every row stored before the column is. They are leased as they always were, while
        another worker holds one that does say as well."""
        await queue.enqueue("held", "issues", about(2))
        assert await lease(queue) == ["held"]
        for name in ("old-1", "old-2"):
            await queue.enqueue(name, "issues", about(1))
            await change(db_session, name, subject=None)
        await queue.enqueue("new", "issues", about(1))

        assert await lease(queue, limit=1) == ["old-1"]
        assert await lease(queue) == ["old-2", "new"]


class TestAfterAFailure:
    async def test_a_delivery_waiting_to_be_retried_holds_nothing_up(
        self, queue: WebhookDeliveryQueue
    ) -> None:
        """The wait grows to a quarter of an hour, and an item cannot stand still for it."""
        await queue.enqueue("a-1", "issues", about(1))
        await queue.enqueue("a-2", "issues", about(1))
        [first] = await queue.lease(limit=1, lease_for=LEASE)
        await queue.retry_later(first, error="discord is down", delay=timedelta(minutes=5))

        assert await lease(queue) == ["a-2"]

    async def test_a_dead_workers_delivery_goes_before_the_ones_behind_it(
        self, queue: WebhookDeliveryQueue, db_session: AsyncSession
    ) -> None:
        await queue.enqueue("a-1", "issues", about(1))
        await queue.enqueue("a-2", "issues", about(1))
        assert await lease(queue, limit=1) == ["a-1"]
        assert await lease(queue) == [], "it went ahead of a worker that may still be alive"

        await change(db_session, "a-1", locked_until=datetime.now(tz=UTC) - timedelta(minutes=1))

        assert await lease(queue) == ["a-1", "a-2"]

    async def test_a_redelivery_of_one_from_before_the_column_learns_its_subject(
        self, queue: WebhookDeliveryQueue, db_session: AsyncSession
    ) -> None:
        await queue.enqueue("a-1", "issues", about(1))
        await change(db_session, "a-1", subject=None, status=DeliveryStatus.FAILED)

        await queue.enqueue("a-1", "issues", about(1))

        subject = await db_session.scalar(select(WebhookEvent.subject))
        assert subject == "item:1#1"


class TestTwoWorkersChoosingAtOnce:
    async def test_the_second_waits_and_sees_what_the_first_took(
        self, queue: WebhookDeliveryQueue, db_sessionmaker: async_sessionmaker[AsyncSession]
    ) -> None:
        """The first has not committed, so nothing it took can be seen as held yet."""
        await queue.enqueue("a-1", "issues", about(1))
        await queue.enqueue("a-2", "issues", about(1))

        async with db_sessionmaker() as first:
            taken = await WebhookEventStore(first).lease(limit=1, lease_for=LEASE)
            second = asyncio.create_task(lease(queue))
            await blocked_on_a_row(db_sessionmaker, second)
            await first.commit()

        assert [row.github_delivery_id for row in taken] == ["a-1"]
        assert await second == []

    async def test_one_that_froze_part_way_does_not_stop_the_queue(
        self,
        queue: WebhookDeliveryQueue,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Postgres ends its transaction, so what it was taking is there to be taken."""
        monkeypatch.setattr(locks, "CHOOSING_GOES_QUIET_AFTER", "200ms")
        await queue.enqueue("a-1", "issues", about(1))

        frozen = db_sessionmaker()
        try:
            await WebhookEventStore(frozen).lease(limit=1, lease_for=LEASE)
            async with asyncio.timeout(10):
                assert await lease(queue) == ["a-1"]
        finally:
            await frozen.invalidate()

    async def test_nor_does_one_that_froze_before_it_read_the_answer(
        self, queue: WebhookDeliveryQueue, db_sessionmaker: async_sessionmaker[AsyncSession]
    ) -> None:
        """Postgres is still sending then, which is not idle, so that has a limit of its own.

        Read back rather than acted out: it takes a batch larger than every buffer in between.
        """
        async with db_sessionmaker() as session:
            await WebhookEventStore(session).lease(limit=1, lease_for=LEASE)
            limit = await session.scalar(select(func.current_setting("tcp_user_timeout")))
            server = await session.scalar(select(func.version()))

        # In milliseconds. A server on a Mac, as in CI's Nix job, has no such limit and answers 0.
        assert limit == ("0" if "darwin" in str(server) else "5000")

    async def test_the_limits_go_back_with_the_connection(
        self, queue: WebhookDeliveryQueue, db_sessionmaker: async_sessionmaker[AsyncSession]
    ) -> None:
        """A sync holds a transaction open for as long as Discord takes to answer."""
        async with db_sessionmaker() as session:
            await WebhookEventStore(session).lease(limit=1, lease_for=LEASE)
            await session.commit()
            limits = await session.execute(
                select(*(func.current_setting(name) for name in _LIMITS))
            )

        assert tuple(limits.one()) == ("0", "0")


_LIMITS = ("idle_in_transaction_session_timeout", "tcp_user_timeout")


class Recorder:
    """Stands where the router does, noting when each delivery began and ended.

    With `together`, the first that many wait for each other, so they are in hand at once.
    """

    def __init__(self, together: int = 0) -> None:
        self.together = together
        self.all_here = asyncio.Event()
        self.began: list[tuple[str, int]] = []
        self.busy: set[str] = set()
        self.overlapped: list[str] = []
        self.most_at_once = 0

    async def dispatch(
        self, event: str, action: str | None, payload: Any, arrived: int | None = None
    ) -> WebhookOutcome:
        item = f"{payload['repository']['id']}#{payload['issue']['number']}"
        assert arrived is not None
        if item in self.busy:
            self.overlapped.append(item)
        self.began.append((item, arrived))
        self.busy.add(item)
        self.most_at_once = max(self.most_at_once, len(self.busy))
        if len(self.began) <= self.together:
            if len(self.began) == self.together:
                self.all_here.set()
            await asyncio.wait_for(self.all_here.wait(), timeout=10)
        # One item is slow, so a worker that was let would reach its next delivery before the last
        # one was done with.
        await asyncio.sleep(0.03 if item == "1#0" else 0.001)
        self.busy.discard(item)
        return WebhookOutcome.PROCESSED


async def test_several_workers_empty_a_backlog_with_every_item_in_order(
    queue: WebhookDeliveryQueue,
) -> None:
    """Issue #215. Every delivery handled once, each item's in order, and items side by side."""
    items = 6
    for index in range(90):
        await queue.enqueue(f"delivery-{index}", "issues", about(index % items))
    seen = Recorder()

    async def work() -> None:
        worker = DeliveryWorker(queue, seen, WorkerSettings(batch_size=2))
        while len(seen.began) < 90:
            await worker.run_once()

    await asyncio.wait_for(asyncio.gather(*(work() for _ in range(3))), timeout=60)

    assert len(seen.began) == len(set(seen.began)) == 90
    assert seen.overlapped == []
    for number in range(items):
        arrivals = [arrived for item, arrived in seen.began if item == f"1#{number}"]
        assert arrivals == sorted(arrivals), f"item {number} was handled out of order"
    assert seen.most_at_once > 1, "the workers never ran side by side, so nothing was shown"


async def test_two_processes_of_two_workers_empty_a_backlog_in_order(
    queue: WebhookDeliveryQueue,
) -> None:
    """Issue #215. The loops of one process are no closer to each other than two processes are:
    all that keeps an item's deliveries in order between them is the lease."""
    items = 6
    for index in range(60):
        await queue.enqueue(f"delivery-{index}", "issues", about(index % items))
    seen = Recorder(together=4)
    settings = WorkerSettings(poll_interval=timedelta(milliseconds=10))
    processes = [
        DeliveryWorkers(
            [DeliveryWorker(queue, seen, settings) for _ in range(2)],
            gateway_wait=settings.gateway_wait,
        )
        for _ in range(2)
    ]

    running = [asyncio.create_task(process.run_forever()) for process in processes]
    try:
        await until(lambda: len(seen.began) == 60, timeout=30)
    finally:
        for process in processes:
            process.stop()
        await asyncio.gather(*running)

    assert len(set(seen.began)) == 60
    assert seen.overlapped == []
    for number in range(items):
        arrivals = [arrived for item, arrived in seen.began if item == f"1#{number}"]
        assert arrivals == sorted(arrivals), f"item {number} was handled out of order"
    assert seen.most_at_once == 4


async def test_a_comment_is_mirrored_though_another_worker_has_its_pull_request(
    registered: Repository, db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """The one that could not be put right afterwards: a comment on an item that is not there yet
    is ignored, and GitHub sends it once."""
    threads = SlowToOpen()
    first = build_stack(db_engine, threads=threads)
    second = build_stack(db_engine, threads=threads)
    comment = payloads.issue_comment_event(on=payloads.pull_request_as_issue())

    async with build_http_client(first) as client:
        await post(client, "pull_request", payloads.pull_request_event("opened"), delivery="pr")
        opening = asyncio.create_task(first.worker.run_once())
        await asyncio.wait_for(threads.opening.wait(), timeout=10)
        await post(client, "issue_comment", comment, delivery="comment")

        assert await second.worker.run_once() == 0

        threads.may_open.set()
        assert await opening == 1
        assert await second.worker.run_once() == 1

    status = await db_session.scalar(
        select(WebhookEvent.status).where(WebhookEvent.github_delivery_id == "comment")
    )
    assert status == DeliveryStatus.PROCESSED
    assert len((await db_session.scalars(select(MirroredNote))).all()) == 1


class SlowToOpen(FakeThreadGateway):
    """Discord taking its time over a new thread, so its delivery is still in hand."""

    def __init__(self) -> None:
        super().__init__()
        self.opening = asyncio.Event()
        self.may_open = asyncio.Event()

    async def create(self, **kwargs: Any) -> Any:
        self.opening.set()
        await self.may_open.wait()
        return await super().create(**kwargs)
