"""Manual chains: pull requests stacked by hand, each one's base the head branch of the one below.

GitHub keeps no list of these, so there is nothing to read and nothing to compare. Everything a
chain is made of is on its own pull requests' rows, and each row is written by that pull request's
own deliveries. So `chain_plan` works out every chain of a repository from the rows alone, whole,
each time, and answers what to write and what to say. A stack GitHub keeps is never planned here:
`stacks.plan` does that, from GitHub's list only. Issue #289.

The rows cannot answer one thing: a layer that left the branch of an open one was moved by hand, or
by GitHub because that one has merged and its own delivery is still to come. `in_doubt` says which
pull requests to ask GitHub about before planning. Issue #347.

A chain is named after its bottom pull request, `Chain from #7`, and is never shown as if that
were a stack number. One that lands from the bottom up keeps its name, since a merged layer stays
in it for as long as an open one stands on it.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence

from shannon.domain.stacks import (
    Delivered,
    LayerWrite,
    Note,
    Place,
    StackLayer,
    StackNote,
    StackPlan,
    Write,
    note_key,
)


def chain_plan(
    *, delivered: Delivered, rows: Mapping[int, StackLayer], default_branch: str
) -> StackPlan:
    """Every chain these rows make, what to write down for each, and what the delivery says.

    `rows` holds, by number, every row that is or could be in a chain, whole chains at a time,
    and the open pull requests in a GitHub stack whose branch one of them targets. Those last are
    never placed or told: they only show that a branch has an open pull request.

    It never has a line. A pull request that joins, moves in or leaves a chain did so by being
    opened, closed or given another base, and its thread says that already.
    """
    ours = {number: row for number, row in rows.items() if _by_hand(row)}
    under = _standing(ours, rows, default_branch)
    lines = _lines(ours, under)

    writes: list[LayerWrite] = []
    placed: set[int] = set()
    for line in lines:
        placed |= set(line)
        places = {
            number: Place(line[0], index, len(line), native=False)
            for index, number in enumerate(line, start=1)
        }
        # The whole line at once: a layer in a new place, or in a new thread, is one every other
        # layer's block shows, so each of them owes a redraw.
        if any(
            ours[number].place != place or ours[number].thread_id != ours[number].thread_seen
            for number, place in places.items()
        ):
            writes += [
                LayerWrite(ours[number].tracked_item_id, Write.REMEMBER, place)
                for number, place in places.items()
            ]
    # A chain with nothing open in it is finished, and its rows are left as they are: the landing
    # is read off them, and a reopened layer finds its place again.
    still_open = {_chain(row) for row in rows.values() if row.open} - {None}
    writes += [
        LayerWrite(row.tracked_item_id, Write.FORGET)
        for number, row in rows.items()
        if number not in placed and _chain(row) in still_open
    ]
    writes.sort(key=lambda write: write.tracked_item_id)

    notes: list[StackNote] = []
    for line in lines:
        if delivered.number in line:
            notes += _bottom(line, rows, default_branch)
            notes += _blocked(line, ours, delivered)
    notes += _landed(ours, delivered)
    return StackPlan(tuple(writes), (), tuple(notes))


def in_doubt(rows: Mapping[int, StackLayer]) -> list[int]:
    """The pull requests that may have merged without their rows saying so yet. Issue #347.

    Each reads open, and a layer above it in its chain no longer targets its branch. Either somebody
    moved that layer, or this one merged, its branch was deleted and GitHub moved the layer on: that
    `edited` can be worked through before this one's own `closed`. The first leaves the chain and
    the second does not, and the rows are the same.

    Going down from each layer, the search ends at the one whose branch it targets, or at the first
    open one. A finished one is passed over: it may have merged into the branch of the one below it
    before that one did. A chain that was planned has nobody in doubt until a layer of it is moved,
    or for as long as a merge GitHub told of is not in its own row.
    """
    found: set[int] = set()
    for row in rows.values():
        if not row.base_ref:
            continue
        for mate in _below(row, rows):
            if mate.head_ref == row.base_ref:
                break
            if mate.open:
                found.add(mate.number)
                break
    return sorted(found)


def _by_hand(row: StackLayer) -> bool:
    """Whether GitHub keeps no stack for it, as far as its row knows.

    A row whose payload names a stack is out from that moment, before the stack is read and it is
    placed there. Otherwise a stack this bot has not placed yet reads as a chain, since its layers
    target each other's branches just the same.
    """
    return not row.names_stack and (row.place is None or not row.place.native)


def _chain(row: StackLayer) -> int | None:
    """The chain a row is written down in."""
    return row.place.number if row.place is not None and not row.place.native else None


def _nearest(row: StackLayer, others: Iterable[StackLayer]) -> list[StackLayer]:
    """The rows of `others` in this one's chain, the nearest to it first."""
    chain = _chain(row)
    return sorted(
        (other for other in others if chain is not None and _chain(other) == chain),
        key=lambda other: (abs(_height(other) - _height(row)), other.number),
    )


def _below(row: StackLayer, rows: Mapping[int, StackLayer]) -> list[StackLayer]:
    """The layers under this one in its chain, the nearest first."""
    return _nearest(row, (other for other in rows.values() if _height(other) < _height(row)))


def _height(row: StackLayer) -> int:
    return row.place.position if row.place is not None else 0


def _standing(
    ours: Mapping[int, StackLayer], rows: Mapping[int, StackLayer], default_branch: str
) -> dict[int, int | None]:
    """Every open pull request, and everything one stands on, each with what it stands on.

    All of it before anything is attached. Attached as they are found, an open pull request
    waiting for a place would take one that belongs to a merged layer still to be reached, and the
    layers above that one would be told that nothing open is below them.
    """
    under: dict[int, int | None] = {}
    waiting = [number for number, row in ours.items() if row.open]
    while waiting:
        number = waiting.pop()
        if number in under:
            continue
        below = _under(ours[number], ours, rows, default_branch)
        under[number] = below
        if below is not None:
            waiting.append(below)
    down = {number: _down(number, under) for number in under}
    # Two pull requests on each other's branches: neither is above the other, so neither stands on
    # the other. Where a finished layer in the loop stands on an open one, it is cut there only: a
    # finished layer does not move, so it is the open one that has moved up onto its line.
    ends = {
        number
        for number, below in under.items()
        if below is not None and not ours[number].open and ours[below].open
    }
    cut = {
        number
        for number, reached in down.items()
        if number in reached and (number in ends or not reached & ends)
    }
    return {number: None if number in cut else below for number, below in under.items()}


def _down(number: int, under: Mapping[int, int | None]) -> set[int]:
    """Everything reached going down from this one, itself included where that leads back to it."""
    reached: set[int] = set()
    below = under[number]
    while below is not None and below not in reached:
        reached.add(below)
        below = under[below]
    return reached


def _under(
    row: StackLayer,
    ours: Mapping[int, StackLayer],
    rows: Mapping[int, StackLayer],
    default_branch: str,
) -> int | None:
    """The pull request this one stands on, or None where it stands on none.

    1. The nearest layer below it in its own chain that is open and whose branch it targets, or
       that merged into the branch it targets now. Once a merged branch is deleted, GitHub gives
       the pull requests on it the merged one's own base, so the two then share one. Asked before
       the next, or an open pull request from that base would be taken for what it stands on.
    2. The open pull request whose branch it targets. A new link is made only where one alone has
       that branch, and never onto a branch in use before it (`merged_before`). A merged layer makes
       one too, onto the pull request it went into: a line that waited at a fork may have merged its
       bottom layer by the time the place is free. Where another layer had the place until now, what
       the layers of the two chains merged is not what makes that branch one in use.
    3. The nearest closed or merged layer below it whose branch it targets: the branch was kept, or
       the pull request closed.

    A layer written down above it is no reason to stand on it. Followed back up, two that share a
    branch name would make a loop of a chain on one delivery and a chain of it on the next.
    """
    if not row.base_ref:
        return None
    # The default branch is nobody's, even where a pull request from it is open.
    branch = row.base_ref if row.base_ref != default_branch else None
    below = _below(row, ours)
    for mate in below:
        if (mate.open and mate.head_ref == branch) or (
            mate.merged and mate.base_ref == row.base_ref
        ):
            return mate.number
    if branch is None:
        return None
    owners = _owners(branch, rows, besides=row)
    if len(owners) == 1 and (row.open or row.merged):
        (owner,) = owners
        theirs = _nearest(owner, ours.values())
        held = any(_height(mate) > _height(owner) for mate in theirs)
        known = [*_nearest(row, ours.values()), *theirs] if held else []
        if owner.number in ours and not _in_use(owner, known):
            return owner.number
    return next((mate.number for mate in below if mate.head_ref == branch), None)


def _owners(
    branch: str, rows: Mapping[int, StackLayer], *, besides: StackLayer
) -> list[StackLayer]:
    """The open pull requests from this branch, those in a GitHub stack included."""
    return [
        row
        for row in rows.values()
        if row.open and row.head_ref == branch and row.tracked_item_id != besides.tracked_item_id
    ]


def _in_use(owner: StackLayer, known: Iterable[StackLayer]) -> bool:
    """Whether work landed on this one's branch before it, other than these layers'."""
    own = {row.number for row in known if row.merged and row.base_ref == owner.head_ref}
    return owner.merged_before > sum(number < owner.number for number in own)


def _lines(ours: Mapping[int, StackLayer], under: Mapping[int, int | None]) -> list[list[int]]:
    """The chains, each bottom first, two layers or more.

    One pull request at most stands directly on another here. Where several do, the one already in
    that chain keeps the place, and with none of them in it nobody takes it: which of them goes on
    is not known yet. The others start a line of their own.
    """
    wanting: defaultdict[int, list[int]] = defaultdict(list)
    for number, below in under.items():
        if below is not None:
            wanting[below].append(number)
    above: dict[int, int] = {}
    for below, uppers in wanting.items():
        if len(uppers) == 1:
            above[below] = uppers[0]
            continue
        higher = (ours[n] for n in uppers if _height(ours[n]) > _height(ours[below]))
        mates = _nearest(ours[below], higher)
        if mates:
            above[below] = mates[0].number

    attached = set(above.values())
    lines: list[list[int]] = []
    for number in sorted(under):
        if number in attached:
            continue
        line = [number]
        while (upper := above.get(line[-1])) is not None:
            line.append(upper)
        if len(line) > 1:
            lines.append(line)
    return lines


def _bottom(
    line: Sequence[int], rows: Mapping[int, StackLayer], default_branch: str
) -> Iterable[StackNote]:
    """The lowest open layer, once everything below it has merged.

    Not while the branch the line lands on belongs to an open pull request that is part of the
    work, or to one closed without merging that nobody has opened another from: a line that waited
    at a fork, or merged before its new base was linked, looks as if it ended there. Nothing is
    claimed then, so a later delivery can still say it. A branch in use before that pull request is
    somewhere work lands, so it does not count.
    """
    # Its top is always open: a layer that is not is there only because one stands on it.
    index = next(i for i, number in enumerate(line) if rows[number].open)
    if index == 0 or not all(rows[number].merged for number in line[:index]):
        return
    lowest = rows[line[0]]
    if not lowest.base_ref:
        return
    if lowest.base_ref != default_branch:
        owners = _owners(lowest.base_ref, rows, besides=lowest)
        if not owners:
            last = max(
                (row for row in rows.values() if row.head_ref == lowest.base_ref),
                key=lambda row: row.number,
                default=None,
            )
            owners = [last] if last is not None and not last.merged else []
        layers = [rows[number] for number in line]
        if not all(_in_use(owner, [*layers, *_nearest(owner, rows.values())]) for owner in owners):
            return
    yield StackNote(
        rows[line[index]].tracked_item_id,
        Note.BOTTOM,
        lowest.number,
        note_key(Note.BOTTOM, lowest.number, native=False),
        native=False,
    )


def _blocked(
    line: Sequence[int], ours: Mapping[int, StackLayer], delivered: Delivered
) -> Iterable[StackNote]:
    """Every open layer above one that closed without merging, once per close, as for a GitHub
    stack: said on that close's own delivery, and only while the row still reads closed."""
    if delivered.action != "closed" or ours[delivered.number].state != "closed":
        return
    for number in line[line.index(delivered.number) + 1 :]:
        if ours[number].open:
            yield StackNote(
                ours[number].tracked_item_id,
                Note.BLOCKED,
                line[0],
                note_key(
                    Note.BLOCKED,
                    line[0],
                    about=delivered.number,
                    cause=delivered.arrived,
                    native=False,
                ),
                about=delivered.number,
                native=False,
            )


def _landed(ours: Mapping[int, StackLayer], delivered: Delivered) -> Iterable[StackNote]:
    """Every layer of the delivered pull request's chain, once the last of them has merged.

    Only where all of them merged into one same branch. A chain merged from the top down, each
    layer into the one below, was told step by step, and one merged into a branch that had already
    landed has not landed itself.
    """
    own = ours.get(delivered.number)
    if delivered.action != "closed" or own is None or _chain(own) is None:
        return
    layers = [row for row in ours.values() if _chain(row) == _chain(own)]
    into = _same_base(layers)
    if len(layers) < 2 or not into or not all(row.merged for row in layers):
        return
    name = _chain(own)
    assert name is not None
    for row in sorted(layers, key=lambda row: row.tracked_item_id):
        yield StackNote(
            row.tracked_item_id,
            Note.LANDED,
            name,
            note_key(Note.LANDED, name, native=False),
            into=into,
            native=False,
        )


def _same_base(layers: Collection[StackLayer]) -> str:
    bases = {row.base_ref for row in layers}
    return next(iter(bases)) if len(bases) == 1 else ""
