from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shannon.db.stores.thread_pointers import ThreadPointerStore
from shannon.db.stores.tracked_items import TrackedItemStore
from shannon.discord_bot.errors import DiscordGatewayError, ThreadNotFoundError
from shannon.discord_bot.panels import Panel
from shannon.discord_bot.threads import (
    ArchivesThreads,
    KnowsItsServers,
    Notify,
    OpensThreads,
    ShutsThread,
)
from shannon.domain.errors import PermanentError, ShannonError
from shannon.domain.json import JsonObject
from shannon.domain.models import Fetcher, TrackedSnapshot
from shannon.domain.tracking import TrackedEvent, Tracking
from shannon.github.webhooks.events import EventHandler, WebhookOutcome
from shannon.services.sync.announcements import AnnouncesInThread, Arrival
from shannon.services.sync.one_at_a_time import LOCK_WAIT_SECONDS, ItemLock
from shannon.services.sync.policies import SyncPolicy
from shannon.services.sync.recording import ItemRecorder, Stale, SyncState
from shannon.services.sync.staleness import is_superseded
from shannon.services.sync.threads import ItemThreads, ThreadTarget, ThreadWrite

logger = logging.getLogger(__name__)

SnapshotParser = Callable[[str, JsonObject], TrackedSnapshot | None]


class SyncOutcome(StrEnum):
    SYNCED = "synced"
    NOT_TRACKED = "not_tracked"
    STALE = "stale"


class WrongPolicyError(PermanentError):
    """A sync policy was handed a snapshot of a kind it does not handle.

    A wiring mistake rather than anything a GitHub payload can cause, so retrying it for two hours
    would only delay the traceback that explains it.
    """


class SyncFailedError(ShannonError):
    """The item was fetched but Discord could not be brought in line with it."""


@dataclass(frozen=True, slots=True)
class SyncResult:
    """What a sync did.

    The outcome is explicit rather than signalled by returning nothing, because callers give
    different answers for a repository nobody registered and an event that arrived late.
    """

    outcome: SyncOutcome
    tracked_item_id: int | None = None
    thread_id: int | None = None
    # The server the thread is in, for a line said afterwards to check a refused post against.
    # Set wherever `thread_id` is.
    guild_id: int | None = None
    message_id: int | None = None
    created: bool = False
    notified: tuple[str, ...] = ()
    # A permission refused the thread being shut. Carried rather than raised, because the closing
    # header is written after the sync and is the only place anybody will read it.
    shut_refused: bool = False
    # The thread this sync moved the item off, for a caller with something to say in it. Only ever
    # set by a binding built to relocate, which is the one behind `/set_channel`.
    displaced: int | None = None
    # Which lines the item's thread asked for, read off the row this sync already held, so what is
    # said about the delivery afterwards obeys it without asking the database again. Issue #163.
    tracking: Tracking = field(default_factory=Tracking)

    @property
    def synced(self) -> bool:
        return self.outcome is SyncOutcome.SYNCED


class SyncsItems(Protocol):
    """Mirroring one snapshot, which is all any caller of this path asks for."""

    async def sync(
        self,
        snapshot: TrackedSnapshot,
        *,
        settles_the_lock: bool = True,
        arrived: int | None = None,
        read_after: int | None = None,
    ) -> SyncResult:
        """Bring Discord in line with one snapshot, holding the item to this one writer.

        Answers NOT_TRACKED for a repository nobody registered or a channel nobody mapped, STALE
        with the existing thread for a delivery older than what an item with a thread shows, and
        SYNCED for the rest. A lock a permission refused is not raised. SYNCED carries it as
        `shut_refused`, because the closing header is the only place anybody reads it, and STALE
        only logs it.

        Raises `WrongPolicyError` for a snapshot of the wrong kind, which is wiring and
        permanent. Raises `ItemBusyError` when another writer held the item past the wait, and
        `ItemNotReadyError` when the item was removed while its thread was being opened, both
        transient. A Discord failure raises `DiscordGatewayError`, unless it is stepped over
        below. A permanent refusal that is not stepped over passes through as permanent from a
        server this bot is in. From a server it is no longer in, it is raised as transient,
        because being let back in is what fixes it. Database errors pass through unwrapped.

        Stepped over rather than raised: a deleted thread on unlock, silently, since the write
        rebuilds it; a refused unlock, a failed re-archive, and a lock refused in a server this
        bot is in, all logged.

        A STALE answer still has side effects. A review request the payload made again is
        reopened in the database, and a thread the row says should be shut is shut. Discord is
        called under the item lock, with no row held.

        `arrived` is the number the queue gave this delivery, which is the order it reached
        this bot. It separates two deliveries carrying the same `updated_at`, which GitHub stamps
        to the second so they routinely do. None for a sync that came from a command or the board
        rather than from a delivery, and for one whose caller has no number to offer.

        `read_after` is for a snapshot read from GitHub rather than delivered: the newest delivery
        applied to the repository when the read began. With equal timestamps, an item that has
        had a newer one since is newer than the read, and the sync answers STALE (#215).

        `settles_the_lock` is False for a caller that takes the lock itself afterwards.

        Only `/status Done` and the commands beside it do. The flag hands them two things:
        lifting a lock, and the shut decided from the row for a pull request at DONE. They decide
        the status the lock follows from, they report a refusal to the person who ran them rather
        than failing everything before it, and they lock the thread the render actually wrote to.
        A second attempt from in here would take the refusal away from them and fail the command
        for something they were built to survive.

        Two shuts still run whatever the flag says: the one a closed item's payload asks for, and
        the one a stale answer finds still owed. A closed item moved between two statuses that
        are not DONE gets no lock from the caller, which touches it only when DONE is on one side
        of the move, so the sync's is the only one. The one owed on a stale answer follows the
        row, which the caller has just written. Where the caller does lock as well, its lock is a
        second attempt, and a bad moment on the sync's fails the command like any other failed
        render.
        """
        ...


@dataclass(frozen=True, slots=True)
class ItemKind:
    """How to read and re-render one kind of item.

    Both halves differ by object type: fetching is the client's, and rendering is the sync
    service's. Picking the kind is the caller's job, because a command only knows which thread it
    is in. A draft board card has no endpoint to fetch it by number, so some kinds are absent from
    the map.
    """

    fetch: Fetcher
    sync: SyncsItems


class ShutsAndKnowsServers(ShutsThread, KnowsItsServers, Protocol):
    """What the sync service itself needs of Discord: the lock, and whether the server is there.

    The second is only ever asked about a refusal, to tell a permission this bot was never given
    from a server it is no longer in.
    """


class OpensAndShutsThreads(ShutsThread, OpensThreads, ArchivesThreads, KnowsItsServers, Protocol):
    """Both thread roles, which only the wiring below needs.

    The service locks and the binding opens. Nothing holds this except the function that builds
    one from the other. Archiving is here for the one caller that asks for it, issue #185.
    """


class Notifier(Protocol):
    """Telling the people on an item that they are on it.

    Named here because this is the only thing the sync path asks of it. Who gets told and in
    what words is the notifier's business, not this module's.
    """

    async def notify(
        self,
        *,
        tracked_item_id: int,
        thread_id: int,
        guild_id: int,
        the_block_pinged: bool,
        the_thread_wants_them: bool,
    ) -> tuple[str, ...]: ...


class RecordsItems(Protocol):
    """The database half of a sync, which the service puts in order with the Discord half."""

    async def record(
        self, snapshot: TrackedSnapshot, arrived: int | None, read_after: int | None = None
    ) -> SyncState | Stale | None:
        """Bring the row in line with the snapshot, in one transaction, and say what to show.

        None for a repository nobody registered or a channel nobody mapped, and `Stale` for a
        delivery older than what an item with a thread already shows.
        """
        ...

    async def reopen_new_requests(self, tracked_item_id: int, snapshot: TrackedSnapshot) -> None:
        """Hand back the ping on a request a stale delivery made again."""
        ...

    async def stack_shown(self, tracked_item_id: int, revision: int) -> None:
        """The block now shows this stack revision. Issue #289."""
        ...


class ThreadBinding(Protocol):
    """Keeping one item pointed at one thread, whatever Discord does in between."""

    async def write(
        self,
        target: ThreadTarget,
        *,
        name: str,
        panel: Panel,
        replacement: Panel | None = None,
        notify: Notify = None,
    ) -> ThreadWrite:
        """`replacement` is what a thread opened to REPLACE one gets instead of `panel`.

        Two renderings of the same item, differing only in whether the people on it are live
        mentions. Which one a write needs is not known until the write is under way: an edit
        notifies nobody so it may carry them, a thread opened for the first time is meant to,
        and a thread opened because the old one was deleted or is in the wrong channel must not.
        Nothing about the item changed in that last case, and telling everybody on it that
        somebody tidied a channel is the ping this whole path exists to stop sending.

        `notify` is which of the people the block names may actually be notified, which is a
        separate question from whether they are named: somebody who ran `/mentions off` is still
        in the block, as a mention, and is left off this list.
        """
        ...


class ItemSyncService:
    """The one path a GitHub object takes into Discord.

    Pull requests and issues share this, and so do the webhook pipeline and the manual
    commands. What differs between object types lives in the policy, which is the only way two
    kinds of item can stay consistent without two copies of this.

    It holds the item to one writer and puts the steps in order. The recorder reads and writes
    the row, renders the block, and says whether the thread belongs shut. This then speaks to
    Discord, and settles the lock and the archive. The lock is checked once more against the row
    before it is taken, because a newer sync may have been through while the calls before it were
    being made.
    """

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        threads: ShutsAndKnowsServers,
        policy: SyncPolicy,
        binding: ThreadBinding,
        recorder: RecordsItems,
        notifier: Notifier | None = None,
        *,
        archives: ArchivesThreads | None = None,
        lock_wait: float = LOCK_WAIT_SECONDS,
    ) -> None:
        self._sessionmaker = sessionmaker
        # How long a sync waits for another writer of the item. Only the stack redraws shorten
        # it: a redraw is never urgent, and its time is a slice of somebody else's delivery.
        self._one_item = ItemLock(sessionmaker, wait_for=lock_wait)
        self._threads = threads
        self._binding = binding
        self._policy = policy
        self._notifier = notifier
        # The database half: where a snapshot goes, the row brought in line with it, and the
        # block rendered from the two.
        self._recorder = recorder
        # Issue #185. Whether a thread Discord archived for going quiet is put back that way once
        # this has written to it - which needs waking it first, since Discord takes no edit into
        # an archived thread. None, and nothing is asked, for every caller but `/refresh`: a
        # delivery or a command in a thread is activity, and leaving its thread awake is right.
        # A refresh is a sweep over every open item, and waking all of them would fill the
        # channel's thread list with threads nobody has touched in a week.
        self._archives = archives

    async def sync(
        self,
        snapshot: TrackedSnapshot,
        *,
        settles_the_lock: bool = True,
        arrived: int | None = None,
        read_after: int | None = None,
    ) -> SyncResult:
        """Bring Discord in line with a snapshot.

        What it answers, raises and steps over is written on `SyncsItems.sync`.
        """
        if snapshot.object_type is not self._policy.object_type:
            # Wiring, not input: a policy paired with the wrong kind of snapshot would file the
            # item under the wrong type and read fields the snapshot may not have. Nothing can
            # make that succeed, so it fails once and loudly rather than sixteen times. There are
            # three object types (pull requests, issues and board tickets), each with its own
            # policy, so pairing the wrong two is easy to do. The recorder files the item with its
            # own copy of the policy, and `build_item_sync` hands both the same one, so asking
            # this one is asking both.
            raise WrongPolicyError(
                f"{type(self._policy).__name__} was handed a {snapshot.object_type.value} "
                f"snapshot for {snapshot.repository.full_name}#{snapshot.number}"
            )

        async with self._one_item.held(snapshot.github_object_id):
            return await self._mirror(snapshot, settles_the_lock, arrived, read_after)

    async def _mirror(
        self,
        snapshot: TrackedSnapshot,
        settles_the_lock: bool,
        arrived: int | None,
        read_after: int | None,
    ) -> SyncResult:
        """One sync of one item, with that item held to this one."""
        recorded = await self._recorder.record(snapshot, arrived, read_after)
        # The database step either hands over work to do or answers on its own.
        if recorded is None:
            return SyncResult(outcome=SyncOutcome.NOT_TRACKED)
        if isinstance(recorded, Stale):
            await self._recorder.reopen_new_requests(recorded.tracked_item_id, snapshot)
            await self._settle_a_lock_still_owed(recorded.tracked_item_id, recorded.thread_id)
            return SyncResult(
                outcome=SyncOutcome.STALE,
                tracked_item_id=recorded.tracked_item_id,
                thread_id=recorded.thread_id,
                guild_id=recorded.guild_id,
                message_id=recorded.message_id,
                tracking=recorded.tracking,
            )
        state = recorded

        try:
            shown = await self._show_it(state, snapshot, settles_the_lock)
        except PermanentError:
            # A refusal that looks like a permission, from a bot that may simply not be in the
            # server any more. discord.py empties the guild from its cache the moment it is
            # removed, and Discord answers for a channel it can no longer see with the same
            # refusal it gives for one it is not allowed to touch.
            #
            # Told apart because the two want opposite things. A missing permission is permanent
            # and is dropped on the first attempt, which is right: nobody grants a permission by
            # waiting. Being out of a server is minutes long, an admin removing the bot and
            # putting it back or re-authorising the integration, and the sixteen attempts over
            # two hours exist for exactly that. Dropped as permanent, every delivery in the
            # window was lost, and the row had already been committed, so the item was left
            # saying one thing while its thread said another with nothing coming to correct it.
            if await self._threads.is_in(state.guild_id):
                raise
            raise DiscordGatewayError(
                f"this bot is not in server {state.guild_id} at the moment, so nothing about "
                f"{snapshot.repository.full_name}#{snapshot.number} could be written"
            ) from None
        if state.stack_revision is not None:
            await self._recorder.stack_shown(state.tracked_item_id, state.stack_revision)
        return shown

    async def _show_it(
        self, state: SyncState, snapshot: TrackedSnapshot, settles_the_lock: bool
    ) -> SyncResult:
        """Everything this sync says to Discord, which is everything that can be refused.

        Its own method so the refusal above has something to wrap. Almost nothing here is
        decided again: the row was read and written by the step before it. The exception is the
        lock, which is the last thing said to Discord and therefore the one decision that can
        have been overtaken while the calls above it were being made, so it looks at the row
        once more before it commits to shutting anything.

        Issue #185. A sync built to put a quiet thread back asks first whether it is archived,
        before anything can wake it - the unlock step does for any open item, and the write for
        every other one - and archives it again on the way out whether or not the rest went
        through. A write Discord refused has still woken the thread, and the next sync would find
        it awake and leave it that way.
        """
        archived_before = await self._archived_before(state)
        woken = _Woken()
        try:
            return await self._say_it(state, snapshot, settles_the_lock, woken)
        finally:
            # Last, after the lock, so nothing above wakes it again. Not a thread this write opened,
            # first or as a replacement: a new thread starts awake and was never quiet. Nor one the
            # unlock step handed back because the item is open again, which is news, and which a
            # delivery saying so would leave awake too.
            if archived_before and not woken.created and not woken.given_back:
                assert state.thread_id is not None, "only a thread that exists is asked about"
                await self._archive_again(state.tracked_item_id, state.thread_id)

    async def _say_it(
        self,
        state: SyncState,
        snapshot: TrackedSnapshot,
        settles_the_lock: bool,
        woken: _Woken,
    ) -> SyncResult:
        """The calls themselves, in order, noting what `_show_it` needs to put a thread back."""
        # Discord is called after the row's transaction has committed. Holding the row across a
        # network call would let a slow gateway block every other writer of it, and a rollback
        # would throw away work Discord had already done. The item lock's transaction is still
        # open here, but it holds an advisory key and no row, and it has written nothing.
        wants_shut = state.wants_shut

        # Unlocking comes first and locking last, so that everything in between happens on an
        # open thread. Not because the bot cannot write to a locked one, which it can and which
        # `test_a_locked_thread_still_accepts_metadata_updates` pins: because a reader arriving
        # mid-sync should never find a thread locked against a state it has not been given yet.
        # `settles_the_lock` gates this as well as `shut_by_the_row` at the end, and the two are
        # the same promise read in both directions. The shut a closed payload asks for is not
        # gated, for the reason `SyncsItems.sync` gives. A caller that says it will take the lock
        # itself owns both of those: `/status Done` and the commands beside it decide
        # the status the lock follows from and report a refusal to the person who ran them.
        # Reaching in here to give a thread back would take that refusal away from them, and
        # worse, it fails the command outright, because a transient refusal is not caught below.
        # Nothing noticed until `PullRequestPolicy.shut` started answering False for an open one
        # off DONE; before that this branch was reached only by an issue, and a command may not
        # put an open issue anywhere.
        if settles_the_lock and wants_shut is False and state.thread_id is not None:
            # A thread that has been deleted is rebuilt by the write below, and a new thread is
            # never locked. Letting this raise instead would stop the rebuild ever running: an
            # open issue always unlocks, so a deleted thread would end its mirror for good.
            #
            # A permission nobody has granted is stepped over for a harder reason. This is the
            # first Discord call a delivery makes, so raising here loses everything after it:
            # the block is never rewritten, and because the refusal is permanent the worker drops
            # the delivery on its first attempt. A server that has never granted Manage Threads
            # would have every reopened issue stop mirroring entirely, rather than mirror with a
            # thread that stays shut. Locking has the same bargain and can afford it more easily,
            # being last.
            try:
                await self._threads.set_shut(thread_id=state.thread_id, shut=False)
            except ThreadNotFoundError:
                pass
            except PermanentError as refusal:
                logger.warning(
                    "could not give back the thread for tracked item %s, so it stays shut: %s",
                    state.tracked_item_id,
                    refusal,
                )
            else:
                # Noted before the row is told, because Discord has the thread back already. A row
                # write that fails would otherwise have the way out archive it again.
                woken.given_back = state.thread_locked is True
                await self._note_the_lock(state.tracked_item_id, state.thread_id, locked=False)

        written = await self._binding.write(
            state.target,
            name=state.thread_name,
            panel=state.metadata,
            replacement=state.quiet_metadata,
            notify=state.notify,
        )
        woken.created = written.created
        handle = written.handle

        if written.created:
            # Only a posted block. An edit is invisible from the channel, so a block rewritten by
            # a command has shown its reader nothing, and recording it would silence the line
            # that command's own webhook produces.
            await self._note_the_block(state.tracked_item_id, handle.thread_id, state.labels)

        notified: tuple[str, ...] = ()
        if self._notifier is not None:
            notified = await self._notifier.notify(
                tracked_item_id=state.tracked_item_id,
                thread_id=handle.thread_id,
                guild_id=state.guild_id,
                # A block reaches the people it names when it is POSTED as a new message, which
                # is a thread being opened for the first time. An edit notifies nobody, and a
                # thread opened to replace one carries the plain block on purpose.
                the_block_pinged=written.created and state.thread_id is None,
                # Issue #163. A thread that turned these off has them spent rather than said.
                the_thread_wants_them=state.tracking.wants(TrackedEvent.PEOPLE),
            )

        # Two reasons to shut it, kept apart because they are answered by different things.
        #
        # The payload asked for it, and the guard is about a payload that may have been
        # superseded while this sync was in Discord. A lock decided from the row has nothing to
        # be superseded by: the row is what a newer sync would have written, and it was read
        # after that sync committed or not at all.
        asked_for = wants_shut is True and (
            state.shut_from_the_row or await self._still_current(state.tracked_item_id, snapshot)
        )

        # Or a thread has just been opened, and one this bot opens belongs in the state the item
        # is in. For an open pull request the payload cannot say what that is: its lock is taken
        # by `/status Done` alone and lives in the row. So a pull request finished that way whose
        # thread somebody deleted came back with a replacement anybody could post in, above a
        # block reading DONE, and nothing here ever shut one, because `PullRequestPolicy.shut`
        # answers None for an open one at DONE and both calls that could have are skipped on
        # that. Running `/status Done` again does restore it, and nothing tells anybody to.
        #
        # The policy is asked rather than read off `shut` answering None, which a ticket does
        # too and for the opposite reason. A card in the Done column is DONE on the row because
        # the board says so and nobody shut its thread; shutting a replacement would invent a
        # lock the original never had, and nothing would ever take it off again, which is the
        # thread nobody can answer in that `TicketPolicy.shut` refuses to make.
        #
        # Decided from what the row remembers rather than from whether this attempt was the one
        # that opened the thread. That was true for exactly one delivery attempt, and three
        # ordinary things can fail after the thread is claimed onto the row and before the lock
        # lands: the lock refused, the reviewer ping refused, a thread that opens but cannot be
        # written to. Any of them and the retry found the thread already there, asked for
        # nothing, and recorded the delivery handled, which left the replacement open for good.
        #
        # An ordinary delivery for an open pull request at DONE still costs no Discord call,
        # because the row says the thread is already shut. That is what answering None was
        # protecting.
        #
        # `written.created` as well as the row, because the row was read before the write and a
        # thread opened since is not the thread it was describing. `claim_thread` clears the
        # answer when the pointer moves, so the row catches up a moment later; this is the same
        # fact, a moment earlier.
        shut_by_the_row = (
            settles_the_lock
            and self._policy.lock_lives_in_the_row
            and state.shut_when_opened
            and (written.created or state.thread_locked is not True)
        )

        # Carried back rather than logged and forgotten, because the closing header is written
        # after this and is the only place anybody will see it. A thread that could not be shut
        # says so there; the row still says it is open, so the next delivery tries again.
        shut_refused = False
        if asked_for or shut_by_the_row:
            shut_refused = await self._shut(
                state.tracked_item_id, handle.thread_id, guild_id=state.guild_id
            )

        return SyncResult(
            outcome=SyncOutcome.SYNCED,
            tracked_item_id=state.tracked_item_id,
            thread_id=handle.thread_id,
            guild_id=state.guild_id,
            message_id=handle.message_id,
            created=written.created,
            notified=notified,
            shut_refused=shut_refused,
            displaced=written.displaced,
            tracking=state.tracking,
        )

    async def _archived_before(self, state: SyncState) -> bool:
        """Whether the thread was archived before this sync touched it. Issue #185.

        Asks nothing of a sync not built to put it back, nor about a thread that does not exist
        yet. A refusal or an outage raises like any other Discord call here: the write that
        follows would meet the same one.
        """
        if self._archives is None or state.thread_id is None:
            return False
        return await self._archives.is_archived(thread_id=state.thread_id)

    async def _archive_again(self, tracked_item_id: int, thread_id: int) -> None:
        """Put a quiet thread back the way Discord had it, once the block is in. Issue #185.

        Never fails the sync. The block has landed by now, and a thread left awake is one Discord
        archives again after another quiet week, so a refusal costs a thread in the channel list
        and nothing worse. Logged, so somebody can see why it is still there.
        """
        assert self._archives is not None, "only a sync built to archive asks to"
        try:
            await self._archives.archive(thread_id=thread_id)
        except DiscordGatewayError as refusal:
            logger.warning(
                "could not archive the thread for tracked item %s again after writing to it, so "
                "it is left awake: %s",
                tracked_item_id,
                refusal,
            )

    async def _settle_a_lock_still_owed(self, tracked_item_id: int, thread_id: int | None) -> None:
        """Shut a thread the item is owed, even where the delivery itself is out of date.

        A superseded delivery is turned away because a newer one has already done the work, and
        that is right about everything the payload says. It is wrong about the lock exactly once:
        the rebuild path runs only for an item with no thread, and attaching the thread is
        committed before the Discord work that follows, so the attempt that rebuilds a deleted
        thread also arms the guard against its own retry. One 503 on the lock after that and
        every retry is turned away, reported as handled, and the lock is dropped. A closed issue
        sends no further event, so nothing else was ever coming for it.

        Only the lock. Letting the delivery through instead reaches the write, and the write
        rewrites the live thread's block from a payload that is out of date: the reviewers, the
        assignees, the tags and every mention revert, and for a finished item nothing comes along
        afterwards to put them back. Being late about a lock is worth fixing; being late about
        everything else is what the guard is for.

        The row is read again rather than carried down, because the answer wanted here is the
        row's and not the payload's, and this runs after the transaction that read it has closed.
        """
        async with self._sessionmaker() as session:
            found = await TrackedItemStore(session).get_with_its_server(tracked_item_id)
        # The thread cannot be missing here, because both answers of STALE require the item to
        # have one, but it is checked with the rest rather than trusted: the cost of being wrong
        # about that is a Discord call made against nothing.
        if found is None or thread_id is None or found[0].discord_thread_locked is True:
            return
        item, guild_id = found
        if not self._policy.shut_for_state(status=item.status, github_state=item.github_state):
            return
        await self._shut(tracked_item_id, thread_id, guild_id=guild_id)

    async def _shut(self, tracked_item_id: int, thread_id: int, *, guild_id: int) -> bool:
        """Close the thread, and write down that it is closed. True if a permission refused it.

        Writing it down is what makes a second attempt possible. The lock used to be asked for
        only on the delivery attempt that opened the thread, and that fact lives for one attempt:
        anything failing after the thread was claimed onto the row and before the lock landed
        left the retry finding a thread already there, asking for nothing, and recording the
        delivery handled. A finished pull request kept a thread anybody could post in above a
        block reading DONE, and nothing revisited it.

        A permission this bot has never been granted is a different answer from a bad moment.
        Failing the delivery over one would drop it on the first attempt, and every later event
        for the item would drop the same way, for a thread nobody can shut until somebody grants
        the permission. It is said and stepped over instead, with the row left saying the thread
        is not shut, so granting it later is enough on its own. A bad moment still fails the
        delivery, because that is what gets it another go.

        A payload that asked used to fail on either, on the grounds that dropping it silently
        would leave a closed issue looking open with nothing recorded anywhere. Right about the
        silence and wrong about the answer: the drop took the metadata write and the closing
        header down with it, so the thread said nothing at all rather than saying the wrong
        thing. The refusal is carried back instead, and the header says the item closed and the
        thread could not. Extending the old rule was not an option either way, because closing a
        pull request now asks, and a server without the permission would have lost every one.
        """
        try:
            await self._threads.set_shut(thread_id=thread_id, shut=True)
        except PermanentError as refusal:
            # Stepping over a refusal is right for a permission nobody has granted and wrong for
            # a server this bot is no longer in, and Discord answers both the same way. The
            # difference matters more here than anywhere: a delivery that reaches this step is
            # reported handled either way, and both callers of this reach it for an item that is
            # finished, which sends no further event. Stepped over while out of the server, the
            # thread stays open above a block reading DONE and nothing is ever coming back for
            # it. The refusal that is really an absence fails the delivery instead, which is
            # what gets it another go once the bot is back.
            if not await self._threads.is_in(guild_id):
                raise DiscordGatewayError(
                    f"this bot is not in server {guild_id} at the moment, so the thread for "
                    f"tracked item {tracked_item_id} could not be shut"
                ) from None
            logger.warning(
                "could not shut the thread for tracked item %s: %s", tracked_item_id, refusal
            )
            return True
        await self._note_the_lock(tracked_item_id, thread_id, locked=True)
        return False

    async def _note_the_block(
        self, tracked_item_id: int, thread_id: int, shown: tuple[str, ...]
    ) -> None:
        """Its own transaction, because the Discord call it records happens outside one."""
        async with self._sessionmaker() as session, session.begin():
            await ThreadPointerStore(session).note_shown_labels(
                tracked_item_id, thread_id=thread_id, shown=shown
            )

    async def _note_the_lock(self, tracked_item_id: int, thread_id: int, *, locked: bool) -> None:
        """Its own transaction, because the Discord call it records happens outside one."""
        async with self._sessionmaker() as session, session.begin():
            await ThreadPointerStore(session).note_the_lock(
                tracked_item_id, thread_id=thread_id, locked=locked
            )

    async def _still_current(self, tracked_item_id: int, snapshot: TrackedSnapshot) -> bool:
        """Whether a newer sync has been through this item since this one read it.

        Only the database half of a sync is ordered. The Discord half happens outside any
        transaction, so `/pr` running beside the worker can interleave with it, and locking is
        the step where that shows: it is last, and it is decided from a snapshot that may
        already have been superseded. Left alone, a reopened issue can end up in a thread
        nobody can post in, and unlike a stale metadata block that does not right itself.

        Strictly newer, because this sync has already written its own timestamp.
        """
        async with self._sessionmaker() as session:
            item = await TrackedItemStore(session).get_by_id(tracked_item_id)
            stored = item.github_updated_at if item is not None else None

        if not is_superseded(snapshot.updated_at, stored):
            return True

        logger.info(
            "not locking tracked item %s: a newer sync has been through since", tracked_item_id
        )
        return False


def build_item_sync(
    sessionmaker: async_sessionmaker[AsyncSession],
    threads: OpensAndShutsThreads,
    policy: SyncPolicy,
    notifier: Notifier | None = None,
    *,
    relocates: bool = False,
    mentions: bool = True,
    notifies: bool = True,
    rearchives: bool = False,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    lock_wait: float = LOCK_WAIT_SECONDS,
) -> ItemSyncService:
    """Assemble a sync service and the thread binding it drives.

    The service locks threads and nothing else, so its constructor asks for nothing else. The
    binding is what opens and rewrites them, and it needs a wider handle. The recorder is the
    database half, and `mentions`, `notifies` and `now` are its switches; what each means is
    written where it keeps them. Composing the three is this function's whole job.

    `relocates` off means a thread in the wrong channel is written to where it is, which is what
    every delivery wants. Only the wiring behind `/set_channel` turns it on.

    `rearchives` on puts a thread Discord archived for going quiet back that way after writing to
    it, at the price of asking about it first. Only the wiring behind `/refresh` turns it on, issue
    #185, and the stack redraws', issue #289: everything else that writes is activity, and should
    leave the thread awake.

    `now` is the clock an item's age is read against, issue #259, and only a test passes one: it
    holds the clock still so an item stands exactly either side of `DESCRIBED_RINGS_FOR`, in
    `notifications`.

    `lock_wait` is how long a sync waits for another writer of the item. Only the stack redraws
    shorten it, issue #289.
    """
    return ItemSyncService(
        sessionmaker,
        threads,
        policy,
        ItemThreads(sessionmaker, threads, relocates=relocates),
        ItemRecorder(sessionmaker, policy, mentions=mentions, notifies=notifies, now=now),
        notifier,
        archives=threads if rearchives else None,
        lock_wait=lock_wait,
    )


def build_item_handler(
    service: SyncsItems,
    parse: SnapshotParser,
    *,
    announce: AnnouncesInThread | None = None,
) -> EventHandler:
    """Adapt a webhook event to the sync service.

    Only the parser differs between object types, so both kinds of event share this rather
    than each having its own near-identical handler module.

    `announce` is optional and off by default, the same shape as the note handler's `then`: a
    caller that only wants an item mirrored should not have to know anything is announced, and
    every test that builds this without one gets the behaviour it was written against.

    One announcer, and this module knows nothing about what it says. Each reads the delivery and
    decides for itself, so composing several is the wiring's business, the way the two notifiers
    are already composed there. What used to be in this function was the label parse and its
    null check, and both went with it.
    """

    async def handle(
        action: str, payload: JsonObject, arrived: int | None = None
    ) -> WebhookOutcome:
        started = asyncio.get_running_loop().time()
        snapshot = parse(action, payload)
        if snapshot is None:
            return WebhookOutcome.IGNORED
        result = await service.sync(snapshot, arrived=arrived)

        # After the sync, and only after it, because a line belongs under a block that says what
        # the item is now.
        #
        # `thread_id` rather than `result.synced`, because a delivery that is turned away as
        # superseded still has a thread to say something in, and a retry of a delivery whose
        # line was never posted is exactly that case. An announcer that wants a narrower answer
        # than that asks its own question.
        #
        # `tracked_item_id` and `guild_id` are in the same test to narrow them rather than because
        # it happens: the three are written together everywhere a thread is recorded, and nothing
        # has one without the others.
        if (
            announce is not None
            and arrived is not None
            and result.thread_id is not None
            and result.tracked_item_id is not None
            and result.guild_id is not None
        ):
            await announce.say(
                Arrival(
                    action=action,
                    snapshot=snapshot,
                    payload=payload,
                    tracked_item_id=result.tracked_item_id,
                    thread_id=result.thread_id,
                    guild_id=result.guild_id,
                    arrived=arrived,
                    shut_refused=result.shut_refused,
                    tracking=result.tracking,
                    started=started,
                )
            )

        return WebhookOutcome.PROCESSED if result.synced else WebhookOutcome.IGNORED

    return handle


@dataclass(slots=True)
class _Woken:
    """What one sync did to its thread that decides whether it may be archived again. Issue #185.

    Filled in as the calls go, rather than returned, because the answer is wanted on the way out
    of a sync that raised as much as one that did not.
    """

    # The write opened a thread, first or as a replacement, which starts awake.
    created: bool = False
    # The unlock step handed back a thread this bot had shut, for an item that is open again.
    given_back: bool = False
