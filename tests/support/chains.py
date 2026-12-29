"""Rows of pull requests stacked by hand, and what planning them leaves. Issue #289."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace

from shannon.domain.chains import chain_plan, in_doubt
from shannon.domain.stacks import (
    Delivered,
    Note,
    Place,
    StackLayer,
    StackPlan,
    Write,
)
from shannon.domain.tracking import Tracking


def pull(
    number: int,
    base: str = "main",
    *,
    state: str = "open",
    head: str | None = None,
    chain: tuple[int, int, int] | None = None,
    native: bool = False,
    names_stack: bool = False,
    merged_before: int = 0,
) -> StackLayer:
    """Pull request `number` from `feat-<number>`, its row's id a hundred more than its number.
    `chain` is the place written down for it: the chain's name, its position and the size."""
    return StackLayer(
        tracked_item_id=100 + number,
        repository_id=1,
        number=number,
        state=state,
        thread_id=7000 + number,
        guild_id=1,
        tracking=Tracking(),
        place=Place(*chain, native=native) if chain is not None else None,
        base_ref=base,
        head_ref=f"feat-{number}" if head is None else head,
        names_stack=names_stack,
        merged_before=merged_before,
        thread_seen=7000 + number if chain is not None else None,
    )


class Repo:
    """A repository's pull request rows, each delivery planned over them and carried out."""

    def __init__(self, *rows: StackLayer) -> None:
        self.rows = {row.number: row for row in rows}
        # Every note told, by the number of the pull request told, each key once, as a claim is.
        self.told: list[tuple[int, Note, int, int]] = []
        # What GitHub says has merged, each with the base it went into, whatever its row says.
        self.merged: dict[int, str] = {}
        # Every pull request GitHub was asked about, in order. Issue #347.
        self.asked: list[int] = []
        self._claimed: set[tuple[int, str]] = set()
        self._arrived = 0

    def set(self, number: int, **fields: object) -> None:
        self.rows[number] = replace(self.rows[number], **fields)  # type: ignore[arg-type]

    def deliver(self, number: int, action: str = "synchronize") -> StackPlan:
        self._arrived += 1
        found = self.plan(number, action)
        by_id = {row.tracked_item_id: row.number for row in self.rows.values()}
        for note in found.notes:
            told = by_id[note.tracked_item_id]
            if (told, note.key) not in self._claimed:
                self._claimed.add((told, note.key))
                self.told.append((told, note.note, note.stack, note.about))
        for write in found.writes:
            row = self.rows[by_id[write.tracked_item_id]]
            assert write.write in (Write.REMEMBER, Write.FORGET)
            self.rows[row.number] = replace(
                row,
                place=write.place,
                thread_seen=row.thread_id if write.place is not None else None,
            )
        return found

    def plan(self, number: int, action: str = "synchronize") -> StackPlan:
        """Planned the way the service does it, asking about whatever is in doubt first."""
        rows, asked = dict(self.rows), set[int]()
        while doubted := set(in_doubt(rows)) - asked:
            for one in sorted(doubted):
                self.asked.append(one)
                if one in self.merged:
                    rows[one] = replace(rows[one], state="merged", base_ref=self.merged[one])
            asked |= doubted
        return chain_plan(
            delivered=Delivered(number, action, arrived=self._arrived),
            rows=rows,
            default_branch="main",
        )

    def chains(self) -> dict[int, list[int]]:
        """Each chain written down, its pull requests bottom first."""
        found: dict[int, dict[int, int]] = {}
        for row in self.rows.values():
            if row.place is not None and not row.place.native:
                found.setdefault(row.place.number, {})[row.place.position] = row.number
        return {name: [at[i] for i in sorted(at)] for name, at in sorted(found.items())}


def chained(*rows: StackLayer) -> Repo:
    """The same rows, already worked out once."""
    repo = Repo(*rows)
    repo.deliver(rows[0].number)
    return repo


def written(plan: StackPlan) -> Iterable[int]:
    return [write.tracked_item_id - 100 for write in plan.writes]
