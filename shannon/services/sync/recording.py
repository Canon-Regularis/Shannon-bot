"""The database half of a sync: where a snapshot goes, and the row brought in line with it.

`ItemSyncService` in `items` asks this first, under the item lock and before anything is said to
Discord. It is handed the work for the Discord half, `Stale` for a delivery older than what the
item's thread shows, or None where nothing is tracked: a repository nobody registered, or a channel
nobody mapped. Which of those two it was is said in the log.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shannon.db.models import Repository, TrackedItem
from shannon.db.stores.assignments import ItemAssignmentStore
from shannon.db.stores.channel_mappings import ChannelMappingStore
from shannon.db.stores.pull_request_stacks import PullRequestStackStore
from shannon.db.stores.repositories import RepositoryStore
from shannon.db.stores.tracked_items import TrackedItemStore
from shannon.discord_bot.panels import Panel
from shannon.domain.enums import ActorRole, ObjectType, Status
from shannon.domain.models import Actor, PullRequestSnapshot, TrackedSnapshot
from shannon.domain.stacks import STACK_ACTIONS
from shannon.domain.tracking import Tracking
from shannon.services.sync.notifications import who_rings
from shannon.services.sync.policies import SyncPolicy
from shannon.services.sync.staleness import is_superseded
from shannon.services.sync.threads import ThreadTarget

logger = logging.getLogger(__name__)


class ItemRecorder:
    """Reads and writes the row for one sync, and renders what its thread will show.

    Pull requests, issues and tickets share it. What differs between them lives in the policy, the
    same one the service holds.
    """

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        policy: SyncPolicy,
        *,
        mentions: bool,
        notifies: bool,
        now: Callable[[], datetime],
    ) -> None:
        self._sessionmaker = sessionmaker
        self._policy = policy
        # Whether the block may carry live mentions at all. Off names everybody in plain text, so
        # the block notifies nobody whatever it is posted as. Built with it rather than told per
        # call: there is nothing to turn on.
        self._mentions = mentions
        # Whether anybody the block names may actually be RUNG. Its own switch because the two
        # used to be one, and one caller needs them apart: a redraw names somebody linked since
        # the thread opened as a live mention, which is the whole point of it, and must ring
        # nobody doing so.
        #
        # Off means an empty allow-list, which Discord reads as "notify nobody". None would leave
        # the client's own rule in force instead, which is a different answer entirely.
        #
        # On the ordinary path this changes nothing, because the block is an edit and an edit
        # notifies nobody whatever it says. It is for the one path that POSTS the block instead:
        # a metadata message somebody deleted, which `_edit_or_post` replaces with a new message.
        self._notifies = notifies
        # Issue #259. What an item's age is measured against, to decide whether the names its
        # description writes are still news. Injected so a test can stand either side of
        # `DESCRIBED_RINGS_FOR` in `notifications` without waiting a day.
        self._now = now

    async def record(
        self, snapshot: TrackedSnapshot, arrived: int | None, read_after: int | None = None
    ) -> SyncState | Stale | None:
        """The database half, in one transaction: work out where this goes, then write it.

        Split in two because resolving only reads, and writing is where the row changes. Either
        half can answer without writing. Resolving answers for an unregistered repository, an
        unmapped channel or a stale delivery to a row that exists. Writing answers for a stale
        delivery it could only judge once the row existed.

        Both numbers place the snapshot among the deliveries, and only `arrived` is written down:
        a snapshot read from GitHub is not the delivery it was read after.
        """
        as_of = arrived if arrived is not None else read_after
        async with self._sessionmaker() as session, session.begin():
            placement = await self._resolve(session, snapshot, as_of)
            if not isinstance(placement, _Placement):
                return placement
            return await self._write(session, snapshot, placement, arrived, as_of)

    async def _resolve(
        self, session: AsyncSession, snapshot: TrackedSnapshot, as_of: int | None
    ) -> _Placement | Stale | None:
        """Find the repository, the channel and the item, or answer that there is no work."""
        object_type = self._policy.object_type

        repository = await RepositoryStore(session).get_by_github_id(
            snapshot.repository.github_repo_id
        )
        if repository is None:
            # Not debug: a repository somebody registered going missing, or a webhook installed
            # across an organisation, is the likeliest reason for "the bot has stopped posting"
            # and the only place it is ever said.
            logger.info(
                "%s is not registered to any guild, ignoring %s.%s",
                snapshot.repository.full_name,
                object_type.value,
                snapshot.action,
            )
            return None

        channels = ChannelMappingStore(session)
        channel = await channels.get(repository.id, object_type)
        if channel is None and self._policy.channel_fallback is not None:
            channel = await channels.get(repository.id, self._policy.channel_fallback)
        if channel is None:
            logger.warning(
                "%s has no channel mapped for %s, run /set_channel",
                snapshot.repository.full_name,
                object_type.value,
            )
            return None

        # Held for the rest of the transaction, because everything below is decided from what
        # this read says and then written. Two syncs of one item still arrive together: `/pr`
        # runs while the worker is mid-delivery, GitHub sends several events for one item at
        # once, and a second replica leases in parallel. `ItemLock` makes every sync and status
        # command of this build take turns, so the second reads what the first committed. This
        # lock is the second line, for a writer outside `ItemLock`, such as a replica still on
        # the previous build for as long as a rolling deploy lasts. The holder transactions in
        # test_concurrent_sync.py stand in for one. Without it both read the row before either
        # commits, so both answer "not superseded" and the one carrying the older payload writes
        # its whole snapshot over the newer one, down to deleting a reviewer's row with its
        # `notified_at` and putting back somebody the newer payload had removed, who is then
        # pinged again. An item nobody has created yet has no row to lock, so it cannot be
        # judged here at all. `_write` judges that one, at the point the row exists.
        item = await TrackedItemStore(session).get(
            repository_id=repository.id,
            object_type=object_type,
            github_object_id=snapshot.github_object_id,
            lock=True,
        )
        superseded = item is not None and is_superseded(
            snapshot.updated_at,
            item.github_updated_at,
            arrived=as_of,
            applied=item.last_delivery_id,
        )

        # `item is not None` is what `superseded` already implies; it is written out because the
        # checker cannot carry that through the local, and everything read below is the row.
        if item is not None and superseded and item.discord_thread_id is not None:
            return self._stale(item, snapshot, repository)

        return _Placement(
            repository=repository,
            channel_id=channel.discord_channel_id,
            item=item,
            superseded=superseded,
        )

    def _stale(
        self,
        item: TrackedItem,
        snapshot: TrackedSnapshot,
        repository: Repository,
        *,
        why: str = "",
    ) -> Stale:
        """Turn away a delivery older than what the item already shows.

        Both stale checks answer through here, so a field added to the answer reaches both. The
        checks stay at their call sites, because each decides `superseded` at a different moment.
        """
        logger.info(
            "ignoring a stale %s.%s for %s#%s%s",
            self._policy.object_type.value,
            snapshot.action,
            snapshot.repository.full_name,
            snapshot.number,
            why,
        )
        return Stale(
            tracked_item_id=item.id,
            thread_id=item.discord_thread_id,
            guild_id=repository.discord_guild_id,
            message_id=item.discord_message_id,
            # A superseded delivery is still announced - a tag line says what happened, not what
            # is - so it carries the thread's choice as much as a current one does.
            tracking=Tracking.of(item.tracking),
        )

    async def _write(
        self,
        session: AsyncSession,
        snapshot: TrackedSnapshot,
        placement: _Placement,
        arrived: int | None,
        as_of: int | None,
    ) -> SyncState | Stale:
        """Bring the stored item in line with the snapshot, and render what Discord will show.

        Or answer STALE, when another writer created the row first, from a newer delivery, and
        has already given it a thread.
        """
        object_type = self._policy.object_type
        repositories = RepositoryStore(session)
        items = TrackedItemStore(session)

        item = placement.item
        superseded = placement.superseded
        if item is None:
            item = await items.get_or_create(
                repository_id=placement.repository.id,
                object_type=object_type,
                github_object_id=snapshot.github_object_id,
                github_object_number=snapshot.number,
                github_url=snapshot.html_url,
                title=snapshot.title,
                github_state=snapshot.display_state,
                status=Status.NOT_REVIEWED,
                priority=snapshot.priority,
                github_updated_at=snapshot.updated_at,
            )
            # The same question `_resolve` asks, asked again because it could not be asked there.
            # A brand-new item has no row to lock. Two syncs of this build never meet here:
            # `ItemLock` has the second wait for the first to commit, and then `_resolve` finds
            # the row. A sync can still meet a writer outside `ItemLock` here, such as a replica
            # still on the previous build during a rolling deploy. Both then arrive believing they
            # are current, and the loser wrote the older payload over the newer: the title and the
            # state, and the reviewers, whose rows `replace` deletes outright along with the
            # `notified_at` saying they had already been told. An item opened with a reviewer on
            # it is two deliveries milliseconds apart, so such a writer meets this race easily.
            #
            # Asking here works because, against that writer, the insert above is what serialises
            # the two. On a conflict it waits on the unique index until the writer that got there
            # first commits, so by the time it returns, that writer's timestamp is on the row and
            # held. Nothing to compare against means this sync wrote the row itself, and a mark
            # equal to its own snapshot reads as current, which it is.
            superseded = is_superseded(
                snapshot.updated_at,
                item.github_updated_at,
                arrived=as_of,
                applied=item.last_delivery_id,
            )
            if superseded and item.discord_thread_id is not None:
                return self._stale(
                    item, snapshot, placement.repository, why=", another sync created it first"
                )

        # Only once the delivery is known to be current. Every payload carries the repository's
        # name as of the moment it was sent, so following one that arrived late puts the old name
        # back.
        #
        # The guard belongs here and not only in `_resolve`. An item whose thread has gone is
        # deliberately not turned away as stale, because the thread has to be rebuilt however old
        # the delivery is, and that one path reached this line with a superseded payload and
        # rolled the repository's name and URL back to whatever GitHub called it before a rename.
        # Nothing rewrites the row afterwards, so it stayed wrong until the next current delivery,
        # which for a quiet repository may never come. The rest of this method already refuses to
        # believe such a payload about anything; the name is the piece that was believing it.
        #
        # That answer is about the item. A delivery newer than anything its own item was written
        # from can still be older than another item's, so `follow_rename` compares its number with
        # the newest one applied to any of them.
        #
        # Below the item, because until the row is there the answer above is not known yet.
        #
        # And never for a ticket. A draft card has no repository on GitHub, so its snapshot carries
        # the copy of the row its poll or /refresh took when it began, not GitHub's word. Followed,
        # that copy can only leave the row alone or put back a name a delivery has replaced since -
        # and put back across owners, it would read as a move nothing can prove, taking the board
        # off its linker for a move that never happened. Found reviewing #201.
        if not superseded and object_type is not ObjectType.TICKET:
            await repositories.follow_rename(
                placement.repository,
                repo_name=snapshot.repository.full_name,
                repo_url=snapshot.repository.html_url,
                private=snapshot.repository.private,
                owner_id=snapshot.repository.owner_id,
                arrived=as_of,
            )

        roles: Mapping[ActorRole, Sequence[Actor]] = self._policy.assignments(snapshot)
        # Issue #259. Who the description @names, so the block can show them as mentions and the
        # block that opens the thread can ring them beside the people on the item. Left empty on
        # the superseded branch below for the reason the roles are: that payload is not believed
        # about who is on the item, and nor is it about who its description names.
        named: tuple[str, ...] = ()
        if superseded:
            # The item lost its thread, so one gets built however old this delivery is. That is
            # no reason to believe the payload about anything else: adopting it would put back a
            # title since changed and swap the people for whoever was on the item then, deleting
            # the ones since added and pinging the ones since removed. Stale metadata is
            # corrected by the next delivery; a ping cannot be taken back.
            logger.info(
                "rebuilding a thread for %s#%s from an old %s.%s, keeping what is stored",
                snapshot.repository.full_name,
                snapshot.number,
                object_type.value,
                snapshot.action,
            )
            roles = {}
        else:
            self._apply(items, item, snapshot)
            await self._store_people(session, item.id, roles, snapshot)
            # Which delivery this was, so the next one carrying the same second can be placed
            # against it. Only on the branch that believes the payload: a rebuild from an old
            # delivery is deliberately not adopting anything it says, and recording its number
            # would tell the guard that an older delivery is the newest thing applied.
            if arrived is not None:
                item.last_delivery_id = arrived
                _heard(item, snapshot, arrived)
            named = self._policy.names_written(snapshot)

        rings = await who_rings(
            session,
            guild_id=placement.repository.discord_guild_id,
            roles=roles,
            named=named,
            mentions_on=self._mentions,
            notifies_on=self._notifies,
            opens_a_thread=item.discord_thread_id is None,
            created_at=snapshot.created_at,
            now=self._now,
        )
        mentions = rings.mentions

        # What the thread is told, and what its lock is set from. The same snapshot everywhere
        # else, and on the superseded branch above the row instead, for the fields the row holds.
        #
        # That branch already refuses this payload about the title, the state, the status and
        # the people, because a delivery from before a close is wrong about all of them. It went
        # on to render the block from it anyway, so a merged pull request whose thread somebody
        # deleted was rebuilt saying `State: Open`, and a closed issue was rebuilt with `State:
        # Open` sitting directly above `Status: DONE`. The window that was accepted for a stale
        # block is only a window while another delivery is coming; a merged pull request and a
        # closed issue send no more, so it was permanent.
        #
        # The lock was read off the same payload, which left the rebuilt thread of a closed issue
        # open, and nothing else ever locks one.
        #
        # People are not corrected here. They live in their own table rather than on this row,
        # and the empty mention map the superseded branch leaves behind is what stops the rebuild
        # pinging whoever was on the item at the time.
        shown = (
            snapshot.corrected(title=item.title, state=item.github_state, html_url=item.github_url)
            if superseded
            else snapshot
        )
        # Issue #289. Where it sits in a merge stack, as its row and its neighbours' rows hold it,
        # since only they know which thread each other layer is in. Written by the stack
        # reconcile, never by a sync, so this reads the place the last reconcile left. Read too
        # for one that left a stack and whose block still shows it, so the block that drops the
        # row is counted as shown.
        stack, stack_revision = None, None
        if item.stack_number is not None or item.stack_shown_revision < item.stack_revision:
            stack, stack_revision = await PullRequestStackStore(session).view_of(item.id)
        metadata = self._policy.render(
            shown, status=item.status, priority=item.priority, mentions=mentions, stack=stack
        )
        return SyncState(
            stack_revision=stack_revision,
            tracked_item_id=item.id,
            guild_id=placement.repository.discord_guild_id,
            channel_id=placement.channel_id,
            thread_id=item.discord_thread_id,
            message_id=item.discord_message_id,
            metadata=metadata,
            # The same block with the people named in plain text, for a thread opened to replace
            # one. Rendered rather than branched on up here because whether this write replaces
            # anything is decided inside the binding, after a Discord call has already failed.
            # Identical to the one above wherever there was nobody to mention, which is most
            # items and every path built without mentions at all.
            quiet_metadata=(
                metadata
                if not mentions
                else self._policy.render(
                    shown, status=item.status, priority=item.priority, mentions={}, stack=stack
                )
            ),
            thread_name=self._policy.thread_name(shown),
            wants_shut=self._policy.shut(shown, status=item.status),
            shut_from_the_row=superseded,
            shut_when_opened=item.status is Status.DONE,
            thread_locked=item.discord_thread_locked,
            thread_channel_id=item.discord_channel_id,
            labels=tuple(shown.label_names),
            notify=rings.notify,
            tracking=Tracking.of(item.tracking),
        )

    def _apply(self, items: TrackedItemStore, item: TrackedItem, snapshot: TrackedSnapshot) -> None:
        item.title = snapshot.title
        item.github_url = snapshot.html_url
        item.github_object_number = snapshot.number
        item.github_state = snapshot.display_state
        item.status = self._policy.status_for(snapshot, item.status)
        item.priority = snapshot.priority
        if isinstance(snapshot, PullRequestSnapshot):
            # Issue #289. Only a name the snapshot carries: the ISSUES shape of a pull request has
            # neither branch, and reading that as "no branch" would forget one learned earlier. A
            # fork's head arrives empty for the same reason and is left as it was.
            if snapshot.base_ref:
                item.pr_base_ref = snapshot.base_ref
            if snapshot.head_ref:
                item.pr_head_ref = snapshot.head_ref
            # And only that it names a stack, for the same reason: a read may leave it off. `_heard`
            # takes it back, on a delivery that would have named one.
            if snapshot.stack is not None:
                item.pr_names_stack = True
        if snapshot.updated_at is not None:
            # Only a current delivery reaches here. One older than the locked row has already been
            # turned away, or sent down the rebuild branch in `_write`, so on this path the mark
            # never falls. GREATEST in `raise_updated_at` stays as the backstop for a write that
            # skips that judgement or reads the row without its lock.
            items.raise_updated_at(item, snapshot.updated_at)

    async def _store_people(
        self,
        session: AsyncSession,
        tracked_item_id: int,
        roles: Mapping[ActorRole, Sequence[Actor]],
        snapshot: TrackedSnapshot,
    ) -> None:
        """Make the stored people match the payload, and reopen anything it asks for again.

        `as_of` is when GitHub says this payload was current. A request already closed by a
        review is only reopened by a payload newer than that review, which is what separates
        somebody clicking re-request from a delivery that has been retrying since before it.

        Two ways of being asked again, because there are two ways a request ends. One is closed
        here, by a review we were told about, and its stamp is what a later payload is measured
        against. The other is closed by GitHub alone and never announced, and the only evidence
        of it is this event naming the party at the top level. That evidence is only worth acting
        on once, and the row is what says whether it already has been: it carries the age of the
        request it represents, so a delivery replayed measures equal against it and a genuine
        second ask does not.
        """
        as_of = snapshot.updated_at
        assignments = ItemAssignmentStore(session)
        asked = self._policy.asked_again(snapshot)
        for role, actors in roles.items():
            await assignments.replace(
                tracked_item_id=tracked_item_id, role=role, actors=actors, as_of=as_of
            )
            reopened = [
                *await assignments.reopen_if_newer(
                    tracked_item_id, role, [actor.login for actor in actors], as_of
                ),
                *await assignments.reopen_request(
                    tracked_item_id, role, [actor.login for actor in asked.get(role, ())], as_of
                ),
            ]
            if reopened:
                logger.info(
                    "review requested again on %s#%s from %s (%s)",
                    snapshot.repository.full_name,
                    snapshot.number,
                    ", ".join(reopened),
                    role.value,
                )

    async def stack_shown(self, tracked_item_id: int, revision: int) -> None:
        """The block now shows this stack revision, so it owes no redraw for it. Issue #289."""
        async with self._sessionmaker() as session, session.begin():
            await PullRequestStackStore(session).mark_shown(tracked_item_id, revision)

    async def reopen_new_requests(self, tracked_item_id: int, snapshot: TrackedSnapshot) -> None:
        """Hand back the ping on a request this payload made, even where it is out of date.

        A request made again is the one fact that arrives on exactly one delivery and nowhere
        else. GitHub puts the team it has just asked at the top level of a single
        `review_requested` payload; every later payload carries the same unchanged list, so
        `replace` leaves the row alone and nothing in it says the ask happened twice.

        For a person there is a second route: their row is stamped when they review, and any
        later payload measured against that stamp reopens it. A team's row is never stamped,
        deliberately, because stamping it made the row look answered and reopened it once per
        review round for an ask nobody had made. So for a team the single delivery is the whole
        of it, and a delivery turned away as superseded loses the ask for the life of the pull
        request: the role is never told, and every later event finds the row exactly as it was.
        A person re-requested in the same breath is told, which is how this looks from Discord.

        Safe to do from a delivery that is out of date about everything else, because this one
        write is not decided from the payload's view of the world. It compares the moment the
        payload was made against the moment the row already holds and does nothing unless the
        first is later, both on GitHub's clock, which is what makes a replayed delivery harmless
        and makes an out-of-order one harmless for the same reason.

        The ping itself is left to whoever claims it next, which is the delivery this one was
        turned away for if it has not passed the notifier yet, and otherwise the next event on
        the item. Sending it here would mean a superseded delivery posting to Discord, and the
        thing it would be posting is owed either way.
        """
        asked = self._policy.asked_again(snapshot)
        if not any(actors for actors in asked.values()):
            return
        async with self._sessionmaker() as session, session.begin():
            assignments = ItemAssignmentStore(session)
            for role, actors in asked.items():
                reopened = await assignments.reopen_request(
                    tracked_item_id, role, [actor.login for actor in actors], snapshot.updated_at
                )
                if reopened:
                    logger.info(
                        "review requested again on %s#%s from %s (%s), on a delivery that was "
                        "out of date about everything else",
                        snapshot.repository.full_name,
                        snapshot.number,
                        ", ".join(reopened),
                        role.value,
                    )


def _heard(item: TrackedItem, snapshot: TrackedSnapshot, arrived: int) -> None:
    """Note a pull request delivery that reads its stack as the newest one seen, where it is.

    The stack reconcile notes the ones it works through as well. Noting it here too covers a
    delivery whose reconcile has not run yet, waits for a lock or is rolled back: an older payload
    of it retried after this one is then not believed about joining or leaving. Issue #289.

    Such a delivery names the stack its pull request is in, so one naming none is in none.
    """
    if (
        not isinstance(snapshot, PullRequestSnapshot)
        or snapshot.action not in STACK_ACTIONS
        or snapshot.updated_at is None
        or is_superseded(
            snapshot.updated_at,
            item.stack_payload_updated_at,
            arrived=arrived,
            applied=item.stack_payload_delivery_id,
        )
    ):
        return
    item.stack_payload_updated_at = snapshot.updated_at
    item.stack_payload_delivery_id = arrived
    item.pr_names_stack = snapshot.stack is not None


@dataclass(frozen=True, slots=True)
class _Placement:
    """Where a snapshot belongs, once the database has been asked.

    `superseded` means an older delivery reached an item that has lost its thread. The thread
    still gets rebuilt; nothing else in the payload is believed.
    """

    repository: Repository
    channel_id: int
    item: TrackedItem | None
    superseded: bool


@dataclass(frozen=True, slots=True)
class Stale:
    """A delivery older than what an item with a thread already shows, turned away.

    What the service needs to answer STALE, and to settle what a stale delivery may still settle.
    """

    tracked_item_id: int
    # Never None in practice: both checks that answer stale require the item to have a thread.
    # Typed as the row has it, and checked where it is used rather than trusted.
    thread_id: int | None
    guild_id: int
    message_id: int | None
    tracking: Tracking


@dataclass(frozen=True, slots=True)
class SyncState:
    """Work for the Discord step, only ever built when there is work to do."""

    tracked_item_id: int
    guild_id: int
    channel_id: int
    metadata: Panel
    # The thread's name, rendered beside the block it belongs with rather than in the caller,
    # so the two cannot end up describing different states.
    thread_name: str
    thread_id: int | None
    message_id: int | None
    # Whether the thread belongs shut, or None for a case this path does not touch: a ticket,
    # always, and an open pull request somebody put at DONE by hand. Decided in `_write`, where
    # the payload and the row are both in hand, because on the rebuild path they disagree and
    # only one of them is to be believed.
    wants_shut: bool | None
    # Whether that answer came from the row rather than from the payload, which decides whether
    # `ItemSyncService._still_current` is asked before the lock at all.
    shut_from_the_row: bool
    # Whether a thread opened by this sync belongs shut, read off the row's status. Only for the
    # case the payload says nothing about, which is now `/status Done` on an open pull request.
    shut_when_opened: bool
    # What the row remembers this bot last making of the thread it points at. Null means it has
    # not shut one, which is what a thread just opened is and what every row written before the
    # column existed says.
    thread_locked: bool | None
    # Where the row says that thread actually is, which is not where the mapping says new ones
    # go the moment anybody has run `/set_channel`.
    thread_channel_id: int | None
    # The label names the block about to be written carries, recorded against the item when that
    # block is POSTED. What a reader has been shown, which the item's own labels cannot answer.
    labels: tuple[str, ...]
    # The same block with nobody mentioned, for a thread that replaces one. See `ThreadBinding`
    # in `items`.
    quiet_metadata: Panel
    # Which of the people the block names this bot may notify. Empty where it names nobody, which
    # is never the same answer as having no opinion. See `Notify` in `discord_bot.threads`.
    notify: tuple[int, ...]
    # Which lines the thread asked for, off the row this sync holds locked. Issue #163.
    tracking: Tracking
    # Issue #289. The stack revision the block was rendered at, for a pull request in a stack or
    # one whose block still owed a redraw; None where neither. Marked shown once the block is out.
    stack_revision: int | None = None

    @property
    def target(self) -> ThreadTarget:
        return ThreadTarget(
            tracked_item_id=self.tracked_item_id,
            channel_id=self.channel_id,
            thread_id=self.thread_id,
            message_id=self.message_id,
            thread_channel_id=self.thread_channel_id,
        )
