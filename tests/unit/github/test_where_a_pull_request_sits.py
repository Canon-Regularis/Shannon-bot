"""What a pull request says about its branches and its stack, and what is kept of it. Issue #289."""

from __future__ import annotations

from typing import Any

import pytest

from shannon.domain.models import RepositorySnapshot
from shannon.domain.stacks import StackRef
from shannon.github import mapping
from shannon.github.mapping import LONGEST_REF
from shannon.github.webhooks.pull_request import parse_pull_request_event
from tests.support import github_payloads as payloads

REPO = RepositorySnapshot(
    github_repo_id=1, owner="acme", name="widget", html_url="https://github.com/acme/widget"
)
HOME = {"id": 1, "name": "widget"}
FORK = {"id": 2, "name": "widget"}


def _pull(**fields: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": 5,
        "number": 7,
        "base": {"ref": "main", "repo": HOME},
        "head": {"ref": "feat-a", "repo": HOME},
    }
    body.update(fields)
    return body


def _snapshot(**fields: Any) -> Any:
    found = mapping.pull_request(_pull(**fields), REPO)
    assert found is not None
    return found


class TestTheBranches:
    def test_both_are_carried(self) -> None:
        found = _snapshot()

        assert (found.base_ref, found.head_ref) == ("main", "feat-a")

    def test_a_fork_s_head_is_not_kept(self) -> None:
        """A fork's branch is often called `main`, and every pull request targeting `main` would
        read as stacked on it."""
        found = _snapshot(head={"ref": "main", "repo": FORK})

        assert (found.base_ref, found.head_ref) == ("main", "")

    def test_a_deleted_fork_s_head_is_not_kept(self) -> None:
        """GitHub sends a null repository once the fork is gone."""
        assert _snapshot(head={"ref": "feat-a", "repo": None}).head_ref == ""

    def test_a_head_with_no_repository_is_not_kept(self) -> None:
        assert _snapshot(head={"ref": "feat-a"}).head_ref == ""

    def test_a_name_too_long_to_index_is_no_name(self) -> None:
        """A btree entry over about 2.7 kB fails the insert, which would stall the delivery."""
        long = "b" * (LONGEST_REF + 1)

        found = _snapshot(base={"ref": long, "repo": HOME}, head={"ref": long, "repo": HOME})

        assert (found.base_ref, found.head_ref) == ("", "")

    def test_the_longest_name_kept_is_kept(self) -> None:
        name = "b" * LONGEST_REF

        assert _snapshot(base={"ref": name, "repo": HOME}).base_ref == name

    def test_the_length_is_counted_in_bytes(self) -> None:
        """The index limit is in bytes, and a branch name can be any UTF-8."""
        name = "é" * (LONGEST_REF // 2 + 1)

        assert _snapshot(base={"ref": name, "repo": HOME}).base_ref == ""

    @pytest.mark.parametrize("ref", ["", None, 7, [], {}])
    def test_a_ref_that_is_not_a_name_is_empty(self, ref: object) -> None:
        found = _snapshot(base={"ref": ref, "repo": HOME}, head={"ref": ref, "repo": HOME})

        assert (found.base_ref, found.head_ref) == ("", "")

    def test_the_issues_shape_has_neither(self) -> None:
        found = mapping.pull_request({"id": 5, "number": 7}, REPO)

        assert found is not None
        assert (found.base_ref, found.head_ref, found.stack) == ("", "", None)


class TestTheStack:
    def test_a_whole_stack_is_carried(self) -> None:
        stack = {"number": 42, "position": 2, "size": 3, "base": {"ref": "main", "sha": "a"}}

        assert _snapshot(stack=stack).stack == StackRef(
            number=42, position=2, size=3, base_ref="main"
        )

    def test_no_stack_is_none(self) -> None:
        assert _snapshot().stack is None
        assert _snapshot(stack=None).stack is None

    def test_a_stack_with_no_base_keeps_the_rest(self) -> None:
        found = _snapshot(stack={"number": 42, "position": 1, "size": 2})

        assert found.stack == StackRef(number=42, position=1, size=2, base_ref="")

    @pytest.mark.parametrize(
        "broken",
        [
            {"position": 1, "size": 2},
            {"number": 0, "position": 1, "size": 2},
            {"number": "42", "position": 1, "size": 2},
            {"number": True, "position": 1, "size": 2},
        ],
    )
    def test_a_stack_with_no_usable_number_is_dropped(self, broken: object) -> None:
        """Nothing names the stack to read."""
        assert _snapshot(stack=broken).stack is None

    @pytest.mark.parametrize(
        "unplaced",
        [
            {"number": 42},
            {"number": 42, "size": 2},
            {"number": 42, "position": 1},
            {"number": 42, "position": 0, "size": 2},
            {"number": 42, "position": 3, "size": 2},
            {"number": 42, "position": 1.0, "size": 2},
            {"number": 42, "position": True, "size": True},
        ],
    )
    def test_a_stack_with_no_usable_place_keeps_its_number(self, unplaced: object) -> None:
        """The number is enough to read the stack whole; a half place is dropped, not guessed."""
        assert _snapshot(stack=unplaced).stack == StackRef(number=42)


class TestADelivery:
    def test_the_payload_s_stack_is_read(self) -> None:
        stack = {"number": 42, "position": 1, "size": 2, "base": {"ref": "main"}}
        found = parse_pull_request_event("synchronize", payloads.pull_request_event(stack=stack))

        assert found is not None
        assert found.stack == StackRef(number=42, position=1, size=2, base_ref="main")

    def test_a_stacked_delivery_s_top_level_stack_is_read(self) -> None:
        """`stacked` may carry the stack beside the pull request rather than on it."""
        body = payloads.pull_request_event("stacked")
        body["stack"] = {"number": 42, "position": 2, "size": 2}

        found = parse_pull_request_event("stacked", body)

        assert found is not None
        assert found.stack == StackRef(number=42, position=2, size=2)

    def test_the_pull_request_s_own_stack_wins(self) -> None:
        body = payloads.pull_request_event(
            "stacked", stack={"number": 43, "position": 1, "size": 1}
        )
        body["stack"] = {"number": 42, "position": 2, "size": 2}

        found = parse_pull_request_event("stacked", body)

        assert found is not None
        assert found.stack is not None and found.stack.number == 43

    def test_the_test_payload_s_branches_are_read(self) -> None:
        found = parse_pull_request_event("opened", payloads.pull_request_event())

        assert found is not None
        assert (found.base_ref, found.head_ref) == ("main", "feature")


class TestTheDefaultBranch:
    def test_it_is_carried(self) -> None:
        found = mapping.repository(
            {"id": 5, "name": "widget", "owner": {"login": "acme"}, "default_branch": "trunk"}
        )

        assert found is not None
        assert found.default_branch == "trunk"

    @pytest.mark.parametrize("branch", ["", None, 7, [], {}])
    def test_one_that_is_not_a_name_is_none(self, branch: object) -> None:
        found = mapping.repository(
            {"id": 5, "name": "widget", "owner": {"login": "acme"}, "default_branch": branch}
        )

        assert found is not None
        assert found.default_branch is None

    def test_none_given_is_none(self) -> None:
        found = mapping.repository({"id": 5, "name": "widget", "owner": {"login": "acme"}})

        assert found is not None
        assert found.default_branch is None


class TestTheBaseItHad:
    def test_it_is_read_from_what_changed(self) -> None:
        assert mapping.base_was({"changes": {"base": {"ref": {"from": "feat-a"}}}}) == "feat-a"

    @pytest.mark.parametrize(
        "payload",
        [
            {},
            {"changes": None},
            {"changes": {"title": {"from": "An older title"}}},
            {"changes": {"base": "feat-a"}},
            {"changes": {"base": {"sha": {"from": "a" * 40}}}},
            {"changes": {"base": {"ref": "feat-a"}}},
            {"changes": {"base": {"ref": {}}}},
            {"changes": {"base": {"ref": {"from": 7}}}},
            {"changes": {"base": {"ref": {"from": ""}}}},
            {"changes": {"base": {"ref": {"from": "b" * (LONGEST_REF + 1)}}}},
        ],
    )
    def test_anything_else_is_no_change_of_base(self, payload: dict[str, Any]) -> None:
        assert mapping.base_was(payload) is None
