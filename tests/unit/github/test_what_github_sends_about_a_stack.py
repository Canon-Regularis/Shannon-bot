"""The bodies GitHub really sends about a stack, and about a base it changed itself. Issue #351.

Taken from a scratch repository on 2026-12-30: the lower of two pull requests stacked by hand was
merged, and a GitHub stack of three was landed, the bottom one first. Cut down to the fields
anything here could read, with the repository, branches, numbers, ids and hashes of these tests put
in. The shape is GitHub's: which fields are there, how they are nested, and which are null.
"""

from __future__ import annotations

from typing import Any

from shannon.domain.stacks import StackPullRequest, StackRef, StackSnapshot
from shannon.github import mapping
from shannon.github.webhooks.pull_request import parse_pull_request_event
from tests.support import github_payloads as payloads

MERGED_AT = "2026-12-30T01:11:43Z"

# What an `edited` carries when GitHub changes the base itself: in a chain made by hand, once it has
# deleted the merged branch, and in a GitHub stack, once the layer below has merged.
MOVED_BY_GITHUB = {"base": {"ref": {"from": "feat-a"}, "sha": {"from": "a" * 40}}}

# On the pull request of every delivery while it is in a stack. This is the second of three, on the
# `edited` that came after the first had merged.
SECOND_OF_THREE = {
    "id": 9000001,
    "number": 42,
    "base": {"ref": "main", "sha": "b" * 40},
    "size": 3,
    "position": 2,
}


def _edited(**fields: Any) -> dict[str, Any]:
    return {**payloads.pull_request_event("edited", **fields), "changes": MOVED_BY_GITHUB}


def _listed(number: int, head: str, base: str, *, merged: bool) -> dict[str, Any]:
    """One layer as the stacks endpoint lists it."""
    repo = {
        "id": payloads.REPO_ID,
        "url": f"https://api.github.com/repos/{payloads.OWNER}/{payloads.REPO}",
        "name": payloads.REPO,
    }
    return {
        "url": f"{repo['url']}/pulls/{number}",
        "id": payloads.PR_ID + number,
        "number": number,
        "head": {"ref": head, "sha": "c" * 40, "repo": repo},
        "base": {"ref": base, "sha": "d" * 40, "repo": repo},
        "node_id": f"PR_{number}",
        "title": f"Layer {number}",
        "state": "closed" if merged else "open",
        "merged_at": MERGED_AT if merged else None,
        "draft": False,
        "html_url": f"https://github.com/{payloads.OWNER}/{payloads.REPO}/pull/{number}",
        "user": payloads.user("octocat", 583231),
    }


def _stack(*layers: dict[str, Any], is_open: bool) -> dict[str, Any]:
    return {
        "id": 9000001,
        "number": 42,
        "node_id": "PRS_42",
        "url": f"https://api.github.com/repos/{payloads.OWNER}/{payloads.REPO}/stacks/42",
        "base": {"ref": "main"},
        "open": is_open,
        "created_at": "2026-12-30T01:09:25Z",
        "pull_requests": list(layers),
    }


class TestABaseGitHubChangedItself:
    def test_the_delivery_names_the_old_base(self) -> None:
        """Without it no thread would say "Now targets" when GitHub moves a layer."""
        event = parse_pull_request_event("edited", _edited())

        assert event is not None
        assert event.base_ref == "main"
        assert mapping.base_was(_edited()) == "feat-a"

    def test_a_layer_of_a_stack_keeps_its_place_on_it(self) -> None:
        """The merged layer below still counts, so the second of three does not become the first."""
        event = parse_pull_request_event("edited", _edited(stack=SECOND_OF_THREE))

        assert event is not None
        assert event.stack == StackRef(number=42, position=2, size=3, base_ref="main")
        assert mapping.base_was(_edited(stack=SECOND_OF_THREE)) == "feat-a"


class TestTheListOfAStack:
    def test_a_merged_layer_stays_on_it_in_its_place(self) -> None:
        """The bottom note and the landing are read off this."""
        body = _stack(
            _listed(101, "feat-a", "main", merged=True),
            _listed(102, "feat-b", "main", merged=False),
            _listed(103, "feat-c", "feat-b", merged=False),
            is_open=True,
        )

        assert mapping.stack(body) == StackSnapshot(
            number=42,
            open=True,
            base_ref="main",
            layers=(
                StackPullRequest(101, open=False, merged=True, head_ref="feat-a", base_ref="main"),
                StackPullRequest(102, open=True, merged=False, head_ref="feat-b", base_ref="main"),
                StackPullRequest(
                    103, open=True, merged=False, head_ref="feat-c", base_ref="feat-b"
                ),
            ),
        )

    def test_a_landed_stack_still_lists_every_layer(self) -> None:
        """The last two merged together, and the last one still has the base it had."""
        found = mapping.stack(
            _stack(
                _listed(101, "feat-a", "main", merged=True),
                _listed(102, "feat-b", "main", merged=True),
                _listed(103, "feat-c", "feat-b", merged=True),
                is_open=False,
            )
        )

        assert found is not None
        assert found.open is False
        assert [(layer.number, layer.merged) for layer in found.layers] == [
            (101, True),
            (102, True),
            (103, True),
        ]
        assert found.layers[-1].base_ref == "feat-b"
