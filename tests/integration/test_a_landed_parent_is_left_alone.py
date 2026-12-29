"""The authors of a parent that landed are not rung for its child. Issue #349.

`#9` is stacked on `#7`. Squash merged or rebase merged, `#7` leaves its own commits off `main`, so
GitHub lists them on `#9` from then on. Driven through the stack the container builds: that `#7` was
below, and that it merged, is what the deliveries before wrote on the rows.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest
import pytest_asyncio

from shannon.db.stores.user_links import UserLinkStore
from shannon.domain.models import Actor, CheckRun, CommitRef
from shannon.domain.stacks import StackPullRequest, StackSnapshot
from shannon.github.errors import GitHubUnavailableError
from tests.support import github_payloads as payloads
from tests.support.layers import MERGED, REPO_FULL, Layers
from tests.support.stack import deliver

pytestmark = pytest.mark.integration

# octocat opened both. bob wrote #7 and alice wrote #9.
ACCOUNTS = {"octocat": 583231, "alice": 900, "bob": 901}
DISCORD = {"octocat": 707, "alice": 808, "bob": 909}

# What `Layers` gives every pull request as its head.
HEAD = "c" * 40
PARENTS = "a" * 40


def commit(sha: str, login: str) -> CommitRef:
    return CommitRef(sha, "work", Actor(login, ACCOUNTS[login]), merge=False)


BOBS = commit(PARENTS, "bob")
ALICES = commit(HEAD, "alice")

GREEN = CheckRun(1, "Tests", "completed", "success", "https://github.com/o/r/runs/1")
RED = CheckRun(1, "Tests", "completed", "failure", "https://github.com/o/r/runs/1")


@pytest_asyncio.fixture
async def child(layers: Layers) -> Layers:
    """#9 on #7, both open and everybody linked. GitHub lists each one's own commit."""
    async with layers.sessionmaker() as session, session.begin():
        for login, discord_user_id in DISCORD.items():
            await UserLinkStore(session).link(
                guild_id=1,
                github_username=login,
                github_user_id=ACCOUNTS[login],
                discord_user_id=discord_user_id,
            )
    await layers.opened(7)
    await layers.opened(9, "feat-7")
    listed(layers, 7, BOBS)
    listed(layers, 9, ALICES)
    layers.github.check_runs[HEAD] = [GREEN]
    return layers


def listed(layers: Layers, number: int, *commits: CommitRef) -> None:
    layers.github.pull_request_commits[(REPO_FULL, number)] = commits


async def landed(layers: Layers, on_the_child: Sequence[CommitRef] = (BOBS, ALICES)) -> None:
    """#7 merged and #9 moved to `main`, with what GitHub lists on #9 after that."""
    await layers.merged(7)
    await layers.moved(9, "main")
    listed(layers, 9, *on_the_child)


async def checked(layers: Layers, delivery: str = "ci", **kwargs: Any) -> None:
    await deliver(
        layers.client,
        "check_suite",
        payloads.check_suite_event(head_sha=HEAD, numbers=(9,)),
        delivery=delivery,
        **kwargs,
    )


def last(layers: Layers) -> tuple[str, object]:
    kind, _, content, notify = layers.threads.allowed[-1]
    assert kind == "post"
    return content, notify


def rung(*logins: str) -> tuple[int, ...]:
    return tuple(sorted(DISCORD[login] for login in logins))


def read_of(layers: Layers, number: int) -> int:
    return layers.github.commit_list_calls.count((REPO_FULL, number))


class TestACheckResult:
    @pytest.mark.parametrize("run", [GREEN, RED], ids=["green", "red"])
    @pytest.mark.parametrize(
        "on_the_child",
        [
            pytest.param([BOBS, ALICES], id="squash or rebase"),
            pytest.param([ALICES], id="merge commit"),
        ],
    )
    async def test_the_parent_s_authors_are_not_rung(
        self, child: Layers, on_the_child: list[CommitRef], run: CheckRun
    ) -> None:
        await landed(child, on_the_child)
        child.github.check_runs[HEAD] = [run]

        await checked(child)

        content, notify = last(child)
        assert "<@909>" not in content
        assert notify == rung("octocat", "alice")

    async def test_somebody_who_wrote_on_both_is_rung_for_their_own(self, child: Layers) -> None:
        await landed(child, [BOBS, ALICES, commit("d" * 40, "bob")])

        await checked(child)

        assert last(child)[1] == rung("octocat", "alice", "bob")

    async def test_a_parent_that_closed_has_not_landed(self, child: Layers) -> None:
        await child.closed(7)
        await child.moved(9, "main")
        listed(child, 9, BOBS, ALICES)

        await checked(child)

        assert last(child)[1] == rung("octocat", "alice", "bob")
        assert read_of(child, 7) == 0

    async def test_nor_has_one_that_is_open(self, child: Layers) -> None:
        await checked(child)

        assert last(child)[1] == rung("octocat", "alice")
        assert read_of(child, 7) == 0

    async def test_nor_is_it_read_where_github_lists_nothing_on_the_child(
        self, child: Layers
    ) -> None:
        await landed(child, [])

        await checked(child)

        assert last(child)[1] == rung("octocat")
        assert read_of(child, 7) == 0

    async def test_a_pull_request_in_no_chain_costs_no_more_than_it_did(
        self, child: Layers
    ) -> None:
        """Moved off #7 by hand, and only then did #7 merge."""
        await child.moved(9, "main")
        await child.merged(7)

        await checked(child)

        assert child.github.commit_list_calls == [(REPO_FULL, 9)]

    async def test_a_layer_of_a_github_stack_is_no_different(self, layers: Layers) -> None:
        """GitHub rebases the next layer itself, so its commits should not come back. If they do,
        they count no more than in a chain."""
        layers.github.stacks[(REPO_FULL, 42)] = StackSnapshot(
            number=42,
            open=True,
            base_ref="main",
            layers=(
                StackPullRequest(7, open=False, merged=True),
                StackPullRequest(9, open=True, merged=False),
            ),
        )
        for number, position in ((7, 1), (9, 2)):
            await layers.opened(
                number,
                stack={"number": 42, "position": position, "size": 2, "base": {"ref": "main"}},
            )
        await layers.send("closed", 7, **MERGED)
        assert (await layers.place(9))[3] is True
        listed(layers, 7, BOBS)
        listed(layers, 9, BOBS, ALICES)
        layers.github.check_runs[HEAD] = [GREEN]

        await checked(layers)

        content, _ = last(layers)
        assert "alice" in content
        assert "bob" not in content

    async def test_github_down_for_the_parent_s_list_holds_the_result_back(
        self, child: Layers, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Said now, it would ring bob, and it is said once only."""
        await landed(child)
        real = child.github.list_pull_request_commits

        async def not_the_parent(owner: str, name: str, number: int) -> Sequence[CommitRef] | None:
            if number == 7:
                raise GitHubUnavailableError("GitHub is down")
            return await real(owner, name, number)

        with monkeypatch.context() as down:
            down.setattr(child.github, "list_pull_request_commits", not_the_parent)
            posts = len(child.threads.posts)
            await checked(child, expect_retries=True)
            assert len(child.threads.posts) == posts

        await child.client.drain()

        assert last(child)[1] == rung("octocat", "alice")
