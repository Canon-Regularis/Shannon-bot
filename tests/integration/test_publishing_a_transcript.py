"""Getting a captured conversation onto GitHub, and what happens when that goes wrong.

Issue #103. The crash tests below are the point of this file, and one of them pins behaviour that
looks like a bug and is a decision: a process that dies between GitHub accepting the comment and
the rows being deleted publishes that batch a second time. A duplicate comment is visible and a
person can delete it. A transcript silently missing a chunk of what was said defeats the point of
keeping the rows at all.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shannon.db.models import (
    LoggedConversation,
    LoggedMessage,
    Repository,
    TrackedItem,
    UserLink,
)
from shannon.db.stores.conversations import ConversationStore, PendingBatch
from shannon.db.stores.logged_messages import LoggedMessageStore
from shannon.db.stores.user_links import UserLinkStore
from shannon.discord_bot.capture import CapturedMessage
from shannon.domain.errors import ShannonError
from shannon.github.errors import (
    GitHubRateLimitError,
    GitHubRefusedError,
    GitHubUnavailableError,
)
from shannon.services.sync.items import ItemSyncService
from shannon.services.transcripts.flush import (
    FLUSH_RETRY_AFTER,
    MOST_ATTEMPTS,
    TranscriptFlusher,
)
from shannon.services.transcripts.log import ConversationLog
from shannon.services.transcripts.publish import TranscriptPublisher
from tests.fakes.github import FakeGitHubClient
from tests.fakes.threads import FakeThreadGateway
from tests.support import github_payloads as payloads
from tests.support.numbers import Numbers
from tests.support.waiting import until

pytestmark = pytest.mark.integration

WHO = 4242
ALICE = 77
# Somebody else in the thread, who gets tagged rather than doing the talking. A real snowflake,
# because the token the render looks for insists on fifteen to twenty digits.
BOB = 222222222222222222
AT = datetime(2026, 9, 18, 14, 0, tzinfo=UTC)
QUIET = timedelta(seconds=60)
# How long a batch GitHub cannot take while it is down is held, from its oldest message. The
# container hands the flusher the delivery queue's window; any window does here.
HELD_THROUGH_OUTAGE = timedelta(hours=2)
# GitHub answering and not taking this body: a failure that points at the batch, so it counts.
REFUSED = GitHubRefusedError("Validation Failed: body is too long")
DOWN = GitHubUnavailableError("GitHub returned 503 for /comments", status=503)
FULL_NAME = f"{payloads.OWNER}/{payloads.REPO}".lower()


@pytest.fixture
def clock() -> list[datetime]:
    return [AT]


@pytest.fixture
def github(pr_event) -> FakeGitHubClient:
    return FakeGitHubClient(pull_requests={(FULL_NAME, 7): pr_event("opened")})


@pytest.fixture
def log(
    db_sessionmaker: async_sessionmaker[AsyncSession], threads: FakeThreadGateway
) -> ConversationLog:
    return ConversationLog(db_sessionmaker, threads)


@pytest.fixture
def flusher(
    db_sessionmaker: async_sessionmaker[AsyncSession],
    github: FakeGitHubClient,
    threads: FakeThreadGateway,
    clock: list[datetime],
) -> TranscriptFlusher:
    return TranscriptFlusher(
        db_sessionmaker,
        TranscriptPublisher(github),
        threads,
        quiet_gap=QUIET,
        tick=timedelta(seconds=5),
        held_through_outage=HELD_THROUGH_OUTAGE,
        now=lambda: clock[0],
    )


@pytest.fixture
async def logging_thread(log: ConversationLog, thread_id: int) -> int:
    await log.start(thread_id=thread_id, by=WHO)
    return thread_id


async def say(
    log: ConversationLog,
    thread_id: int,
    *what: str,
    minute: int = 0,
    mentions: Mapping[int, str] | None = None,
    first_id: int = 500,
) -> None:
    for offset, content in enumerate(what):
        await log.capture(
            CapturedMessage(
                thread_id=thread_id,
                message_id=first_id + offset,
                author_id=ALICE,
                author_display_name="alice",
                content=content,
                said_at=AT + timedelta(minutes=minute),
                mentions=mentions or {},
            )
        )


async def conversation(session: AsyncSession) -> LoggedConversation:
    row = await session.scalar(select(LoggedConversation))
    assert row is not None
    return row


async def waiting(session: AsyncSession) -> int:
    return len(list(await session.scalars(select(LoggedMessage))))


class TestTheOrdinaryPath:
    async def test_a_quiet_thread_is_published_as_one_comment(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        clock: list[datetime],
    ) -> None:
        """One comment rather than one per message, which is the whole of why anything is
        buffered: ten messages published one at a time would bury the item and email everybody
        watching it ten times."""
        await say(log, logging_thread, "got the repro", "it is the label cache")
        clock[0] = AT + QUIET

        await flusher.flush_once()

        assert len(github.comments) == 1
        where, number, body = github.comments[0]
        assert (where, number) == (FULL_NAME, 7)
        assert "got the repro" in body
        assert "it is the label cache" in body

    async def test_what_was_published_is_no_longer_waiting(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        db_session: AsyncSession,
        clock: list[datetime],
    ) -> None:
        await say(log, logging_thread, "one")
        clock[0] = AT + QUIET

        await flusher.flush_once()

        db_session.expire_all()
        assert await waiting(db_session) == 0
        row = await conversation(db_session)
        assert (row.flush_id, row.flush_through_id, row.failed_flushes) == (None, None, 0)

    async def test_a_thread_still_being_talked_in_waits(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
    ) -> None:
        await say(log, logging_thread, "one")

        await flusher.flush_once()

        assert github.comments == []

    async def test_stopping_publishes_the_tail_at_once(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
    ) -> None:
        """Ending the logging is what gets the rest of the conversation onto GitHub, not what
        throws it away. No quiet gap is waited out: somebody has said they are done."""
        await say(log, logging_thread, "last thing")
        await log.stop(thread_id=logging_thread, by=WHO)

        await flusher.flush_once()

        assert len(github.comments) == 1

    async def test_nothing_waiting_anywhere_publishes_nothing(
        self, flusher: TranscriptFlusher, github: FakeGitHubClient
    ) -> None:
        await flusher.flush_once()

        assert github.comments == []

    async def test_a_message_landing_mid_flush_is_left_for_the_next_batch(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        clock: list[datetime],
    ) -> None:
        """The claim names how far along the rows it reaches, and this is the case that says why.

        Somebody carries on typing while the comment is in flight to GitHub. That message is not in
        the body being sent, so deleting it with the batch would lose it with nothing saying so.

        Written as a message arriving DURING the publish rather than after it. An earlier version
        of this test added it afterwards, which exercises nothing: widening the delete to cover
        everything went green, because by then there was nothing newer to destroy.
        """
        await say(log, logging_thread, "first")
        clock[0] = AT + QUIET
        published = TranscriptPublisher(github).publish

        async def publish_while_somebody_carries_on_typing(found, lines, *, thread_id):
            await log.capture(
                CapturedMessage(
                    thread_id=logging_thread,
                    message_id=999,
                    author_id=ALICE,
                    author_display_name="alice",
                    content="second",
                    said_at=AT + timedelta(minutes=5),
                    mentions={},
                )
            )
            await published(found, lines, thread_id=thread_id)

        monkeypatch.setattr(flusher._publisher, "publish", publish_while_somebody_carries_on_typing)

        await flusher.flush_once()

        assert "first" in github.comments[0][2]
        assert "second" not in github.comments[0][2], "a message the body never carried"
        db_session.expire_all()
        assert await waiting(db_session) == 1, "the message that arrived mid-flush was deleted"


async def took_its_id_first(
    sessionmaker: async_sessionmaker[AsyncSession], session: AsyncSession
) -> AsyncSession:
    """A capture that has inserted its row and not yet committed it, in a session of its own.

    Ids are handed out at insert and seen at commit, so this row's id is below anything captured
    after it, while a read cannot see it yet.
    """
    held = sessionmaker()
    held.add(
        LoggedMessage(
            conversation_id=(await conversation(session)).id,
            discord_message_id=499,
            discord_author_id=ALICE,
            author_display_name="alice",
            content="said first, committed last",
            said_at=AT,
        )
    )
    await held.flush()
    return held


def commits_once_the_batch_is_read(
    held: AsyncSession, monkeypatch: pytest.MonkeyPatch, *, before: Callable[[], Awaitable[None]]
) -> None:
    """Let the held capture commit between the flush reading its batch and deleting it."""
    read = LoggedMessageStore.through

    async def read_then_the_late_one_commits(
        store: LoggedMessageStore, conversation_id: int, through_id: int
    ) -> Sequence[LoggedMessage]:
        await before()
        found = await read(store, conversation_id, through_id)
        await held.commit()
        return found

    monkeypatch.setattr(LoggedMessageStore, "through", read_then_the_late_one_commits)


class TestAMessageThatCommitsLate:
    """A capture that took the lower id and committed after the flush read its batch.

    Captures run side by side, so the read can miss a row below the claim's watermark. Deleting
    up to that watermark would lose it with nothing saying so.
    """

    async def test_it_is_left_for_the_next_batch_and_then_published(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        clock: list[datetime],
    ) -> None:
        held = await took_its_id_first(db_sessionmaker, db_session)
        async with held:
            await say(log, logging_thread, "said second, committed first")
            clock[0] = AT + QUIET

            async def nothing_else() -> None:
                return None

            commits_once_the_batch_is_read(held, monkeypatch, before=nothing_else)
            await flusher.flush_once()

        assert "said second, committed first" in github.comments[0][2]
        assert "said first, committed last" not in github.comments[0][2]
        db_session.expire_all()
        assert await waiting(db_session) == 1, "a message that committed late was deleted unread"

        monkeypatch.undo()
        await flusher.flush_once()

        assert "said first, committed last" in github.comments[1][2]

    async def test_it_outlives_a_batch_deleted_in_discord(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        clock: list[datetime],
    ) -> None:
        """The batch it would have joined reads as empty, and that is no reason to delete it."""
        held = await took_its_id_first(db_sessionmaker, db_session)
        async with held:
            await say(log, logging_thread, "said second, deleted in Discord")
            clock[0] = AT + QUIET

            async def deleted_in_discord() -> None:
                await log.forget([500])

            commits_once_the_batch_is_read(held, monkeypatch, before=deleted_in_discord)
            await flusher.flush_once()

        assert github.comments == []
        db_session.expire_all()
        assert await waiting(db_session) == 1, "a message that committed late was deleted unread"
        assert (await conversation(db_session)).flush_id is None, "the claim was stranded"

    async def test_a_give_up_leaves_it_for_the_next_batch(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        clock: list[datetime],
    ) -> None:
        """It commits after the last pass read the batch GitHub kept refusing. Giving up deletes
        and counts what that pass read, and the late one goes out with the next batch. Issue
        #309: deleted up to the claim, it was lost and the notice never counted it."""
        held = await took_its_id_first(db_sessionmaker, db_session)
        async with held:
            await say(log, logging_thread, "said second, committed first")
            github.write_error = REFUSED
            clock[0] = AT + QUIET
            for _ in range(MOST_ATTEMPTS - 1):
                await flusher.flush_once()
                clock[0] = clock[0] + FLUSH_RETRY_AFTER

            async def nothing_else() -> None:
                return None

            commits_once_the_batch_is_read(held, monkeypatch, before=nothing_else)
            await flusher.flush_once()

        said = [what for where, what in threads.posts if where == logging_thread][-1]
        assert "The 1 messages waiting to go out have been dropped" in said
        db_session.expire_all()
        assert await waiting(db_session) == 1, "a message that committed late was deleted unread"
        assert (await conversation(db_session)).flush_id is None, "the claim was stranded"

        monkeypatch.undo()
        github.write_error = None
        clock[0] = clock[0] + FLUSH_RETRY_AFTER
        await flusher.flush_once()

        assert len(github.comments) == 1
        assert "said first, committed last" in github.comments[0][2]
        assert "said second, committed first" not in github.comments[0][2]


class TestWhoSaidIt:
    async def test_somebody_link_knows_is_named_by_their_github_account(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        db_session: AsyncSession,
        registered: Repository,
        clock: list[datetime],
    ) -> None:
        await UserLinkStore(db_session).link(
            guild_id=registered.discord_guild_id,
            discord_user_id=ALICE,
            github_username="alice-gh",
            github_user_id=1,
        )
        await db_session.commit()
        await say(log, logging_thread, "got the repro")
        clock[0] = AT + QUIET

        await flusher.flush_once()

        # Linked once in the participants row, under the name the thread showed them by,
        # rather than beside every line they spoke.
        assert "[alice](https://github.com/alice-gh)" in github.comments[0][2]

    async def test_somebody_it_does_not_is_named_by_their_discord_name(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        clock: list[datetime],
    ) -> None:
        await say(log, logging_thread, "got the repro")
        clock[0] = AT + QUIET

        await flusher.flush_once()

        body = github.comments[0][2]
        assert "alice" in body
        assert "github.com" not in body


class TestWhenSomethingDies:
    async def test_a_claim_nobody_finished_is_taken_on_and_published_once(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        db_session: AsyncSession,
        clock: list[datetime],
    ) -> None:
        """A process that died after claiming and before writing. The rows are intact, so the
        batch is simply finished by whoever picks it up."""
        await say(log, logging_thread, "one")
        row = await conversation(db_session)
        row.flush_id = "abandoned"
        row.flush_started_at = AT
        row.flush_through_id = 10_000
        await db_session.commit()

        clock[0] = AT + FLUSH_RETRY_AFTER
        await flusher.flush_once()

        assert len(github.comments) == 1

    async def test_a_claim_still_warm_is_left_alone(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        db_session: AsyncSession,
        clock: list[datetime],
    ) -> None:
        """Otherwise every tick would republish a batch another one is in the middle of."""
        await say(log, logging_thread, "one")
        row = await conversation(db_session)
        row.flush_id = "in flight"
        row.flush_started_at = AT
        row.flush_through_id = 10_000
        await db_session.commit()

        clock[0] = AT + FLUSH_RETRY_AFTER - timedelta(seconds=1)
        await flusher.flush_once()

        assert github.comments == []

    async def test_dying_after_github_accepted_it_publishes_twice(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        db_session: AsyncSession,
        clock: list[datetime],
    ) -> None:
        """The one window this cannot close, pinned here so nobody quietly turns it into silent
        loss instead. Between GitHub accepting the comment and the rows being deleted there is no
        transaction that covers both, and losing part of a transcript is the worse outcome.
        """
        await say(log, logging_thread, "one")
        clock[0] = AT + QUIET
        # Claimed and sent, then the process died before the delete. What survives is exactly
        # this: the claim, the rows, and a comment already live on GitHub.
        row = await conversation(db_session)
        row.flush_id = "sent but never recorded"
        row.flush_started_at = clock[0]
        row.flush_through_id = 10_000
        await db_session.commit()
        await github.add_comment(payloads.OWNER, payloads.REPO, 7, "the first one")

        clock[0] = clock[0] + FLUSH_RETRY_AFTER
        await flusher.flush_once()

        assert len(github.comments) == 2, "the duplicate is the documented cost, not a regression"

    async def test_everything_in_a_batch_deleted_before_it_went_out(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        db_session: AsyncSession,
        clock: list[datetime],
    ) -> None:
        """Which is the outcome the delete handler exists to produce, so it must not post an
        empty comment or strand the claim."""
        await say(log, logging_thread, "one")
        row = await conversation(db_session)
        row.flush_id = "abandoned"
        row.flush_started_at = AT
        row.flush_through_id = 10_000
        await db_session.commit()
        await log.forget([500])

        clock[0] = AT + FLUSH_RETRY_AFTER
        await flusher.flush_once()

        assert github.comments == []
        db_session.expire_all()
        assert (await conversation(db_session)).flush_id is None

    async def test_an_emptied_claim_starts_the_next_batch_at_no_failures(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        clock: list[datetime],
    ) -> None:
        """Issue #268. A batch failed all but once, and then everything in it was deleted in
        Discord. Clearing that claim is the batch being over, as publishing it or
        giving up on it is, so its failures must not be counted against the next batch, which
        would otherwise be dropped after a single refusal."""
        await say(log, logging_thread, "one")
        row = await conversation(db_session)
        row.flush_id = "failing on a refusal"
        row.flush_started_at = AT
        row.flush_through_id = 10_000
        row.failed_flushes = MOST_ATTEMPTS - 1
        await db_session.commit()
        await log.forget([500])

        clock[0] = AT + FLUSH_RETRY_AFTER
        await flusher.flush_once()

        db_session.expire_all()
        assert (await conversation(db_session)).failed_flushes == 0

        await say(log, logging_thread, "said after the refusals", minute=10)
        github.write_error = REFUSED
        clock[0] = AT + timedelta(minutes=10) + QUIET
        await flusher.flush_once()

        said = [what for where, what in threads.posts if where == logging_thread]
        assert not any("could not be published to GitHub" in what for what in said)
        db_session.expire_all()
        assert await waiting(db_session) == 1, "the next batch was dropped after one refusal"


def seized_while_publishing(
    flusher: TranscriptFlusher,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Have another pass take the claim over while this one is waiting on GitHub.

    What a publish that outlives `FLUSH_RETRY_AFTER` looks like from a second replica: the claim
    reads as abandoned and is seized, and the first pass finishes afterwards all the same.
    """
    published = flusher._publisher.publish

    async def publish_after_another_pass_took_over(found, lines, *, thread_id):
        async with sessionmaker() as session, session.begin():
            row = await conversation(session)
            assert row.flush_id is not None
            seized = await ConversationStore(session).seize(
                row.id, flush_id="the new holder", held=row.flush_id, now=AT + 2 * FLUSH_RETRY_AFTER
            )
            assert seized
        await published(found, lines, thread_id=thread_id)

    monkeypatch.setattr(flusher._publisher, "publish", publish_after_another_pass_took_over)


class TestAPassWhoseClaimWasTakenOver:
    """Issue #268. A claim is taken by flush id, so it is let go and counted against by it too."""

    async def test_finishing_leaves_the_new_holders_claim_standing(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
        clock: list[datetime],
    ) -> None:
        """Released by conversation alone, the slow pass would free a claim that is not its own,
        and the next tick could claim the following batch beside the pass still holding this one.
        What it published is still deleted: those rows are on GitHub now, and keeping them would
        only have the new holder post them a second time."""
        await say(log, logging_thread, "one")
        seized_while_publishing(flusher, db_sessionmaker, monkeypatch)
        clock[0] = AT + QUIET

        await flusher.flush_once()

        assert len(github.comments) == 1
        db_session.expire_all()
        row = await conversation(db_session)
        assert row.flush_id == "the new holder", "the slow pass released somebody else's claim"
        assert await waiting(db_session) == 0

    async def test_a_refusal_is_not_counted_against_the_new_holder(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
        clock: list[datetime],
    ) -> None:
        """One failure short of giving up, so a count landing on the wrong claim would drop the
        new holder's batch out from under it and tell the thread so."""
        await say(log, logging_thread, "one")
        row = await conversation(db_session)
        row.flush_id = "an earlier pass"
        row.flush_started_at = AT
        row.flush_through_id = 10_000
        row.failed_flushes = MOST_ATTEMPTS - 1
        await db_session.commit()
        seized_while_publishing(flusher, db_sessionmaker, monkeypatch)
        github.write_error = REFUSED
        clock[0] = AT + FLUSH_RETRY_AFTER

        await flusher.flush_once()

        said = [what for where, what in threads.posts if where == logging_thread]
        assert not any("could not be published to GitHub" in what for what in said)
        db_session.expire_all()
        row = await conversation(db_session)
        assert (row.flush_id, row.failed_flushes) == ("the new holder", MOST_ATTEMPTS - 1)
        assert await waiting(db_session) == 1, "the new holder's batch was dropped"


class TestWhenGitHubSaysNo:
    async def test_its_reason_is_for_the_thread_and_not_for_the_log(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        clock: list[datetime],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Issue #216. It answers a request whose body is the transcript, so it may quote it."""
        await say(log, logging_thread, "one")
        github.write_error = REFUSED
        clock[0] = AT + QUIET

        with caplog.at_level(logging.INFO):
            await flusher.flush_once()

        assert "could not publish the transcript" in caplog.text
        assert "GitHub refused it" in caplog.text
        assert "body is too long" not in caplog.text

    async def test_the_claim_is_kept_so_the_retry_waits(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        db_session: AsyncSession,
        clock: list[datetime],
    ) -> None:
        """Releasing it would have the next tick, a few seconds later, try the same batch again,
        which is a write a second at GitHub for a body it has just said no to."""
        await say(log, logging_thread, "one")
        github.write_error = REFUSED
        clock[0] = AT + QUIET

        await flusher.flush_once()

        db_session.expire_all()
        row = await conversation(db_session)
        assert row.flush_id is not None
        assert row.failed_flushes == 1
        assert await waiting(db_session) == 1, "what was said is still there to try again"

    async def test_it_is_published_once_github_comes_back(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        db_session: AsyncSession,
        clock: list[datetime],
    ) -> None:
        await say(log, logging_thread, "one")
        github.write_error = REFUSED
        clock[0] = AT + QUIET
        await flusher.flush_once()

        github.write_error = None
        clock[0] = clock[0] + FLUSH_RETRY_AFTER
        await flusher.flush_once()

        assert len(github.comments) == 1
        db_session.expire_all()
        assert (await conversation(db_session)).failed_flushes == 0, "the count did not reset"

    async def test_it_is_given_up_on_eventually_and_the_thread_is_told(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        clock: list[datetime],
        numbers: Numbers,
    ) -> None:
        """The people whose words were captured are the ones who need to know they were not
        published, and the thread is the only place they will see it."""
        await say(log, logging_thread, "one")
        github.write_error = REFUSED
        clock[0] = AT + QUIET

        for _ in range(MOST_ATTEMPTS):
            await flusher.flush_once()
            clock[0] = clock[0] + FLUSH_RETRY_AFTER

        said = [what for where, what in threads.posts if where == logging_thread][-1]
        assert "could not be published to GitHub" in said
        db_session.expire_all()
        assert await waiting(db_session) == 0, "the batch was not dropped"
        # The last of them gave up, which is not a retry.
        assert numbers.counted("shannon_retries_total") == {
            ("github_other", "transcript"): MOST_ATTEMPTS - 1
        }

    async def test_the_notice_counts_only_what_was_dropped(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        clock: list[datetime],
    ) -> None:
        """What is said while the retries go on waits behind the claim and is published later,
        so counting it as dropped tells people words were lost that were not."""
        await say(log, logging_thread, "one", "two")
        github.write_error = REFUSED
        clock[0] = AT + QUIET
        await flusher.flush_once()
        await say(log, logging_thread, "three", "four", "five", minute=1, first_id=600)

        for _ in range(MOST_ATTEMPTS - 1):
            clock[0] = clock[0] + FLUSH_RETRY_AFTER
            await flusher.flush_once()

        said = [what for where, what in threads.posts if where == logging_thread][-1]
        assert "The 2 messages waiting to go out have been dropped" in said
        db_session.expire_all()
        assert await waiting(db_session) == 3, "what was said after the claim was dropped too"

    async def test_logging_carries_on_after_a_batch_is_given_up_on(
        self, log: ConversationLog, logging_thread: int
    ) -> None:
        """The next batch may well work. Giving up on one is not giving up on the thread."""
        assert log.is_logging(logging_thread) is True


class TestWhenGitHubIsDown:
    """Issue #324. GitHub down or rate limiting says nothing about the batch, so it is held for as
    long as a delivery is and not dropped after `MOST_ATTEMPTS` - 25 minutes, where the queue rides
    out about two hours of the same outage."""

    async def fail_through(
        self, flusher: TranscriptFlusher, clock: list[datetime], until_when: datetime
    ) -> None:
        """A pass at every retry until `until_when`, starting at the first one after the quiet
        gap or carrying on from where the last call left the clock."""
        clock[0] = max(clock[0], AT + QUIET)
        while clock[0] <= until_when:
            await flusher.flush_once()
            clock[0] = clock[0] + FLUSH_RETRY_AFTER

    @pytest.mark.parametrize(
        "error",
        [
            DOWN,
            GitHubUnavailableError("Could not reach GitHub: timed out"),
            GitHubRateLimitError("spent", retry_after=60),
        ],
        ids=["a 5xx", "no answer", "rate limited"],
    )
    async def test_it_is_not_counted_and_the_batch_is_kept(
        self,
        error: ShannonError,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        clock: list[datetime],
    ) -> None:
        """Well past `MOST_ATTEMPTS` passes, and nothing is dropped or said in the thread."""
        await say(log, logging_thread, "one")
        github.write_error = error

        await self.fail_through(flusher, clock, AT + 3 * MOST_ATTEMPTS * FLUSH_RETRY_AFTER)

        said = [what for where, what in threads.posts if where == logging_thread]
        assert not any("could not be published to GitHub" in what for what in said)
        db_session.expire_all()
        row = await conversation(db_session)
        assert row.failed_flushes == 0, "an outage was counted against the batch"
        assert row.flush_id is not None, "the claim was let go, so the retry would not wait"
        assert await waiting(db_session) == 1

    async def test_it_is_published_once_github_comes_back(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        db_session: AsyncSession,
        clock: list[datetime],
    ) -> None:
        await say(log, logging_thread, "one")
        github.write_error = DOWN
        await self.fail_through(flusher, clock, AT + HELD_THROUGH_OUTAGE - FLUSH_RETRY_AFTER)

        github.write_error = None
        await flusher.flush_once()

        assert len(github.comments) == 1
        db_session.expire_all()
        assert await waiting(db_session) == 0

    async def test_it_is_given_up_on_once_held_as_long_as_a_delivery(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        clock: list[datetime],
    ) -> None:
        """Measured from the oldest message waiting, not from the first failure nor from when the
        flusher started: that is how long what was said has been off GitHub, and the window is the
        queue's own. What is said during the outage waits behind the claim, and is neither what
        the window is measured from nor dropped with the batch."""
        await say(log, logging_thread, "one", minute=5)
        await say(log, logging_thread, "two", minute=14, first_id=501)
        github.write_error = DOWN
        # The flusher started at minute 0. Quiet from minute 15, so the first claim and failure
        # are at minute 16, and the passes fall at 16, 21 ... 121, 126. The window runs out at 120
        # from the start, at 125 from the oldest message, at 136 from the first failure, and at
        # 137 from the newest message, said below.
        await self.fail_through(flusher, clock, AT + timedelta(minutes=16))
        db_session.expire_all()
        assert (await conversation(db_session)).flush_id is not None, "not claimed at minute 16"
        await say(log, logging_thread, "said during the outage", minute=17, first_id=600)

        oldest = AT + timedelta(minutes=5)
        await self.fail_through(flusher, clock, oldest + HELD_THROUGH_OUTAGE - timedelta(seconds=1))
        db_session.expire_all()
        assert await waiting(db_session) == 3, "given up on before the window was out"

        assert clock[0] == oldest + HELD_THROUGH_OUTAGE + timedelta(minutes=1)
        await flusher.flush_once()

        said = [what for where, what in threads.posts if where == logging_thread][-1]
        assert "The 2 messages waiting to go out have been dropped" in said
        db_session.expire_all()
        assert await waiting(db_session) == 1, "the batch was not dropped, or took the rest along"

    async def test_a_refusal_after_an_outage_is_counted_as_the_first(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        db_session: AsyncSession,
        clock: list[datetime],
    ) -> None:
        """The outage did not use up any of the attempts meant for a body GitHub will not take."""
        await say(log, logging_thread, "one")
        github.write_error = DOWN
        await self.fail_through(flusher, clock, AT + 2 * MOST_ATTEMPTS * FLUSH_RETRY_AFTER)

        github.write_error = REFUSED
        await flusher.flush_once()

        db_session.expire_all()
        assert (await conversation(db_session)).failed_flushes == 1
        assert await waiting(db_session) == 1

    async def test_an_outage_does_not_save_a_batch_github_refuses(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        db_session: AsyncSession,
        clock: list[datetime],
    ) -> None:
        """Refusals still add up across outage passes in between, so a body GitHub will never
        take is dropped after `MOST_ATTEMPTS` of them and not held for the outage window."""
        await say(log, logging_thread, "one")
        clock[0] = AT + QUIET
        for attempt in range(2 * MOST_ATTEMPTS - 1):
            github.write_error = REFUSED if attempt % 2 == 0 else DOWN
            await flusher.flush_once()
            clock[0] = clock[0] + FLUSH_RETRY_AFTER

        db_session.expire_all()
        assert await waiting(db_session) == 0, "the refusals stopped counting"

    @pytest.mark.parametrize(
        "error",
        [
            ShannonError("something else went wrong"),
            GitHubUnavailableError("GitHub returned 410 for /comments", status=410),
            GitHubUnavailableError("GitHub redirected /comments to another host", status=301),
        ],
        ids=["not GitHub's", "a 410", "a redirect"],
    )
    async def test_any_other_failure_still_counts(
        self,
        error: ShannonError,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        db_session: AsyncSession,
        clock: list[datetime],
    ) -> None:
        """Only GitHub's own unavailability is held. GitHub answering with a status the transport
        has no name for is still GitHub turning this batch down, and what the flusher cannot tell
        apart from a fault in the batch keeps the old count."""
        await say(log, logging_thread, "one")
        github.write_error = error
        clock[0] = AT + QUIET

        await flusher.flush_once()

        db_session.expire_all()
        assert (await conversation(db_session)).failed_flushes == 1

    async def test_a_pass_whose_claim_was_taken_over_gives_nothing_up(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
        clock: list[datetime],
    ) -> None:
        """Issue #268, through an outage. Past the window, but the claim is the new holder's, and
        giving up here would drop its batch out from under it."""
        await say(log, logging_thread, "one")
        row = await conversation(db_session)
        row.flush_id = "an earlier pass"
        row.flush_started_at = AT
        row.flush_through_id = 10_000
        await db_session.commit()
        seized_while_publishing(flusher, db_sessionmaker, monkeypatch)
        github.write_error = DOWN
        clock[0] = AT + HELD_THROUGH_OUTAGE + FLUSH_RETRY_AFTER

        await flusher.flush_once()

        said = [what for where, what in threads.posts if where == logging_thread]
        assert not any("could not be published to GitHub" in what for what in said)
        db_session.expire_all()
        assert (await conversation(db_session)).flush_id == "the new holder"
        assert await waiting(db_session) == 1, "the new holder's batch was dropped"

    async def test_what_waited_out_a_restart_gets_the_whole_window_again(
        self,
        log: ConversationLog,
        logging_thread: int,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        clock: list[datetime],
    ) -> None:
        """The bot was down for longer than the window with messages waiting, and GitHub is down
        when it comes back. Measured from the oldest message alone, the batch would be dropped on
        its first try. It is held from the restart instead."""
        await say(log, logging_thread, "one")
        up = AT + 3 * HELD_THROUGH_OUTAGE
        clock[0] = up
        flusher = TranscriptFlusher(
            db_sessionmaker,
            TranscriptPublisher(github),
            threads,
            quiet_gap=QUIET,
            tick=timedelta(seconds=5),
            held_through_outage=HELD_THROUGH_OUTAGE,
            now=lambda: clock[0],
        )
        github.write_error = DOWN

        await self.fail_through(flusher, clock, up + HELD_THROUGH_OUTAGE - timedelta(seconds=1))
        db_session.expire_all()
        assert await waiting(db_session) == 1, "dropped before the window from the restart was out"

        await flusher.flush_once()
        said = [what for where, what in threads.posts if where == logging_thread][-1]
        assert "could not be published to GitHub" in said
        db_session.expire_all()
        assert await waiting(db_session) == 0

    async def test_a_short_window_still_holds_an_outage_for_half_an_hour(
        self,
        log: ConversationLog,
        logging_thread: int,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        clock: list[datetime],
    ) -> None:
        """A low `SHANNON_WORKER_MAX_ATTEMPTS` makes the queue's window minutes long. An outage is
        still held for as long as `MOST_ATTEMPTS` passes take, from the oldest message."""
        flusher = TranscriptFlusher(
            db_sessionmaker,
            TranscriptPublisher(github),
            threads,
            quiet_gap=QUIET,
            tick=timedelta(seconds=5),
            held_through_outage=timedelta(0),
            now=lambda: clock[0],
        )
        await say(log, logging_thread, "one")
        github.write_error = DOWN

        await self.fail_through(
            flusher, clock, AT + QUIET + (MOST_ATTEMPTS - 1) * FLUSH_RETRY_AFTER
        )
        db_session.expire_all()
        assert await waiting(db_session) == 1, "dropped before a refusal would have been"

        await flusher.flush_once()
        db_session.expire_all()
        assert await waiting(db_session) == 0, "held past the floor"

    async def test_the_store_answers_the_count_as_it_stands(
        self, log: ConversationLog, logging_thread: int, db_session: AsyncSession
    ) -> None:
        """Left as it is, and still nothing for a claim that is not the caller's (#268)."""
        await say(log, logging_thread, "one")
        row = await conversation(db_session)
        row.flush_id = "this pass"
        row.failed_flushes = 2
        await db_session.commit()
        store = ConversationStore(db_session)

        assert await store.note_failure(row.id, flush_id="this pass", counted=False) == 2
        assert await store.note_failure(row.id, flush_id="another pass", counted=False) is None
        assert await store.note_failure(row.id, flush_id="this pass") == 3


class TestWhenTheItemHasMovedOrGone:
    async def test_a_relocated_item_still_gets_what_its_old_thread_said(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        registered: Repository,
        github: FakeGitHubClient,
        db_session: AsyncSession,
        clock: list[datetime],
    ) -> None:
        """A /set_channel mid-batch moves the item's pointer, not the conversation. The words
        were said in the old thread, so the comment links there."""
        await say(log, logging_thread, "said before the move")
        await db_session.execute(
            update(TrackedItem)
            .where(TrackedItem.discord_thread_id == logging_thread)
            .values(discord_thread_id=888888)
        )
        await db_session.commit()
        clock[0] = AT + QUIET

        await flusher.flush_once()

        assert len(github.comments) == 1
        where, number, body = github.comments[0]
        assert (where, number) == (FULL_NAME, 7)
        assert "said before the move" in body
        assert f"/channels/{registered.discord_guild_id}/{logging_thread}" in body
        db_session.expire_all()
        assert await waiting(db_session) == 0

    async def test_an_item_deleted_mid_flush_drops_the_batch(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        clock: list[datetime],
    ) -> None:
        """A narrow race: the item row goes after the pass claimed the batch. Nothing will
        ever make it sendable, so holding it would mean retrying for ever."""
        take = flusher._take

        async def take_then_delete_the_item(batch: PendingBatch, now: datetime) -> object:
            claim = await take(batch, now)
            async with db_sessionmaker() as session, session.begin():
                await session.execute(delete(TrackedItem))
            return claim

        monkeypatch.setattr(flusher, "_take", take_then_delete_the_item)
        await say(log, logging_thread, "one")
        clock[0] = AT + QUIET

        with caplog.at_level(logging.INFO, logger="shannon.services.transcripts.flush"):
            await flusher.flush_once()

        assert github.comments == []
        assert "has no item any more, dropping what it was holding" in caplog.text
        db_session.expire_all()
        assert await waiting(db_session) == 0


async def test_one_conversation_failing_does_not_take_the_pass_with_it(
    flusher: TranscriptFlusher,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    log: ConversationLog,
    logging_thread: int,
    clock: list[datetime],
) -> None:
    """What the poller learned the hard way. A pass that stopped at the first bad conversation
    would leave every one behind it unpublished, and the log would name only the first."""
    await say(log, logging_thread, "one")
    clock[0] = AT + QUIET

    async def explode(*_: object, **__: object) -> None:
        raise RuntimeError("something nobody expected")

    monkeypatch.setattr(flusher, "_one", explode)

    with caplog.at_level("ERROR", logger="shannon.services.transcripts.flush"):
        await flusher.flush_once()

    assert "carrying on" in caplog.text


async def test_a_cancelled_pass_is_not_swallowed(
    flusher: TranscriptFlusher,
    monkeypatch: pytest.MonkeyPatch,
    log: ConversationLog,
    logging_thread: int,
    clock: list[datetime],
) -> None:
    """Shutdown cancels the task, and a catch-all that ate it would leave the process waiting out
    its whole grace period on a flusher that had already been told to go."""
    await say(log, logging_thread, "one")
    clock[0] = AT + QUIET

    async def cancelled(*_: object, **__: object) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(flusher, "_one", cancelled)

    with pytest.raises(asyncio.CancelledError):
        await flusher.flush_once()


class TestTheLoop:
    async def test_it_publishes_until_it_is_asked_to_stop(
        self,
        flusher: TranscriptFlusher,
        log: ConversationLog,
        logging_thread: int,
        github: FakeGitHubClient,
        clock: list[datetime],
    ) -> None:
        await say(log, logging_thread, "one")
        clock[0] = AT + QUIET

        running = asyncio.create_task(flusher.run_forever())
        await until(lambda: bool(github.comments))
        flusher.stop()
        await asyncio.wait_for(running, timeout=5)

        assert len(github.comments) == 1

    async def test_a_stop_mid_pass_leaves_the_rest_unclaimed(
        self,
        flusher: TranscriptFlusher,
        log: ConversationLog,
        logging_thread: int,
        sync_service: ItemSyncService,
        pr_event,
        github: FakeGitHubClient,
        monkeypatch: pytest.MonkeyPatch,
        db_session: AsyncSession,
        clock: list[datetime],
    ) -> None:
        """Shutdown waits out a grace, then cancels. A pass that went on claiming after the stop
        would be cut off mid-POST, and its claim would hold the batch back for the retry window
        and then publish it twice. Unstarted, it holds no claim and the next process takes it."""
        other = await sync_service.sync(pr_event("opened", id=99, number=8))
        assert other.thread_id is not None
        await log.start(thread_id=other.thread_id, by=WHO)
        await say(log, logging_thread, "one")
        await say(log, other.thread_id, "two", first_id=600)
        clock[0] = AT + QUIET

        add_comment = github.add_comment

        async def stopping_after(owner: str, name: str, number: int, body: str) -> None:
            await add_comment(owner, name, number, body)
            flusher.stop()

        monkeypatch.setattr(github, "add_comment", stopping_after)

        await flusher.flush_once()

        assert len(github.comments) == 1
        db_session.expire_all()
        assert await waiting(db_session) == 1
        rows = list(await db_session.scalars(select(LoggedConversation)))
        assert [row.flush_id for row in rows] == [None, None]

    async def test_being_cancelled_ends_it_rather_than_being_logged_and_retried(
        self, flusher: TranscriptFlusher, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Shutdown asks first and cancels if that is not enough, and a loop that treated the
        cancellation as one more failure to carry on from would never end.

        Written out rather than left to the exception hierarchy. `CancelledError` is a
        `BaseException`, so the catch-all below would not reach it either way; this says the
        intention where somebody reading the loop is looking.
        """

        async def cancelled() -> None:
            raise asyncio.CancelledError

        monkeypatch.setattr(flusher, "flush_once", cancelled)

        with pytest.raises(asyncio.CancelledError):
            await flusher.run_forever()

    async def test_a_pass_that_raises_does_not_end_the_loop(
        self,
        flusher: TranscriptFlusher,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A flusher that died would take the feature with it until a restart, and nothing but one
        line in the log would say so.

        The tick is cut rather than stepped around, and that distinction is the whole of it.
        Reaching a second pass means the sleep between passes timing out, and this is the only
        flusher test that takes that arm: anything that woke the loop another way would be faster
        and would stop covering it. `_tick` is read in `run_forever` on every turn, so setting it
        here bites on the next one.
        """
        passes = []

        async def explode() -> None:
            passes.append(1)
            raise RuntimeError("the database went away")

        monkeypatch.setattr(flusher, "_tick", timedelta(milliseconds=10))
        monkeypatch.setattr(flusher, "flush_once", explode)

        with caplog.at_level("ERROR", logger="shannon.services.transcripts.flush"):
            running = asyncio.create_task(flusher.run_forever())
            await until(lambda: len(passes) >= 2)
            flusher.stop()
            await asyncio.wait_for(running, timeout=5)

        assert "carrying on" in caplog.text


class TestClaimsThatCannotBeActedOn:
    async def test_a_half_written_claim_is_left_alone(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        db_session: AsyncSession,
        clock: list[datetime],
    ) -> None:
        """The three claim columns are written and cleared together, and nothing in the database
        enforces that. A row holding a flush id and no stamp says nothing about how old it is, so
        it is skipped rather than guessed at."""
        await say(log, logging_thread, "one")
        row = await conversation(db_session)
        row.flush_id = "half written"
        row.flush_started_at = None
        row.flush_through_id = None
        await db_session.commit()

        clock[0] = AT + FLUSH_RETRY_AFTER
        await flusher.flush_once()

        assert github.comments == []

    async def test_a_claim_somebody_else_took_first_is_left_to_them(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        clock: list[datetime],
    ) -> None:
        """Two passes can both read the same abandoned claim. The seize is guarded on the claim
        still being the one that was read, so only one of them republishes it."""
        await say(log, logging_thread, "one")
        row = await conversation(db_session)
        row.flush_id = "abandoned"
        row.flush_started_at = AT
        row.flush_through_id = 10_000
        await db_session.commit()

        async def taken(*_: object, **__: object) -> bool:
            return False

        monkeypatch.setattr(ConversationStore, "seize", taken)
        clock[0] = AT + FLUSH_RETRY_AFTER
        await flusher.flush_once()

        assert github.comments == []

    async def test_a_batch_emptied_between_reading_it_and_loading_it(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        clock: list[datetime],
    ) -> None:
        """A narrow race rather than an ordinary path: the rows are deleted after the pass has
        listed the conversation and before it reads them. Guarded because the alternative is
        posting a comment with a heading and nothing under it.
        """

        async def nothing(*_: object, **__: object) -> tuple[list[object], list[int]]:
            return [], []

        monkeypatch.setattr(flusher, "_lines", nothing)
        await say(log, logging_thread, "one")
        clock[0] = AT + QUIET

        await flusher.flush_once()

        assert github.comments == []
        db_session.expire_all()
        assert (await conversation(db_session)).flush_id is None, "the claim was stranded"


async def test_a_thread_that_will_not_take_the_give_up_notice(
    log: ConversationLog,
    flusher: TranscriptFlusher,
    logging_thread: int,
    github: FakeGitHubClient,
    threads: FakeThreadGateway,
    db_session: AsyncSession,
    caplog: pytest.LogCaptureFixture,
    clock: list[datetime],
) -> None:
    """The batch has already been dropped by then, so a thread that refuses the line is not a
    reason to keep retrying a batch that has been given up on."""
    await say(log, logging_thread, "one")
    github.write_error = REFUSED
    clock[0] = AT + QUIET
    threads.post_error = RuntimeError("Discord said no")

    with caplog.at_level("WARNING", logger="shannon.services.transcripts.flush"):
        for _ in range(MOST_ATTEMPTS):
            await flusher.flush_once()
            clock[0] = clock[0] + FLUSH_RETRY_AFTER

    [record] = [r for r in caplog.records if "could not say in thread" in r.getMessage()]
    assert record.exc_info is not None, "the warning dropped why the notice failed"
    assert record.exc_info[1] is threads.post_error
    db_session.expire_all()
    assert await waiting(db_session) == 0


async def test_nor_does_the_log_get_githubs_words_from_it(
    log: ConversationLog,
    flusher: TranscriptFlusher,
    logging_thread: int,
    github: FakeGitHubClient,
    threads: FakeThreadGateway,
    caplog: pytest.LogCaptureFixture,
    clock: list[datetime],
) -> None:
    """Issue #216. The notice fails while the refusal is being dealt with, and a traceback prints
    what an error was raised during."""
    await say(log, logging_thread, "one")
    github.write_error = REFUSED
    clock[0] = AT + QUIET
    threads.post_error = RuntimeError("Discord said no")

    with caplog.at_level(logging.INFO):
        for _ in range(MOST_ATTEMPTS):
            await flusher.flush_once()
            clock[0] = clock[0] + FLUSH_RETRY_AFTER

    assert "could not say in thread" in caplog.text
    assert "RuntimeError: Discord said no" in caplog.text
    assert "body is too long" not in caplog.text


class TestWhoWasTagged:
    """Issue #121, end to end. Tagging somebody in the thread has to reach their GitHub account."""

    async def test_a_tagged_member_link_knows_is_a_live_mention(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        db_session: AsyncSession,
        registered: Repository,
        clock: list[datetime],
    ) -> None:
        await UserLinkStore(db_session).link(
            guild_id=registered.discord_guild_id,
            discord_user_id=BOB,
            github_username="bob-gh",
            github_user_id=2,
        )
        await db_session.commit()
        await say(log, logging_thread, f"hey <@{BOB}> look", mentions={BOB: "Bob"})
        clock[0] = AT + QUIET

        await flusher.flush_once()

        assert "@bob-gh" in github.comments[0][2]

    async def test_a_tagged_member_it_does_not_know_rings_nobody(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        clock: list[datetime],
    ) -> None:
        """The live bug closed coming the other way: a display name that happens to match a login
        used to reach GitHub intact and subscribe a stranger to the item."""
        await say(log, logging_thread, f"hey <@{BOB}> look", mentions={BOB: "torvalds"})
        clock[0] = AT + QUIET

        await flusher.flush_once()

        body = github.comments[0][2]
        assert "torvalds" in body
        assert "@torvalds" not in body

    async def test_what_somebody_typed_is_still_defused_beside_a_live_one(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        db_session: AsyncSession,
        registered: Repository,
        clock: list[datetime],
    ) -> None:
        await UserLinkStore(db_session).link(
            guild_id=registered.discord_guild_id,
            discord_user_id=BOB,
            github_username="bob-gh",
            github_user_id=2,
        )
        await db_session.commit()
        await say(
            log,
            logging_thread,
            f"<@{BOB}> is @octocat upstream?",
            mentions={BOB: "Bob"},
        )
        clock[0] = AT + QUIET

        await flusher.flush_once()

        body = github.comments[0][2]
        assert "@bob-gh" in body
        assert "@octocat" not in body

    async def test_a_link_that_went_away_falls_back_to_the_name(
        self,
        log: ConversationLog,
        flusher: TranscriptFlusher,
        logging_thread: int,
        github: FakeGitHubClient,
        db_session: AsyncSession,
        registered: Repository,
        clock: list[datetime],
    ) -> None:
        """The flush answers from the link table at publish time rather than at capture, so the
        failure direction is towards naming somebody rather than towards ringing the wrong one."""
        await UserLinkStore(db_session).link(
            guild_id=registered.discord_guild_id,
            discord_user_id=BOB,
            github_username="bob-gh",
            github_user_id=2,
        )
        await db_session.commit()
        await say(log, logging_thread, f"hey <@{BOB}>", mentions={BOB: "Bob"})
        await db_session.execute(delete(UserLink).where(UserLink.discord_user_id == BOB))
        await db_session.commit()
        clock[0] = AT + QUIET

        await flusher.flush_once()

        body = github.comments[0][2]
        assert "@bob-gh" not in body
        assert "Bob" in body
