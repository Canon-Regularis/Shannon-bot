"""Putting a thread back the way the row says it should be, after something wrote to it.

Discord refuses every edit to an archived thread, so every write reopens one first and leaves it
open behind it. The shut is therefore not done once when an item finishes but restored after
anything writes, including the closing header posted a moment after the sync shuts the thread.

Read and shut while holding the item, so nobody reopens it in between. Issue #215: a sync of the
same item, in this process or another, could have written the row and opened the thread after the
row was read here, and the shut then closed a thread its row calls open, for good.
"""

from __future__ import annotations

import logging
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shannon.db.stores.tracked_items import TrackedItemStore
from shannon.discord_bot.errors import DiscordGatewayError
from shannon.discord_bot.threads import ShutsThread
from shannon.services.sync.one_at_a_time import ItemBusyError, ItemLock

logger = logging.getLogger(__name__)

# How long a shut waits for an item somebody else is writing to. Short, because the post it follows
# has landed: what is left is a thread open that should be shut, and a delivery can say several
# lines, some while holding a merge stack.
SHUT_WAIT_SECONDS: Final = 2.0


class KeepsThreadsShut:
    """Shut a thread again, if the row says that is what it should be."""

    def __init__(
        self, sessionmaker: async_sessionmaker[AsyncSession], threads: ShutsThread
    ) -> None:
        self._sessionmaker = sessionmaker
        self._threads = threads
        self._one_item = ItemLock(sessionmaker, wait_for=SHUT_WAIT_SECONDS)

    async def again(self, *, tracked_item_id: int, thread_id: int) -> None:
        """Called after a post has landed, never before one.

        The row is asked rather than the caller: a thread Discord archived by itself after a week
        of quiet on an item still open wants leaving open, and one this bot shut wants shutting
        again. A refusal is swallowed, because the post has landed and its claim is spent; what
        it leaves behind is a thread locked but not archived, which Discord's own archive window
        closes within the week.
        """
        github_object_id = await self._shut_item(tracked_item_id)
        if github_object_id is None:
            return
        await self._shut(tracked_item_id, github_object_id, thread_id)

    async def after_posting_in(self, *, channel_id: int) -> None:
        """Called after a post that knows only where it went, never before one. Issue #229.

        A reminder goes off wherever it was asked for, which may be an item's thread and may be a
        plain channel, and all it carries is the id. So the item is found by its thread, and an id
        that is not one finds nothing and costs nothing more. A thread that is found is put back
        the way `again` puts one back, for the same reason: "remind me in two days", asked in a pull
        request's thread, can go off after the pull request has merged and its thread been shut.
        """
        async with self._sessionmaker() as session:
            item = await TrackedItemStore(session).get_by_thread(channel_id)
        if item is None or item.discord_thread_locked is not True:
            return
        await self._shut(item.id, item.github_object_id, channel_id)

    async def _shut(self, tracked_item_id: int, github_object_id: int, thread_id: int) -> None:
        """Shut it, if the row still says so once nobody else is writing to the item.

        The row was read once already, without waiting for anybody: most items are open, and a
        line on one of those costs no lock.
        """
        try:
            async with self._one_item.held(github_object_id):
                if await self._shut_item(tracked_item_id) is None:
                    return
                await self._threads.set_shut(thread_id=thread_id, shut=True)
        except (DiscordGatewayError, ItemBusyError) as refusal:
            # A thread deleted between the post and here, a permission taken away, Discord having
            # a bad minute and an item somebody is still writing to all mean the same thing: the
            # next delivery for this item finds the row still asking and tries again.
            logger.warning(
                "could not shut the thread for tracked item %s again after writing to it: %s",
                tracked_item_id,
                refusal,
            )

    async def _shut_item(self, tracked_item_id: int) -> int | None:
        """The item's GitHub id, where its row says its thread is shut, and None anywhere else."""
        async with self._sessionmaker() as session:
            found = await TrackedItemStore(session).get_with_its_server(tracked_item_id)
        if found is None or found[0].discord_thread_locked is not True:
            return None
        return found[0].github_object_id
