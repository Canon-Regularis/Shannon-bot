"""Which deliveries are a state move, and which of the three they are.

Read off the snapshot rather than the payload, so this is the whole of the question: an action
and, for a closed pull request, whether it was merged. The merge flag itself is reconciled in
`github/mapping.py`, which reads both `merged` and `merged_at` because GitHub sends it either way
round, and asking the snapshot is what keeps that rule in one place.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import pytest

from shannon.domain.enums import StateChange
from shannon.domain.models import (
    Actor,
    IssueSnapshot,
    PullRequestSnapshot,
    RepositorySnapshot,
)
from shannon.domain.stacks import StackRef
from shannon.domain.state_changes import STATE_ACTIONS, merged_into, state_change_of

pytestmark = pytest.mark.unit

REPO = RepositorySnapshot(
    github_repo_id=1,
    owner="Canon-Regularis",
    name="Shannon-bot",
    html_url="https://github.com/Canon-Regularis/Shannon-bot",
)
WHEN = datetime(2026, 8, 10, 12, 0, tzinfo=UTC)

# Issue #270. Written out rather than splatted from one shared dict: a dict of mixed values is a
# `dict[str, object]` to a type checker, so a misspelled or mistyped field went unchecked.
PULL_REQUEST = PullRequestSnapshot(
    repository=REPO,
    github_object_id=100,
    number=7,
    title="Add the webhook endpoint",
    html_url="https://github.com/Canon-Regularis/Shannon-bot/pull/7",
    state="open",
    author=Actor("octocat"),
    updated_at=WHEN,
)
ISSUE = IssueSnapshot(
    repository=REPO,
    github_object_id=100,
    number=7,
    title="Add the webhook endpoint",
    html_url="https://github.com/Canon-Regularis/Shannon-bot/pull/7",
    state="open",
    author=Actor("octocat"),
    updated_at=WHEN,
)


def test_a_closed_issue_is_a_close() -> None:
    closed = replace(ISSUE, state="closed")

    assert state_change_of("closed", closed) is StateChange.CLOSED


def test_a_closed_pull_request_is_a_close() -> None:
    closed = replace(PULL_REQUEST, state="closed")

    assert state_change_of("closed", closed) is StateChange.CLOSED


def test_a_merged_pull_request_is_a_merge() -> None:
    """GitHub has no `merged` action. A merge arrives as a close with a flag beside it, and work
    finished reads differently from work abandoned."""
    merged = replace(PULL_REQUEST, state="closed", merged=True)

    assert state_change_of("closed", merged) is StateChange.MERGED


def test_a_reopened_item_is_a_reopen() -> None:
    reopened = replace(ISSUE, state="open")

    assert state_change_of("reopened", reopened) is StateChange.REOPENED


def test_the_two_actions_that_move_a_state_are_the_only_ones_read() -> None:
    """Every other action carries the item's state too. An item that reads closed on an `edited`
    delivery did not just close: it was closed already, and something else about it changed."""
    assert set(STATE_ACTIONS) == {"closed", "reopened"}


@pytest.mark.parametrize(
    "action", ["opened", "edited", "labeled", "unlabeled", "assigned", "review_requested"]
)
def test_an_action_that_moves_no_state_says_nothing(action: str) -> None:
    already_closed = replace(ISSUE, state="closed")

    assert state_change_of(action, already_closed) is None


class TestWhereAMergeWent:
    """Issue #289. Named only where it is not the default branch, since that is what "Merged"
    already says."""

    KNOWN = replace(REPO, default_branch="main")

    def _merged(self, base: str, **fields: object) -> PullRequestSnapshot:
        merged = replace(
            PULL_REQUEST, repository=self.KNOWN, state="closed", merged=True, base_ref=base
        )
        return replace(merged, **fields)  # type: ignore[arg-type]

    def test_another_branch_is_named(self) -> None:
        assert merged_into(self._merged("feat-a"), native=False) == "feat-a"

    def test_the_default_branch_is_not(self) -> None:
        assert merged_into(self._merged("main"), native=False) == ""

    def test_nothing_is_where_the_default_branch_is_not_known(self) -> None:
        assert merged_into(self._merged("feat-a", repository=REPO), native=False) == ""

    def test_a_stack_s_layer_went_into_the_stack_s_base(self) -> None:
        """Whatever its own base still says, and whether its row is placed yet or not."""
        layer = self._merged("feat-a", stack=StackRef(42, 2, 2, base_ref="release"))

        assert merged_into(layer, native=True) == "release"
        assert merged_into(layer, native=False) == "release"

    @pytest.mark.parametrize("base", ["main", ""])
    def test_a_stack_on_the_default_branch_or_on_none_known_names_nothing(self, base: str) -> None:
        layer = self._merged("feat-a", stack=StackRef(42, 2, 2, base_ref=base))

        assert merged_into(layer, native=True) == ""

    def test_a_stack_s_layer_whose_payload_names_no_stack_names_nothing(self) -> None:
        assert merged_into(self._merged("feat-a"), native=True) == ""

    def test_one_that_did_not_merge_went_nowhere(self) -> None:
        assert merged_into(self._merged("feat-a", merged=False), native=False) == ""

    def test_an_issue_never_does(self) -> None:
        assert merged_into(replace(ISSUE, state="closed"), native=False) == ""
