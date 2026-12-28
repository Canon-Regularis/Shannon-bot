"""A merge stack followed through its layers' threads, driven end to end. Issue #289.

GitHub sends `stacked` when a pull request joins a stack and nothing when one leaves or moves, so
every lifecycle delivery of a stacked pull request reads the stack whole and compares it with the
rows. Driven through the endpoint and the worker, because `stacked` getting past the endpoint's
own filter is half of what was missing.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from shannon.db.models import MirroredNote, TrackedItem
from shannon.db.stores.pull_request_stacks import PullRequestStackStore
from shannon.discord_bot.errors import (
    DiscordPermissionError,
    DiscordUnreachableError,
    ThreadNotFoundError,
)
from shannon.discord_bot.formatting import (
    format_base_change,
    format_merged_here,
    format_stack_change,
    format_stack_note,
)
from shannon.domain.stacks import Place, StackLayer, StackPullRequest, StackSnapshot
from shannon.domain.tracking import TrackedEvent
from shannon.github import mapping
from shannon.github.errors import GitHubUnavailableError
from shannon.github.webhooks.pull_request import parse_pull_request_event
from shannon.services.sync import stacks as stack_lines
from shannon.services.sync.announcements import Arrival, ClaimedLine
from shannon.services.sync.shutting import KeepsThreadsShut
from shannon.services.sync.stacks import (
    STACK_WAIT_SECONDS,
    StackBusyError,
    StackLine,
    StackLock,
    StackWait,
)
from tests.fakes.github import FakeGitHubClient
from tests.fakes.threads import FakeThreadGateway
from tests.support import github_payloads as payloads
from tests.support.db import track
from tests.support.stack import DeliveryClient, deliver, registered_stack

pytestmark = pytest.mark.integration

REPO_FULL = f"{payloads.OWNER}/{payloads.REPO}".lower()
UPDATED = "2026-08-10T12:00:00Z"
LATER = "2026-08-10T13:00:00Z"
LATER_STILL = "2026-08-10T14:00:00Z"


def _pull(number: int, **fields: Any) -> dict[str, Any]:
    """Pull request `number`, its branch `feat-<number>`, on `main` unless told otherwise."""
    body: dict[str, Any] = {
        "number": number,
        "id": payloads.PR_ID + number,
        "html_url": f"https://github.com/{payloads.OWNER}/{payloads.REPO}/pull/{number}",
        "title": f"Layer {number}",
        "head": {"ref": f"feat-{number}", "sha": "c" * 40, "repo": payloads.repository()},
        "requested_reviewers": [],
        "assignees": [],
        "updated_at": UPDATED,
    }
    body.update(fields)
    return body


def _event(action: str, number: int, **fields: Any) -> dict[str, Any]:
    return payloads.pull_request_event(action, **_pull(number, **fields))


def _ref(number: int, position: int, size: int) -> dict[str, Any]:
    return {"number": number, "position": position, "size": size, "base": {"ref": "main"}}


def _stack(number: int, *layers: tuple[int, str]) -> StackSnapshot:
    return StackSnapshot(
        number=number,
        open=any(state == "open" for _, state in layers),
        base_ref="main",
        layers=tuple(
            StackPullRequest(n, open=state == "open", merged=state == "merged")
            for n, state in layers
        ),
    )


def _serve(github: FakeGitHubClient, number: int, **fields: Any) -> None:
    """What GitHub answers for pull request `number`, for the redraw that reads it back."""
    repo = mapping.repository(payloads.repository())
    assert repo is not None
    snapshot = mapping.pull_request(_pull(number, **fields), repo)
    assert snapshot is not None
    github.pull_requests[(REPO_FULL, number)] = snapshot


@pytest_asyncio.fixture
async def github() -> FakeGitHubClient:
    found = FakeGitHubClient()
    for number in (1, 2, 3):
        _serve(found, number)
    return found


@pytest_asyncio.fixture
async def client(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    threads: FakeThreadGateway,
    github: FakeGitHubClient,
) -> AsyncIterator[DeliveryClient]:
    """Three pull requests, each with its thread, none in a stack yet."""
    async with registered_stack(db_engine, db_session, threads, github=github) as http_client:
        for number in (1, 2, 3):
            await deliver(
                http_client, "pull_request", _event("opened", number), delivery=f"o{number}"
            )
        yield http_client


async def _row(db_session: AsyncSession, number: int) -> TrackedItem:
    db_session.expire_all()
    found = await db_session.scalar(
        select(TrackedItem).where(TrackedItem.github_object_number == number)
    )
    assert found is not None
    return found


def _thread(threads: FakeThreadGateway, number: int) -> int:
    for created in threads.created:
        if f"#{number}" in created.name or created.name.endswith(f"Layer {number}"):
            return created.thread_id
    raise AssertionError(f"no thread for #{number}: {[t.name for t in threads.created]}")


def _said(threads: FakeThreadGateway, number: int) -> list[str]:
    thread = _thread(threads, number)
    return [content for posted, content in threads.posts if posted == thread]


def _saying(threads: FakeThreadGateway, number: int, words: str) -> list[str]:
    return [content for content in _said(threads, number) if words in content]


async def _stacked(
    client: DeliveryClient, github: FakeGitHubClient, *, delivery: str = "s"
) -> None:
    """Pull requests 1 and 2 put in stack 42, 1 at the bottom."""
    github.stacks[(REPO_FULL, 42)] = _stack(42, (1, "open"), (2, "open"))
    await deliver(
        client, "pull_request", _event("stacked", 1, stack=_ref(42, 1, 2)), delivery=f"{delivery}1"
    )
    await deliver(
        client, "pull_request", _event("stacked", 2, stack=_ref(42, 2, 2)), delivery=f"{delivery}2"
    )


class TestJoining:
    async def test_a_stacked_delivery_is_taken_and_each_layer_told_once(
        self, client: DeliveryClient, github: FakeGitHubClient, threads: FakeThreadGateway
    ) -> None:
        await _stacked(client, github)

        assert len(_saying(threads, 1, "Joined stack #42")) == 1
        assert len(_saying(threads, 2, "Joined stack #42")) == 1
        assert _saying(threads, 1, "Layer 1 of 2.")
        assert not _saying(threads, 3, "stack")

    async def test_a_layer_is_placed_only_by_its_own_delivery(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
    ) -> None:
        """GitHub lists #2 when #1's delivery reads the stack, but sends #2 one of its own."""
        github.stacks[(REPO_FULL, 42)] = _stack(42, (1, "open"), (2, "open"))

        await deliver(
            client, "pull_request", _event("stacked", 1, stack=_ref(42, 1, 2)), delivery="s1"
        )

        assert (await _row(db_session, 2)).stack_number is None
        assert not _saying(threads, 2, "Joined stack #42")

        await deliver(
            client, "pull_request", _event("stacked", 2, stack=_ref(42, 2, 2)), delivery="s2"
        )

        assert (await _row(db_session, 2)).stack_number == 42
        assert len(_saying(threads, 2, "Joined stack #42")) == 1

    async def test_the_place_is_written_down(
        self, client: DeliveryClient, github: FakeGitHubClient, db_session: AsyncSession
    ) -> None:
        await _stacked(client, github)

        row = await _row(db_session, 2)
        assert (row.stack_number, row.stack_position, row.stack_size, row.stack_native) == (
            42,
            2,
            2,
            True,
        )
        assert (row.pr_base_ref, row.pr_head_ref) == ("main", "feat-2")

    async def test_each_block_links_the_other_layer(
        self, client: DeliveryClient, github: FakeGitHubClient, threads: FakeThreadGateway
    ) -> None:
        await _stacked(client, github)

        one, two = _thread(threads, 1), _thread(threads, 2)
        assert f"#42 · layer 1 of 2 · #2 <#{two}>" in threads.metadata_of(one)
        assert f"#42 · layer 2 of 2 · #1 <#{one}>" in threads.metadata_of(two)

    async def test_the_blocks_owe_nothing_once_redrawn(
        self, client: DeliveryClient, github: FakeGitHubClient, db_session: AsyncSession
    ) -> None:
        await _stacked(client, github)

        for number in (1, 2):
            row = await _row(db_session, number)
            assert row.stack_shown_revision == row.stack_revision

    async def test_the_same_delivery_again_says_nothing_again(
        self, client: DeliveryClient, github: FakeGitHubClient, threads: FakeThreadGateway
    ) -> None:
        """Under a delivery id of its own, so it reaches the reconcile rather than stopping at
        the endpoint as a duplicate."""
        await _stacked(client, github)
        await deliver(
            client, "pull_request", _event("stacked", 1, stack=_ref(42, 1, 2)), delivery="s1b"
        )
        await deliver(
            client, "pull_request", _event("synchronize", 2, stack=_ref(42, 2, 2)), delivery="x2"
        )

        assert len(_saying(threads, 1, "Joined stack #42")) == 1
        assert len(_saying(threads, 2, "Joined stack #42")) == 1


class TestLeaving:
    async def test_a_layer_github_no_longer_lists_is_told_it_left(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
    ) -> None:
        await _stacked(client, github)
        github.stacks[(REPO_FULL, 42)] = _stack(42, (1, "open"))

        await deliver(client, "pull_request", _event("synchronize", 2), delivery="u2")

        assert len(_saying(threads, 2, "Left stack #42")) == 1
        assert (await _row(db_session, 2)).stack_number is None
        assert "Stack" not in threads.metadata_of(_thread(threads, 2)).split("Author")[0]
        assert "#42 · layer 1 of 1" in threads.metadata_of(_thread(threads, 1))

    async def test_a_delivery_overtaken_only_by_one_that_reads_no_stack_still_says_it_left(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """A push sees that #2 left, and fails after its sync. A draft switch, which never reads
        the stack, is taken before the retry. The retry is still the newest word on the stack;
        judged against the draft switch, #2 would never be told."""
        await _stacked(client, github)
        heard = (await _row(db_session, 2)).stack_payload_delivery_id
        assert heard is not None
        await deliver(
            client,
            "pull_request",
            _event("ready_for_review", 2, updated_at=LATER_STILL),
            delivery="r2",
        )
        assert (await _row(db_session, 2)).stack_payload_delivery_id == heard
        github.stacks[(REPO_FULL, 42)] = _stack(42, (1, "open"))
        push = replace(
            await _arrival(db_session, "synchronize", 2, updated_at=LATER), arrived=heard
        )

        await _stack_line(db_sessionmaker, threads, github, _Redraws()).say(push)

        assert len(_saying(threads, 2, "Left stack #42")) == 1
        assert (await _row(db_session, 2)).stack_number is None

    async def test_an_older_delivery_retried_late_is_not_believed_about_leaving(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """An `opened` from before #2 joined names no stack. Retried after `stacked` was worked
        through, with #2 missing from the list, it cannot tell a layer that left from one that
        merged with the layer above; only a newer delivery can."""
        await _stacked(client, github)
        github.stacks[(REPO_FULL, 42)] = _stack(42, (1, "open"))

        await _stack_line(db_sessionmaker, threads, github, _Redraws()).say(
            await _arrival(db_session, "opened", 2, stale=True)
        )

        assert not _saying(threads, 2, "Left stack")
        row = await _row(db_session, 2)
        assert row.stack_number == 42
        assert not row.stack_listed

    async def test_a_delivery_older_than_one_already_worked_through_is_not_believed_about_leaving(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """A draft switch was taken, so the row never took the push at 13:00, but the stack line
        worked through it, and it named the stack. One from 12:30 retried after it says where #2
        was."""
        await _stacked(client, github)
        heard = (await _row(db_session, 2)).stack_payload_delivery_id
        assert heard is not None
        await deliver(
            client,
            "pull_request",
            _event("ready_for_review", 2, updated_at=LATER_STILL),
            delivery="r2",
        )
        line = _stack_line(db_sessionmaker, threads, github, _Redraws())
        newer = await _arrival(db_session, "synchronize", 2, updated_at=LATER, stack=_ref(42, 2, 2))
        await line.say(replace(newer, arrived=heard))
        github.stacks[(REPO_FULL, 42)] = _stack(42, (1, "open"))

        older = await _arrival(db_session, "synchronize", 2, updated_at="2026-08-10T12:30:00Z")
        await line.say(replace(older, arrived=heard))

        assert not _saying(threads, 2, "Left stack")
        assert (await _row(db_session, 2)).stack_number == 42

    @pytest.mark.parametrize("left", [False, True], ids=["nothing changed", "it left"])
    async def test_a_delivery_with_no_update_time_is_believed_and_noted_as_nothing(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        left: bool,
    ) -> None:
        """With no time to order it by, nothing says it was overtaken, and nothing can be noted
        for a later one to be ordered against."""
        await _stacked(client, github)
        before = await _row(db_session, 2)
        noted = (before.stack_payload_updated_at, before.stack_payload_delivery_id)
        if left:
            github.stacks[(REPO_FULL, 42)] = _stack(42, (1, "open"))
        stack: dict[str, Any] = {} if left else {"stack": _ref(42, 2, 2)}

        await _stack_line(db_sessionmaker, threads, github, _Redraws()).say(
            await _arrival(db_session, "synchronize", 2, updated_at=None, **stack)
        )

        after = await _row(db_session, 2)
        assert (after.stack_payload_updated_at, after.stack_payload_delivery_id) == noted
        assert bool(_saying(threads, 2, "Left stack #42")) is left
        assert (after.stack_number is None) is left

    async def test_a_delivery_whose_stack_line_never_ran_is_noted_as_it_is_taken(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """#3's newer `edited` was taken, but its stack line went back before it noted anything.
        The recorder noted it, so an older `stacked` retried after it is not believed about
        joining. Issue #289."""

        async def went_back(self: StackLine, arrival: Arrival) -> None:
            return None

        monkeypatch.setattr(StackLine, "say", went_back)
        await deliver(client, "pull_request", _event("edited", 3, updated_at=LATER), delivery="e3")
        monkeypatch.undo()
        row = await _row(db_session, 3)
        assert row.stack_payload_delivery_id == row.last_delivery_id
        github.stacks[(REPO_FULL, 42)] = _stack(42, (3, "open"))

        await _stack_line(db_sessionmaker, threads, github, _Redraws()).say(
            await _arrival(db_session, "stacked", 3, stale=True, stack=_ref(42, 1, 1))
        )

        assert not _saying(threads, 3, "Joined stack")
        assert (await _row(db_session, 3)).stack_number is None

    async def test_a_delivery_older_than_one_that_read_no_stack_is_not_believed_about_leaving(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """#3 was placed in stack 42 earlier, and its newer `opened` was taken with no stack read
        (none on its payload). A delivery of #3 older than that `opened`, retried late, says where
        #3 was, so it is not believed about leaving."""
        await deliver(client, "pull_request", _event("opened", 3), delivery="o3")
        row = await _row(db_session, 3)
        assert row.stack_payload_delivery_id == row.last_delivery_id
        await _place(db_sessionmaker, 3, Place(42, 2, 2), revision=1)
        github.stacks[(REPO_FULL, 42)] = _stack(42, (1, "open"))

        await _stack_line(db_sessionmaker, threads, github, _Redraws()).say(
            await _arrival(db_session, "synchronize", 3, stale=True)
        )

        assert not _saying(threads, 3, "Left stack")
        assert (await _row(db_session, 3)).stack_number == 42

    async def test_an_edited_delivery_reads_the_stack_too(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
    ) -> None:
        """A retarget arrives as `edited`, and GitHub may send nothing else for it."""
        await _stacked(client, github)
        github.stacks[(REPO_FULL, 42)] = _stack(42, (1, "open"))

        await deliver(client, "pull_request", _event("edited", 2), delivery="e2")

        assert len(_saying(threads, 2, "Left stack #42")) == 1
        assert (await _row(db_session, 2)).stack_number is None

    async def test_a_stack_github_has_not_got_is_not_believed_over_the_payload(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
    ) -> None:
        """The payload says stack 42 moments ago; a 404 for it is the read being wrong, so what
        the payload says is kept. Believed, #3 would be in a stack that is gone, and say nothing."""
        await deliver(
            client, "pull_request", _event("stacked", 3, stack=_ref(42, 3, 3)), delivery="s3"
        )

        assert len(_saying(threads, 3, "Joined stack #42")) == 1
        assert (await _row(db_session, 3)).stack_number == 42

    async def test_a_stack_github_no_longer_has_is_left_only_by_the_delivered_layer(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
    ) -> None:
        """The other layer may be part of a landing its own delivery has not caught up with, so
        it keeps its place until that delivery says otherwise; its block owes a redraw, and the
        redraw takes #1 out of it."""
        await _stacked(client, github)
        before = (await _row(db_session, 2)).stack_revision
        assert f"<#{_thread(threads, 1)}>" in threads.metadata_of(_thread(threads, 2))
        del github.stacks[(REPO_FULL, 42)]

        await deliver(client, "pull_request", _event("synchronize", 1), delivery="u1")

        assert len(_saying(threads, 1, "Left stack #42")) == 1
        assert not _saying(threads, 2, "Left stack")
        assert (await _row(db_session, 1)).stack_number is None
        two = await _row(db_session, 2)
        assert two.stack_number == 42
        assert two.stack_revision > before
        assert two.stack_shown_revision == two.stack_revision
        assert f"<#{_thread(threads, 1)}>" not in threads.metadata_of(_thread(threads, 2))

    async def test_a_layer_github_lists_again_is_back_in_the_other_blocks(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """#2 was left out of one list and is in the next, where it was: nobody is told
        anything, and #1's block links it again."""
        await _place(db_sessionmaker, 1, Place(42, 1, 2))
        await _place(db_sessionmaker, 2, Place(42, 2, 2), listed=False)
        github.stacks[(REPO_FULL, 42)] = _stack(42, (1, "open"), (2, "open"))

        await deliver(
            client, "pull_request", _event("synchronize", 1, stack=_ref(42, 1, 2)), delivery="u1"
        )

        assert not _saying(threads, 1, "stack")
        assert not _saying(threads, 2, "stack")
        assert (await _row(db_session, 2)).stack_listed
        one = await _row(db_session, 1)
        assert one.stack_revision == 1
        assert f"<#{_thread(threads, 2)}>" in threads.metadata_of(_thread(threads, 1))

    async def test_a_label_reads_no_stack(
        self, client: DeliveryClient, github: FakeGitHubClient
    ) -> None:
        await _stacked(client, github)
        github.stack_calls.clear()

        await deliver(
            client,
            "pull_request",
            {
                **_event("labeled", 1, stack=_ref(42, 1, 2)),
                "label": {"name": "bug", "color": "d73a4a"},
            },
            delivery="l1",
        )

        assert not github.stack_calls


class TestWhenTheStackCannotBeRead:
    async def test_the_payload_still_places_its_own_pull_request(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
    ) -> None:
        github.stack_error = GitHubUnavailableError("GitHub is down")

        await deliver(
            client, "pull_request", _event("stacked", 1, stack=_ref(42, 1, 2)), delivery="s1"
        )

        assert len(_saying(threads, 1, "Joined stack #42")) == 1
        assert (await _row(db_session, 1)).stack_number == 42
        assert not _saying(threads, 2, "stack")


class TestLanding:
    async def test_every_layer_hears_once_that_its_stack_landed(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
    ) -> None:
        await _stacked(client, github)
        github.stacks[(REPO_FULL, 42)] = _stack(42, (1, "merged"), (2, "merged"))
        merged = {"state": "closed", "merged": True, "merged_at": LATER, "updated_at": LATER}

        await deliver(
            client,
            "pull_request",
            _event("closed", 1, stack=_ref(42, 1, 2), **merged),
            delivery="c1",
        )
        await deliver(
            client,
            "pull_request",
            _event("closed", 2, stack=_ref(42, 2, 2), **merged),
            delivery="c2",
        )
        await deliver(
            client,
            "pull_request",
            _event("closed", 1, stack=_ref(42, 1, 2), **merged),
            delivery="c1b",
        )

        for number in (1, 2):
            landed = _saying(threads, number, "Stack #42 landed")
            assert len(landed) == 1, _said(threads, number)
            assert "All 2 layers are merged into `main`." in landed[0]

    async def test_the_lowest_open_layer_is_told_it_is_the_bottom(
        self, client: DeliveryClient, github: FakeGitHubClient, threads: FakeThreadGateway
    ) -> None:
        await _stacked(client, github)
        github.stacks[(REPO_FULL, 42)] = _stack(42, (1, "merged"), (2, "open"))
        merged = {"state": "closed", "merged": True, "merged_at": LATER, "updated_at": LATER}

        await deliver(
            client,
            "pull_request",
            _event("closed", 1, stack=_ref(42, 1, 2), **merged),
            delivery="c1",
        )

        assert len(_saying(threads, 2, "Now the bottom of stack #42")) == 1
        assert not _saying(threads, 2, "landed")


class TestBlocking:
    async def test_each_close_of_a_reopened_layer_blocks_the_ones_above(
        self, client: DeliveryClient, github: FakeGitHubClient, threads: FakeThreadGateway
    ) -> None:
        await _stacked(client, github)
        closed = {"state": "closed", "updated_at": LATER}

        github.stacks[(REPO_FULL, 42)] = _stack(42, (1, "closed"), (2, "open"))
        await deliver(client, "pull_request", _event("closed", 1, **closed), delivery="c1")
        github.stacks[(REPO_FULL, 42)] = _stack(42, (1, "open"), (2, "open"))
        await deliver(
            client,
            "pull_request",
            _event("reopened", 1, stack=_ref(42, 1, 2), updated_at=LATER_STILL),
            delivery="r1",
        )
        assert len(_saying(threads, 2, "Blocked: #1 closed without merging")) == 1
        github.stacks[(REPO_FULL, 42)] = _stack(42, (1, "closed"), (2, "open"))
        await deliver(
            client,
            "pull_request",
            _event("closed", 1, state="closed", updated_at="2026-08-10T15:00:00Z"),
            delivery="c1b",
        )

        assert len(_saying(threads, 2, "Blocked: #1 closed without merging")) == 2
        assert not _saying(threads, 1, "Blocked")

    async def test_a_second_close_worked_through_before_its_reopen_is_still_said(
        self, client: DeliveryClient, github: FakeGitHubClient, threads: FakeThreadGateway
    ) -> None:
        """The queue keeps no order per item: a reopen that failed once is retried after the
        close that followed it. Each close is said under its own key, so nothing the reopen does
        can swallow the second one."""
        await _stacked(client, github)
        github.stacks[(REPO_FULL, 42)] = _stack(42, (1, "closed"), (2, "open"))

        await deliver(
            client,
            "pull_request",
            _event("closed", 1, state="closed", updated_at=LATER),
            delivery="c1",
        )
        await deliver(
            client,
            "pull_request",
            _event("closed", 1, state="closed", updated_at="2026-08-10T15:00:00Z"),
            delivery="c1b",
        )
        await deliver(
            client,
            "pull_request",
            _event("reopened", 1, stack=_ref(42, 1, 2), updated_at=LATER_STILL),
            delivery="r1",
        )

        assert len(_saying(threads, 2, "Blocked: #1 closed without merging")) == 2


class TestASiblingThatCannotBeTold:
    async def test_a_deleted_sibling_thread_does_not_fail_the_delivery(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
    ) -> None:
        await _stacked(client, github)
        github.stacks[(REPO_FULL, 42)] = _stack(42, (2, "open"), (1, "open"))
        sibling = _thread(threads, 2)
        original = threads.post

        async def refusing(*, thread_id: int, **kwargs: Any) -> Any:
            if thread_id == sibling:
                raise ThreadNotFoundError("that thread was deleted")
            return await original(thread_id=thread_id, **kwargs)

        threads.post = refusing  # type: ignore[method-assign]

        await deliver(
            client, "pull_request", _event("synchronize", 1, stack=_ref(42, 2, 2)), delivery="x1"
        )

        assert len(_saying(threads, 1, "Moved in stack #42")) == 1
        assert (await _row(db_session, 2)).stack_position == 1


class TestANewThread:
    async def test_the_other_blocks_link_it_from_the_next_read_of_the_stack(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
    ) -> None:
        """Somebody deleted #2's thread, and a delivery that reads no stack opened it again. #1's
        block still links the old one until the stack is read. Issue #289."""
        await _stacked(client, github)
        old = _thread(threads, 2)
        await threads.delete(thread_id=old)
        await deliver(
            client,
            "pull_request",
            {
                **_event("labeled", 2, stack=_ref(42, 2, 2)),
                "label": {"name": "bug", "color": "d73a4a"},
            },
            delivery="l2",
        )
        new = (await _row(db_session, 2)).discord_thread_id
        assert new is not None and new != old

        await deliver(
            client, "pull_request", _event("synchronize", 2, stack=_ref(42, 2, 2)), delivery="x2"
        )

        block = threads.metadata_of(_thread(threads, 1))
        assert f"#2 <#{new}>" in block
        assert f"<#{old}>" not in block
        assert (await _row(db_session, 2)).stack_thread_seen == new


class TestAThreadThatTurnedStacksOff:
    async def test_it_is_not_told_but_its_place_is_still_written(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: Any,
    ) -> None:
        await track(
            db_sessionmaker, thread_id=_thread(threads, 2), on=(), off=(TrackedEvent.STACK,)
        )

        await _stacked(client, github)

        assert not _saying(threads, 2, "Joined")
        assert len(_saying(threads, 1, "Joined stack #42")) == 1
        assert (await _row(db_session, 2)).stack_number == 42
        two = (await _row(db_session, 2)).id
        keys = await db_session.scalars(
            select(MirroredNote.note_key).where(MirroredNote.tracked_item_id == two)
        )
        assert not [key for key in keys if key.startswith("stack")]


class TestMoving:
    async def test_two_layers_that_swapped_are_each_told_they_moved(
        self, client: DeliveryClient, github: FakeGitHubClient, threads: FakeThreadGateway
    ) -> None:
        await _stacked(client, github)
        github.stacks[(REPO_FULL, 42)] = _stack(42, (2, "open"), (1, "open"))

        await deliver(
            client, "pull_request", _event("synchronize", 1, stack=_ref(42, 2, 2)), delivery="x1"
        )

        assert _saying(threads, 1, "Now layer 2 of 2. Was 1 of 2.")
        assert _saying(threads, 2, "Now layer 1 of 2. Was 2 of 2.")
        assert len(_saying(threads, 1, "Moved in stack #42")) == 1

    async def test_a_layer_found_in_a_stack_not_yet_locked_waits_for_its_own_delivery_to_move(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """#2 is written down in stack 5 and GitHub now lists it in 42. #1's delivery locks only
        42 at first; finding #2 in 5, it takes 5 as well and reads it. Lists alone cannot say
        whether 42 is ahead or 5 is behind, so #2 is moved only by its own `stacked`."""
        await _place(db_sessionmaker, 2, Place(5, 1, 1))
        github.stacks[(REPO_FULL, 42)] = _stack(42, (1, "open"), (2, "open"))

        await deliver(
            client, "pull_request", _event("stacked", 1, stack=_ref(42, 1, 2)), delivery="s1"
        )

        assert (REPO_FULL, 5) in github.stack_calls
        two = await _row(db_session, 2)
        assert two.stack_number == 5
        assert not two.stack_listed
        assert not _saying(threads, 2, "stack #42")
        assert len(_saying(threads, 1, "Joined stack #42")) == 1

        await deliver(
            client, "pull_request", _event("stacked", 2, stack=_ref(42, 2, 2)), delivery="s2"
        )

        assert (await _row(db_session, 2)).stack_number == 42
        assert len(_saying(threads, 2, "Moved to stack #42")) == 1
        assert _saying(threads, 2, "Was in stack #5. Now layer 2 of 2.")


class TestARetry:
    async def test_a_sibling_discord_could_not_reach_is_told_on_the_retry(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
    ) -> None:
        """Not lasting, so the delivery fails before anything is written and the retry says it.
        The delivered layer's own line was claimed the first time and is not said twice."""
        await _stacked(client, github)
        github.stacks[(REPO_FULL, 42)] = _stack(42, (2, "open"), (1, "open"))
        sibling = _thread(threads, 2)
        original = threads.post
        refused: list[int] = []

        async def once(*, thread_id: int, **kwargs: Any) -> Any:
            if thread_id == sibling and not refused:
                refused.append(thread_id)
                raise DiscordUnreachableError("connection reset")
            return await original(thread_id=thread_id, **kwargs)

        threads.post = once  # type: ignore[method-assign]

        await deliver(
            client, "pull_request", _event("synchronize", 1, stack=_ref(42, 2, 2)), delivery="x1"
        )

        assert refused
        assert len(_saying(threads, 1, "Moved in stack #42")) == 1
        assert len(_saying(threads, 2, "Moved in stack #42")) == 1
        assert (await _row(db_session, 2)).stack_position == 1

    async def test_a_redraw_owed_in_between_does_not_say_a_line_twice(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """#1 and #2 swapped. #1 was told, telling #2 failed, so nothing was written; then #3's
        delivery fell back and owed both blocks a redraw. The retry says only #2's line."""
        await _place(db_sessionmaker, 1, Place(42, 1, 2), revision=1, shown=1)
        await _place(db_sessionmaker, 2, Place(42, 2, 2), revision=1, shown=1)
        github.stacks[(REPO_FULL, 42)] = _stack(42, (2, "open"), (1, "open"))
        sibling = _thread(threads, 2)
        original = threads.post
        refused: list[int] = []

        async def once(*, thread_id: int, **kwargs: Any) -> Any:
            if thread_id == sibling and not refused:
                refused.append(thread_id)
                raise DiscordUnreachableError("connection reset")
            return await original(thread_id=thread_id, **kwargs)

        threads.post = once  # type: ignore[method-assign]
        line = _stack_line(db_sessionmaker, threads, github, _Redraws())
        swap = await _arrival(db_session, "synchronize", 1, stack=_ref(42, 2, 2))

        with pytest.raises(DiscordUnreachableError):
            await line.say(swap)
        github.stack_error = GitHubUnavailableError("GitHub is down")
        await line.say(await _arrival(db_session, "stacked", 3, stack=_ref(42, 3, 3)))
        assert (await _row(db_session, 1)).stack_revision == 2
        github.stack_error = None
        await line.say(swap)

        assert len(_saying(threads, 1, "Moved in stack #42")) == 1
        assert len(_saying(threads, 2, "Moved in stack #42")) == 1

    async def test_a_write_that_failed_after_the_lines_says_none_of_them_twice(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await _stacked(client, github)
        github.stacks[(REPO_FULL, 42)] = _stack(42, (2, "open"), (1, "open"))
        original = PullRequestStackStore.remember
        failed: list[int] = []

        async def once(
            self: PullRequestStackStore,
            tracked_item_id: int,
            place: Place,
            expected: int,
            *,
            seen: int | None = None,
        ) -> bool:
            if not failed:
                failed.append(tracked_item_id)
                raise RuntimeError("the database went away")
            return await original(self, tracked_item_id, place, expected, seen=seen)

        monkeypatch.setattr(PullRequestStackStore, "remember", once)

        await deliver(
            client, "pull_request", _event("synchronize", 1, stack=_ref(42, 2, 2)), delivery="x1"
        )

        assert failed
        assert len(_saying(threads, 1, "Moved in stack #42")) == 1
        assert len(_saying(threads, 2, "Moved in stack #42")) == 1
        assert (await _row(db_session, 1)).stack_position == 2


async def _place(
    sessionmaker: async_sessionmaker[AsyncSession],
    number: int,
    place: Place,
    *,
    revision: int = 0,
    shown: int = 0,
    listed: bool = True,
) -> None:
    async with sessionmaker() as session, session.begin():
        await session.execute(
            update(TrackedItem)
            .where(TrackedItem.github_object_number == number)
            .values(
                stack_number=place.number,
                stack_position=place.position,
                stack_size=place.size,
                stack_native=place.native,
                stack_revision=revision,
                stack_shown_revision=shown,
                stack_listed=listed,
                # As the stack service writes it: seen in the thread it is in.
                stack_thread_seen=TrackedItem.discord_thread_id,
            )
        )


class _Redraws:
    """Stands in for `/regenerate`'s path, noting which threads it was asked to redraw."""

    def __init__(
        self,
        *,
        failing: frozenset[int] = frozenset(),
        error: Exception | None = None,
        takes: float = 0.0,
    ) -> None:
        self.drawn: list[int] = []
        self._failing = failing
        self._error = error or DiscordPermissionError("the bot may not edit that thread")
        self._takes = takes

    async def regenerate(self, *, thread_id: int) -> object:
        await asyncio.sleep(self._takes)
        self.drawn.append(thread_id)
        if thread_id in self._failing:
            raise self._error
        return None


def _stack_line(
    sessionmaker: async_sessionmaker[AsyncSession],
    threads: FakeThreadGateway,
    github: FakeGitHubClient,
    redraw: _Redraws,
    *,
    within: timedelta = timedelta(seconds=30),
    wait_for: float = STACK_WAIT_SECONDS,
) -> StackLine:
    return StackLine(
        sessionmaker,
        ClaimedLine(sessionmaker, threads, KeepsThreadsShut(sessionmaker, threads)),
        github,
        lock=StackLock(sessionmaker, wait_for=wait_for),
        redraw=redraw,
        render=format_stack_change,
        render_note=format_stack_note,
        render_base=format_base_change,
        render_merge=format_merged_here,
        redraw_within=within,
        delivery_within=timedelta(seconds=60),
    )


async def _arrival(
    db_session: AsyncSession, action: str, number: int, *, stale: bool = False, **fields: Any
) -> Arrival:
    """A delivery handed to the stack line directly, as the item handler would hand it. A `stale`
    one carries an older queue number than the row's newest, as a retry another overtook does."""
    payload = _event(action, number, **fields)
    snapshot = parse_pull_request_event(action, payload)
    assert snapshot is not None
    row = await _row(db_session, number)
    assert row.discord_thread_id is not None and row.last_delivery_id is not None
    return Arrival(
        action=action,
        snapshot=snapshot,
        payload=payload,
        tracked_item_id=row.id,
        thread_id=row.discord_thread_id,
        guild_id=1,
        arrived=row.last_delivery_id - (1 if stale else 0),
    )


@pytest.fixture
def seven(github: FakeGitHubClient) -> Iterator[None]:
    for number in range(4, 8):
        _serve(github, number)
    yield


class TestTheRedraws:
    async def _seven_owed(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        for number in range(4, 8):
            await deliver(client, "pull_request", _event("opened", number), delivery=f"o{number}")
        for number in range(1, 8):
            await _place(sessionmaker, number, Place(42, number, 7), revision=1)
        github.stacks[(REPO_FULL, 42)] = _stack(42, *((n, "open") for n in range(1, 8)))

    async def test_a_layer_that_left_and_missed_its_redraw_is_paid_by_the_next_delivery(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """#2 left, so it is in no stack any more and no stack's delivery finds it by number.
        Its block still shows stack 42 until somebody redraws it."""
        await _stacked(client, github)
        github.stacks[(REPO_FULL, 42)] = _stack(42, (1, "open"))
        two = _thread(threads, 2)
        flaky = _Redraws(
            failing=frozenset({two}), error=DiscordUnreachableError("connection reset")
        )

        await _stack_line(db_sessionmaker, threads, github, flaky).say(
            await _arrival(db_session, "synchronize", 2)
        )
        row = await _row(db_session, 2)
        assert row.stack_number is None
        assert row.stack_shown_revision < row.stack_revision

        redraw = _Redraws()
        await _stack_line(db_sessionmaker, threads, github, redraw).say(
            await _arrival(db_session, "synchronize", 1)
        )

        assert two in redraw.drawn
        row = await _row(db_session, 2)
        assert row.stack_shown_revision == row.stack_revision

    async def test_at_most_five_blocks_are_redrawn_and_the_delivered_one_first(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        seven: None,
    ) -> None:
        await self._seven_owed(client, github, db_sessionmaker)
        redraw = _Redraws()

        await _stack_line(db_sessionmaker, threads, github, redraw).say(
            await _arrival(db_session, "synchronize", 3, stack=_ref(42, 3, 7))
        )

        assert redraw.drawn == [_thread(threads, n) for n in (3, 1, 2, 4, 5)]
        for number in (6, 7):
            row = await _row(db_session, number)
            assert row.stack_shown_revision < row.stack_revision

    async def test_a_block_that_cannot_be_redrawn_takes_no_place_next_time(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        seven: None,
    ) -> None:
        await self._seven_owed(client, github, db_sessionmaker)
        redraw = _Redraws(failing=frozenset({_thread(threads, 1)}))
        line = _stack_line(db_sessionmaker, threads, github, redraw)

        await line.say(await _arrival(db_session, "synchronize", 3, stack=_ref(42, 3, 7)))
        await line.say(await _arrival(db_session, "synchronize", 3, stack=_ref(42, 3, 7)))

        assert redraw.drawn[5:] == [_thread(threads, n) for n in (6, 7)]
        assert (await _row(db_session, 1)).stack_shown_revision == 1

    async def test_redraws_that_run_out_of_time_stay_owed_and_fail_nothing(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """Checked before each redraw, never by cancelling one: a redraw is started only with
        room for its item wait and its read from GitHub left, so its waits end inside the
        limit."""
        await _place(db_sessionmaker, 1, Place(42, 1, 2), revision=1)
        await _place(db_sessionmaker, 2, Place(42, 2, 2), revision=1)
        github.stacks[(REPO_FULL, 42)] = _stack(42, (1, "open"), (2, "open"))
        redraw = _Redraws(takes=1.0)
        within = timedelta(seconds=stack_lines.REDRAW_ROOM_SECONDS + 0.5)

        await _stack_line(db_sessionmaker, threads, github, redraw, within=within).say(
            await _arrival(db_session, "synchronize", 1, stack=_ref(42, 1, 2))
        )

        assert redraw.drawn == [_thread(threads, 1)]
        assert (await _row(db_session, 2)).stack_shown_revision == 0

    async def test_redraws_stop_where_the_delivery_s_own_budget_ends(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """The sync and the reconcile before them used most of it, whatever the share allows."""
        await _place(db_sessionmaker, 1, Place(42, 1, 1), revision=1)
        github.stacks[(REPO_FULL, 42)] = _stack(42, (1, "open"))
        redraw = _Redraws()
        arrival = await _arrival(db_session, "synchronize", 1, stack=_ref(42, 1, 1))
        started = asyncio.get_running_loop().time() - 55

        await _stack_line(db_sessionmaker, threads, github, redraw).say(
            replace(arrival, started=started)
        )

        assert redraw.drawn == []
        assert (await _row(db_session, 1)).stack_shown_revision == 0

    async def test_a_redraw_that_may_pass_stays_owed(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        await _place(db_sessionmaker, 1, Place(42, 1, 1), revision=1)
        github.stacks[(REPO_FULL, 42)] = _stack(42, (1, "open"))
        redraw = _Redraws(
            failing=frozenset({_thread(threads, 1)}), error=DiscordUnreachableError("reset")
        )

        await _stack_line(db_sessionmaker, threads, github, redraw).say(
            await _arrival(db_session, "synchronize", 1, stack=_ref(42, 1, 1))
        )

        assert redraw.drawn == [_thread(threads, 1)]
        assert (await _row(db_session, 1)).stack_shown_revision == 0

    async def test_an_ordinary_sync_counts_its_block_as_shown(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """It renders the place the rows hold, so it pays what the block owed: a later stack
        delivery does not spend a redraw on it."""
        await _place(db_sessionmaker, 1, Place(42, 1, 1), revision=3)

        await deliver(
            client,
            "pull_request",
            {**_event("labeled", 1), "label": {"name": "bug", "color": "d73a4a"}},
            delivery="l1",
        )

        assert (await _row(db_session, 1)).stack_shown_revision == 3
        assert "#42 · layer 1 of 1" in threads.metadata_of(_thread(threads, 1))


class TestTheFallBack:
    async def test_a_close_while_github_is_out_is_not_said(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
    ) -> None:
        """Only GitHub's list says which layers are above it; the rows cannot."""
        await _stacked(client, github)
        github.stack_error = GitHubUnavailableError("GitHub is down")

        await deliver(
            client,
            "pull_request",
            _event("closed", 1, state="closed", updated_at=LATER, stack=_ref(42, 1, 2)),
            delivery="c1",
        )

        assert not _saying(threads, 2, "Blocked")

    async def test_a_close_of_a_layer_never_placed_still_blocks_the_layer_above(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """#2 was tracked after it joined, so only its closing delivery places it, and that
        delivery is the only one that can say the close."""
        await _place(db_sessionmaker, 1, Place(42, 1, 3))
        await _place(db_sessionmaker, 3, Place(42, 3, 3))
        github.stacks[(REPO_FULL, 42)] = _stack(42, (1, "open"), (2, "closed"), (3, "open"))

        await deliver(
            client,
            "pull_request",
            _event("closed", 2, state="closed", updated_at=LATER, stack=_ref(42, 2, 3)),
            delivery="c2",
        )

        assert len(_saying(threads, 3, "Blocked: #2 closed without merging")) == 1
        assert not _saying(threads, 1, "Blocked")

    async def test_a_close_retried_after_its_layer_moved_to_another_stack_is_not_said(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """#1's close in stack 42 is worked through late: GitHub lists #1 in stack 43 now."""
        await _stacked(client, github)
        await _place(db_sessionmaker, 1, Place(43, 1, 2))
        await _place(db_sessionmaker, 3, Place(43, 2, 2))
        github.stacks[(REPO_FULL, 42)] = _stack(42, (2, "open"))
        github.stacks[(REPO_FULL, 43)] = _stack(43, (1, "closed"), (3, "open"))

        await deliver(
            client,
            "pull_request",
            _event("closed", 1, state="closed", updated_at=LATER, stack=_ref(42, 1, 2)),
            delivery="c1",
        )

        assert not _saying(threads, 2, "Blocked")
        assert not _saying(threads, 3, "Blocked")

    async def test_a_layer_placed_while_github_is_out_takes_a_stale_row_out_of_the_blocks(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """#2 left silently and #3 was stacked in its place: #1's block must not show both."""
        await _place(db_sessionmaker, 1, Place(42, 1, 2))
        await _place(db_sessionmaker, 2, Place(42, 2, 2))
        github.stack_error = GitHubUnavailableError("GitHub is down")

        await deliver(
            client, "pull_request", _event("stacked", 3, stack=_ref(42, 2, 2)), delivery="s3"
        )

        assert len(_saying(threads, 3, "Joined stack #42")) == 1
        assert not (await _row(db_session, 2)).stack_listed
        assert (await _row(db_session, 2)).stack_number == 42
        block = threads.metadata_of(_thread(threads, 1))
        assert f"#42 · layer 1 of 2 · #3 <#{_thread(threads, 3)}>" in block
        assert "#2 <#" not in block

    async def test_a_row_gone_by_the_time_the_locks_are_held_keeps_nothing(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The repository was let go of between the first read and the locks. A fall-back that
        went on would move #1 to the stack its payload names."""
        await _stacked(client, github)
        github.stack_error = GitHubUnavailableError("GitHub is down")
        before = await _row(db_session, 1)
        number, revision = before.stack_number, before.stack_revision
        arrival = await _arrival(db_session, "stacked", 1, stack=_ref(43, 1, 1))
        original = PullRequestStackStore.get
        reads: list[int] = []

        async def gone_the_second_time(
            self: PullRequestStackStore, tracked_item_id: int
        ) -> StackLayer | None:
            reads.append(tracked_item_id)
            return await original(self, tracked_item_id) if len(reads) == 1 else None

        monkeypatch.setattr(PullRequestStackStore, "get", gone_the_second_time)

        await _stack_line(db_sessionmaker, threads, github, _Redraws()).say(arrival)

        assert len(reads) == 2
        db_session.expire_all()
        after = await _row(db_session, 1)
        assert (after.stack_number, after.stack_revision) == (number, revision)
        assert not _saying(threads, 1, "stack #43")

    async def test_a_row_gone_while_the_stack_was_read_keeps_nothing(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The same, with GitHub answering: the reconcile has no row to plan from. One that went
        on would tell #2 that #1's close blocks it."""
        await _stacked(client, github)
        github.stacks[(REPO_FULL, 42)] = _stack(42, (1, "closed"), (2, "open"))
        async with db_sessionmaker() as session, session.begin():
            await session.execute(
                update(TrackedItem)
                .where(TrackedItem.github_object_number == 1)
                .values(github_state="closed")
            )
        arrival = await _arrival(db_session, "closed", 1, state="closed", updated_at=LATER)
        original = PullRequestStackStore.get
        reads: list[int] = []

        async def gone_the_second_time(
            self: PullRequestStackStore, tracked_item_id: int
        ) -> StackLayer | None:
            reads.append(tracked_item_id)
            return await original(self, tracked_item_id) if len(reads) == 1 else None

        monkeypatch.setattr(PullRequestStackStore, "get", gone_the_second_time)

        await _stack_line(db_sessionmaker, threads, github, _Redraws()).say(arrival)

        assert len(reads) == 2
        assert not _saying(threads, 2, "Blocked")

    async def test_a_delivery_the_row_has_moved_past_keeps_nothing(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """An older delivery retried late would put back a place a newer one corrected."""
        github.stack_error = GitHubUnavailableError("GitHub is down")

        await _stack_line(db_sessionmaker, threads, github, _Redraws()).say(
            await _arrival(db_session, "stacked", 1, stale=True, stack=_ref(42, 1, 2))
        )

        assert (await _row(db_session, 1)).stack_number is None
        assert not _saying(threads, 1, "stack")


class TestTheLastRound:
    async def test_a_fall_back_whose_row_stays_out_of_reach_keeps_nothing(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Its row is never under the locks held, so the payload's place is not written."""
        github.stack_error = GitHubUnavailableError("GitHub is down")
        monkeypatch.setattr(stack_lines, "_outside", lambda rows, keys: frozenset({5}))

        await _stack_line(db_sessionmaker, threads, github, _Redraws()).say(
            await _arrival(db_session, "stacked", 1, stack=_ref(42, 1, 2))
        )

        assert (await _row(db_session, 1)).stack_number is None
        assert not _saying(threads, 1, "stack")


class TestTheLock:
    @pytest.mark.parametrize(
        ("delivered", "position", "order"),
        [(1, 2, ["one", "one", "two"]), (2, 1, ["one", "two", "two"])],
        ids=["the lower one delivered", "the higher one delivered"],
    )
    async def test_every_row_is_written_in_id_order_the_delivered_one_included(
        self,
        delivered: int,
        position: int,
        order: list[str],
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Two reconciles of different stacks can each write a row the other's delivery is
        about. Taken out of order, each holds one and waits for the other. The delivered row is
        noted at its own turn, neither first nor last. Issue #307."""
        await _stacked(client, github)
        github.stacks[(REPO_FULL, 42)] = _stack(42, (2, "open"), (1, "open"))
        taken: list[int] = []
        for name in ("heard", "remember", "forget", "unlist", "touch"):
            original = getattr(PullRequestStackStore, name)

            def noting(original: Any = original) -> Any:
                async def call(
                    self: PullRequestStackStore, tracked_item_id: int, *a: Any, **k: Any
                ) -> Any:
                    taken.append(tracked_item_id)
                    return await original(self, tracked_item_id, *a, **k)

                return call

            monkeypatch.setattr(PullRequestStackStore, name, noting())

        await _stack_line(db_sessionmaker, threads, github, _Redraws()).say(
            await _arrival(db_session, "synchronize", delivered, stack=_ref(42, position, 2))
        )

        ids = {"one": (await _row(db_session, 1)).id, "two": (await _row(db_session, 2)).id}
        assert ids["one"] < ids["two"]
        assert taken == [ids[name] for name in order]

    async def test_two_deliveries_of_one_pull_request_never_reconcile_at_once(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """Only its own deliveries place it, so they take its own key as well as the stack's: two
        at once could each say it joined before one write loses. Issue #289."""
        github.stacks[(REPO_FULL, 42)] = _stack(42, (1, "open"), (2, "open"))
        arrival = await _arrival(db_session, "stacked", 1, stack=_ref(42, 1, 2))
        repository = (await _row(db_session, 1)).repository_id
        line = _stack_line(db_sessionmaker, threads, github, _Redraws(), wait_for=0.1)

        async with StackLock(db_sessionmaker).held(repository_id=repository, keys=["p1"]):
            with pytest.raises(StackBusyError):
                await line.say(arrival)
        await line.say(arrival)

        assert len(_saying(threads, 1, "Joined stack #42")) == 1

    async def test_a_delivery_naming_no_stack_looks_again_under_its_own_key(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#1's row read in no stack, then an older delivery of its own placed it in 42 while this
        one waited for its key. Read again under the key, it is found there and told it left, as
        GitHub's list of 42 no longer holds it. Issue #289."""
        arrival = await _arrival(db_session, "edited", 1)
        repository = (await _row(db_session, 1)).repository_id
        github.stacks[(REPO_FULL, 42)] = _stack(42, (2, "open"))
        line = _stack_line(db_sessionmaker, threads, github, _Redraws())
        original = StackLock.held
        waiting = asyncio.Event()

        def noting(self: StackLock, **kwargs: Any) -> Any:
            waiting.set()
            return original(self, **kwargs)

        async with StackLock(db_sessionmaker).held(repository_id=repository, keys=["p1"]):
            monkeypatch.setattr(StackLock, "held", noting)
            saying = asyncio.create_task(line.say(arrival))
            await waiting.wait()
            await _place(db_sessionmaker, 1, Place(42, 1, 2), revision=1, shown=1)
        await saying

        assert (REPO_FULL, 42) in github.stack_calls
        assert len(_saying(threads, 1, "Left stack #42")) == 1
        assert (await _row(db_session, 1)).stack_number is None

    async def test_a_delivery_naming_no_stack_waits_for_its_own_key(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        arrival = await _arrival(db_session, "edited", 1)
        repository = (await _row(db_session, 1)).repository_id
        line = _stack_line(db_sessionmaker, threads, github, _Redraws(), wait_for=0.1)

        async with StackLock(db_sessionmaker).held(repository_id=repository, keys=["p1"]):
            with pytest.raises(StackBusyError):
                await line.say(arrival)
        await line.say(arrival)

        assert not github.stack_calls
        assert not _saying(threads, 1, "stack")

    async def test_a_reconcile_with_no_time_left_waits_for_nothing(
        self, db_sessionmaker: async_sessionmaker[AsyncSession]
    ) -> None:
        lock = StackLock(db_sessionmaker)

        with pytest.raises(StackBusyError):
            async with lock.held(repository_id=1, keys=["n42"], wait=StackWait(0)):
                pass

    async def test_a_row_another_reconcile_wrote_first_gives_the_delivery_back(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Nothing of this one's is written, not even the write that went through before it, and
        the retry says no line twice."""
        await _stacked(client, github)
        github.stacks[(REPO_FULL, 42)] = _stack(42, (2, "open"), (1, "open"))
        original = PullRequestStackStore.remember
        writes: list[int] = []

        async def second_lost(
            self: PullRequestStackStore,
            tracked_item_id: int,
            place: Place,
            expected: int,
            *,
            seen: int | None = None,
        ) -> bool:
            writes.append(tracked_item_id)
            if len(writes) > 1:
                return False
            return await original(self, tracked_item_id, place, expected, seen=seen)

        monkeypatch.setattr(PullRequestStackStore, "remember", second_lost)

        with pytest.raises(StackBusyError):
            await _stack_line(db_sessionmaker, threads, github, _Redraws()).say(
                await _arrival(db_session, "synchronize", 1, stack=_ref(42, 2, 2))
            )

        assert len(writes) == 2
        assert (await _row(db_session, 1)).stack_position == 1
        assert (await _row(db_session, 2)).stack_position == 2

        monkeypatch.setattr(PullRequestStackStore, "remember", original)
        await _stack_line(db_sessionmaker, threads, github, _Redraws()).say(
            await _arrival(db_session, "synchronize", 1, stack=_ref(42, 2, 2))
        )

        assert len(_saying(threads, 1, "Moved in stack #42")) == 1
        assert len(_saying(threads, 2, "Moved in stack #42")) == 1
        assert (await _row(db_session, 2)).stack_position == 1

    async def test_a_stack_held_past_the_wait_is_busy(
        self, db_sessionmaker: async_sessionmaker[AsyncSession]
    ) -> None:
        holder, waiter = StackLock(db_sessionmaker), StackLock(db_sessionmaker, wait_for=0.1)

        async with holder.held(repository_id=1, keys=["n42"]):
            with pytest.raises(StackBusyError):
                async with waiter.held(repository_id=1, keys=["n42"]):
                    pass

    async def test_a_wait_never_runs_into_the_delivery_s_deadline(
        self, db_sessionmaker: async_sessionmaker[AsyncSession]
    ) -> None:
        """Ten seconds of wait left, but the delivery has a moment: Postgres ends the wait then."""
        holder = StackLock(db_sessionmaker)
        loop = asyncio.get_running_loop()
        began = loop.time()

        async with holder.held(repository_id=1, keys=["n42"]):
            with pytest.raises(StackBusyError):
                async with holder.held(
                    repository_id=1, keys=["n42"], wait=StackWait(10.0, until=began + 0.2)
                ):
                    pass

        assert loop.time() - began < 5

    async def test_a_delivery_with_no_time_left_goes_back_before_taking_a_lock(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        github.stacks[(REPO_FULL, 42)] = _stack(42, (1, "open"), (2, "open"))
        arrival = await _arrival(db_session, "stacked", 1, stack=_ref(42, 1, 2))
        spent = replace(arrival, started=asyncio.get_running_loop().time() - 60)

        with pytest.raises(StackBusyError):
            await _stack_line(db_sessionmaker, threads, github, _Redraws()).say(spent)

        assert github.stack_calls == []

    async def test_the_chains_are_waited_for_out_of_the_same_wait(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """A wait of its own would run past the delivery's deadline, where the worker cancels it
        in the middle of a query."""
        loop = asyncio.get_running_loop()
        arrival = await _arrival(db_session, "synchronize", 1)
        repository = (await _row(db_session, 1)).repository_id
        line = _stack_line(db_sessionmaker, threads, github, _Redraws())

        async with StackLock(db_sessionmaker).held(repository_id=repository, keys=["chains"]):
            began = loop.time()
            # The budget is 60 seconds, and every wait is over two before its end.
            with pytest.raises(StackBusyError):
                await line.say(replace(arrival, started=began - 56))

        assert loop.time() - began < 6

    async def test_a_wait_shorter_than_a_millisecond_still_ends(
        self, db_sessionmaker: async_sessionmaker[AsyncSession]
    ) -> None:
        """Rounded down it would be `lock_timeout = 0`, which Postgres reads as no limit."""
        holder = StackLock(db_sessionmaker)

        async with holder.held(repository_id=1, keys=["n42"]):
            with pytest.raises(StackBusyError):
                async with holder.held(repository_id=1, keys=["n42"], wait=StackWait(0.0004)):
                    pass

    async def test_only_time_spent_waiting_comes_out_of_the_wait(
        self, db_sessionmaker: async_sessionmaker[AsyncSession]
    ) -> None:
        """A slow read from GitHub inside one round leaves the next round its wait."""
        wait = StackWait(5.0)

        async with StackLock(db_sessionmaker).held(repository_id=1, keys=["n42"], wait=wait):
            await asyncio.sleep(0.3)

        assert wait.left > 4.8

    async def test_any_other_database_error_is_not_read_as_busy(
        self,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        class _SerializationError(Exception):
            sqlstate = "40001"

        async def failing(*args: Any, **kwargs: Any) -> None:
            raise DBAPIError("SELECT", None, _SerializationError())

        monkeypatch.setattr(stack_lines, "hold_stack", failing)

        with pytest.raises(DBAPIError):
            async with StackLock(db_sessionmaker).held(repository_id=1, keys=["n42"]):
                pass

    async def test_a_chain_longer_than_the_rounds_leaves_the_last_link_to_its_own_stack(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        seven: None,
    ) -> None:
        """Rows out of date in a chain: #n written in stack 6+n and listed in 5+n, but #1 listed
        in 5. The first round locks 5 and 7, each round after adds the next, and the third and
        last locks 5, 7, 8 and 9. #1, the delivered layer, moves to 5. #2 and #3 are missing from
        their own stacks' lists, read under their locks, so they leave the blocks and wait for
        their own deliveries. #4's stack 10 is never locked, so #4 is not written at all."""
        await deliver(client, "pull_request", _event("opened", 4), delivery="o4")
        for number in range(1, 5):
            await _place(db_sessionmaker, number, Place(6 + number, 1, 1))
        github.stacks[(REPO_FULL, 5)] = _stack(5, (1, "open"))
        for number in range(2, 5):
            github.stacks[(REPO_FULL, 5 + number)] = _stack(5 + number, (number, "open"))

        await deliver(
            client, "pull_request", _event("synchronize", 1, stack=_ref(5, 1, 1)), delivery="x1"
        )

        places = []
        for number in range(1, 5):
            row = await _row(db_session, number)
            places.append((row.stack_number, row.stack_listed))
        assert places == [(5, True), (8, False), (9, False), (10, True)]
        assert {(REPO_FULL, n) for n in (5, 7, 8, 9)} <= set(github.stack_calls)
        assert (REPO_FULL, 10) not in github.stack_calls


class TestWhatTheStackLineLeavesAlone:
    async def test_an_item_with_no_row_is_left_alone(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        arrival = await _arrival(db_session, "stacked", 1, stack=_ref(42, 1, 2))

        await _stack_line(db_sessionmaker, threads, github, _Redraws()).say(
            replace(arrival, tracked_item_id=arrival.tracked_item_id + 1000)
        )

        assert not github.stack_calls

    async def test_a_layer_with_no_thread_is_written_down_and_told_nothing(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """Its thread was let go of, with its channel: there is nowhere to say anything."""
        await _place(db_sessionmaker, 1, Place(42, 1, 2), revision=1, shown=1)
        await _place(db_sessionmaker, 2, Place(42, 2, 2), revision=1, shown=1)
        sibling = _thread(threads, 2)
        async with db_sessionmaker() as session, session.begin():
            await session.execute(
                update(TrackedItem)
                .where(TrackedItem.github_object_number == 2)
                .values(discord_thread_id=None)
            )
        github.stacks[(REPO_FULL, 42)] = _stack(42, (2, "open"), (1, "open"))

        await _stack_line(db_sessionmaker, threads, github, _Redraws()).say(
            await _arrival(db_session, "synchronize", 1, stack=_ref(42, 2, 2))
        )

        assert (await _row(db_session, 2)).stack_position == 1
        assert not [content for posted, content in threads.posts if posted == sibling]

    async def test_a_reopened_layer_in_no_stack_yet_is_written_down(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        github.stacks[(REPO_FULL, 42)] = _stack(42, (1, "open"), (2, "open"))

        await _stack_line(db_sessionmaker, threads, github, _Redraws()).say(
            await _arrival(db_session, "reopened", 1, stack=_ref(42, 1, 2))
        )

        assert (await _row(db_session, 1)).stack_number == 42

    async def test_a_fall_back_whose_row_moved_under_it_takes_that_stack_too(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The row read under the locks sits in a stack they do not cover; the second round
        covers it and keeps what the payload says."""
        github.stack_error = GitHubUnavailableError("GitHub is down")
        answers = iter([frozenset({5}), frozenset()])
        monkeypatch.setattr(stack_lines, "_outside", lambda rows, keys: next(answers))

        await _stack_line(db_sessionmaker, threads, github, _Redraws()).say(
            await _arrival(db_session, "stacked", 1, stack=_ref(42, 1, 2))
        )

        assert github.stack_calls.count((REPO_FULL, 5)) == 1
        assert (await _row(db_session, 1)).stack_number == 42
