"""A layer GitHub moved, delivered before the merge below it. Issue #347.

GitHub sends the two apart and either may be worked through first: one failed attempt at the
`closed` is enough. The rows cannot say which of two things happened, so GitHub is asked whether the
layer below has merged, and only then.
"""

from __future__ import annotations

import asyncio
from typing import Any, Never

import pytest

from shannon.container import _regenerate
from shannon.github.errors import (
    GitHubAuthError,
    GitHubNotFoundError,
    GitHubRateLimitError,
    GitHubRefusedError,
    GitHubUnavailableError,
)
from shannon.github.transport import cut_off, reads_cut_off_after
from shannon.services.sync import stacks as stack_lines
from shannon.services.sync.stacks import StackLock
from tests.support.layers import MERGED, REPO_FULL, Layers

pytestmark = pytest.mark.integration

LANDED = "Chain from #7 landed"
BOTTOM = "Now the bottom of the chain from #7"


async def _seven_landed(layers: Layers) -> None:
    """#7 ← #9 ← #11 with #7 merged and #9 moved on, each in its own order."""
    await layers.opened(7)
    await layers.opened(9, "feat-7")
    await layers.opened(11, "feat-9")
    await layers.merged(7)
    await layers.moved(9, "main")
    layers.github.pull_request_calls.clear()


async def _places(layers: Layers) -> list[tuple[int | None, int | None, int | None, bool | None]]:
    return [await layers.place(number) for number in (7, 9, 11)]


IN_PLACE = [(7, 1, 3, False), (7, 2, 3, False), (7, 3, 3, False)]
WITHOUT_11 = [(7, 1, 2, False), (7, 2, 2, False), (None, None, None, None)]


class TestTheMergeIsStillOnItsWay:
    async def test_the_chain_is_the_one_the_other_order_leaves(self, layers: Layers) -> None:
        await _seven_landed(layers)
        merge = layers.payload("closed", 9, **MERGED)

        await layers.moved(11, "main")

        assert await _places(layers) == IN_PLACE
        assert len(await layers.said(11, BOTTOM)) == 1
        # Its row is its own delivery's to write, and so is the line in its thread.
        assert (await layers.row(9)).github_state == "open"
        assert not await layers.said(9, "Merged")

        await layers.take(merge)

        assert await _places(layers) == IN_PLACE
        for number in (7, 9, 11):
            assert not await layers.said(number, LANDED)
        assert len(await layers.said(11, BOTTOM)) == 1
        assert len(await layers.said(9, "Merged")) == 1
        assert "Chain from #7 · layer 3 of 3" in await layers.block(11)

        await layers.merged(11)

        for number in (7, 9, 11):
            assert len(await layers.said(number, LANDED)) == 1

    async def test_another_pull_request_s_delivery_in_between_changes_nothing(
        self, layers: Layers
    ) -> None:
        await _seven_landed(layers)
        merge = layers.payload("closed", 9, **MERGED)
        await layers.moved(11, "main")

        await layers.opened(20)

        assert await _places(layers) == IN_PLACE
        await layers.take(merge)
        assert await _places(layers) == IN_PLACE

    async def test_the_top_may_merge_before_it_gets_here(self, layers: Layers) -> None:
        await _seven_landed(layers)
        merge = layers.payload("closed", 9, **MERGED)
        await layers.moved(11, "main")

        await layers.merged(11)
        await layers.take(merge)

        for number in (7, 9, 11):
            assert len(await layers.said(number, LANDED)) == 1

    async def test_two_merges_may_be_on_their_way(self, layers: Layers) -> None:
        await layers.opened(7)
        await layers.opened(9, "feat-7")
        await layers.opened(11, "feat-9")
        first = layers.payload("closed", 7, **MERGED)
        move = layers.moving(9, "main")
        second = layers.payload("closed", 9, **MERGED)

        await layers.moved(11, "main")

        assert await _places(layers) == IN_PLACE
        for held in (second, first, move):
            await layers.take(held)
        assert await _places(layers) == IN_PLACE
        for number in (7, 9, 11):
            assert not await layers.said(number, LANDED)


class TestWhatGitHubIsAsked:
    async def test_nothing_in_a_landing_in_its_own_order(self, layers: Layers) -> None:
        await _seven_landed(layers)

        await layers.merged(9)
        await layers.moved(11, "main")
        await layers.merged(11)

        assert layers.github.pull_request_calls == []

    async def test_once_about_a_layer_somebody_moved_which_then_leaves(
        self, layers: Layers
    ) -> None:
        await _seven_landed(layers)

        await layers.moved(11, "main")

        assert await _places(layers) == WITHOUT_11
        assert not await layers.said(11, BOTTOM)
        assert layers.github.pull_request_calls[0][1] == 9
        layers.github.pull_request_calls.clear()
        await layers.send("synchronize", 11)
        assert layers.github.pull_request_calls == []

    async def test_again_on_each_delivery_until_a_lost_merge_is_put_right(
        self, layers: Layers
    ) -> None:
        """#9's `closed` never gets here. `/regenerate` in its thread reads it from GitHub."""
        await _seven_landed(layers)
        layers.payload("closed", 9, **MERGED)
        await layers.moved(11, "main")
        for _ in range(2):
            layers.github.pull_request_calls.clear()
            await layers.send("synchronize", 11)
            assert layers.github.pull_request_calls == [(REPO_FULL, 9)]

        redraws = _regenerate(layers.sessionmaker, layers.github, layers.threads)
        await redraws.regenerate(thread_id=await layers.thread(9))
        layers.github.pull_request_calls.clear()
        await layers.send("synchronize", 11)

        assert layers.github.pull_request_calls == []
        assert await _places(layers) == IN_PLACE

    async def test_the_chains_are_let_go_of_meanwhile(self, layers: Layers) -> None:
        """One lock covers the whole repository, so nobody may wait there on GitHub."""
        await _seven_landed(layers)
        layers.payload("closed", 9, **MERGED)
        repository = (await layers.row(7)).repository_id
        reached, answer = asyncio.Event(), asyncio.Event()
        layers.github.before_read = (reached, answer)
        moving = asyncio.create_task(layers.moved(11, "main"))
        try:
            await asyncio.wait_for(reached.wait(), 20)

            async with asyncio.timeout(20):
                lock = StackLock(layers.sessionmaker)
                async with lock.held(repository_id=repository, keys=["chains"]):
                    assert not moving.done()
        finally:
            answer.set()
            await moving

        assert await _places(layers) == IN_PLACE


class TestGitHubDoesNotSay:
    @pytest.mark.parametrize(
        "error",
        [
            GitHubNotFoundError("gone"),
            GitHubAuthError("not yours"),
            GitHubRefusedError("no"),
        ],
    )
    async def test_refused_the_layer_leaves_as_its_rows_have_it(
        self, layers: Layers, error: Exception
    ) -> None:
        await _seven_landed(layers)
        move = layers.moving(11, "main")
        layers.github.error = error

        delivery = await layers.take(move)

        assert await _places(layers) == WITHOUT_11
        assert await layers.client.attempts_of(delivery) == 0

    @pytest.mark.parametrize(
        "error",
        [
            GitHubUnavailableError("GitHub did not answer"),
            GitHubRateLimitError("slow down", retry_after=60),
        ],
    )
    async def test_out_nothing_is_written_or_told_until_it_answers(
        self, layers: Layers, error: Exception
    ) -> None:
        await _seven_landed(layers)
        layers.payload("closed", 9, **MERGED)
        move = layers.moving(11, "main")
        layers.github.error = error

        await layers.take(move, expect_retries=True)

        assert await _places(layers) == IN_PLACE
        assert not await layers.said(11, BOTTOM)
        for number in (7, 9):
            assert not await layers.said(number, LANDED)

        layers.github.error = None
        await layers.client.drain()

        assert await _places(layers) == IN_PLACE
        assert len(await layers.said(11, BOTTOM)) == 1
        assert len(await layers.said(11, "Now targets")) == 1

    async def test_too_slow_is_cut_off_and_tried_again(
        self, layers: Layers, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def hangs(owner: str, name: str, number: int) -> Never:
            async with cut_off():
                await asyncio.sleep(60)
            raise AssertionError("not cut off")

        await _seven_landed(layers)
        layers.payload("closed", 9, **MERGED)
        move = layers.moving(11, "main")
        with monkeypatch.context() as slow:
            slow.setattr(layers.github, "get_pull_request", hangs)
            slow.setattr(stack_lines, "CHAIN_READ_SECONDS", 0.05)
            async with asyncio.timeout(30):
                await layers.take(move, expect_retries=True)
        assert not await layers.said(11, BOTTOM)

        await layers.client.drain()

        assert len(await layers.said(11, BOTTOM)) == 1

    async def test_it_has_no_longer_than_the_delivery_has(
        self, layers: Layers, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The delivery has 60 seconds. With all but 8 kept back, less is left than the read may
        take."""
        given: list[float] = []

        def noting(seconds: float) -> Any:
            given.append(seconds)
            return reads_cut_off_after(seconds)

        await _seven_landed(layers)
        monkeypatch.setattr(stack_lines, "reads_cut_off_after", noting)
        monkeypatch.setattr(stack_lines, "DEADLINE_MARGIN_SECONDS", 52.0)

        await layers.take(layers.moving(11, "main"), expect_retries=True)

        assert len(given) == 1
        assert given[0] < 8
