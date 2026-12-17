from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from shannon.db.models import ItemAssignment, TrackedItem
from shannon.domain.enums import ActorRole
from tests.fakes.threads import FakeThreadGateway
from tests.support import github_payloads as payloads
from tests.support.stack import DeliveryClient, deliver, registered_stack

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def tracked(
    db_engine: AsyncEngine, db_session: AsyncSession, threads: FakeThreadGateway
) -> AsyncIterator[DeliveryClient]:
    """A guild with the pull request already synced once, which is the state updates arrive in."""
    async with registered_stack(db_engine, db_session, threads, issues_channel=None) as client:
        await deliver(client, "pull_request", payloads.pull_request_event("opened"), delivery="d0")
        yield client


async def thread_count(session: AsyncSession) -> int:
    return await session.scalar(select(func.count()).select_from(TrackedItem)) or 0


async def test_an_edit_updates_the_existing_thread(
    tracked: DeliveryClient, threads: FakeThreadGateway
) -> None:
    response = await deliver(
        tracked,
        "pull_request",
        payloads.pull_request_event("edited", title="Now with signature checks"),
        delivery="d1",
    )

    assert response.json()["status"] == "accepted"
    assert len(threads.created) == 1
    metadata = threads.metadata_of(threads.created[0].thread_id)
    assert "**PR Name:** Now with signature checks" in metadata


async def test_a_title_change_renames_the_thread(
    tracked: DeliveryClient, threads: FakeThreadGateway
) -> None:
    await deliver(
        tracked,
        "pull_request",
        payloads.pull_request_event("edited", title="Now with signature checks"),
        delivery="d1",
    )

    assert threads.renames == [(threads.created[0].thread_id, "#7 Now with signature checks")]


async def test_an_unchanged_title_is_still_computed_and_handed_down(
    tracked: DeliveryClient, threads: FakeThreadGateway
) -> None:
    """What this can prove, which is not what it used to claim.

    It asserted `threads.renames == []` and could not go red: the fake appends there only when the
    name CHANGES, which is the same condition the real gateway uses to decide whether to spend a
    rename - so the assertion re-implemented the thing it was testing. Proved by removing that guard
    from `DiscordThreadGateway.update`: this test stayed green and only
    `tests/unit/discord_bot/test_threads.py::test_update_renames_only_when_the_title_changed` went
    red, which is the right place for it, because the decision is the gateway's and this test runs
    against a fake.

    So this asserts the half that IS here: the sync recomputed the name from the edited payload and
    handed it down unchanged. A sync that stopped passing a name, or computed a different one, is
    what this catches now.
    """
    await deliver(tracked, "pull_request", payloads.pull_request_event("edited"), delivery="d1")

    thread_id = threads.created[0].thread_id
    assert threads.names_given == [(thread_id, "#7 Add the webhook endpoint")]
    # And deliberately NOT `renames == []` beside it. That is the assertion this test was built
    # out of, for the reason above: it cannot go red here, so keeping it as a second opinion
    # would put back the thing being removed.


async def test_a_new_label_reaches_the_metadata(
    tracked: DeliveryClient, threads: FakeThreadGateway
) -> None:
    await deliver(
        tracked,
        "pull_request",
        payloads.pull_request_event(
            "labeled", labels=[{"name": "backend"}, {"name": "needs review"}]
        ),
        delivery="d1",
    )

    metadata = threads.metadata_of(threads.created[0].thread_id)
    assert "**Tags:** `backend`, `needs review`" in metadata


async def test_a_removed_label_disappears_from_the_metadata(
    tracked: DeliveryClient, threads: FakeThreadGateway
) -> None:
    await deliver(
        tracked,
        "pull_request",
        payloads.pull_request_event("labeled", labels=[]),
        delivery="d1",
    )

    assert "**Tags:** None" in threads.metadata_of(threads.created[0].thread_id)


async def test_a_reassignment_reaches_the_metadata_and_the_database(
    tracked: DeliveryClient, threads: FakeThreadGateway, db_session: AsyncSession
) -> None:
    # The later timestamp is required now and was not before, which is worth saying rather than
    # leaving as a magic string. Issue #105 gave pull request assignees the notifier issues have
    # always had, so their rows carry a `notified_at`, and `_not_told_since` will not let a
    # payload that is not strictly newer delete a row somebody has already been pinged from.
    # The issue sibling of this test has carried the same stamp for the same reason all along.
    await deliver(
        tracked,
        "pull_request",
        payloads.pull_request_event(
            "assigned",
            assignees=[payloads.user("octocat", 583231)],
            updated_at="2026-08-11T10:30:00Z",
        ),
        delivery="d1",
    )

    assert "**Assignees:** octocat" in threads.metadata_of(threads.created[0].thread_id)

    rows = await db_session.scalars(
        select(ItemAssignment.github_username).where(ItemAssignment.role_type == ActorRole.ASSIGNEE)
    )
    assert sorted(rows.all()) == ["octocat"]


async def test_a_review_request_reaches_the_metadata(
    tracked: DeliveryClient, threads: FakeThreadGateway
) -> None:
    payload = payloads.pull_request_event(
        "review_requested",
        requested_reviewers=[payloads.user("monalisa", 200), payloads.user("hubot", 100)],
    )

    await deliver(tracked, "pull_request", payload, delivery="d1")

    assert "**Assignees:** hubot" in threads.metadata_of(threads.created[0].thread_id)
    assert "**Reviewers:** monalisa, hubot" in threads.metadata_of(threads.created[0].thread_id)


async def test_a_review_request_pings_only_the_new_reviewer(
    tracked: DeliveryClient, threads: FakeThreadGateway
) -> None:
    """Somebody asked after the thread exists needs a line, because the rewritten block is an
    edit and an edit notifies nobody. The reviewer who was there when it opened had the block."""
    payload = payloads.pull_request_event(
        "review_requested",
        requested_reviewers=[payloads.user("monalisa", 200), payloads.user("hubot", 100)],
    )

    await deliver(tracked, "pull_request", payload, delivery="d1")

    assert len(threads.posts) == 1
    assert "hubot" in threads.posts[0][1]
    assert "monalisa" not in threads.posts[0][1]


async def test_no_update_ever_opens_a_second_thread(
    tracked: DeliveryClient, threads: FakeThreadGateway, db_session: AsyncSession
) -> None:
    for index, action in enumerate(("edited", "labeled", "assigned", "review_requested")):
        await deliver(
            tracked, "pull_request", payloads.pull_request_event(action), delivery=f"d{index + 1}"
        )

    assert len(threads.created) == 1
    assert await thread_count(db_session) == 1


async def test_the_metadata_message_is_edited_rather_than_reposted(
    tracked: DeliveryClient, threads: FakeThreadGateway, db_session: AsyncSession
) -> None:
    before = await db_session.scalar(select(TrackedItem.discord_message_id))

    await deliver(
        tracked,
        "pull_request",
        payloads.pull_request_event("edited", title="Edited"),
        delivery="d1",
    )
    db_session.expunge_all()
    after = await db_session.scalar(select(TrackedItem.discord_message_id))

    assert before is not None
    assert after == before


async def test_a_closed_update_reaches_the_existing_thread(
    tracked: DeliveryClient, threads: FakeThreadGateway
) -> None:
    await deliver(
        tracked,
        "pull_request",
        payloads.pull_request_event("closed", state="closed"),
        delivery="d1",
    )

    assert len(threads.created) == 1
    assert "**State:** Closed" in threads.metadata_of(threads.created[0].thread_id)


async def test_a_repeated_update_delivery_is_dropped(
    tracked: DeliveryClient, threads: FakeThreadGateway
) -> None:
    payload = payloads.pull_request_event("edited", title="Edited once")
    first = await deliver(tracked, "pull_request", payload, delivery="d1")
    second = await deliver(tracked, "pull_request", payload, delivery="d1")

    assert first.json()["status"] == "accepted"
    assert second.json()["status"] == "duplicate"
    assert len(threads.created) == 1
