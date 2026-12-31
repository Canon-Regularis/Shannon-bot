"""Moving the threads a changed channel mapping left behind.

Correcting a mapping only redirects new threads: the sync reuses the thread a row points at (#78).
Discord cannot move a thread between channels: a move is a new thread, a line in the old, a shut.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shannon.db.stores.repositories import RepositoryStore
from shannon.db.stores.thread_pointers import ThreadPointerStore
from shannon.db.stores.tracked_items import StrandedThread, TrackedItemStore
from shannon.discord_bot.errors import DiscordGatewayError
from shannon.discord_bot.formatting import format_thread_moved, format_thread_moving
from shannon.discord_bot.panels import Panel
from shannon.discord_bot.threads import FindsThreads, PostsToThread, ShutsThread
from shannon.domain.enums import ObjectType
from shannon.domain.errors import NotRegisteredError, RepositoryMismatchError, ShannonError
from shannon.services.locating import renamed_away
from shannon.services.sync.items import ItemKind, SyncFailedError

logger = logging.getLogger(__name__)

# Two answers that are not a channel id. Sentinels rather than None, because None is what Discord
# says about a thread that has gone, and that is a different answer from a lookup that was refused.
_GONE = object()
_UNKNOWN = object()

# A move costs four Discord calls typically and seven at worst, against a refresh's two an item.
# Creating threads is what Discord rate-limits hardest, and discord.py sleeps through a 429 rather
# than raising, so nothing warns before the interaction token expires and the reply never lands.
MOVED_PER_RUN = 10

# Only rows claimed before the channel column existed need asking, and the answer is written back,
# so this converges to nothing after a run or two. Its own budget because a lookup is cheap and a
# move is not, and a run that spends all its lookups has still recorded every answer it got.
ASKED_PER_RUN = MOVED_PER_RUN * 4


@dataclass(frozen=True, slots=True)
class RelocationOutcome:
    """What a run did, for the command to turn into a sentence.

    `failed` is counted inside `left`, and `left` is an upper bound: past the budgets a row that
    remembers no channel is assumed stranded rather than asked about.
    """

    moved: int
    failed: int
    left: int


@dataclass(frozen=True, slots=True)
class _Registered:
    """This server's repository, as the database last heard of it."""

    id: int
    github_repo_id: int
    full_name: str

    @property
    def owner(self) -> str:
        return self.full_name.partition("/")[0]

    @property
    def name(self) -> str:
        return self.full_name.partition("/")[2]

    def refuse_a_different_repository(self, fetched_repo_id: int) -> None:
        """Refuse an item fetched from whoever holds the stored name now.

        GitHub frees a name the moment a repository is renamed away, and no webhook corrects the
        stored one. The sync places a snapshot by its own repository id, so unchecked, a command
        in this server would write into the server that registered the new holder.
        """
        if fetched_repo_id != self.github_repo_id:
            raise RepositoryMismatchError(renamed_away(self.full_name))


class MovesThreadsBetweenChannels(FindsThreads, PostsToThread, ShutsThread, Protocol):
    """What this path needs of Discord.

    Opening the replacement is elsewhere: the sync service attaches the new thread to the row.
    """


class ThreadRelocation:
    """Give the threads a remap left behind ones in the channel it now names."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        threads: MovesThreadsBetweenChannels,
        *,
        kinds: Mapping[ObjectType, ItemKind],
        cap: int = MOVED_PER_RUN,
        asked: int = ASKED_PER_RUN,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._threads = threads
        self._kinds = dict(kinds)
        self._cap = cap
        self._asked = asked

    async def relocate(
        self, *, guild_id: int, object_type: ObjectType, channel_id: int
    ) -> RelocationOutcome:
        """Move what this mapping change left in the wrong place.

        This kind and no other, which is issue #134. It used to widen to every kind borrowing
        this channel, because a kind with no row of its own resolved through the one being
        changed, so its threads really did belong somewhere new. `/set_channel` now gives every
        borrower a row of its own before it moves anything, so there is no borrower left by the
        time this runs, and widening here would move threads whose destination never changed.
        """
        registered = await self._registered(guild_id)

        async with self._sessionmaker() as session:
            candidates = await TrackedItemStore(session).stranded_threads(
                repository_id=registered.id, kind=object_type, channel_id=channel_id
            )

        moved = 0
        failed = 0
        settled = 0
        asked = 0

        for candidate in candidates:
            if moved >= self._cap or asked >= self._asked:
                break

            where, spent = await self._where_it_is(candidate)
            asked += spent
            if where is _UNKNOWN:
                # The lookup was refused rather than answered, so nothing is known and nothing is
                # done. Counted as a failure, and the item stays a candidate.
                failed += 1
                continue
            if where is _GONE or where == channel_id:
                # Nothing wrong: the pointer has been let go of, or the thread was in the right
                # channel all along and the row simply did not say so.
                settled += 1
                continue

            try:
                await self._move(candidate, registered, channel_id)
            except RepositoryMismatchError:
                # Every later item is fetched by the same name and would be refused the same way,
                # so the command hears it once rather than as a count of failures.
                raise
            except ShannonError as refusal:
                failed += 1
                logger.warning(
                    "could not move the thread for tracked item %s: %s",
                    candidate.tracked_item_id,
                    refusal,
                )
            except Exception:
                # One item's surprise must not strand the command with no reply at all. The
                # traceback goes to the log whole.
                failed += 1
                logger.exception(
                    "an unexpected failure moving the thread for tracked item %s",
                    candidate.tracked_item_id,
                )
            else:
                moved += 1

        return RelocationOutcome(moved=moved, failed=failed, left=len(candidates) - moved - settled)

    async def _registered(self, guild_id: int) -> _Registered:
        async with self._sessionmaker() as session:
            stored = await RepositoryStore(session).get_by_guild(guild_id)
            if stored is None:
                raise NotRegisteredError("This server has no repository yet. Run /register first.")
            return _Registered(
                id=stored.id, github_repo_id=stored.github_repo_id, full_name=stored.repo_name
            )

    async def _where_it_is(self, candidate: StrandedThread) -> tuple[object, int]:
        """Where this item's thread actually is, and what asking cost.

        Discord is asked only for the rows written before that column existed, and the answer is
        written back, so a second run asks nothing.
        """
        if candidate.channel_id is not None:
            return candidate.channel_id, 0

        try:
            found = await self._threads.channel_of(thread_id=candidate.thread_id)
        except DiscordGatewayError as refusal:
            logger.warning(
                "could not find out where the thread for tracked item %s is: %s",
                candidate.tracked_item_id,
                refusal,
            )
            return _UNKNOWN, 1

        async with self._sessionmaker() as session, session.begin():
            pointers = ThreadPointerStore(session)
            if found is None:
                # Discord has no such thread, so the pointer goes and the item gets a fresh one in
                # the right channel from whatever visits it next.
                await pointers.forget_thread(
                    candidate.tracked_item_id, dead_thread_id=candidate.thread_id
                )
                return _GONE, 1
            await pointers.remember_channel(
                candidate.tracked_item_id,
                thread_id=candidate.thread_id,
                channel_id=found,
            )
        return found, 1

    async def _move(
        self, candidate: StrandedThread, registered: _Registered, channel_id: int
    ) -> None:
        """Give one item a thread in the right channel, and sign-post the one it left.

        Posting to an archived thread unarchives it, so the signpost goes in before the shut.
        """
        kind = self._kinds.get(candidate.object_type)
        if kind is None:
            await self._release_for_the_poller(candidate, channel_id)
            return

        # Before the read, so that a delivery that lands during it is not written over (#215).
        async with self._sessionmaker() as session:
            newest = await RepositoryStore(session).newest_delivery(registered.github_repo_id)
        snapshot = await kind.fetch(registered.owner, registered.name, candidate.number)
        registered.refuse_a_different_repository(snapshot.repository.github_repo_id)

        result = await kind.sync.sync(snapshot, read_after=newest)
        if not result.synced:
            # A stale or untracked answer wrote nothing, so the thread is where it was. As a
            # failure the item stays in `left`, and the next run tries it again.
            raise SyncFailedError(
                f"{registered.full_name}#{candidate.number} could not be moved just now. "
                "Its thread stays where it was."
            )
        if result.displaced is None:
            # Something attached a thread in the right channel while this was in flight, so there
            # is no old thread to say anything in.
            return

        # The sync writes both from the same handle, so a displaced thread means there is a new
        # one. Asserted rather than branched on, which would add an arm nothing can reach.
        assert result.thread_id is not None
        await self._say_where_it_went(result.displaced, format_thread_moved(result.thread_id))

    async def _release_for_the_poller(self, candidate: StrandedThread, channel_id: int) -> None:
        """A board card, which has no GitHub endpoint to rebuild it from.

        So the order inverts: the pointer goes and the poller opens the replacement on its next
        pass, as it does for any card with no thread. The signpost names a channel, not a thread.
        """
        async with self._sessionmaker() as session, session.begin():
            await ThreadPointerStore(session).forget_thread(
                candidate.tracked_item_id, dead_thread_id=candidate.thread_id
            )
        await self._say_where_it_went(candidate.thread_id, format_thread_moving(channel_id))

    async def _say_where_it_went(self, thread_id: int, line: str) -> None:
        try:
            await self._threads.post(thread_id=thread_id, panel=Panel.of_text(line))
            await self._threads.set_shut(thread_id=thread_id, shut=True)
        except DiscordGatewayError as refusal:
            # The item has already moved, so a refusal costs the line and the lock on a thread
            # nothing will write to again.
            logger.warning(
                "moved the item off thread %s but could not say so in it: %s", thread_id, refusal
            )
