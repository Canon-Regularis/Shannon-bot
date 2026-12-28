"""Which pull request actions make the stack line read GitHub's stack. Issue #289.

Each one is a read from GitHub on a stacked pull request's delivery, so the set is chosen, not
grown: the lifecycle actions that can move a layer, and `stacked` itself. Labels, review requests
and draft switches leave a stack as it was.
"""

from __future__ import annotations

from shannon.domain.stacks import STACK_ACTIONS


def test_the_stack_is_read_on_the_lifecycle_actions_and_no_others() -> None:
    assert (
        frozenset({"opened", "reopened", "edited", "closed", "synchronize", "stacked"})
        == STACK_ACTIONS
    )
