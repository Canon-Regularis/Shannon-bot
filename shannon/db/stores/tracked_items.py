from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from shannon.db.models import Repository, TrackedItem
from shannon.domain.enums import CardState, ObjectType, Priority, Status
from shannon.domain.json import JsonObject
from shannon.domain.time import as_utc
from shannon.domain.tracking import TrackedEvent, Tracking


@dataclass(frozen=True, slots=True)
class BoardRow:
    """One tracked item as the board poller needs it, out of its session."""

    tracked_item_id: int
    thread_id: int | None
    status: Status
    column: str | None
    # The board card this item is wrapped by, or None until a poll has paired them.
    card_id: int | None = None
    # Which lines its thread asked for, so a converted card's last line can be held back. #163.
    tracking: Tracking = field(default_factory=Tracking)


@dataclass(frozen=True, slots=True)
class TicketThread:
    """One draft card's row as the poller follows the card itself, out of its session.

    Issue #198. Only rows that still have a thread, because what follows a card is its thread:
    one let go of, by a conversion or a deletion, has nothing left to shut or reopen. The board's
    page comes with it - owner and number both - so the poller can tell this board's cards from a
    board the server used to mirror before it would ask GitHub about one.
    """

    tracked_item_id: int
    card_id: int
    thread_id: int
    state: str
    board_url: str
    # Which lines its thread asked for, so archiving, restoring or deleting the card can happen
    # without a line saying so. Issue #163.
    tracking: Tracking = field(default_factory=Tracking)

    @property
    def archived(self) -> bool:
        return self.state == CardState.ARCHIVED


@dataclass(frozen=True, slots=True)
class StrandedThread:
    """One item whose thread may be in a channel nothing maps any more, out of its session.

    `channel_id` is None where the row does not remember, which is every thread claimed before
    that column existed.
    """

    tracked_item_id: int
    object_type: ObjectType
    number: int
    thread_id: int
    channel_id: int | None


# The rows that remember something of a board: a card, a column, or both. Only these are written
# when a board is forgotten. Postgres rewrites and locks every row an UPDATE matches, even NULL to
# NULL, and each gets a new `updated_at`: the clock `last_written` orders `/refresh` by, which one
# shared instant would flatten.
_REMEMBERS_A_BOARD = or_(
    TrackedItem.project_item_id.is_not(None), TrackedItem.project_column.is_not(None)
)


class TrackedItemStore:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(
        self,
        *,
        repository_id: int,
        object_type: ObjectType,
        github_object_id: int,
        lock: bool = False,
    ) -> TrackedItem | None:
        """Find one item, optionally holding it for the rest of the transaction.

        Two syncs of one item overlap by design. `lock` makes Postgres re-read the row once it
        grants the lock, so the second caller in decides against what the first wrote. Off by
        default: every other caller reads to answer a question and writes nothing.
        """
        statement = select(TrackedItem).where(
            TrackedItem.repository_id == repository_id,
            TrackedItem.github_object_type == object_type,
            TrackedItem.github_object_id == github_object_id,
        )
        found: TrackedItem | None = await self._session.scalar(
            statement.with_for_update() if lock else statement
        )
        return found

    async def get_by_id(self, tracked_item_id: int, *, lock: bool = False) -> TrackedItem | None:
        """Find one item by its own id, optionally holding it for the rest of the transaction."""
        return await self._session.get(TrackedItem, tracked_item_id, with_for_update=lock)

    async def get_with_its_server(self, tracked_item_id: int) -> tuple[TrackedItem, int] | None:
        """One item together with the Discord server its thread lives in.

        The repository is a foreign key and names exactly one server, so one read answers both.
        The caller that needs it tells a bot that has been removed apart from a permission it was
        never given, and has no snapshot left to carry the server down from.
        """
        row = (
            await self._session.execute(
                select(TrackedItem, Repository.discord_guild_id).where(
                    TrackedItem.id == tracked_item_id,
                    Repository.id == TrackedItem.repository_id,
                )
            )
        ).one_or_none()
        return (row[0], row[1]) if row is not None else None

    def raise_updated_at(self, item: TrackedItem, incoming: datetime) -> None:
        """Move the item's high-water mark up, and never down.

        Two syncs of one item overlap by design, so a comparison in Python decides against a
        value already stale by commit time; GREATEST compares at write time and ignores nulls.
        Lowering the mark blinds the staleness guard and the lock step, which both read it.
        """
        item.github_updated_at = func.greatest(TrackedItem.github_updated_at, as_utc(incoming))

    async def get_by_thread(
        self, discord_thread_id: int, *, lock: bool = False
    ) -> TrackedItem | None:
        """Find the item a Discord thread belongs to, optionally holding it.

        For the workflow commands, which take no argument and act on the thread they are run in,
        for letting go of a thread somebody deleted, and for a reminder going off in a thread that
        is an item's (issue #229). Indexed since `0024`, because `/label` asks it on every keystroke
        inside the three seconds Discord allows an autocomplete. `lock` is for choosing which lines
        the thread is told (issue #163), so whether a kind was already on is read against what is
        about to be written.
        """
        statement = select(TrackedItem).where(TrackedItem.discord_thread_id == discord_thread_id)
        found: TrackedItem | None = await self._session.scalar(
            statement.with_for_update() if lock else statement
        )
        return found

    async def remember_tracking(
        self, tracked_item_id: int, *, event: TrackedEvent, wanted: bool
    ) -> JsonObject | None:
        """Write down one choice of which lines this item's thread is told, answering them all.

        Issue #163. One statement that merges the key into what is there, rather than a read and
        a write, so two people choosing different kinds at once both land. A key this release does
        not know is carried through untouched. None for an item that has gone.
        """
        chosen: JsonObject | None = await self._session.scalar(
            update(TrackedItem)
            .where(TrackedItem.id == tracked_item_id)
            .values(tracking=TrackedItem.tracking.op("||")(literal({event.value: wanted}, JSONB)))
            .returning(TrackedItem.tracking)
            .execution_options(synchronize_session=False)
        )
        return chosen

    async def get_by_number(
        self, *, repository_id: int, number: int, object_type: ObjectType
    ) -> TrackedItem | None:
        """Find an item by its GitHub number and kind.

        By number because `issue_comment` payloads report the issue id even for a pull request,
        and that never matches the pull request id stored against the tracked item; the number
        matches for both. Issues and pull requests share one numbering sequence per repository.
        """
        found: TrackedItem | None = await self._session.scalar(
            select(TrackedItem)
            .where(
                TrackedItem.repository_id == repository_id,
                TrackedItem.github_object_number == number,
                TrackedItem.github_object_type == object_type,
            )
            .order_by(TrackedItem.id)
        )
        return found

    async def mirrored_state(
        self, *, repository_id: int, object_type: ObjectType
    ) -> dict[int, tuple[datetime | None, int | None]]:
        """When each item of one kind was last seen, and whether it reached Discord.

        For the poller, which is handed a whole board every minute and works out which of it
        moved. The thread is here because a row is committed before the Discord call that gives
        it a thread, so an item can be recorded as current while nobody can see it.
        """
        rows = await self._session.execute(
            select(
                TrackedItem.github_object_id,
                TrackedItem.github_updated_at,
                TrackedItem.discord_thread_id,
            ).where(
                TrackedItem.repository_id == repository_id,
                TrackedItem.github_object_type == object_type,
            )
        )
        return {row[0]: (row[1], row[2]) for row in rows.all()}

    async def last_written(
        self, *, repository_id: int, object_type: ObjectType
    ) -> dict[int, datetime]:
        """When each item of one kind that has a thread last had its row written. Issue #185.

        The row's own clock rather than GitHub's, which is what `mirrored_state` answers with: a
        redraw rewrites the row and never moves `github_updated_at`. So ordering by this puts the
        threads `/refresh` redrew last at the back, and a run that stops early leaves the next one
        over the same kinds starting with the ones it did not reach.
        """
        rows = await self._session.execute(
            select(TrackedItem.github_object_id, TrackedItem.updated_at).where(
                TrackedItem.repository_id == repository_id,
                TrackedItem.github_object_type == object_type,
                TrackedItem.discord_thread_id.is_not(None),
            )
        )
        return {row[0]: row[1] for row in rows.all()}

    async def board_state(self, *, repository_id: int) -> dict[tuple[ObjectType, int], BoardRow]:
        """What the poller needs of every item a board card could wrap, in one query.

        One query per board rather than one per card, because the poller reads every row of the
        board's repository on every pass - every couple of seconds since issue #189, or every
        minute on the slow clock of `UNVALIDATED_POLL_SECONDS` - whether or not any card moved. A
        board GitHub answers with a 304 is served out of memory and still comes here.
        """
        rows = await self._session.execute(
            select(
                TrackedItem.github_object_type,
                TrackedItem.github_object_id,
                TrackedItem.id,
                TrackedItem.discord_thread_id,
                TrackedItem.status,
                TrackedItem.project_column,
                TrackedItem.project_item_id,
                TrackedItem.tracking,
            ).where(TrackedItem.repository_id == repository_id)
        )
        return {
            (row[0], row[1]): BoardRow(
                row[2], row[3], row[4], row[5], row[6], tracking=Tracking.of(row[7])
            )
            for row in rows.all()
        }

    async def ticket_threads(self, *, repository_id: int) -> list[TicketThread]:
        """Every draft card of one repository that still has a thread, in one query.

        Issue #198. Asked once per board per poll, because what the poller compares it against - the
        board - is read whole every pass anyway, and a card the listing has stopped showing is found
        here rather than by asking GitHub about every card.
        """
        rows = await self._session.execute(
            select(
                TrackedItem.id,
                TrackedItem.github_object_id,
                TrackedItem.discord_thread_id,
                TrackedItem.github_state,
                TrackedItem.github_url,
                TrackedItem.tracking,
            )
            .where(
                TrackedItem.repository_id == repository_id,
                TrackedItem.github_object_type == ObjectType.TICKET,
                TrackedItem.discord_thread_id.is_not(None),
            )
            .order_by(TrackedItem.id)
        )
        return [
            TicketThread(row[0], row[1], thread_id, row[3], row[4], tracking=Tracking.of(row[5]))
            for row in rows.all()
            # Narrowed per row rather than trusted from the WHERE clause, which filters in SQL and
            # tells the type checker nothing.
            if (thread_id := row[2]) is not None
        ]

    async def remember_card_state(
        self, tracked_item_id: int, *, thread_id: int, state: CardState
    ) -> None:
        """Record where a draft card now stands on its board. Issue #198.

        Only while the row still points at the thread this was decided about. A relocation can have
        moved the card to a new thread in the meantime, and the state belongs to the card the
        decision was made over, read beside that thread.
        """
        await self._session.execute(
            update(TrackedItem)
            .where(TrackedItem.id == tracked_item_id, TrackedItem.discord_thread_id == thread_id)
            .values(github_state=state.value)
            .execution_options(synchronize_session=False)
        )

    async def remember_board_page(self, tracked_item_id: int, *, page: str) -> None:
        """Keep a draft card's board page as the listing now gives it. Issue #198.

        The page is how the poller tells this board's cards from an old board's, and it names the
        board's owner - so when that account is renamed, rows written before the rename name an
        owner the board no longer has, and a card of theirs that later goes missing would never be
        asked about. A listed card proves its page, so the row takes it.
        """
        await self._session.execute(
            update(TrackedItem)
            .where(TrackedItem.id == tracked_item_id)
            .values(github_url=page)
            .execution_options(synchronize_session=False)
        )

    async def remember_cards(self, pairs: Mapping[int, int]) -> None:
        """Write down which board card wraps each of these items.

        Only the ones whose stored id differs, decided by the caller in memory off a board
        it has already read. A board that has not changed since the last deploy still has to
        record its cards once, and every card on it sits in the branch that returns early
        without writing anything - so this cannot hang off a card having moved.

        In id order, not the board's: each write locks its row until the poll commits, and
        `hold_the_board` and `hold_every_item` take these rows in id order. Taken in the order the
        board lists its cards, a poll could hold one row and wait on another a link or an
        unregistration holds while it waits on the first, and Postgres would fail one of them.
        Issue #307.
        """
        for tracked_item_id, card_id in sorted(pairs.items()):
            await self._session.execute(
                update(TrackedItem)
                .where(TrackedItem.id == tracked_item_id)
                .values(project_item_id=card_id)
            )
        await self._session.flush()

    async def stranded_threads(
        self, *, repository_id: int, kind: ObjectType, channel_id: int
    ) -> list[StrandedThread]:
        """Items of this kind whose thread is not known to be in `channel_id`.

        A candidate list, not an answer: a row remembering no channel is included, and only
        asking Discord settles where the thread is. One kind rather than several, because
        `/set_channel` gives a kind borrowing another's channel a row of its own before it
        moves anything, so no other kind's destination changed (#134). Ordered by what moved
        most recently, because a run is capped.
        """
        rows = await self._session.execute(
            select(
                TrackedItem.id,
                TrackedItem.github_object_type,
                TrackedItem.github_object_number,
                TrackedItem.discord_thread_id,
                TrackedItem.discord_channel_id,
            )
            .where(
                TrackedItem.repository_id == repository_id,
                TrackedItem.github_object_type == kind,
                TrackedItem.discord_thread_id.is_not(None),
                or_(
                    TrackedItem.discord_channel_id.is_(None),
                    TrackedItem.discord_channel_id != channel_id,
                ),
            )
            .order_by(TrackedItem.github_updated_at.desc().nullslast(), TrackedItem.id.desc())
        )
        return [
            StrandedThread(row[0], row[1], row[2], thread_id, row[4])
            for row in rows.all()
            # Narrowed per row rather than trusted from the WHERE clause, which filters in SQL and
            # tells the type checker nothing.
            if (thread_id := row[3]) is not None
        ]

    async def forget_the_board(self, repository_id: int) -> None:
        """Let go of everything this repository remembers about the board it was on.

        A card id belongs to the board it is on, so it means nothing the moment the
        repository is pointed at a different one - and it is not merely stale, it is
        wrong in a way that WRITES: the number would be sent as a card id under the
        new board's owner and number, which is either a 404 nobody sees or another
        card entirely.

        The COLUMN goes with it, for exactly the same reason and for a while it did not.
        A column name belongs to its board too, and keeping one across a relink is wrong
        twice over. The poller acts on a card having moved by comparing the listing
        against the column it last saw, so a remembered column from the old board reads
        as a move on the first poll of the new one - and the guard that exists to stop
        the board overwriting a decision somebody made cannot fire, because it only
        arms when no column is remembered at all. And the rule that refuses a move for
        skipping a column measures from that same column, so it would measure from one
        the new board does not have and quietly stop applying.

        Nothing else clears either. The poller only ever writes a pairing, and only for
        cards on the board it just read, so an item absent from the new board would
        keep the old id and the old column for ever.

        Run after `hold_the_board`, with the repository row locked, so it waits on nobody. The
        rows held are not skipped: a transaction never waits on its own locks. A row that took a
        card since the hold is cleared too, unless somebody else holds it. That one is skipped
        rather than waited for, because a sync holding it may be waiting on the repository row
        this transaction holds: the deadlock `hold_the_board` is there to avoid. It keeps its
        card, as a row does that a poll of the old board pairs just after this commits.
        """
        forgettable = (
            select(TrackedItem.id)
            .where(TrackedItem.repository_id == repository_id, _REMEMBERS_A_BOARD)
            .with_for_update(key_share=True, skip_locked=True)
        )
        await self._session.execute(
            update(TrackedItem)
            .where(TrackedItem.id.in_(forgettable))
            .values(project_item_id=None, project_column=None)
        )
        await self._session.flush()

    async def hold_the_board(self, repository_id: int) -> None:
        """Lock every row `forget_the_board` would write, in id order, and write nothing.

        A link and an unlink take these before the repository row, which is the order an item
        sync takes them in: its own item first, then the repository row when a delivery renames
        it. Holding the repository while waiting on an item could be waiting on a sync that is
        waiting on it, and Postgres breaks that deadlock by failing one of them. Issue #273.

        In id order, so two links, or a link and an unregistration, take the rows they share in
        one order, and neither can wait on a row the other holds while holding one it wants.

        Taken before a link knows whether it replaces anything, because it decides that from the
        repository row it locks after this. A relink of the same board holds them to its commit,
        a few statements later, and writes none of them.

        NO KEY UPDATE, the lock the UPDATE in `forget_the_board` takes anyway. It waits out a
        sync's FOR UPDATE, but not the KEY SHARE that writing a row under an item takes.
        """
        await self._session.execute(
            select(TrackedItem.id)
            .where(TrackedItem.repository_id == repository_id, _REMEMBERS_A_BOARD)
            .order_by(TrackedItem.id)
            .with_for_update(key_share=True)
        )

    async def hold_every_item(self, repository_id: int) -> None:
        """Lock every row in this repository, in id order, for the delete about to take them.

        For unregistering. Deleting the repository row locks it and only then cascades to these,
        the opposite of the order an item sync takes them in, and a link and an unlink - see
        `hold_the_board`. Held first, the delete waits for a sync to finish rather than holding the
        row the sync is waiting for. FOR UPDATE, the lock the cascade takes anyway.
        """
        await self._session.execute(
            select(TrackedItem.id)
            .where(TrackedItem.repository_id == repository_id)
            .order_by(TrackedItem.id)
            .with_for_update()
        )

    async def remember_column(self, tracked_item_id: int, column: str) -> None:
        """Record the board column this item was last seen in.

        Written whether or not the column was acted on: it answers "has the board moved since we
        looked", which has to stay true for a move the item could not take, or the same refusal
        repeats on every poll for ever.
        """
        await self._session.execute(
            update(TrackedItem)
            .where(TrackedItem.id == tracked_item_id)
            .values(project_column=column)
            .execution_options(synchronize_session=False)
        )

    async def shown_fields(self, *, repository_id: int, card_id: int) -> JsonObject | None:
        """The board fields a reader was last shown for one card, or None for never seen.

        Issue #182. Keyed by the CARD id, which is what a ticket row is keyed by and what the
        poller has in hand - so this needs no tracked item id and no second lookup to find one.

        None and an empty object are different answers and the caller leans on it: None means this
        card's fields have never been recorded, which is how the first poll after this shipped says
        nothing instead of announcing every field of every card at once.

        Read only for a card the board says has moved, so this is one query per CHANGED card rather
        than one per card per poll. A board where nothing moved asks nothing.
        """
        return await self._session.scalar(
            select(TrackedItem.shown_fields).where(
                TrackedItem.repository_id == repository_id,
                TrackedItem.github_object_type == ObjectType.TICKET,
                TrackedItem.github_object_id == card_id,
            )
        )

    async def remember_shown_fields(
        self, *, repository_id: int, card_id: int, fields: JsonObject
    ) -> None:
        """Record the board fields a reader has now been shown for one card.

        Written before the line is posted, never after, and that order is the whole of the
        idempotency here: a poller is a loop rather than a queue, so a Discord refusal after the
        write costs that one announcement, where a refusal before it would say the same thing on
        every poll until somebody fixed the permission. `_hand_over_converted` strikes the same
        bargain and says so at more length.
        """
        await self._session.execute(
            update(TrackedItem)
            .where(
                TrackedItem.repository_id == repository_id,
                TrackedItem.github_object_type == ObjectType.TICKET,
                TrackedItem.github_object_id == card_id,
            )
            .values(shown_fields=fields)
            .execution_options(synchronize_session=False)
        )

    async def forget_mirror(
        self,
        *,
        repository_id: int,
        object_type: ObjectType,
        github_object_id: int,
        to: datetime | None,
    ) -> None:
        """Put the high-water mark back, for a sync that wrote the row and then failed.

        GitHub sends most things again, and drafts are the one thing it does not: a card comes
        back to the poller only when its timestamp is newer than the stored one, and the failed
        sync just made those equal. `None` puts it back to never seen, for a card that failed on
        its very first mirror.
        """
        await self._session.execute(
            update(TrackedItem)
            .where(
                TrackedItem.repository_id == repository_id,
                TrackedItem.github_object_type == object_type,
                TrackedItem.github_object_id == github_object_id,
            )
            .values(github_updated_at=as_utc(to) if to is not None else None)
            .execution_options(synchronize_session=False)
        )

    async def get_or_create(
        self,
        *,
        repository_id: int,
        object_type: ObjectType,
        github_object_id: int,
        github_object_number: int,
        github_url: str,
        title: str,
        github_state: str,
        status: Status,
        priority: Priority = Priority.UNSET,
        github_updated_at: datetime | None = None,
    ) -> TrackedItem:
        """Insert the item, or return the one another delivery inserted first.

        GitHub fires several events at once for a newly opened item, each with its own delivery
        id, so the duplicate guard lets all of them through and check-then-insert would leave all
        but one failing on the unique constraint. The row comes back locked because every caller
        writes to it, and on a conflict the insert has already waited out the other transaction.
        """
        statement = (
            pg_insert(TrackedItem)
            .values(
                repository_id=repository_id,
                github_object_type=object_type,
                github_object_id=github_object_id,
                github_object_number=github_object_number,
                github_url=github_url,
                title=title,
                github_state=github_state,
                status=status,
                priority=priority,
                github_updated_at=github_updated_at,
            )
            .on_conflict_do_nothing(
                index_elements=[
                    TrackedItem.repository_id,
                    TrackedItem.github_object_type,
                    TrackedItem.github_object_id,
                ]
            )
            .returning(TrackedItem.id)
        )
        inserted = (await self._session.execute(statement)).scalar_one_or_none()

        item = (
            await self.get_by_id(inserted)
            if inserted is not None
            else await self.get(
                repository_id=repository_id,
                object_type=object_type,
                github_object_id=github_object_id,
                lock=True,
            )
        )
        if item is None:
            raise RuntimeError(
                f"tracked item for {object_type.value} {github_object_id} vanished mid-write"
            )
        return item
