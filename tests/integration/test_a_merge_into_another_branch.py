"""A merge into another pull request's branch says so, there and here. Issue #289.

"Merged" on its own reads as landed. Work merged into another pull request's branch has not
landed: it waits in that one, whose thread said nothing of it.
"""

from __future__ import annotations

import pytest

from tests.fakes.threads import post_failing_for
from tests.support import github_payloads as payloads
from tests.support.layers import MERGED, Layers

pytestmark = pytest.mark.integration

SHUT = "-# This thread is locked and archived."


def _stack(position: int, base: str) -> dict[str, object]:
    return {"number": 42, "position": position, "size": 2, "base": {"ref": base}}


class TestTheHeader:
    async def test_the_branch_and_whose_it_is_are_named(self, layers: Layers) -> None:
        await layers.opened(12)
        await layers.opened(13, "feat-12")

        await layers.merged(13)

        thread = await layers.thread(12)
        assert await layers.said(13) == [
            f"### 🟣 Merged into `feat-12`\nThat is #12's branch: <#{thread}>.\n{SHUT}"
        ]

    async def test_the_thread_is_shut_and_the_status_left_alone_as_for_any_merge(
        self, layers: Layers
    ) -> None:
        await layers.opened(12)
        await layers.opened(13, "feat-12")
        status = (await layers.row(13)).status

        await layers.merged(13)

        row = await layers.row(13)
        assert (row.discord_thread_locked, row.github_state) == (True, "merged")
        assert row.status is status

    async def test_a_merge_into_the_default_branch_is_just_merged(self, layers: Layers) -> None:
        await layers.opened(13)

        await layers.merged(13)

        assert await layers.said(13) == [f"### 🟣 Merged\n{SHUT}"]

    async def test_a_branch_no_pull_request_has_is_named_alone(self, layers: Layers) -> None:
        await layers.opened(13, "release")

        await layers.merged(13)

        assert await layers.said(13) == [f"### 🟣 Merged into `release`\n{SHUT}"]

    async def test_nothing_is_named_where_the_default_branch_is_not_known(
        self, layers: Layers
    ) -> None:
        """It might be the very branch this went into."""
        repository = payloads.repository()
        del repository["default_branch"]
        await layers.opened(13, "feat-12")

        await layers.send("closed", 13, **MERGED, repository=repository)

        assert await layers.said(13) == [f"### 🟣 Merged\n{SHUT}"]

    async def test_a_close_without_a_merge_names_nothing(self, layers: Layers) -> None:
        await layers.opened(13, "release")

        await layers.closed(13)

        assert not await layers.said(13, "release")
        assert await layers.said(13, "Closed")


class TestTheParent:
    async def test_its_thread_hears_what_was_merged_into_it(self, layers: Layers) -> None:
        await layers.opened(12)
        await layers.opened(13, "feat-12")

        await layers.merged(13)

        assert await layers.said(12) == [
            f"### 🟣 #13 was merged into this branch\n<#{await layers.thread(13)}>"
        ]

    async def test_once(self, layers: Layers) -> None:
        await layers.opened(12)
        await layers.opened(13, "feat-12")
        await layers.merged(13)

        await layers.merged(13)

        assert len(await layers.said(12)) == 1

    async def test_every_one_merged_into_it(self, layers: Layers) -> None:
        await layers.opened(12)
        for number in (13, 14):
            await layers.opened(number, "feat-12")
            await layers.merged(number)

        assert [line.splitlines()[0] for line in await layers.said(12)] == [
            "### 🟣 #13 was merged into this branch",
            "### 🟣 #14 was merged into this branch",
        ]

    async def test_not_on_a_later_edit_of_what_was_merged(self, layers: Layers) -> None:
        """Nobody was open on `develop` when it merged. #50 is not told of it weeks later."""
        await layers.opened(13, "develop")
        await layers.merged(13)
        develop = {"ref": "develop", "sha": "c" * 40, "repo": payloads.repository()}
        await layers.opened(50, head=develop)

        await layers.send("edited", 13)

        assert not await layers.said(50)

    @pytest.mark.parametrize("state", ["merged", "closed"])
    async def test_not_one_that_is_finished_itself(self, layers: Layers, state: str) -> None:
        await layers.opened(12)
        await layers.opened(13, "feat-12")
        await (layers.merged(12) if state == "merged" else layers.closed(12))

        await layers.merged(13)

        assert not await layers.said(12, "#13")
        assert not await layers.said(13, "#12's")

    async def test_nobody_where_two_open_pull_requests_share_the_branch(
        self, layers: Layers
    ) -> None:
        shared = {"ref": "shared", "sha": "c" * 40, "repo": payloads.repository()}
        await layers.opened(11, head=shared)
        await layers.opened(12, "release", head=shared)
        await layers.opened(13, "shared")

        await layers.merged(13)

        assert not await layers.said(11)
        assert not await layers.said(12)
        assert await layers.said(13) == [f"### 🟣 Merged into `shared`\n{SHUT}"]

    async def test_not_with_stack_off_in_its_thread(self, layers: Layers) -> None:
        await layers.opened(12)
        await layers.opened(13, "feat-12")
        await layers.stack_off(12)

        await layers.merged(13)

        assert not await layers.said(12)
        assert await layers.said(13, "That is #12's branch")

    async def test_a_deleted_thread_does_not_fail_the_merge(
        self, layers: Layers, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await layers.opened(12)
        await layers.opened(13, "feat-12")
        gone = await layers.thread(12)
        monkeypatch.setattr(layers.threads, "post", post_failing_for(gone, layers.threads.post))

        await layers.merged(13)

        assert await layers.said(13, "Merged into `feat-12`")


class TestAGitHubStack:
    async def test_a_layer_names_the_stack_s_base_not_the_layer_below(self, layers: Layers) -> None:
        """Merging the top layer lands every one below it at once, and each payload may still name
        the layer below as its base."""
        await layers.opened(13, stack=_stack(1, "main"))
        await layers.opened(14, "feat-13", stack=_stack(2, "main"))

        await layers.merged(14)

        assert await layers.said(14, "Merged") == [f"### 🟣 Merged\n{SHUT}"]
        assert not await layers.said(13, "#14 was merged")

    async def test_one_based_on_a_pull_request_tells_it(self, layers: Layers) -> None:
        await layers.opened(5)
        await layers.opened(13, "feat-5", stack=_stack(1, "feat-5"))

        await layers.merged(13)

        assert await layers.said(13, "Merged into `feat-5`\nThat is #5's branch")
        assert await layers.said(5, "#13 was merged into this branch")

    async def test_a_layer_whose_payload_names_no_stack_names_no_branch(
        self, layers: Layers
    ) -> None:
        await layers.opened(13)
        await layers.opened(14, "feat-13", stack=_stack(2, "main"))
        assert (await layers.place(14))[3] is True

        await layers.merged(14, stack=None)

        assert await layers.said(14, "Merged") == [f"### 🟣 Merged\n{SHUT}"]
        assert not await layers.said(13)
