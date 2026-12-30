"""Merge stacks: an ordered chain of pull requests, each one's base the head of the one below.

GitHub has built these in since October 2026, as a stack with a number of its own. Issue #289.
A stack lands from the bottom up: merging one layer merges every open layer below it, and GitHub
retargets and rebases the layers above onto the stack's base.

Nothing here reads GitHub or the database. The mapping builds the GitHub-shaped halves, the store
builds the stored half, and `plan` compares the two and says what changed. GitHub sends no event
when a pull request leaves a stack or moves within one, so the comparison is the only way either
is ever seen: whatever a delivery is about, the stack it touches is read whole and set against
what was written down last time.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum

from shannon.domain.tracking import Tracking

# The actions a stack is read on. `stacked` is the only one GitHub names for a stack. The rest are
# the lifecycle actions, chosen because a stack changes around them: a push after a rebase, a
# retarget, a close or a reopen. Every pull request action carries the stack, but a label, a
# review request or a draft switch is left out so it does not cost a read from GitHub.
STACK_ACTIONS = frozenset({"opened", "reopened", "edited", "closed", "synchronize", "stacked"})


@dataclass(frozen=True, slots=True)
class StackRef:
    """What a pull request's own payload says about the stack it is in.

    GitHub puts it on `pull_request.stack` for every lifecycle action while the pull request is in
    a stack, and leaves it off once it is not. The number is enough to read the stack whole, which
    is where every place is taken from; the position and size, where the payload gives them, are
    only for placing this pull request when the stack cannot be read. They come both or neither.
    Merged layers count in both, as they do in GitHub's list.
    """

    number: int
    # One-based, and 1 is the bottom: the layer whose base is the stack's base.
    position: int | None = None
    size: int | None = None
    # The branch the whole stack lands on. Empty where GitHub did not say.
    base_ref: str = ""


@dataclass(frozen=True, slots=True)
class StackPullRequest:
    """One layer of a stack, as GitHub's stacks endpoint lists it."""

    number: int
    open: bool
    merged: bool
    head_ref: str = ""
    base_ref: str = ""


@dataclass(frozen=True, slots=True)
class StackSnapshot:
    """A whole stack, as `GET /repos/{owner}/{repo}/stacks/{number}` answers it.

    The layers come bottom first, and a layer's position is its place in that order: GitHub sends
    no position of its own here. Each layer carries its merge time, and the bottom and landing
    notes are read off it.

    A merged layer stays in the list, in its place, and a stack that has landed still lists all of
    them: checked against a real stack on 2026-12-30, issue #351. A list that drops one is handled
    all the same: the layers above are counted again quietly, the bottom note goes unsaid, and a
    landing is told only to the layers still listed and counted from them; a landed stack that
    lists nothing says no landing.
    """

    number: int
    # False once every layer is merged or closed.
    open: bool
    base_ref: str
    layers: tuple[StackPullRequest, ...]

    def place_of(self, number: int) -> Place | None:
        for index, layer in enumerate(self.layers):
            if layer.number == number:
                return Place(self.number, index + 1, len(self.layers), native=True)
        return None


@dataclass(frozen=True, slots=True)
class Place:
    """Where one pull request sits: which stack, how high, and how tall the stack is."""

    number: int
    position: int
    size: int
    native: bool = True


@dataclass(frozen=True, slots=True)
class StackLayer:
    """A tracked pull request's row, as far as stacks are concerned. Built by the store."""

    tracked_item_id: int
    repository_id: int
    number: int
    # Open, closed or merged, as the row last recorded it.
    state: str
    thread_id: int | None
    guild_id: int | None
    tracking: Tracking
    place: Place | None
    # Its branches, empty where not known. The head is a branch of this same repository, never a
    # fork's.
    base_ref: str = ""
    head_ref: str = ""
    # Whether a payload of its own named a GitHub stack, and none that reads its stack has come
    # since without one. True from the first one, before it is placed there.
    names_stack: bool = False
    # How many pull requests with a lower number merged into its head branch. One or more marks a
    # branch work lands on, such as `develop`, rather than one made for this pull request. Only the
    # read that chains are worked out from fills it in, and only for one that has not merged.
    merged_before: int = 0
    revision: int = 0
    shown_revision: int = 0
    # Raised only when its own place in a GitHub stack is written or forgotten, never by a redraw
    # owed and never for a chain. Its own lines are keyed on it, so neither a plan that only owes
    # blocks a redraw nor a chain written in between moves the key of a line already said and still
    # to be written.
    place_revision: int = 0
    # False once a list of its stack was read without it, or the stack answered 404, while its row
    # still read open, or, with no list to read, once another layer's own payload took its exact
    # place: it may have left, or merged with its own delivery still on the way. Only its own
    # delivery can say which, so it keeps its place, but no other layer's block lists it until a
    # list holds it again.
    listed: bool = True
    # The thread the stack last saw this layer in, written with every write to its place. The
    # other layers' blocks link that thread, so one that differs from `thread_id` (a deleted thread
    # opened again, a thread moved to another channel) makes them owed a redraw.
    thread_seen: int | None = None
    # The newest delivery of this pull request that reads its stack: GitHub's update time and the
    # queue's number. A payload older than it says where the pull request was.
    payload_updated_at: datetime | None = None
    payload_delivery_id: int | None = None

    @property
    def open(self) -> bool:
        return self.state == "open"

    @property
    def merged(self) -> bool:
        return self.state == "merged"


@dataclass(frozen=True, slots=True)
class Neighbour:
    """Another tracked layer of the same stack, as the block links it."""

    number: int
    position: int
    thread_id: int | None


@dataclass(frozen=True, slots=True)
class StackView:
    """What a pull request's block says about its stack."""

    place: Place
    # Every other tracked layer, bottom first. An untracked layer has no thread to link to, so it
    # is not listed; the size still counts it.
    others: tuple[Neighbour, ...] = ()


class Change(StrEnum):
    """What one layer is told about its own place."""

    JOINED = "joined"
    MOVED = "moved"
    MOVED_STACK = "moved_stack"
    LEFT = "left"


class Note(StrEnum):
    """What one layer is told about the stack around it."""

    BOTTOM = "bottom"
    BLOCKED = "blocked"
    LANDED = "landed"


@dataclass(frozen=True, slots=True)
class Line:
    """One thing to say in one layer's thread about its own place."""

    tracked_item_id: int
    change: Change
    now: Place | None
    was: Place | None


@dataclass(frozen=True, slots=True)
class StackNote:
    """One thing to say in one layer's thread about the stack around it.

    `key` is the whole claim key, built from the stack and what is said. BOTTOM and LANDED leave
    the delivery out, so a stack landing in four deliveries tells each layer once. BLOCKED also
    carries the delivery of the close, so each close is told once.
    """

    tracked_item_id: int
    note: Note
    stack: int
    key: str
    # BLOCKED: the layer that closed. LANDED: how many layers landed, or 0 where not known.
    about: int = 0
    # LANDED: the branch the stack landed on, where known.
    into: str = ""
    # False for a chain, whose `stack` is its bottom pull request.
    native: bool = True


class Write(StrEnum):
    REMEMBER = "remember"
    FORGET = "forget"
    # Nothing about this layer's own place changed, but a neighbour did, so its block owes a
    # redraw for the links.
    TOUCH = "touch"
    # Open, and not told it left by this delivery (another layer's row, or this one's own when a
    # newer delivery of it that reads the stack has overtaken this one): missing from a list of
    # its stack, or, with no list to read, written down at the very place another layer's own
    # payload now holds. Kept where it was, and left out of the other layers' blocks until a list
    # holds it.
    UNLIST = "unlist"


@dataclass(frozen=True, slots=True)
class LayerWrite:
    tracked_item_id: int
    write: Write
    place: Place | None = None


@dataclass(frozen=True, slots=True)
class StackPlan:
    writes: tuple[LayerWrite, ...] = ()
    lines: tuple[Line, ...] = ()
    notes: tuple[StackNote, ...] = ()

    @property
    def empty(self) -> bool:
        return not (self.writes or self.lines or self.notes)


@dataclass(frozen=True, slots=True)
class Delivered:
    """The pull request whose delivery set this reconcile off, as its own row now reads."""

    number: int
    action: str
    # What the payload said, where it said anything.
    ref: StackRef | None = None
    # The queue's number for the delivery. Each close says BLOCKED under its own key with it, so
    # a second close of the same layer is said again, and a retry of one close is not.
    arrived: int = 0
    # Whether no newer delivery of this pull request that reads the stack has been seen. Only then
    # is its payload what the pull request says now: an older delivery retried late, or one a
    # newer one overtook, says where it was, and is not believed about leaving a stack. A newer
    # label or review request does not count: it never reads the stack.
    current: bool = True


# A stack GitHub answered 404 for: it is gone, whether unstacked, dissolved or landed and cleared.
GONE = None


def note_key(
    note: Note,
    stack: int,
    *,
    about: int | None = None,
    cause: int | None = None,
    native: bool = True,
) -> str:
    """The claim key a note is said under. `n` marks a stack GitHub keeps and `c` a chain, since
    stack 7 and the chain from #7 are two things. `cause` is the delivery a note belongs to where
    each one says it afresh: a BLOCKED note, once per close."""
    key = f"stack-{note.value}:{'n' if native else 'c'}{stack}"
    if about is not None:
        key = f"{key}:{about}"
    return key if cause is None else f"{key}:d{cause}"


def line_key(line: Line, revision: int) -> str:
    """The claim key a layer's own line is said under.

    The place revision the line was planned from, and what it says. Only a write of the layer's own
    place in a GitHub stack raises that revision, never a redraw another plan owes its block, and
    never a chain. A retry against the same
    rows says only what was not said yet; a retry after GitHub's answer changed plans a different
    line, which gets a key of its own rather than finding the old one's claim and saying nothing.
    """
    place = line.now if line.now is not None else line.was
    where = f"n{place.number}:{place.position}/{place.size}" if place is not None else "-"
    return f"stack:{revision}:{line.change.value}:{where}"


def plan(
    *,
    delivered: Delivered,
    stored: Mapping[int, StackLayer],
    truths: Mapping[int, StackSnapshot | None],
) -> StackPlan:
    """What changed between what is written down and what GitHub says now, and what to say.

    `stored` is every tracked pull request involved, keyed by number: each row written down as a
    layer of a stack in `truths`, and each tracked layer GitHub lists in one. `truths` holds
    GitHub's answer for every stack the delivery touched, `GONE` for one it answered 404 for.
    Only pull requests in `stored` are planned for; an untracked layer has no row and no thread.
    Only the delivered pull request's own current delivery places it in a stack or moves it to
    another (`_own_place`); every other layer is repositioned within the stack its row holds, or
    left out of it.
    """
    writes: list[LayerWrite] = []
    lines: list[Line] = []
    notes: list[StackNote] = []
    changed_stacks: set[int] = set()

    for layer in sorted(stored.values(), key=lambda row: row.tracked_item_id):
        was = layer.place if layer.place is not None and layer.place.native else None
        if layer.number == delivered.number and delivered.current:
            now = _own_place(layer, was, delivered, truths)
        elif was is None or was.number not in truths:
            # Another layer is placed, or moved to another stack, only by its own delivery:
            # GitHub sends one to a pull request that joins a stack, and its lists cannot show
            # which of two is behind. In no stack by its row, or in one this delivery did not
            # read, nothing is known about it here.
            continue
        else:
            # Repositioned only within the stack its row holds, or left out of it.
            truth = truths[was.number]
            now = truth.place_of(layer.number) if truth is not None else None
        if was is not None and was.number not in truths and now is None:
            # Stored in a stack this delivery did not read. Nothing is known about it here.
            continue
        if was is not None and was.number in truths and layer.thread_id != layer.thread_seen:
            # In a new thread since the other blocks were drawn linking it.
            changed_stacks.add(was.number)

        if now is not None and now == was:
            if not layer.listed:
                # Listed again where it was: back in the other layers' blocks, nothing to say.
                writes.append(LayerWrite(layer.tracked_item_id, Write.REMEMBER, now))
                changed_stacks.add(now.number)
            continue

        if now is not None:
            writes.append(LayerWrite(layer.tracked_item_id, Write.REMEMBER, now))
            changed_stacks.add(now.number)
            if was is not None:
                changed_stacks.add(was.number)
            change = _change(layer, was, now, stored, truths)
            if change is not None and layer.open:
                lines.append(Line(layer.tracked_item_id, change, now, was))
            continue

        if was is None:
            # In no stack before, and in none GitHub read now: a payload naming a stack whose list
            # does not (or no longer) holds this pull request. Nothing to say or write.
            continue
        # In a stack GitHub read, and not in it any more.
        if not layer.open:
            # A layer that merged or closed keeps its place as history.
            continue
        if layer.number != delivered.number or not delivered.current:
            # Only a layer's own delivery says it left, and only one no newer delivery of it that
            # reads the stack has overtaken.
            # Merging the top layer merges every one below it at once, so a row that still reads
            # open may be a layer that merged and whose own delivery is on the way; a list that
            # dropped it, or a stack that answers 404, cannot tell the two apart. It keeps its
            # place, out of the other blocks.
            if layer.listed:
                writes.append(LayerWrite(layer.tracked_item_id, Write.UNLIST))
                changed_stacks.add(was.number)
            continue
        if delivered.ref is not None and delivered.ref.number == was.number:
            # Its own payload, written moments ago, still says it is in this stack.
            continue
        writes.append(LayerWrite(layer.tracked_item_id, Write.FORGET))
        changed_stacks.add(was.number)
        lines.append(Line(layer.tracked_item_id, Change.LEFT, None, was))

    written = {write.tracked_item_id for write in writes}
    for layer in sorted(stored.values(), key=lambda row: row.tracked_item_id):
        place = layer.place
        if (
            layer.tracked_item_id not in written
            and place is not None
            and place.native
            and place.number in changed_stacks
        ):
            writes.append(LayerWrite(layer.tracked_item_id, Write.TOUCH))

    notes.extend(_notes(delivered, stored, _after(stored, writes), truths))
    return StackPlan(tuple(writes), tuple(lines), tuple(notes))


def _after(stored: Mapping[int, StackLayer], writes: list[LayerWrite]) -> dict[int, StackLayer]:
    """The rows as this plan leaves them, for the blocked note, which reads the closing layer's own
    row as this delivery leaves it."""
    by_id = {write.tracked_item_id: write for write in writes}
    after: dict[int, StackLayer] = {}
    for number, layer in stored.items():
        write = by_id.get(layer.tracked_item_id)
        if write is not None and write.write is Write.REMEMBER:
            layer = replace(layer, place=write.place, listed=True)
        elif write is not None and write.write is Write.FORGET:
            layer = replace(layer, place=None, listed=True)
        elif write is not None and write.write is Write.UNLIST:
            layer = replace(layer, listed=False)
        after[number] = layer
    return after


def _own_place(
    layer: StackLayer,
    was: Place | None,
    delivered: Delivered,
    truths: Mapping[int, StackSnapshot | None],
) -> Place | None:
    """Where the newest delivery's own pull request is now.

    Its payload says which stack: written moments ago, it is newer than any list. GitHub's list of
    that stack gives the place where it holds the pull request. Where it does not hold it yet, an
    open pull request joining that stack or moving to it takes the payload's own place, as it does
    when GitHub cannot be read at all; a new position in the stack it is already in waits for a
    list, so a swap it may be half of is not read as nothing. A stack GitHub answered 404 for, and
    the 404 was believed, holds nothing. A payload naming no stack, or none this delivery read,
    leaves it to the lists.
    """
    ref = delivered.ref
    if ref is None or ref.number not in truths:
        return _place_in(truths, layer.number, prefer=None if was is None else was.number)
    truth = truths[ref.number]
    if truth is None:
        # A 404 believed for the stack it names: the pull request is in no stack there.
        return None
    listed = truth.place_of(layer.number)
    if listed is not None:
        return listed
    if (
        layer.open
        and ref.position is not None
        and ref.size is not None
        and (was is None or was.number != ref.number)
    ):
        return Place(ref.number, ref.position, ref.size, native=True)
    return None


def _place_in(
    truths: Mapping[int, StackSnapshot | None], number: int, *, prefer: int | None
) -> Place | None:
    found = [
        place
        for truth in truths.values()
        if truth is not None
        for place in (truth.place_of(number),)
        if place is not None
    ]
    if not found:
        return None
    if prefer is not None:
        for place in found:
            if place.number == prefer:
                return place
    return min(found, key=lambda place: place.number)


def _change(
    layer: StackLayer,
    was: Place | None,
    now: Place,
    stored: Mapping[int, StackLayer],
    truths: Mapping[int, StackSnapshot | None],
) -> Change | None:
    """The line a layer whose place was rewritten is told, or None for a quiet rewrite."""
    if was is None:
        return Change.JOINED
    if was.number != now.number:
        return Change.MOVED_STACK
    truth = truths[now.number]
    # `now` was read off this very answer, so it is there.
    assert truth is not None
    return Change.MOVED if _reordered(layer, stored, truth) else None


def _reordered(layer: StackLayer, stored: Mapping[int, StackLayer], truth: StackSnapshot) -> bool:
    """Whether a layer swapped sides with another open layer.

    A number moving because a layer below merged or left, or because one was added on top, is not
    the layer moving: its neighbours did. Only an open layer that was below it and is now above
    it, or the other way round, counts, and only among layers both sides know about.
    """
    assert layer.place is not None
    now = {pr.number: index for index, pr in enumerate(truth.layers) if pr.open}
    mine = now.get(layer.number)
    if mine is None:
        return False
    for other in stored.values():
        if other.number == layer.number or not other.open or other.number not in now:
            continue
        old = other.place
        if (
            old is None
            or not old.native
            or old.number != layer.place.number
            or old.size != layer.place.size
            or not other.listed
        ):
            # Not from the count this layer's place is from: the two positions say nothing of
            # which was above.
            continue
        was_below = old.position < layer.place.position
        is_below = now[other.number] < mine
        if was_below != is_below:
            return True
    return False


def _notes(
    delivered: Delivered,
    stored: Mapping[int, StackLayer],
    after: Mapping[int, StackLayer],
    truths: Mapping[int, StackSnapshot | None],
) -> list[StackNote]:
    notes: list[StackNote] = []
    for _, truth in sorted(truths.items()):
        if truth is None:
            # GONE. What landed, and who left before it merged, cannot be told from what is left. A
            # stack closed with nothing listed says nothing either: neither note finds a layer.
            continue
        notes.extend(_bottom(truth, after))
        notes.extend(_landed(truth, after))
    notes.extend(_blocked(delivered, after, truths))
    return notes


def _held(row: StackLayer, truth: StackSnapshot) -> bool:
    """Whether this plan leaves the row in the GitHub stack this list is of.

    Only a layer's own delivery places it in a stack or moves it to another (`plan`), under a lock
    of its own. A list that holds a row this plan leaves in no stack, or in another, has not
    caught up or is read alongside that delivery, so it says nothing about the row: no note from
    that list is told to it.
    """
    return row.place is not None and row.place.native and row.place.number == truth.number


def _bottom(truth: StackSnapshot, after: Mapping[int, StackLayer]) -> Iterable[StackNote]:
    """The lowest open layer, once something below it has merged and nothing below is closed.

    Nobody is told where the lowest open layer GitHub lists is not placed in this stack: that list
    has not caught up, so which layer is now the bottom is not known from it.
    """
    for index, layer in enumerate(truth.layers):
        if not layer.open:
            continue
        below = truth.layers[:index]
        if not below or not all(pr.merged for pr in below):
            return
        row = after.get(layer.number)
        if row is not None and row.open and _held(row, truth):
            yield StackNote(row.tracked_item_id, Note.BOTTOM, truth.number, _bottom_key(truth))
        return


def _bottom_key(truth: StackSnapshot) -> str:
    return note_key(Note.BOTTOM, truth.number)


def _landed(truth: StackSnapshot, after: Mapping[int, StackLayer]) -> Iterable[StackNote]:
    """No layer open, and at least one merged. Told only to a layer whose own row already reads
    merged, so no thread reads that its stack landed above a block that still says open; each
    layer's own delivery tells it once its row has caught up.

    A layer closed without merging does not stop it, since GitHub's list says what the stack is
    now, but then no count is given: "all three merged" would not be true. Only a list says it: a
    stack GitHub no longer answers for, or closed with nothing listed, may have dissolved rather
    than landed, and the rows cannot show which layers left with no event before they merged.
    """
    if truth.open or not truth.layers or any(pr.open for pr in truth.layers):
        return
    merged = [pr for pr in truth.layers if pr.merged]
    if not merged:
        return
    about = len(truth.layers) if len(merged) == len(truth.layers) else 0
    for pr in merged:
        row = after.get(pr.number)
        if row is not None and row.merged and _held(row, truth):
            yield StackNote(
                row.tracked_item_id,
                Note.LANDED,
                truth.number,
                note_key(Note.LANDED, truth.number),
                about=about,
                into=truth.base_ref,
            )


def _blocked(
    delivered: Delivered,
    after: Mapping[int, StackLayer],
    truths: Mapping[int, StackSnapshot | None],
) -> Iterable[StackNote]:
    """Every open layer GitHub lists above one that closed without merging.

    Said on the closing layer's own delivery, the only one that can, and only from a list GitHub
    gave in it that still holds the closing layer, shows it closed, and is of the stack its payload
    names (a payload naming none counts as that stack). The layers listed after it that the list
    shows open, and whose rows read open, are told. Nothing else says what is above: GitHub sends no
    event when a layer leaves or moves, so the rows cannot show it, and a thread is never told it is
    blocked by a layer that was not below it. So a close worked through while GitHub cannot be read,
    or whose list has dropped it, is not said.

    Under a key of its own per close, and only while the row still reads closed. So a layer
    closed, reopened and closed again tells the layers above twice, even when the second close is
    worked through before the reopen; a close whose retry comes after a reopen was taken is not
    said, since the reopen undid it (and its list shows it open). A row the list holds counts
    whatever an earlier list said of it.
    """
    if delivered.action != "closed":
        return
    closing = after.get(delivered.number)
    if closing is None or closing.state != "closed":
        return
    for truth in truths.values():
        if truth is None:
            continue
        entry = next((pr for pr in truth.layers if pr.number == closing.number), None)
        if entry is None:
            continue
        if entry.open or entry.merged:
            return
        if delivered.ref is not None and delivered.ref.number != truth.number:
            # Closed in a stack it has since left: GitHub lists it in another one now.
            return
        index = truth.layers.index(entry)
        for pr in sorted(truth.layers[index + 1 :], key=lambda pr: pr.number):
            layer = after.get(pr.number)
            if not pr.open or layer is None or not layer.open or not _held(layer, truth):
                # GitHub lists it closed or merged, or its row does, or it is in another stack
                # now: not a layer left waiting.
                continue
            yield StackNote(
                layer.tracked_item_id,
                Note.BLOCKED,
                truth.number,
                note_key(Note.BLOCKED, truth.number, about=closing.number, cause=delivered.arrived),
                about=closing.number,
            )
        return


def own_plan(
    layer: StackLayer, ref: StackRef | None, others: Iterable[StackLayer] = ()
) -> StackPlan:
    """What one pull request's own payload can say when the stack itself could not be read.

    Only its own place, and only what the payload states: that it is in a stack, and which. That
    it left one is never decided here, because a payload with no stack on it is not proof of that
    (a REST read leaves it off, and so may an action GitHub has not documented).
    """
    if ref is None or ref.position is None or ref.size is None:
        return StackPlan()
    now = Place(ref.number, ref.position, ref.size, native=True)
    was = layer.place if layer.place is not None and layer.place.native else None
    if was is None:
        change = Change.JOINED
    elif was.number != now.number:
        change = Change.MOVED_STACK
    else:
        # A new place in the same stack is left for the next list: written now, the swap it may
        # be half of would read as nothing when the list comes, and neither layer would be told.
        return StackPlan()
    writes = [LayerWrite(layer.tracked_item_id, Write.REMEMBER, now)]
    # An open row written down where the payload puts this one has left with no delivery of its
    # own yet, or been counted again; either way it is out of the blocks until a list holds it.
    rest = sorted(
        (other for other in others if other.tracked_item_id != layer.tracked_item_id),
        key=lambda row: row.tracked_item_id,
    )
    # The other layers of both stacks owe a redraw: their blocks list this one, or stop listing it,
    # and stop listing a row it takes the place of.
    stacks = {now.number} if was is None else {now.number, was.number}
    for other in rest:
        if other.open and other.listed and other.place == now:
            writes.append(LayerWrite(other.tracked_item_id, Write.UNLIST))
        elif other.place is not None and other.place.native and other.place.number in stacks:
            writes.append(LayerWrite(other.tracked_item_id, Write.TOUCH))
    lines = (Line(layer.tracked_item_id, change, now, was),) if layer.open else ()
    return StackPlan(tuple(writes), lines)


def view(layer: StackLayer, others: Iterable[StackLayer]) -> StackView | None:
    """What the block says about a layer's stack, from its own row and its neighbours'."""
    place = layer.place
    if place is None:
        return None
    same = [
        other
        for other in others
        if other.place is not None
        and other.listed
        and other.tracked_item_id != layer.tracked_item_id
        and other.place.number == place.number
        and other.place.native == place.native
        # A layer that closed or merged keeps the place it last had, and once GitHub drops it
        # from the list the layers left are counted again without it. A different size marks a
        # place from before that.
        and other.place.size == place.size
    ]
    # And where the stack grew back to that size, a history row's position is held by an open
    # layer now: the open one is where the stack is. An open row can be stale too, one that left
    # the stack before its own delivery said so; the layer looking is where its own row says.
    held = {place.position} | {o.place.position for o in same if o.open and o.place is not None}
    neighbours = tuple(
        Neighbour(other.number, other.place.position, other.thread_id)
        for other in sorted(same, key=lambda row: row.place.position if row.place else 0)
        if other.place is not None
        and (
            (other.open and not (layer.open and other.place.position == place.position))
            or other.place.position not in held
        )
    )
    return StackView(place, neighbours)
