"""The stand-ins answer in the order and the spelling the real services do.

A fake that refuses before it looks, or that holds two spellings of one label, lets a test pass
on an answer production never gets. `test_stand_ins_match_what_they_replace.py` checks the
signatures; this checks the answers that the integration tests lean on.
"""

from __future__ import annotations

import pytest

from shannon.discord_bot.errors import (
    DiscordGatewayError,
    DiscordPermissionError,
    ThreadNotFoundError,
)
from tests.fakes.github import FakeGitHubClient
from tests.fakes.threads import FakeThread, FakeThreadGateway

THREAD = 41
ITEM = ("acme/widgets", 7)


def _gateway(*, shut: bool) -> FakeThreadGateway:
    gateway = FakeThreadGateway()
    gateway.threads[THREAD] = FakeThread(
        thread_id=THREAD, channel_id=9, name="widgets#7", locked=shut, archived=shut
    )
    return gateway


@pytest.mark.parametrize("refusal", ["refuses_every_shut", "lacks_manage_threads"])
async def test_a_deleted_thread_is_gone_before_anything_is_refused(refusal: str) -> None:
    # The real gateway fetches the thread first, so Discord says "not found" and never gets to
    # refuse the edit.
    gateway = FakeThreadGateway()
    setattr(gateway, refusal, True)

    with pytest.raises(ThreadNotFoundError):
        await gateway.set_shut(thread_id=THREAD, shut=True)

    assert gateway.shut_calls == [(THREAD, True)]


@pytest.mark.parametrize("refusal", ["refuses_every_shut", "lacks_manage_threads"])
@pytest.mark.parametrize("shut", [True, False])
async def test_a_thread_already_as_asked_is_not_edited_so_nothing_is_refused(
    refusal: str, shut: bool
) -> None:
    gateway = _gateway(shut=shut)
    setattr(gateway, refusal, True)

    await gateway.set_shut(thread_id=THREAD, shut=shut)

    assert gateway.shut_calls == [(THREAD, shut)]
    assert gateway.shuts == []


async def test_a_failure_waits_for_the_first_shut_that_would_edit() -> None:
    gateway = _gateway(shut=True)
    gateway.fail_next_shut = True

    await gateway.set_shut(thread_id=THREAD, shut=True)
    with pytest.raises(DiscordGatewayError):
        await gateway.set_shut(thread_id=THREAD, shut=False)

    thread = gateway.threads[THREAD]
    assert (thread.locked, thread.archived) == (True, True)
    assert gateway.fail_next_shut is False


async def test_a_refused_shut_leaves_the_thread_as_it_was() -> None:
    gateway = _gateway(shut=False)
    gateway.refuses_every_shut = True

    with pytest.raises(DiscordPermissionError):
        await gateway.set_shut(thread_id=THREAD, shut=True)

    thread = gateway.threads[THREAD]
    assert (thread.locked, thread.archived) == (False, False)
    assert gateway.shuts == []


async def test_a_label_the_item_has_in_any_case_is_not_added_twice() -> None:
    github = FakeGitHubClient()

    await github.add_label("acme", "widgets", 7, "Bug")
    await github.add_label("acme", "widgets", 7, "bug")

    assert github.labels[ITEM] == ["Bug"]
    assert [call[0] for call in github.label_calls] == ["add", "add"]


async def test_a_label_the_repository_defines_goes_on_in_its_spelling() -> None:
    github = FakeGitHubClient()
    github.label_colours_by_repo["acme/widgets"] = {"Bug": "d73a4a"}

    await github.add_label("acme", "widgets", 7, "BUG")

    assert github.labels[ITEM] == ["Bug"]
    # Matched, so GitHub makes no grey copy beside it.
    assert github.label_colours_by_repo["acme/widgets"] == {"Bug": "d73a4a"}


async def test_a_label_the_repository_lists_goes_on_in_its_spelling() -> None:
    github = FakeGitHubClient()
    github.repo_labels["acme/widgets"] = ["Good First Issue"]

    await github.add_label("acme", "widgets", 7, "good first issue")

    assert github.labels[ITEM] == ["Good First Issue"]


async def test_a_label_nobody_defined_goes_on_as_it_was_typed_and_comes_out_grey() -> None:
    github = FakeGitHubClient()
    github.label_colours_by_repo["acme/widgets"] = {}

    await github.add_label("acme", "widgets", 7, "needs-triage")

    assert github.labels[ITEM] == ["needs-triage"]
    assert github.label_colours_by_repo["acme/widgets"] == {"needs-triage": "ededed"}
