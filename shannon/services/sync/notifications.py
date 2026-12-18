from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shannon.db.stores.assignments import ItemAssignmentStore
from shannon.db.stores.muted_members import MutedMemberStore
from shannon.db.stores.user_links import UserLinkStore
from shannon.discord_bot.panels import Panel
from shannon.discord_bot.threads import Notify, PostsToThread
from shannon.domain.enums import ActorRole
from shannon.domain.models import Actor

logger = logging.getLogger(__name__)

# How long after an item was opened the names its description writes may still ring, issue #259.
# A name in a description is something said once, when it was written, and the block that opens a
# thread is the one message that can ring for it. That block is not only posted for a new item:
# any delivery for an item with no row yet opens one, so the first edit to an issue from before
# `/register` would otherwise wake everybody it named a year ago. A day covers a delivery that
# arrives late or out of order, and nothing older is news.
DESCRIBED_RINGS_FOR = timedelta(hours=24)


Renderer = Callable[[Sequence[str], Mapping[str, int]], Panel]


class ResolvesMentions(Protocol):
    """Turns the names on an item into something Discord will notify.

    Injected because there are two: a login resolves to an account, a team slug to a role.
    """

    async def resolve_many(
        self, *, guild_id: int, people: Mapping[str, int | None]
    ) -> Mapping[str, int]: ...


Mentions = Callable[[AsyncSession], ResolvesMentions]


class FindsMutedMembers(Protocol):
    """Which of a set of Discord accounts this bot is still allowed to notify.

    Injected like `ResolvesMentions`, and off unless the wiring turns it on.
    """

    async def may_be_pinged(self, *, guild_id: int, ids: Iterable[int]) -> tuple[int, ...]: ...


Muted = Callable[[AsyncSession], FindsMutedMembers]


class ActorNotifier:
    """Pings the people in one role once each.

    `notified_at` on `item_assignments` records who was told; re-adding someone makes a fresh row.
    """

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        threads: PostsToThread,
        *,
        role: ActorRole,
        render: Renderer,
        mentions: Mentions = UserLinkStore,
        muted: Muted | None = None,
        the_block_pings_them: bool = True,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._threads = threads
        self._role = role
        self._render = render
        self._mentions = mentions
        # Which of the people about to be named may be notified, or None where the ids are not
        # people at all: the team notifier's ids are role ids, which never sit in `muted_members`.
        self._muted = muted
        # Whether the metadata block reaches these people on its own. False for reviewer teams:
        # the block names a team in plain text and never looks one up, so it reaches nobody.
        self._the_block_pings_them = the_block_pings_them

    async def notify(
        self,
        *,
        tracked_item_id: int,
        thread_id: int,
        guild_id: int,
        the_block_pinged: bool,
        the_thread_wants_them: bool,
    ) -> tuple[str, ...]:
        """Ping whoever has not been pinged yet, returning the logins that were.

        The claim lands before the message: a /pr overlapping an event, or a retried delivery,
        would ping twice. `the_block_pinged` means the block already carried their mentions.
        `the_thread_wants_them` is the thread's own choice, issue #163: off, and the ping is spent
        unsaid, so turning it back on rings whoever is asked next rather than everybody asked
        while it was off.
        """
        # Deliberately not shielded: shielding lets the claim commit while the await raises, so
        # `logins` is never bound and the ping is owed to nobody for ever. Unshielded, a
        # cancellation aborts the transaction before it commits and nothing was claimed.
        claimed, mentions, notify = await self._claim(tracked_item_id, guild_id)
        if not claimed:
            return ()
        logins = tuple(sorted(claimed))

        if the_block_pinged and self._the_block_pings_them:
            # Claimed and then thrown away on purpose. The block just posted carries a live
            # mention for each of these people, and spending the claim is what stops the
            # `labeled` delivery arriving in the same second from posting the line anyway.
            logger.info(
                "the block named %s %s on tracked item %s, so nothing is said beside it",
                self._role,
                logins,
                tracked_item_id,
            )
            return ()

        if not the_thread_wants_them:
            # Spent the same way, for the thread's reason rather than the block's. Saving it
            # instead would ring everybody put on the item in the meantime, all at once, the
            # moment somebody turned this back on.
            logger.info(
                "the thread asked not to be told about %s, so %s on tracked item %s go unrung",
                self._role,
                logins,
                tracked_item_id,
            )
            return ()

        try:
            # Posted even where nobody on it may be notified: the line is the only record that
            # somebody was put on an item after its thread existed.
            await self._threads.post(
                thread_id=thread_id,
                panel=self._render(logins, mentions),
                notify=notify,
            )
        except BaseException:
            # Nothing was said, so the ping is owed again. BaseException because the worker
            # cancels a delivery on its deadline and discord.py sleeps through rate limits rather
            # than failing, so cancellation often lands here.
            await self._hand_back(tracked_item_id, claimed, logins)
            raise

        logger.info("pinged %s %s on tracked item %s", self._role, logins, tracked_item_id)
        return logins

    async def _claim(
        self, tracked_item_id: int, guild_id: int
    ) -> tuple[Mapping[str, int | None], Mapping[str, int], Notify]:
        async with self._sessionmaker() as session, session.begin():
            claimed = await ItemAssignmentStore(session).claim_notifications(
                tracked_item_id, self._role
            )
            if not claimed:
                return {}, {}, None
            mentions = await self._mentions(session).resolve_many(guild_id=guild_id, people=claimed)
            # None where nothing was injected, which leaves the client's own rule in force.
            notify = (
                None
                if self._muted is None
                else await self._muted(session).may_be_pinged(
                    guild_id=guild_id, ids=mentions.values()
                )
            )
        # The accounts go back to the caller too: the hand-back has to find these rows again
        # after a gap long enough for a rename to land in.
        return claimed, mentions, notify

    async def _hand_back(
        self, tracked_item_id: int, claimed: Mapping[str, int | None], logins: tuple[str, ...]
    ) -> None:
        """Give the claim back, shielded, and say so loudly if even that cannot be done.

        Shielded because the usual reason for being here is the delivery's deadline expiring, and
        an unshielded release would be cancelled at its first await. The failure that brought us
        here is the one worth raising, so this one is swallowed.
        """
        try:
            await asyncio.shield(self._release(tracked_item_id, claimed))
        except Exception:
            # The retry finds them stamped and claims nothing, so nothing else will ever ring them.
            logger.error(
                "could not give back the %s ping for %s on tracked item %s, so they are recorded "
                "as told and never will be; clear notified_at on those item_assignments rows to "
                "have it said",
                self._role,
                logins,
                tracked_item_id,
                # The post's error is the one raised, so this is the only place the release's
                # own error is ever seen.
                exc_info=True,
            )

    async def _release(self, tracked_item_id: int, claimed: Mapping[str, int | None]) -> None:
        async with self._sessionmaker() as session, session.begin():
            await ItemAssignmentStore(session).release_notifications(
                tracked_item_id, self._role, claimed
            )


@dataclass(frozen=True, slots=True)
class Rings:
    """Who one block shows as a mention, and which of them Discord may actually ring."""

    mentions: Mapping[str, int]
    notify: tuple[int, ...]


async def who_rings(
    session: AsyncSession,
    *,
    guild_id: int,
    roles: Mapping[ActorRole, Sequence[Actor]],
    named: Sequence[str],
    mentions_on: bool,
    notifies_on: bool,
    opens_a_thread: bool,
    created_at: datetime | None,
    now: Callable[[], datetime],
) -> Rings:
    """Decide who the block about to be written names, and who of them it may ring.

    Asked by the sync for every block it writes, in the transaction that wrote the row. `roles` is
    who is on the item, and `named` who its description @names, issue #259; both come empty from a
    delivery the sync does not believe. `mentions_on` and `notifies_on` are the two switches the
    sync was built with, and `opens_a_thread` is whether the row had no thread when it was read.
    `now` is the clock, and is read only for a block that opens a thread.
    """
    # People only. A team slug and a GitHub login are separate namespaces on GitHub's side,
    # so somebody may genuinely hold the user account `security` while a team of that name
    # also exists, and proving one says nothing about the other. Before issue #144 a member
    # could simply claim the name; now they can hold it, and the account map still cannot
    # tell a person from a team.
    #
    # Belt and braces, and worth saying which is which. The renderer is what actually keeps a
    # claimed slug out of a thread: it names teams plainly and never looks one up here. This
    # keeps the slug out of the map in the first place, so that a later reader of it cannot
    # reopen the hole by looking up something by name without knowing which namespace it came
    # from. Deleting it changes nothing today, which is exactly why it needs saying.
    #
    # The description's names go in first and the people on the item over them, and the order
    # is load-bearing. A name read out of a body carries no GitHub id, so it can only be
    # resolved on the link's word; a role carries the id from the payload, which is what
    # catches a login that changed hands (issue #135). `resolve_many` lowercases the keys and
    # the last one wins, and a role's login keeps GitHub's case where the body's is lowered,
    # so both can be here at once. Put the other way round, an author writing their own name
    # would trade the one verified id for none, and a stranger holding their old login would
    # be rung.
    on_the_item = {
        actor.login: actor.github_user_id
        for role, actors in roles.items()
        if role is not ActorRole.REVIEWER_TEAM
        for actor in actors
    }
    people: dict[str, int | None] = dict.fromkeys(named, None)
    people.update(on_the_item)
    # Off wholesale for a path built without them. Opening a thread posts the block as a real
    # message, which notifies everybody it mentions, so a path that opens threads for a whole
    # backlog needs this or `notifies` off: either keeps a run over twenty-five items from
    # ringing everybody on all of them about nothing that happened.
    mentions: Mapping[str, int] = {}
    if mentions_on:
        mentions = await UserLinkStore(session).resolve_many(guild_id=guild_id, people=people)

    # Who, of the people this block is about to name, has not asked to be left alone. Sent
    # with the write rather than folded into the rendering, because the two answer different
    # questions: the block still shows a muted person as a mention, so the thread records who
    # is on the item, and Discord is told separately not to ring them.
    #
    # Always a tuple and never None. An empty allow-list tells Discord to notify nobody,
    # where None would leave the client's own rule in force.
    #
    # It comes back empty two ways. A path built without mentions resolves nobody, so there
    # is nothing to ask about, which makes it silent twice over off one switch rather than by
    # the rendering alone. And a path built without `notifies` does not ask at all, which is
    # how a block can name people as live mentions and still ring none of them.
    #
    # Issue #259. The people the description names may be rung only by the write that opens
    # the thread, and only while the item is new; the people on the item whatever its age,
    # as they always were. A name in a description is something said once, when it was
    # written, and the block is not only posted for a new item: the first delivery for any
    # item with no row opens a thread, so a year-old issue first seen today would wake
    # everybody it named back then. Shown as a mention either way, which is the thread
    # saying who was named, and costs nobody a ring.
    #
    # A thread that is already there has had its opening block, the one write that may ring
    # for them. The write to it is an edit, which rings nobody whatever it is allowed, except
    # where somebody deleted the message and `_edit_or_post` posts a new one with this same
    # list. The people on the item are rung again there, as before #259; the description's
    # names have no ledger to stop a second ring, so they are kept off it.
    rung: Iterable[int] = mentions.values()
    if not opens_a_thread or not _still_news(created_at, now()):
        rung = [mentions[login.lower()] for login in on_the_item if login.lower() in mentions]
    notify: tuple[int, ...] = ()
    if notifies_on:
        notify = await MutedMemberStore(session).may_be_pinged(guild_id=guild_id, ids=rung)

    return Rings(mentions=mentions, notify=notify)


def _still_news(created_at: datetime | None, now: datetime) -> bool:
    """Whether an item opened at `created_at` is new enough for its description to ring, #259.

    No date is no: a payload that does not say when the item was opened gives no reason to believe
    the names in it were written today. A date ahead of `now` is a clock out by a little, and
    reads as new, which it is.
    """
    return created_at is not None and now - created_at <= DESCRIBED_RINGS_FOR
