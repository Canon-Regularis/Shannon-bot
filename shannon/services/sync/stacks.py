"""Following a pull request's merge stack, and telling each layer what changed. Issue #289.

GitHub sends `stacked` when a pull request joins a stack and nothing at all when one leaves or
moves, so no single delivery says what happened to a stack. Every lifecycle delivery of a stacked
pull request reads the stack whole from GitHub instead and sets it against what was written down
last time: whatever order the deliveries come in, and however many there are, each one compares
GitHub's current answer with the rows.

Pull requests stacked by hand, each on the branch of the one below, have no stack on GitHub to
read. Every lifecycle delivery of any pull request works those chains out from the rows instead,
after the stacks. GitHub is asked one thing for them, where the rows cannot say it: whether a layer
has merged that the one above it is no longer on (#347). The two never mix: a row GitHub has in a
stack is in no chain, and nothing about a GitHub stack is decided from the rows. And two things need
neither: a pull request given another base says so, and one whose branch another was merged into
hears it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, Collection, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Protocol

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shannon.db.locks import hold_stack
from shannon.db.stores.pull_request_stacks import PullRequestStackStore
from shannon.discord_bot.errors import DiscordGatewayError, ThreadNotFoundError
from shannon.discord_bot.panels import Panel
from shannon.domain.chains import chain_plan, in_doubt
from shannon.domain.errors import PermanentError, ShannonError
from shannon.domain.models import PullRequestSnapshot, RepositorySnapshot
from shannon.domain.stacks import (
    STACK_ACTIONS,
    Delivered,
    Line,
    StackLayer,
    StackNote,
    StackPlan,
    StackSnapshot,
    Write,
    line_key,
    own_plan,
    plan,
)
from shannon.domain.state_changes import merged_into
from shannon.domain.tracking import TrackedEvent
from shannon.github import mapping
from shannon.github.client import ReadsStacks
from shannon.github.errors import GitHubError, GitHubRateLimitError, GitHubUnavailableError
from shannon.github.transport import reads_cut_off_after
from shannon.services.sync.announcements import Arrival, ClaimedLine
from shannon.services.sync.one_at_a_time import item_waits_end_by
from shannon.services.sync.staleness import is_superseded

logger = logging.getLogger(__name__)

# How long a reconcile waits in all for other reconciles of its stacks, however many stacks and
# rounds that takes, for the reason `ItemLock` gives for its own wait: bounded in the database,
# not by cancelling. It follows the sync's own item wait inside one delivery's budget, which
# test_the_item_wait_fits_the_delivery_budget.py adds up.
STACK_WAIT_SECONDS = 10.0

# Blocks redrawn per delivery at most. Each is a read from GitHub and an edit in Discord, one
# after another, inside one delivery's budget. The rest stay owed and the repository's next
# lifecycle delivery of a pull request pays them.
MOST_REDRAWS = 5

# How long a redraw waits for an item somebody else is writing to. Short, because a redraw is
# never urgent: an item that busy is being written by a sync that renders its block anyway, and a
# block not redrawn stays owed. container.py builds the redraw's syncs with it.
REDRAW_ITEM_WAIT_SECONDS = 2.0

# How long the HTTP calls of a redraw's read from GitHub may take together: a token minted and
# the pull request read. container.py cuts them off there (`reads_cut_off_after`), a wait behind
# another token mint included, never a query or write in Postgres on the way, so no cancel lands
# in a query. A redraw reads, then waits for its item, so one starts only with room for both; its
# wait ends by the redraws' time limit (`item_waits_end_by`). What follows (the row written, the
# edit in Discord) is left to `DEADLINE_MARGIN_SECONDS`.
REDRAW_FETCH_SECONDS = 5.0
REDRAW_ROOM_SECONDS = REDRAW_FETCH_SECONDS + REDRAW_ITEM_WAIT_SECONDS

# How long one delivery may spend in all asking GitHub whether layers of the chains have merged
# (#347), cut off the way a redraw's read is. It asks about one pull request, or a few where several
# merges are still on their way, one after another.
CHAIN_READ_SECONDS = 10.0

# How long before a delivery's deadline every wait in Postgres has to be over. The handler's
# clock starts a moment after the worker's, and a write still runs after a wait.
DEADLINE_MARGIN_SECONDS = 2.0

# The share of one delivery's budget its redraws may take. container.py wires it, and the redraws
# also stop where the delivery's own budget ends, whichever comes first.
REDRAW_SHARE = 0.25

# How many times a reconcile takes its locks again because a row it read turned out to sit in a
# stack it had not locked. The last round plans only the rows its locks cover and leaves the rest
# to their own stacks' deliveries.
MOST_LOCK_ROUNDS = 3

# The one key a repository's chains are worked out under. One for all of them: which rows are in
# which chain is what is being worked out, so there is nothing narrower to hold.
_CHAINS = "chains"

# Postgres' own code for a wait the session asked to be cut short.
_LOCK_NOT_AVAILABLE = "55P03"


class StackBusyError(ShannonError):
    """Another reconcile held this stack for longer than the wait allows, or wrote one of its rows
    between this one's read and its write.

    Not permanent: the other one is about to finish, and the worker's next attempt reads again.
    """


@dataclass(slots=True)
class StackWait:
    """What is left of one reconcile's wait for its stacks, in seconds, and the time on the event
    loop's clock by which any wait has to be over, where the delivery has a deadline."""

    left: float
    until: float | None = None


class StackLock:
    """One reconcile at a time per stack, from the first read to the last write."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        *,
        wait_for: float = STACK_WAIT_SECONDS,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._wait_for = wait_for

    def wait(self, *, until: float | None = None) -> StackWait:
        """The waiting one reconcile may do, however many times it takes locks, and never past
        `until`."""
        return StackWait(self._wait_for, until)

    @asynccontextmanager
    async def held(
        self, *, repository_id: int, keys: Iterable[str], wait: StackWait | None = None
    ) -> AsyncGenerator[None]:
        """Hold every one of these stacks until the block ends, or raise `StackBusyError`.

        Taken in sorted order, so two reconciles that each need the same two stacks queue for the
        first rather than each holding one. Every wait comes out of the one `wait`, so two keys or
        a second round never wait twice as long. Only time spent waiting for a lock is taken from
        it: a slow read from GitHub in one round must not leave the next none. A connection is
        held for the length of the block, Discord calls and the read from GitHub included, for
        the reason `ItemLock` gives: two reconciles of one stack interleaved could each say what
        their own answer showed.

        The connection is taken from the pool before any wait is worked out: that can take up to
        the pool's own timeout, and a lock wait worked out before it would run that much past the
        deadline it was fitted to.
        """
        wait = self.wait() if wait is None else wait
        loop = asyncio.get_running_loop()
        async with self._sessionmaker() as session:
            await session.connection()
            for key in sorted(set(keys)):
                left = wait.left if wait.until is None else min(wait.left, wait.until - loop.time())
                if left <= 0:
                    raise StackBusyError(f"No time was left to wait for stack {key}.")
                began = loop.time()
                try:
                    await hold_stack(
                        session, repository_id=repository_id, key=key, wait_seconds=left
                    )
                except DBAPIError as error:
                    if getattr(error.orig, "sqlstate", None) != _LOCK_NOT_AVAILABLE:
                        raise
                    logger.info(
                        "gave up waiting %.1fs for stack %s, which another reconcile still holds",
                        left,
                        key,
                    )
                    raise StackBusyError(
                        f"Stack {key} is being reconciled by something else."
                    ) from error
                finally:
                    wait.left -= loop.time() - began
            yield


class ReadsStacksAndLayers(ReadsStacks, Protocol):
    """The two reads this line makes: a stack GitHub keeps, and one layer of a chain it does not."""

    async def get_pull_request(self, owner: str, name: str, number: int) -> PullRequestSnapshot: ...


class RedrawsABlock(Protocol):
    """Reading one item from GitHub again and rewriting its block, ringing nobody.

    `ItemRegeneration`, the path `/regenerate` takes: its sync has no notifier and an empty
    allow-list, so redrawing a layer whose people have an unspent claim pings none of them.
    """

    async def regenerate(self, *, thread_id: int) -> object: ...


@dataclass(frozen=True, slots=True)
class _Widen:
    """A row read under the locks sits in a stack they do not cover: take these as well."""

    keys: frozenset[int]


class StackRenderer(Protocol):
    def __call__(self, line: Line) -> Panel: ...


class NoteRenderer(Protocol):
    def __call__(self, note: StackNote) -> Panel: ...


class BaseRenderer(Protocol):
    def __call__(self, *, now: str, was: str) -> Panel: ...


class MergeRenderer(Protocol):
    def __call__(self, number: int, thread_id: int | None) -> Panel: ...


class StackLine:
    """Follows a pull request's stack or chain: says what changed, and writes it down."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        line: ClaimedLine,
        github: ReadsStacksAndLayers,
        *,
        lock: StackLock,
        redraw: RedrawsABlock,
        render: StackRenderer,
        render_note: NoteRenderer,
        render_base: BaseRenderer,
        render_merge: MergeRenderer,
        redraw_within: timedelta,
        delivery_within: timedelta,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._line = line
        self._github = github
        self._lock = lock
        self._redraw = redraw
        self._render = render
        self._render_note = render_note
        self._render_base = render_base
        self._render_merge = render_merge
        self._redraw_within = redraw_within
        self._delivery_within = delivery_within

    async def say(self, arrival: Arrival) -> None:
        snapshot = arrival.snapshot
        if not isinstance(snapshot, PullRequestSnapshot) or arrival.action not in STACK_ACTIONS:
            return

        async with self._sessionmaker() as session:
            me = await PullRequestStackStore(session).get(arrival.tracked_item_id)
        if me is None:
            return

        # Before any lock and any read from GitHub: neither needs one, so a busy stack or an
        # outage never decides whether they are said.
        await self._say_new_base(arrival, snapshot, me)
        await self._tell_parent(arrival, snapshot, me)

        # Never waiting into the delivery's deadline: the sync and the lines before this one may
        # have used most of it, and the worker cancelling a wait in Postgres is what bounding it
        # there is for. With no time left the delivery goes back, to start afresh. One wait for
        # the stacks and the chains together, which is what the delivery's budget has room for.
        wait = self._lock.wait(until=self._deadline(arrival))
        written = await self._follow_stacks(arrival, snapshot, me, wait)
        # With the stacks' locks let go of, so no reconcile ever holds both kinds.
        written |= await self._follow_chains(arrival, snapshot, me, wait)

        await self._redraw_owed(
            me.repository_id,
            written,
            first=me.tracked_item_id,
            deadline=self._deadline(arrival),
        )

    async def _say_new_base(
        self, arrival: Arrival, snapshot: PullRequestSnapshot, me: StackLayer
    ) -> None:
        """Say which branch the pull request targets now, on the delivery that changed it.

        Whether somebody moved it or GitHub did, once the branch it was on had merged. Only while
        the row still has that base: a newer delivery that moved it again says its own.
        """
        was = mapping.base_was(arrival.payload) if arrival.action == "edited" else None
        now = snapshot.base_ref
        if was is None or not now or was == now or me.base_ref != now:
            return
        await self._tell(
            arrival,
            me,
            key=f"base:{arrival.arrived}",
            panel=lambda: self._render_base(now=now, was=was),
        )

    async def _tell_parent(
        self, arrival: Arrival, snapshot: PullRequestSnapshot, me: StackLayer
    ) -> None:
        """Tell the open pull request whose branch this one was merged into.

        The merge is in its branch from now on, and GitHub says that in neither thread. Keyed on
        the merged pull request, since one merges once.
        """
        if arrival.action != "closed":
            return
        into = merged_into(snapshot, native=me.place is not None and me.place.native)
        if not into:
            return
        async with self._sessionmaker() as session:
            parent = await PullRequestStackStore(session).open_owner(
                repository_id=me.repository_id, branch=into, besides=me.tracked_item_id
            )
        if parent is None:
            return
        await self._tell(
            arrival,
            parent,
            key=f"merged-in:{me.number}",
            panel=lambda: self._render_merge(me.number, me.thread_id),
        )

    async def _follow_stacks(
        self,
        arrival: Arrival,
        snapshot: PullRequestSnapshot,
        me: StackLayer,
        wait: StackWait,
    ) -> set[int]:
        """Read every GitHub stack this pull request is or was in, and carry out what changed."""
        stored = me.place.number if me.place is not None and me.place.native else None

        # Chosen from a row read before any lock, so whatever is read again under the locks is
        # checked against them: a row found in a stack they do not cover widens them and starts
        # over, so no other reconcile can be writing the same row at the same time. That holds
        # for no stack at all too: an older delivery of its own may be placing it right now, and
        # this one only sees that under its own key.
        keys = frozenset(k for k in (stored, snapshot.stack and snapshot.stack.number) if k)
        rounds = 0
        # Ends at the last round at the latest: that one plans what its locks cover and widens
        # nothing.
        while True:
            rounds += 1
            last = rounds >= MOST_LOCK_ROUNDS
            async with self._lock.held(
                repository_id=me.repository_id,
                # Its own key as well: only its own deliveries place it in a stack or move it to
                # another, and two of them at once could each say so before one write loses.
                keys=[f"p{snapshot.number}", *(f"n{k}" for k in keys)],
                wait=wait,
            ):
                truths = await self._read(snapshot, sorted(keys))
                if truths is None:
                    done = await self._fall_back(arrival, snapshot, keys, last=last)
                else:
                    done = await self._reconcile(arrival, snapshot, keys, truths, last=last)
                if isinstance(done, _Widen):
                    keys |= done.keys
                    continue
                return done

    async def _follow_chains(
        self,
        arrival: Arrival,
        snapshot: PullRequestSnapshot,
        me: StackLayer,
        wait: StackWait,
    ) -> set[int]:
        """Work out the repository's chains again from the rows, and carry out what changed.

        On every lifecycle delivery and always under the lock, with no look beforehand at whether
        there is anything to do. A pass already holding it may have read the rows before this
        delivery's sync committed; one that looked first would find that pass's answer not
        written yet, leave, and nobody would read this delivery's row again.

        Every chain, not only this pull request's: a link another delivery taught, or a
        `/refresh`, is written here too. Only this pull request's own is told anything. Without
        the default branch's name every pull request on it could read as stacked on one from it,
        so nothing is worked out.

        Where the rows leave a layer in doubt (`in_doubt`), GitHub is asked about it first, and the
        rows are read again after it: the lock is one for the whole repository, so it is let go of
        while GitHub answers. One answer can put the layer below in doubt too. Each is asked about
        once, so this ends.
        """
        default_branch = snapshot.repository.default_branch
        if default_branch is None:
            return set()
        until: float | None = None
        asked: dict[int, PullRequestSnapshot | None] = {}
        while True:
            async with self._lock.held(repository_id=me.repository_id, keys=[_CHAINS], wait=wait):
                async with self._sessionmaker() as session:
                    rows = await PullRequestStackStore(session).chain_rows(
                        repository_id=me.repository_id,
                        tracked_item_id=me.tracked_item_id,
                        default_branch=default_branch,
                    )
                stored = {row.number: _as_github_has_it(row, asked) for row in rows}
                doubted = [number for number in in_doubt(stored) if number not in asked]
                if not doubted:
                    found = chain_plan(
                        delivered=Delivered(
                            snapshot.number, arrival.action, arrived=arrival.arrived
                        ),
                        rows=stored,
                        default_branch=default_branch,
                    )
                    if found.empty:
                        return set()
                    return await self._carry_out(arrival, found, stored)
            if until is None:
                until = self._chain_reads_end_by(arrival)
            for number in doubted:
                asked[number] = await self._merged(snapshot.repository, number, until=until)

    def _chain_reads_end_by(self, arrival: Arrival) -> float:
        """When every read about the chains has to be over, on the loop's clock, from the first."""
        until = asyncio.get_running_loop().time() + CHAIN_READ_SECONDS
        deadline = self._deadline(arrival)
        return until if deadline is None else min(until, deadline)

    async def _merged(
        self, repository: RepositorySnapshot, number: int, *, until: float
    ) -> PullRequestSnapshot | None:
        """A pull request as GitHub has it, where it has merged, and None where it has not.

        Raises while GitHub is down, asks for a wait or takes past `until`, before any chain is
        written or told, so the delivery comes back. A guess either way can say something false:
        that a chain landed with a layer still open, or that everything below a layer has merged.
        One GitHub will not answer for is taken as its row has it, which no retry would change.
        """
        try:
            with reads_cut_off_after(until - asyncio.get_running_loop().time()):
                found = await self._github.get_pull_request(
                    repository.owner, repository.name, number
                )
        except GitHubError as error:
            if _github_is_out(error):
                raise
            logger.warning(
                "could not ask whether #%s on %s has merged, so its chain is worked out from what "
                "is stored: %s",
                number,
                repository.full_name,
                error,
            )
            return None
        return found if found.merged else None

    def _deadline(self, arrival: Arrival) -> float | None:
        """When every wait in Postgres has to be over for this delivery, on the loop's clock."""
        if arrival.started is None:
            return None
        return arrival.started + self._delivery_within.total_seconds() - DEADLINE_MARGIN_SECONDS

    async def _read(
        self, snapshot: PullRequestSnapshot, keys: Sequence[int]
    ) -> dict[int, StackSnapshot | None] | None:
        """GitHub's answer for every stack, or None where any could not be trusted.

        A 404 for the stack the payload itself names is not believed while the pull request is
        open: the payload was written moments ago and says the stack is there, so the read is what
        is wrong (a version GitHub does not answer under, a lag, the feature off). Once it has
        merged or closed, a stack that is gone is what a landing may well look like. Every other
        404 is a stack that is gone.
        """
        repository = snapshot.repository
        truths: dict[int, StackSnapshot | None] = {}
        for key in keys:
            try:
                truth = await self._github.get_stack(repository.owner, repository.name, key)
            except GitHubError as error:
                logger.warning(
                    "could not read stack %s on %s, so only what its delivery says is kept: %s",
                    key,
                    repository.full_name,
                    error,
                )
                return None
            if (
                truth is None
                and snapshot.state == "open"
                and snapshot.stack is not None
                and snapshot.stack.number == key
            ):
                logger.warning(
                    "GitHub has no stack %s on %s though #%s says it is in it; keeping what the "
                    "delivery says",
                    key,
                    repository.full_name,
                    snapshot.number,
                )
                return None
            truths[key] = truth
        return truths

    async def _reconcile(
        self,
        arrival: Arrival,
        snapshot: PullRequestSnapshot,
        keys: frozenset[int],
        truths: dict[int, StackSnapshot | None],
        *,
        last: bool,
    ) -> set[int] | _Widen:
        repository_id, numbers = None, {snapshot.number}
        for truth in truths.values():
            if truth is not None:
                numbers |= {layer.number for layer in truth.layers}
        async with self._sessionmaker() as session:
            store = PullRequestStackStore(session)
            me = await store.get(arrival.tracked_item_id)
            if me is None:
                # Its row went while the stack was read: nothing here to write or to say.
                return set()
            current = _current(arrival, me)
            repository_id = me.repository_id
            rows = [
                *await store.in_stacks(repository_id=repository_id, stacks=keys),
                *await store.by_numbers(repository_id=repository_id, numbers=numbers),
            ]
        outside = _outside(rows, keys)
        if outside and not last:
            return _Widen(outside)
        if outside:
            # Stacks out of date in a chain longer than the rounds allow. The rows in them are
            # left to their own stacks' deliveries rather than written without their locks.
            logger.info(
                "stacks %s are still out of reach after %s rounds; their layers wait for their "
                "own deliveries",
                sorted(outside),
                MOST_LOCK_ROUNDS,
            )
            rows = [row for row in rows if not _outside([row], keys)]
        stored = {row.number: row for row in rows}
        found = plan(
            delivered=Delivered(
                snapshot.number, arrival.action, snapshot.stack, arrival.arrived, current=current
            ),
            stored=stored,
            truths=truths,
        )
        return await self._carry_out(arrival, found, stored)

    async def _fall_back(
        self,
        arrival: Arrival,
        snapshot: PullRequestSnapshot,
        keys: frozenset[int],
        *,
        last: bool,
    ) -> set[int] | _Widen:
        """Keep what this pull request's own payload says.

        Its own place from the payload, and nothing about the others' places beyond leaving out of
        the blocks an open row the payload's place now holds. Only from a delivery no newer one
        that reads the stack has overtaken: an older one retried late would put back a place a
        newer reconcile has already corrected. A close is not said: only GitHub's list says which
        layers are above it.
        """
        async with self._sessionmaker() as session:
            store = PullRequestStackStore(session)
            me = await store.get(arrival.tracked_item_id)
            others = (
                await store.in_stacks(repository_id=me.repository_id, stacks=sorted(keys))
                if me is not None
                else []
            )
        if me is None:
            return set()
        outside = _outside([me], keys)
        if outside and not last:
            return _Widen(outside)
        if outside:
            return set()
        stored = {row.number: row for row in [*others, me]}
        if not _current(arrival, me):
            return set()
        return await self._carry_out(arrival, own_plan(me, snapshot.stack, stored.values()), stored)

    async def _carry_out(
        self, arrival: Arrival, found: StackPlan, stored: dict[int, StackLayer]
    ) -> set[int]:
        """Say every line and note, then write the places down.

        Said first and written after, so a post that fails leaves the row as it was and the retry
        plans again. Each line is keyed on the place revision it was planned from (raised only when
        that layer's own place in a GitHub stack is written, never by a redraw owed or a chain) and
        on what it says, so the retry finds the ones already said taken and says only the rest. The
        delivery is noted as worked through with the writes, so an older one retried later is not
        believed over it.
        """
        by_id = {row.tracked_item_id: row for row in stored.values()}
        for line in found.lines:
            layer = by_id[line.tracked_item_id]
            await self._tell(
                arrival,
                layer,
                key=line_key(line, layer.place_revision),
                panel=lambda line=line: self._render(line),
            )
        for note in found.notes:
            layer = by_id[note.tracked_item_id]
            await self._tell(
                arrival, layer, key=note.key, panel=lambda note=note: self._render_note(note)
            )

        snapshot = arrival.snapshot
        at = snapshot.updated_at
        names_stack = isinstance(snapshot, PullRequestSnapshot) and snapshot.stack is not None
        if not found.writes and at is None:
            return set()
        writes = {write.tracked_item_id: write for write in found.writes}
        rows = set(writes)
        if at is not None:
            rows.add(arrival.tracked_item_id)
        async with self._sessionmaker() as session, session.begin():
            store = PullRequestStackStore(session)
            # In id order, as every writer of more than one item row takes them, the delivered row
            # noted at its own turn rather than after the rest. Issue #307.
            for tracked_item_id in sorted(rows):
                if tracked_item_id == arrival.tracked_item_id and at is not None:
                    await store.heard(
                        tracked_item_id,
                        updated_at=at,
                        delivery_id=arrival.arrived,
                        names_stack=names_stack,
                    )
                write = writes.get(tracked_item_id)
                if write is None:
                    continue
                # Only over the revision this plan was read at. A row with no place yet is under
                # no stack's lock, only its own pull request's key; should anything else have
                # written it in between, that write wins, everything here is rolled back, and the
                # retry plans from what it wrote.
                # The thread is the one this plan read: one opened since is not seen yet, and the
                # next read makes the other blocks owe a redraw for it.
                expected = by_id[write.tracked_item_id].revision
                seen = by_id[write.tracked_item_id].thread_id
                if write.write is Write.REMEMBER:
                    assert write.place is not None
                    done = await store.remember(
                        write.tracked_item_id, write.place, expected, seen=seen
                    )
                elif write.write is Write.FORGET:
                    done = await store.forget(write.tracked_item_id, expected)
                elif write.write is Write.UNLIST:
                    done = await store.unlist(write.tracked_item_id, expected, seen=seen)
                else:
                    done = await store.touch(write.tracked_item_id, expected, seen=seen)
                if not done:
                    raise StackBusyError(
                        f"Tracked item {write.tracked_item_id} was written by another reconcile."
                    )
        return set(writes)

    async def _tell(self, arrival: Arrival, layer: StackLayer, *, key: str, panel: _Panel) -> None:
        """Say one thing in one layer's thread, if it asked to hear about stacks.

        A sibling whose thread was deleted, or which this bot may no longer post in, is somebody
        else's problem: waiting would not change it, so it is logged and the reconcile goes on,
        the other layers still told and everything still written down. Anything that may pass
        (Discord unreachable, the bot out of the server for the moment) fails the delivery
        wherever it happens, before anything is written, so the retry says it; what was already
        said is claimed and not said twice.
        """
        if layer.thread_id is None or layer.guild_id is None:
            return
        if not layer.tracking.wants(TrackedEvent.STACK):
            logger.info(
                "the thread of tracked item %s has stack off, so %s goes unsaid",
                layer.tracked_item_id,
                key,
            )
            return
        try:
            await self._line.say_once(
                tracked_item_id=layer.tracked_item_id,
                thread_id=layer.thread_id,
                guild_id=layer.guild_id,
                note_key=key,
                panel=panel(),
            )
        except (DiscordGatewayError, PermanentError) as error:
            lasting = isinstance(error, (PermanentError, ThreadNotFoundError))
            if layer.tracked_item_id == arrival.tracked_item_id or not lasting:
                raise
            logger.warning(
                "could not tell tracked item %s about its stack (%s), carrying on: %s",
                layer.tracked_item_id,
                key,
                error,
            )

    async def _redraw_owed(
        self,
        repository_id: int,
        written: Collection[int],
        *,
        first: int,
        deadline: float | None,
    ) -> None:
        """Redraw the blocks that show an older place than their rows hold.

        After the stack is let go of, since a redraw takes the item's own lock and a read from
        GitHub, and inside a time limit of its own: everything this delivery had to say is said
        and written by now, so running out of time must not fail it. The limit is checked before
        each redraw rather than by cancelling one, because a cancel landing while the redraw waits
        for the item's lock in Postgres is the hazard `ItemLock` exists to avoid. One starts only
        with `REDRAW_ROOM_SECONDS` left, its read from GitHub (cut off at `REDRAW_FETCH_SECONDS`)
        and its wait for the item, and that wait is over by the limit whatever went before it
        (`item_waits_end_by`), or not started. What follows the wait (the row written, the edit
        in Discord) is left to `DEADLINE_MARGIN_SECONDS`. The limit is
        the redraws' own share, and never past the delivery's deadline less
        `DEADLINE_MARGIN_SECONDS`, since the sync and the reconcile before them may have used most
        of the budget. The delivered pull request goes first, then the ones this delivery wrote,
        then whatever earlier ones left owing.
        Owed blocks this delivery does not reach stay owed: their revision is still ahead of the
        one they show. The first read GitHub does not answer ends the redraws, since every pull
        request's delivery pays them and an outage would cost each one several timeouts.
        """
        async with self._sessionmaker() as session:
            owed = await PullRequestStackStore(session).owed(repository_id=repository_id)
        order = sorted(
            owed,
            key=lambda row: (
                row.tracked_item_id != first,
                row.tracked_item_id not in written,
                row.tracked_item_id,
            ),
        )
        if len(order) > MOST_REDRAWS:
            logger.info(
                "%s blocks owe a redraw for their stacks; %s now, the rest on a later delivery",
                len(order),
                MOST_REDRAWS,
            )
        loop = asyncio.get_running_loop()
        until = loop.time() + self._redraw_within.total_seconds()
        if deadline is not None:
            until = min(until, deadline)
        for layer in order[:MOST_REDRAWS]:
            if until - loop.time() < REDRAW_ROOM_SECONDS:
                logger.info("out of time redrawing blocks for their stacks; the rest stay owed")
                return
            with item_waits_end_by(until):
                if not await self._redraw_one(layer):
                    return

    async def _redraw_one(self, layer: StackLayer) -> bool:
        """One block redrawn, and whether the next is worth trying: not once GitHub did not answer.
        A sync that writes it marks it shown, and this does too.

        A failure that waiting will not mend (a permission refused, the channel gone) is counted as
        paid all the same, so a block that always fails cannot take a place in every delivery's
        few; it shows its stack right again on its own next sync. Anything else (the item busy,
        GitHub out, a read older than the row) leaves it owed for the next delivery. A thread
        somebody deleted is opened again by the sync, as `/regenerate` opens one.
        """
        assert layer.thread_id is not None
        try:
            await self._redraw.regenerate(thread_id=layer.thread_id)
        # Any failure: one block failing must not stop the rest.
        except Exception as error:
            lasting = isinstance(error, (PermanentError, ThreadNotFoundError))
            logger.warning(
                "could not redraw the block of tracked item %s for its stack (%s): %s",
                layer.tracked_item_id,
                "it catches up on its own next sync" if lasting else "it stays owed",
                error,
            )
            if not lasting:
                return not _github_is_out(error)
        async with self._sessionmaker() as session, session.begin():
            await PullRequestStackStore(session).mark_shown(layer.tracked_item_id, layer.revision)
        return True


class _Panel(Protocol):
    def __call__(self) -> Panel: ...


def _current(arrival: Arrival, me: StackLayer) -> bool:
    """Whether no newer delivery of this pull request that reads its stack has been seen.

    Only such a payload says where the pull request is now. One overtaken by a newer delivery that
    reads the stack says where it was. A newer label or review request is no reason to doubt it:
    those never read the stack, so the leaving this one sees would go unsaid.
    """
    return not is_superseded(
        arrival.snapshot.updated_at,
        me.payload_updated_at,
        arrived=arrival.arrived,
        applied=me.payload_delivery_id,
    )


def _as_github_has_it(
    row: StackLayer, asked: Mapping[int, PullRequestSnapshot | None]
) -> StackLayer:
    """The row, or the merge GitHub says it has had. Only a row that reads open is asked about.

    For planning only and never written: its own `closed` delivery writes it, with all that goes
    with a merge, and says it in its thread.
    """
    merged = asked.get(row.number)
    if merged is None:
        return row
    return replace(row, state="merged", base_ref=merged.base_ref)


def _github_is_out(error: Exception) -> bool:
    """Whether the next read would fail too: GitHub down, or asking for a wait. One that turned
    down this read alone says nothing of the next, and stopping there would let one pull request
    keep every block after it waiting."""
    if isinstance(error, GitHubUnavailableError):
        return error.status is None or error.status >= 500
    return isinstance(error, GitHubRateLimitError)


def _outside(rows: Iterable[StackLayer], keys: frozenset[int]) -> frozenset[int]:
    """The native stacks these rows are written down in that the held locks do not cover."""
    return frozenset(
        row.place.number
        for row in rows
        if row.place is not None and row.place.native and row.place.number not in keys
    )
