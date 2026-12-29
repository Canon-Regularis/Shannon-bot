"""Where tracked pull requests sit in their merge stacks. Issue #289."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import replace
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, Select, and_, case, func, or_, select, union, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from shannon.db.models import Repository, TrackedItem
from shannon.domain.enums import ObjectType
from shannon.domain.stacks import Place, StackLayer, StackView, view
from shannon.domain.tracking import Tracking


def _layers() -> Select[TrackedItem, int]:
    return (
        select(TrackedItem, Repository.discord_guild_id)
        .join(Repository, Repository.id == TrackedItem.repository_id)
        .where(TrackedItem.github_object_type == ObjectType.PR)
        .order_by(TrackedItem.id)
    )


def _layer(item: TrackedItem, guild_id: int | None) -> StackLayer:
    place = None
    if (
        item.stack_number is not None
        and item.stack_position is not None
        and item.stack_size is not None
        and item.stack_native is not None
    ):
        place = Place(item.stack_number, item.stack_position, item.stack_size, item.stack_native)
    return StackLayer(
        tracked_item_id=item.id,
        repository_id=item.repository_id,
        number=item.github_object_number,
        state=item.github_state,
        thread_id=item.discord_thread_id,
        guild_id=guild_id,
        tracking=Tracking.of(item.tracking),
        place=place,
        base_ref=item.pr_base_ref or "",
        head_ref=item.pr_head_ref or "",
        names_stack=item.pr_names_stack is True,
        revision=item.stack_revision,
        shown_revision=item.stack_shown_revision,
        place_revision=item.stack_place_revision,
        listed=item.stack_listed,
        thread_seen=item.stack_thread_seen,
        payload_updated_at=item.stack_payload_updated_at,
        payload_delivery_id=item.stack_payload_delivery_id,
    )


class PullRequestStackStore:
    """Reads and writes a pull request's place in a stack. Never commits.

    Every read answers frozen `StackLayer`s, so nothing a caller holds is tied to this session.
    Only the stack reconcile writes a place, under the stack's own lock or the one lock a
    repository's chains share, which is what keeps two reconciles of one stack from each writing
    down what their own answer showed. `mark_shown` is
    the one write made after that lock is let go of, and is safe there only because it never
    lowers what it holds.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, tracked_item_id: int) -> StackLayer | None:
        found = (
            await self._session.execute(_layers().where(TrackedItem.id == tracked_item_id))
        ).first()
        return None if found is None else _layer(found[0], found[1])

    async def in_stacks(self, *, repository_id: int, stacks: Collection[int]) -> list[StackLayer]:
        """Every pull request written down as a layer of one of these GitHub stacks."""
        if not stacks:
            return []
        rows = await self._session.execute(
            _layers().where(
                TrackedItem.repository_id == repository_id,
                TrackedItem.stack_native.is_(True),
                TrackedItem.stack_number.in_(stacks),
            )
        )
        return [_layer(row[0], row[1]) for row in rows]

    async def by_numbers(self, *, repository_id: int, numbers: Collection[int]) -> list[StackLayer]:
        """The tracked pull requests among these numbers. An untracked one is simply missing."""
        if not numbers:
            return []
        rows = await self._session.execute(
            _layers().where(
                TrackedItem.repository_id == repository_id,
                TrackedItem.github_object_number.in_(numbers),
            )
        )
        return [_layer(row[0], row[1]) for row in rows]

    async def merged_below(self, *, github_repo_id: int, number: int) -> list[int]:
        """The merged pull requests below this one in its chain or stack, the bottom one first.

        Merged alone: one that closed has not landed, and one still open is on this one's base."""
        mine = aliased(TrackedItem)
        found = await self._session.scalars(
            select(TrackedItem.github_object_number)
            .join(Repository, Repository.id == TrackedItem.repository_id)
            .join(
                mine,
                and_(
                    mine.repository_id == TrackedItem.repository_id,
                    mine.stack_number == TrackedItem.stack_number,
                    mine.stack_native == TrackedItem.stack_native,
                    mine.stack_position > TrackedItem.stack_position,
                ),
            )
            .where(
                Repository.github_repo_id == github_repo_id,
                mine.github_object_type == ObjectType.PR,
                mine.github_object_number == number,
                TrackedItem.github_state == "merged",
            )
            .order_by(TrackedItem.stack_position, TrackedItem.id)
        )
        return list(found)

    async def open_owner(
        self, *, repository_id: int, branch: str, besides: int
    ) -> StackLayer | None:
        """The open pull request from this branch, where one alone is. `besides` is the pull
        request asking, by its row. Two may share a branch, onto two bases, and then the branch is
        not one's rather than the other's."""
        rows = (
            await self._session.execute(
                _layers()
                .where(
                    TrackedItem.repository_id == repository_id,
                    TrackedItem.pr_head_ref == branch,
                    TrackedItem.github_state == "open",
                    TrackedItem.id != besides,
                )
                .limit(2)
            )
        ).all()
        return _layer(rows[0][0], rows[0][1]) if len(rows) == 1 else None

    async def chain_rows(
        self, *, repository_id: int, tracked_item_id: int, default_branch: str
    ) -> list[StackLayer]:
        """Every row the repository's chains are worked out from, by `domain/chains.py`.

        - Each chain written down that has an open layer, and the delivered pull request's own
          whether it has one or not, with every layer in them.
        - Each open pull request on the branch of another, whether either is in a chain yet.
        - Each open pull request from a branch that one of those targets. One in a GitHub stack
          too: it is in no chain, but shows whose the branch is. For a layer of those chains, a
          finished one as well, with its own chain: its branch may have been closed under the
          layer.

        The default branch is nobody's, though a pull request from it into another branch is open
        in many repositories: with it, every pull request in one would be read. `merged_before` is
        filled in here, for those that have not merged.
        """
        item, other = TrackedItem, aliased(TrackedItem)

        def pulls(of: type[TrackedItem]) -> tuple[ColumnElement[bool], ...]:
            return of.repository_id == repository_id, of.github_object_type == ObjectType.PR

        def in_a_chain(of: type[TrackedItem], numbers: Select[Any]) -> ColumnElement[bool]:
            return and_(of.stack_native.is_(False), of.stack_number.in_(numbers))

        # Looked up in lists, never joined: a repository that works on `develop` has thousands of
        # pull requests into it and hundreds from it, and a join pairs every one with every other.
        is_open = item.github_state == "open"
        live = select(other.stack_number).where(
            *pulls(other),
            other.stack_native.is_(False),
            or_(other.github_state == "open", other.id == tracked_item_id),
        )
        heads = select(other.pr_head_ref).where(
            *pulls(other), other.github_state == "open", other.pr_head_ref != default_branch
        )
        bases = select(other.pr_base_ref).where(
            *pulls(other), or_(other.github_state == "open", other.stack_native.is_(False))
        )
        # The branches the layers of the live chains are on, whoever's they are and in what state.
        under = select(other.pr_base_ref).where(
            *pulls(other), in_a_chain(other, live), other.pr_base_ref != default_branch
        )
        owning = select(other.stack_number).where(
            *pulls(other), other.stack_native.is_(False), other.pr_head_ref.in_(under)
        )
        wanted = union(
            select(item.id).where(*pulls(item), item.id == tracked_item_id),
            select(item.id).where(*pulls(item), in_a_chain(item, live)),
            select(item.id).where(*pulls(item), in_a_chain(item, owning)),
            select(item.id).where(*pulls(item), is_open, item.pr_base_ref.in_(heads)),
            select(item.id).where(
                *pulls(item),
                is_open,
                item.pr_head_ref.in_(bases),
                item.pr_head_ref != default_branch,
            ),
            select(item.id).where(*pulls(item), item.pr_head_ref.in_(under)),
        ).cte("wanted")
        mine = aliased(TrackedItem)
        before = (
            select(mine.id, func.count().label("merged"))
            .join(
                other,
                and_(
                    other.pr_base_ref == mine.pr_head_ref,
                    other.github_object_number < mine.github_object_number,
                ),
            )
            .where(
                mine.id.in_(select(wanted.c.id)),
                mine.github_state != "merged",
                *pulls(other),
                other.github_state == "merged",
            )
            .group_by(mine.id)
            .subquery()
        )
        rows = await self._session.execute(
            _layers()
            .outerjoin(before, before.c.id == item.id)
            .add_columns(func.coalesce(before.c.merged, 0))
            .where(item.id.in_(select(wanted.c.id)))
        )
        return [replace(_layer(row[0], row[1]), merged_before=row[2]) for row in rows]

    async def remember(
        self, tracked_item_id: int, place: Place, expected: int, *, seen: int | None = None
    ) -> bool:
        """`seen` is the thread the caller's plan read this layer in, written down with the place,
        and likewise for `unlist` and `touch`.

        A place in a chain leaves `stack_place_revision` alone. A GitHub stack's line for this
        layer may be posted and not yet written, and its retry has to find the same key.
        """
        return await self._write(
            tracked_item_id,
            expected,
            stack_thread_seen=seen,
            stack_place_revision=TrackedItem.stack_place_revision + (1 if place.native else 0),
            stack_number=place.number,
            stack_position=place.position,
            stack_size=place.size,
            stack_native=place.native,
            stack_listed=True,
        )

    async def forget(self, tracked_item_id: int, expected: int) -> bool:
        return await self._write(
            tracked_item_id,
            expected,
            stack_number=None,
            stack_position=None,
            stack_size=None,
            stack_native=None,
            stack_listed=True,
            stack_thread_seen=None,
            stack_place_revision=TrackedItem.stack_place_revision
            + case((TrackedItem.stack_native.is_(True), 1), else_=0),
        )

    async def unlist(self, tracked_item_id: int, expected: int, *, seen: int | None = None) -> bool:
        """Its place is kept, and left out of the other layers' blocks until a list holds it."""
        return await self._write(
            tracked_item_id, expected, stack_listed=False, stack_thread_seen=seen
        )

    async def touch(self, tracked_item_id: int, expected: int, *, seen: int | None = None) -> bool:
        """Nothing about this layer's own place changed, but its block owes a redraw."""
        return await self._write(tracked_item_id, expected, stack_thread_seen=seen)

    async def heard(
        self, tracked_item_id: int, *, updated_at: datetime, delivery_id: int, names_stack: bool
    ) -> None:
        """A delivery of this pull request that reads its stack was worked through. Written only
        over an older one, ordered as `is_superseded` orders them: GitHub's update time, then the
        queue's number. Never lowered, so a delivery retried late leaves a newer one's in place.
        It raises no revision: nothing in a block shows it.

        `names_stack` is whether its payload named a GitHub stack. The sync writes that too, but
        not for a delivery a newer label or read overtook, which is still the newest that says."""
        at = TrackedItem.stack_payload_updated_at
        number = TrackedItem.stack_payload_delivery_id
        await self._session.execute(
            update(TrackedItem)
            .where(
                TrackedItem.id == tracked_item_id,
                or_(
                    at.is_(None),
                    at < updated_at,
                    and_(at == updated_at, or_(number.is_(None), number < delivery_id)),
                ),
            )
            .values(
                stack_payload_updated_at=updated_at,
                stack_payload_delivery_id=delivery_id,
                pr_names_stack=names_stack,
            )
            .execution_options(synchronize_session=False)
        )

    async def _write(self, tracked_item_id: int, expected: int, **values: object) -> bool:
        """Raise the revision and write, only over the revision the caller read. False where
        another writer got there first and nothing was written."""
        written = await self._session.scalar(
            update(TrackedItem)
            .where(TrackedItem.id == tracked_item_id, TrackedItem.stack_revision == expected)
            .values(stack_revision=TrackedItem.stack_revision + 1, **values)
            .returning(TrackedItem.id)
            .execution_options(synchronize_session=False)
        )
        return written is not None

    async def owed(self, *, repository_id: int) -> list[StackLayer]:
        """This repository's open rows whose block shows an older place than the row holds, or
        still shows one for a row in no stack any more.

        Whichever stack or chain they are in, so a redraw one delivery did not reach is paid by
        the next that comes, not only by one of the same stack. Only open ones with a thread: a
        merged layer's thread is shut and archived, and redrawing it would wake it for a link
        nobody is reading.
        """
        rows = await self._session.execute(
            _layers().where(
                TrackedItem.repository_id == repository_id,
                TrackedItem.github_state == "open",
                TrackedItem.discord_thread_id.is_not(None),
                TrackedItem.stack_shown_revision < TrackedItem.stack_revision,
            )
        )
        return [_layer(row[0], row[1]) for row in rows]

    async def mark_shown(self, tracked_item_id: int, revision: int) -> None:
        """The block now shows this revision. Never lowered: a slower redraw of an older one
        finishing last must not leave a newer one looking paid for."""
        await self._session.execute(
            update(TrackedItem)
            .where(TrackedItem.id == tracked_item_id)
            .values(stack_shown_revision=func.greatest(TrackedItem.stack_shown_revision, revision))
            .execution_options(synchronize_session=False)
        )

    async def view_of(self, tracked_item_id: int) -> tuple[StackView | None, int]:
        """What the block says about this pull request's stack, and the revision it says it at."""
        me = await self.get(tracked_item_id)
        if me is None or me.place is None:
            return None, 0 if me is None else me.revision
        rows = await self._session.execute(
            _layers().where(
                TrackedItem.repository_id
                == select(TrackedItem.repository_id)
                .where(TrackedItem.id == tracked_item_id)
                .scalar_subquery(),
                TrackedItem.stack_number == me.place.number,
                TrackedItem.stack_native.is_(me.place.native),
            )
        )
        return view(me, [_layer(row[0], row[1]) for row in rows]), me.revision
