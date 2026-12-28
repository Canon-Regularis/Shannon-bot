"""Pull requests stacked by hand, followed through their threads. Issue #289.

GitHub sends nothing about a chain, since it knows of none: each pull request is opened on another
one's branch and that is all there is. So the chain is worked out from the rows on every lifecycle
delivery, and what it says is said in the threads of pull requests the delivery is not about.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from shannon.db.stores.pull_request_stacks import PullRequestStackStore
from shannon.domain.models import PullRequestSnapshot
from shannon.domain.stacks import Place, StackPullRequest, StackSnapshot
from shannon.github.errors import GitHubNotFoundError, GitHubRateLimitError, GitHubUnavailableError
from shannon.services.sync import stacks as stack_lines
from shannon.services.sync.stacks import StackLock
from tests.support import github_payloads as payloads
from tests.support.layers import MERGED, REPO_FULL, Layers
from tests.support.stack import deliver

pytestmark = pytest.mark.integration


async def _three(layers: Layers) -> None:
    await layers.opened(7)
    await layers.opened(8, "feat-7")
    await layers.opened(9, "feat-8")


def _ref(number: int, position: int, size: int) -> dict[str, Any]:
    return {"number": number, "position": position, "size": size, "base": {"ref": "main"}}


def _listed(number: int, *layers: int) -> StackSnapshot:
    return StackSnapshot(
        number=number,
        open=True,
        base_ref="main",
        layers=tuple(StackPullRequest(n, open=True, merged=False) for n in layers),
    )


class TestForming:
    async def test_every_block_shows_the_chain_and_nobody_is_told(self, layers: Layers) -> None:
        await _three(layers)

        seven, eight, nine = [await layers.thread(n) for n in (7, 8, 9)]
        assert f"Chain from #7 · layer 1 of 3 · #8 <#{eight}> · #9 <#{nine}>" in (
            await layers.block(7)
        )
        assert f"Chain from #7 · layer 2 of 3 · #7 <#{seven}> · #9 <#{nine}>" in (
            await layers.block(8)
        )
        assert f"Chain from #7 · layer 3 of 3 · #7 <#{seven}> · #8 <#{eight}>" in (
            await layers.block(9)
        )
        for number in (7, 8, 9):
            assert not await layers.said(number)
            row = await layers.row(number)
            assert row.stack_shown_revision == row.stack_revision

    async def test_the_parent_may_come_last(self, layers: Layers) -> None:
        await layers.opened(8, "feat-9")
        assert await layers.place(8) == (None, None, None, None)

        await layers.opened(9)

        assert await layers.place(8) == (9, 2, 2, False)
        assert "Chain from #9 · layer 2 of 2" in await layers.block(8)

    async def test_the_branches_alone_make_no_chain_without_the_default_branch(
        self, layers: Layers
    ) -> None:
        repository = payloads.repository()
        del repository["default_branch"]
        await layers.opened(7, repository=repository)

        await layers.opened(8, "feat-7", repository=repository)

        assert await layers.place(8) == (None, None, None, None)

    async def test_a_fork_s_branch_of_the_same_name_is_nobody_s_parent(
        self, layers: Layers
    ) -> None:
        elsewhere = payloads.repository(id=payloads.REPO_ID + 1)
        await layers.opened(7, head={"ref": "feat-7", "sha": "c" * 40, "repo": elsewhere})

        await layers.opened(8, "feat-7")

        assert await layers.place(8) == (None, None, None, None)

    async def test_ordinary_work_on_a_long_lived_branch_is_no_chain(self, layers: Layers) -> None:
        """`develop` into `main` is open, and closing it blocks nobody."""
        await layers.opened(49, "develop")
        await layers.merged(49)
        develop = {"ref": "develop", "sha": "c" * 40, "repo": payloads.repository()}
        await layers.opened(50, head=develop)
        await layers.opened(51, "develop")

        assert await layers.place(51) == (None, None, None, None)
        await layers.closed(50)

        assert not await layers.said(51)


class TestLanding:
    async def test_from_the_bottom_up_with_github_moving_each_layer(self, layers: Layers) -> None:
        await _three(layers)

        await layers.merged(7)
        await layers.moved(8, "main")
        await layers.merged(8)
        await layers.moved(9, "main")
        await layers.merged(9)

        landed = "### ✅ Chain from #7 landed\nEvery layer in it is merged into `main`."
        bottom = "### 📚 Now the bottom of the chain from #7\nEvery layer below it is merged."
        merged = "### 🟣 Merged\n-# This thread is locked and archived."
        assert await layers.said(7) == [merged, landed]
        assert await layers.said(8) == [
            bottom,
            "### 🎯 Now targets `main`\nWas `feat-7`.",
            merged,
            landed,
        ]
        assert await layers.said(9) == [
            bottom,
            "### 🎯 Now targets `main`\nWas `feat-8`.",
            merged,
            landed,
        ]

    async def test_the_threads_of_what_landed_are_shut_again(self, layers: Layers) -> None:
        await layers.opened(7)
        await layers.opened(8, "feat-7")
        await layers.merged(7)
        await layers.moved(8, "main")

        await layers.merged(8)

        for number in (7, 8):
            thread = layers.threads.threads[await layers.thread(number)]
            assert (thread.locked, thread.archived) == (True, True)

    async def test_each_close_is_told(self, layers: Layers) -> None:
        await _three(layers)
        await layers.closed(8)
        await layers.send("reopened", 8, state="open")

        await layers.closed(8)

        assert len(await layers.said(9, "Blocked: #8 closed without merging")) == 2

    async def test_a_layer_closed_blocks_the_ones_above(self, layers: Layers) -> None:
        await _three(layers)

        await layers.closed(8)

        assert await layers.said(9) == [
            "### ⛔ Blocked: #8 closed without merging\n#8 is below this one in the chain from #7."
        ]
        assert not await layers.said(7)

    async def test_nobody_is_the_bottom_while_a_native_layer_is_below(self, layers: Layers) -> None:
        """#6 is in a GitHub stack, so it is in no chain. Its branch still has it open."""
        layers.github.stacks[(REPO_FULL, 42)] = _listed(42, 6)
        await layers.opened(6, stack=_ref(42, 1, 1))
        await layers.opened(8)
        await layers.opened(9, "feat-8")
        await layers.moved(8, "feat-6")

        await layers.merged(8)

        assert not await layers.said(9)
        assert await layers.said(6, "#8 was merged into this branch")

    async def test_a_thread_with_stack_off_is_not_told(self, layers: Layers) -> None:
        await _three(layers)
        await layers.stack_off(8)

        await layers.merged(7)

        assert not await layers.said(8)
        assert "Chain from #7" in await layers.block(8)


class TestBesideAGitHubStack:
    async def test_stack_7_and_the_chain_from_7_do_not_mix(self, layers: Layers) -> None:
        await layers.opened(7)
        await layers.opened(8, "feat-7")
        layers.github.stacks[(REPO_FULL, 7)] = _listed(7, 20, 21)

        await layers.opened(20, stack=_ref(7, 1, 2))
        await layers.opened(21, "feat-20", stack=_ref(7, 2, 2))

        assert await layers.place(8) == (7, 2, 2, False)
        assert await layers.place(21) == (7, 2, 2, True)
        assert f"Chain from #7 · layer 1 of 2 · #8 <#{await layers.thread(8)}>" in (
            await layers.block(7)
        )
        assert f"#7 · layer 1 of 2 · #21 <#{await layers.thread(21)}>" in await layers.block(20)

        # Nor is GitHub asked for a stack 7 on behalf of a layer whose chain has that name.
        layers.github.stack_calls.clear()
        await layers.send("synchronize", 8)

        assert not layers.github.stack_calls
        assert await layers.place(8) == (7, 2, 2, False)

    async def test_a_stack_not_read_yet_is_no_chain(self, layers: Layers) -> None:
        """Its layers' branches come from labels, which read no stack, and another pull request's
        delivery works the chains out before their own do."""
        await layers.send("labeled", 7, base="main", stack=_ref(42, 1, 2))
        await layers.send("labeled", 8, base="feat-7", stack=_ref(42, 2, 2))
        # One that leaves the stack off, as a read from GitHub may, is not taken for leaving it.
        await layers.send("labeled", 7, stack=None)
        await layers.send("labeled", 8, stack=None)

        await layers.opened(20)

        assert (await layers.row(8)).pr_base_ref == "feat-7"
        assert (await layers.row(7)).pr_names_stack is True
        assert await layers.place(7) == (None, None, None, None)
        assert await layers.place(8) == (None, None, None, None)

    async def test_a_chain_made_into_a_stack_moves_over(self, layers: Layers) -> None:
        await layers.opened(7)
        await layers.opened(8, "feat-7")
        layers.github.stacks[(REPO_FULL, 42)] = _listed(42, 7, 8)

        await layers.send("stacked", 7, stack=_ref(42, 1, 2))
        assert await layers.place(8) == (None, None, None, None)
        await layers.send("stacked", 8, stack=_ref(42, 2, 2))

        assert await layers.place(7) == (42, 1, 2, True)
        assert await layers.place(8) == (42, 2, 2, True)
        assert await layers.said(8) == ["### 📚 Joined stack #42\nLayer 2 of 2."]

    async def test_one_that_left_its_stack_can_be_in_a_chain(self, layers: Layers) -> None:
        layers.github.stacks[(REPO_FULL, 42)] = _listed(42, 7, 8)
        await layers.opened(7, stack=_ref(42, 1, 2))
        await layers.opened(8, "feat-7", stack=_ref(42, 2, 2))
        del layers.github.stacks[(REPO_FULL, 42)]

        await layers.send("synchronize", 7, stack=None)
        await layers.send("synchronize", 8, stack=None)

        assert (await layers.row(8)).pr_names_stack is False
        assert await layers.place(8) == (7, 2, 2, False)

    async def test_a_push_a_label_overtook_still_says_it_left_its_stack(
        self, layers: Layers
    ) -> None:
        """The sync turns the push away as older than the label, which never says such a thing."""
        layers.github.stacks[(REPO_FULL, 42)] = _listed(42, 7, 8)
        await layers.opened(7, stack=_ref(42, 1, 2))
        await layers.opened(8, "feat-7", stack=_ref(42, 2, 2))
        del layers.github.stacks[(REPO_FULL, 42)]
        await layers.send("synchronize", 7, stack=None)
        push = layers.payload("synchronize", 8, stack=None)
        await layers.send("labeled", 8)

        await deliver(layers.client, "pull_request", push, delivery="late")

        assert (await layers.row(8)).pr_names_stack is False
        assert await layers.place(8) == (7, 2, 2, False)

    async def test_a_line_said_and_not_written_is_not_said_again_over_a_chain(
        self, layers: Layers, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#8 is told it joined, and another worker writes it into a chain before its place in the
        stack is written. The delivery is tried again."""
        await layers.opened(8)
        layers.github.stacks[(REPO_FULL, 42)] = _listed(42, 8)
        row, real, raced = await layers.row(8), layers.threads.post, []

        async def then_a_chain_is_written(**kwargs: Any) -> int:
            posted = await real(**kwargs)
            if "Joined stack" in kwargs["panel"].text:
                raced.append(True)
                async with layers.sessionmaker() as session, session.begin():
                    assert await PullRequestStackStore(session).remember(
                        row.id, Place(8, 1, 2, native=False), row.stack_revision
                    )
            return posted

        monkeypatch.setattr(layers.threads, "post", then_a_chain_is_written)
        await layers.send("stacked", 8, stack=_ref(42, 1, 1))

        assert raced == [True]
        assert len(await layers.said(8, "Joined stack #42")) == 1
        assert await layers.place(8) == (42, 1, 1, True)


class TestTwoAtOnce:
    async def test_a_delivery_waits_for_the_chains_to_be_let_go_of(
        self, layers: Layers, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The pass holding them may have read the rows before this delivery's was written, so
        this one works them out again after it rather than trust what it finds."""
        await layers.opened(7)
        repository = (await layers.row(7)).repository_id
        original, waiting = StackLock.held, asyncio.Event()

        def noting(self: StackLock, **kwargs: Any) -> Any:
            if list(kwargs["keys"]) == ["chains"]:
                waiting.set()
            return original(self, **kwargs)

        async with StackLock(layers.sessionmaker).held(repository_id=repository, keys=["chains"]):
            monkeypatch.setattr(StackLock, "held", noting)
            opening = asyncio.create_task(layers.opened(8, "feat-7"))
            await asyncio.wait_for(waiting.wait(), 20)
            await asyncio.sleep(0.2)
            assert not opening.done()
            assert await layers.place(8) == (None, None, None, None)
        await opening

        assert await layers.place(8) == (7, 2, 2, False)

    async def test_it_works_them_out_from_what_the_other_left(
        self, layers: Layers, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Before the wait the rows say all there is to say, and the pass ahead, planned from rows
        read earlier, takes the chain apart."""
        await layers.opened(7)
        await layers.opened(8, "feat-7")
        rows = [await layers.row(number) for number in (7, 8)]
        original, waiting = StackLock.held, asyncio.Event()

        def noting(self: StackLock, **kwargs: Any) -> Any:
            if list(kwargs["keys"]) == ["chains"]:
                waiting.set()
            return original(self, **kwargs)

        lock = StackLock(layers.sessionmaker)
        async with lock.held(repository_id=rows[0].repository_id, keys=["chains"]):
            monkeypatch.setattr(StackLock, "held", noting)
            pushing = asyncio.create_task(layers.send("synchronize", 8))
            await asyncio.wait_for(waiting.wait(), 20)
            async with layers.sessionmaker() as session, session.begin():
                for row in rows:
                    assert await PullRequestStackStore(session).forget(row.id, row.stack_revision)
        await pushing

        assert await layers.place(8) == (7, 2, 2, False)


class TestTheRedraws:
    @pytest.mark.parametrize(
        "error",
        [
            GitHubUnavailableError("GitHub did not answer"),
            GitHubUnavailableError("GitHub is down", status=503),
            GitHubRateLimitError("slow down", retry_after=60),
        ],
    )
    async def test_github_being_down_ends_them_at_the_first(
        self, layers: Layers, error: Exception
    ) -> None:
        """Every pull request's delivery pays what is owed, so one timeout each is the most an
        outage may cost."""
        await _three(layers)
        layers.github.pull_request_calls.clear()
        layers.github.error = error

        await layers.opened(10, "feat-9")

        assert len(layers.github.pull_request_calls) == 1
        assert await layers.place(10) == (7, 4, 4, False)

        layers.github.error = None
        await layers.opened(20)

        for number in (7, 8, 9, 10):
            assert "of 4" in await layers.block(number)

    @pytest.mark.parametrize(
        "error", [GitHubNotFoundError("gone"), GitHubUnavailableError("gone", status=410)]
    )
    async def test_one_github_will_not_answer_for_does_not_stop_the_rest(
        self, layers: Layers, error: Exception
    ) -> None:
        await _three(layers)

        class _AllButSeven(dict[tuple[str, int], PullRequestSnapshot]):
            def __getitem__(self, key: tuple[str, int]) -> PullRequestSnapshot:
                if key == (REPO_FULL, 7):
                    raise error
                return super().__getitem__(key)

        layers.github.pull_requests = _AllButSeven(layers.github.pull_requests)

        await layers.opened(10, "feat-9")

        assert "of 3" in await layers.block(7)
        for number in (8, 9, 10):
            assert "of 4" in await layers.block(number)

    async def test_what_this_delivery_wrote_goes_before_what_others_left(
        self, layers: Layers, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await layers.opened(5)
        await layers.opened(7)
        async with layers.sessionmaker() as session, session.begin():
            five = await layers.row(5)
            assert await PullRequestStackStore(session).touch(five.id, five.stack_revision)
        monkeypatch.setattr(stack_lines, "MOST_REDRAWS", 2)

        await layers.opened(8, "feat-7")

        assert "of 2" in await layers.block(7)
        assert "of 2" in await layers.block(8)
        owing = await layers.row(5)
        assert owing.stack_shown_revision < owing.stack_revision
        await layers.opened(20)
        paid = await layers.row(5)
        assert paid.stack_shown_revision == paid.stack_revision


class TestAFinishedPullRequest:
    async def test_it_links_nothing_new(self, layers: Layers) -> None:
        await layers.opened(7)

        await layers.send("closed", 8, base="feat-7", **MERGED)

        assert await layers.place(7) == (None, None, None, None)
