"""Every writer that locks several tracked items in one transaction takes them in id order.

Issue #307. `hold_the_board` and `hold_every_item` (#273) take their rows in id order. A writer
that takes the same rows in any other order can hold one while waiting on another that a link or
an unregistration holds while waiting on the first, and Postgres breaks that by failing one of
them. A failed `forget_channel` is never tried again.

Each test holds the lowest-id row, starts the writer, and waits until it is blocked. While it waits,
a higher-id row must still be free: a writer in id order has not reached it yet, and one in any
other order has already taken it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shannon.db.models import Repository, TrackedItem
from shannon.db.stores.thread_pointers import ThreadPointerStore
from shannon.db.stores.tracked_items import TrackedItemStore
from shannon.domain.enums import ObjectType, Priority, Status
from tests.support.db import blocked_on_a_row

pytestmark = pytest.mark.integration

CHANNEL = 4242


async def two_items(session: AsyncSession, repository: Repository) -> tuple[int, int]:
    """Two items in one repository, with threads in one channel: the lower id, then the higher."""
    rows = [
        TrackedItem(
            repository_id=repository.id,
            github_object_id=900_000 + number,
            github_object_type=ObjectType.ISSUE,
            github_object_number=number,
            github_url=f"https://github.com/acme/widget/issues/{number}",
            title=f"Issue {number}",
            github_state="open",
            status=Status.BACKLOG,
            priority=Priority.UNSET,
            discord_thread_id=700_000 + number,
            discord_channel_id=CHANNEL,
        )
        for number in (1, 2)
    ]
    session.add_all(rows)
    await session.commit()
    low, high = sorted(row.id for row in rows)
    return low, high


async def the_writer_never_holds_the_higher_row_while_waiting_on_the_lower(
    sessionmaker: async_sessionmaker[AsyncSession],
    low: int,
    high: int,
    write: Callable[[AsyncSession], Awaitable[object]],
) -> None:
    async def writing() -> None:
        async with sessionmaker() as session, session.begin():
            await write(session)

    async with sessionmaker() as holding:
        await holding.begin()
        await holding.execute(select(TrackedItem.id).where(TrackedItem.id == low).with_for_update())
        writer = asyncio.create_task(writing())
        try:
            await blocked_on_a_row(sessionmaker, writer)

            # Raises LockNotAvailable if the writer took the higher row before reaching the
            # lower one, which is the order that deadlocks against the holds in id order.
            async with sessionmaker() as probing, probing.begin():
                await probing.execute(
                    text("SELECT id FROM tracked_items WHERE id = :id FOR UPDATE NOWAIT"),
                    {"id": high},
                )
        finally:
            await holding.commit()
            await writer


async def test_the_poll_writes_its_cards_in_id_order_not_the_boards(
    registered: Repository,
    db_session: AsyncSession,
    db_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    """The board lists the higher id's card first, which is the order that deadlocks."""
    low, high = await two_items(db_session, registered)
    board_order = {high: 74_106_002, low: 74_106_001}

    await the_writer_never_holds_the_higher_row_while_waiting_on_the_lower(
        db_sessionmaker,
        low,
        high,
        lambda session: TrackedItemStore(session).remember_cards(board_order),
    )

    db_session.expire_all()
    cards = dict(
        (await db_session.execute(select(TrackedItem.id, TrackedItem.project_item_id))).all()
    )
    assert cards == {low: 74_106_001, high: 74_106_002}


async def test_a_deleted_channel_takes_its_rows_in_id_order(
    registered: Repository,
    db_session: AsyncSession,
    db_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    """Without the lock, the UPDATE takes rows in the order it finds them. Writing the lower row
    gives it a new version after the higher one, so it is found last."""
    low, high = await two_items(db_session, registered)
    # An indexed column, so the write is not HOT and the channel's index also finds the new
    # version after the higher row, whichever scan the planner picks.
    await db_session.execute(
        update(TrackedItem).where(TrackedItem.id == low).values(discord_thread_id=799_999)
    )
    await db_session.commit()

    await the_writer_never_holds_the_higher_row_while_waiting_on_the_lower(
        db_sessionmaker,
        low,
        high,
        lambda session: ThreadPointerStore(session).forget_channel(CHANNEL),
    )

    db_session.expire_all()
    threads = (await db_session.scalars(select(TrackedItem.discord_thread_id))).all()
    assert threads == [None, None]
