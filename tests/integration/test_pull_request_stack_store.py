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
from shannon.domain.stacks import Neighbour, Place, StackLayer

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

    @pytest.mark.parametrize("native", [True, False])
    async def test_the_merged_ones_below_are_found_bottom_first(
        self, db_session: AsyncSession, registered: Repository, native: bool
    ) -> None:
        """Issue #349. Not one that is open or closed, above, or in what only shares the number."""
        store = PullRequestStackStore(db_session)
        elsewhere = await another_repository(db_session)
        rows = [
            (registered, 3, Place(1, 2, 6, native), "merged"),
            (registered, 4, Place(1, 1, 6, native), "merged"),
            (registered, 5, Place(1, 3, 6, native), "open"),
            (registered, 6, Place(1, 4, 6, native), "closed"),
            (registered, 7, Place(1, 5, 6, native), "open"),
            (registered, 8, Place(1, 6, 6, native), "merged"),
            (registered, 9, Place(1, 1, 6, not native), "merged"),
            (registered, 10, Place(2, 1, 6, native), "merged"),
            (elsewhere, 11, Place(1, 1, 6, native), "merged"),
            # The same number and place as one here that is in nothing.
            (elsewhere, 12, Place(1, 6, 6, native), "open"),
        ]
        for repository, number, place, state in rows:
            item = await a_pull_request(db_session, repository, number)
            await store.remember(item, place, 0)
            await db_session.execute(
                update(TrackedItem).where(TrackedItem.id == item).values(github_state=state)
            )
        await a_pull_request(db_session, registered, 12)

        async def below(number: int) -> list[int]:
            return await store.merged_below(github_repo_id=registered.github_repo_id, number=number)

        assert await below(7) == [4, 3]
        assert await below(4) == []
        assert await below(12) == []
        assert await below(99) == []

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

    async def test_a_chain_never_moves_what_its_lines_are_keyed_on(
        self, db_session: AsyncSession, registered: Repository
    ) -> None:
        """A stack's line may be posted and not written yet when a chain is written over the row.
        The retry has to find the same key, or it says the line a second time."""
        item = await a_pull_request(db_session, registered, 1)
        store = PullRequestStackStore(db_session)

        assert await store.remember(item, Place(1, 1, 2, native=False), 0)
        assert await store.forget(item, 1)
        await db_session.commit()

        layer = await store.get(item)
        assert layer is not None
        assert (layer.revision, layer.place_revision) == (2, 0)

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


class TestTheRowsChainsAreMadeOf:
    """`chain_rows` reads what `domain/chains.py` needs and leaves the rest of the repository."""

    async def _rows(
        self,
        session: AsyncSession,
        repository: Repository,
        *rows: tuple[int, dict[str, object]],
        delivered: int,
    ) -> dict[int, StackLayer]:
        ids: dict[int, int] = {}
        for number, fields in rows:
            ids[number] = await a_pull_request(session, repository, number)
            named = {"pr_head_ref": f"feat-{number}", "pr_base_ref": "main", **fields}
            await session.execute(
                update(TrackedItem).where(TrackedItem.id == ids[number]).values(**named)
            )
        await session.commit()
        found = await PullRequestStackStore(session).chain_rows(
            repository_id=repository.id, tracked_item_id=ids[delivered], default_branch="main"
        )
        assert len(found) == len({row.number for row in found})
        return {row.number: row for row in found}

    async def test_both_ends_of_a_link_and_the_delivered_one(
        self, db_session: AsyncSession, registered: Repository
    ) -> None:
        found = await self._rows(
            db_session,
            registered,
            (1, {}),
            (2, {"pr_base_ref": "feat-1"}),
            (3, {}),
            (4, {}),
            delivered=4,
        )

        assert sorted(found) == [1, 2, 4]
        assert (found[2].base_ref, found[2].head_ref) == ("feat-1", "feat-2")

    async def test_nobody_for_the_default_branch(
        self, db_session: AsyncSession, registered: Repository
    ) -> None:
        """`main` into `production` would bring in every pull request in the repository."""
        found = await self._rows(
            db_session,
            registered,
            (1, {"pr_head_ref": "main", "pr_base_ref": "production"}),
            (2, {}),
            (3, {}),
            delivered=3,
        )

        assert sorted(found) == [3]

    async def test_a_chain_whole_while_a_layer_is_open_and_the_delivered_one_s_always(
        self, db_session: AsyncSession, registered: Repository
    ) -> None:
        def at(chain: int, position: int, state: str) -> dict[str, object]:
            return {
                "stack_number": chain,
                "stack_position": position,
                "stack_size": 2,
                "stack_native": False,
                "github_state": state,
            }

        found = await self._rows(
            db_session,
            registered,
            (1, at(1, 1, "merged")),
            (2, at(1, 2, "open")),
            (3, at(3, 1, "merged")),
            (4, at(3, 2, "merged")),
            (5, at(5, 1, "merged")),
            (6, at(5, 2, "merged")),
            delivered=4,
        )

        assert sorted(found) == [1, 2, 3, 4]

    async def test_an_open_layer_of_a_github_stack_only_as_a_branch_s_owner(
        self, db_session: AsyncSession, registered: Repository
    ) -> None:
        native = {"stack_position": 1, "stack_size": 1, "stack_native": True}
        found = await self._rows(
            db_session,
            registered,
            (1, {**native, "stack_number": 42}),
            (2, {"pr_base_ref": "feat-1"}),
            (3, {**native, "stack_number": 43}),
            (4, {}),
            delivered=4,
        )

        assert sorted(found) == [1, 2, 4]
        assert found[1].place == Place(42, 1, 1)

    async def test_the_open_owner_of_what_a_merged_layer_went_into(
        self, db_session: AsyncSession, registered: Repository
    ) -> None:
        """Without it, the layer above the merged one would be told nothing open is below."""
        chain = {"stack_number": 2, "stack_size": 2, "stack_native": False}
        found = await self._rows(
            db_session,
            registered,
            (1, {}),
            (
                2,
                {
                    **chain,
                    "stack_position": 1,
                    "pr_base_ref": "feat-1",
                    "github_state": "merged",
                },
            ),
            (3, {**chain, "stack_position": 2, "pr_base_ref": "feat-2"}),
            delivered=3,
        )

        assert sorted(found) == [1, 2, 3]

    async def test_the_closed_owner_of_a_branch_only_for_a_layer_of_a_live_chain(
        self, db_session: AsyncSession, registered: Repository
    ) -> None:
        """#3 went into the branch of #2, which then closed. #6 is in no chain, and the chain from
        #8 has nothing open in it, so whose branch either is on makes no difference."""
        chain = {"stack_size": 2, "stack_native": False}
        found = await self._rows(
            db_session,
            registered,
            (1, {"pr_base_ref": "feat-2", "github_state": "merged"}),
            (2, {"github_state": "closed"}),
            (
                3,
                {
                    **chain,
                    "stack_number": 3,
                    "stack_position": 1,
                    "pr_base_ref": "feat-2",
                    "github_state": "merged",
                },
            ),
            (4, {**chain, "stack_number": 3, "stack_position": 2, "pr_base_ref": "feat-2"}),
            (5, {"github_state": "closed"}),
            (6, {"pr_base_ref": "feat-5"}),
            (7, {"github_state": "closed"}),
            (
                8,
                {
                    **chain,
                    "stack_number": 8,
                    "stack_position": 1,
                    "pr_base_ref": "feat-7",
                    "github_state": "merged",
                },
            ),
            delivered=4,
        )

        assert sorted(found) == [2, 3, 4]
        assert found[2].merged_before == 1

    async def test_with_the_layers_of_that_owner_s_own_chain(
        self, db_session: AsyncSession, registered: Repository
    ) -> None:
        """#6 went into #7's branch. Unread, it would count as work from outside the two chains,
        and #10 would be told nothing below it is open or closed."""

        def at(chain: int, position: int, base: str, state: str) -> dict[str, object]:
            return {
                "stack_number": chain,
                "stack_position": position,
                "stack_size": 2,
                "stack_native": False,
                "pr_base_ref": base,
                "github_state": state,
            }

        found = await self._rows(
            db_session,
            registered,
            (6, at(7, 2, "feat-7", "merged")),
            (7, at(7, 1, "main", "closed")),
            (9, at(9, 1, "feat-7", "merged")),
            (10, at(9, 2, "feat-7", "open")),
            (20, at(20, 1, "main", "merged")),
            (21, at(20, 2, "feat-20", "merged")),
            delivered=9,
        )

        assert sorted(found) == [6, 7, 9, 10]

    async def test_a_branch_a_lower_numbered_one_merged_into_was_in_use(
        self, db_session: AsyncSession, registered: Repository
    ) -> None:
        """Not one that a later pull request merged into, which is a chain from the top down, nor
        one that a lower-numbered pull request still open targets."""
        found = await self._rows(
            db_session,
            registered,
            (1, {"pr_base_ref": "develop", "github_state": "merged"}),
            (2, {"pr_head_ref": "develop"}),
            (3, {"pr_base_ref": "develop"}),
            (4, {}),
            (5, {"pr_base_ref": "feat-4"}),
            (6, {"pr_base_ref": "feat-4", "github_state": "merged"}),
            (7, {"pr_base_ref": "feat-8"}),
            (8, {}),
            delivered=3,
        )

        assert {number: row.merged_before for number, row in found.items()} == {
            2: 1,
            3: 0,
            4: 0,
            5: 0,
            7: 0,
            8: 0,
        }

    async def test_another_repository_s_are_never_read(
        self, db_session: AsyncSession, registered: Repository
    ) -> None:
        """Nor is a merge there one into this repository's branch of that name, and a chain of the
        same name there is another chain."""
        other = await another_repository(db_session)
        chain = {"stack_number": 3, "stack_size": 2, "stack_native": False}
        for number, values in (
            (50, {"pr_head_ref": "feat-50"}),
            (1, {"pr_base_ref": "feat-3", "github_state": "merged"}),
            (60, {**chain, "stack_position": 1}),
        ):
            away = await a_pull_request(db_session, other, number)
            await db_session.execute(
                update(TrackedItem).where(TrackedItem.id == away).values(**values)
            )

        found = await self._rows(
            db_session,
            registered,
            (2, {"pr_base_ref": "feat-50"}),
            (3, {**chain, "stack_position": 1}),
            (4, {**chain, "stack_position": 2}),
            delivered=3,
        )

        assert sorted(found) == [3, 4]
        assert found[3].merged_before == 0
