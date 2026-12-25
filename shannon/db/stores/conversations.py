"""Which threads are being published to GitHub, and which batch is in flight."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import ColumnElement, exists, func, select, text, true, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from shannon.db.models import LoggedConversation, LoggedMessage, TrackedItem


@dataclass(frozen=True, slots=True)
class PendingBatch:
    """One conversation with something waiting, and everything the flush decision needs."""

    conversation_id: int
    tracked_item_id: int
    discord_thread_id: int
    count: int
    characters: int
    oldest: datetime
    newest: datetime
    through_id: int
    stopped: bool
    flush_id: str | None
    flush_started_at: datetime | None
    flush_through_id: int | None
    failed_flushes: int


class ConversationStore:
    """The conversations this bot is capturing, and the claim on the batch each is publishing."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def start(
        self, *, tracked_item_id: int, discord_thread_id: int, started_by: int, now: datetime
    ) -> int | None:
        """Begin logging this item, reporting the new row's id, or None if one is already open.

        A partial unique index over open conversations settles it, so two commands running
        together cannot both read nothing and both insert.

        The channel is the one the item records for this thread, read in the same statement and
        only while the item still points at the thread: a relocation landing in between leaves
        it unknown rather than naming the new thread's channel. Issue #306.
        """
        channel = (
            select(TrackedItem.discord_channel_id)
            .where(
                TrackedItem.id == tracked_item_id,
                TrackedItem.discord_thread_id == discord_thread_id,
            )
            .scalar_subquery()
        )
        found: int | None = await self._session.scalar(
            pg_insert(LoggedConversation)
            .values(
                tracked_item_id=tracked_item_id,
                discord_thread_id=discord_thread_id,
                discord_channel_id=channel,
                started_by_discord_user_id=started_by,
                started_at=now,
            )
            .on_conflict_do_nothing(
                index_elements=[LoggedConversation.tracked_item_id],
                index_where=text("stopped_at IS NULL"),
            )
            .returning(LoggedConversation.id)
        )
        return found

    async def stop(self, *, tracked_item_id: int, stopped_by: int, now: datetime) -> int | None:
        """End logging, reporting the thread that was being captured, or None if none was.

        Pending messages are left alone: the flusher reads a stopped conversation as a reason to
        publish at once, so this sends the tail of it to GitHub rather than dropping it.
        """
        found: int | None = await self._session.scalar(
            update(LoggedConversation)
            .where(
                LoggedConversation.tracked_item_id == tracked_item_id,
                LoggedConversation.stopped_at.is_(None),
            )
            .values(stopped_at=now, stopped_by_discord_user_id=stopped_by)
            .returning(LoggedConversation.discord_thread_id)
        )
        return found

    async def open_for_thread(self, discord_thread_id: int) -> int | None:
        """The open conversation capturing this thread, if there is one."""
        found: int | None = await self._session.scalar(
            select(LoggedConversation.id).where(
                LoggedConversation.discord_thread_id == discord_thread_id,
                LoggedConversation.stopped_at.is_(None),
            )
        )
        return found

    async def open_for_item(self, tracked_item_id: int) -> int | None:
        """The thread this item's open conversation is capturing, if it has one.

        Keyed as `start`'s insert is: one open conversation per item. After a relocation that
        thread is the item's old one, not the thread it points at now.
        """
        found: int | None = await self._session.scalar(
            select(LoggedConversation.discord_thread_id).where(
                LoggedConversation.tracked_item_id == tracked_item_id,
                LoggedConversation.stopped_at.is_(None),
            )
        )
        return found

    async def live_threads(self) -> Sequence[int]:
        """Every thread currently being captured; a restart refills the in-memory set from this."""
        found = await self._session.scalars(
            select(LoggedConversation.discord_thread_id).where(
                LoggedConversation.stopped_at.is_(None)
            )
        )
        return list(found)

    async def stop_for_threads(self, thread_ids: Sequence[int], *, now: datetime) -> None:
        """End logging for threads that have gone, so nothing is left armed against a dead one."""
        if not thread_ids:
            return
        await self._session.execute(
            update(LoggedConversation)
            .where(
                LoggedConversation.discord_thread_id.in_(thread_ids),
                LoggedConversation.stopped_at.is_(None),
            )
            .values(stopped_at=now)
        )

    async def stop_for_channel(self, channel_id: int, *, now: datetime) -> Sequence[int]:
        """End logging for every thread that was in a channel that has gone.

        By the conversation's own channel, never the item's: a relocation moves the item to a
        thread in another channel and leaves the conversation where it was. Issue #306. The
        stopped threads come back for the in-memory set.
        """
        stopped = await self._session.scalars(
            update(LoggedConversation)
            .where(
                LoggedConversation.discord_channel_id == channel_id,
                LoggedConversation.stopped_at.is_(None),
            )
            .values(stopped_at=now)
            .returning(LoggedConversation.discord_thread_id)
        )
        return list(stopped)

    async def unplaced(self) -> Sequence[int]:
        """The threads of conversations that do not know their channel and can still publish."""
        return await self._threads_that_can_publish(LoggedConversation.discord_channel_id.is_(None))

    async def can_publish(self) -> Sequence[int]:
        """The threads of every conversation that can still publish, whether or not it knows its
        channel: what a new session checks, since Discord replays nothing it missed."""
        return await self._threads_that_can_publish(true())

    async def _threads_that_can_publish(self, which: ColumnElement[bool]) -> Sequence[int]:
        """Open, or stopped with something still waiting to be published.

        A stopped conversation holding nothing publishes nothing, so where its thread was, and
        whether that thread still stands, no longer matters.
        """
        holding = exists().where(LoggedMessage.conversation_id == LoggedConversation.id)
        found = await self._session.scalars(
            select(LoggedConversation.discord_thread_id)
            .where(which, LoggedConversation.stopped_at.is_(None) | holding)
            .distinct()
            .order_by(LoggedConversation.discord_thread_id)
        )
        return list(found)

    async def place(self, *, thread_id: int, channel_id: int) -> None:
        """Write down the channel Discord says a thread is in, for the rows that did not know it."""
        await self._session.execute(
            update(LoggedConversation)
            .where(
                LoggedConversation.discord_thread_id == thread_id,
                LoggedConversation.discord_channel_id.is_(None),
            )
            .values(discord_channel_id=channel_id)
        )

    async def pending(self) -> Sequence[PendingBatch]:
        """Every conversation with messages waiting, and what the flush decision asks about it.

        The join is inner, so a conversation stopped and already published drops out of the tick.
        """
        rows = await self._session.execute(
            select(
                LoggedConversation.id,
                LoggedConversation.tracked_item_id,
                LoggedConversation.discord_thread_id,
                func.count(LoggedMessage.id),
                func.coalesce(func.sum(func.length(LoggedMessage.content)), 0),
                func.min(LoggedMessage.said_at),
                func.max(LoggedMessage.said_at),
                func.max(LoggedMessage.id),
                LoggedConversation.stopped_at,
                LoggedConversation.flush_id,
                LoggedConversation.flush_started_at,
                LoggedConversation.flush_through_id,
                LoggedConversation.failed_flushes,
            )
            .join(LoggedMessage, LoggedMessage.conversation_id == LoggedConversation.id)
            .group_by(LoggedConversation.id)
            .order_by(LoggedConversation.id)
        )
        # Unpacked by name rather than indexed: SQLAlchemy types a select's first ten columns one
        # by one, and an index past them reads as any column's type at all.
        return [
            PendingBatch(
                conversation_id=conversation_id,
                tracked_item_id=tracked_item_id,
                discord_thread_id=discord_thread_id,
                count=count,
                characters=characters,
                oldest=oldest,
                newest=newest,
                through_id=through_id,
                stopped=stopped_at is not None,
                flush_id=flush_id,
                flush_started_at=flush_started_at,
                flush_through_id=flush_through_id,
                failed_flushes=failed_flushes,
            )
            for (
                conversation_id,
                tracked_item_id,
                discord_thread_id,
                count,
                characters,
                oldest,
                newest,
                through_id,
                stopped_at,
                flush_id,
                flush_started_at,
                flush_through_id,
                failed_flushes,
            ) in rows.all()
        ]

    async def claim(
        self, conversation_id: int, *, flush_id: str, through_id: int, now: datetime
    ) -> bool:
        """Take the batch up to `through_id`, reporting whether it was ours to take.

        False means an overlapping tick already holds the batch.
        """
        claimed = await self._session.scalar(
            update(LoggedConversation)
            .where(
                LoggedConversation.id == conversation_id,
                LoggedConversation.flush_id.is_(None),
            )
            .values(flush_id=flush_id, flush_started_at=now, flush_through_id=through_id)
            .returning(LoggedConversation.id)
        )
        return claimed is not None

    async def seize(self, conversation_id: int, *, flush_id: str, held: str, now: datetime) -> bool:
        """Take over a claim left behind by a process that died holding it.

        Guarded on the claim still being the one that was read, so two ticks cannot both call it
        stale and republish. `flush_through_id` stays as it was: the batch to finish is the one
        that was claimed, not whatever has arrived since.
        """
        seized = await self._session.scalar(
            update(LoggedConversation)
            .where(
                LoggedConversation.id == conversation_id,
                LoggedConversation.flush_id == held,
            )
            .values(flush_id=flush_id, flush_started_at=now)
            .returning(LoggedConversation.id)
        )
        return seized is not None

    async def release(self, conversation_id: int, *, flush_id: str) -> None:
        """Let go of the claim, and forget any failures behind it.

        Run whether the batch was published or given up on, so an outage costs nothing once over.
        Guarded on the claim still being `flush_id` (#268), as `claim` and `seize` are. A pass
        that outlived `FLUSH_RETRY_AFTER` has had its claim seized, and one whose whole batch was
        deleted under it has had it cleared by `release_empty_claims`. Freeing whoever holds it
        now would let the next tick claim the following batch beside them.
        """
        await self._session.execute(
            update(LoggedConversation)
            .where(
                LoggedConversation.id == conversation_id,
                LoggedConversation.flush_id == flush_id,
            )
            .values(flush_id=None, flush_started_at=None, flush_through_id=None, failed_flushes=0)
        )

    async def release_empty_claims(self) -> None:
        """Let go of claims on batches with nothing left in them, forgetting their failures too.

        Happens when everything in a claimed batch is deleted in Discord: `pending` skips a
        conversation with no rows, so the claim would stand until the next message arrives and
        cost it the whole retry window. The failures go with it because the batch they were
        counted against is over (#268); kept, they would drop the next batch early.

        The holder may still be running: `forget` deletes rows without touching the claim. That is
        safe because `release` and `note_failure` act only on the claim they were given, so a pass
        whose claim was cleared here cannot free or count against whoever claims next (#268).
        """
        await self._session.execute(
            update(LoggedConversation)
            .where(
                LoggedConversation.flush_id.is_not(None),
                ~select(LoggedMessage.id)
                .where(LoggedMessage.conversation_id == LoggedConversation.id)
                .exists(),
            )
            .values(flush_id=None, flush_started_at=None, flush_through_id=None, failed_flushes=0)
        )

    async def note_failure(
        self, conversation_id: int, *, flush_id: str, counted: bool = True
    ) -> int | None:
        """Count a flush that did not land, answering how many in a row that now is.

        The claim is left standing: releasing it would retry the same batch on the next tick, a
        write a second at GitHub during an outage. Held, the batch is retried once the claim
        reads as abandoned.

        `counted=False` is for a failure that says nothing about the batch, GitHub being down or
        rate limiting (#324): the count is answered as it stands rather than added to, so an
        outage does not use up the attempts meant for a body GitHub will not take.

        None when the claim is no longer `flush_id` (#268): the batch belongs to whoever took it
        over, and a failure counted against their claim could give it up from under them.
        """
        step = 1 if counted else 0
        failures: int | None = await self._session.scalar(
            update(LoggedConversation)
            .where(
                LoggedConversation.id == conversation_id,
                LoggedConversation.flush_id == flush_id,
            )
            .values(failed_flushes=LoggedConversation.failed_flushes + step)
            .returning(LoggedConversation.failed_flushes)
        )
        return failures
