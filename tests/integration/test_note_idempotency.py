"""A note goes into its thread once, however many times its delivery is handled.

The queue is at-least-once on purpose. A delivery whose status could not be written stays
leased, comes back when the lease runs out, and is handled again from the top. Every other
handler survives that: syncing an item upserts its row, swaps the thread pointer from the id it
read, and claims a ping before sending it. Mirroring a note had none of that and simply posted
again, so a dropped connection at the wrong moment put the same comment in the thread twice.
"""

from __future__ import annotations

import logging

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from shannon.db.models import MirroredNote, Repository, TrackedItem, WebhookEvent
from shannon.db.stores.mirrored_notes import MirroredNoteStore
from shannon.discord_bot.errors import (
    DiscordGatewayError,
    DiscordPermissionError,
    SignedOutError,
    ThreadNotFoundError,
)
from shannon.domain.enums import DeliveryStatus
from shannon.domain.models import PullRequestSnapshot
from shannon.github.webhooks.pull_request import parse_pull_request_event
from tests.fakes.github import FakeGitHubClient
from tests.fakes.threads import FakeThreadGateway, post_failing_for
from tests.support import github_payloads as payloads
from tests.support.signing import post
from tests.support.stack import build_http_client, build_stack

pytestmark = pytest.mark.integration

REPO_FULL = f"{payloads.OWNER}/{payloads.REPO}".lower()

# GitHub as it would answer for this pull request. Seeded because an APPROVING review does not
# only post its note: `after_a_review` rounds up whether everybody has approved, which READS the
# pull request - and a fake that has never heard of it answers 404, so the delivery failed on
# every attempt and was parked. The note had already landed, so every assertion here passed
# while the second half of the review route never ran.
_PARSED = parse_pull_request_event("opened", payloads.pull_request_event("opened"))
assert _PARSED is not None, "the pull request payload stopped parsing"
# Annotated, because a narrowing taken at module level is not carried into a function body:
# pyright treats a module global as something anything could reassign.
REVIEWED_PR: PullRequestSnapshot = _PARSED
PR_KEY = (f"{payloads.OWNER}/{payloads.REPO}".lower(), 7)


def a_comment(**overrides):
    return payloads.issue_comment_event("created", on=payloads.pull_request_as_issue(), **overrides)


async def expire_the_lease(container, delivery: str) -> None:
    """Put the delivery back where a dead worker's rows end up: leased, but not for much longer."""
    async with container.sessionmaker() as session, session.begin():
        await session.execute(
            update(WebhookEvent)
            .where(WebhookEvent.github_delivery_id == delivery)
            .values(locked_until=text("now() - interval '1 hour'"))
        )


async def let_the_backoff_elapse(container, delivery: str) -> None:
    """Bring a rescheduled delivery forward. A failed handler backs off; a lost lease does not,
    which is why this and `expire_the_lease` are two different levers."""
    async with container.sessionmaker() as session, session.begin():
        await session.execute(
            update(WebhookEvent)
            .where(WebhookEvent.github_delivery_id == delivery)
            .values(next_attempt_at=None)
        )


def comment_posts(threads: FakeThreadGateway) -> list[str]:
    return [body for _, body in threads.posts if "commented" in body]


async def with_a_thread(client, container) -> None:
    # `drain` rather than one batch: this is setup, so a delivery that quietly failed here would
    # leave every test in the file asserting against a thread that was never opened.
    await post(client, "pull_request", payloads.pull_request_event("opened"), delivery="pr-1")
    await client.drain()


async def test_a_delivery_handled_twice_posts_the_comment_once(
    registered: Repository,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The handler succeeds and the write that records it does not, which is the whole gap."""
    threads = FakeThreadGateway()
    container = build_stack(
        db_engine, threads=threads, github=FakeGitHubClient(pull_requests={PR_KEY: REVIEWED_PR})
    )
    client = build_http_client(container)

    async with client:
        await with_a_thread(client, container)
        await post(client, "issue_comment", a_comment(), delivery="comment-1")

        real_finish, calls = container.queue.finish, {"n": 0}

        async def drops_the_first_write(delivery, status):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("the connection went away before the status landed")
            return await real_finish(delivery, status)

        monkeypatch.setattr(container.queue, "finish", drops_the_first_write)
        with pytest.raises(RuntimeError):
            # run_forever swallows this and carries on; run_once is where it surfaces.
            await container.worker.run_once()

        await expire_the_lease(container, "comment-1")
        await container.worker.run_once()

    assert len(comment_posts(threads)) == 1, "the comment was mirrored more than once"


async def test_a_post_that_fails_is_still_owed_and_arrives_on_the_retry(
    registered: Repository,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Claiming before posting only works if a failed post gives the claim back.

    Without that, the first attempt records the note as posted, the post fails, and every retry
    reads it as already done. The note is then lost with nothing saying so, which is worse than
    the duplicate this claiming exists to prevent.
    """
    threads = FakeThreadGateway()
    container = build_stack(
        db_engine, threads=threads, github=FakeGitHubClient(pull_requests={PR_KEY: REVIEWED_PR})
    )
    client = build_http_client(container)

    async with client:
        # The stand-in goes in after the thread exists, or it breaks the item's own metadata
        # post instead of the note's, which is a different test entirely.
        await with_a_thread(client, container)
        refusals = {"left": 1}
        real_post = threads.post

        async def refuses_once(**kwargs):
            if refusals["left"]:
                refusals["left"] -= 1
                raise DiscordGatewayError("Discord refused to post")
            return await real_post(**kwargs)

        monkeypatch.setattr(threads, "post", refuses_once)
        await post(client, "issue_comment", a_comment(), delivery="comment-1")

        await container.worker.run_once()
        assert comment_posts(threads) == []
        held = await db_session.scalar(select(func.count()).select_from(MirroredNote))
        assert held == 0, "a note that never reached the thread is still recorded as posted"

        async with container.sessionmaker() as session, session.begin():
            await session.execute(
                update(WebhookEvent)
                .where(WebhookEvent.github_delivery_id == "comment-1")
                .values(next_attempt_at=None)
            )
        await container.worker.run_once()

    assert len(comment_posts(threads)) == 1, "the note never arrived after its retry"


async def test_a_thread_that_was_deleted_gives_the_claim_back_too(
    registered: Repository,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """This path lets go of the dead thread and asks to be retried, so it owes the claim back."""
    threads = FakeThreadGateway()
    container = build_stack(
        db_engine, threads=threads, github=FakeGitHubClient(pull_requests={PR_KEY: REVIEWED_PR})
    )
    client = build_http_client(container)

    async with client:
        await with_a_thread(client, container)
        gone = {"still": True}
        real_post = threads.post

        async def thread_is_gone(**kwargs):
            if gone["still"]:
                gone["still"] = False
                raise ThreadNotFoundError("somebody deleted the thread")
            return await real_post(**kwargs)

        monkeypatch.setattr(threads, "post", thread_is_gone)
        await post(client, "issue_comment", a_comment(), delivery="comment-1")
        await container.worker.run_once()

        held = await db_session.scalar(select(func.count()).select_from(MirroredNote))

    assert held == 0, "the note was recorded as posted into a thread that had been deleted"


async def test_a_comment_on_a_deleted_thread_lands_once_the_thread_is_rebuilt(
    registered: Repository,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    pr_event,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The note that discovers the deletion used to be the note that was lost.

    Letting go of the dead pointer is only half of it. Nothing else on this path rebuilds a
    thread, because only a sync has the channel and the metadata and a comment is not an item
    event, so the retry found the pointer still null and raised the same thing until the
    delivery ran out of attempts. Every comment and review left in the meantime went with it,
    unless an unrelated `pull_request` action happened to arrive first.
    """
    threads = FakeThreadGateway()
    github = FakeGitHubClient(pull_requests={(REPO_FULL, 7): pr_event("opened")})
    container = build_stack(db_engine, threads=threads, github=github)
    client = build_http_client(container)

    async with client:
        await with_a_thread(client, container)
        first_thread = threads.created[0].thread_id
        real_post = threads.post

        monkeypatch.setattr(threads, "post", post_failing_for(first_thread, real_post))
        await post(client, "issue_comment", a_comment(), delivery="comment-1")
        await container.worker.run_once()

        assert comment_posts(threads) == [], "it posted into a thread that was not there"
        assert len(threads.created) == 2, "nothing rebuilt the thread the comment could not reach"

        # What the queue does next of its own accord, five seconds later.
        await let_the_backoff_elapse(container, "comment-1")
        await container.worker.run_once()

    assert len(comment_posts(threads)) == 1, "the comment was lost with the thread"


async def test_a_comment_on_a_deleted_issue_thread_is_rebuilt_the_same_way(
    registered: Repository,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    issue_event,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other half of the rebuild. An issue is read back through a different GitHub call and
    a different sync, and a branch nothing exercises is a branch that stops working quietly."""
    threads = FakeThreadGateway()
    github = FakeGitHubClient(issues={(REPO_FULL, 12): issue_event("opened")})
    container = build_stack(db_engine, threads=threads, github=github)
    client = build_http_client(container)

    async with client:
        await post(client, "issues", payloads.issue_event("opened"), delivery="issue-1")
        await container.worker.run_once()
        first_thread = threads.created[0].thread_id
        real_post = threads.post

        monkeypatch.setattr(threads, "post", post_failing_for(first_thread, real_post))
        await post(
            client, "issue_comment", payloads.issue_comment_event("created"), delivery="comment-1"
        )
        await container.worker.run_once()
        assert len(threads.created) == 2, "nothing rebuilt the issue's thread"

        await let_the_backoff_elapse(container, "comment-1")
        await container.worker.run_once()

    assert len(comment_posts(threads)) == 1, "the comment was lost with the thread"


async def test_a_rebuild_cut_off_by_a_reset_token_costs_the_comment_no_attempt(
    registered: Repository,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    pr_event,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue #215. Another process may be signed in and well, and can rebuild the thread."""
    threads = FakeThreadGateway()
    github = FakeGitHubClient(pull_requests={(REPO_FULL, 7): pr_event("opened")})
    container = build_stack(db_engine, threads=threads, github=github)
    client = build_http_client(container)

    async def signed_out(**_: object) -> None:
        raise SignedOutError("Discord no longer accepts this process's token")

    async with client:
        await with_a_thread(client, container)
        first_thread = threads.created[0].thread_id
        monkeypatch.setattr(threads, "post", post_failing_for(first_thread, threads.post))
        monkeypatch.setattr(threads, "create", signed_out)
        await post(client, "issue_comment", a_comment(), delivery="comment-1")

        with pytest.raises(SignedOutError):
            await container.worker.run_once()

    event = await db_session.scalar(
        select(WebhookEvent).where(WebhookEvent.github_delivery_id == "comment-1")
    )
    assert event is not None
    assert (event.status, event.attempts) == (DeliveryStatus.PENDING, 0)


async def test_three_notes_sharing_a_number_are_told_apart(
    registered: Repository, db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """GitHub numbers issue comments, reviews and review comments separately, so all three collide.

    Keyed on the number alone, whichever arrived second would be taken for one already posted
    and silently dropped. Three key spaces rather than two since issue #107, and a review comment
    is the likeliest of the three to share a number with an issue comment: both are counted out
    of the same repository.
    """
    threads = FakeThreadGateway()
    container = build_stack(
        db_engine, threads=threads, github=FakeGitHubClient(pull_requests={PR_KEY: REVIEWED_PR})
    )
    client = build_http_client(container)

    shared = 4242
    async with client:
        await with_a_thread(client, container)
        await post(client, "issue_comment", a_comment(id=shared), delivery="comment-1")
        await post(
            client,
            "pull_request_review",
            payloads.pull_request_review_event("submitted", id=shared),
            delivery="review-1",
        )
        await post(
            client,
            "pull_request_review_comment",
            payloads.pull_request_review_comment_event("created", id=shared),
            delivery="review-comment-1",
        )
        # `drain`, not a bare loop: the loop returns the moment the queue is empty, and a
        # delivery parked for a retry leaves it empty too, so one note failing transiently is
        # read here as one note being dropped as a duplicate - which is the opposite finding.
        await client.drain()

    keys = set((await db_session.scalars(select(MirroredNote.note_key))).all())
    assert keys == {f"comment:{shared}", f"review:{shared}", f"review-comment:{shared}"}
    assert len(threads.posts) >= 3, "one of the three notes was dropped as a duplicate of another"


async def status_of(container, delivery: str) -> DeliveryStatus:
    async with container.sessionmaker() as session:
        return await session.scalar(
            select(WebhookEvent.status).where(WebhookEvent.github_delivery_id == delivery)
        )


class TestBeingOutOfTheServerWhenANoteArrives:
    """An admin removes the bot and puts it back, and a comment lands in the window.

    Discord answers for a thread it can no longer see exactly as it answers for one this bot is
    not allowed to touch, and a permission is permanent, so the delivery was dropped on its
    first attempt. This path has more to lose by that than the item path does: nothing ever
    reads a comment back from GitHub, so a note dropped here is not mirrored on this delivery or
    on any later one. An item is at least rewritten by its next event.
    """

    async def test_the_delivery_is_kept_for_another_go(
        self,
        registered: Repository,
        db_engine: AsyncEngine,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        threads = FakeThreadGateway()
        container = build_stack(
            db_engine, threads=threads, github=FakeGitHubClient(pull_requests={PR_KEY: REVIEWED_PR})
        )
        client = build_http_client(container)

        async with client:
            await with_a_thread(client, container)
            threads.removed_from.add(registered.discord_guild_id)

            async def refuses_while_out(**kwargs):
                raise DiscordPermissionError("Discord will not let the bot post there")

            monkeypatch.setattr(threads, "post", refuses_while_out)
            await post(client, "issue_comment", a_comment(), delivery="comment-1")
            await container.worker.run_once()

            assert await status_of(container, "comment-1") != DeliveryStatus.FAILED, (
                "a five minute absence lost the comment for good"
            )
            held = await db_session.scalar(select(func.count()).select_from(MirroredNote))
            assert held == 0, "a note that never reached the thread is recorded as posted"

    async def test_the_note_arrives_once_the_bot_is_back(
        self, registered: Repository, db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        threads = FakeThreadGateway()
        container = build_stack(
            db_engine, threads=threads, github=FakeGitHubClient(pull_requests={PR_KEY: REVIEWED_PR})
        )
        client = build_http_client(container)

        async with client:
            await with_a_thread(client, container)
            threads.removed_from.add(registered.discord_guild_id)
            real_post = threads.post
            out = {"still": True}

            async def refuses_while_out(**kwargs):
                if out["still"]:
                    raise DiscordPermissionError("Discord will not let the bot post there")
                return await real_post(**kwargs)

            monkeypatch.setattr(threads, "post", refuses_while_out)
            await post(client, "issue_comment", a_comment(), delivery="comment-1")
            await container.worker.run_once()
            assert comment_posts(threads) == []

            out["still"] = False
            threads.removed_from.clear()
            await let_the_backoff_elapse(container, "comment-1")
            await container.worker.run_once()

        assert len(comment_posts(threads)) == 1, "the note never arrived after the bot was back"

    async def test_a_permission_it_was_never_given_still_fails_at_once(
        self, registered: Repository, db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The other side, and the reason the two have to be told apart. Retrying a permission
        nobody has granted is sixteen attempts spent on something waiting does not fix."""
        threads = FakeThreadGateway()
        container = build_stack(
            db_engine, threads=threads, github=FakeGitHubClient(pull_requests={PR_KEY: REVIEWED_PR})
        )
        client = build_http_client(container)

        async with client:
            await with_a_thread(client, container)

            async def never_allowed(**kwargs):
                raise DiscordPermissionError("Discord will not let the bot post there")

            monkeypatch.setattr(threads, "post", never_allowed)
            await post(client, "issue_comment", a_comment(), delivery="comment-1")
            await container.worker.run_once()

            assert await status_of(container, "comment-1") == DeliveryStatus.FAILED


class TestANoteThatLandedButWhoseIdWasNotKept:
    """The post landed, then writing down which message it went out as failed.

    Failing the delivery there skipped shutting the thread again, and the retry could not repair
    it: its claim was spent, so it stopped at "already in its thread" and never shut it either.
    A one-off write failure only. In a real outage the shut's own read of the row fails too.
    """

    async def test_the_thread_is_shut_again_and_the_delivery_finishes(
        self,
        registered: Repository,
        db_engine: AsyncEngine,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        threads = FakeThreadGateway()
        container = build_stack(
            db_engine, threads=threads, github=FakeGitHubClient(pull_requests={PR_KEY: REVIEWED_PR})
        )
        client = build_http_client(container)

        async with client:
            await with_a_thread(client, container)
            # The thread of a merged pull request, which this bot shut.
            await db_session.execute(update(TrackedItem).values(discord_thread_locked=True))
            await db_session.commit()
            thread_id = await db_session.scalar(select(TrackedItem.discord_thread_id))

            async def the_write_fails(*args: object, **kwargs: object) -> None:
                raise RuntimeError("the connection went away")

            monkeypatch.setattr(MirroredNoteStore, "remember_the_message", the_write_fails)
            await post(client, "issue_comment", a_comment(), delivery="comment-1")
            with caplog.at_level(logging.WARNING, logger="shannon.services.notes"):
                await container.worker.run_once()

            assert await status_of(container, "comment-1") == DeliveryStatus.PROCESSED
            assert len(comment_posts(threads)) == 1
            assert threads.shut_calls[-1:] == [(thread_id, True)], "the woken thread stayed open"
            held = await db_session.scalar(select(func.count()).select_from(MirroredNote))
            assert held == 1, "the claim of a note that is in the thread was given back"
            assert "an edit to it cannot be shown" in caplog.text, "the lost id went unsaid"
