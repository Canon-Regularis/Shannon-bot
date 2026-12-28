"""The stand-ins answer in the order and the spelling the real services do.

A fake that refuses before it looks, or that holds two spellings of one label, lets a test pass
on an answer production never gets. `test_stand_ins_match_what_they_replace.py` checks the
signatures; this checks the answers that the integration tests lean on.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import pytest

from shannon.discord_bot.errors import (
    DiscordGatewayError,
    DiscordPermissionError,
    ThreadNotFoundError,
)
from shannon.discord_bot.panels import Panel
from shannon.domain.stacks import StackPullRequest, StackSnapshot
from shannon.github.errors import GitHubUnavailableError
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


class TestArchivingLooksTheThreadUpFirst:
    """The real `archive` fetches the thread before it edits anything, so only the edit can be
    refused (#311). A fake that refused first would have a test log a failed archive that
    production never makes."""

    async def test_a_deleted_thread_is_not_found_whatever_the_edit_would_say(self) -> None:
        gateway = FakeThreadGateway()
        gateway.archive_error = DiscordPermissionError("Discord will not let the bot archive it")

        with pytest.raises(ThreadNotFoundError):
            await gateway.archive(thread_id=THREAD)

    async def test_one_already_archived_gets_no_edit_so_nothing_is_refused(self) -> None:
        gateway = _gateway(shut=True)
        gateway.archive_error = DiscordPermissionError("Discord will not let the bot archive it")

        await gateway.archive(thread_id=THREAD)

        assert gateway.archived_again == []

    async def test_one_awake_is_refused_and_left_awake(self) -> None:
        gateway = _gateway(shut=False)
        gateway.archive_error = DiscordPermissionError("Discord will not let the bot archive it")

        with pytest.raises(DiscordPermissionError):
            await gateway.archive(thread_id=THREAD)

        assert gateway.threads[THREAD].archived is False


class TestALookupDiscordRefuses:
    """Every method the real gateway starts with `_thread` raises a refused lookup before it does
    anything else, but `delete`, which steps over it as the real one does (#311). An archived
    thread is never in discord.py's cache, so a shut one is always looked up - the case where a
    fake that skipped the lookup would answer "already as asked" and let a test take the branch
    production never reaches."""

    @pytest.mark.parametrize(
        "call",
        [
            lambda gateway: gateway.set_shut(thread_id=THREAD, shut=True),
            lambda gateway: gateway.set_shut(thread_id=THREAD, shut=False),
            lambda gateway: gateway.is_archived(thread_id=THREAD),
            lambda gateway: gateway.archive(thread_id=THREAD),
            lambda gateway: gateway.channel_of(thread_id=THREAD),
            lambda gateway: gateway.post(thread_id=THREAD, panel=Panel.of_text("hello")),
            lambda gateway: gateway.revise(
                thread_id=THREAD, message_id=1, panel=Panel.of_text("hello")
            ),
            lambda gateway: gateway.update(
                thread_id=THREAD, message_id=None, name="widgets#7", panel=Panel.of_text("hi")
            ),
        ],
        ids=[
            "shut",
            "reopen",
            "is_archived",
            "archive",
            "channel_of",
            "post",
            "revise",
            "update",
        ],
    )
    async def test_it_is_refused_and_the_thread_is_left_as_it_was(
        self, call: Callable[[FakeThreadGateway], Awaitable[object]]
    ) -> None:
        gateway = _gateway(shut=True)
        gateway.refuses_every_lookup = True

        with pytest.raises(DiscordPermissionError):
            await call(gateway)

        thread = gateway.threads[THREAD]
        assert (thread.locked, thread.archived) == (True, True)
        assert thread.messages == {}
        assert gateway.shuts == [] and gateway.unarchived == []

    async def test_a_thread_that_is_gone_is_still_refused_not_found(self) -> None:
        """Refused is unknown, not gone: read as gone, a caller would let go of a live thread."""
        gateway = FakeThreadGateway()
        gateway.refuses_every_lookup = True

        with pytest.raises(DiscordPermissionError):
            await gateway.set_shut(thread_id=THREAD, shut=True)

    async def test_a_delete_steps_over_it_and_removes_nothing(self) -> None:
        """The real `delete` logs a gateway error and goes on: nobody writes to that thread."""
        gateway = _gateway(shut=False)
        gateway.refuses_every_lookup = True

        await gateway.delete(thread_id=THREAD)

        assert THREAD in gateway.threads
        assert gateway.deleted == []


def _refuse_every_update(gateway: FakeThreadGateway) -> None:
    gateway.refuses_every_update = True


def _fail_next_update(gateway: FakeThreadGateway) -> None:
    gateway.fail_next_update = True


def _refuse_a_post(gateway: FakeThreadGateway) -> None:
    gateway.post_error = DiscordPermissionError("Missing Access")


def _refuse_an_edit(gateway: FakeThreadGateway) -> None:
    gateway.revise_error = DiscordGatewayError("Discord would not take that edit")


def _update(gateway: FakeThreadGateway) -> Awaitable[object]:
    return gateway.update(
        thread_id=THREAD, message_id=None, name="widgets#7", panel=Panel.of_text("hi")
    )


def _post(gateway: FakeThreadGateway) -> Awaitable[object]:
    return gateway.post(thread_id=THREAD, panel=Panel.of_text("hello"))


def _revise(gateway: FakeThreadGateway) -> Awaitable[object]:
    return gateway.revise(thread_id=THREAD, message_id=1, panel=Panel.of_text("hello"))


def _armed(gateway: FakeThreadGateway) -> bool:
    # Read through a call, so the type checker does not carry one assertion's answer to the next.
    return gateway.fail_next_update


WRITE_SWITCHES = pytest.mark.parametrize(
    ("switch", "call"),
    [
        (_refuse_every_update, _update),
        (_fail_next_update, _update),
        (_refuse_a_post, _post),
        (_refuse_an_edit, _revise),
    ],
    ids=["refuses_every_update", "fail_next_update", "post_error", "revise_error"],
)


class TestAWriteToAThreadThatIsGone:
    """The real gateway looks a thread up before it writes, so a deleted one is not found and no
    write is ever refused (#340). A switch that fired first would have a test take the refused
    branch for a thread production would rebuild."""

    @WRITE_SWITCHES
    async def test_it_is_not_found_whatever_the_switch_says(
        self,
        switch: Callable[[FakeThreadGateway], None],
        call: Callable[[FakeThreadGateway], Awaitable[object]],
    ) -> None:
        gateway = FakeThreadGateway()
        switch(gateway)

        with pytest.raises(ThreadNotFoundError):
            await call(gateway)

    @WRITE_SWITCHES
    async def test_one_that_is_there_still_meets_the_switch(
        self,
        switch: Callable[[FakeThreadGateway], None],
        call: Callable[[FakeThreadGateway], Awaitable[object]],
    ) -> None:
        gateway = _gateway(shut=False)
        switch(gateway)

        with pytest.raises(DiscordGatewayError) as raised:
            await call(gateway)
        assert not isinstance(raised.value, ThreadNotFoundError)

    async def test_a_failure_waits_for_the_first_update_that_would_reach_discord(self) -> None:
        """As `fail_next_shut` waits for the first shut that would edit."""
        gateway = FakeThreadGateway()
        gateway.fail_next_update = True

        with pytest.raises(ThreadNotFoundError):
            await _update(gateway)
        assert _armed(gateway), "a call that never reached Discord used the failure up"

        gateway.threads[THREAD] = FakeThread(thread_id=THREAD, channel_id=9, name="widgets#7")
        with pytest.raises(DiscordGatewayError):
            await _update(gateway)
        assert not _armed(gateway)
        await _update(gateway)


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


class TestReadingAStack:
    """`get_stack`, answered as the real client answers it. Issue #289."""

    async def test_a_stack_github_has_not_got_is_none_as_a_404_is(self) -> None:
        github = FakeGitHubClient()

        assert await github.get_stack("acme", "widgets", 42) is None

    async def test_it_is_addressed_by_a_lowered_full_name(self) -> None:
        github = FakeGitHubClient()
        stack = StackSnapshot(
            42, open=True, base_ref="main", layers=(StackPullRequest(7, True, False),)
        )
        github.stacks[("acme/widgets", 42)] = stack

        assert await github.get_stack("ACME", "Widgets", 42) == stack
        assert github.stack_calls == [("acme/widgets", 42)]

    async def test_a_failure_is_raised_after_the_call_is_recorded(self) -> None:
        github = FakeGitHubClient()
        github.stack_error = GitHubUnavailableError("GitHub is down")

        with pytest.raises(GitHubUnavailableError):
            await github.get_stack("acme", "widgets", 42)

        assert github.stack_calls == [("acme/widgets", 42)]
