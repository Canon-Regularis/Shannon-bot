"""A dismissed review is said in its thread, and can be what finishes the reviewing. Issue #348.

The service on its own, over a pull request that has its thread. What a delivery of it does, and
what it leaves alone, is in `test_a_dismissal_arrives.py`.

Two things are easy to get wrong here. "Approved" may follow a dismissed request for changes and
never a dismissed approval, though both leave the same reviews behind. And GitHub's list can lag
its delivery, so a dismissal that is not listed is one to wait for and not one to guess about.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from shannon.db.models import MirroredNote, TrackedItem
from shannon.discord_bot.formatting import format_dismissal, format_everyone_approved
from shannon.domain.errors import ItemNotReadyError
from shannon.domain.models import (
    Actor,
    Dismissal,
    DismissedReview,
    RepositorySnapshot,
    ReviewSnapshot,
)
from shannon.domain.tracking import TrackedEvent
from shannon.github import mapping
from shannon.github.errors import (
    GitHubAuthError,
    GitHubRateLimitError,
    GitHubRefusedError,
    GitHubUnavailableError,
)
from shannon.services.dismissals import DismissalLine
from shannon.services.reviews import EveryoneApprovedLine
from shannon.services.sync.announcements import ClaimedLine
from shannon.services.sync.shutting import KeepsThreadsShut
from tests.fakes.github import FakeGitHubClient
from tests.fakes.threads import FakeThreadGateway
from tests.support import github_payloads as payloads
from tests.support.db import register_repository, track
from tests.support.stack import build_http_client, build_stack, deliver

pytestmark = pytest.mark.integration

REPO_FULL = f"{payloads.OWNER}/{payloads.REPO}".lower()
KEY = (REPO_FULL, 7)
APPROVED = "### 🏁 Approved"
NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
ALICES = 41
SHORT = "**bob** dismissed **alice**'s review"


def the_repository() -> RepositorySnapshot:
    found = mapping.repository(payloads.repository())
    assert found is not None
    return found


def alices_review(at: datetime | None = NOW) -> DismissedReview:
    """Alice's review, dismissed by Bob."""
    return DismissedReview(
        repository=the_repository(),
        item_number=7,
        review_id=ALICES,
        html_url="https://github.com/x/y/pull/7#pullrequestreview-41",
        author=Actor("alice", 900),
        dismissed_by=Actor("bob", 901),
        dismissed_at=at,
    )


def a_review(review_id: int, state: str, login: str) -> ReviewSnapshot:
    return ReviewSnapshot(
        repository=the_repository(),
        item_number=7,
        review_id=review_id,
        state=state,
        author=Actor(login),
        body="",
        html_url="",
    )


@pytest.fixture
def github() -> FakeGitHubClient:
    """Alice's request for changes was dismissed, and Monalisa's approval is what is left."""
    pull = mapping.pull_request(payloads.pull_request(requested_reviewers=[]), the_repository())
    assert pull is not None
    fake = FakeGitHubClient(pull_requests={KEY: pull})
    fake.reviews[KEY] = [
        a_review(ALICES, "DISMISSED", "alice"),
        a_review(42, "APPROVED", "monalisa"),
    ]
    fake.dismissals[KEY] = [
        Dismissal(40, "approved", "somebody else's"),
        Dismissal(ALICES, "changes_requested", "All addressed"),
    ]
    return fake


@pytest_asyncio.fixture
async def thread_id(
    db_engine: AsyncEngine, db_session: AsyncSession, threads: FakeThreadGateway
) -> AsyncIterator[int]:
    """The thread of a pull request that is tracked."""
    await register_repository(db_session, guild_id=1, channel_id=99)
    async with build_http_client(build_stack(db_engine, threads=threads)) as client:
        await deliver(client, "pull_request", payloads.pull_request_event("opened"), delivery="p0")
    yield threads.created[0].thread_id


@pytest.fixture
def line(
    db_sessionmaker: async_sessionmaker[AsyncSession],
    threads: FakeThreadGateway,
    github: FakeGitHubClient,
) -> DismissalLine:
    return line_over(db_sessionmaker, threads, github)


def line_over(
    db_sessionmaker: async_sessionmaker[AsyncSession],
    threads: FakeThreadGateway,
    github: FakeGitHubClient,
    *,
    read_within: timedelta = timedelta(seconds=5),
) -> DismissalLine:
    shut_again = KeepsThreadsShut(db_sessionmaker, threads)
    return DismissalLine(
        db_sessionmaker,
        ClaimedLine(db_sessionmaker, threads, shut_again),
        github,
        render=format_dismissal,
        approved=EveryoneApprovedLine(
            db_sessionmaker,
            threads,
            github=github,
            render=format_everyone_approved,
            shut_again=shut_again,
        ).after_a_dismissal,
        read_within=read_within,
        now=lambda: NOW,
    )


def said(threads: FakeThreadGateway) -> list[str]:
    """The first line of everything posted, which is where each of these says what it is."""
    return [body.split("\n")[0] for _, body in threads.posts]


async def claimed(db_sessionmaker: async_sessionmaker[AsyncSession]) -> Sequence[str]:
    async with db_sessionmaker() as session:
        return (await session.scalars(select(MirroredNote.note_key))).all()


class TestTheLine:
    async def test_it_says_what_the_review_was_and_why_and_rings_nobody(
        self, line: DismissalLine, thread_id: int, threads: FakeThreadGateway
    ) -> None:
        """The line, straight after the message that opened the thread."""
        assert await line.dismissed(alices_review())

        kind, where, text, notify = threads.allowed[1]
        assert (kind, where) == ("post", thread_id)
        assert text.startswith("**bob** dismissed **alice**'s request for changes")
        assert "All addressed" in text
        assert notify == (), "a name in the reason could ring somebody"

    async def test_it_is_said_once_however_often_it_is_delivered(
        self,
        line: DismissalLine,
        thread_id: int,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        for _ in range(2):
            await line.dismissed(alices_review())

        assert len(threads.posts) == 2, "one line and one round-up"
        assert f"dismissed:{ALICES}" in await claimed(db_sessionmaker)

    async def test_two_reviews_dismissed_are_two_lines(
        self,
        line: DismissalLine,
        thread_id: int,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
    ) -> None:
        github.dismissals[KEY] = [Dismissal(40, "approved"), Dismissal(ALICES, "approved")]
        first = alices_review()
        second = DismissedReview(first.repository, 7, 40, "", first.author, first.dismissed_by)

        await line.dismissed(first)
        await line.dismissed(second)

        assert len(threads.posts) == 2

    async def test_a_pull_request_nobody_here_tracks_costs_no_call(
        self,
        line: DismissalLine,
        db_engine: AsyncEngine,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
    ) -> None:
        assert not await line.dismissed(alices_review())

        assert github.dismissal_calls == []
        assert threads.posts == []

    async def test_a_thread_still_being_opened_is_waited_for(
        self,
        line: DismissalLine,
        thread_id: int,
        db_session: AsyncSession,
        threads: FakeThreadGateway,
    ) -> None:
        item = await db_session.scalar(select(TrackedItem))
        assert item is not None
        item.discord_thread_id = None
        await db_session.commit()

        with pytest.raises(ItemNotReadyError):
            await line.dismissed(alices_review())


class TestWhatFollowsIt:
    async def test_the_last_request_for_changes_dismissed_finishes_the_round(
        self, line: DismissalLine, thread_id: int, threads: FakeThreadGateway
    ) -> None:
        """Underneath the line, because the dismissal is what made it true."""
        await line.dismissed(alices_review())

        assert said(threads) == ["**bob** dismissed **alice**'s request for changes", APPROVED]

    async def test_an_approval_dismissed_finishes_nothing(
        self,
        line: DismissalLine,
        thread_id: int,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
    ) -> None:
        """What is left is all approvals here too. But they were all approvals before it, so
        there is no news in it, and the claim would not stop it: a dismissal moves the round on."""
        github.dismissals[KEY] = [Dismissal(ALICES, "approved")]

        await line.dismissed(alices_review())

        assert said(threads) == ["**bob** dismissed **alice**'s approval"]
        assert github.review_calls == []

    async def test_a_review_github_lists_with_no_verdict_finishes_nothing(
        self,
        line: DismissalLine,
        thread_id: int,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
    ) -> None:
        """It may have been an approval, and a dismissed approval finishes nothing."""
        github.dismissals[KEY] = [Dismissal(ALICES, "")]

        await line.dismissed(alices_review())

        assert said(threads) == [SHORT]
        assert github.review_calls == []

    async def test_somebody_else_still_asking_for_changes_holds_it_up(
        self,
        line: DismissalLine,
        thread_id: int,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
    ) -> None:
        github.reviews[KEY] = [
            a_review(ALICES, "DISMISSED", "alice"),
            a_review(42, "APPROVED", "monalisa"),
            a_review(43, "CHANGES_REQUESTED", "carol"),
        ]

        await line.dismissed(alices_review())

        assert said(threads) == ["**bob** dismissed **alice**'s request for changes"]

    async def test_nobody_left_to_approve_is_not_everybody_approving(
        self,
        line: DismissalLine,
        thread_id: int,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
    ) -> None:
        github.reviews[KEY] = [a_review(ALICES, "DISMISSED", "alice")]

        await line.dismissed(alices_review())

        assert said(threads) == ["**bob** dismissed **alice**'s request for changes"]

    async def test_a_round_up_that_failed_is_said_on_the_next_try(
        self,
        line: DismissalLine,
        thread_id: int,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
    ) -> None:
        """The line is out by then and is not said again."""
        pull = github.pull_requests.pop(KEY)
        with pytest.raises(Exception, match="7"):
            await line.dismissed(alices_review())
        github.pull_requests[KEY] = pull

        await line.dismissed(alices_review())

        assert said(threads) == ["**bob** dismissed **alice**'s request for changes", APPROVED]


class TestTheTwoSwitches:
    async def test_comments_off_leaves_the_round_up(
        self,
        line: DismissalLine,
        thread_id: int,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        await track(db_sessionmaker, thread_id=thread_id, off=(TrackedEvent.COMMENTS,))

        assert await line.dismissed(alices_review())

        assert said(threads) == [APPROVED]
        assert f"dismissed:{ALICES}" not in await claimed(db_sessionmaker)

    async def test_approvals_off_leaves_the_line(
        self,
        line: DismissalLine,
        thread_id: int,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        await track(db_sessionmaker, thread_id=thread_id, off=(TrackedEvent.APPROVALS,))

        assert await line.dismissed(alices_review())

        assert said(threads) == ["**bob** dismissed **alice**'s request for changes"]

    async def test_both_off_asks_github_nothing(
        self,
        line: DismissalLine,
        thread_id: int,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        both = (TrackedEvent.COMMENTS, TrackedEvent.APPROVALS)
        await track(db_sessionmaker, thread_id=thread_id, off=both)

        assert not await line.dismissed(alices_review())

        assert threads.posts == []
        assert github.dismissal_calls == []


YOUNG = NOW - timedelta(minutes=29)
OLD = NOW - timedelta(minutes=30)


class TestWhenGitHubDoesNotSay:
    @pytest.mark.parametrize(
        "error",
        [GitHubUnavailableError("down", status=502), GitHubRateLimitError("slow down")],
        ids=["an outage", "a rate limit"],
    )
    async def test_a_young_one_waits_and_nothing_is_claimed(
        self,
        line: DismissalLine,
        thread_id: int,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        error: Exception,
    ) -> None:
        github.dismissal_error = error

        with pytest.raises(type(error)):
            await line.dismissed(alices_review(YOUNG))

        assert threads.posts == []
        assert f"dismissed:{ALICES}" not in await claimed(db_sessionmaker)

    async def test_a_rate_limit_holds_one_for_its_own_half_hour_at_most(
        self, line: DismissalLine, thread_id: int, github: FakeGitHubClient
    ) -> None:
        github.dismissal_error = GitHubRateLimitError("slow down", retry_after=3000)

        with pytest.raises(GitHubRateLimitError) as raised:
            await line.dismissed(alices_review(YOUNG))

        assert raised.value.wait == 60

    async def test_one_github_has_not_listed_yet_waits_too(
        self,
        line: DismissalLine,
        thread_id: int,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
    ) -> None:
        listed = github.dismissals[KEY]
        github.dismissals[KEY] = [Dismissal(40, "approved", "somebody else's")]
        with pytest.raises(GitHubUnavailableError, match="yet"):
            await line.dismissed(alices_review(YOUNG))
        assert threads.posts == []

        github.dismissals[KEY] = listed
        await line.dismissed(alices_review(YOUNG))

        assert said(threads)[0] == "**bob** dismissed **alice**'s request for changes"

    async def test_a_read_that_takes_too_long_waits_too(
        self,
        thread_id: int,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def never(repository: RepositorySnapshot, number: int) -> Sequence[Dismissal]:
            await asyncio.sleep(30)
            raise AssertionError("the read was not cut short")

        monkeypatch.setattr(github, "list_dismissals", never)
        line = line_over(db_sessionmaker, threads, github, read_within=timedelta(milliseconds=20))

        with pytest.raises(TimeoutError):
            await line.dismissed(alices_review(YOUNG))

        assert threads.posts == []

    @pytest.mark.parametrize("at", [OLD, None], ids=["half an hour", "no time at all"])
    @pytest.mark.parametrize(
        "error",
        [GitHubUnavailableError("down"), GitHubRateLimitError("slow down"), TimeoutError(), None],
        ids=["an outage", "a rate limit", "too slow", "not listed"],
    )
    async def test_an_old_one_goes_out_without_the_answer(
        self,
        line: DismissalLine,
        thread_id: int,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        error: Exception | None,
        at: datetime | None,
    ) -> None:
        github.dismissal_error = error
        github.dismissals[KEY] = []

        assert await line.dismissed(alices_review(at))

        assert said(threads) == [SHORT], "nobody knows it was a request for changes"

    @pytest.mark.parametrize(
        "error", [GitHubAuthError("no"), GitHubRefusedError("no")], ids=["not allowed", "refused"]
    )
    async def test_a_refusal_is_not_waited_out(
        self,
        line: DismissalLine,
        thread_id: int,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        error: Exception,
    ) -> None:
        github.dismissal_error = error

        assert await line.dismissed(alices_review(NOW))

        assert said(threads) == [SHORT]
        assert github.review_calls == []

    async def test_a_pull_request_github_no_longer_has_is_not_waited_out(
        self,
        line: DismissalLine,
        thread_id: int,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
    ) -> None:
        github.dismissals[KEY] = None

        assert await line.dismissed(alices_review(NOW))

        assert said(threads) == [SHORT]
