"""Which of the three state moves a delivery is, for the two actions that carry one.

Whether a closed pull request was merged is decided in `github/mapping.py`, which reads both
`merged` and `merged_at` because GitHub sends it either way round depending on the endpoint. The
action is a parameter rather than the copy the snapshot carries, because that copy is optional:
a sync driven by a command or the board has no action. Nothing here decides what to announce.
"""

from __future__ import annotations

from shannon.domain.enums import StateChange
from shannon.domain.models import PullRequestSnapshot, TrackedSnapshot

# The two actions that are a state move. Every other action carries the item's state as well, so
# an item that is closed on an `edited` delivery was closed already and something else changed;
# announcing on those would say an item closed every time anybody touched a finished one.
STATE_ACTIONS = frozenset({"closed", "reopened"})


def state_change_of(action: str, snapshot: TrackedSnapshot) -> StateChange | None:
    """What this delivery did to the item's state, or None where it did nothing to it.

    Merging is read off `display_state` rather than off the action, because GitHub has no
    `merged` action: a merged pull request arrives as `closed` with a flag beside it.
    """
    if action not in STATE_ACTIONS:
        return None
    if action == "reopened":
        return StateChange.REOPENED
    return StateChange.MERGED if snapshot.display_state == "merged" else StateChange.CLOSED


def merged_into(snapshot: TrackedSnapshot, *, native: bool) -> str:
    """The branch a merged pull request went into, where that is worth naming, or nothing.

    Worth naming is any branch but the repository's default one: a merge there is what "Merged"
    already says, and a merge anywhere else has not landed yet. Without the default branch the two
    cannot be told apart, so nothing is named. Issue #289.

    `native` is whether its row has it in a GitHub stack. A layer of one lands on the stack's own
    base however many are below it, while its payload still names the layer below as its base. So
    the stack's base is read off the payload, and a layer whose payload names no stack any more
    says nothing rather than name the wrong branch.
    """
    if not isinstance(snapshot, PullRequestSnapshot) or not snapshot.merged:
        return ""
    if snapshot.stack is not None:
        branch = snapshot.stack.base_ref
    else:
        branch = "" if native else snapshot.base_ref
    default = snapshot.repository.default_branch
    return branch if default is not None and branch != default else ""
