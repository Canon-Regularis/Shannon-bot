"""Which commits landed with a layer below, read from that layer's own list. Issue #349."""

from __future__ import annotations

import logging
from unittest.mock import Mock

import pytest

from shannon.domain.models import Actor, CommitRef, RepositorySnapshot
from shannon.github.errors import (
    GitHubAuthError,
    GitHubError,
    GitHubRateLimitError,
    GitHubRefusedError,
    GitHubUnavailableError,
)
from shannon.services import landed
from shannon.services.landed import LandedBelow, without
from tests.fakes.github import FakeGitHubClient

pytestmark = pytest.mark.unit

REPO = RepositorySnapshot(
    github_repo_id=1, owner="acme", name="Widget", html_url="https://github.com/acme/Widget"
)
OTHER = RepositorySnapshot(
    github_repo_id=2, owner="acme", name="Gadget", html_url="https://github.com/acme/Gadget"
)
FULL = "acme/widget"


def commit(sha: str) -> CommitRef:
    return CommitRef(sha=sha, message="work", author=Actor("alice", 1), merge=False)


def reading(github: FakeGitHubClient) -> LandedBelow:
    """Only `below` asks the database, and that is tested over a real one."""
    return LandedBelow(Mock(), github)


@pytest.fixture
def github() -> FakeGitHubClient:
    github = FakeGitHubClient()
    github.pull_request_commits[(FULL, 7)] = [commit("a"), commit("b")]
    # #8 stood on #7 when that landed, so its own list has kept #7's commits.
    github.pull_request_commits[(FULL, 8)] = [commit("a"), commit("b"), commit("c")]
    return github


async def test_each_commit_is_said_to_come_with_the_lowest_layer_that_has_it(
    github: FakeGitHubClient,
) -> None:
    assert await reading(github).commits_of(REPO, [7, 8]) == {"a": 7, "b": 7, "c": 8}


async def test_nothing_is_read_where_nothing_has_landed(github: FakeGitHubClient) -> None:
    assert await reading(github).commits_of(REPO, []) == {}
    assert github.commit_list_calls == []


async def test_each_list_is_read_once(github: FakeGitHubClient) -> None:
    found = reading(github)
    first = await found.commits_of(REPO, [7])

    assert await found.commits_of(REPO, [7, 8]) == {**first, "c": 8}
    assert github.commit_list_calls == [(FULL, 7), (FULL, 8)]


async def test_a_number_in_another_repository_is_another_pull_request(
    github: FakeGitHubClient,
) -> None:
    github.pull_request_commits[("acme/gadget", 7)] = [commit("z")]
    found = reading(github)
    await found.commits_of(REPO, [7])

    assert await found.commits_of(OTHER, [7]) == {"z": 7}


@pytest.mark.parametrize("error", [GitHubAuthError("no token"), GitHubRefusedError("no")])
async def test_a_refusal_leaves_the_commits_counted_and_is_asked_again(
    github: FakeGitHubClient, error: GitHubError, caplog: pytest.LogCaptureFixture
) -> None:
    found = reading(github)
    github.error = error
    with caplog.at_level(logging.WARNING, logger="shannon.services.landed"):
        assert await found.commits_of(REPO, [7]) == {}
    assert "refused to list the commits on acme/Widget#7" in caplog.text

    github.error = None

    assert await found.commits_of(REPO, [7]) == {"a": 7, "b": 7}


async def test_one_github_no_longer_has_is_asked_about_again(github: FakeGitHubClient) -> None:
    found = reading(github)

    assert await found.commits_of(REPO, [6, 7]) == {"a": 7, "b": 7}
    await found.commits_of(REPO, [6])

    assert github.commit_list_calls == [(FULL, 6), (FULL, 7), (FULL, 6)]


@pytest.mark.parametrize(
    "error", [GitHubUnavailableError("down"), GitHubRateLimitError("wait", retry_after=60)]
)
async def test_an_outage_is_the_caller_s_to_wait_out(
    github: FakeGitHubClient, error: GitHubError
) -> None:
    found = reading(github)
    github.error = error

    with pytest.raises(type(error)):
        await found.commits_of(REPO, [7])


async def test_the_oldest_list_goes_first(
    github: FakeGitHubClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(landed, "HELD_LISTS", 2)
    github.pull_request_commits[(FULL, 10)] = [commit("d")]
    found = reading(github)
    await found.commits_of(REPO, [7, 8, 10])
    github.commit_list_calls.clear()

    await found.commits_of(REPO, [8, 10])
    assert github.commit_list_calls == []
    await found.commits_of(REPO, [7])
    assert github.commit_list_calls == [(FULL, 7)]


def test_a_pull_request_s_own_commits_keep_their_order() -> None:
    commits = [commit("a"), commit("c"), commit("b"), commit("d")]

    assert without(commits, {"a": 7, "b": 7}) == [commit("c"), commit("d")]
