"""Setting an item's status and priority from its thread.

The requirements are specific about two things here and both are tested rather than assumed:
GitHub is written before Discord, and a repeat of a command takes no action. The rest is the
ordinary shape of a command that has to leave two systems agreeing.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shannon.commands._replies import words_for
from shannon.db.models import Repository, TrackedItem
from shannon.db.stores.tracked_items import TrackedItemStore
from shannon.discord_bot.errors import DiscordGatewayError
from shannon.domain.enums import Priority, Status, spoken
from shannon.github.errors import GitHubUnavailableError
from shannon.services import workflow as workflow_module
from shannon.services.locating import NotAnItemThreadError
from shannon.services.sync.items import ItemSyncService, SyncOutcome, build_item_sync
from shannon.services.sync.one_at_a_time import ItemBusyError, ItemLock
from shannon.services.sync.policies import IssuePolicy, PullRequestPolicy
from shannon.services.workflow import (
    ItemMovedError,
    ItemWorkflow,
    WorkflowOutcome,
    WorkflowRefusedError,
    build_item_workflow,
)
from tests.fakes.board_credentials import FakeBoardCredentials
from tests.fakes.github import FakeGitHubClient
from tests.fakes.threads import FakeThreadGateway
from tests.support import github_payloads as payloads

pytestmark = pytest.mark.integration

REPO_KEY = (f"{payloads.OWNER}/{payloads.REPO}".lower(), 7)
ISSUE_KEY = (f"{payloads.OWNER}/{payloads.REPO}".lower(), 12)
FULL_NAME = f"{payloads.OWNER}/{payloads.REPO}"


@pytest.fixture
def github(pr_event, issue_event) -> FakeGitHubClient:
    """GitHub holding the same two items the webhook payloads describe."""
    return FakeGitHubClient(
        pull_requests={REPO_KEY: pr_event("opened")},
        issues={ISSUE_KEY: issue_event("opened")},
    )


@pytest.fixture
def workflow(
    db_sessionmaker: async_sessionmaker[AsyncSession],
    github: FakeGitHubClient,
    threads: FakeThreadGateway,
    sync_service: ItemSyncService,
    issue_service: ItemSyncService,
) -> ItemWorkflow:
    return build_item_workflow(
        db_sessionmaker,
        github,
        threads,
        pr_sync=sync_service,
        issue_sync=issue_service,
        authorisations=FakeBoardCredentials(),
    )


@pytest.fixture
async def issue_thread_id(
    registered: Repository, issue_service: ItemSyncService, issue_event
) -> int:
    result = await issue_service.sync(issue_event("opened"))
    assert result.thread_id is not None
    return result.thread_id


async def stored(session: AsyncSession) -> TrackedItem:
    session.expire_all()
    item = await session.scalar(select(TrackedItem).order_by(TrackedItem.id))
    assert item is not None
    return item


class TestSettingAStatus:
    async def test_it_labels_github_and_records_the_status(
        self,
        workflow: ItemWorkflow,
        thread_id: int,
        github: FakeGitHubClient,
        db_session: AsyncSession,
    ) -> None:
        outcome = await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)

        assert outcome.changed is True
        assert github.labels[REPO_KEY] == ["backend", "status: In review"]
        assert (await stored(db_session)).status is Status.IN_REVIEW

    async def test_github_is_written_before_discord(
        self,
        workflow: ItemWorkflow,
        thread_id: int,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
    ) -> None:
        """The requirement, and the only order that is recoverable.

        GitHub refusing has to leave Discord untouched, or the thread claims a status the
        repository never agreed to and nothing later corrects it.

        The refusal is on the label WRITE, not on everything. Failing every call fails the read
        that comes first, at which point nothing has been attempted and the order this is named
        for is never exercised: the same test passed with the write moved after the re-render.
        """
        github.write_error = GitHubUnavailableError("GitHub is down")
        before = threads.metadata_of(thread_id)

        with pytest.raises(GitHubUnavailableError):
            await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)

        assert github.label_calls, "it did not get as far as writing a label"
        assert threads.metadata_of(thread_id) == before, "Discord was told about a refused write"
        # `shut_calls` for the reason the fake gives beside the two lists: a lock that did not
        # move records nothing in `shuts`, so that assertion held whether Discord was asked or
        # not. The line above carries this test either way; this one now carries itself.
        assert threads.shut_calls == []
        assert (await stored(db_session)).status is Status.NOT_REVIEWED

    async def test_moving_a_pull_request_out_of_done_gives_its_thread_back(
        self, workflow: ItemWorkflow, thread_id: int, threads: FakeThreadGateway
    ) -> None:
        """Nothing else would until the item next synced. `PullRequestPolicy.shut` answers None for
        an open pull request at DONE and False once the row has left it, but the command's own sync
        is told not to act on that False, so every command to move it back out of DONE wrote the
        label, moved the stored status, reported success and left the thread shut against the
        discussion it had just reopened.
        """
        await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)
        await workflow.set_status(thread_id=thread_id, status=Status.DONE)
        assert threads.threads[thread_id].locked is True

        outcome = await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)

        assert outcome.locked is False
        assert threads.threads[thread_id].locked is False, "it stayed shut"

    async def test_a_status_change_with_no_done_on_either_side_leaves_the_lock_alone(
        self, workflow: ItemWorkflow, thread_id: int, threads: FakeThreadGateway
    ) -> None:
        """Giving a thread back is worth a call to Discord; saying nothing changed is not.

        Against `shut_calls`, not `shuts`. The latter records where a thread ENDED UP and only
        when it moved, so a wasted `set_shut(shut=False)` on an already-open thread records
        nothing there and the assertion held whether the call was made or not. The fake says so
        in as many words beside the two lists. Proved by making `set_status` call `set_shut` on
        every change: this stayed green while every `/status` spent a Discord edit.
        """
        before = list(threads.shut_calls)

        await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)

        assert threads.shut_calls == before

    async def test_a_failed_write_leaves_the_stored_status_alone(
        self,
        workflow: ItemWorkflow,
        thread_id: int,
        github: FakeGitHubClient,
        db_session: AsyncSession,
    ) -> None:
        github.error = GitHubUnavailableError("GitHub is down")

        with pytest.raises(GitHubUnavailableError):
            await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)

        assert (await stored(db_session)).status is Status.NOT_REVIEWED

    async def test_moving_between_statuses_removes_the_one_before(
        self, workflow: ItemWorkflow, thread_id: int, github: FakeGitHubClient
    ) -> None:
        """Spelled out in the requirements: BACKLOG then NOT_REVIEWED undoes the first."""
        await workflow.set_status(thread_id=thread_id, status=Status.BACKLOG)

        await workflow.set_status(thread_id=thread_id, status=Status.NOT_REVIEWED)

        assert github.labels[REPO_KEY] == ["backend", "status: Not reviewed"]

    async def test_a_repeated_command_takes_no_action(
        self, workflow: ItemWorkflow, thread_id: int, github: FakeGitHubClient
    ) -> None:
        await workflow.set_status(thread_id=thread_id, status=Status.BACKLOG)
        writes = len(github.label_calls)

        outcome = await workflow.set_status(thread_id=thread_id, status=Status.BACKLOG)

        assert outcome.changed is False
        assert len(github.label_calls) == writes, "a repeat wrote to GitHub again"

    async def test_the_thread_metadata_is_brought_in_line(
        self, workflow: ItemWorkflow, thread_id: int, threads: FakeThreadGateway
    ) -> None:
        await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)

        metadata_message_id = threads.threads[thread_id].metadata_message_id
        assert metadata_message_id is not None
        assert "In review" in threads.threads[thread_id].messages[metadata_message_id]

    async def test_a_thread_that_belongs_to_nothing_is_refused(
        self, workflow: ItemWorkflow, registered: Repository
    ) -> None:
        with pytest.raises(
            NotAnItemThreadError, match="pull request or issue this bot is tracking"
        ):
            await workflow.set_status(thread_id=424242, status=Status.IN_REVIEW)


class TestFinishing:
    """`/status Done` locks the thread.

    It used to refuse unless the item was already `Ready for merge`, and that rule now lives on
    the board: a card may move forward one column at a time, so `Done` is reachable from the
    column before it and not from three columns back. These fixtures have no board, which is why
    nothing is refused here - the requirement did not become weaker, it became the board's.
    """

    async def test_with_no_board_there_is_no_order_to_refuse_against(
        self, workflow: ItemWorkflow, thread_id: int, github: FakeGitHubClient
    ) -> None:
        """A repository mirroring no board has no columns, so there is nothing to measure a
        move against and `Done` is reached directly. The old constant refused this on every
        repository whether it had a board or not, including every board with no column of that
        name - which is GitHub's own default template."""
        outcome = await workflow.set_status(thread_id=thread_id, status=Status.DONE)

        assert outcome.locked is True
        assert github.label_calls != [], "it reported the change without making one"

    async def test_once_it_is_ready_it_can_be_finished_and_the_thread_locks(
        self, workflow: ItemWorkflow, thread_id: int, threads: FakeThreadGateway
    ) -> None:
        await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)

        outcome = await workflow.set_status(thread_id=thread_id, status=Status.DONE)

        assert outcome.locked is True
        assert threads.threads[thread_id].locked is True

    async def test_the_metadata_is_written_before_the_lock(
        self, workflow: ItemWorkflow, thread_id: int, threads: FakeThreadGateway
    ) -> None:
        """A locked thread rejects edits, so locking first leaves the block saying IN_REVIEW."""
        await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)

        await workflow.set_status(thread_id=thread_id, status=Status.DONE)

        thread = threads.threads[thread_id]
        assert thread.metadata_message_id is not None
        assert "Done" in thread.messages[thread.metadata_message_id]

    async def test_an_open_issue_is_sent_to_close_it_instead(
        self, workflow: ItemWorkflow, issue_thread_id: int
    ) -> None:
        """The requirements defer the issue side and say closing is what marks one done, which
        the sync path already does. Setting it by hand would be undone by the next delivery,
        because reopening an issue is what clears DONE."""
        with pytest.raises(WorkflowRefusedError, match="Close the issue"):
            await workflow.set_status(thread_id=issue_thread_id, status=Status.DONE)


class TestTheRepositoryNameTakenBySomebodyElse:
    """Every write here is addressed by the stored `owner/name`, and that is not an identity.

    GitHub frees a name the moment a repository is renamed, transferred or deleted, and the
    stored one goes stale by design: nothing corrects it until an item webhook arrives, and a
    repository renamed away sends none. So the path these commands ask about can belong to a
    stranger, and nothing compared what came back against the row it came from.

    Unchecked, the labels went onto their item, the re-render resolved the fetched snapshot by
    its own repository id and opened a thread wherever that repository was registered, and
    `/status Done` locked that thread rather than the one the command was run in. The reviewer was
    told it worked and the thread in front of them never changed.
    """

    @pytest.fixture
    def somebody_elses(self, pr_event) -> FakeGitHubClient:
        """The same path on GitHub, now a different repository with a different id."""
        theirs = pr_event("opened")
        moved = replace(theirs.repository, github_repo_id=theirs.repository.github_repo_id + 5000)
        return FakeGitHubClient(pull_requests={REPO_KEY: replace(theirs, repository=moved)})

    async def test_the_command_refuses_rather_than_writing_to_it(
        self,
        registered: Repository,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        thread_id: int,
        threads: FakeThreadGateway,
        somebody_elses: FakeGitHubClient,
    ) -> None:
        workflow = build_item_workflow(
            db_sessionmaker,
            somebody_elses,
            threads,
            pr_sync=build_item_sync(db_sessionmaker, threads, PullRequestPolicy()),
            issue_sync=build_item_sync(db_sessionmaker, threads, IssuePolicy()),
            authorisations=FakeBoardCredentials(),
        )

        with pytest.raises(WorkflowRefusedError, match="not the repository this server"):
            await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)

        assert somebody_elses.label_calls == [], "it labelled a repository somebody else owns"

    async def test_setting_a_priority_is_refused_the_same_way(
        self,
        registered: Repository,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        thread_id: int,
        threads: FakeThreadGateway,
        somebody_elses: FakeGitHubClient,
    ) -> None:
        """Both commands read through the same fetch, and both write labels through it."""
        workflow = build_item_workflow(
            db_sessionmaker,
            somebody_elses,
            threads,
            pr_sync=build_item_sync(db_sessionmaker, threads, PullRequestPolicy()),
            issue_sync=build_item_sync(db_sessionmaker, threads, IssuePolicy()),
            authorisations=FakeBoardCredentials(),
        )

        with pytest.raises(WorkflowRefusedError):
            await workflow.set_priority(thread_id=thread_id, priority=Priority.HIGH)

        assert somebody_elses.label_calls == []


class TestSettingAPriority:
    async def test_it_labels_github_and_shows_in_the_thread(
        self, workflow: ItemWorkflow, thread_id: int, github: FakeGitHubClient
    ) -> None:
        outcome = await workflow.set_priority(thread_id=thread_id, priority=Priority.HIGH)

        assert outcome.changed is True
        assert "priority: High" in github.labels[REPO_KEY]

    async def test_the_stored_priority_follows_the_label(
        self, workflow: ItemWorkflow, thread_id: int, db_session: AsyncSession
    ) -> None:
        """The re-render reads priority off the snapshot's labels, so this is what proves the
        change was carried forward rather than the pre-write snapshot being replayed."""
        await workflow.set_priority(thread_id=thread_id, priority=Priority.HIGH)

        assert (await stored(db_session)).priority is Priority.HIGH

    async def test_a_label_the_row_never_caught_up_with_is_put_right_by_running_it_again(
        self,
        workflow: ItemWorkflow,
        thread_id: int,
        github: FakeGitHubClient,
        db_session: AsyncSession,
    ) -> None:
        """The guard asked GitHub and not the row, so a repeat could not repair a half-done run.

        The label goes on GitHub first and the row and the thread follow, so a run that dies in
        between leaves the three disagreeing. Asking GitHub alone, the command that exists to
        put that right answered "already HIGH priority" and wrote nothing, and nothing else
        rederives a priority: it stayed wrong until an unrelated event for the item arrived,
        which for a merged pull request is never.

        The status half of this service has always asked both. This is that rule, applied to the
        half that did not.
        """
        github.set_labels(REPO_KEY, [*github.labels[REPO_KEY], "priority: High"])
        assert (await stored(db_session)).priority is not Priority.HIGH

        outcome = await workflow.set_priority(thread_id=thread_id, priority=Priority.HIGH)

        assert outcome.changed is True, "it answered that there was nothing to do"
        assert (await stored(db_session)).priority is Priority.HIGH

    async def test_a_repeat_with_nothing_out_of_step_still_does_nothing(
        self, workflow: ItemWorkflow, thread_id: int, github: FakeGitHubClient
    ) -> None:
        """The requirements are explicit that a duplicated command takes no action, and the
        repair above must not turn every repeat into a pair of writes."""
        await workflow.set_priority(thread_id=thread_id, priority=Priority.HIGH)
        before = len(github.label_calls)

        outcome = await workflow.set_priority(thread_id=thread_id, priority=Priority.HIGH)

        assert outcome.changed is False
        assert github.label_calls[before:] == []

    async def test_moving_priority_removes_the_one_before(
        self, workflow: ItemWorkflow, thread_id: int, github: FakeGitHubClient
    ) -> None:
        await workflow.set_priority(thread_id=thread_id, priority=Priority.HIGH)

        await workflow.set_priority(thread_id=thread_id, priority=Priority.LOW)

        assert "priority: High" not in github.labels[REPO_KEY]
        assert "priority: Low" in github.labels[REPO_KEY]

    async def test_a_synonym_does_not_leave_the_thread_showing_the_tag_twice(
        self,
        workflow: ItemWorkflow,
        thread_id: int,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
    ) -> None:
        """An item can carry two labels one reader answers for. The change strips the synonym and
        adds the canonical name, which the item already had, and appending it regardless rendered
        the tag twice, and only for one of the two orders GitHub might have listed them in.
        """
        github.set_labels(REPO_KEY, ["priority: High", "urgent"])

        await workflow.set_priority(thread_id=thread_id, priority=Priority.HIGH)

        tags = next(
            line for line in threads.metadata_of(thread_id).splitlines() if "**Tags:**" in line
        )
        assert tags.count("`priority: High`") == 1, f"the tag was rendered more than once: {tags}"

    async def test_a_repeated_command_takes_no_action(
        self, workflow: ItemWorkflow, thread_id: int, github: FakeGitHubClient
    ) -> None:
        await workflow.set_priority(thread_id=thread_id, priority=Priority.LOW)
        writes = len(github.label_calls)

        outcome = await workflow.set_priority(thread_id=thread_id, priority=Priority.LOW)

        assert outcome.changed is False
        assert len(github.label_calls) == writes

    async def test_the_status_is_left_where_it_was(
        self, workflow: ItemWorkflow, thread_id: int, db_session: AsyncSession
    ) -> None:
        await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)

        await workflow.set_priority(thread_id=thread_id, priority=Priority.HIGH)

        item = await stored(db_session)
        assert item.status is Status.IN_REVIEW
        assert item.priority is Priority.HIGH

    async def test_it_works_on_an_issue_too(
        self, workflow: ItemWorkflow, issue_thread_id: int, github: FakeGitHubClient
    ) -> None:
        await workflow.set_priority(thread_id=issue_thread_id, priority=Priority.MEDIUM)

        assert "priority: Medium" in github.labels[ISSUE_KEY]


class TestTheAwkwardOnes:
    """Three paths that only exist because two systems and a gap between them do."""

    async def test_a_closed_issue_can_be_marked_done(
        self,
        registered: Repository,
        workflow: ItemWorkflow,
        issue_service: ItemSyncService,
        github: FakeGitHubClient,
        issue_event,
    ) -> None:
        """Closing sets the stored status but leaves GitHub unlabelled, so there is still work.

        The two directions are deliberately not symmetric. Mirroring reads GitHub and writes
        Discord; nothing on that path writes back, because a label this bot wrote would arrive
        as a `labeled` delivery, sync, and be written again. So a closed issue reads DONE here
        and carries no DONE tag there until somebody asks for one.
        """
        closed = issue_event("closed", state="closed", closed_at="2026-08-11T12:00:00Z")
        github.issues[ISSUE_KEY] = closed
        result = await issue_service.sync(closed)
        assert result.thread_id is not None

        outcome = await workflow.set_status(thread_id=result.thread_id, status=Status.DONE)

        assert outcome.changed is True
        assert "status: Done" in github.labels[ISSUE_KEY]

    async def test_an_item_wearing_two_statuses_is_tidied_without_a_write(
        self, workflow: ItemWorkflow, thread_id: int, github: FakeGitHubClient
    ) -> None:
        """Somebody labelling by hand can leave both on. Setting one it already has removes the
        other and adds nothing, which is a change with no addition in it."""
        github.set_labels(REPO_KEY, ["status: Backlog", "IN_REVIEW"])

        await workflow.set_status(thread_id=thread_id, status=Status.BACKLOG)

        assert github.labels[REPO_KEY] == ["status: Backlog"]
        assert [call[0] for call in github.label_calls] == ["remove"], "it wrote a label it had"

    async def test_an_item_unregistered_mid_command_is_reported(
        self,
        workflow: ItemWorkflow,
        thread_id: int,
        github: FakeGitHubClient,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """GitHub is written before the stored copy, so the row can go in between. Deleted from
        inside the label write, which is where that gap actually is.

        The row is gone for good, so "still being set up, try again" was a promise a retry
        could only break. The person is told the label landed and the thread did not change."""
        original = github.add_label

        async def unregister_mid_write(owner: str, name: str, number: int, label: str) -> None:
            await original(owner, name, number, label)
            async with db_sessionmaker() as session, session.begin():
                await session.execute(delete(Repository))

        monkeypatch.setattr(github, "add_label", unregister_mid_write)

        with pytest.raises(ItemMovedError) as refusal:
            await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)

        said = (
            f"{FULL_NAME}#7 stopped being tracked here while this was running. Its label on "
            "GitHub was set; its thread was left alone."
        )
        assert refusal.value.message == said
        assert words_for(refusal.value) == said, "the reply dropped what happened"


class TestWhatAReviewFound:
    """Cases an adversarial pass over this service turned up, each of which shipped broken."""

    async def test_a_closed_issue_refuses_any_other_status(
        self,
        workflow: ItemWorkflow,
        issue_service: ItemSyncService,
        github: FakeGitHubClient,
        registered: Repository,
        issue_event,
    ) -> None:
        """Closing is what makes an issue DONE, and the sync path re-asserts that on every
        delivery. Writing BACKLOG here put the label on GitHub, reported success, and was then
        overwritten by the command's own re-render, leaving the two permanently disagreeing.
        """
        closed = issue_event("closed", state="closed", closed_at="2026-08-11T12:00:00Z")
        github.issues[ISSUE_KEY] = closed
        result = await issue_service.sync(closed)
        assert result.thread_id is not None

        with pytest.raises(WorkflowRefusedError, match="Reopen it there"):
            await workflow.set_status(thread_id=result.thread_id, status=Status.BACKLOG)

        assert github.label_calls == [], "a status that cannot hold was still written to GitHub"

    async def test_a_finished_pull_request_can_be_asked_to_lock_again(
        self, workflow: ItemWorkflow, thread_id: int, threads: FakeThreadGateway
    ) -> None:
        """Locking is the last step and the likeliest to be refused, so it needs a second go.

        Being already DONE used to fail the retired READY_FOR_MERGE gate, which meant a
        /status Done whose lock failed could never be repaired: the retry was refused for being
        what the first run had made it.
        """
        await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)
        threads.fail_next_shut = True
        refused = await workflow.set_status(thread_id=thread_id, status=Status.DONE)
        assert threads.threads[thread_id].locked is False

        outcome = await workflow.set_status(thread_id=thread_id, status=Status.DONE)

        assert refused.lock_refused is True
        assert outcome.locked is True
        assert threads.threads[thread_id].locked is True

    async def test_two_commands_at_once_do_not_leave_a_locked_thread_on_an_open_item(
        self,
        workflow: ItemWorkflow,
        thread_id: int,
        threads: FakeThreadGateway,
        github: FakeGitHubClient,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        db_session: AsyncSession,
    ) -> None:
        """Whether to give the thread back was decided from a read taken three calls earlier.

        A pull request under review, one reviewer marking it done and another putting it back
        to not reviewed. The board poller in place of the second gives way since issue #214, see
        `test_one_copy_reads_the_boards`. The one that was not finishing
        the item read a status that was not DONE yet, so it never asked for the thread back,
        while `/status Done` locked it last. The item was left reading IN_REVIEW with its thread
        shut, both callers were told they had succeeded, and nothing lifted it: nothing else
        locks or unlocks a pull request's thread, and `/status Done` is refused for being exactly
        what the race had made it.

        Made to happen rather than timed. The fake GitHub holds the second command at the read
        that sits between its own look at the row and its write, which is exactly the window the
        three real round trips open, so the interleaving is the same every run instead of being
        whatever the machine was doing that second.
        """
        await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)
        reached, release = asyncio.Event(), asyncio.Event()
        github.before_read = (reached, release)

        row_id = await db_session.scalar(select(TrackedItem.id))
        assert row_id is not None
        async with db_sessionmaker() as holder:
            await holder.begin()
            item = await TrackedItemStore(holder).get_by_id(row_id, lock=True)
            assert item is not None
            item.status = Status.DONE
            await holder.flush()

            catching_up = asyncio.create_task(
                workflow.set_status(thread_id=thread_id, status=Status.NOT_REVIEWED, acting=1)
            )
            await asyncio.wait_for(reached.wait(), timeout=5)
            assert not catching_up.done(), "nothing overlapped, so this proves nothing"

            # What the command finishing the item does, now that its own write has landed.
            await holder.commit()
            await threads.set_shut(thread_id=thread_id, shut=True)
            release.set()
            await catching_up

        db_session.expire_all()
        stored = await db_session.scalar(select(TrackedItem.status))
        assert stored is Status.NOT_REVIEWED
        assert threads.threads[thread_id].locked is False, "an open item kept a shut thread"

    async def test_a_reopened_pull_request_whose_unlock_was_refused_can_be_reopened_again(
        self, workflow: ItemWorkflow, thread_id: int, threads: FakeThreadGateway
    ) -> None:
        """The other direction, which had nothing anywhere to try it a second time.

        The row says the new status by the time the unlock is attempted, so the branch that
        touches the lock is not reached again. `PullRequestPolicy.shut` answers False for an open
        pull request below DONE, but the command's own sync is told not to act on it, and nothing
        has to come along to run another.
        One refusal shut a reopened pull request against the discussion it had just been reopened
        for until something synced it again, while every later command answered that it was
        already where it was being put.
        """
        await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)
        await workflow.set_status(thread_id=thread_id, status=Status.DONE)
        assert threads.threads[thread_id].locked is True

        threads.fail_next_shut = True
        refused = await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)
        assert threads.threads[thread_id].locked is True, "nothing overlapped, this proves nothing"

        repeated = await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)

        assert refused.lock_refused is True
        assert refused.wanted_locked is False
        assert repeated.locked is False
        assert threads.threads[thread_id].locked is False, "the thread stayed shut"

    async def test_a_refused_lock_does_not_undo_the_move_it_finished(
        self, workflow: ItemWorkflow, thread_id: int, threads: FakeThreadGateway, github
    ) -> None:
        """Locking is last because everything before it is worth keeping when it is refused.

        Raising instead is what this used to do, and the person who ran the command was told the
        whole thing had failed while the labels were on GitHub, the status was in the row and
        the thread already said so. The two readings are one Discord permission apart and a long
        way apart for somebody deciding what to do next.
        """
        await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)
        threads.fail_next_shut = True

        outcome = await workflow.set_status(thread_id=thread_id, status=Status.DONE)

        assert outcome.changed is True, "the move it did carry out was reported as no move"
        assert outcome.locked is False
        assert outcome.lock_refused is True
        assert github.label_calls[-1][-1] == "status: Done", github.label_calls
        assert "Done" in threads.metadata_of(thread_id)

    async def test_anything_else_that_fails_still_fails_the_whole_command(
        self, workflow: ItemWorkflow, thread_id: int, threads: FakeThreadGateway
    ) -> None:
        """Only the lock is survivable, because only the lock happens after everything else."""
        threads.fail_next_update = True

        with pytest.raises(DiscordGatewayError):
            await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)

    async def test_a_replacement_thread_for_a_finished_pull_request_comes_back_shut(
        self,
        registered: Repository,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        workflow: ItemWorkflow,
        thread_id: int,
        threads: FakeThreadGateway,
        pr_event,
    ) -> None:
        """On an open pull request, the lock `/status Done` took was once the only one it ever got.

        `PullRequestPolicy.shut` answers None for an open pull request at DONE, deliberately, so
        the payload never asks a delivery to touch that lock. That left nothing to shut a
        replacement: somebody deletes the thread of a finished pull request, the next event of
        any kind rebuilds it, and the new one is open to replies above a block that reads DONE.
        Running `/status Done` again does restore the lock and answers "is already DONE", which
        gives nobody a reason to run it.

        The issue half of this was closed a while ago by deciding the lock from the row on the
        rebuild path. An open pull request at DONE has no such answer in the payload at all, so
        the answer has to come from the row for the one call that opens a thread.
        """
        await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)
        await workflow.set_status(thread_id=thread_id, status=Status.DONE)
        assert threads.threads[thread_id].locked is True

        threads.threads.pop(thread_id)
        sync = build_item_sync(db_sessionmaker, threads, PullRequestPolicy())
        await sync.sync(pr_event("edited", title="Rebuilt after somebody deleted the thread"))

        rebuilt = threads.created[-1].thread_id
        assert rebuilt != thread_id, "nothing was rebuilt, so this proves nothing"
        assert threads.threads[rebuilt].locked is True, "a finished item got an open thread"

    async def test_a_lock_missed_on_the_rebuild_is_taken_on_the_next_delivery(
        self,
        registered: Repository,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        workflow: ItemWorkflow,
        thread_id: int,
        threads: FakeThreadGateway,
        pr_event,
    ) -> None:
        """The lock was asked for on the one attempt that opened the thread, and never again.

        That fact lives for a single delivery attempt. Three ordinary things can fail after the
        thread is claimed onto the row and before the lock lands: the lock refused, the reviewer
        ping refused, a thread that opens but cannot be written to. Any of them and the retry
        found a thread already there, asked for nothing, and recorded the delivery handled. The
        replacement was left open to replies above a block reading DONE, permanently, because
        nothing else locks a pull request.

        The row remembers now, so any later delivery finishes what the first one started.
        """
        await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)
        await workflow.set_status(thread_id=thread_id, status=Status.DONE)
        threads.threads.pop(thread_id)

        sync = build_item_sync(db_sessionmaker, threads, PullRequestPolicy())
        threads.fail_next_shut = True
        with pytest.raises(DiscordGatewayError):
            await sync.sync(pr_event("edited", title="Rebuilt after somebody deleted the thread"))

        rebuilt = threads.created[-1].thread_id
        assert rebuilt != thread_id, "nothing was rebuilt, so this proves nothing"
        assert threads.threads[rebuilt].locked is False, "the lock landed, so this proves nothing"

        await sync.sync(
            pr_event(
                "edited",
                title="Rebuilt after somebody deleted the thread",
                updated_at="2026-08-11T10:30:00Z",
            )
        )

        assert threads.threads[rebuilt].locked is True, "the lock nobody got round to was lost"

    async def test_set_priority_rebuilding_one_brings_it_back_shut(
        self,
        registered: Repository,
        workflow: ItemWorkflow,
        thread_id: int,
        threads: FakeThreadGateway,
    ) -> None:
        """Only the commands that take the lock themselves tell the sync to leave it alone.

        `/set_status` does, and reports a refusal to the person who ran it rather than failing
        everything before it. `/set_priority` does not touch the lock at all, so telling the sync
        to leave it would mean nobody shut a thread it had just rebuilt: a finished pull request
        would come back open to replies above a block reading DONE, which is the thing this pair
        of fixes exists to stop, reintroduced through the other command.
        """
        await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)
        await workflow.set_status(thread_id=thread_id, status=Status.DONE)
        threads.threads.pop(thread_id)

        await workflow.set_priority(thread_id=thread_id, priority=Priority.HIGH)

        rebuilt = threads.created[-1].thread_id
        assert rebuilt != thread_id, "nothing was rebuilt, so this proves nothing"
        assert threads.threads[rebuilt].locked is True, "a finished item got an open thread"

    async def test_a_lock_no_permission_will_ever_grant_does_not_fail_the_delivery(
        self,
        registered: Repository,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        workflow: ItemWorkflow,
        thread_id: int,
        threads: FakeThreadGateway,
        caplog: pytest.LogCaptureFixture,
        pr_event,
    ) -> None:
        """A permission is not a bad moment, and this one is asked for by the row.

        Failing over it would drop the delivery on the first attempt, and every later event for
        the item would drop the same way, for a thread nobody can shut until somebody grants the
        permission. Everything else in the delivery has already landed by then.
        """
        await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)
        await workflow.set_status(thread_id=thread_id, status=Status.DONE)
        threads.threads.pop(thread_id)

        sync = build_item_sync(db_sessionmaker, threads, PullRequestPolicy())
        threads.refuses_every_shut = True

        with caplog.at_level(logging.WARNING):
            result = await sync.sync(pr_event("edited", title="Rebuilt"))

        assert result.outcome is SyncOutcome.SYNCED, "one permission failed the whole delivery"
        assert "could not shut the thread" in caplog.text, "it gave up on the lock silently"

    async def test_a_replacement_for_an_unfinished_one_is_left_open(
        self,
        registered: Repository,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        thread_id: int,
        threads: FakeThreadGateway,
        pr_event,
    ) -> None:
        """The other side of it, and the one an ordinary rebuild takes."""
        threads.threads.pop(thread_id)
        sync = build_item_sync(db_sessionmaker, threads, PullRequestPolicy())

        await sync.sync(pr_event("edited"))

        assert threads.threads[threads.created[-1].thread_id].locked is False

    async def test_it_locks_the_thread_the_render_actually_wrote_to(
        self, workflow: ItemWorkflow, thread_id: int, threads: FakeThreadGateway
    ) -> None:
        """Somebody deleting the thread mid-command has the sync open a replacement. Locking the
        id the command arrived on would lock a thread that is no longer there."""
        await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)
        await threads.delete(thread_id=thread_id)

        outcome = await workflow.set_status(thread_id=thread_id, status=Status.DONE)

        assert outcome.locked is True
        rebuilt = [t for t in threads.created if t.thread_id not in threads.deleted]
        assert len(rebuilt) == 1
        assert rebuilt[0].locked is True, "the replacement thread was left open"


class TestAMoveWhoseLastStepFailed:
    """The status reaches the row before the thread is rewritten, because the render reads it
    off the row. So a render that fails leaves the row saying something happened that nobody can
    see, and the row is put back rather than left saying it.

    A person running the command is told it failed and can run it again. The board poller is the
    caller that cannot: its whole retry is the column not being written down, and both of its
    first-look guards read a card whose status already agrees and whose column was never
    recorded as one nobody has looked at.
    """

    async def test_the_row_goes_back_to_what_it_said(
        self,
        workflow: ItemWorkflow,
        thread_id: int,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
    ) -> None:
        threads.fail_next_update = True

        with pytest.raises(DiscordGatewayError):
            await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)

        db_session.expire_all()
        item = await db_session.scalar(select(TrackedItem))
        assert item is not None
        assert item.status is Status.NOT_REVIEWED, "the row kept a move nothing carried out"

    async def test_somebody_else_moving_it_first_keeps_their_answer(
        self,
        workflow: ItemWorkflow,
        thread_id: int,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Putting it back is only right where the row still says what this wrote. Two commands
        and the poller overlap here by design, and the newer answer is theirs."""
        threads.fail_next_update = True

        async def moved_by_somebody_else(*args: object, **kwargs: object) -> int | None:
            async with db_sessionmaker() as session, session.begin():
                item = await TrackedItemStore(session).get_by_id(1, lock=True)
                assert item is not None
                item.status = Status.BACKLOG
            raise DiscordGatewayError("Discord refused to update the thread")

        monkeypatch.setattr(workflow, "_rerender", moved_by_somebody_else)

        with pytest.raises(DiscordGatewayError):
            await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)

        db_session.expire_all()
        item = await db_session.scalar(select(TrackedItem))
        assert item is not None
        assert item.status is Status.BACKLOG, "it trampled a newer answer"

    async def test_being_cancelled_at_the_render_still_puts_the_row_back(
        self,
        workflow: ItemWorkflow,
        thread_id: int,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The process being asked to stop is the one failure that is not an error.

        The poller is cancelled where it stands on shutdown, and a card part way through a move
        at that moment is the case that cannot recover by itself: the row keeps a status nothing
        in Discord shows, and the first poll after the restart reads that as a card it has never
        looked at and writes it off.
        """

        async def stopped(*args: object, **kwargs: object) -> int | None:
            raise asyncio.CancelledError

        monkeypatch.setattr(workflow, "_rerender", stopped)

        with pytest.raises(asyncio.CancelledError):
            await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)

        db_session.expire_all()
        item = await db_session.scalar(select(TrackedItem))
        assert item is not None
        assert item.status is Status.NOT_REVIEWED, "shutting down left a move nobody can see"

    async def test_failing_to_put_it_back_is_said_rather_than_raised(
        self,
        workflow: ItemWorkflow,
        thread_id: int,
        threads: FakeThreadGateway,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The failure worth reporting is the one that brought us here. If the row cannot be put
        back either, the person still needs to hear about Discord, and somebody reading the log
        needs to know the row is now ahead of what Discord shows."""
        threads.fail_next_update = True
        locked_reads = 0

        class _TheSecondWriteFails(TrackedItemStore):
            async def get_by_id(
                self, tracked_item_id: int, *, lock: bool = False
            ) -> TrackedItem | None:
                nonlocal locked_reads
                locked_reads += lock
                if lock and locked_reads > 1:
                    raise RuntimeError("the database went away")
                return await super().get_by_id(tracked_item_id, lock=lock)

        monkeypatch.setattr(workflow_module, "TrackedItemStore", _TheSecondWriteFails)

        with caplog.at_level(logging.WARNING), pytest.raises(DiscordGatewayError):
            await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)

        assert "could not put tracked item" in caplog.text, "it went back silently ahead of Discord"


class TestHoldingTheItemWhileItSetsTheLock:
    """The lock this command sets is a Discord call the sync path never makes.

    Everything a sync says to Discord is held to one writer per item, and this sat outside it: an
    event for the same item could be in its own Discord phase right now, and locking is the step
    where interleaving shows, because it is last on both sides and each side decided from what it
    read before it started. A pull request made it stick. `PullRequestPolicy.shut` answers None for
    an open pull request at DONE, so on an open one nothing but another command, or a sync after
    the row has left DONE, lifts the lock `/status Done` takes.
    """

    async def test_nothing_else_can_take_the_item_while_the_lock_is_being_set(
        self,
        workflow: ItemWorkflow,
        thread_id: int,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # A pull request has to be ready for merge before it can be marked done.
        await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)

        object_id = (await stored(db_session)).github_object_id
        reached, release = asyncio.Event(), asyncio.Event()
        setting_it = threads.set_shut

        async def waits_inside(**kwargs):
            # Parked until the test lets go, so the command is mid-lock for as long as the test
            # needs and no longer: nothing here depends on one sleep outlasting another.
            reached.set()
            await release.wait()
            return await setting_it(**kwargs)

        monkeypatch.setattr(threads, "set_shut", waits_inside)

        command = asyncio.create_task(workflow.set_status(thread_id=thread_id, status=Status.DONE))
        await asyncio.wait_for(reached.wait(), timeout=5)

        # Asked from the test rather than from inside the command, so it asks for the item as a
        # stranger would. A task made inside the command inherits what the command is already
        # holding and would be let straight through, which is what reentrancy is for and not
        # what is being asked here. The command cannot let go before `release`, so Postgres
        # either turns the stranger away or hands it the item at once; the short wait only
        # bounds the first answer.
        with pytest.raises(ItemBusyError):
            await _takes_the_item(ItemLock(db_sessionmaker, wait_for=0.2), object_id)

        release.set()
        await command

        # The same stranger is let in once the command is done, so what turned it away was the
        # command's hold on this item.
        await _takes_the_item(ItemLock(db_sessionmaker, wait_for=0.2), object_id)
        assert threads.threads[thread_id].locked is True

    async def test_a_repeat_gives_up_when_the_item_moved_while_it_waited(
        self,
        workflow: ItemWorkflow,
        thread_id: int,
        threads: FakeThreadGateway,
        github: FakeGitHubClient,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Waiting for the item is only half of it. The other half is looking again afterwards.

        A repeat is a repeat because the row already says what is being asked for, and that was
        read before the wait. Waiting made the window wider rather than narrower: the whole
        reason to wait is that somebody else is writing, and this went on to act on what it knew
        before they did.
        """
        await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)
        await workflow.set_status(thread_id=thread_id, status=Status.DONE)
        tracked = await stored(db_session)
        object_id, row_id = tracked.github_object_id, tracked.id
        threads.threads[thread_id].locked = False

        holding, release, read_it = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def somebody_else_has_the_item() -> None:
            # In a task of its own, so the command below asks for the item as a stranger would.
            async with ItemLock(db_sessionmaker).held(object_id):
                holding.set()
                await release.wait()

        reading = github.get_pull_request

        async def says_when_it_has_been_read(*args, **kwargs):
            found = await reading(*args, **kwargs)
            read_it.set()
            return found

        monkeypatch.setattr(github, "get_pull_request", says_when_it_has_been_read)

        blocker = asyncio.create_task(somebody_else_has_the_item())
        await asyncio.wait_for(holding.wait(), timeout=5)
        repeat = asyncio.create_task(workflow.set_status(thread_id=thread_id, status=Status.DONE))

        # It has read the row and the labels and is now waiting for the item, which is exactly
        # where the other writer's commit lands.
        await asyncio.wait_for(read_it.wait(), timeout=5)
        async with db_sessionmaker() as session, session.begin():
            moved = await TrackedItemStore(session).get_by_id(row_id)
            assert moved is not None
            moved.status = Status.IN_REVIEW

        asked = len(threads.shut_calls)
        release.set()
        await blocker
        with pytest.raises(ItemMovedError) as refusal:
            await repeat

        assert len(threads.shut_calls) == asked, "it touched a lock on a status that had moved"
        assert threads.threads[thread_id].locked is False
        # Both callers have to be able to tell this from the ordinary repeat that had nothing to
        # do. A person is told where the item actually is, and the board poller counts the card
        # as not moved and leaves the column unwritten, which is what brings it round again.
        assert spoken(Status.IN_REVIEW) in str(refusal.value), (
            f"it did not say where the item had gone: {refusal.value}"
        )
        assert refusal.value.message == (
            f"{FULL_NAME}#7 is {spoken(Status.IN_REVIEW)} now, not {spoken(Status.DONE)}: "
            "somebody moved it while this was running, so its thread was left alone. Run this "
            f"again if you still want it in {spoken(Status.DONE)}."
        )


async def _takes_the_item(lock: ItemLock, object_id: int) -> None:
    async with lock.held(object_id):
        pass


class TestAMergedPullRequestKeepsItsShutThread:
    """The repeat branch decided the lock from the wanted status alone, and that was not enough.

    `A closed issue cannot reach here asking to be unlocked` was the argument, and it covered issues
    only: the guard refuses any status but DONE for one. A pull request has no such guard. So a
    MERGED one - thread shut by the webhook on the merge, row still reading IN_REVIEW because
    `PullRequestPolicy.status_for` leaves the status alone - reached the repeat branch asking for a
    status that is not DONE, and had its thread handed back.

    Only a later sync or `/status Done` shuts it again. `PullRequestPolicy.shut` answers True for a
    merged pull request, and `shut_for_state` agrees but is asked only of a delivery that arrived
    late; nothing has to come along to ask either. So the thread stayed open on merged work, with
    nothing due to shut it, and every later command answered that it was already where it was being
    put.

    The first test puts a merged pull request exactly there: its row and its labels both read
    IN_REVIEW, so `/status In review` has nothing to write and only the repeat branch decides the
    lock. The second holds the same rule in the change half.
    """

    async def test_a_repeat_on_a_merged_pull_request_does_not_give_the_thread_back(
        self,
        workflow: ItemWorkflow,
        thread_id: int,
        threads: FakeThreadGateway,
        sync_service: ItemSyncService,
        github: FakeGitHubClient,
        pr_event,
    ) -> None:
        await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)
        # The merge keeps the labels the pull request has, status label included. A payload
        # built fresh carries only the one it was built with, and then the command below has a
        # label to write, takes the change half, and never asks the repeat half anything.
        held = github.pull_requests[REPO_KEY].labels
        merged = replace(
            pr_event("closed", state="closed", merged=True, merged_at="2026-08-20T10:00:00Z"),
            labels=held,
        )
        # Merged on GitHub, which shuts the thread and leaves the status where it was. GitHub is
        # told as well as the sync, because the guard reads the item afresh rather than trusting
        # the row - a status is refused against what GitHub says now, not what a delivery said.
        github.pull_requests[REPO_KEY] = merged
        await sync_service.sync(merged)
        assert threads.threads[thread_id].locked is True, "the merge did not shut the thread"

        # The repeat: the labels already say IN_REVIEW and so does the row, so nothing is
        # written and only the lock is reconsidered.
        outcome = await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)

        assert outcome.changed is False, "this was meant to take the repeat half"
        assert threads.threads[thread_id].locked is True, "it unlocked merged work"
        assert outcome.wanted_locked is True

    async def test_moving_a_merged_pull_request_off_done_does_not_give_the_thread_back(
        self,
        workflow: ItemWorkflow,
        thread_id: int,
        threads: FakeThreadGateway,
        sync_service: ItemSyncService,
        github: FakeGitHubClient,
        pr_event,
    ) -> None:
        """The same rule in the other half. The row reads DONE through the merge, so a move to
        IN_REVIEW is a change, not a repeat, and that half decided from the status alone."""
        await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)
        await workflow.set_status(thread_id=thread_id, status=Status.DONE)
        merged = pr_event("closed", state="closed", merged=True, merged_at="2026-08-20T10:00:00Z")
        github.pull_requests[REPO_KEY] = merged
        await sync_service.sync(merged)
        assert threads.threads[thread_id].locked is True

        outcome = await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)

        assert outcome.changed is True, "this was meant to take the change half"
        assert threads.threads[thread_id].locked is True, "it unlocked merged work"
        assert outcome.wanted_locked is True

    async def test_a_reopened_pull_request_still_gets_its_thread_back(
        self,
        workflow: ItemWorkflow,
        thread_id: int,
        threads: FakeThreadGateway,
    ) -> None:
        """The case the repeat branch exists for, and the one the fix must not take away. A
        reopened pull request is not closed, so a refused unlock still gets a second go."""
        await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)
        await workflow.set_status(thread_id=thread_id, status=Status.DONE)
        assert threads.threads[thread_id].locked is True

        threads.fail_next_shut = True
        await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)
        assert threads.threads[thread_id].locked is True, "the unlock was refused, as arranged"

        await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)

        assert threads.threads[thread_id].locked is False, "the repeat never tried again"


def answered(
    *,
    changed: bool,
    locked: bool,
    wanted_locked: bool,
    lock_refused: bool = False,
    lock_refusal_is_permanent: bool = False,
) -> WorkflowOutcome:
    """The whole outcome for the pull request `thread_id` mirrors, every field named."""
    return WorkflowOutcome(
        full_name=FULL_NAME,
        number=7,
        changed=changed,
        locked=locked,
        lock_refused=lock_refused,
        wanted_locked=wanted_locked,
        lock_refusal_is_permanent=lock_refusal_is_permanent,
        board_has_no_column=False,
        label="",
    )


class TestEveryFieldAStatusChangeAnswersWith:
    """The whole outcome, for each way a status change can go. The reply reads some fields and the
    board poller others, so one set wrong on one path is a wrong sentence or a card written off."""

    async def test_a_repeat_at_done(self, workflow: ItemWorkflow, thread_id: int) -> None:
        await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)
        await workflow.set_status(thread_id=thread_id, status=Status.DONE)

        outcome = await workflow.set_status(thread_id=thread_id, status=Status.DONE)

        assert outcome == answered(changed=False, locked=True, wanted_locked=True)

    async def test_a_repeat_short_of_done(self, workflow: ItemWorkflow, thread_id: int) -> None:
        await workflow.set_status(thread_id=thread_id, status=Status.BACKLOG)

        outcome = await workflow.set_status(thread_id=thread_id, status=Status.BACKLOG)

        assert outcome == answered(changed=False, locked=False, wanted_locked=False)

    async def test_a_repeat_whose_lock_no_permission_will_grant(
        self, workflow: ItemWorkflow, thread_id: int, threads: FakeThreadGateway
    ) -> None:
        await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)
        await workflow.set_status(thread_id=thread_id, status=Status.DONE)
        # Opened behind the bot's back, so the repeat has a lock to ask for and Discord refuses it.
        threads.threads[thread_id].locked = False
        threads.threads[thread_id].archived = False
        threads.refuses_every_shut = True

        outcome = await workflow.set_status(thread_id=thread_id, status=Status.DONE)

        assert outcome == answered(
            changed=False,
            locked=False,
            wanted_locked=True,
            lock_refused=True,
            lock_refusal_is_permanent=True,
        )

    async def test_a_repeat_that_rebuilds_a_deleted_thread(
        self, workflow: ItemWorkflow, thread_id: int, threads: FakeThreadGateway
    ) -> None:
        await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)
        await workflow.set_status(thread_id=thread_id, status=Status.DONE)
        threads.threads.pop(thread_id)

        outcome = await workflow.set_status(thread_id=thread_id, status=Status.DONE)

        assert outcome == answered(changed=False, locked=True, wanted_locked=True)
        assert len(threads.threads) == 1, "no thread was rebuilt"

    async def test_a_change_into_done(self, workflow: ItemWorkflow, thread_id: int) -> None:
        await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)

        outcome = await workflow.set_status(thread_id=thread_id, status=Status.DONE)

        assert outcome == answered(changed=True, locked=True, wanted_locked=True)

    async def test_a_change_out_of_done(self, workflow: ItemWorkflow, thread_id: int) -> None:
        await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)
        await workflow.set_status(thread_id=thread_id, status=Status.DONE)

        outcome = await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)

        assert outcome == answered(changed=True, locked=False, wanted_locked=False)

    async def test_a_change_with_done_on_neither_side(
        self, workflow: ItemWorkflow, thread_id: int, threads: FakeThreadGateway
    ) -> None:
        await workflow.set_status(thread_id=thread_id, status=Status.BACKLOG)
        asked = list(threads.shut_calls)

        outcome = await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)

        assert outcome == answered(changed=True, locked=False, wanted_locked=False)
        assert threads.shut_calls == asked, "a change with no Done in it asked Discord for a lock"
