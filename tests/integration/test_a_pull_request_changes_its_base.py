"""A pull request given another base says which. Issue #289.

It was a redraw nobody saw. What a pull request will merge into is most of what a reader needs to
know about it, whether somebody moved it or GitHub did, once the branch it was on had merged.
"""

from __future__ import annotations

import pytest

from shannon.discord_bot.errors import DiscordUnreachableError
from shannon.github.errors import GitHubUnavailableError
from tests.support.layers import Layers
from tests.support.stack import deliver

pytestmark = pytest.mark.integration

SAID = "### 🎯 Now targets `main`\nWas `release`."


class TestANewBase:
    async def test_the_thread_is_told_what_it_is_and_what_it_was(self, layers: Layers) -> None:
        await layers.opened(7, "release")

        await layers.moved(7, "main")

        assert await layers.said(7) == [SAID]
        assert (await layers.row(7)).pr_base_ref == "main"

    async def test_each_change_is_told(self, layers: Layers) -> None:
        await layers.opened(7, "release")

        await layers.moved(7, "main")
        await layers.moved(7, "release")
        await layers.moved(7, "main")

        assert len(await layers.said(7, "Now targets")) == 3

    async def test_a_retry_does_not_say_it_twice(
        self, layers: Layers, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The line is said, then the stack is read and GitHub's answer is not carried out."""
        await layers.opened(7, "release")
        real = layers.threads.post
        failed: list[bool] = []

        async def once_unreachable(**kwargs: object) -> int:
            if "Joined stack" in kwargs["panel"].text and not failed:  # type: ignore[attr-defined]
                failed.append(any("Now targets" in text for _, text in layers.threads.posts))
                raise DiscordUnreachableError("Discord did not answer")
            return await real(**kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(layers.threads, "post", once_unreachable)
        layers.github.stack_error = GitHubUnavailableError("down")
        stack = {"number": 42, "position": 1, "size": 2, "base": {"ref": "main"}}
        await layers.send(
            "edited", 7, base="main", stack=stack, changes={"base": {"ref": {"from": "release"}}}
        )

        # Said before the stack was looked at, so there was something to say twice.
        assert failed == [True]
        assert await layers.said(7, "Joined stack #42")
        assert await layers.said(7, "Now targets") == [SAID]

    async def test_an_edit_of_something_else_says_nothing(self, layers: Layers) -> None:
        await layers.opened(7)

        await layers.send("edited", 7, changes={"title": {"from": "An older title"}})

        assert not await layers.said(7)

    async def test_a_base_that_is_the_same_says_nothing(self, layers: Layers) -> None:
        await layers.opened(7)

        await layers.moved(7, "main")

        assert not await layers.said(7)

    async def test_only_an_edit_says_it(self, layers: Layers) -> None:
        await layers.opened(7)

        await layers.send("synchronize", 7, changes={"base": {"ref": {"from": "release"}}})

        assert not await layers.said(7)

    async def test_one_a_newer_delivery_overtook_says_nothing(self, layers: Layers) -> None:
        """The row has the newest base, and the delivery that gave it that says its own."""
        await layers.opened(7, "release")
        late = layers.payload("edited", 7, base="a", changes={"base": {"ref": {"from": "release"}}})
        await layers.moved(7, "main")

        await deliver(layers.client, "pull_request", late, delivery="late")

        assert await layers.said(7) == ["### 🎯 Now targets `main`\nWas `a`."]

    async def test_a_name_too_long_to_keep_says_nothing(self, layers: Layers) -> None:
        await layers.opened(7)

        await layers.send("edited", 7, base="b" * 300, changes={"base": {"ref": {"from": "main"}}})

        assert not await layers.said(7)

    async def test_a_thread_with_stack_off_is_not_told(self, layers: Layers) -> None:
        await layers.opened(7, "release")
        await layers.stack_off(7)

        await layers.moved(7, "main")

        assert not await layers.said(7)
