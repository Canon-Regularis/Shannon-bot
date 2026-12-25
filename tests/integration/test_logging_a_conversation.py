"""Turning the publishing of a thread on and off.

Issue #103. The two things worth reading closely here are the notice and the ordering.

The notice is posted into the thread before anything is armed, and a thread that refuses it means
the command fails and nothing is captured. Everybody else in the thread is about to have their
words published into a repository, and an ephemeral reply is seen by exactly one person.

The ordering is commit first, then the set. The other way round looks safer, since clearing a set
cannot fail, but a commit that then failed would leave the row open and the set clear, and the next
restart would reload that row and quietly resume publishing people's words after they had been told
it had stopped.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shannon.db.models import LoggedConversation, LoggedMessage, Repository, TrackedItem
from shannon.db.stores.conversations import ConversationStore
from shannon.discord_bot.capture import CapturedMessage
from shannon.discord_bot.panels import Panel
from shannon.domain.enums import ObjectType
from shannon.services.locating import NotAnItemThreadError
from shannon.services.sync.items import build_item_sync
from shannon.services.sync.policies import IssuePolicy
from shannon.services.transcripts.log import (
    AlreadyLoggingError,
    CannotLogError,
    ConversationLog,
    NotLoggingError,
)
from tests.fakes.threads import FakeThreadGateway
from tests.support import github_payloads as payloads

pytestmark = pytest.mark.integration

WHO = 4242
LATER = 4243
FULL_NAME = f"{payloads.OWNER}/{payloads.REPO}"
ITEM = (FULL_NAME, 7)


@pytest.fixture
def clock() -> list[datetime]:
    return [datetime(2026, 9, 18, 14, 0, tzinfo=UTC)]


@pytest.fixture
def log(
    db_sessionmaker: async_sessionmaker[AsyncSession],
    threads: FakeThreadGateway,
    clock: list[datetime],
) -> ConversationLog:
    return ConversationLog(db_sessionmaker, threads, now=lambda: clock[0])


def notices(threads: FakeThreadGateway, thread_id: int) -> list[str]:
    return [said for where, said in threads.posts if where == thread_id]


def a_message_in(thread_id: int) -> CapturedMessage:
    return CapturedMessage(
        thread_id=thread_id,
        message_id=501,
        author_id=77,
        author_display_name="alice",
        content="hello",
        said_at=datetime(2026, 9, 18, 14, 1, tzinfo=UTC),
        mentions={},
    )


async def held(session: AsyncSession) -> list[LoggedMessage]:
    found = await session.scalars(select(LoggedMessage))
    return list(found)


async def channel_of_item(session: AsyncSession) -> int:
    """The channel the one mirrored item's thread is in."""
    item = await session.scalar(select(TrackedItem))
    assert item is not None and item.discord_channel_id is not None
    return item.discord_channel_id


async def the_conversation(session: AsyncSession) -> LoggedConversation:
    session.expire_all()
    row = await session.scalar(select(LoggedConversation))
    assert row is not None
    return row


async def unplace(session: AsyncSession) -> None:
    """Make every conversation one the migration could not fill: its channel not known."""
    await session.execute(update(LoggedConversation).values(discord_channel_id=None))
    await session.commit()


# A channel nothing of ours was ever in.
ELSEWHERE = 31_337


class TestTurningItOn:
    async def test_it_answers_with_the_item_it_publishes_to(
        self, log: ConversationLog, thread_id: int
    ) -> None:
        assert await log.start(thread_id=thread_id, by=WHO) == ITEM

    async def test_the_thread_is_armed(self, log: ConversationLog, thread_id: int) -> None:
        assert log.is_logging(thread_id) is False

        await log.start(thread_id=thread_id, by=WHO)

        assert log.is_logging(thread_id) is True

    async def test_a_row_records_who_turned_it_on_and_when(
        self, log: ConversationLog, thread_id: int, db_session: AsyncSession, clock: list[datetime]
    ) -> None:
        await log.start(thread_id=thread_id, by=WHO)

        row = await db_session.scalar(select(LoggedConversation))
        assert row is not None
        assert (row.started_by_discord_user_id, row.discord_thread_id) == (WHO, thread_id)
        assert row.started_at == clock[0]
        assert row.stopped_at is None

    async def test_the_thread_is_told_before_anybody_is_recorded(
        self, log: ConversationLog, thread_id: int, threads: FakeThreadGateway
    ) -> None:
        await log.start(thread_id=thread_id, by=WHO)

        said = notices(threads, thread_id)[-1]
        assert "Logging to GitHub is on" in said
        assert f"{FULL_NAME}#7" in said

    async def test_the_notice_says_what_is_not_published(
        self, log: ConversationLog, thread_id: int, threads: FakeThreadGateway
    ) -> None:
        """The only place anybody learns the rules, so it has to carry them."""
        await log.start(thread_id=thread_id, by=WHO)

        said = notices(threads, thread_id)[-1]
        assert "Bot messages and attachments are not included" in said
        assert "deleting one before it goes out keeps it out" in said

    async def test_a_thread_that_refuses_the_notice_captures_nothing(
        self, log: ConversationLog, thread_id: int, threads: FakeThreadGateway
    ) -> None:
        """The one ordering here that cannot be turned round. Arming first and announcing after
        can publish the words of people who were never told."""
        threads.post_error = RuntimeError("Discord said no")

        with pytest.raises(RuntimeError):
            await log.start(thread_id=thread_id, by=WHO)

        assert log.is_logging(thread_id) is False


class TestTurningItOff:
    async def test_the_thread_is_disarmed(self, log: ConversationLog, thread_id: int) -> None:
        await log.start(thread_id=thread_id, by=WHO)

        await log.stop(thread_id=thread_id, by=LATER)

        assert log.is_logging(thread_id) is False

    async def test_the_row_is_closed_rather_than_deleted(
        self, log: ConversationLog, thread_id: int, db_session: AsyncSession
    ) -> None:
        """Publishing what people said is worth being able to say afterwards who turned it on."""
        await log.start(thread_id=thread_id, by=WHO)

        await log.stop(thread_id=thread_id, by=LATER)

        row = await db_session.scalar(select(LoggedConversation))
        assert row is not None
        assert row.stopped_at is not None
        assert (row.started_by_discord_user_id, row.stopped_by_discord_user_id) == (WHO, LATER)

    async def test_the_thread_is_told(
        self, log: ConversationLog, thread_id: int, threads: FakeThreadGateway
    ) -> None:
        await log.start(thread_id=thread_id, by=WHO)

        await log.stop(thread_id=thread_id, by=LATER)

        assert "Logging to GitHub is off" in notices(threads, thread_id)[-1]

    async def test_a_thread_that_refuses_the_notice_has_still_stopped(
        self, log: ConversationLog, thread_id: int, threads: FakeThreadGateway
    ) -> None:
        """The state change has already landed, so reporting a failure would have somebody run it
        again and be told it was never logging."""
        await log.start(thread_id=thread_id, by=WHO)
        threads.post_error = RuntimeError("Discord said no")

        assert await log.stop(thread_id=thread_id, by=LATER) == ITEM
        assert log.is_logging(thread_id) is False

    async def test_a_notice_that_could_not_be_posted_says_why(
        self,
        log: ConversationLog,
        thread_id: int,
        threads: FakeThreadGateway,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A lost permission, a deleted thread and a bug would otherwise read the same."""
        await log.start(thread_id=thread_id, by=WHO)
        threads.post_error = RuntimeError("Discord said no")

        with caplog.at_level("WARNING", logger="shannon.services.transcripts.log"):
            await log.stop(thread_id=thread_id, by=LATER)

        [record] = [r for r in caplog.records if "could not say in thread" in r.getMessage()]
        assert record.exc_info is not None, "the warning dropped why the notice failed"
        assert record.exc_info[1] is threads.post_error

    async def test_it_can_be_logged_again_afterwards(
        self, log: ConversationLog, thread_id: int
    ) -> None:
        """What the partial unique index is for. A plain one would mean once ever."""
        await log.start(thread_id=thread_id, by=WHO)
        await log.stop(thread_id=thread_id, by=WHO)

        await log.start(thread_id=thread_id, by=WHO)

        assert log.is_logging(thread_id) is True


class TestWhatItRefuses:
    async def test_starting_twice(self, log: ConversationLog, thread_id: int) -> None:
        await log.start(thread_id=thread_id, by=WHO)

        with pytest.raises(AlreadyLoggingError, match="already being logged"):
            await log.start(thread_id=thread_id, by=WHO)

    async def test_stopping_what_was_never_started(
        self, log: ConversationLog, thread_id: int
    ) -> None:
        with pytest.raises(NotLoggingError, match="not being logged"):
            await log.stop(thread_id=thread_id, by=WHO)

    async def test_a_thread_this_bot_does_not_track(self, log: ConversationLog) -> None:
        with pytest.raises(NotAnItemThreadError):
            await log.start(thread_id=999999, by=WHO)

    async def test_a_project_board_card(
        self, log: ConversationLog, db_session: AsyncSession, registered: Repository
    ) -> None:
        """A draft card has no comment section to publish anything into."""
        db_session.add(
            TrackedItem(
                repository_id=registered.id,
                github_object_id=555,
                github_object_type=ObjectType.TICKET,
                github_object_number=1,
                github_url="",
                title="A card",
                discord_thread_id=7777,
            )
        )
        await db_session.commit()

        with pytest.raises(CannotLogError, match="board card"):
            await log.start(thread_id=7777, by=WHO)

    async def test_two_people_starting_at_the_same_moment(
        self, log: ConversationLog, thread_id: int, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The read above settles the ordinary case; the partial unique index settles this one.

        A pre-check cannot be the authority, because two commands running together both find
        nothing. The insert is what decides, and the loser is told the same thing the reader
        would have told them.
        """

        async def taken(*_: object, **__: object) -> None:
            return None

        monkeypatch.setattr(ConversationStore, "start", taken)

        with pytest.raises(AlreadyLoggingError, match="already being logged"):
            await log.start(thread_id=thread_id, by=WHO)

        assert log.is_logging(thread_id) is False

    async def test_a_refused_start_tells_nobody(
        self, log: ConversationLog, thread_id: int, threads: FakeThreadGateway
    ) -> None:
        """The refusal is checked before the notice, so running it twice does not put a second
        "logging is on" line in front of everybody."""
        await log.start(thread_id=thread_id, by=WHO)
        before = len(notices(threads, thread_id))

        with pytest.raises(AlreadyLoggingError):
            await log.start(thread_id=thread_id, by=WHO)

        assert len(notices(threads, thread_id)) == before


class TestAfterARelocation:
    """/set_channel moves the item's pointer to a new thread, and its open conversation stays on
    the old one. One conversation per item is the rule, so the new thread is judged by the item."""

    async def relocate(
        self, db_session: AsyncSession, threads: FakeThreadGateway, thread_id: int
    ) -> int:
        moved = await threads.create(channel_id=98, name="moved", panel=Panel.of_text("moved"))
        await db_session.execute(
            update(TrackedItem)
            .where(TrackedItem.discord_thread_id == thread_id)
            .values(discord_thread_id=moved.thread_id)
        )
        await db_session.commit()
        return moved.thread_id

    async def test_starting_in_the_new_thread_names_the_old_one(
        self,
        log: ConversationLog,
        thread_id: int,
        db_session: AsyncSession,
        threads: FakeThreadGateway,
    ) -> None:
        """Nothing said in the new thread could be captured, so telling it otherwise is false."""
        await log.start(thread_id=thread_id, by=WHO)
        moved = await self.relocate(db_session, threads, thread_id)

        with pytest.raises(AlreadyLoggingError) as refused:
            await log.start(thread_id=moved, by=WHO)

        assert f"from its earlier thread <#{thread_id}>" in str(refused.value)
        assert "/stop_conversation" in str(refused.value)
        assert notices(threads, moved) == []
        assert log.is_logging(moved) is False

    async def test_stopping_in_the_new_thread_disarms_the_old_one(
        self,
        log: ConversationLog,
        thread_id: int,
        db_session: AsyncSession,
        threads: FakeThreadGateway,
    ) -> None:
        """The store answers with the thread it stopped, and that is the one still armed."""
        await log.start(thread_id=thread_id, by=WHO)
        moved = await self.relocate(db_session, threads, thread_id)

        assert await log.stop(thread_id=moved, by=LATER) == ITEM

        assert log.is_logging(thread_id) is False


class TestComingBackAfterARestart:
    async def test_what_was_logging_is_armed_again(
        self,
        log: ConversationLog,
        thread_id: int,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        threads: FakeThreadGateway,
    ) -> None:
        """Without this every conversation stays armed in the database and captured by nothing,
        and the only sign is a transcript that stopped at the last deploy."""
        await log.start(thread_id=thread_id, by=WHO)

        fresh = ConversationLog(db_sessionmaker, threads)
        await fresh.reload()

        assert fresh.is_logging(thread_id) is True

    async def test_what_was_stopped_is_not(
        self,
        log: ConversationLog,
        thread_id: int,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        threads: FakeThreadGateway,
    ) -> None:
        await log.start(thread_id=thread_id, by=WHO)
        await log.stop(thread_id=thread_id, by=WHO)

        fresh = ConversationLog(db_sessionmaker, threads)
        await fresh.reload()

        assert fresh.is_logging(thread_id) is False

    async def test_a_process_with_nothing_logging_says_nothing(
        self, db_sessionmaker: async_sessionmaker[AsyncSession], threads: FakeThreadGateway
    ) -> None:
        fresh = ConversationLog(db_sessionmaker, threads)

        await fresh.reload()

        assert fresh.is_logging(1) is False


class TestWhenTheThreadGoes:
    async def test_a_deleted_thread_stops_being_logged(
        self, log: ConversationLog, thread_id: int, db_session: AsyncSession
    ) -> None:
        await log.start(thread_id=thread_id, by=WHO)

        await log.forget_threads([thread_id])

        assert log.is_logging(thread_id) is False
        row = await db_session.scalar(select(LoggedConversation))
        assert row is not None and row.stopped_at is not None

    async def test_a_whole_channel_going_stops_the_conversations_in_it(
        self, log: ConversationLog, thread_id: int, db_session: AsyncSession
    ) -> None:
        await log.start(thread_id=thread_id, by=WHO)

        await log.forget_channel(await channel_of_item(db_session))

        assert log.is_logging(thread_id) is False
        assert (await the_conversation(db_session)).stopped_at is not None

    async def test_what_a_deleted_thread_was_holding_never_goes_out(
        self, log: ConversationLog, thread_id: int, db_session: AsyncSession
    ) -> None:
        """Its messages are gone in Discord too, and the thread was told that deleting one keeps
        it out. Left behind, a stopped conversation reads as due and they would be published."""
        await log.start(thread_id=thread_id, by=WHO)
        await log.capture(a_message_in(thread_id))

        await log.forget_threads([thread_id])

        assert await held(db_session) == []

    async def test_what_a_deleted_channel_was_holding_never_goes_out(
        self, log: ConversationLog, thread_id: int, db_session: AsyncSession
    ) -> None:
        await log.start(thread_id=thread_id, by=WHO)
        await log.capture(a_message_in(thread_id))

        await log.forget_channel(await channel_of_item(db_session))

        assert await held(db_session) == []

    async def test_a_conversation_stopped_before_its_thread_went_is_purged_too(
        self, log: ConversationLog, thread_id: int, db_session: AsyncSession
    ) -> None:
        """A stopped conversation holds its tail until the flusher publishes it, and a thread can
        go in between. Its words are gone in Discord all the same."""
        await log.start(thread_id=thread_id, by=WHO)
        await log.capture(a_message_in(thread_id))
        await log.stop(thread_id=thread_id, by=LATER)

        await log.forget_threads([thread_id])

        assert await held(db_session) == []

    async def test_a_conversation_stopped_before_its_channel_went_is_purged_too(
        self, log: ConversationLog, thread_id: int, db_session: AsyncSession
    ) -> None:
        await log.start(thread_id=thread_id, by=WHO)
        await log.capture(a_message_in(thread_id))
        await log.stop(thread_id=thread_id, by=LATER)

        await log.forget_channel(await channel_of_item(db_session))

        assert await held(db_session) == []

    async def test_a_channel_holding_nothing_of_ours_is_silent(
        self, log: ConversationLog, threads: FakeThreadGateway
    ) -> None:
        await log.forget_channel(ELSEWHERE)
        await log.forget_threads([])

        assert threads.lookups == []


class TestWhichChannelAConversationIsIn:
    """Issue #306. A deleted channel stops conversations by the channel their own thread is in.

    The item cannot answer it: a relocation moves the item to a thread in another channel and
    leaves the conversation on the old one. `test_relocation.py` has the whole of that story.
    """

    async def test_a_conversation_records_the_channel_its_thread_is_in(
        self, log: ConversationLog, thread_id: int, db_session: AsyncSession
    ) -> None:
        await log.start(thread_id=thread_id, by=WHO)

        row = await the_conversation(db_session)
        assert row.discord_channel_id == await channel_of_item(db_session)

    async def test_a_relocation_landing_before_the_insert_leaves_the_channel_unknown(
        self, log: ConversationLog, thread_id: int, db_session: AsyncSession
    ) -> None:
        """`start` reads the channel off the item in the insert itself, and only while the item
        still points at the thread. Read after a relocation moved the item on, it would name the
        NEW thread's channel, and a deleted channel would stop the wrong conversation again."""
        item = await db_session.scalar(select(TrackedItem))
        assert item is not None
        await db_session.execute(
            update(TrackedItem).where(TrackedItem.id == item.id).values(discord_thread_id=987_654)
        )
        await db_session.commit()

        opened = await ConversationStore(db_session).start(
            tracked_item_id=item.id,
            discord_thread_id=thread_id,
            started_by=WHO,
            now=datetime(2026, 12, 24, tzinfo=UTC),
        )
        await db_session.commit()

        assert opened is not None
        assert (await the_conversation(db_session)).discord_channel_id is None

    async def test_a_conversation_in_another_channel_is_left_alone(
        self,
        log: ConversationLog,
        thread_id: int,
        db_session: AsyncSession,
        threads: FakeThreadGateway,
    ) -> None:
        await log.start(thread_id=thread_id, by=WHO)
        await log.capture(a_message_in(thread_id))

        await log.forget_channel(ELSEWHERE)

        assert log.is_logging(thread_id) is True
        assert (await the_conversation(db_session)).stopped_at is None
        assert len(await held(db_session)) == 1
        # It knows its channel, so Discord is not asked.
        assert threads.lookups == []

    async def test_one_that_does_not_know_whose_thread_has_gone_is_forgotten(
        self,
        log: ConversationLog,
        thread_id: int,
        db_session: AsyncSession,
        threads: FakeThreadGateway,
    ) -> None:
        """Wherever its thread was, a thread that is gone has nothing left to capture, and what
        it held was deleted with it."""
        await log.start(thread_id=thread_id, by=WHO)
        await log.capture(a_message_in(thread_id))
        await unplace(db_session)
        del threads.threads[thread_id]

        await log.forget_channel(ELSEWHERE)

        assert threads.lookups == [thread_id]
        assert log.is_logging(thread_id) is False
        assert (await the_conversation(db_session)).stopped_at is not None
        assert await held(db_session) == []

    async def test_one_that_does_not_know_and_was_in_the_deleted_channel_goes_with_it(
        self,
        log: ConversationLog,
        thread_id: int,
        db_session: AsyncSession,
    ) -> None:
        """Discord may still answer with the deleted channel for a moment, from its cache."""
        await log.start(thread_id=thread_id, by=WHO)
        await log.capture(a_message_in(thread_id))
        await unplace(db_session)

        await log.forget_channel(await channel_of_item(db_session))

        assert log.is_logging(thread_id) is False
        assert await held(db_session) == []

    async def test_one_that_does_not_know_and_is_elsewhere_is_written_down_and_kept(
        self,
        log: ConversationLog,
        thread_id: int,
        db_session: AsyncSession,
        threads: FakeThreadGateway,
    ) -> None:
        await log.start(thread_id=thread_id, by=WHO)
        await log.capture(a_message_in(thread_id))
        await unplace(db_session)

        await log.forget_channel(ELSEWHERE)

        row = await the_conversation(db_session)
        assert row.discord_channel_id == await channel_of_item(db_session)
        assert row.stopped_at is None
        assert log.is_logging(thread_id) is True
        assert len(await held(db_session)) == 1

        # Written down, so the next deletion does not ask again.
        await log.forget_channel(ELSEWHERE)
        assert threads.lookups == [thread_id]

    async def test_a_stopped_one_holding_nothing_is_not_asked_about(
        self,
        log: ConversationLog,
        thread_id: int,
        db_session: AsyncSession,
        threads: FakeThreadGateway,
    ) -> None:
        """It publishes nothing, so where its thread was no longer matters."""
        await log.start(thread_id=thread_id, by=WHO)
        await log.stop(thread_id=thread_id, by=LATER)
        await unplace(db_session)

        await log.forget_channel(ELSEWHERE)

        assert threads.lookups == []

    async def test_a_stopped_one_still_holding_messages_is_asked_about(
        self,
        log: ConversationLog,
        thread_id: int,
        db_session: AsyncSession,
        threads: FakeThreadGateway,
    ) -> None:
        """The flusher reads a stopped conversation as due, so what it holds would go out."""
        await log.start(thread_id=thread_id, by=WHO)
        await log.capture(a_message_in(thread_id))
        await log.stop(thread_id=thread_id, by=LATER)
        await unplace(db_session)
        del threads.threads[thread_id]

        await log.forget_channel(ELSEWHERE)

        assert threads.lookups == [thread_id]
        assert await held(db_session) == []

    async def test_a_refused_lookup_leaves_it_and_the_rest_still_goes(
        self,
        log: ConversationLog,
        thread_id: int,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        threads: FakeThreadGateway,
        issue_event,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A refusal is not gone: read as gone, it would stop a living conversation and drop
        what it holds. It is asked again at the next deletion."""
        await log.start(thread_id=thread_id, by=WHO)
        await log.capture(a_message_in(thread_id))
        await unplace(db_session)
        issue = await build_item_sync(db_sessionmaker, threads, IssuePolicy()).sync(
            issue_event("opened")
        )
        assert issue.thread_id is not None
        await log.start(thread_id=issue.thread_id, by=WHO)
        issues_channel = threads.threads[issue.thread_id].channel_id
        threads.refuses_every_lookup = True

        with caplog.at_level("WARNING", logger="shannon.services.transcripts.log"):
            await log.forget_channel(issues_channel)

        assert log.is_logging(thread_id) is True
        assert log.is_logging(issue.thread_id) is False
        assert len(await held(db_session)) == 1
        [record] = [r for r in caplog.records if "could not ask Discord" in r.getMessage()]
        assert str(thread_id) in record.getMessage()
        assert record.exc_info is None, "asked again at every connect, so no traceback each time"


class TestAskingWhenTheBotConnects:
    """Discord replays nothing into a new session, so a thread or channel deleted while the bot
    was away is announced by nothing. The connect asks instead, and writes down the channel of a
    conversation #306 could not fill from its item."""

    async def test_one_whose_thread_went_while_the_bot_was_away_is_forgotten(
        self,
        log: ConversationLog,
        thread_id: int,
        db_session: AsyncSession,
        threads: FakeThreadGateway,
    ) -> None:
        await log.start(thread_id=thread_id, by=WHO)
        await log.capture(a_message_in(thread_id))
        await unplace(db_session)
        del threads.threads[thread_id]

        await log.check_the_logged_threads()

        assert log.is_logging(thread_id) is False
        assert (await the_conversation(db_session)).stopped_at is not None
        assert await held(db_session) == []

    async def test_a_restart_does_not_arm_it_again(
        self,
        log: ConversationLog,
        thread_id: int,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        threads: FakeThreadGateway,
    ) -> None:
        await log.start(thread_id=thread_id, by=WHO)
        await unplace(db_session)
        del threads.threads[thread_id]
        await log.check_the_logged_threads()

        fresh = ConversationLog(db_sessionmaker, threads)
        await fresh.reload()

        assert fresh.is_logging(thread_id) is False

    async def test_one_whose_thread_stands_has_its_channel_written_down(
        self,
        log: ConversationLog,
        thread_id: int,
        db_session: AsyncSession,
        threads: FakeThreadGateway,
    ) -> None:
        await log.start(thread_id=thread_id, by=WHO)
        await log.capture(a_message_in(thread_id))
        await unplace(db_session)

        await log.check_the_logged_threads()

        row = await the_conversation(db_session)
        assert row.discord_channel_id == await channel_of_item(db_session)
        assert row.stopped_at is None
        assert log.is_logging(thread_id) is True
        assert len(await held(db_session)) == 1

        # A deletion after that finds it by channel and asks nothing.
        await log.forget_channel(await channel_of_item(db_session))
        assert threads.lookups == [thread_id]
        assert log.is_logging(thread_id) is False

    async def test_one_that_knows_its_channel_is_forgotten_too_if_its_thread_went(
        self,
        log: ConversationLog,
        thread_id: int,
        db_session: AsyncSession,
        threads: FakeThreadGateway,
    ) -> None:
        """Its channel deleted while the bot was away is never reported, so knowing the channel
        does not help: only asking whether the thread stands does."""
        await log.start(thread_id=thread_id, by=WHO)
        await log.capture(a_message_in(thread_id))
        del threads.threads[thread_id]

        await log.check_the_logged_threads()

        assert log.is_logging(thread_id) is False
        assert await held(db_session) == []

    async def test_one_that_stands_and_knows_its_channel_is_left_as_it_is(
        self,
        log: ConversationLog,
        thread_id: int,
        db_session: AsyncSession,
    ) -> None:
        await log.start(thread_id=thread_id, by=WHO)
        await log.capture(a_message_in(thread_id))
        before = (await the_conversation(db_session)).discord_channel_id

        await log.check_the_logged_threads()

        row = await the_conversation(db_session)
        assert row.discord_channel_id == before and row.stopped_at is None
        assert log.is_logging(thread_id) is True
        assert len(await held(db_session)) == 1

    async def test_a_stopped_one_holding_nothing_is_not_asked_about(
        self, log: ConversationLog, thread_id: int, threads: FakeThreadGateway
    ) -> None:
        await log.start(thread_id=thread_id, by=WHO)
        await log.stop(thread_id=thread_id, by=LATER)

        await log.check_the_logged_threads()

        assert threads.lookups == []

    async def test_a_refused_lookup_leaves_it_logging(
        self,
        log: ConversationLog,
        thread_id: int,
        db_session: AsyncSession,
        threads: FakeThreadGateway,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        await log.start(thread_id=thread_id, by=WHO)
        await unplace(db_session)
        threads.refuses_every_lookup = True

        with caplog.at_level("WARNING", logger="shannon.services.transcripts.log"):
            await log.check_the_logged_threads()

        assert log.is_logging(thread_id) is True
        row = await the_conversation(db_session)
        assert row.stopped_at is None and row.discord_channel_id is None
        assert "could not ask Discord" in caplog.text


async def test_a_clock_of_its_own_is_used_for_the_stamps(
    db_sessionmaker: async_sessionmaker[AsyncSession],
    threads: FakeThreadGateway,
    thread_id: int,
    db_session: AsyncSession,
) -> None:
    """Injected for the reason it is everywhere else here: a test that has to sleep to prove a
    timestamp is a test nobody runs."""
    at = datetime(2030, 1, 1, tzinfo=UTC) + timedelta(hours=3)
    log = ConversationLog(db_sessionmaker, threads, now=lambda: at)

    await log.start(thread_id=thread_id, by=WHO)

    row = await db_session.scalar(select(LoggedConversation))
    assert row is not None and row.started_at == at
