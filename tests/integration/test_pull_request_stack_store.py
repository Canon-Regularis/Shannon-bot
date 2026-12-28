"""What the merge stack store reads and writes. Issue #289.

The block never asks for a view of an item that is not there, and the reconcile asks about no
stacks at all only for a pull request whose payload and row name none, where the answers are
empty. Those paths are pinned here, with the two rules every write leans on: each one raises the
revision, and what a block shows is never lowered.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shannon.db.models import Repository, TrackedItem
from shannon.db.stores.pull_request_stacks import PullRequestStackStore
from shannon.domain.enums import ObjectType
from shannon.domain.stacks import Neighbour, Place

pytestmark = pytest.mark.integration


async def a_pull_request(session: AsyncSession, repository: Repository, number: int) -> int:
    item = TrackedItem(
        repository_id=repository.id,
        github_object_id=800_000 + number,
        github_object_type=ObjectType.PR,
        github_object_number=number,
        github_url=f"https://github.com/o/r/pull/{number}",
        title=f"Layer {number}",
        github_state="open",
        discord_thread_id=7000 + number,
    )
    session.add(item)
    await session.commit()
    return item.id


async def another_repository(session: AsyncSession) -> Repository:
    other = Repository(
        github_repo_id=999, repo_name="o/other", repo_url="https://x", discord_guild_id=2
    )
    session.add(other)
    await session.commit()
    return other


async def the_counters(session: AsyncSession, tracked_item_id: int) -> tuple[int, int]:
    session.expire_all()
    found = (
        await session.execute(
            select(TrackedItem.stack_revision, TrackedItem.stack_shown_revision).where(
                TrackedItem.id == tracked_item_id
            )
        )
    ).one()
    return found[0], found[1]


class TestReading:
    async def test_no_stacks_and_no_numbers_read_nothing(
        self, db_session: AsyncSession, registered: Repository
    ) -> None:
        placed = await a_pull_request(db_session, registered, 1)
        store = PullRequestStackStore(db_session)
        await store.remember(placed, Place(42, 1, 1), 0)

        assert await store.in_stacks(repository_id=registered.id, stacks=[]) == []
        assert await store.by_numbers(repository_id=registered.id, numbers=[]) == []

    async def test_every_block_behind_its_row_is_owed_whatever_it_is_in(
        self, db_session: AsyncSession, registered: Repository
    ) -> None:
        """One that left a stack is in none, and its block still shows the one it left; one in a
        chain and one in a GitHub stack are paid by the same delivery."""
        gone = await a_pull_request(db_session, registered, 1)
        await a_pull_request(db_session, registered, 2)
        native = await a_pull_request(db_session, registered, 3)
        chained = await a_pull_request(db_session, registered, 4)
        shown = await a_pull_request(db_session, registered, 5)
        store = PullRequestStackStore(db_session)
        await store.remember(gone, Place(42, 1, 1), 0)
        await store.mark_shown(gone, 1)
        await store.forget(gone, 1)
        await store.remember(native, Place(7, 1, 1), 0)
        await store.remember(chained, Place(4, 1, 1, native=False), 0)
        await store.remember(shown, Place(7, 1, 1), 0)
        await store.mark_shown(shown, 1)
        away = await a_pull_request(db_session, await another_repository(db_session), 6)
        await store.remember(away, Place(7, 1, 1), 0)

        owed = await store.owed(repository_id=registered.id)

        assert [layer.tracked_item_id for layer in owed] == [gone, native, chained]

    async def test_an_item_that_is_not_there_has_no_view(self, db_session: AsyncSession) -> None:
        assert await PullRequestStackStore(db_session).view_of(999_999) == (None, 0)

    async def test_one_in_no_stack_has_no_view_and_says_its_revision(
        self, db_session: AsyncSession, registered: Repository
    ) -> None:
        item = await a_pull_request(db_session, registered, 1)
        store = PullRequestStackStore(db_session)
        await store.remember(item, Place(42, 1, 1), 0)
        await store.forget(item, 1)

        assert await store.view_of(item) == (None, 2)

    async def test_the_view_links_the_other_layers(
        self, db_session: AsyncSession, registered: Repository
    ) -> None:
        one = await a_pull_request(db_session, registered, 1)
        two = await a_pull_request(db_session, registered, 2)
        store = PullRequestStackStore(db_session)
        await store.remember(one, Place(42, 1, 2), 0)
        await store.remember(two, Place(42, 2, 2), 0)

        view, revision = await store.view_of(one)

        assert view is not None
        assert view.others == (Neighbour(2, 2, 7002),)
        assert revision == 1


class TestWriting:
    async def test_the_newest_stack_delivery_is_only_ever_raised(
        self, db_session: AsyncSession, registered: Repository
    ) -> None:
        """Ordered by GitHub's time and then the queue's number, as `is_superseded` orders them."""
        item = await a_pull_request(db_session, registered, 1)
        store = PullRequestStackStore(db_session)
        early = datetime(2026, 10, 7, 12, 0, tzinfo=UTC)
        late = datetime(2026, 10, 7, 13, 0, tzinfo=UTC)

        async def noted() -> tuple[datetime | None, int | None]:
            layer = await store.get(item)
            assert layer is not None
            return layer.payload_updated_at, layer.payload_delivery_id

        await store.heard(item, updated_at=late, delivery_id=5, names_stack=False)
        assert await noted() == (late, 5)
        await store.heard(item, updated_at=early, delivery_id=9, names_stack=False)
        assert await noted() == (late, 5)
        await store.heard(item, updated_at=late, delivery_id=4, names_stack=False)
        assert await noted() == (late, 5)
        await store.heard(item, updated_at=late, delivery_id=6, names_stack=False)
        assert await noted() == (late, 6)
        # Nothing in a block shows it, so no redraw is owed for it.
        assert await the_counters(db_session, item) == (0, 0)

    async def test_a_touch_owes_a_redraw_and_moves_nothing(
        self, db_session: AsyncSession, registered: Repository
    ) -> None:
        item = await a_pull_request(db_session, registered, 1)
        repository_id = registered.id
        store = PullRequestStackStore(db_session)
        await store.remember(item, Place(42, 1, 1), 0)

        await store.touch(item, 1)
        await db_session.commit()

        assert await the_counters(db_session, item) == (2, 0)
        layer = await store.get(item)
        assert layer is not None
        assert layer.place == Place(42, 1, 1)
        owed = await store.owed(repository_id=repository_id)
        assert [row.tracked_item_id for row in owed] == [item]

    async def test_an_unlisted_layer_keeps_its_place_out_of_the_other_blocks(
        self, db_session: AsyncSession, registered: Repository
    ) -> None:
        one = await a_pull_request(db_session, registered, 1)
        two = await a_pull_request(db_session, registered, 2)
        store = PullRequestStackStore(db_session)
        await store.remember(one, Place(42, 1, 2), 0)
        await store.remember(two, Place(42, 2, 2), 0)

        assert await store.unlist(two, 1)
        await db_session.commit()

        layer = await store.get(two)
        assert layer is not None
        assert (layer.place, layer.listed, layer.revision) == (Place(42, 2, 2), False, 2)
        view, _ = await store.view_of(one)
        assert view is not None
        assert view.others == ()

    async def test_a_layer_placed_again_is_listed_again(
        self, db_session: AsyncSession, registered: Repository
    ) -> None:
        item = await a_pull_request(db_session, registered, 1)
        store = PullRequestStackStore(db_session)
        await store.remember(item, Place(42, 1, 1), 0)
        await store.unlist(item, 1)

        await store.remember(item, Place(42, 1, 1), 2)
        await db_session.commit()

        layer = await store.get(item)
        assert layer is not None
        assert layer.listed

    async def test_what_a_block_shows_is_never_lowered(
        self, db_session: AsyncSession, registered: Repository
    ) -> None:
        """A slow redraw of an older revision finishing last must not look like a debt paid."""
        item = await a_pull_request(db_session, registered, 1)
        repository_id = registered.id
        store = PullRequestStackStore(db_session)
        for revision in range(3):
            await store.touch(item, revision)

        await store.mark_shown(item, 3)
        await store.mark_shown(item, 1)
        await db_session.commit()

        assert await the_counters(db_session, item) == (3, 3)
        assert await store.owed(repository_id=repository_id) == []

    async def test_a_write_over_a_revision_somebody_else_moved_on_writes_nothing(
        self, db_session: AsyncSession, registered: Repository
    ) -> None:
        """A row with no place is under no stack's lock: two reconciles can both have read it."""
        item = await a_pull_request(db_session, registered, 1)
        store = PullRequestStackStore(db_session)
        assert await store.remember(item, Place(42, 1, 1), 0)

        assert not await store.remember(item, Place(43, 1, 1), 0)
        assert not await store.forget(item, 0)
        assert not await store.touch(item, 0)
        assert not await store.unlist(item, 0)
        await db_session.commit()

        layer = await store.get(item)
        assert layer is not None
        assert (layer.place, layer.revision, layer.listed) == (Place(42, 1, 1), 1, True)

    async def test_each_write_notes_the_thread_its_plan_read(
        self, db_session: AsyncSession, registered: Repository
    ) -> None:
        """And a layer out of every stack is seen in none."""
        item = await a_pull_request(db_session, registered, 1)
        store = PullRequestStackStore(db_session)

        async def seen() -> int | None:
            await db_session.commit()
            layer = await store.get(item)
            assert layer is not None
            return layer.thread_seen

        await store.remember(item, Place(42, 1, 1), 0, seen=11)
        assert await seen() == 11
        await store.touch(item, 1, seen=12)
        assert await seen() == 12
        await store.unlist(item, 2, seen=13)
        assert await seen() == 13
        await store.forget(item, 3)
        assert await seen() is None

    async def test_only_a_written_place_moves_what_its_lines_are_keyed_on(
        self, db_session: AsyncSession, registered: Repository
    ) -> None:
        """A redraw owed, or a layer left out of the blocks, leaves it; a place written or
        forgotten moves it."""
        item = await a_pull_request(db_session, registered, 1)
        store = PullRequestStackStore(db_session)

        async def keyed_on() -> int:
            await db_session.commit()
            layer = await store.get(item)
            assert layer is not None
            return layer.place_revision

        await store.remember(item, Place(42, 1, 1), 0)
        assert await keyed_on() == 1
        await store.touch(item, 1)
        await store.unlist(item, 2)
        assert await keyed_on() == 1
        await store.forget(item, 3)
        assert await keyed_on() == 2


class TestWhoseABranchIs:
    async def _on(self, session: AsyncSession, item: int, **fields: object) -> None:
        await session.execute(update(TrackedItem).where(TrackedItem.id == item).values(**fields))
        await session.commit()

    async def test_the_open_pull_request_from_it_where_one_alone_is(
        self, db_session: AsyncSession, registered: Repository
    ) -> None:
        one = await a_pull_request(db_session, registered, 1)
        two = await a_pull_request(db_session, registered, 2)
        repository_id = registered.id
        store = PullRequestStackStore(db_session)

        async def owner(besides: int = 0) -> int | None:
            found = await store.open_owner(
                repository_id=repository_id, branch="shared", besides=besides
            )
            return None if found is None else found.number

        assert await owner() is None
        await self._on(db_session, one, pr_head_ref="shared")
        assert await owner() == 1
        assert await owner(besides=one) is None
        await self._on(db_session, two, pr_head_ref="shared")
        assert await owner() is None
        await self._on(db_session, two, github_state="merged")
        assert await owner() == 1

    async def test_never_another_repository_s(
        self, db_session: AsyncSession, registered: Repository
    ) -> None:
        """The two may be in two servers, and the merge would be told in the wrong one."""
        repository_id = registered.id
        away = await a_pull_request(db_session, await another_repository(db_session), 1)
        await self._on(db_session, away, pr_head_ref="shared")

        found = await PullRequestStackStore(db_session).open_owner(
            repository_id=repository_id, branch="shared", besides=0
        )

        assert found is None
