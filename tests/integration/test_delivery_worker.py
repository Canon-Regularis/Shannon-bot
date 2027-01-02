from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import prometheus_client
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from shannon.db.models import WebhookEvent
from shannon.discord_bot.errors import (
    DiscordGatewayError,
    DiscordPermissionError,
    DiscordUnreachableError,
    SignedOutError,
)
from shannon.domain.enums import DeliveryStatus
from shannon.domain.json import JsonObject
from shannon.github.errors import (
    GitHubAuthError,
    GitHubNotFoundError,
    GitHubRateLimitError,
    GitHubUnavailableError,
)
from shannon.github.webhooks.events import EventHandler, WebhookOutcome
from shannon.github.webhooks.router import EventRouter
from shannon.services.delivery.queue import Delivery, WebhookDeliveryQueue
from shannon.services.delivery.worker import DeliveryWorker, SpentLinks, WorkerSettings
from tests.fakes.handlers import RecordingHandler
from tests.fakes.threads import FakeThreadGateway
from tests.support import github_payloads as payloads
from tests.support.numbers import Numbers
from tests.support.signing import post
from tests.support.stack import DeliveryClient, deliver, registered_stack
from tests.support.waiting import until

pytestmark = pytest.mark.integration


@pytest.fixture
async def client(
    db_engine: AsyncEngine, db_session: AsyncSession, threads: FakeThreadGateway
) -> AsyncIterator[DeliveryClient]:
    """The real endpoint and the real worker over a registered repository."""
    async with registered_stack(db_engine, db_session, threads) as http_client:
        yield http_client


async def stored(session: AsyncSession, delivery_id: str) -> WebhookEvent:
    session.expire_all()
    event = await session.scalar(
        select(WebhookEvent).where(WebhookEvent.github_delivery_id == delivery_id)
    )
    assert event is not None
    return event


class Exploding:
    """A handler that fails a set number of times before working."""

    def __init__(self, failures: int = 1) -> None:
        self.failures = failures
        self.calls = 0

    async def __call__(
        self, action: str, payload: Mapping[str, Any], arrived: int | None = None
    ) -> WebhookOutcome:
        self.calls += 1
        if self.calls <= self.failures:
            raise RuntimeError("discord is down")
        return WebhookOutcome.PROCESSED


def build_worker(
    queue: WebhookDeliveryQueue,
    handler: EventHandler,
    links: SpentLinks | None = None,
    **overrides: Any,
) -> DeliveryWorker:
    router = EventRouter()
    router.register("issues", handler)
    return DeliveryWorker(queue, router, WorkerSettings(**overrides), links)


def router_of(client: DeliveryClient) -> EventRouter:
    """The router behind the stack's worker, which is where a test swaps a handler in."""
    router = client.worker._dispatch
    assert isinstance(router, EventRouter)
    return router


async def enqueue(queue: WebhookDeliveryQueue, delivery_id: str, action: str = "opened") -> None:
    await queue.enqueue(delivery_id, "issues", payloads.issue_event(action))


async def test_a_delivery_is_answered_without_discord_being_touched(
    client: DeliveryClient, threads: FakeThreadGateway
) -> None:
    """The endpoint's whole job now: write it down, answer, touch nothing slow."""
    response = await post(client, "issues", payloads.issue_event("opened"))

    assert response.json()["status"] == "accepted"
    assert threads.created == []


async def test_running_the_worker_then_produces_the_thread(
    client: DeliveryClient, threads: FakeThreadGateway, db_session: AsyncSession
) -> None:
    await post(client, "issues", payloads.issue_event("opened"))

    assert await client.worker.run_once() == 1

    assert len(threads.created) == 1
    assert (await stored(db_session, "delivery-1")).status == DeliveryStatus.PROCESSED


async def test_the_number_the_queue_gave_a_delivery_reaches_the_handler(
    queue: WebhookDeliveryQueue, db_session: AsyncSession
) -> None:
    """The one thing that can separate two payloads GitHub stamped with the same second.

    It is worth nothing unless it arrives, and every hop it makes was pinned by nothing: the row
    id the queue assigned, the worker reading it off the lease, the router passing it on, the
    handler taking it. All of that could be deleted and the suite would stay green, because the
    only tests that watch the number in action hand it to the sync service directly.
    """
    handler = RecordingHandler()
    worker = build_worker(queue, handler)
    await enqueue(queue, "delivery-a")

    assert await worker.run_once() == 1

    assert handler.arrivals == [(await stored(db_session, "delivery-a")).id]


async def test_an_empty_queue_gives_the_worker_nothing_to_do(client: DeliveryClient) -> None:
    assert await client.worker.run_once() == 0


async def test_a_delivery_the_handler_ignores_is_recorded_as_ignored(
    client: DeliveryClient, db_session: AsyncSession
) -> None:
    """The payload parses fine but nothing here tracks that repository, so there was no work."""
    payload = payloads.issue_event("opened")
    payload["repository"]["id"] = 999999
    await deliver(client, "issues", payload, delivery="stranger")

    assert (await stored(db_session, "stranger")).status == DeliveryStatus.IGNORED


async def test_a_failing_delivery_goes_back_on_the_queue(
    queue: WebhookDeliveryQueue, db_session: AsyncSession
) -> None:
    worker = build_worker(queue, Exploding(failures=1))
    await enqueue(queue, "delivery-a")

    await worker.run_once()

    event = await stored(db_session, "delivery-a")
    assert event.status == DeliveryStatus.PENDING
    assert event.attempts == 1
    assert event.next_attempt_at is not None
    assert "discord is down" in (event.last_error or "")


async def test_a_retry_after_a_failure_succeeds(
    queue: WebhookDeliveryQueue, db_session: AsyncSession
) -> None:
    handler = Exploding(failures=1)
    worker = build_worker(queue, handler, first_backoff=timedelta(seconds=-1))
    await enqueue(queue, "delivery-a")

    await worker.run_once()
    await worker.run_once()

    assert handler.calls == 2
    event = await stored(db_session, "delivery-a")
    assert event.status == DeliveryStatus.PROCESSED
    assert event.last_error is None


async def test_a_delivery_waiting_on_its_backoff_is_left_alone(
    queue: WebhookDeliveryQueue,
) -> None:
    handler = Exploding(failures=1)
    worker = build_worker(queue, handler, first_backoff=timedelta(hours=1))
    await enqueue(queue, "delivery-a")

    await worker.run_once()

    assert await worker.run_once() == 0
    assert handler.calls == 1


class TestARateLimitIsWaitedOut:
    """GitHub says how long to leave it alone, and asking sooner spends an attempt for nothing."""

    @pytest.mark.parametrize(
        ("asked", "waits"),
        [
            pytest.param(2400, 2400, id="longer than the cap on the backoff"),
            pytest.param(86_400, 3600, id="longer than any limit GitHub has"),
            pytest.param(1, 5, id="shorter than the backoff"),
            pytest.param(0, 5, id="no wait"),
            pytest.param(None, 5, id="GitHub did not say"),
        ],
    )
    async def test_the_longer_of_the_two_waits_is_the_one(
        self, queue: WebhookDeliveryQueue, db_session: AsyncSession, asked: int | None, waits: int
    ) -> None:
        async def limited(
            action: str, payload: Mapping[str, Any], arrived: int | None = None
        ) -> WebhookOutcome:
            raise GitHubRateLimitError("slow down", retry_after=asked)

        await enqueue(queue, "delivery-a")
        before = datetime.now(UTC)
        await build_worker(queue, limited).run_once()

        event = await stored(db_session, "delivery-a")
        assert event.status == DeliveryStatus.PENDING
        assert event.next_attempt_at is not None
        waited = (event.next_attempt_at - before).total_seconds()
        assert waits - 2 <= waited <= waits + 30


class TestWhatIsCountedAsARetry:
    """Issue #218. Said where the wait is decided, which is the only place one is."""

    RETRIES = "shannon_retries_total"

    def failing(self, error: Exception) -> EventHandler:
        async def fails(
            action: str, payload: Mapping[str, Any], arrived: int | None = None
        ) -> WebhookOutcome:
            raise error

        return fails

    @pytest.mark.parametrize(
        ("error", "cause"),
        [
            (GitHubRateLimitError("slow down", retry_after=60), "github_rate_limit"),
            (GitHubAuthError("no"), "github_auth"),
            (GitHubUnavailableError("down", status=502), "github_unavailable"),
            (GitHubUnavailableError("no answer at all"), "github_unavailable"),
            (GitHubUnavailableError("gone", status=410), "github_other"),
            (GitHubNotFoundError("nothing there"), "github_other"),
            (DiscordGatewayError("down"), "discord"),
            (TimeoutError(), "timeout"),
            (RuntimeError("a bug"), "other"),
        ],
    )
    async def test_it_says_what_stopped_the_delivery(
        self, queue: WebhookDeliveryQueue, numbers: Numbers, error: Exception, cause: str
    ) -> None:
        await enqueue(queue, "delivery-a")

        await build_worker(queue, self.failing(error)).run_once()

        assert numbers.counted(self.RETRIES) == {(cause, "delivery"): 1}

    async def test_giving_up_is_not_one(
        self, queue: WebhookDeliveryQueue, numbers: Numbers
    ) -> None:
        worker = build_worker(
            queue, Exploding(failures=99), max_attempts=3, first_backoff=timedelta(seconds=-1)
        )
        await enqueue(queue, "delivery-a")

        for _ in range(5):
            await worker.run_once()

        assert numbers.counted(self.RETRIES) == {("other", "delivery"): 2}

    async def test_a_count_that_cannot_be_kept_does_not_undo_the_retry(
        self,
        queue: WebhookDeliveryQueue,
        db_session: AsyncSession,
        numbers: Numbers,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An error here would read as an outcome that was not written down. The delivery would be
        handed back with no attempt counted, and done again at every poll."""

        def fails(*_: object, **__: object) -> None:
            raise RuntimeError("the library is broken")

        monkeypatch.setattr(prometheus_client.Counter, "labels", fails)
        await enqueue(queue, "delivery-a")

        assert await build_worker(queue, Exploding(failures=99)).run_once() == 1

        event = await stored(db_session, "delivery-a")
        assert (event.status, event.attempts) == (DeliveryStatus.PENDING, 1)


async def test_attempts_running_out_gives_up_with_the_reason_recorded(
    queue: WebhookDeliveryQueue, db_session: AsyncSession
) -> None:
    handler = Exploding(failures=99)
    worker = build_worker(queue, handler, max_attempts=3, first_backoff=timedelta(seconds=-1))
    await enqueue(queue, "delivery-a")

    for _ in range(5):
        await worker.run_once()

    assert handler.calls == 3
    event = await stored(db_session, "delivery-a")
    assert event.status == DeliveryStatus.FAILED
    assert event.attempts == 3
    assert "discord is down" in (event.last_error or "")


async def test_one_bad_delivery_does_not_hold_up_the_rest(
    queue: WebhookDeliveryQueue, db_session: AsyncSession
) -> None:
    handler = Exploding(failures=1)
    worker = build_worker(queue, handler, batch_size=2)
    await enqueue(queue, "bad")
    await enqueue(queue, "good")

    await worker.run_once()

    assert handler.calls == 2
    assert (await stored(db_session, "bad")).status == DeliveryStatus.PENDING
    assert (await stored(db_session, "good")).status == DeliveryStatus.PROCESSED


async def test_a_delivery_that_never_returns_is_not_allowed_to_wedge_the_queue(
    queue: WebhookDeliveryQueue, db_session: AsyncSession
) -> None:
    """discord.py sleeps through a rate limit rather than failing, so a handler can just hang."""

    async def hang(
        action: str, payload: Mapping[str, Any], arrived: int | None = None
    ) -> WebhookOutcome:
        await asyncio.sleep(60)
        return WebhookOutcome.PROCESSED

    worker = build_worker(queue, hang, delivery_timeout=timedelta(seconds=0.01))
    await enqueue(queue, "delivery-a")

    await worker.run_once()

    event = await stored(db_session, "delivery-a")
    assert event.status == DeliveryStatus.PENDING
    assert event.attempts == 1


async def test_deliveries_for_one_item_are_handled_in_order(
    client: DeliveryClient, threads: FakeThreadGateway
) -> None:
    """A close arriving after a reopen must not be applied last, or the thread ends up wrong."""
    events = [
        payloads.issue_event("opened"),
        payloads.issue_event("closed", state="closed", closed_at="2026-08-11T12:00:00Z"),
        payloads.issue_event("reopened", state="open", closed_at=None),
    ]
    for index, event in enumerate(events):
        await post(client, "issues", event, delivery=f"delivery-{index}")

    await client.drain()

    assert [locked for _, locked in threads.shuts] == [True, False]


async def test_two_workers_share_a_burst(
    queue: WebhookDeliveryQueue, db_session: AsyncSession
) -> None:
    """Why the default is one at a time: a worker that takes the whole burst leaves the one beside
    it nothing to do. Issue #215."""
    both_busy = asyncio.Barrier(2)

    async def once_the_other_is_busy(
        action: str, payload: Mapping[str, Any], arrived: int | None = None
    ) -> WebhookOutcome:
        await asyncio.wait_for(both_busy.wait(), timeout=10)
        return WebhookOutcome.PROCESSED

    for number in (1, 2):
        event = payloads.issue_event("opened", id=number, number=number)
        await queue.enqueue(f"delivery-{number}", "issues", event)

    workers = [build_worker(queue, once_the_other_is_busy) for _ in range(2)]

    assert await asyncio.gather(*(worker.run_once() for worker in workers)) == [1, 1]
    for number in (1, 2):
        assert (await stored(db_session, f"delivery-{number}")).attempts == 0


async def test_the_worker_takes_a_whole_batch_at_once(queue: WebhookDeliveryQueue) -> None:
    worker = build_worker(queue, Exploding(failures=0), batch_size=3)
    for index in range(5):
        await enqueue(queue, f"delivery-{index}")

    assert await worker.run_once() == 3
    assert await worker.run_once() == 2


class TestErrorsRetryingCannotFix:
    """Two hours of backoff does not grant a permission the bot was never given."""

    async def test_a_permission_error_is_given_up_on_at_once(
        self, queue: WebhookDeliveryQueue, db_session: AsyncSession
    ) -> None:
        async def refused(
            action: str, payload: Mapping[str, Any], arrived: int | None = None
        ) -> WebhookOutcome:
            raise DiscordPermissionError("Discord will not let the bot create a thread")

        worker = build_worker(queue, refused)
        await enqueue(queue, "delivery-a")

        await worker.run_once()

        event = await stored(db_session, "delivery-a")
        assert event.status == DeliveryStatus.FAILED
        assert event.attempts == 1
        assert "DiscordPermissionError" in (event.last_error or "")

    async def test_it_is_not_leased_again(self, queue: WebhookDeliveryQueue) -> None:
        async def refused(
            action: str, payload: Mapping[str, Any], arrived: int | None = None
        ) -> WebhookOutcome:
            raise DiscordPermissionError("nope")

        worker = build_worker(queue, refused, first_backoff=timedelta(seconds=-1))
        await enqueue(queue, "delivery-a")

        assert await worker.run_once() == 1
        assert await worker.run_once() == 0


class TestBeingSignedOutOfDiscord:
    """Issue #215. A worker whose token was reset says nothing about the deliveries it holds: the
    main process may be signed in and well, and can handle every one of them."""

    @staticmethod
    async def signed_out(
        action: str, payload: Mapping[str, Any], arrived: int | None = None
    ) -> WebhookOutcome:
        raise SignedOutError("Discord no longer accepts this process's token")

    async def test_the_delivery_goes_back_without_costing_an_attempt(
        self, queue: WebhookDeliveryQueue, db_session: AsyncSession
    ) -> None:
        await enqueue(queue, "delivery-a")

        with pytest.raises(SignedOutError):
            await build_worker(queue, self.signed_out).run_once()

        event = await stored(db_session, "delivery-a")
        assert (event.status, event.attempts) == (DeliveryStatus.PENDING, 0)
        assert event.next_attempt_at is None, "the process that can handle it has to wait"
        assert await build_worker(queue, Exploding(failures=0)).run_once() == 1

    async def test_the_loop_says_so_in_one_line_and_does_not_spin(
        self, queue: WebhookDeliveryQueue, caplog: pytest.LogCaptureFixture
    ) -> None:
        await enqueue(queue, "delivery-a")
        worker = build_worker(queue, self.signed_out, poll_interval=timedelta(hours=1))

        with caplog.at_level(logging.WARNING, logger="shannon.services.delivery.worker"):
            running = asyncio.create_task(worker.run_forever())
            await until(lambda: "handed a delivery back" in caplog.text)
            await asyncio.sleep(0.2)
            worker.stop()
            await asyncio.wait_for(running, timeout=5)

        said = [r for r in caplog.records if r.name == "shannon.services.delivery.worker"]
        assert len(said) == 1
        assert said[0].exc_info is None


class TestANoteThatArrivesTooEarly:
    """A comment can be handled right behind an event that failed to open the item's thread."""

    async def test_the_comment_is_retried_rather_than_dropped(
        self, client: DeliveryClient, threads: FakeThreadGateway, db_session: AsyncSession
    ) -> None:
        threads.fail_next_create = True
        await post(client, "issues", payloads.issue_event("opened"), delivery="item")
        await post(client, "issue_comment", payloads.issue_comment_event(), delivery="note")

        await client.worker.run_once()
        await client.worker.run_once()

        # The item's own sync failed, so the comment had nowhere to go yet. Both were tried, and
        # both wait.
        for delivery in ("item", "note"):
            event = await stored(db_session, delivery)
            assert event.status == DeliveryStatus.PENDING
            assert event.attempts == 1

    async def test_the_comment_lands_once_the_thread_exists(
        self, client: DeliveryClient, threads: FakeThreadGateway, db_session: AsyncSession
    ) -> None:
        threads.fail_next_create = True
        await post(client, "issues", payloads.issue_event("opened"), delivery="item")
        await post(client, "issue_comment", payloads.issue_comment_event(), delivery="note")
        # No negative backoff here any more. This used to set one, because `drain` stopped as soon
        # as nothing was DUE and a parked delivery is not due - so the only way to see the retry was
        # to make the backoff negative. `drain` pulls parked deliveries forward itself now, which is
        # what a test standing in for a clock should do, and the workaround came out with it.

        await client.drain()

        assert (await stored(db_session, "note")).status == DeliveryStatus.PROCESSED
        assert any("commented" in content for _, content in threads.posts)

    async def test_a_note_on_something_never_tracked_is_still_ignored(
        self, client: DeliveryClient, db_session: AsyncSession
    ) -> None:
        """Only the not-yet case retries. An untracked item is not coming later."""
        payload = payloads.issue_comment_event(on=payloads.issue(id=999, number=999))
        await deliver(client, "issue_comment", payload, delivery="stranger")

        assert (await stored(db_session, "stranger")).status == DeliveryStatus.IGNORED


class TestWhenTheQueueItselfFails:
    """The one step in a batch that nothing handed back.

    Everything a handler raises is dealt with inside `_handle`. What escapes it is the write that
    records the outcome. That the delivery itself comes round again is the documented contract,
    which `test_a_delivery_handled_twice_posts_the_comment_once` pins and which the claim before
    a post is there to make safe. What was not intended is the rest of the batch going with it:
    up to nine deliveries nothing had touched sat marked PROCESSING under a live lease, invisible
    to this worker and any other, until it lapsed a quarter of an hour later.
    """

    async def test_the_rest_of_the_batch_comes_back_rather_than_sitting_out_the_lease(
        self, queue: WebhookDeliveryQueue, db_session: AsyncSession
    ) -> None:
        for delivery_id in ("a", "b", "c"):
            await enqueue(queue, delivery_id)

        class RefusesToRecord(WebhookDeliveryQueue):
            async def finish(self, delivery, status) -> None:
                raise RuntimeError("the database went away")

        worker = build_worker(
            RefusesToRecord(queue._sessionmaker), Exploding(failures=0), batch_size=3
        )

        # Still raised. Deciding whether to carry on belongs to `run_forever`, and a caller
        # running one batch at a time has to be able to see that the write did not land.
        with pytest.raises(RuntimeError):
            await worker.run_once()

        db_session.expire_all()
        for delivery_id in ("a", "b", "c"):
            event = await stored(db_session, delivery_id)
            assert event.status == DeliveryStatus.PENDING, (
                f"{delivery_id} was left leased for the rest of its lease"
            )
            assert event.locked_until is None


class TestStoppingCleanly:
    """A redeploy must not park a leased batch until its lease runs out."""

    async def test_the_rest_of_the_batch_goes_straight_back(
        self, queue: WebhookDeliveryQueue, db_session: AsyncSession
    ) -> None:
        handled: list[str] = []

        async def stop_after_one(
            action: str, payload: Mapping[str, Any], arrived: int | None = None
        ) -> WebhookOutcome:
            handled.append(action)
            worker.stop()
            return WebhookOutcome.PROCESSED

        worker = build_worker(queue, stop_after_one, batch_size=4)
        for index in range(4):
            await enqueue(queue, f"delivery-{index}")

        assert await worker.run_once() == 1

        assert len(handled) == 1
        assert (await stored(db_session, "delivery-0")).status == DeliveryStatus.PROCESSED
        for index in range(1, 4):
            event = await stored(db_session, f"delivery-{index}")
            assert event.status == DeliveryStatus.PENDING
            assert event.locked_until is None

    async def test_the_handed_back_deliveries_have_not_used_an_attempt(
        self, queue: WebhookDeliveryQueue, db_session: AsyncSession
    ) -> None:
        """Nothing was tried on them, so a restart must not count it against their budget."""

        async def stop_at_once(
            action: str, payload: Mapping[str, Any], arrived: int | None = None
        ) -> WebhookOutcome:
            worker.stop()
            return WebhookOutcome.PROCESSED

        worker = build_worker(queue, stop_at_once, batch_size=2)
        await enqueue(queue, "first")
        await enqueue(queue, "second")

        await worker.run_once()

        assert (await stored(db_session, "second")).attempts == 0

    async def test_another_worker_can_take_them_immediately(
        self, queue: WebhookDeliveryQueue
    ) -> None:
        async def stop_at_once(
            action: str, payload: Mapping[str, Any], arrived: int | None = None
        ) -> WebhookOutcome:
            stopping.stop()
            return WebhookOutcome.PROCESSED

        stopping = build_worker(queue, stop_at_once, batch_size=2)
        await enqueue(queue, "first")
        await enqueue(queue, "second")
        await stopping.run_once()

        fresh = build_worker(queue, Exploding(failures=0))
        assert await fresh.run_once() == 1

    async def test_run_forever_returns_once_it_is_asked_tostop(
        self, queue: WebhookDeliveryQueue
    ) -> None:
        worker = build_worker(queue, Exploding(failures=0), poll_interval=timedelta(seconds=0.01))
        worker.stop()

        await asyncio.wait_for(worker.run_forever(), timeout=2)


class TestWaitingForDiscord:
    """Logging in takes seconds, and nothing can be done about a delivery until it finishes."""

    async def test_nothing_is_leased_until_the_bot_is_ready(
        self, queue: WebhookDeliveryQueue, db_session: AsyncSession
    ) -> None:
        connected = asyncio.Event()
        handler = Exploding(failures=0)
        worker = build_worker(queue, handler, poll_interval=timedelta(seconds=0.01))
        await enqueue(queue, "delivery-a")

        async def ready() -> None:
            await connected.wait()

        running = asyncio.create_task(worker.run_forever(ready))
        await asyncio.sleep(0.2)
        assert handler.calls == 0
        assert (await stored(db_session, "delivery-a")).status == DeliveryStatus.PENDING

        connected.set()
        await until(lambda: handler.calls == 1)
        worker.stop()
        await running

        assert (await stored(db_session, "delivery-a")).status == DeliveryStatus.PROCESSED

    async def test_a_stop_while_still_waiting_is_obeyed_at_once(
        self, queue: WebhookDeliveryQueue
    ) -> None:
        """The readiness wait has to race `stop`.

        Waiting on the gateway alone leaves nothing to end it but the shutdown grace running
        out, so a process told to stop before Discord ever answers sits out the whole grace and
        is then killed. A slow or misconfigured gateway is when a restart is likeliest.
        """
        worker = build_worker(queue, Exploding(failures=0), poll_interval=timedelta(seconds=0.01))
        never = asyncio.Event()

        async def ready() -> None:
            await never.wait()

        running = asyncio.create_task(worker.run_forever(ready))
        await asyncio.sleep(0.05)
        worker.stop()

        await asyncio.wait_for(running, timeout=1)

    async def test_a_gateway_that_died_is_still_reported(self, queue: WebhookDeliveryQueue) -> None:
        """Giving up quietly on a stop must not become giving up quietly on a failure."""

        async def never_connects() -> None:
            raise RuntimeError("the Discord bot stopped before it ever connected")

        worker = build_worker(queue, Exploding(failures=0))

        with pytest.raises(RuntimeError):
            await asyncio.wait_for(worker.run_forever(never_connects), timeout=2)

    async def test_a_gateway_that_never_connects_does_not_park_the_queue_for_ever(
        self, queue: WebhookDeliveryQueue, caplog: pytest.LogCaptureFixture
    ) -> None:
        """discord.py reconnects for ever by design, so a gateway outage leaves `start()` running
        and `wait_until_ready()` unfired. The wait here had no end, so the worker sat in it for
        the life of the process: nothing leased, nothing pruned, and a task still alive for
        `/health` to call healthy. It goes ahead without Discord instead, and every delivery then
        fails with a retryable gateway error that says so.
        """
        handler = Exploding(failures=0)
        worker = build_worker(
            queue,
            handler,
            poll_interval=timedelta(seconds=0.01),
            gateway_wait=timedelta(seconds=0.05),
        )
        await enqueue(queue, "delivery-a")

        async def never_answers() -> None:
            await asyncio.Event().wait()

        with caplog.at_level("ERROR"):
            running = asyncio.create_task(worker.run_forever(never_answers))
            await until(lambda: handler.calls == 1)
            worker.stop()
            await asyncio.wait_for(running, timeout=5)

        # The one line that explains a queue draining into gateway errors. Without it the
        # failures downstream are the only evidence, and they name Discord rather than the
        # decision that went ahead without it.
        assert "working the queue without it" in caplog.text

    async def test_a_gateway_that_answers_is_not_reported_as_absent(
        self, queue: WebhookDeliveryQueue, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The other side of the line above: an ordinary start says nothing alarming."""
        handler = Exploding(failures=0)
        worker = build_worker(queue, handler, poll_interval=timedelta(seconds=0.01))
        await enqueue(queue, "delivery-a")

        with caplog.at_level("ERROR"):
            running = asyncio.create_task(worker.run_forever(_connected))
            await until(lambda: handler.calls == 1)
            worker.stop()
            await running

        assert "working the queue without it" not in caplog.text

    async def test_without_a_check_it_starts_at_once(self, queue: WebhookDeliveryQueue) -> None:
        """No token means no bot to wait for, and the queue should still be worked."""
        handler = Exploding(failures=0)
        worker = build_worker(queue, handler, poll_interval=timedelta(seconds=0.01))
        await enqueue(queue, "delivery-a")

        running = asyncio.create_task(worker.run_forever())
        await until(lambda: handler.calls == 1)
        worker.stop()
        await running


async def _connected() -> None:
    """A gateway that is already there, which is what an ordinary start looks like."""
    return


class TestDrainingABacklog:
    """A full batch means there is more waiting, so the loop goes straight back round.

    Sleeping between every batch instead caps the queue at one batch per poll interval however
    far behind it is, which is exactly the moment that matters: a repository that has been
    quiet while the bot was down comes back as a burst. Four one-character changes to the line
    that decides this went unnoticed by everything else here, in both directions.
    """

    # Long enough that a poll cannot be mistaken for going straight back round, and never
    # actually waited out: every test here stops the worker before it matters.
    NEVER = timedelta(seconds=30)

    async def test_a_full_batch_goes_straight_back_round(self, queue: WebhookDeliveryQueue) -> None:
        handler = Exploding(failures=0)
        worker = build_worker(queue, handler, batch_size=2, poll_interval=self.NEVER)
        for name in ("a", "b", "c", "d"):
            await enqueue(queue, name)

        running = asyncio.create_task(worker.run_forever())
        try:
            await until(lambda: handler.calls == 4, timeout=5)
        finally:
            worker.stop()
            running.cancel()
            # Awaited, not just cancelled. A task cancelled and abandoned unwinds whenever the
            # loop gets round to it, and until it does its session sits in an open transaction
            # holding rows: the next test's TRUNCATE then waits on a lock nothing is going to
            # release, and the whole run hangs somewhere unrelated to either test.
            with contextlib.suppress(asyncio.CancelledError):
                await running

    async def test_a_batch_with_room_left_in_it_waits(self, queue: WebhookDeliveryQueue) -> None:
        """The other half. Going straight back round on a short batch is a hot loop against the
        database for as long as the queue is empty, which is nearly all the time."""
        handler = Exploding(failures=0)
        worker = build_worker(queue, handler, batch_size=2, poll_interval=self.NEVER)
        await enqueue(queue, "a")

        running = asyncio.create_task(worker.run_forever())
        try:
            await until(lambda: handler.calls == 1, timeout=5)
            await enqueue(queue, "b")
            await asyncio.sleep(0.5)

            assert handler.calls == 1, "it polled again rather than waiting out the interval"
        finally:
            worker.stop()
            running.cancel()
            # Awaited, not just cancelled. A task cancelled and abandoned unwinds whenever the
            # loop gets round to it, and until it does its session sits in an open transaction
            # holding rows: the next test's TRUNCATE then waits on a lock nothing is going to
            # release, and the whole run hangs somewhere unrelated to either test.
            with contextlib.suppress(asyncio.CancelledError):
                await running

    async def test_a_stop_during_a_batch_is_not_made_to_wait_out_the_interval(
        self, queue: WebhookDeliveryQueue
    ) -> None:
        """The half of that line about stopping, which decides how long a redeploy takes.

        A stop that arrives while a delivery is being handled reaches the sleep below it, and
        sleeping anyway means a shutdown waits out a whole poll interval before it looks at the
        flag again. At the shipped two seconds that is tolerable and invisible; at anything
        longer it is a container killed part way through the shutdown it was granted time for.
        """
        handled = Exploding(failures=0)
        worker = build_worker(queue, handled, batch_size=2, poll_interval=self.NEVER)

        async def stop_while_handling(
            action: str, payload: JsonObject, arrived: int | None = None
        ) -> WebhookOutcome:
            worker.stop()
            return await handled(action, payload)

        router = EventRouter()
        router.register("issues", stop_while_handling)
        worker._dispatch = router
        await enqueue(queue, "a")

        await asyncio.wait_for(worker.run_forever(), timeout=5)

        assert handled.calls == 1, "the delivery in hand was not finished"


class TestPruning:
    """Bodies hold private-repository content, so the seven-day retention has to actually run."""

    async def test_the_worker_prunes_as_it_goes(
        self, queue: WebhookDeliveryQueue, db_session: AsyncSession
    ) -> None:
        worker = build_worker(
            queue,
            Exploding(failures=0),
            poll_interval=timedelta(seconds=0.01),
            retention=timedelta(seconds=-1),
        )
        await enqueue(queue, "old")
        await worker.run_once()
        assert (await stored(db_session, "old")).status == DeliveryStatus.PROCESSED

        running = asyncio.create_task(worker.run_forever())
        await until(lambda: True)
        await asyncio.sleep(0.2)
        worker.stop()
        await running

        db_session.expire_all()
        assert await db_session.scalar(select(func.count()).select_from(WebhookEvent)) == 0

    async def test_the_sweep_also_clears_the_unregister_links(
        self, queue: WebhookDeliveryQueue
    ) -> None:
        """`IdentityVerificationStore.prune` was written and tested and never called, so the
        table only ever grew. This loop is the timer it hangs off, so this is what says so."""
        links = _LinksPruned(3)
        worker = build_worker(
            queue,
            Exploding(failures=0),
            links,
            poll_interval=timedelta(seconds=0.01),
            link_retention=timedelta(days=2),
        )

        await self._sweep_once(worker)

        assert links.swept == [timedelta(days=2)]

    async def test_a_sweep_that_finds_no_links_says_nothing(
        self, queue: WebhookDeliveryQueue, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Most hours it finds none, and an hourly log line reporting zero is noise."""
        worker = build_worker(
            queue,
            Exploding(failures=0),
            _LinksPruned(0),
            poll_interval=timedelta(seconds=0.01),
        )

        with caplog.at_level(logging.INFO, logger="shannon.services.delivery.worker"):
            await self._sweep_once(worker)

        assert "verification links" not in caplog.text

    @staticmethod
    async def _sweep_once(worker: DeliveryWorker) -> None:
        running = asyncio.create_task(worker.run_forever())
        await asyncio.sleep(0.2)
        worker.stop()
        await running

    async def test_a_delivery_still_waiting_is_never_pruned(
        self, queue: WebhookDeliveryQueue, db_session: AsyncSession
    ) -> None:
        await enqueue(queue, "waiting")

        removed = await queue.prune(keep_for=timedelta(seconds=-1))

        assert removed == 0
        assert (await stored(db_session, "waiting")).status == DeliveryStatus.PENDING


class TestWhenTheBotNeverConnects:
    """wait_until_ready waits on an event only ever set by a successful connection."""

    async def test_a_readiness_check_that_fails_stops_the_worker_loudly(
        self, queue: WebhookDeliveryQueue, db_session: AsyncSession
    ) -> None:
        async def never_connects() -> None:
            raise RuntimeError("the Discord bot stopped before it ever connected")

        handler = Exploding(failures=0)
        worker = build_worker(queue, handler, poll_interval=timedelta(seconds=0.01))
        await enqueue(queue, "delivery-a")

        with pytest.raises(RuntimeError, match="ever connected"):
            await worker.run_forever(never_connects)

        assert handler.calls == 0
        # Left for a process that can actually reach Discord, rather than burned through.
        event = await stored(db_session, "delivery-a")
        assert event.status == DeliveryStatus.PENDING
        assert event.attempts == 0


class TestPruningThatFails:
    async def test_a_failing_prune_is_not_retried_on_every_poll(
        self, queue: WebhookDeliveryQueue
    ) -> None:
        """The timer used to move only on success, so a broken prune ran every couple of seconds."""
        attempts = 0

        async def failing_prune(*, keep_for: timedelta) -> int:
            nonlocal attempts
            attempts += 1
            raise RuntimeError("the prune failed")

        worker = build_worker(
            queue,
            Exploding(failures=0),
            poll_interval=timedelta(seconds=0.01),
            prune_interval=timedelta(hours=1),
        )
        worker._queue = _PruneFails(queue, failing_prune)

        running = asyncio.create_task(worker.run_forever())
        await asyncio.sleep(0.3)
        worker.stop()
        await running

        assert attempts == 1


class _LinksPruned:
    """The `/unregister` links, standing in for the verification service the container passes."""

    def __init__(self, found: int) -> None:
        self._found = found
        self.swept: list[timedelta] = []

    async def prune(self, *, keep_for: timedelta) -> int:
        self.swept.append(keep_for)
        return self._found


class _Prunes(Protocol):
    async def __call__(self, *, keep_for: timedelta) -> int: ...


class _PruneFails:
    """The real queue with one method swapped, so everything else behaves normally."""

    def __init__(self, queue: WebhookDeliveryQueue, prune: _Prunes) -> None:
        self._queue = queue
        self._prune = prune

    async def lease(self, *, limit: int, lease_for: timedelta) -> Sequence[Delivery]:
        return await self._queue.lease(limit=limit, lease_for=lease_for)

    async def release(self, deliveries: Sequence[Delivery]) -> Collection[int]:
        return await self._queue.release(deliveries)

    async def finish(self, delivery: Delivery, status: DeliveryStatus) -> None:
        await self._queue.finish(delivery, status)

    async def retry_later(self, delivery: Delivery, *, error: str, delay: timedelta) -> None:
        await self._queue.retry_later(delivery, error=error, delay=delay)

    async def give_up(self, delivery: Delivery, *, error: str) -> None:
        await self._queue.give_up(delivery, error=error)

    async def prune(self, *, keep_for: timedelta) -> int:
        return await self._prune(keep_for=keep_for)


class TestBeingCancelledOutright:
    """What happens when the grace period runs out before the delivery in hand finishes."""

    async def test_the_loop_ends_cancelled_rather_than_carrying_on(
        self, queue: WebhookDeliveryQueue
    ) -> None:
        """The loop is written to survive a bad batch, which is one instruction away from
        surviving being told to die.

        `except Exception` cannot catch a cancellation, so today this holds by itself. It is
        pinned because widening that clause is a one-word edit and the symptom is a shutdown
        that hangs until something kills the process.
        """
        worker = build_worker(queue, Exploding(failures=0), poll_interval=timedelta(seconds=0.01))

        running = asyncio.create_task(worker.run_forever())
        await asyncio.sleep(0.1)
        running.cancel()

        with pytest.raises(asyncio.CancelledError):
            await running
        assert running.cancelled()

    async def test_the_rest_of_the_batch_is_handed_back(
        self, queue: WebhookDeliveryQueue, db_session: AsyncSession
    ) -> None:
        started = asyncio.Event()

        async def hang(
            action: str, payload: Mapping[str, Any], arrived: int | None = None
        ) -> WebhookOutcome:
            started.set()
            await asyncio.sleep(60)
            return WebhookOutcome.PROCESSED

        worker = build_worker(queue, hang, batch_size=4)
        for index in range(4):
            await enqueue(queue, f"delivery-{index}")

        running = asyncio.create_task(worker.run_once())
        # Waited for rather than slept through. Leasing a batch is a database round trip, and on
        # a loaded machine it outlasts any sleep short enough to be worth writing, which lands
        # the cancellation before the first delivery is even handed over. The assertions below
        # are satisfied by that too, so the test went on passing while testing nothing.
        await asyncio.wait_for(started.wait(), timeout=10)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running

        # The one in hand comes back with the untouched three, rather than sitting locked while the
        # replacement process polls an empty queue: held, it would keep back every later delivery
        # about its item as well (#215). Read at once, because a cancelled worker waits for its
        # hand-back to commit (#272).
        for index in range(4):
            event = await stored(db_session, f"delivery-{index}")
            assert event.status == DeliveryStatus.PENDING
            assert event.attempts == 0, "a delivery nothing went wrong with was charged an attempt"

    async def test_what_could_not_be_handed_back_is_before_the_next_batch(
        self,
        queue: WebhookDeliveryQueue,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Issue #215. The database goes away for both writes, and the worker lives on: without
        this its item stands still for the whole lease, with nobody working on it."""
        away = ["finish", "release"]
        real = {name: getattr(queue, name) for name in away}

        writes: list[str] = []

        def fails_once(name: str) -> Any:
            async def write(*args: Any) -> Any:
                writes.append(name)
                if name in away:
                    away.remove(name)
                    raise ConnectionError(f"no database for {name}")
                return await real[name](*args)

            return write

        for name in tuple(away):
            monkeypatch.setattr(queue, name, fails_once(name))
        handler = Exploding(failures=0)
        worker = build_worker(queue, handler)
        await enqueue(queue, "delivery-0")
        with pytest.raises(ConnectionError, match="release"):
            await worker.run_once()

        assert await worker.run_once() == 1
        assert await worker.run_once() == 0

        assert writes == ["finish", "release", "release", "finish"], "it went on handing it back"
        assert (await stored(db_session, "delivery-0")).status == DeliveryStatus.PROCESSED


class TestWhatGetsWrittenToLastError:
    """`last_error` exists to be read by a person, so it is trimmed on the way in.

    The column is Text and PostgreSQL will take any length, so nothing else enforces this. It
    had no test at all until the limit moved out of the store and into WorkerSettings.
    """

    async def test_an_enormous_message_is_trimmed(
        self, queue: WebhookDeliveryQueue, db_session: AsyncSession
    ) -> None:
        async def raises(action: str, payload: Any, arrived: int | None = None) -> WebhookOutcome:
            raise RuntimeError("x" * 10_000)

        await enqueue(queue, "huge")
        await build_worker(queue, raises).run_once()

        event = await db_session.scalar(
            select(WebhookEvent).where(WebhookEvent.github_delivery_id == "huge")
        )
        assert event is not None
        assert event.last_error is not None
        assert len(event.last_error) == WorkerSettings().error_limit

    async def test_an_ordinary_message_is_left_alone(
        self, queue: WebhookDeliveryQueue, db_session: AsyncSession
    ) -> None:
        async def raises(action: str, payload: Any, arrived: int | None = None) -> WebhookOutcome:
            raise RuntimeError("the gateway said no")

        await enqueue(queue, "small")
        await build_worker(queue, raises).run_once()

        event = await db_session.scalar(
            select(WebhookEvent).where(WebhookEvent.github_delivery_id == "small")
        )
        assert event is not None
        assert event.last_error == "RuntimeError: the gateway said no"

    async def test_a_timeout_is_named_without_a_dangling_colon(
        self, queue: WebhookDeliveryQueue, db_session: AsyncSession
    ) -> None:
        """`asyncio.wait_for` raises a TimeoutError with no message, the commonest failure here."""

        async def hang(action: str, payload: Any, arrived: int | None = None) -> WebhookOutcome:
            await asyncio.sleep(60)
            return WebhookOutcome.PROCESSED

        await enqueue(queue, "slow")
        await build_worker(queue, hang, delivery_timeout=timedelta(seconds=0.01)).run_once()

        assert (await stored(db_session, "slow")).last_error == "TimeoutError"


class TestWhatAFailureLeavesInTheLog:
    """A handler bug is traced on its first failure and at the give-up, and not in between.

    Without the traceback a bug read only as "KeyError: 'y'", sixteen times over two hours. An
    expected failure, a ShannonError, says what it is in its message and gets no traceback.
    """

    SUBJECT = f"issues.opened {payloads.OWNER}/{payloads.REPO}#12"

    async def _fail_three_times(
        self, queue: WebhookDeliveryQueue, caplog: pytest.LogCaptureFixture, error: Exception
    ) -> list[logging.LogRecord]:
        async def raises(action: str, payload: Any, arrived: int | None = None) -> WebhookOutcome:
            raise error

        worker = build_worker(queue, raises, max_attempts=3, first_backoff=timedelta(seconds=-1))
        await enqueue(queue, "delivery-a")
        with caplog.at_level(logging.WARNING, logger="shannon.services.delivery.worker"):
            for _ in range(3):
                await worker.run_once()
        return [r for r in caplog.records if r.name == "shannon.services.delivery.worker"]

    async def test_a_bug_is_traced_on_the_first_attempt_and_at_the_give_up(
        self, queue: WebhookDeliveryQueue, caplog: pytest.LogCaptureFixture
    ) -> None:
        records = await self._fail_three_times(queue, caplog, KeyError("y"))

        assert [r.getMessage() for r in records] == [
            f"delivery delivery-a ({self.SUBJECT}) failed (attempt 1), retrying in -1s: "
            "KeyError: 'y'",
            f"delivery delivery-a ({self.SUBJECT}) failed (attempt 2), retrying in -2s: "
            "KeyError: 'y'",
            f"giving up on delivery delivery-a ({self.SUBJECT}) after 3 attempts: KeyError: 'y'",
        ]
        assert [r.levelno for r in records] == [logging.WARNING, logging.WARNING, logging.ERROR]
        assert [r.exc_info is not None for r in records] == [True, False, True]

    async def test_an_expected_failure_gets_no_traceback(
        self, queue: WebhookDeliveryQueue, caplog: pytest.LogCaptureFixture
    ) -> None:
        records = await self._fail_three_times(
            queue, caplog, DiscordUnreachableError("the connection was reset")
        )

        assert len(records) == 3
        assert all(r.exc_info is None for r in records)


class TestWhatDrainPromises:
    """`deliver` says "the whole path in one call" and `drain` is the half that has to mean it.

    It did not. `run_once` answers how many deliveries were DUE, and a handler that raised parks its
    delivery five seconds out - so the loop saw nothing due, returned, and the caller went on to
    assert about a Discord that had never been written to. Once in thirty files, under coverage,
    on a loaded machine, with the failure landing three steps from the cause.
    """

    async def test_a_delivery_that_works_first_time_is_left_alone(
        self, client: DeliveryClient, db_session: AsyncSession
    ) -> None:
        await deliver(client, "issues", payloads.issue_event("opened"), delivery="plain")

        stored_row = await stored(db_session, "plain")
        assert stored_row.status == DeliveryStatus.PROCESSED
        # Zero, because `attempts` counts the times a delivery FAILED rather than the times it was
        # tried - the retry test beside this asserts 1 after exactly one failure. So zero here is
        # the assertion that nothing was retried and nothing was unparked.
        assert stored_row.attempts == 0, "it retried something that had not failed"
        assert stored_row.next_attempt_at is None

    async def test_a_transient_failure_heals_inside_the_call(
        self, client: DeliveryClient, db_session: AsyncSession
    ) -> None:
        """The shape the flake was. One failure, a five second park, and the work has to happen
        anyway - there is no clock here to wait on."""
        exploding = Exploding(failures=1)
        router_of(client).register("issues", exploding)

        await deliver(client, "issues", payloads.issue_event("opened"), delivery="once")

        assert exploding.calls == 2, "the parked retry was never tried"
        assert (await stored(db_session, "once")).status == DeliveryStatus.PROCESSED

    async def test_a_handler_that_always_fails_says_so_and_names_it(
        self, client: DeliveryClient
    ) -> None:
        """Loudly, and with the delivery, the attempt count and the error it recorded. The whole
        cost of the old behaviour was that none of that reached whoever was reading the failure."""
        router_of(client).register("issues", Exploding(failures=99))

        with pytest.raises(AssertionError) as refused:
            await deliver(client, "issues", payloads.issue_event("opened"), delivery="doomed")

        said = str(refused.value)
        assert "doomed" in said
        assert "discord is down" in said, "it did not carry the error the handler raised"
        assert "PENDING" in said

    async def test_a_delivery_that_gave_up_is_not_silent_either(
        self, client: DeliveryClient
    ) -> None:
        """FAILED is terminal and still not done, which is not the same thing.

        A `PermanentError` goes straight to `give_up`, so asking only for the live statuses walked
        past it - the same silence this guard exists to break, one state on. A test asserting about
        Discord after a delivery gave up is in exactly the position that started all this.
        """

        async def refuses(action: str, payload: Mapping[str, Any], arrived: int | None = None):
            raise DiscordPermissionError("the bot cannot open threads in that channel")

        router_of(client).register("issues", refuses)

        with pytest.raises(AssertionError) as refused:
            await deliver(client, "issues", payloads.issue_event("opened"), delivery="given-up")

        said = str(refused.value)
        assert "given-up" in said
        assert "FAILED" in said
        assert "cannot open threads" in said, "it did not carry the reason the handler gave"

    async def test_a_handler_answering_nothing_to_do_is_left_alone(
        self, client: DeliveryClient, db_session: AsyncSession
    ) -> None:
        """IGNORED is the one terminal state that stays silent, and the distinction is the point: a
        handler saying there was nothing to do has finished. Several tests are about reaching it."""
        payload = payloads.issue_comment_event(on=payloads.issue(id=999, number=999))

        await deliver(client, "issue_comment", payload, delivery="nothing-to-do")

        assert (await stored(db_session, "nothing-to-do")).status == DeliveryStatus.IGNORED

    async def test_a_test_that_means_to_park_one_is_left_alone(
        self, client: DeliveryClient, db_session: AsyncSession
    ) -> None:
        """`expect_retries` exists for the tests asserting on the attempt count, which want the
        queue exactly as the worker left it. Without it they would see the retry pulled forward."""
        exploding = Exploding(failures=99)
        router_of(client).register("issues", exploding)

        await deliver(
            client, "issues", payloads.issue_event("opened"), delivery="parked", expect_retries=True
        )

        assert exploding.calls == 1, "it pulled forward a retry the caller asked it to leave"
        stored_row = await stored(db_session, "parked")
        assert stored_row.status == DeliveryStatus.PENDING
        assert stored_row.next_attempt_at is not None, "it cleared a park it was told to keep"
