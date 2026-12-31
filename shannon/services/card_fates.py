"""Following a mirrored draft card off its board. Issue #198, split out of the poller.

A draft card leaves the board in two ways and neither is an event: it is archived, which somebody
can undo, or deleted, which nobody can. So the poller hands every card it reads to `CardFates`,
which does to each card's thread what the board has done to the card. See `CardFates.settle`.

Its own module because it owns state nothing else in the poller reads - which cards were asked
about on their own, and when - and reaches the rest only through the database, one card read, the
thread gateway and the clock. `Board` and `board_key` live here rather than in projects.py so the
poller can import them back without a cycle.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shannon.db.models import Repository
from shannon.db.stores.thread_pointers import ThreadPointerStore
from shannon.db.stores.tracked_items import TicketThread, TrackedItemStore
from shannon.discord_bot.errors import DiscordGatewayError, ThreadNotFoundError
from shannon.discord_bot.formatting import (
    format_card_archived,
    format_card_deleted,
    format_card_restored,
)
from shannon.discord_bot.panels import Panel
from shannon.discord_bot.threads import KnowsItsServers, PostsToThread, ShutsThread
from shannon.domain.board import board_owner as owner_of_board
from shannon.domain.board import is_board_page
from shannon.domain.enums import CardState
from shannon.domain.errors import PermanentError, ShannonError
from shannon.domain.models import RepositorySnapshot
from shannon.domain.tracking import TrackedEvent
from shannon.github.errors import GitHubRateLimitError
from shannon.github.projects import BoardItem
from shannon.services.leading import BoardLead, LeadLostError

# The poller's name, not this module's. Operators read the poller's log as one stream, and tests
# filter on that name: a card's fate is still the poller's news, wherever its code lives.
logger = logging.getLogger("shannon.services.projects")

# Issue #198. How often the poller may ask GitHub about one card on its own, per board. A card the
# listing has stopped showing may be deleted, archived out of a listing that leaves archived cards
# out, or merely beyond what one read could prove it saw - and the only way to tell them apart is a
# request per card, against the linker's budget, which the listing spends none of while nothing
# changes. Ten seconds caps that at 360 an hour per board, a fraction of the linker's 5,000, and a
# board where nothing went missing spends none. Not an environment knob, for the reason
# `UNVALIDATED_POLL_SECONDS` in projects.py is not: it is the price of a question, not a preference.
CARD_READ_SPACING_SECONDS = 10.0
# How long a card GitHub says is still on the board, though the read left it out, waits before it
# is asked about again. A read missing it is the board's shape - one too big to arrive whole - and
# not news about the card, so asking every ten seconds would spend the budget on nothing.
MISSED_CARD_RECHECK_SECONDS = 600.0
# How long an archived card waits between questions, where the listing leaves archived cards out.
# It is asked at all only so a card deleted out of the archive is noticed, and its thread was shut
# when it was archived - so an hour's wait costs nothing anybody can see.
ARCHIVED_CARD_RECHECK_SECONDS = 3600.0


class SaysAndShuts(PostsToThread, ShutsThread, KnowsItsServers, Protocol):
    """Posting one line in a thread and shutting it, for a thread nothing will use again.

    The poller otherwise reaches Discord only through the sync service, which renders items
    rather than saying things. Handing a card over to the issue it became is the one moment
    it has something to say that is not an item, and a thread going silent for ever with no
    explanation is the failure being fixed.

    Composed from the Protocols that already say these, rather than restating them: a third
    copy of `post` would be a third thing to keep in step with the gateway. Whether the bot is
    in a server at all rides along since issue #198, because Discord refuses a bot that has been
    removed exactly as it refuses a missing permission, and only one of those is worth retrying.
    """


class ReadsOneCard(Protocol):
    """Reading one card on its own, for a card the board's listing has stopped showing.

    Issue #198. Declared here, where it is consumed: `/refresh` reads a board once and asks nothing
    of the sort. None means GitHub has no such card on the board, and nothing else - see
    `HttpProjectBoards.read_card`, which keeps every other failure out of it.
    """

    async def read_card(
        self, owner: str, project_number: int, card_id: int
    ) -> BoardItem | None: ...


@dataclass(frozen=True, slots=True)
class Board:
    """The registered repository and the board read against it, as plain values.

    Two owners, kept apart on purpose. `board_owner` addresses the board; the snapshot's owner
    names the repository every mirrored card is filed under. They are the same account often
    enough to invite one field, and the cost of that was not a misleading log line: the sync
    handed each snapshot's full name to `follow_rename`, which wrote it to the `repositories`
    row. One poll renamed the registered repository to the board owner's, and `of` scraped the
    fallback owner back out of that row, so every later poll read the wrong board. The sync no
    longer follows a ticket's repository at all - this snapshot is a copy of the row, not
    GitHub's word - and the two stay apart regardless.
    """

    repository_id: int
    project_number: int
    board_owner: str
    snapshot: RepositorySnapshot
    # The server the repository is registered to, which a thread's shut is asked against before it
    # is attempted. Issue #198.
    guild_id: int

    @classmethod
    def of(cls, repository: Repository, project_number: int) -> Board:
        """The board a repository has linked, addressed the one way `domain.board` writes down."""
        owner, _, name = repository.repo_name.partition("/")
        return cls(
            repository_id=repository.id,
            project_number=project_number,
            board_owner=owner_of_board(
                project_owner=repository.project_owner, repo_name=repository.repo_name
            ),
            snapshot=RepositorySnapshot(
                github_repo_id=repository.github_repo_id,
                owner=owner,
                name=name,
                html_url=repository.repo_url,
            ),
            guild_id=repository.discord_guild_id,
        )


@dataclass(frozen=True, slots=True)
class Settled:
    """What `CardFates.settle` leaves the poller to do.

    `owed` is the cards whose sync waits this pass. `limited` is a rate limit GitHub answered a
    question about one card with: it is the linker's budget, so the poller holds this board alone.
    """

    owed: set[int]
    limited: GitHubRateLimitError | None = None


def board_key(board: Board) -> tuple[str, int]:
    """One board, the way the poller's memory files it: owner casefolded, because GitHub logins
    are case-insensitive and a relink that types the owner differently is still the same board."""
    return (board.board_owner.casefold(), board.project_number)


class CardFates:
    """What the board has done to each mirrored draft card, done to its thread. Issue #198.

    One per poller, built by it. A class for the memory below, which lasts across passes.
    """

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        cards: ReadsOneCard,
        threads: SaysAndShuts,
        lead: BoardLead,
        clock: Callable[[], float],
    ) -> None:
        self._sessionmaker = sessionmaker
        self._lead = lead
        self._cards = cards
        self._threads = threads
        self._clock = clock
        # Issue #198, all three in memory: a restart costs a question or two, never a wrong answer.
        # When each tracked card was last asked about on its own, by tracked item id; the cards
        # GitHub has answered "no such card" for once, waiting on the second answer a deletion
        # needs; and when each board last had a card asked about, by `board_key`.
        self._asked: dict[int, float] = {}
        self._gone_once: set[int] = set()
        self._card_read_at: dict[tuple[str, int], float] = {}

    def forget_doubts(self) -> None:
        """Drop every first "no such card", because another copy follows the cards now.

        A deletion needs two answers a few seconds apart, see `_gone`. One kept through another
        copy's turn at the boards would let a single answer much later pass for the second.
        """
        self._gone_once.clear()

    async def settle(self, board: Board, items: Sequence[BoardItem]) -> Settled:
        """Follow every mirrored draft card to wherever the board has put it. Issue #198.

        An archived card shuts its thread, a card put back opens it again, and a deleted card ends
        it the way a conversion does - and none of the three is an event, so they are read off the
        board like everything else here.

        A card on this read answers for itself, and needs no proof of which board it is on: a card
        id is GitHub's, unique across every board there is. A card missing from the read proves
        nothing at all - a read past its page cap, a page GitHub garbled and cursor paging over a
        card being dragged all leave one out without saying so - so those are asked about on their
        own, one at a time, and only this board's. See `_ask_about_a_missing_card`.

        Answers the cards whose sync has to wait this pass: one coming back whose thread Discord
        would not reopen yet. Synced anyway, the sync would write `open` over `archived`, and the
        reopen would never be tried again over a card that is plainly back.
        """
        rows = await self._ticket_threads(board.repository_id)
        if not await self._still_in(board.guild_id):
            # Out of the server, or not connected to it yet. Discord refuses the bot then exactly
            # as it refuses a missing permission, and that refusal would be written off for good
            # - so nothing is tried until it is back, and a card coming back is held out of its
            # sync meanwhile, which would otherwise write `open` over the reopen still owed.
            return Settled({row.card_id for row in rows if row.archived})

        listed = {item.item_id: item for item in items}
        owed: set[int] = set()
        missing: list[TicketThread] = []
        for row in rows:
            card = listed.get(row.card_id)
            if card is None:
                if _on_this_board(board, row):
                    missing.append(row)
                continue
            # On the read, so whatever a question about it alone suspected is answered.
            self._asked.pop(row.tracked_item_id, None)
            self._gone_once.discard(row.tracked_item_id)
            try:
                await self._keep_its_page(board, row, card)
                if not await self._follow(row, card):
                    owed.add(row.card_id)
            except LeadLostError:
                raise
            except Exception:
                # One card's surprise is that card's, as in the poller's `_mirror_drafts`, and held
                # back from its sync as well: whatever went wrong may have left its row half way.
                logger.exception(
                    "could not follow card %s to where the board has put it", row.card_id
                )
                owed.add(row.card_id)
        return Settled(owed, await self._ask_about_a_missing_card(board, missing))

    async def _follow(self, row: TicketThread, card: BoardItem) -> bool:
        """Do to a card's thread what the board has done to the card.

        Answers whether that is settled: false where Discord could not shut or reopen the thread
        this pass and nothing was written, so the caller brings the card round again - and holds a
        card coming back out of its sync meanwhile, see `settle`.
        """
        fate = _fate_of(card, archived=row.archived)
        if fate is None:
            return True
        await self._lead.must_hold()
        if fate is _Fate.ARCHIVED:
            return await self._archive(row)
        return await self._restore(row)

    async def _still_in(self, guild_id: int) -> bool:
        """Whether the bot is in a server now. Not connected counts as no: waiting suits both."""
        try:
            return await self._threads.is_in(guild_id)
        except DiscordGatewayError:
            return False

    async def _archive(self, row: TicketThread) -> bool:
        """Shut a thread whose card was archived, and say so. Issue #198.

        Discord first and the row second, the opposite of a hand-over, because here the row is
        the retry. A shut Discord could not make for a moment writes nothing, so the next pass
        finds the card archived and the row open and asks again; written first, the row would
        say archived over a thread nobody shut, and nothing would ever look again. A shut Discord
        refuses outright is written off instead - asked every couple of seconds it would refuse
        every time - and said without a word about the lock it did not get.
        """
        shut = await self._try_to_shut(row.thread_id, shut=True)
        if shut is _Shut.LATER:
            return False
        if shut is _Shut.GONE:
            # Somebody deleted the thread. Nothing to shut or tell, and pointing at it would leave
            # the card with no thread when it comes back; let go, it comes back to a new one.
            await self._record(row, CardState.ARCHIVED, forget=True)
            return True
        done = shut is _Shut.DONE
        await self._record(row, CardState.ARCHIVED, locked=True if done else None)
        logger.info("card %s was archived, so thread %s was shut", row.card_id, row.thread_id)
        await say_and_shut_again(
            self._threads,
            row.thread_id,
            format_card_archived(shut=done),
            shut=done,
            failing=f"tell thread {row.thread_id} its card was archived",
            wanted=row.tracking.wants(TrackedEvent.STATE),
        )
        return True

    async def _restore(self, row: TicketThread) -> bool:
        """Reopen a thread whose card came back to the board, and say so. Issue #198.

        On the card's presence and the row's say-so, never on its timestamp: whether GitHub
        stamps a card it unarchives is not something this may assume, and a card nobody edited
        while it was away is no less back. Anything that did change is said by the ordinary line
        the poller's `_mirror_drafts` posts next, against the fields recorded before the card was
        archived - which is why an archived card is never synced.

        Discord first and the row second, as `_archive` explains. Answers whether the card's
        sync may go ahead: not while a reopen Discord could not make for a moment is still owed,
        because the sync writes `open` and would take the only record that it is.
        """
        reopened = await self._try_to_shut(row.thread_id, shut=False)
        if reopened is _Shut.LATER:
            return False
        if reopened is _Shut.GONE:
            # Let go of, so the poller's `_mirror_drafts` builds the card a new thread on this same
            # pass.
            await self._record(row, CardState.OPEN, forget=True)
            return True
        done = reopened is _Shut.DONE
        await self._record(row, CardState.OPEN, locked=False if done else None)
        if not done:
            logger.warning(
                "card %s is back on the board and thread %s stays shut over it: the bot needs "
                "Manage Threads to reopen it, or somebody can unlock it by hand",
                row.card_id,
                row.thread_id,
            )
        await say_and_shut_again(
            self._threads,
            row.thread_id,
            format_card_restored(reopened=done),
            shut=False,
            failing=f"tell thread {row.thread_id} its card is back on the board",
            wanted=row.tracking.wants(TrackedEvent.STATE),
        )
        return True

    async def _gone(self, row: TicketThread) -> None:
        """A card GitHub says it does not have, believed the second time it says so. Issue #198.

        Twice, on two passes, because what follows cannot be undone - the thread is let go of and
        nothing will point at it again - while one 404 can be a board whose access changed between
        the read and this question, which the next pass then finds unreadable and asks nothing.
        """
        if row.tracked_item_id not in self._gone_once:
            self._gone_once.add(row.tracked_item_id)
            logger.info(
                "card %s is not on its board any more; asking once more before letting thread "
                "%s go",
                row.card_id,
                row.thread_id,
            )
            return
        await self._lead.must_hold()
        self._gone_once.discard(row.tracked_item_id)
        await self._retire(row)

    async def _retire(self, row: TicketThread) -> None:
        """End a deleted card's thread the way a converted card's is ended. Issue #198.

        Let go of first and said second, exactly as the hand-over does and for its reason: a card
        deleted cannot come back, so the pointer is what stops this repeating, and a Discord
        refusal after it costs the line rather than a thread told it is finished on every pass.
        """
        if not await self._record(row, CardState.DELETED, forget=True):
            # Let go of elsewhere since the pass read its tickets, as a thread deleted on Discord
            # is. It is no longer this card's thread, so it is not this pass's to shut or tell.
            return
        logger.info(
            "card %s was deleted from the board, so thread %s was let go of",
            row.card_id,
            row.thread_id,
        )
        shut = await shut_before_saying(
            self._threads, row.thread_id, before=f"saying its card {row.card_id} was deleted"
        )
        await say_and_shut_again(
            self._threads,
            row.thread_id,
            format_card_deleted(shut=shut),
            shut=shut,
            failing=f"tell thread {row.thread_id} its card was deleted",
            wanted=row.tracking.wants(TrackedEvent.STATE),
        )

    async def _try_to_shut(self, thread_id: int, *, shut: bool) -> _Shut:
        """Shut or reopen a thread, answering what Discord made of it.

        Four answers rather than a bool, because the callers do four different things: a thread
        that is gone is let go of, a refusal that will never change is written off, and anything
        else is tried again next pass.
        """
        try:
            await self._threads.set_shut(thread_id=thread_id, shut=shut)
        except ThreadNotFoundError:
            return _Shut.GONE
        except DiscordGatewayError as refusal:
            logger.warning(
                "could not %s thread %s: %s", "shut" if shut else "reopen", thread_id, refusal
            )
            return _Shut.REFUSED if isinstance(refusal, PermanentError) else _Shut.LATER
        return _Shut.DONE

    async def _record(
        self,
        row: TicketThread,
        state: CardState,
        *,
        locked: bool | None = None,
        forget: bool = False,
    ) -> bool:
        """Write where a card stands, and what became of its thread, in one transaction.

        The state first, because letting go of the pointer nulls the column every write here is
        guarded on. `locked` is only ever what Discord has just done, never what was asked for -
        None where it refused, which leaves the row saying nothing about a lock it never got.

        Answers False only where `forget` found the pointer already moved off this thread, which
        is a thread something else let go of first. True otherwise.
        """
        async with self._sessionmaker() as session, session.begin():
            await TrackedItemStore(session).remember_card_state(
                row.tracked_item_id, thread_id=row.thread_id, state=state
            )
            pointers = ThreadPointerStore(session)
            if forget:
                return await pointers.forget_thread(
                    row.tracked_item_id, dead_thread_id=row.thread_id
                )
            if locked is not None:
                await pointers.note_the_lock(
                    row.tracked_item_id, thread_id=row.thread_id, locked=locked
                )
        return True

    async def _keep_its_page(self, board: Board, row: TicketThread, card: BoardItem) -> None:
        """Keep a listed draft's board page current. Issue #198.

        The page is how a missing card is told to be this board's, and it names the board's
        owner: a row written before that account was renamed names an owner the board no longer
        has, so a card of its that later went missing would never be asked about. A card on the
        read proves its page. Written only where it differs and is this board's page at all, so
        a board nobody renamed costs a comparison and nothing else.
        """
        if card.html_url == row.board_url or not is_board_page(
            card.html_url, owner=board.board_owner, number=board.project_number
        ):
            return
        async with self._sessionmaker() as session, session.begin():
            await TrackedItemStore(session).remember_board_page(
                row.tracked_item_id, page=card.html_url
            )

    async def _ask_about_a_missing_card(
        self, board: Board, missing: Sequence[TicketThread]
    ) -> GitHubRateLimitError | None:
        """Ask GitHub about one card the read left out, at most, and follow what it answers.

        One at a time and spaced, because each question is a request against the linker's budget
        where an unchanged listing costs none, and a board polled every couple of seconds would
        otherwise spend it on cards merely out of the read's reach. See the three waits at the top
        of this module.

        Which card first: one GitHub already answered "no such card" for once, so a deletion is
        confirmed rather than left half believed; then cards whose row says open, because one of
        those missing is the news; then archived ones, asked about only so one deleted out of the
        archive is noticed. Within each, the card asked about longest ago.

        A deletion needs two answers, see `_gone`. Anything else GitHub says is followed at once,
        and anything it cannot say this time is left for the wait to bring back round. A rate limit
        is answered, not raised: the question spends the linker's budget, as the listing does, so
        the poller holds this board alone. The rest of the pass still runs, because the listing
        already came back and what follows is Discord and the installation, not that budget.
        """
        key = board_key(board)
        now = self._clock()
        last = self._card_read_at.get(key)
        if last is not None and now - last < CARD_READ_SPACING_SECONDS:
            return None
        due = [row for row in missing if self._due(row, now)]
        if not due:
            return None
        row = min(
            due,
            key=lambda one: (
                one.tracked_item_id not in self._gone_once,
                one.archived,
                self._asked.get(one.tracked_item_id, -math.inf),
            ),
        )
        # Recorded before the question, so one that fails waits its turn rather than being asked
        # again on every pass.
        self._card_read_at[key] = now
        self._asked[row.tracked_item_id] = now
        try:
            card = await self._cards.read_card(board.board_owner, board.project_number, row.card_id)
        except GitHubRateLimitError as limit:
            return limit
        except ShannonError as unanswered:
            # Never a deletion: only the card's own 404 is, and `read_card` keeps everything else
            # out of None. Asked again once its wait comes round.
            logger.warning(
                "could not ask GitHub about card %s, which board %s belonging to %r no longer "
                "lists: %s",
                row.card_id,
                board.project_number,
                board.board_owner,
                unanswered,
            )
            return None
        try:
            if card is None:
                await self._gone(row)
            else:
                self._gone_once.discard(row.tracked_item_id)
                if not await self._follow(row, card):
                    # GitHub has said what became of the card and only Discord is behind, so it is
                    # due again at the board's next question rather than after its wait.
                    self._asked.pop(row.tracked_item_id, None)
        except LeadLostError:
            raise
        except Exception:
            logger.exception("could not follow card %s to where the board has put it", row.card_id)
        return None

    def _due(self, row: TicketThread, now: float) -> bool:
        """Whether a missing card's wait has run out. A first "no such card" has none: the
        second answer is what is waited for, and the spacing per board already paces it."""
        if row.tracked_item_id in self._gone_once:
            return True
        asked = self._asked.get(row.tracked_item_id)
        wait = ARCHIVED_CARD_RECHECK_SECONDS if row.archived else MISSED_CARD_RECHECK_SECONDS
        return asked is None or now - asked >= wait

    async def _ticket_threads(self, repository_id: int) -> list[TicketThread]:
        async with self._sessionmaker() as session:
            return await TrackedItemStore(session).ticket_threads(repository_id=repository_id)


async def shut_before_saying(threads: SaysAndShuts, thread_id: int, *, before: str) -> bool:
    """Shut a thread about to be told it is finished, answering whether Discord did.

    The first half of the poller's `_say_it_moved` order, shared with a deleted card's thread
    (issue #198), which is finished the same way and says the same nothing about a lock it could
    not take. `before` finishes the log line's sentence.
    """
    try:
        await threads.set_shut(thread_id=thread_id, shut=True)
    except DiscordGatewayError as refusal:
        logger.warning("could not shut thread %s before %s: %s", thread_id, before, refusal)
        return False
    return True


async def say_and_shut_again(
    threads: SaysAndShuts, thread_id: int, panel: Panel, *, shut: bool, failing: str, wanted: bool
) -> None:
    """Post one line in a thread, and shut it again where it was shut: posting reopens it.

    The second half of the poller's `_say_it_moved` order, one handler around both for the reason
    its docstring gives, shared by every line the poller leaves in a thread it has just shut or
    reopened. `failing` finishes the sentence "could not ..." for the log.

    `wanted` is whether the thread asked for lines like this one, issue #163. Every caller
    has shut or reopened the thread before asking, and that stands either way: only the line
    is left out, and the second shut with it, since all that shut undoes is the post.
    """
    if not wanted:
        logger.info("thread %s has state off, so this did not %s", thread_id, failing)
        return
    try:
        await threads.post(thread_id=thread_id, panel=panel)
        if shut:
            await threads.set_shut(thread_id=thread_id, shut=True)
    except DiscordGatewayError as refusal:
        logger.warning("could not %s: %s", failing, refusal)


class _Fate(StrEnum):
    """What the board has done to a mirrored draft card since its row was last written."""

    ARCHIVED = "archived"
    RESTORED = "restored"


class _Shut(StrEnum):
    """What Discord made of a request to shut or reopen a thread. See `CardFates._try_to_shut`."""

    DONE = "done"
    GONE = "gone"
    REFUSED = "refused"
    LATER = "later"


def _fate_of(card: BoardItem, *, archived: bool) -> _Fate | None:
    """What has become of a card whose row says `archived`, or None where nothing has.

    A card that is no longer a draft is nobody's business here: it was converted, and the
    hand-over is what follows that, archived or not.
    """
    if not card.is_draft or card.archived is archived:
        return None
    return _Fate.ARCHIVED if card.archived else _Fate.RESTORED


def _on_this_board(board: Board, row: TicketThread) -> bool:
    """Whether a ticket row belongs to the board this pass read, owner and number both.

    Only asked of a card the read left out. A relink leaves the old board's rows behind, and
    asked about on the new board every one of their cards answers that GitHub has no such card
    - which would be read as deleted. The page names the board's number as well as its owner, so
    it is the whole answer. See `domain.board.is_board_page`.
    """
    return is_board_page(row.board_url, owner=board.board_owner, number=board.project_number)
