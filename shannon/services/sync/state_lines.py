"""Saying out loud that an item closed, merged or reopened."""

from __future__ import annotations

import logging
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shannon.db.stores.pull_request_stacks import PullRequestStackStore
from shannon.db.stores.tracked_items import TrackedItemStore
from shannon.discord_bot.panels import Panel
from shannon.domain.enums import StateChange
from shannon.domain.state_changes import merged_into, state_change_of
from shannon.domain.tracking import TrackedEvent
from shannon.services.sync.announcements import Arrival, ClaimedLine, PostsAndKnowsItsServers
from shannon.services.sync.shutting import KeepsThreadsShut

logger = logging.getLogger(__name__)


class Renderer(Protocol):
    """The words, which are the one thing this does not decide.

    A protocol rather than a `Callable` alias, because all but the first are keyword only and a
    `Callable` cannot say so. The disagreement would show up nowhere until a TypeError inside a
    Discord phase failed the delivery, on every retry.
    """

    def __call__(
        self,
        change: StateChange,
        *,
        shut: bool,
        refused: bool = False,
        into: str = "",
        parent: int | None = None,
        parent_thread_id: int | None = None,
    ) -> Panel: ...


class StateLine:
    """Posts a header into an item's thread when the item closes, merges or reopens.

    Discord says nothing when a block is rewritten or a thread is shut, and command replies here
    are ephemeral, so otherwise an item could close and shut the discussion under it unseen.
    """

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        threads: PostsAndKnowsItsServers,
        *,
        render: Renderer,
        shut_again: KeepsThreadsShut,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._line = ClaimedLine(sessionmaker, threads, shut_again)
        self._render = render

    async def say(self, arrival: Arrival) -> None:
        """Announce the move, unless the item has moved on from what this delivery says.

        The gate is the row rather than the sync's outcome, which matters in three cases. A close
        overtaken by a reopen that landed first would announce a close under a block reading Open.
        A close superseded by a later `edited` delivery carrying `closed` would lose its line for
        good, because an `edited` is not a state move and a closed item sends no further events.
        A retry of a delivery whose post failed finds the row already carrying its own state, so
        the line it is owed is still said. What is left is the window between this read and the
        post, which costs at most one surplus line under a block that is correct.
        """
        change = state_change_of(arrival.action, arrival.snapshot)
        if change is None:
            return

        told = arrival.tracking.wants(TrackedEvent.STATE)
        if not told and not arrival.shut_refused:
            # Issue #163. Only the header goes: the sync has shut or reopened the thread by now,
            # and that follows the item whatever its thread asked to be told.
            logger.info(
                "the thread of tracked item %s has state off, so %s goes unsaid",
                arrival.tracked_item_id,
                change,
            )
            return

        into, parent = "", None
        async with self._sessionmaker() as session:
            item = await TrackedItemStore(session).get_by_id(arrival.tracked_item_id)
            if item is not None and change is StateChange.MERGED:
                # Issue #289. A merge into another pull request's branch has not landed, so the
                # header names the branch and whose it is.
                into = merged_into(arrival.snapshot, native=item.stack_native is True)
                if into:
                    parent = await PullRequestStackStore(session).open_owner(
                        repository_id=item.repository_id, branch=into, besides=item.id
                    )

        # The row cannot be missing here, since the delivery only reached a thread by way of
        # it. Checked anyway, because the cost of being wrong is an attribute read on None inside
        # a Discord call.
        if item is None or item.github_state != arrival.snapshot.display_state:
            logger.info(
                "tracked item %s is not %s any more, so nothing is said about it",
                arrival.tracked_item_id,
                arrival.snapshot.display_state,
            )
            return

        shut = item.discord_thread_locked is True
        if not told and (shut or change is StateChange.REOPENED):
            # Told anyway only to say that Discord would not let this bot shut the thread. This
            # header is the only place that shows, and a closed item's thread left open needs
            # somebody to grant a permission, which is not news a thread can turn off. A reopen,
            # or a thread the row already calls shut, shows no refusal, so it would be news.
            logger.info(
                "the thread of tracked item %s has state off, so %s goes unsaid",
                arrival.tracked_item_id,
                change,
            )
            return

        await self._line.say_once(
            tracked_item_id=arrival.tracked_item_id,
            thread_id=arrival.thread_id,
            guild_id=arrival.guild_id,
            note_key=f"state:{arrival.arrived}",
            panel=self._render(
                change,
                shut=shut,
                refused=arrival.shut_refused,
                into=into,
                parent=parent.number if parent is not None else None,
                parent_thread_id=parent.thread_id if parent is not None else None,
            ),
        )
