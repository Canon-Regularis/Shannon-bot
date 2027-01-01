"""Moving an item through the workflow: its status, its priority and its other labels.

GitHub is written first and Discord second, which the requirements ask for and which is also the
only order that can be recovered from. The labels are the record; the stored status and the
metadata block are a mirror of them, so a run that dies half way leaves the item correct on
GitHub and stale here, and the next event or the next command corrects it. The other order
leaves Discord claiming something GitHub never agreed to.

**Kept whole, and that is a decision rather than a backlog item.** Issue #210 asked for this file
to be split where a seam already exists in the prose, or for the reason it stays one to be written
down. The
prose names one job and no seam inside it. A status change is one ordered sequence. Every
refusal, the board's included, comes before the first write. It writes the labels on GitHub;
under the item's hold it writes the row, redraws the thread and, for a move into or out of Done,
sets the lock, putting the row back if the redraw fails; and it moves the card last, once the hold
is let go. The priority and label commands are shorter runs of the same sequence. The board steps
sit at both ends of it and work from the row the rest uses: the board's refusal measures the move
from the row's status, and the card move is handed the status read under the hold and writes the
column it landed in back to the row. The label step reads the board's columns too. Cutting the
board out would spread one ordering across modules. The protocols stay here because this is where
they are consumed. About half the file is prose, most of it recording bugs fixed here.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shannon.db.stores.thread_pointers import ThreadPointerStore
from shannon.db.stores.tracked_items import TrackedItemStore
from shannon.discord_bot.errors import DiscordGatewayError, ThreadNotFoundError
from shannon.domain.board import must_pass_through
from shannon.domain.enums import ObjectType, Priority, Status, spoken
from shannon.domain.errors import PermanentError, ShannonError
from shannon.domain.models import Label, TrackedSnapshot
from shannon.domain.text import code_span
from shannon.github import labels
from shannon.github.client import GitHubClient
from shannon.github.projects import BoardColumn, BoardOrder, CardMove, CardMoved
from shannon.services.label_definitions import LabelDefinitions
from shannon.services.labels import RepositoryLabels
from shannon.services.locating import (
    BoardCard,
    FoundItem,
    NotAnItemThreadError,
    locate,
    renamed_away,
)
from shannon.services.sync.items import ItemKind, ShutsAndKnowsServers, SyncsItems
from shannon.services.sync.one_at_a_time import ItemLock

logger = logging.getLogger(__name__)


class WorkflowRefusedError(ShannonError):
    """The change is not one this item can be given right now."""


class ItemMovedError(ShannonError):
    """Somebody else moved or untracked the item mid-command, so its thread was left alone.

    Its label on GitHub may already be written, because a change writes that first.

    Deliberately not a `WorkflowRefusedError`, which the board poller reads as a final answer
    and writes the card off for: the column is recorded, and since nothing else rederives a
    status from a board, no poll looks at that card again. This is the opposite of final. The
    only thing that brings the card round is the column being left unwritten, which is what the
    poller does for any other `ShannonError`.
    """


@dataclass(frozen=True, slots=True)
class _Lock:
    """What became of the one Discord call a status change makes, and whether to ask again."""

    locked: bool
    refused: bool = False
    permanent: bool = False
    # The thread this was asked to lock is not there any more, which is a different answer from
    # a refusal: nothing about the lock is wrong and asking again for the same thread can only
    # fail the same way. What it needs is the thread rebuilt.
    thread_missing: bool = False


@dataclass(frozen=True, slots=True)
class WorkflowOutcome:
    """What the person who ran the command is told."""

    full_name: str
    number: int
    changed: bool
    locked: bool = False
    # Set when Discord refused the lock step, with the direction that was asked for. What to
    # tell somebody about a thread that would not lock and one that would not unlock is not the
    # same sentence: the second one means nobody can reply in it.
    lock_refused: bool = False
    wanted_locked: bool = False
    # Whether asking again could ever work. A missing permission cannot be waited out, and the
    # board poller is the one caller with nobody to tell, so it is the one that has to know the
    # difference between a refusal worth another poll and one that will refuse every poll.
    lock_refusal_is_permanent: bool = False
    # Set where the board had no column standing for what was just set. The change landed
    # everywhere that matters, so this is a caveat on a success rather than a failure - but
    # it is the one board refusal a person can see for themselves, because they will open
    # the board and find the card where it was. The others are invisible and identical for
    # every command, and saying them would be a warning attached to nothing they can do.
    board_has_no_column: bool = False
    # The label this moved, as the REPOSITORY spells it rather than as it was typed. Empty
    # for /status and /priority, which do not move an arbitrary one. The reply says it back, and
    # saying back what somebody typed would hide the one thing worth showing them: that
    # `/label BUG` wrote `bug`, because that is the label the repository actually has.
    label: str = ""


# How many of a repository's labels a refusal lists before it stops. A taxonomy can be long and
# the reply is one Discord message.
_ENOUGH_TO_SHOW = 15


class WhoIsMovingTheCard(Protocol):
    """The authorisation a particular member granted, for a card to be moved as them.

    One member, declared here because this is where it is consumed. Issue #170: before it, every
    card move went out under one shared token and GitHub recorded that account as having moved it,
    whoever had actually dragged anything. An empty string means they have granted none, which is a
    refusal rather than a fallback - moving a card as somebody else is the thing this replaced.
    """

    async def moving(self, *, guild_id: int, discord_user_id: int) -> str: ...


class MovesCards(Protocol):
    """Dragging an item's board card into the column standing for a status.

    Answers what became of it rather than raising for the ordinary ways there is nothing to
    do. The board is a mirror of the labels rather than the record, so none of them is worth
    failing a command that has already landed everywhere that counts - but one of them is
    worth mentioning, which is why the answer is not a bool.
    """

    @property
    def may_write(self) -> bool:
        """Whether this deployment writes to a board at all.

        Asked because the object itself is the only thing that knows. The flag is applied to the
        WRITER inside the board reader rather than by withholding the reader - issue #179, where
        withholding it also withheld the column-order rule - so a caller cannot tell from the
        wiring.

        One caller: the refusal that asks somebody to authorise. With writes off there is no write
        to authorise for, and asking anyway would refuse a command for a reason the person could do
        nothing about.
        """
        ...

    async def move_card(
        self,
        *,
        owner: str,
        project_number: int,
        card_id: int,
        state: Status | Priority,
        as_: str,
        column: str = "",
    ) -> CardMoved: ...

    async def order_for(
        self, *, owner: str, project_number: int, frm: Status, to: Status, column: str = ""
    ) -> BoardOrder | None: ...

    async def takes(self, *, owner: str, project_number: int, state: Status | Priority) -> bool:
        """Whether this board has the field a state is written to.

        Asked before somebody is refused for having authorised nothing, and only then. A
        Priority field is optional - GitHub's default template ships none - and on a board
        without one no card is ever written, so asking somebody to authorise a write that cannot
        happen would be refusing them for nothing. Issue #201.
        """
        ...


class EnsuresLabels(Protocol):
    """Making sure a label this bot writes exists on the repository in its colour. Issue #246."""

    async def ensure(self, owner: str, name: str, definition: labels.LabelDefinition) -> None: ...


class NamesColumns(Protocol):
    """A server's board columns, spelled and coloured as the board has them, in board order.

    `fresh` reads past whatever is cached, for a column added or renamed a moment ago.
    """

    async def columns(self, guild_id: int, *, fresh: bool = False) -> tuple[BoardColumn, ...]: ...


class LabelsItems(Protocol):
    """Putting a label on an item and taking one off.

    The typo check needs to know which labels a repository has. It reads them through
    `RepositoryLabels` (services/labels.py), which remembers the list for a while.
    """

    async def add_label(self, owner: str, name: str, number: int, label: str) -> None: ...

    async def remove_label(self, owner: str, name: str, number: int, label: str) -> None: ...


class ItemWorkflow:
    """Backs `/status`, `/priority`, `/label`, `/unlabel` and the board poller's moves.

    Every write is the same three steps with a different label: read the item as GitHub has it,
    put the labels right there, then bring the stored copy and the thread into line. It also
    fills the label picker of `/label` and `/unlabel` with the labels the repository has.
    """

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        github: LabelsItems,
        threads: ShutsAndKnowsServers,
        kinds: Mapping[ObjectType, ItemKind],
        repository_labels: RepositoryLabels,
        authorisations: WhoIsMovingTheCard,
        cards: MovesCards | None = None,
        *,
        definitions: EnsuresLabels,
        columns: NamesColumns | None = None,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._one_item = ItemLock(sessionmaker)
        self._github = github
        self._threads = threads
        self._kinds = kinds
        self._labels = repository_labels
        # Turns the member who asked into the credential a card is moved with. Issue #170.
        self._authorisations = authorisations
        # The board: moves cards and answers the column-order rule. The container always passes
        # it. Whether it may WRITE is decided inside it (`may_write`, SHANNON_BOARD_MAY_MOVE_CARDS,
        # issue #179), and each write goes out under the mover's own authorisation (issue #170),
        # so the order rule still runs with writes off. None only for a caller built with no
        # board at all.
        self._cards = cards
        # Puts a status or priority label on the repository in its colour before it is written,
        # and renames the one this bot used to write in its place. Issue #246.
        self._definitions = definitions
        # The board's own columns, so a status label is spelled and coloured as the board has
        # its column. None where this deployment reads no board, and then every status label is
        # one of this bot's own four.
        self._columns = columns

    async def set_status(
        self,
        *,
        thread_id: int,
        status: Status | None,
        column: str = "",
        acting: int | None = None,
    ) -> WorkflowOutcome:
        """Move an item to a status, and lock its thread once it is done.

        `acting` is the Discord member who asked, and None means nobody did - which is exactly
        one caller, the board poller. It calls this BECAUSE a card moved and would otherwise
        write the column it has just read straight back. It terminates either way - the next poll
        sees nothing further changed - so what it costs is a wasted call per moved card rather
        than a loop.

        It replaced a `tell_the_board` flag, and the type is the point. Since issue #170 a card is
        moved AS somebody, so "write to the board" and "whose authorisation to write with" are one
        question rather than two that can disagree. A board write with nobody to attribute it to is
        now unrepresentable rather than merely discouraged.

        `column` is the board column somebody picked or the poller saw, where there is one. The
        status drives the lock and the block in Discord; the column decides which of the board's
        own columns the card lands in, and since issue #246 the label too, `status: ` and that
        column, spelled and coloured as the board has it. It exists because a board may have two
        columns that mean one status. Empty where nothing named a column, and then the status
        picks the column as it always did.

        `status` is None for a column this bot has no status for, such as `Ready To Merge`, and the
        item then keeps the status it has. The column alone moves: the label, and the card, which
        the board's own column order still has to allow.
        """
        found = await locate(self._sessionmaker, thread_id)
        self._refuse_a_kind_it_cannot_move(found, instead="Move its card on the board instead.")
        snapshot = await self._fetch(found)
        # Before the status is filled in, so a closed issue is refused a column that is not Done.
        self._refuse_conflicting_status(found, snapshot, status)
        wanted = found.status if status is None else status
        label = await self._status_label(found, wanted, column)
        if acting is not None:
            await self._refuse_a_move_the_board_forbids(found, wanted, column)
            await self._refuse_a_card_nobody_authorised(found, acting, wanted)

        change = labels.status_change(snapshot.label_names, label.definition)
        if not label.settled:
            # Put on as it is, without making the repository hold it in a colour: see
            # `StatusLabel`. GitHub matches a label name without regard to case, so one the
            # repository has already is the one attached.
            change = replace(change, define=None)
        if change.nothing_to_do and found.status is wanted:
            return await self._repeat_status(
                found=found,
                snapshot=snapshot,
                change=change,
                wanted=wanted,
                status=status,
                column=column,
                acting=acting,
                thread_id=thread_id,
            )
        return await self._change_status(
            found=found,
            snapshot=snapshot,
            change=change,
            label=label,
            status=status,
            column=column,
            acting=acting,
            thread_id=thread_id,
        )

    async def _repeat_status(
        self,
        *,
        found: FoundItem,
        snapshot: TrackedSnapshot,
        change: labels.LabelChange,
        wanted: Status,
        status: Status | None,
        column: str,
        acting: int | None,
        thread_id: int,
    ) -> WorkflowOutcome:
        """The half of `set_status` for an item already where it is being put."""
        # Nothing to write, which is not the same as nothing to do. The lock is the last step
        # of a status change and the likeliest to have been refused on its own, so a repeat
        # is what gets it a second go.
        #
        # Both directions, and it used to be only one. Leaving DONE has to give the thread
        # back, and a refused unlock had nothing to try it again soon: the row already says
        # the new status, so `_change_status` would not touch the lock either. A status
        # command's render is told to leave the lock alone, so apart from this branch only a
        # later sync gives a pull request's thread back, where `PullRequestPolicy.shut` answers
        # False for an open one off DONE: a delivery, `/pr`, `/priority` or `/label`. Nothing
        # says one is coming. One 503 left a reopened pull request shut against the discussion
        # it had just been reopened for, while every later status command answered that it was
        # already where it was being put.
        #
        # A closed issue cannot reach here asking to be unlocked: `_refuse_conflicting_status`
        # refuses any status but DONE for one. That argument covered issues and only issues,
        # and a pull request has no such guard - so a MERGED one, whose thread the webhook shut
        # on the merge and whose row can still read IN_REVIEW because
        # `PullRequestPolicy.status_for` leaves the status alone, reached here asking for a
        # status that is not DONE and had its thread handed back. Running the command again
        # handed it back again. Only a later render shut it: a sync, where
        # `PullRequestPolicy.shut` answers True for a closed one, or a status command that
        # moved it. A merged pull request may never get either.
        #
        # So the state of the ITEM decides too, not the status alone. A reopened pull request
        # is not closed, so the case this branch exists for - a refused unlock on something
        # reopened - still gets its second go.
        wants_lock = _wants_lock(wanted, snapshot)
        # Held across the lock this sets, because this is a Discord call the sync path never
        # makes and so never covered. An event for the same item can be in its own Discord
        # phase right now, and locking is the step where interleaving shows: it is last on
        # both sides and decided from what each read before it started. The rebuild inside
        # goes through the ordinary sync, which takes this same lock and is let straight
        # through, because a caller already holding it is not something to wait for.
        async with self._one_item.held(found.github_object_id):
            moved_to = await self._status_now(found.tracked_item_id)
            if moved_to is not wanted:
                # Somebody moved the item while this waited, and their lock is the current
                # one. Everything this branch acts on was read before the wait: the status
                # off `locate`, the labels off a GitHub round trip after it. The branch
                # below never had this problem, because it re-reads under the row's own lock
                # and decides from what that gave back.
                #
                # Touching the lock anyway is not a stale write that rights itself. Locking
                # shuts a thread against a state the row no longer holds. For an open pull
                # request off DONE it stays shut until a later sync, where
                # `PullRequestPolicy.shut` answers False, or until somebody asks for the
                # status the row now holds, which repeats and reaches the lock below. Nothing
                # tells anybody either is needed. Unlocking is no safer, because the writer
                # that moved it may have shut the thread on purpose a moment ago.
                #
                # Raised rather than answered, and raised as its own kind. Answering with
                # an outcome was indistinguishable from the ordinary repeat that had nothing
                # to do, so the person was told their item was where it is not and the board
                # poller wrote the card off for good. A `WorkflowRefusedError` is no better
                # from the poller's side: it reads that as the board asking for something
                # the item cannot hold, which is final, and writes the column down for it.
                # This is the opposite of final, so it is the one error here that wants the
                # ordinary treatment: said to whoever ran it, and left for the next poll.
                asked = spoken(wanted) if status is not None else column.strip()
                raise ItemMovedError(
                    f"{found.full_name}#{found.number} is "
                    f"{spoken(moved_to) if moved_to is not None else 'no longer tracked'} "
                    f"now, not {spoken(wanted)}: somebody moved it while this was "
                    f"running, so its thread was left alone. Run this again if you still "
                    f"want it in {asked}."
                )

            lock = await self._set_lock(thread_id, wants_lock, guild_id=found.guild_id)
            if lock.thread_missing:
                thread_id, lock = await self._rebuild_and_lock(
                    found, snapshot, change, wants_lock, thread_id
                )
            await self._write_the_lock_down(found.tracked_item_id, thread_id, lock)

        # The card too, for the reason the lock above is retried here: a swallowed
        # board write is permanent. Nothing retries it, the poller only ever rederives
        # a status FROM a column, and a card left behind because GitHub was having a
        # moment is noticed by nothing. Running the command again is what a person
        # does, and it answered 'already Done' and asked the board nothing.
        repeated = acting is not None and await self._move_the_card(
            found, wanted, acting=acting, column=column
        )
        return _outcome(found, changed=False, lock=lock, wants_lock=wants_lock, no_column=repeated)

    async def _change_status(
        self,
        *,
        found: FoundItem,
        snapshot: TrackedSnapshot,
        change: labels.LabelChange,
        label: labels.StatusLabel,
        status: Status | None,
        column: str,
        acting: int | None,
        thread_id: int,
    ) -> WorkflowOutcome:
        """The half of `set_status` that writes a status the item does not have yet."""
        await self._apply(found, change, held=snapshot.label_names)
        # Everything from the row write to the lock, held to this one writer. The labels
        # above are GitHub's and are left outside it: what two writers of one item can
        # spoil for each other is the thread, and holding a connection across a rate
        # limited GitHub call would be paying for the wrong thing.
        async with self._one_item.held(found.github_object_id):
            previous = await self._store_status(found, status, acting=acting)
            # A column with no status keeps the status the row has NOW, read under its lock,
            # rather than the one read before three GitHub round trips: writing that back would
            # undo a move somebody else finished in between, and lift the lock theirs took.
            wanted = previous if status is None else status
            if status is None and previous is Status.DONE:
                # Finished by somebody else while this was writing the label, which the Done
                # refusal above could not see. Left where they put it: the label this wrote is
                # tidied by the next move, which every Done item still gets asked for.
                raise ItemMovedError(
                    f"{found.full_name}#{found.number} is {spoken(Status.DONE)} now: somebody "
                    f"finished it while this was running, so it was left {spoken(Status.DONE)}. "
                    "Move it to a status first if you still want it in that column."
                )
            try:
                written = await self._rerender(found, snapshot, change, settles_the_lock=False)
            except BaseException:
                # BaseException because being cancelled counts as a failure here. The poller is
                # cancelled where it stands when the process is asked to stop, and a card being
                # moved at that moment would otherwise keep a row nothing in Discord shows, which
                # the next poll after a restart writes off. Shielded so the cancellation cannot
                # interrupt the putting back as well; under it the await returns at once and the
                # write lands a moment later.
                await asyncio.shield(
                    self._give_the_status_back(found.tracked_item_id, wanted, previous)
                )
                raise

            # Touched only when DONE is on one side of the move or the other, so an ordinary
            # status change still costs no Discord call. Moving an OPEN pull request out of DONE
            # has to give the thread back here: the render above was told to leave the lifting
            # to this. Otherwise the lock `/status Done` took waits for a later sync, where
            # `PullRequestPolicy.shut` answers False, or for the same command run again, which
            # `_repeat_status` retries the lock for. Nothing tells anybody either is needed. The
            # commands to move it back are all allowed and all reported success, and left the
            # thread shut against the discussion they had just reopened. A closed one keeps its
            # thread shut, for the reason `_wants_lock` gives.
            wants_lock = _wants_lock(wanted, snapshot)
            touched = wanted is Status.DONE or previous is Status.DONE
            lock = (
                await self._set_lock(written or thread_id, wants_lock, guild_id=found.guild_id)
                if touched
                else _Lock(locked=False)
            )
            if touched:
                await self._write_the_lock_down(found.tracked_item_id, written or thread_id, lock)

        no_column = acting is not None and await self._move_the_card(
            found, wanted, acting=acting, column=column
        )

        logger.info(
            "%s#%s set to %s, labelled %r",
            found.full_name,
            found.number,
            wanted.value,
            label.definition.name,
        )
        return _outcome(found, changed=True, lock=lock, wants_lock=wants_lock, no_column=no_column)

    async def set_priority(
        self, *, thread_id: int, priority: Priority, acting: int | None = None
    ) -> WorkflowOutcome:
        """Move an item to a priority. Nothing is locked and no status moves with it.

        The stored priority has to agree as well as the label, which is the same rule the status
        half above follows and for the same reason: a run that puts the label on GitHub and then
        cannot reach Discord leaves the thread saying the old one. Asking GitHub alone, the
        repeat that is meant to repair that answers "already HIGH priority" and writes nothing,
        so the block stays wrong until some unrelated event for the item arrives, which for a
        merged pull request is never. Reproduced: label HIGH on GitHub, HIGH in the row, UNSET
        in the thread, and the command that exists to fix it reporting nothing to do.
        """
        found = await locate(self._sessionmaker, thread_id)
        self._refuse_a_kind_it_cannot_move(found, instead="Move its card on the board instead.")
        snapshot = await self._fetch(found)
        # Refused before anything is written, exactly as `set_status` refuses: the two commands
        # answer the same question about the same card. Issue #201: this half never asked, so a
        # member who had authorised nothing had the label written on GitHub, then the card write
        # failed for want of their credential and was logged and swallowed, under a reply saying
        # it had worked. Ahead of the repeat as well, because the repeat moves the card too.
        if acting is not None:
            await self._refuse_a_card_nobody_authorised(found, acting, priority)

        change = labels.priority_change(snapshot.label_names, priority)
        if change.nothing_to_do and found.priority is priority:
            # The board is asked on a repeat too, the same as the status half. Both
            # commands answer the same question and a repeat means the same thing in both:
            # try the half that has nothing else to retry it.
            repeated = acting is not None and await self._move_the_card(
                found, priority, acting=acting
            )
            return WorkflowOutcome(
                found.full_name, found.number, changed=False, board_has_no_column=repeated
            )

        await self._apply(found, change, held=snapshot.label_names)
        await self._rerender(found, snapshot, change)

        # `acting` means the same thing here as on the status half: whoever asked, and None for
        # nobody. It is optional for the same reason too, which is worth being plain about -
        # the alternative was a required argument on a path most callers reach without caring
        # about the board at all, and a default of None costs nothing because it is the safe
        # answer: no member, so nobody to refuse at the top and no board write here. The one
        # production caller, `/priority`, always passes one.
        #
        # There is no poller on this path, unlike the status half. The poller calls `set_status`
        # BECAUSE a card moved, and nothing polls a priority: the poll reads a card's column and
        # no other field. So None here is never a card being mirrored, only a caller that does
        # not care about the board.
        no_column = acting is not None and await self._move_the_card(found, priority, acting=acting)

        logger.info("%s#%s set to %s priority", found.full_name, found.number, priority.value)
        return WorkflowOutcome(
            found.full_name, found.number, changed=True, board_has_no_column=no_column
        )

    async def set_label(self, *, thread_id: int, name: str, adding: bool) -> WorkflowOutcome:
        """Put an ordinary label on an item, or take one off.

        Modelled on `set_priority` rather than on `set_status`: no stored column moves, so there
        is no row to write, nothing to put back when Discord fails, and no thread to lock.

        The two refusals are the whole of this command. Everything else here already existed.
        """
        found = await locate(self._sessionmaker, thread_id)
        self._refuse_a_kind_it_cannot_move(
            found,
            instead="A draft card has no labels on GitHub. Convert it to an issue there and "
            "this bot will track the issue from its own page.",
        )
        self._refuse_a_name_this_bot_owns(name)

        # Before the labels are listed, not after. Listing addresses GitHub by the stored
        # `owner/name`, and if that name has been taken by somebody else the refusal would read a
        # stranger's label taxonomy back to whoever ran the command.
        snapshot = await self._fetch(found)
        spelled = await self._spelling_the_repository_uses(found, name)

        change = labels.label_change(snapshot.label_names, spelled, adding=adding)
        if change.nothing_to_do:
            return WorkflowOutcome(found.full_name, found.number, changed=False, label=spelled)

        await self._apply(found, change, held=snapshot.label_names)
        await self._rerender(found, snapshot, change)

        logger.info(
            "%s#%s %s %r",
            found.full_name,
            found.number,
            "was labelled" if adding else "lost the label",
            spelled,
        )
        return WorkflowOutcome(found.full_name, found.number, changed=True, label=spelled)

    async def labels_for_thread(self, thread_id: int) -> tuple[str, ...]:
        """Every label the repository behind this thread has, for the picker.

        Asked on every keystroke, which is why the list is cached a repository at a time. A thread
        that is not a tracked item answers with nothing rather than raising: an autocomplete has
        nowhere to put a refusal, and an empty picker in a channel that is not an item's thread is
        the right amount of nothing to say.

        A kind this service cannot write to is the same nothing, and used not to be. A project
        ticket's thread is a tracked item, so it got past the guard above and was offered every
        label the REGISTERED REPOSITORY has - a full, working-looking picker where `set_label`
        then refused all of them. Answered off the same predicate the refusal uses, so the two
        cannot drift apart again.
        """
        try:
            found = await locate(self._sessionmaker, thread_id)
        except NotAnItemThreadError:
            return ()
        if not self._can_be_moved(found):
            return ()
        return await self._labels.names(found.owner, found.name)

    def _refuse_a_name_this_bot_owns(self, name: str) -> None:
        """Refuse a label that already means something here, and say how to set it properly.

        A status set this way would make the block contradict itself. Nothing on the webhook path
        reads a status back onto the stored column, so the item would go on showing one status
        while carrying the label of another, and the thread would post a line saying the status
        had been set when it had not moved at all.

        Priority fails the other way and is worse for it. `parse_priority` DOES feed the stored
        column on every sync, so `critical` written here changes an item's priority from a command
        that never mentioned priority.
        """
        reserved = labels.reserved_as(name)
        if reserved is None:
            return
        # The word rather than a command name. There used to be a table here mapping each state
        # to the command that owned it, written out because MEDIUM's was `set_med_priority` and
        # not `set_medium_priority` - a derived name would have been wrong for exactly one of the
        # eight and right everywhere it was tested. With the state a choice rather than a command
        # name, nothing about it is underivable and the table has nothing left to say.
        if isinstance(reserved, Priority):
            raise WorkflowRefusedError(
                f"{code_span(name)} already means {spoken(reserved)} priority here. Run "
                f"/priority and pick {spoken(reserved)} instead.",
                logged=f"the label typed already means {spoken(reserved)} priority here.",
            )
        # A status label names its column rather than a status since issue #246, so the column is
        # what to pick: `status: Ready To Merge` is a column this bot has no status for.
        raise WorkflowRefusedError(
            f"{code_span(name)} is a workflow status here. Run /status and pick {reserved} "
            "instead.",
            logged="the label typed is a workflow status here.",
        )

    async def _status_label(
        self, found: FoundItem, status: Status, column: str
    ) -> labels.StatusLabel:
        """The status label for this move, refusing one GitHub would not take.

        `labels.status_label_on` decides, from the board's own columns: the column the card lands
        in, spelled and coloured as the board has it, or one of this bot's own four names.
        """
        label = labels.status_label_on(await self._board_columns(found), status, column)
        name = label.definition.name
        if len(name) > labels.LONGEST_LABEL:
            raise WorkflowRefusedError(
                f"{code_span(name)} is {len(name)} characters, and GitHub takes a label of "
                f"{labels.LONGEST_LABEL} at most. Give that column a shorter name on the board to "
                "use it here.",
                logged=f"a status label of {len(name)} characters, and GitHub takes "
                f"{labels.LONGEST_LABEL} at most.",
            )
        return label

    async def _board_columns(self, found: FoundItem) -> tuple[BoardColumn, ...] | None:
        """The board's columns, empty for no board, or None where the board will not read.

        Read fresh, as `order_for` and the card write read it. The label names the column the
        card lands in, and a cached answer a column rename old would name one the card write no
        longer finds - a settled label, made in its colour, for a column the card is not in. One
        read per move, beside the two the card write already makes.

        None does not fail the move. The label is then the name it was given, unsettled - see
        `labels.StatusLabel` - and a GitHub outage must not take `/status` down for everybody,
        the same bargain the board's column order makes.
        """
        if self._columns is None:
            return ()
        try:
            board = await self._columns.columns(found.guild_id, fresh=True)
        except ShannonError as unreadable:
            logger.warning(
                "could not read the board's columns for %s#%s: %s",
                found.full_name,
                found.number,
                unreadable.message,
            )
            return None
        return board

    async def _spelling_the_repository_uses(self, found: FoundItem, name: str) -> str:
        """The repository's own spelling of this label, refusing one it does not have.

        Refused rather than written, because GitHub creates a label it has never seen instead of
        refusing. That is what lets the workflow commands work on a repository nobody prepared,
        and it is exactly wrong for a name somebody typed: one slip adds a label to the repository
        for good, and nothing here can list or delete one afterwards.
        """
        spelled = await self._labels.spelled(found.owner, found.name, name)
        if spelled is not None:
            return spelled

        known = sorted(await self._labels.names(found.owner, found.name))
        if not known:
            raise WorkflowRefusedError(
                f"{found.full_name} has no labels at all yet, so there is none to set. Make one "
                "on GitHub first."
            )
        shown = ", ".join(known[:_ENOUGH_TO_SHOW])
        rest = len(known) - _ENOUGH_TO_SHOW
        raise WorkflowRefusedError(
            f"{found.full_name} has no label called {code_span(name)}. It has: {shown}"
            + (f", and {rest} more." if rest > 1 else ", and one more." if rest == 1 else "."),
            logged=f"{found.full_name} has no label of the name typed.",
        )

    async def _move_the_card(
        self, found: FoundItem, state: Status | Priority, *, acting: int, column: str = ""
    ) -> bool:
        """Drag this item's board card to match, where there is one and it may be.

        Answers whether the board had nowhere to put it, which is the one refusal worth
        passing back. Everything that matters has already landed by this point: the labels
        are on GitHub, the row is written and the thread is redrawn. So a failure here is
        logged and swallowed rather than raised - told to whoever ran the command it would
        read as the change having failed, which it did not.

        A 422 is the one worth reading in the log. `_raise_for_status` carries GitHub's own
        words, and this write's body shape was taken from published documentation rather
        than from a live board, so that message is the first real evidence either way.
        """
        if self._cards is None or found.card is None:
            return False

        # Whoever asked. Somebody with no authorisation only gets this far where there is
        # nothing to write - board writes are off, or the board has no field for this state -
        # and then nothing is sent at all. Never an empty credential: a card moves as somebody or
        # not at all, and `move_card` refuses one too. Issue #201.
        mover = await self._authorisations.moving(guild_id=found.guild_id, discord_user_id=acting)
        if not mover:
            return False

        try:
            moved = await self._cards.move_card(
                owner=found.card.owner,
                project_number=found.card.project_number,
                card_id=found.card.card_id,
                state=state,
                as_=mover,
                column=column,
            )
        except ShannonError as refused:
            logger.warning(
                "%s#%s is %s here, but its card on board %s was left where it was: %s",
                found.full_name,
                found.number,
                spoken(state),
                found.card.project_number,
                refused.message,
            )
            return False

        if moved.outcome is CardMove.MOVED and isinstance(state, Status):
            # The column the BOARD calls it, not the state that was asked for. The
            # poller compares the column it last saw by text, so leaving this stale
            # makes the next poll read this bot's own write as somebody dragging the
            # card - and worse, a real drag BACK to the old column inside one poll
            # interval reads as never having moved and is dropped for good.
            #
            # Status alone. The stored column is the STATUS column: a priority lands
            # in a different field entirely, and writing its option name here would
            # tell the poller the card had moved to a column called HIGH.
            async with self._sessionmaker() as session, session.begin():
                await TrackedItemStore(session).remember_column(found.tracked_item_id, moved.column)
        return moved.outcome is CardMove.NO_COLUMN

    def _can_be_moved(self, found: FoundItem) -> bool:
        """Whether this service has any way to write to the item behind a thread.

        One predicate rather than two, because the refusal below and the picker in
        `labels_for_thread` were answering it separately and disagreeing: the picker offered a
        draft card the whole repository's labels and the refusal then turned every one of them
        down.
        """
        return found.object_type in self._kinds

    async def _refuse_a_card_nobody_authorised(
        self, found: FoundItem, acting: int, state: Status | Priority
    ) -> None:
        """Refuse before anything is written, where this member has authorised no board access.

        Issue #170. A card is moved AS the person who asked, so somebody who has granted nothing
        cannot move one - and this is the one board refusal they can fix themselves, in one
        command, which is what makes refusing better than carrying on quietly.

        Deliberately NOT the shape the other board failures take. Those are logged and swallowed
        after the labels, the row and the thread have landed, on the argument that a warning
        attached to a fix the caller cannot make is noise. That argument inverts here: the caller
        CAN make the fix, so the reply is worth having - and it comes first, before anything has
        happened, so there is no half-done change to explain.

        Only where there is a write to make. Three ways there is not, and each would otherwise
        refuse a command for a reason the person could do nothing about:

        - the item has no card, because nobody added it to the board;
        - this deployment has board writes turned off, so no credential of anybody's would be
          used. Asking somebody to authorise access for a write that is not going to happen is
          worse than saying nothing. That is `may_write` rather than a None check, because the
          flag is applied to the WRITER inside the board reader and not by withholding it;
        - the board has no field for this state. A Priority is optional and GitHub's default
          template ships none, and refusing `/priority` there was a regression of issue #201's
          own making. Asked last, once the member turned out to have no authorisation, so
          somebody who has one pays nothing for the question.
        """
        if self._cards is None or not self._cards.may_write or found.card is None:
            return
        if await self._authorisations.moving(guild_id=found.guild_id, discord_user_id=acting):
            return
        if await self._has_somewhere_to_write(self._cards, found.card, state):
            raise WorkflowRefusedError(
                "This server mirrors a project board and you have not authorised this bot to "
                "move cards as you, so nothing was changed. Run /board authorise and sign in to "
                "GitHub: a card is moved as YOU, so the board's history names whoever moved it "
                "rather than one shared account."
            )

    async def _has_somewhere_to_write(
        self, cards: MovesCards, card: BoardCard, state: Status | Priority
    ) -> bool:
        """Whether the board has the field this state is written to, refusing where unsure.

        Unsure counts as yes. A board that cannot be read at all is one this member could still
        write to once they have authorised - their grant is not the linker's - so the refusal
        that asks them to stands. Answering no instead would put back the swallowed write this
        refusal replaced.
        """
        try:
            return await cards.takes(
                owner=card.owner, project_number=card.project_number, state=state
            )
        except ShannonError as unreadable:
            logger.warning(
                "could not read board %s to see whether it takes a %s: %s",
                card.project_number,
                type(state).__name__.lower(),
                unreadable.message,
            )
            return True

    def _refuse_a_kind_it_cannot_move(self, found: FoundItem, *, instead: str) -> None:
        """Refuse a thread whose item this service has no way to write to.

        A project ticket is a draft card on a board. It has no repository page and no labels, so
        there is nothing here to set: its status is the column it sits in, and the board is where
        that gets changed.

        The KeyError this stands in front of is the smaller half of why it exists. A draft card
        has no number, so `_snapshot` carries the BOARD's number in that slot and `FoundItem.of`
        reads it straight back. Drop the guard and nothing raises: the write goes to
        `/repos/{owner}/{name}/issues/{project_number}/labels` and lands on whatever issue or
        pull request happens to hold that number, under a reply naming an item nobody asked
        about. Widening `_kinds` with a TICKET entry does not fix that, it hides it - there is no
        `(owner, name, number)` that addresses a draft.

        `instead` is the one sentence that differs by caller. Required rather than defaulted:
        three callers, three sentences, and a default would be an arm nothing reaches. Telling
        somebody to move the card is right for a status and wrong for a label, which is a column
        rather than a label and was the advice this gave for both.
        """
        if self._can_be_moved(found):
            return
        raise WorkflowRefusedError(
            f"That thread is a project {found.object_type.value.lower()}, which has no "
            f"GitHub labels to set. {instead}"
        )

    def _refuse_conflicting_status(
        self, found: FoundItem, snapshot: TrackedSnapshot, status: Status | None
    ) -> None:
        """Refuse, rather than write a status that something else is going to overwrite.

        An issue's status is not this service's alone to decide. The requirements make closing
        an issue mean done, and the sync path enforces that on every delivery, so both
        directions of disagreement have to be refused here: marking an open issue done, and
        marking a closed one anything else. Writing either would put the label on GitHub,
        report the change as made, and then have the very next render take it back.

        None is a board column this bot has no status for, which is not Done either: a closed
        issue labelled `status: Ready To Merge` would be Done in Discord and not on GitHub. Nor is
        anything else that is Done moved to one. The item would keep DONE, and its thread shut,
        while its label and its card said `Ready To Merge`.
        """
        if found.object_type is ObjectType.ISSUE:
            if snapshot.closed and status is not Status.DONE:
                raise WorkflowRefusedError(
                    f"That issue is closed on GitHub, which is what makes it "
                    f"{spoken(Status.DONE)}. Reopen it there to give it another status."
                )
            if not snapshot.closed and status is Status.DONE:
                raise WorkflowRefusedError(
                    f"Close the issue on GitHub to mark it {spoken(Status.DONE).lower()}; "
                    "that locks the thread too."
                )
            return
        if status is None and found.status is Status.DONE:
            raise WorkflowRefusedError(
                f"That item is {spoken(Status.DONE)}, and a column this bot has no status for "
                "would leave it Done with its thread shut. Move it to a status first."
            )

    async def _refuse_a_move_the_board_forbids(
        self, found: FoundItem, status: Status, column: str = ""
    ) -> None:
        """Refuse a jump the board's own column order does not allow.

        This replaced a rule written out in Python - a pull request had to be `Ready for merge`
        before `Done` - with the same requirement read off whatever columns a board has. The
        old constant could only ever be right for a board that happened to use that word, and
        GitHub's own default template does not.

        Only when somebody is acting, which is exactly not the poller. The poller calls
        BECAUSE a card has already moved: somebody dragging one is the fact being mirrored
        rather than a request to be judged, and a poll has nowhere to put a refusal anyway.
        Refusing there would leave the board and the row disagreeing for ever, with the card
        where the person put it and the status where it was.

        Silent wherever there is nothing to ask: no board client, no card, no board, or a board
        whose columns will not read. Board writes being off does not silence it: the order is a
        read, and only the write is gated. The rule comes from a list this bot did not write, so
        it fails open the way every other board read on this path does - a GitHub outage must
        not take `/status` down for everybody.
        """
        if self._cards is None or found.card is None:
            return

        try:
            order = await self._cards.order_for(
                owner=found.card.owner,
                project_number=found.card.project_number,
                frm=found.status,
                to=status,
                column=column,
            )
        except ShannonError as unreadable:
            logger.warning(
                "could not read board %s to check the move for %s#%s: %s",
                found.card.project_number,
                found.full_name,
                found.number,
                unreadable.message,
            )
            return
        if order is None:
            return

        # The column the card is actually in wins over the one this item's status maps to.
        # They differ on a board with two columns reading as one status - GitHub's template
        # ships `In progress` and `In review`, both IN_REVIEW - and the card's own column is
        # the one the next move is measured from.
        skipped = must_pass_through(
            order.columns, frm=found.column or order.leaving, to=order.arriving
        )
        if not skipped:
            return
        raise WorkflowRefusedError(
            f"Its board goes {' -> '.join(order.columns)}, so moving that card to "
            f"{order.arriving} would skip {', '.join(skipped)}. Move it to {skipped[0]} first, "
            "or drag the card on the board yourself."
        )

    async def _fetch(self, found: FoundItem) -> TrackedSnapshot:
        """Read the item from GitHub, and refuse anything that is not the repository we mean.

        Everything below this addresses GitHub by the stored `owner/name`, and a name is not an
        identity. GitHub frees one the moment a repository is renamed, transferred or deleted,
        and the stored one goes stale by design: nothing corrects it until an item webhook
        arrives, and for a repository that has been renamed away no webhook ever will.

        So the path this asks about can be somebody else's repository by the time it is asked.
        Unchecked, the labels were written onto their item, the re-render resolved the fetched
        snapshot by its own id and opened a thread in whichever server had registered it, and
        `/status Done` locked that thread rather than the one the command was run in. The reviewer
        was told it worked and their own thread never changed.

        The check is free. The snapshot already carries the id, and comparing it costs no call.
        """
        snapshot = await self._kinds[found.object_type].fetch(found.owner, found.name, found.number)
        if snapshot.repository.github_repo_id != found.github_repo_id:
            # Not `found.refuse_a_different_repository`: the board poller reads
            # WorkflowRefusedError as final and writes the card off, where a
            # RepositoryMismatchError would have it retried on every poll.
            raise WorkflowRefusedError(renamed_away(found.full_name))
        return snapshot

    async def _apply(
        self, found: FoundItem, change: labels.LabelChange, *, held: Sequence[str]
    ) -> None:
        """Put the labels right on GitHub.

        Removals first. The two states this can be interrupted in are an item with no status
        label and an item with two, and the first is the one a reader can make sense of.

        The label being put on is made to exist in its colour after the removals and before the
        add. After, because making it can be renaming the label it replaces, which moves that label
        on every item at once - this one included, if it were still carrying it, and the removal
        would then ask GitHub to take off a label the item no longer has. Before, because adding a
        label the repository does not have makes it grey. Issue #246.
        """
        for name in (*change.remove, *_renamed_since(change, held)):
            await self._github.remove_label(found.owner, found.name, found.number, name)
        if change.define is not None:
            await self._definitions.ensure(found.owner, found.name, change.define)
        if change.add:
            await self._github.add_label(found.owner, found.name, found.number, change.add)

    async def _rerender(
        self,
        found: FoundItem,
        snapshot: TrackedSnapshot,
        change: labels.LabelChange,
        *,
        settles_the_lock: bool = True,
    ) -> int | None:
        """Bring the thread in line, through the same path a webhook takes.

        The snapshot is carried forward with its labels corrected rather than fetched again.
        Re-syncing the one that was read before the write would take the priority straight back
        off the labels it no longer has, which is the change undoing itself.

        Answers with the thread that was actually written to. It is usually the one the command
        was run in, and is not when somebody deleted that thread in between: the sync opens a
        replacement, and locking the id the command arrived on would lock nothing.
        """
        result = await self._kinds[found.object_type].sync.sync(
            _relabelled(snapshot, change), settles_the_lock=settles_the_lock
        )
        return result.thread_id

    async def _status_now(self, tracked_item_id: int) -> Status | None:
        """What the row says this moment, or None for a row that is no longer there.

        Asked inside the hold and nowhere else. A repeat exists to give a lock that was refused
        another go, and what makes it a repeat is the row already saying what is being asked for.
        That was read before the wait for the hold, and the whole point of the wait is that
        somebody else is writing.

        Answers with the status rather than with yes or no, because whoever is told about this
        wants to know what it moved to, and this is the only place that knows.
        """
        async with self._sessionmaker() as session:
            item = await TrackedItemStore(session).get_by_id(tracked_item_id)
        return item.status if item is not None else None

    async def _set_lock(self, thread_id: int, locked: bool, *, guild_id: int) -> _Lock:
        """Close a finished item's thread to further replies, or open it again.

        Last, after the metadata is written. A locked thread still takes this bot's edits, so
        the order is not what makes it work; it is that the lock is the step most likely to be
        refused, and everything before it is worth keeping when it is.

        Answers whether the lock is where it was asked to be, and separately whether Discord
        refused to put it there. Raising instead is what this used to do, and it told the person
        who ran the command that the whole thing had failed, when everything before this had
        landed: the labels are on GitHub, the status is in the row, the thread says so. The two
        readings are a long way apart for somebody deciding whether to run it again, and a
        refusal here is usually one permission rather than anything to wait out.

        Only the gateway errors, and only around this call. Anything else still raises, and
        anything that fails before this still fails the command outright, because then nothing
        did happen.

        Whether a refusal is permanent is not the exception type alone. A bot that has been
        removed from the server is answered exactly as one that was never given the permission,
        and the two want opposite things: nobody grants a permission by waiting, and nobody
        fixes an absence any other way. It matters most where nobody is watching. The board
        poller writes a move off as carried through on a permanent refusal, deliberately, so
        that one missing permission does not put every card ever dragged to Done into a set
        retried on every board poll (every couple of seconds by default) for ever. Filed that way
        while the bot is out for five minutes, the card is recorded as moved with its thread left
        open and no poll looks at it again.
        """
        try:
            await self._threads.set_shut(thread_id=thread_id, shut=locked)
        except ThreadNotFoundError as error:
            logger.info("thread %s is gone, so there was nothing to lock: %s", thread_id, error)
            return _Lock(locked=False, refused=True, thread_missing=True)
        except DiscordGatewayError as error:
            logger.warning("could not set the lock on thread %s: %s", thread_id, error.message)
            return _Lock(
                locked=False,
                refused=True,
                permanent=(
                    isinstance(error, PermanentError) and await self._threads.is_in(guild_id)
                ),
            )
        return _Lock(locked=locked)

    async def _store_status(
        self, found: FoundItem, status: Status | None, *, acting: int | None
    ) -> Status:
        """Written before the re-render, because the render reads it back off the row.

        None writes nothing: a board column this bot has no status for keeps the status the row
        has, and answering with it is how the caller learns what that is under the lock.

        Answers with the status it replaced, read under the row's own lock. Whether the thread
        gets locked or given back is decided from that and not from the read at the top of the
        command, because three GitHub round trips sit in between and two commands overlapping
        across them both decided from a row neither of them still had.

        What that cost: a pull request at READY_FOR_MERGE, a `/status Done` and a
        `/status In review` from two reviewers, or from a reviewer and the board poller. The one
        that was not finishing the item read a status that was not DONE yet, so it never asked
        for the thread back, while `/status Done` locked it last. The item was left reading
        IN_REVIEW with its thread shut, and both users were told their command had worked. It
        stayed shut until a later sync of the pull request, where `PullRequestPolicy.shut` answers
        False, or until somebody ran `/status In review` again, which nothing told them to do.
        """
        async with self._sessionmaker() as session, session.begin():
            item = await TrackedItemStore(session).get_by_id(found.tracked_item_id, lock=True)
            if item is None:
                # Untracked after the label write, so the row is gone for good: a retry can only
                # be refused, and the person has to hear that GitHub already has the label.
                raise ItemMovedError(
                    f"{found.full_name}#{found.number} stopped being tracked here while this was "
                    "running. Its label on GitHub was set; its thread was left alone."
                )
            previous = item.status
            if status is None:
                return previous
            if acting is None and previous not in (found.status, status):
                # Issue #214. The poller goes by a board read before those round trips, and a
                # `/status`, or another copy that has the lead by now, may have made a newer move.
                # Written over, that one is lost where its column is recorded after this one's: the
                # card then matches, and no poll looks at it again. A person is different. They
                # asked just now, and theirs is the later word.
                raise ItemMovedError(
                    f"{found.full_name}#{found.number} was set to {spoken(previous)} while its "
                    f"card was being moved to {spoken(status)}, so it was left {spoken(previous)}."
                )
            item.status = status
            return previous

    async def _write_the_lock_down(self, tracked_item_id: int, thread_id: int, lock: _Lock) -> None:
        """Tell the row what this command just made the thread, so the sync path stops asking.

        These commands own the lock on an open pull request: no payload asks for one, and the sync
        is told to leave it alone on this path so a refusal reaches the person who ran the command
        rather than failing everything before it. The row is how the two halves agree. Without
        this it never hears, so it goes on reading a finished pull request as one whose thread
        has not been shut: every later delivery asks Discord to shut a thread already shut, and
        the staleness guard, which lets a delivery through while a lock is owed, lets every
        superseded delivery for that item straight past a guard that exists to stop an old
        payload overwriting newer state.

        Nothing is written for a refusal. The thread is not where it was asked to be, and the row
        saying otherwise is the one mistake that cannot be recovered from here.
        """
        if lock.refused:
            return
        async with self._sessionmaker() as session, session.begin():
            await ThreadPointerStore(session).note_the_lock(
                tracked_item_id, thread_id=thread_id, locked=lock.locked
            )

    async def _rebuild_and_lock(
        self,
        found: FoundItem,
        snapshot: TrackedSnapshot,
        change: labels.LabelChange,
        wants_lock: bool,
        thread_id: int,
    ) -> tuple[int, _Lock]:
        """Open a replacement for a thread that has gone, and lock that one instead.

        Only reached from the branch with nothing to write, which is the one branch that skips
        the render. Everywhere else the render runs first and rebuilds a missing thread on its
        own, because the write path turns Discord saying a thread is gone into a replacement.

        Here the lock is the only Discord call made, and it is the one step that needs the thread
        to already exist, so a thread deleted while this bot was not connected to hear about it
        could be noticed here and repaired nowhere. For a card on a board that never ended: the
        poller reads a refused lock as a bad moment worth another go, the column is what ends a
        retry and is deliberately not written, and the one thing that would have rebuilt the
        thread sits on the other side of the branch. A GitHub read, a thread fetch and two
        warnings for that card on every pass of the poller - every two seconds at the default
        interval, or every minute while a board too big for one page holds it on the slow clock -
        with nothing able to clear it.
        """
        rebuilt = await self._rerender(found, snapshot, change, settles_the_lock=False)
        # The one the command arrived on, where the render answered with nothing. It used to
        # reach for a field `FoundItem` does not have, which nothing noticed because nothing type
        # checked this file at the time, and every route to it is closed by an invariant somewhere
        # else: a repository row is never deleted, a channel mapping is never deleted, and a
        # ticket is refused before this. All true, and none of them stated anywhere near this line.
        on = rebuilt or thread_id
        return on, await self._set_lock(on, wants_lock, guild_id=found.guild_id)

    async def _give_the_status_back(
        self, tracked_item_id: int, written: Status, previous: Status
    ) -> None:
        """Put the row back when the step after it failed, so the move can be asked for again.

        The status has to be written before the thread is rewritten, because the render reads it
        off the row. So a render that fails leaves the row saying a move happened that nobody can
        see, and for a card on a board that is the end of it. The poller's entire retry is the
        column not being recorded, and both of its first-look guards read a card whose status
        already agrees and whose column was never written down as one it has never seen. The move
        it could not finish is written off on the very next poll, and no poll looks at that card
        again, because nothing else rederives a status from a board. A person running the command
        at least sees it fail and can run it again; nobody is standing over the poller.

        Only where the row still says what this wrote, so a status somebody else has set since is
        left alone. Nothing on the row separates somebody else having written the same status from
        the step being compensated for. Comparing a stamp does not help either: the render's own
        sync writes the row before the Discord call it dies on, so the stamp has moved in the
        ordinary case too.

        What used to make that dangerous was a second poller. It could read DONE off the row while
        this was in Discord and record the column, which is this one's whole retry marker, and then
        this put the row back. Two things stand in front of that since issue #214. One copy of the
        process reads the boards at a time (`db.poll_lead`). And the lead can change hands while a
        card is being moved, so a poller seeing a card for the first time takes the item's lock,
        which is held around the write, the render and this, and reads the row again before it
        writes the column down (`ProjectPoller._note_a_first_look`).

        The label on GitHub is left where it was put. Setting it is idempotent, the next attempt
        sets it again, and somebody reading GitHub in between sees where the card was dragged
        rather than a value that flickers back on its own.

        Its own failure is said out loud rather than raised, because the failure worth reporting
        is the one that brought us here.
        """
        try:
            async with self._sessionmaker() as session, session.begin():
                item = await TrackedItemStore(session).get_by_id(tracked_item_id, lock=True)
                if item is not None and item.status is written:
                    item.status = previous
        except Exception:
            logger.warning(
                "could not put tracked item %s back to %s after the move failed; it now reads "
                "%s with nothing in Discord to show it",
                tracked_item_id,
                previous.value,
                written.value,
                exc_info=True,
            )


def _wants_lock(wanted: Status, snapshot: TrackedSnapshot) -> bool:
    """Whether the item's thread belongs shut once it is at `wanted`.

    The item's state counts, not the status alone. A merged pull request can be moved off DONE,
    and its thread stays shut: the sync shuts a closed pull request's thread, so opening it again
    only left merged work open until the next delivery. Both halves of `set_status` ask here,
    because the rule was once written twice and one copy missed this.
    """
    return wanted is Status.DONE or snapshot.closed


def _outcome(
    found: FoundItem, *, changed: bool, lock: _Lock, wants_lock: bool, no_column: bool
) -> WorkflowOutcome:
    """What a status change answers with, from what became of its lock and its card."""
    return WorkflowOutcome(
        found.full_name,
        found.number,
        changed=changed,
        locked=lock.locked,
        lock_refused=lock.refused,
        wanted_locked=wants_lock,
        lock_refusal_is_permanent=lock.permanent,
        board_has_no_column=no_column,
    )


def _renamed_since(change: labels.LabelChange, held: Sequence[str]) -> tuple[str, ...]:
    """The new names of the old priority labels being taken off, where not going or staying on.

    Another item's write can rename `HIGH` to `priority: High` between this one reading its
    labels and taking `HIGH` off. The rename moves the label onto this item under its new name,
    the removal then finds nothing and is answered as done, and the item ends up carrying two
    priorities, which `parse_priority` reads back as the higher. So the new name is taken off as
    well. It costs a removal GitHub answers 404, swallowed, and only while an item still carries
    a label this bot used to write.

    A status label is left to the next move, which takes every other status label off. Its old
    name has no one new name to look for - it is renamed to whichever column claims it - and the
    stored status is never read back off a label, so nothing is decided from the stray one.

    A new name the item carried when it was read is not a rename landing: it is the label being
    kept. `change.add` cannot say so, because it is empty when the item already has the name, and
    that left `priority: High` taken off beside `HIGH` with nothing put back.
    """
    gone = {name.strip().casefold() for name in change.remove}
    held_folded = {name.strip().casefold() for name in held}
    return tuple(
        definition.name
        for definition in labels.PRIORITY_LABELS.values()
        if any(old.casefold() in gone for old in definition.replaces)
        and definition.name.casefold() != change.add.casefold()
        and definition.name.casefold() not in held_folded
        and definition.name.casefold() not in gone
    )


def _relabelled(snapshot: TrackedSnapshot, change: labels.LabelChange) -> TrackedSnapshot:
    """The snapshot as it will be once the change lands, without asking GitHub again.

    Only appends a label the item is not already carrying. An item can hold two labels the same
    reader answers for, such as `HIGH` beside `urgent` or two statuses at once, and the change then
    strips one and adds the canonical name, which the item already had. Appending it regardless
    rendered the tag twice in the thread, and which of the two happened depended on the order
    GitHub returned the labels in, so the same item state produced different blocks.
    """
    gone = {name.casefold() for name in change.remove}
    kept = [label for label in snapshot.labels if label.name.casefold() not in gone]
    if change.add and change.add.casefold() not in {label.name.casefold() for label in kept}:
        kept.append(Label(name=change.add, color=change.define.colour if change.define else None))
    return snapshot.relabelled(tuple(kept))


def build_item_workflow(
    sessionmaker: async_sessionmaker[AsyncSession],
    github: GitHubClient,
    threads: ShutsAndKnowsServers,
    *,
    pr_sync: SyncsItems,
    issue_sync: SyncsItems,
    authorisations: WhoIsMovingTheCard,
    cards: MovesCards | None = None,
    columns: NamesColumns | None = None,
) -> ItemWorkflow:
    """Assemble the workflow service with a fetcher and a renderer per object type."""
    return ItemWorkflow(
        sessionmaker,
        github,
        threads,
        {
            ObjectType.PR: ItemKind(
                fetch=lambda owner, name, number: github.get_pull_request(owner, name, number),
                sync=pr_sync,
            ),
            ObjectType.ISSUE: ItemKind(
                fetch=lambda owner, name, number: github.get_issue(owner, name, number),
                sync=issue_sync,
            ),
        },
        RepositoryLabels(github),
        authorisations,
        cards,
        definitions=LabelDefinitions(github),
        columns=columns,
    )
