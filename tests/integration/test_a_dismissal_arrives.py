"""A dismissed review from the webhook to the thread, and what it leaves alone. Issue #348.

Through the whole stack, because the two things most worth holding are about the wiring: that the
endpoint takes the action at all, and that the mirror and the ledger of review requests, which
share its event, never see it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from shannon.db.models import ItemAssignment
from shannon.domain.enums import ActorRole
from shannon.domain.models import Actor, Dismissal, ReviewSnapshot
from shannon.github import mapping
from shannon.github.errors import GitHubUnavailableError
from tests.fakes.github import FakeGitHubClient
from tests.fakes.threads import FakeThreadGateway
from tests.support import github_payloads as payloads
from tests.support.stack import DeliveryClient, deliver, registered_stack

pytestmark = pytest.mark.integration

KEY = (f"{payloads.OWNER}/{payloads.REPO}".lower(), 7)
APPROVED = "### 🏁 Approved"
DISMISSED = "**octocat** dismissed **monalisa**'s request for changes"


def a_dismissal(**pull: Any) -> dict[str, Any]:
    """Monalisa's review, dismissed by octocat, as the webhook sends it."""
    payload = payloads.pull_request_review_event("dismissed", state="dismissed")
    payload["sender"] = payloads.user("octocat", 583231)
    payload["pull_request"].update(pull)
    return payload


@pytest.fixture
def github() -> FakeGitHubClient:
    repository = mapping.repository(payloads.repository())
    assert repository is not None
    pull = mapping.pull_request(payloads.pull_request(requested_reviewers=[]), repository)
    assert pull is not None
    fake = FakeGitHubClient(pull_requests={KEY: pull})
    fake.dismissals[KEY] = [Dismissal(payloads.REVIEW_ID, "changes_requested", "Addressed")]
    fake.reviews[KEY] = [
        ReviewSnapshot(
            repository=repository,
            item_number=7,
            review_id=payloads.REVIEW_ID + 1,
            state="APPROVED",
            author=Actor("alice"),
            body="",
            html_url="",
        )
    ]
    return fake


@pytest_asyncio.fixture
async def client(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    threads: FakeThreadGateway,
    github: FakeGitHubClient,
) -> AsyncIterator[DeliveryClient]:
    """A pull request that has its thread, and is still waiting on monalisa's review."""
    async with registered_stack(db_engine, db_session, threads, github=github) as stack:
        await deliver(stack, "pull_request", payloads.pull_request_event("opened"), delivery="p0")
        yield stack


def said(threads: FakeThreadGateway) -> list[str]:
    return [body.split("\n")[0] for _, body in threads.posts]


async def test_it_is_said_with_the_round_it_finished_under_it(
    client: DeliveryClient, threads: FakeThreadGateway
) -> None:
    response = await deliver(client, "pull_request_review", a_dismissal(), delivery="d1")

    assert response.json()["status"] == "accepted"
    assert await client.outcome_of("d1") == "processed"
    assert said(threads) == [DISMISSED, APPROVED]
    assert "Addressed" in threads.posts[0][1]


async def test_github_sending_it_again_says_nothing_more(
    client: DeliveryClient, threads: FakeThreadGateway
) -> None:
    await deliver(client, "pull_request_review", a_dismissal(), delivery="d1")
    await deliver(client, "pull_request_review", a_dismissal(), delivery="d2")

    assert await client.outcome_of("d2") == "processed"
    assert said(threads) == [DISMISSED, APPROVED]


async def test_the_message_the_review_went_out_as_is_left_alone(
    client: DeliveryClient, threads: FakeThreadGateway
) -> None:
    """The thread is a conversation, and people answered the review where it stands."""
    await deliver(
        client,
        "pull_request_review",
        payloads.pull_request_review_event(state="changes_requested"),
        delivery="v1",
    )

    await deliver(client, "pull_request_review", a_dismissal(), delivery="d1")

    assert threads.revisions == []
    assert said(threads)[1:] == [DISMISSED, APPROVED]


async def test_it_does_not_answer_a_review_request(
    client: DeliveryClient, db_session: AsyncSession
) -> None:
    """Monalisa is asked for a review, and an old one of theirs is dismissed. They still owe the
    review, so the request stays open."""
    await deliver(client, "pull_request_review", a_dismissal(), delivery="d1")

    request = await db_session.scalar(
        select(ItemAssignment).where(
            ItemAssignment.role_type == ActorRole.REVIEWER,
            ItemAssignment.github_username == "monalisa",
        )
    )
    assert request is not None
    assert request.fulfilled_at is None


async def test_the_thread_of_a_closed_pull_request_is_shut_again(
    client: DeliveryClient, threads: FakeThreadGateway, github: FakeGitHubClient
) -> None:
    """Posting opens an archived thread, whoever posts and whyever. The reviewing of a closed
    pull request is over, so the line is all there is."""
    github.pull_requests[KEY] = replace(github.pull_requests[KEY], state="closed")
    thread_id = threads.created[0].thread_id
    await deliver(
        client,
        "pull_request",
        payloads.pull_request_event("closed", state="closed", updated_at="2026-08-12T00:00:00Z"),
        delivery="p1",
    )
    before = len(threads.shut_calls)

    await deliver(client, "pull_request_review", a_dismissal(), delivery="d1")

    assert said(threads)[-1] == DISMISSED
    assert threads.shut_calls[before:] == [(thread_id, True)]


async def test_a_young_one_is_tried_again_and_an_old_one_is_not(
    client: DeliveryClient, threads: FakeThreadGateway, github: FakeGitHubClient
) -> None:
    """The age is the pull request's last change, off the delivery itself: the review was
    submitted in August either way."""
    github.dismissal_error = GitHubUnavailableError("down", status=502)
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    await deliver(
        client,
        "pull_request_review",
        a_dismissal(updated_at=now),
        delivery="young",
        expect_retries=True,
    )
    assert said(threads) == []
    assert await client.outcome_of("young") == "pending"

    await deliver(client, "pull_request_review", a_dismissal(), delivery="old", expect_retries=True)
    assert said(threads) == ["**octocat** dismissed **monalisa**'s review"]
