"""A thread that reached Discord must reach the row that owns it, even on the way out.

The worker puts a deadline on each delivery and shutdown cancels it outright when the grace runs
out, and either can land between Discord creating a thread and the row being told about it.
Nothing reconciles orphans: `discord_thread_id` is only ever read off a row found some other way,
so a thread id that never got written is unreachable by anything. The retry finds no thread,
opens a second one, and the first sits in the channel receiving no comment, review or ping for
the rest of its life.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
from collections.abc import Callable

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from shannon.db.models import Repository, TrackedItem
from shannon.discord_bot.errors import DiscordGatewayError
from shannon.discord_bot.threads import ThreadHandle
from shannon.github.webhooks.pull_request import parse_pull_request_event
from shannon.services.sync.threads import ItemThreads
from tests.fakes.threads import FakeThreadGateway
from tests.support import github_payloads as payloads
from tests.support.stack import build_stack

pytestmark = pytest.mark.integration


class SlowToAnswer(FakeThreadGateway):
    """Discord makes the thread and takes its time saying so.

    That is the real shape of it: the gateway creates the thread and then sends the first
    message, and the sending half is what discord.py sleeps through when it is rate limited.
    """

    def __init__(self, delay: float = 0.3, *, holds: bool = False) -> None:
        super().__init__()
        self.delay = delay
        # Set once Discord has the thread and before the answer comes back, so a test cancels at
        # the point it means to rather than wherever a sleep happens to land. The first try used
        # a sleep and cancelled during the database work instead, which proved nothing.
        self.made_one = asyncio.Event()
        # Answers when told to rather than when a timer runs out, for the test that has to be
        # sure the grace expired with the answer still outstanding. The grace opens the moment
        # `made_one` is set, so a delay has to out-last it on the slowest machine anybody runs
        # this on; an answer nobody has released cannot arrive early however loaded the box is.
        self.holds = holds
        self.go_on = asyncio.Event()

    async def create(self, **kwargs) -> ThreadHandle:
        handle = await super().create(**kwargs)
        self.made_one.set()
        if self.holds:
            await self.go_on.wait()
        else:
            await asyncio.sleep(self.delay)
        return handle


async def eventually(check: Callable[[], bool], *, within: float = 5.0) -> bool:
    """Whether `check` comes true within `within` seconds; a done callback lands a tick late."""
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(within):
            while not check():
                await asyncio.sleep(0.01)
    return check()


def an_opened_pull_request():
    snapshot = parse_pull_request_event("opened", payloads.pull_request_event("opened"))
    assert snapshot is not None
    return snapshot


async def test_a_cancellation_mid_creation_still_attaches_the_thread(
    registered: Repository, db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    threads = SlowToAnswer()
    container = build_stack(db_engine, threads=threads)

    syncing = asyncio.create_task(container.pr_sync.sync(an_opened_pull_request()))
    await asyncio.wait_for(threads.made_one.wait(), timeout=5)
    syncing.cancel()
    await asyncio.wait({syncing})

    db_session.expunge_all()
    item = await db_session.scalar(select(TrackedItem))
    assert item is not None

    assert threads.created, "the test never reached the point it is about"
    opened = [thread.thread_id for thread in threads.created]
    assert item.discord_thread_id in opened, (
        "a thread was opened in Discord that no row points at, so the retry opens another"
    )


async def test_the_cancellation_is_still_passed_on(
    registered: Repository, db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """Waiting for the claim must not turn a cancelled delivery into a successful one.

    The worker hands the rest of its batch back when it is cancelled, and the delivery itself
    has to stay unfinished so it is tried again.
    """
    threads = SlowToAnswer()
    container = build_stack(db_engine, threads=threads)

    syncing = asyncio.create_task(container.pr_sync.sync(an_opened_pull_request()))
    await asyncio.wait_for(threads.made_one.wait(), timeout=5)
    syncing.cancel()

    with pytest.raises(asyncio.CancelledError):
        await syncing


class FailsSlowly(FakeThreadGateway):
    """Discord takes its time and then refuses, which is a rate limit followed by a 500."""

    def __init__(self, delay: float = 0.3) -> None:
        super().__init__()
        self.delay = delay
        self.made_one = asyncio.Event()

    async def create(self, **kwargs) -> ThreadHandle:
        self.made_one.set()
        await asyncio.sleep(self.delay)
        raise DiscordGatewayError("Discord refused to create a thread")


async def test_a_failure_during_shutdown_is_reported_in_our_own_words(
    registered: Repository,
    db_engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Nothing else is listening at this point, so the log is all anybody gets.

    A shielded future whose caller has been cancelled has its exception reported by asyncio
    instead, which says less and does not name the item.
    """
    threads = FailsSlowly()
    container = build_stack(db_engine, threads=threads)

    syncing = asyncio.create_task(container.pr_sync.sync(an_opened_pull_request()))
    await asyncio.wait_for(threads.made_one.wait(), timeout=5)
    with caplog.at_level("WARNING", logger="shannon.services.sync.threads"):
        syncing.cancel()
        await asyncio.wait({syncing})

    assert "failed as it was shutting down" in caplog.text
    assert "Discord refused to create a thread" in caplog.text


async def test_a_gateway_that_never_answers_does_not_hold_the_process_open(
    registered: Repository,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wait is bounded, and what it gives up on is worth saying out loud.

    Ten seconds in production, cut here so the test does not take ten. A worker deadline gets
    here with the loop still running, so the claim can land after the wait gave up on it, and
    the line saying it was given up on must not be the last word.

    Held rather than slowed, for the reason `SlowToAnswer.holds` gives.
    """
    monkeypatch.setattr("shannon.services.sync.threads.CLAIM_GRACE_SECONDS", 0.05)
    threads = SlowToAnswer(holds=True)
    container = build_stack(db_engine, threads=threads)

    with caplog.at_level("INFO", logger="shannon.services.sync.threads"):
        syncing = asyncio.create_task(container.pr_sync.sync(an_opened_pull_request()))
        await asyncio.wait_for(threads.made_one.wait(), timeout=5)
        syncing.cancel()
        await asyncio.wait({syncing})

        assert "gave up waiting for a thread to be attached" in caplog.text

        # Waited for rather than slept through: what has to be true is that the claim finished,
        # and a sleep long enough on an idle machine covers a Postgres write that a loaded one
        # does not finish in time.
        threads.go_on.set()
        async with asyncio.timeout(5):
            while await db_session.scalar(select(TrackedItem.discord_thread_id)) is None:
                await asyncio.sleep(0.01)
        attached = await eventually(lambda: "after all" in caplog.text)

    assert attached, "the thread was attached late and the log still says it was given up on"


class HeldThenRefused(FakeThreadGateway):
    """Discord holds the call past the grace and then refuses it."""

    def __init__(self) -> None:
        super().__init__()
        self.made_one = asyncio.Event()
        self.go_on = asyncio.Event()

    async def create(self, **kwargs) -> ThreadHandle:
        self.made_one.set()
        await self.go_on.wait()
        raise DiscordGatewayError("Discord refused to create a thread")


async def test_a_thread_that_fails_after_the_wait_gave_up_is_reported_in_our_own_words(
    registered: Repository,
    db_engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Left unread, the failure reaches asyncio's "never retrieved" traceback, which names no
    item and turns up whenever the task happens to be collected.
    """
    monkeypatch.setattr("shannon.services.sync.threads.CLAIM_GRACE_SECONDS", 0.05)
    threads = HeldThenRefused()
    container = build_stack(db_engine, threads=threads)

    with caplog.at_level("INFO", logger="shannon.services.sync.threads"):
        syncing = asyncio.create_task(container.pr_sync.sync(an_opened_pull_request()))
        await asyncio.wait_for(threads.made_one.wait(), timeout=5)
        syncing.cancel()
        await asyncio.wait({syncing})

        threads.go_on.set()
        reported = await eventually(lambda: "after the wait for it was given up" in caplog.text)
        # The cancelled sync's traceback holds the last reference to the claim, so dropping it
        # is what lets an unread failure surface.
        del syncing
        gc.collect()
        await asyncio.sleep(0)

    assert "never retrieved" not in caplog.text
    assert reported, "a thread that failed after the wait gave up on it was never reported"
    assert "Discord refused to create a thread" in caplog.text
    assert "Traceback" not in caplog.text


async def test_a_late_claim_cut_short_says_nothing_more(
    registered: Repository,
    db_engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shutdown cancels what is left when the loop closes, and that is not news about the item."""
    monkeypatch.setattr("shannon.services.sync.threads.CLAIM_GRACE_SECONDS", 0.05)
    threads = SlowToAnswer(holds=True)
    container = build_stack(db_engine, threads=threads)
    binding = container.pr_sync._binding
    assert isinstance(binding, ItemThreads)

    with caplog.at_level("INFO", logger="shannon.services.sync.threads"):
        syncing = asyncio.create_task(container.pr_sync.sync(an_opened_pull_request()))
        await asyncio.wait_for(threads.made_one.wait(), timeout=5)
        syncing.cancel()
        await asyncio.wait({syncing})

        late = set(binding._late)
        assert late, "the wait never gave up, so there is nothing late to cut short"
        for claiming in late:
            claiming.cancel()
        await asyncio.wait(late)
        await asyncio.sleep(0)

    assert not binding._late
    assert "after all" not in caplog.text
    assert "after the wait for it was given up" not in caplog.text


async def test_nothing_changes_when_nobody_cancels_anything(
    registered: Repository, db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    threads = SlowToAnswer(delay=0.0)
    container = build_stack(db_engine, threads=threads)

    result = await container.pr_sync.sync(an_opened_pull_request())

    db_session.expunge_all()
    item = await db_session.scalar(select(TrackedItem))
    assert item is not None
    assert (result.created, item.discord_thread_id) == (True, result.thread_id)


async def test_a_claim_that_cannot_be_written_takes_the_thread_back(
    registered: Repository,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Which half failed is what makes this recoverable.

    Discord answered or there would be no thread to worry about; it is the database that did
    not. So the call that undoes the thread is the one still working, and using it is what stops
    the retry opening a second thread beside a first that nothing points at.
    """
    threads = SlowToAnswer(delay=0.0)
    container = build_stack(db_engine, threads=threads)

    binding = container.pr_sync._binding
    assert isinstance(binding, ItemThreads)

    async def the_database_is_gone(*args, **kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr(binding, "_swap", the_database_is_gone)

    with pytest.raises(OSError):
        await container.pr_sync.sync(an_opened_pull_request())

    opened = [thread.thread_id for thread in threads.created]
    assert opened, "the test never reached the point it is about"
    assert threads.deleted == opened, (
        "a thread was left in Discord that no row points at, so the retry opens another"
    )
