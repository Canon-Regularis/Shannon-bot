from __future__ import annotations

import asyncio
import logging

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shannon.db.models import ItemAssignment, Repository
from shannon.db.stores.assignments import ItemAssignmentStore
from shannon.db.stores.user_links import UserLinkStore
from shannon.discord_bot.errors import DiscordGatewayError
from shannon.discord_bot.formatting import format_reviewer_ping
from shannon.domain.enums import ActorRole
from shannon.github.webhooks.pull_request import parse_pull_request_event
from shannon.github.webhooks.reviews import parse_review_event
from shannon.services.reviews import ReviewRequestLedger
from shannon.services.sync.items import ItemSyncService, SyncOutcome, build_item_sync
from shannon.services.sync.notifications import ActorNotifier
from shannon.services.sync.policies import PullRequestPolicy
from tests.fakes.threads import FakeThreadGateway
from tests.support import github_payloads as payloads

pytestmark = pytest.mark.integration

# Earlier than every payload below, so opening the thread is never the newest thing that happened
# to the pull request.
BEFORE = "2026-08-10T11:00:00Z"


async def opened_with_nobody_asked(service: ItemSyncService, pr_event) -> None:
    """The thread already open, and no review requested on it yet.

    The block that opens a thread is a real message, so it reaches every reviewer it names and is
    the ask for them. A test about the LINE has to start from here, or there is no line to look
    at and it passes on the block instead.
    """
    await service.sync(pr_event("opened", requested_reviewers=[], updated_at=BEFORE))


async def test_the_block_that_opens_a_thread_is_the_ask(
    registered: Repository,
    notifying_sync_service: ItemSyncService,
    threads: FakeThreadGateway,
    pr_event,
) -> None:
    """It is sent rather than edited, and it names her, so she has been reached. A line beside it
    asked the same person twice for one event, which is issue #81."""
    result = await notifying_sync_service.sync(pr_event("opened"))

    assert result is not None
    assert result.notified == ()
    assert threads.posts == []
    assert result.thread_id is not None
    assert "monalisa" in threads.metadata_of(result.thread_id)


async def test_a_requested_reviewer_is_pinged_once(
    registered: Repository,
    notifying_sync_service: ItemSyncService,
    threads: FakeThreadGateway,
    pr_event,
) -> None:
    """Every block after the first is an edit, and an edit notifies nobody, so somebody asked
    once the thread exists is reached by the line and by nothing else."""
    await opened_with_nobody_asked(notifying_sync_service, pr_event)

    result = await notifying_sync_service.sync(pr_event("review_requested"))

    assert result is not None
    assert result.notified == ("monalisa",)
    assert len(threads.posts) == 1
    assert "monalisa" in threads.posts[0][1]


async def test_a_second_webhook_does_not_ping_again(
    registered: Repository,
    notifying_sync_service: ItemSyncService,
    threads: FakeThreadGateway,
    pr_event,
) -> None:
    await opened_with_nobody_asked(notifying_sync_service, pr_event)
    await notifying_sync_service.sync(pr_event("review_requested"))

    result = await notifying_sync_service.sync(pr_event("edited", title="Renamed"))

    assert result is not None
    assert result.notified == ()
    assert len(threads.posts) == 1


async def test_a_newly_added_reviewer_is_pinged_but_the_first_is_not(
    registered: Repository,
    notifying_sync_service: ItemSyncService,
    threads: FakeThreadGateway,
    pr_event,
) -> None:
    await notifying_sync_service.sync(pr_event("opened"))

    result = await notifying_sync_service.sync(
        pr_event(
            "review_requested",
            requested_reviewers=[payloads.user("monalisa", 200), payloads.user("hubot", 100)],
        )
    )

    assert result is not None
    assert result.notified == ("hubot",)
    assert len(threads.posts) == 1, "the first was reached by the block, not by a line"
    assert "hubot" in threads.posts[0][1]
    assert "monalisa" not in threads.posts[0][1]


async def test_a_linked_reviewer_is_pinged_by_mention(
    registered: Repository,
    notifying_sync_service: ItemSyncService,
    threads: FakeThreadGateway,
    db_session: AsyncSession,
    pr_event,
) -> None:
    await UserLinkStore(db_session).link(
        guild_id=1, github_username="MonaLisa", github_user_id=200, discord_user_id=555
    )
    await db_session.commit()
    await opened_with_nobody_asked(notifying_sync_service, pr_event)

    await notifying_sync_service.sync(pr_event("review_requested"))

    assert "<@555>" in threads.posts[0][1]


async def test_an_unlinked_reviewer_is_named_in_plain_text(
    registered: Repository,
    notifying_sync_service: ItemSyncService,
    threads: FakeThreadGateway,
    pr_event,
) -> None:
    await opened_with_nobody_asked(notifying_sync_service, pr_event)

    await notifying_sync_service.sync(pr_event("review_requested"))

    assert "monalisa" in threads.posts[0][1]
    assert "<@" not in threads.posts[0][1]


async def test_a_linked_reviewer_appears_as_a_mention_in_the_metadata(
    registered: Repository,
    notifying_sync_service: ItemSyncService,
    threads: FakeThreadGateway,
    db_session: AsyncSession,
    pr_event,
) -> None:
    await UserLinkStore(db_session).link(
        guild_id=1, github_username="monalisa", github_user_id=200, discord_user_id=555
    )
    await db_session.commit()

    result = await notifying_sync_service.sync(pr_event("opened"))

    assert result is not None
    assert result.thread_id is not None
    assert "**Reviewers:** <@555>" in threads.metadata_of(result.thread_id)


async def test_notification_stamps_the_assignment_row(
    registered: Repository,
    notifying_sync_service: ItemSyncService,
    db_session: AsyncSession,
    pr_event,
) -> None:
    await UserLinkStore(db_session).link(
        guild_id=1, github_username="monalisa", github_user_id=200, discord_user_id=555
    )
    await db_session.commit()

    await notifying_sync_service.sync(pr_event("opened"))

    row = await db_session.scalar(
        select(ItemAssignment).where(ItemAssignment.role_type == ActorRole.REVIEWER)
    )
    assert row is not None
    assert row.notified_at is not None


async def test_the_claim_is_spent_by_a_block_that_reached_them(
    registered: Repository,
    notifying_sync_service: ItemSyncService,
    threads: FakeThreadGateway,
    pr_event,
) -> None:
    """The crux of issue #81, and why the notifier still runs on a delivery it says nothing on.

    `notified_at` is stamped inside the claim. Skip the notifier rather than claiming and
    throwing the claim away, and the row is left owed, and the `labeled` delivery GitHub sends
    in the same second claims it and posts the very line the block made unnecessary. The bug
    moves one delivery later and every test that sends `opened` on its own still passes.
    """
    await notifying_sync_service.sync(pr_event("opened"))
    assert threads.posts == [], "the block was not the only thing said"

    result = await notifying_sync_service.sync(pr_event("labeled"))

    assert result.notified == ()
    assert threads.posts == [], "the ping moved one delivery later instead of going away"


async def test_a_removed_and_re_requested_reviewer_is_pinged_again(
    registered: Repository,
    notifying_sync_service: ItemSyncService,
    threads: FakeThreadGateway,
    pr_event,
) -> None:
    await opened_with_nobody_asked(notifying_sync_service, pr_event)
    await notifying_sync_service.sync(pr_event("review_requested"))
    # Three separate things somebody did, and GitHub moves the pull request's timestamp on each
    # of them. Sharing one stamp is a shape it does not send.
    await notifying_sync_service.sync(
        pr_event("edited", requested_reviewers=[], updated_at="2026-08-11T10:30:00Z")
    )

    result = await notifying_sync_service.sync(
        pr_event(
            "review_requested",
            requested_reviewers=[payloads.user("monalisa", 200)],
            updated_at="2026-08-11T11:30:00Z",
        )
    )

    assert result is not None
    assert result.notified == ("monalisa",)
    assert len(threads.posts) == 2


async def test_a_rebuilt_thread_says_what_is_still_owed(
    registered: Repository,
    sync_service: ItemSyncService,
    notifying_sync_service: ItemSyncService,
    threads: FakeThreadGateway,
    db_session: AsyncSession,
    pr_event,
) -> None:
    """Somebody deleted the thread, and the replacement's block names people in plain text.

    So it reaches nobody, and a ping still owed has to come out as a line. Synced without the
    notifier first, which is what leaves one owed; a refused post does the same thing.
    """
    await UserLinkStore(db_session).link(
        guild_id=1, github_username="monalisa", github_user_id=200, discord_user_id=555
    )
    await db_session.commit()
    result = await sync_service.sync(pr_event("opened"))
    assert result.thread_id is not None
    await threads.delete(thread_id=result.thread_id)

    again = await notifying_sync_service.sync(pr_event("edited", title="Renamed"))

    assert again.created is True, "nothing was rebuilt, so this proves nothing"
    assert again.thread_id is not None
    assert "<@555>" not in threads.metadata_of(again.thread_id), "the replacement block pinged"
    assert again.notified == ("monalisa",), "the ping owed was thrown away with the old thread"


async def test_a_pull_request_with_no_reviewers_pings_nobody(
    registered: Repository,
    notifying_sync_service: ItemSyncService,
    threads: FakeThreadGateway,
    pr_event,
) -> None:
    result = await notifying_sync_service.sync(pr_event("opened", requested_reviewers=[]))

    assert result is not None
    assert result.notified == ()
    assert threads.posts == []


class TestNobodyIsPingedTwice:
    """Two syncs of one item overlap whenever /pr is run while an event for it is in flight."""

    async def test_two_concurrent_syncs_post_one_ping(
        self,
        registered: Repository,
        notifying_sync_service: ItemSyncService,
        threads: FakeThreadGateway,
        pr_event,
    ) -> None:
        await opened_with_nobody_asked(notifying_sync_service, pr_event)

        results = await asyncio.gather(
            notifying_sync_service.sync(pr_event("review_requested")),
            notifying_sync_service.sync(pr_event("review_requested")),
        )

        pinged = [logins for result in results for logins in result.notified]
        assert pinged == ["monalisa"]
        assert sum("Review requested" in content for _, content in threads.posts) == 1

    async def test_a_delivery_retried_after_the_ping_does_not_ping_again(
        self,
        registered: Repository,
        notifying_sync_service: ItemSyncService,
        threads: FakeThreadGateway,
        pr_event,
    ) -> None:
        """The worker retries from the top, and the ping already went out."""
        await opened_with_nobody_asked(notifying_sync_service, pr_event)
        await notifying_sync_service.sync(pr_event("review_requested"))

        again = await notifying_sync_service.sync(pr_event("review_requested"))

        assert again.notified == ()
        assert sum("Review requested" in content for _, content in threads.posts) == 1

    async def test_a_ping_that_never_went_out_is_still_owed(
        self,
        registered: Repository,
        db_sessionmaker,
        db_session: AsyncSession,
        pr_event,
    ) -> None:
        """Claiming before posting must not swallow a ping when the post fails."""
        threads = _RefusingToPost()
        service = build_item_sync(
            db_sessionmaker,
            threads,
            PullRequestPolicy(),
            ActorNotifier(
                db_sessionmaker, threads, role=ActorRole.REVIEWER, render=format_reviewer_ping
            ),
        )
        # The gateway refuses lines, not thread creation, so the block still lands and the ask
        # that follows it is the one thing that can be refused.
        await opened_with_nobody_asked(service, pr_event)

        with pytest.raises(DiscordGatewayError):
            await service.sync(pr_event("review_requested"))

        db_session.expire_all()
        row = await db_session.scalar(
            select(ItemAssignment).where(ItemAssignment.role_type == ActorRole.REVIEWER)
        )
        assert row is not None and row.notified_at is None

    async def test_the_owed_ping_goes_out_on_the_retry(
        self,
        registered: Repository,
        db_sessionmaker,
        pr_event,
    ) -> None:
        threads = _RefusingToPost()
        service = build_item_sync(
            db_sessionmaker,
            threads,
            PullRequestPolicy(),
            ActorNotifier(
                db_sessionmaker, threads, role=ActorRole.REVIEWER, render=format_reviewer_ping
            ),
        )
        await opened_with_nobody_asked(service, pr_event)
        with pytest.raises(DiscordGatewayError):
            await service.sync(pr_event("review_requested"))

        threads.refusing = False
        result = await service.sync(pr_event("review_requested"))

        assert result.notified == ("monalisa",)

    async def test_a_ping_whose_claim_cannot_be_given_back_is_said_loudly(
        self,
        registered: Repository,
        db_sessionmaker,
        caplog: pytest.LogCaptureFixture,
        pr_event,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Both halves failing at once leaves them stamped as told, and no retry rings them.

        Rare and unrecoverable, so the one thing owed is a line saying which rows to clear, and
        why the hand-back failed.
        """
        threads = _RefusingToPost()
        notifier = ActorNotifier(
            db_sessionmaker, threads, role=ActorRole.REVIEWER, render=format_reviewer_ping
        )

        async def the_database_went_away(*args: object, **kwargs: object) -> None:
            raise RuntimeError("could not check out a connection")

        monkeypatch.setattr(notifier, "_release", the_database_went_away)
        service = build_item_sync(db_sessionmaker, threads, PullRequestPolicy(), notifier)
        await opened_with_nobody_asked(service, pr_event)

        with caplog.at_level(logging.ERROR), pytest.raises(DiscordGatewayError):
            await service.sync(pr_event("review_requested"))

        said = [
            r for r in caplog.records if r.levelno == logging.ERROR and "notified_at" in r.message
        ]
        assert said, f"the ping was lost in silence: {caplog.text}"
        assert "monalisa" in said[0].message, "it did not say who was never told"
        assert said[0].exc_info, "it named the rows but not why they could not be given back"
        assert "could not check out a connection" in caplog.text


class _RefusingToPost(FakeThreadGateway):
    """A gateway that will open a thread but not post into it."""

    def __init__(self) -> None:
        super().__init__()
        self.refusing = True

    async def post(self, **kwargs) -> int:
        if self.refusing:
            raise DiscordGatewayError("Discord refused to post to the thread")
        return await super().post(**kwargs)


class TestTwoDeliveriesGitHubStampedWithTheSameSecond:
    """A pull request opened with a reviewer already in the box is two events milliseconds apart.

    `pull_request.updated_at` has one-second resolution, so both carry the same value, and the
    staleness guard reads equal as current on purpose: several real changes share a second and all
    of them happened. So neither delivery is turned away and whichever runs last is believed in
    full, including its list of who is on the item.

    The worker runs them newest first often enough to matter. One transient Discord error on the
    first is all it takes: the retry goes behind the delivery after it, because the lease skips a
    row whose next attempt is in the future. The two POSTs arriving out of order does it too.

    Then the payload from before the request deletes the row the request made. The reviewers line
    reverting is a mistake the next delivery puts right. `notified_at` going with the row is not:
    the next ordinary event on the item puts her back with nothing saying she has been told, and
    asks her again for a review nobody asked for twice. On the merge it asks her to review a pull
    request that has already been merged.
    """

    async def test_the_older_one_does_not_take_the_ping_back(
        self,
        registered: Repository,
        notifying_sync_service: ItemSyncService,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        pr_event,
    ) -> None:
        await opened_with_nobody_asked(notifying_sync_service, pr_event)
        await notifying_sync_service.sync(
            pr_event("review_requested", requested_reviewers=[payloads.user("monalisa", 200)])
        )
        told = len(threads.posts)
        assert told == 1, "she was never asked, so this proves nothing"

        # The `opened` payload, from before she was asked, carrying the same second.
        await notifying_sync_service.sync(pr_event("opened", requested_reviewers=[]))

        db_session.expire_all()
        row = await db_session.scalar(
            select(ItemAssignment).where(ItemAssignment.role_type == ActorRole.REVIEWER)
        )
        assert row is not None, "the older payload deleted the request that had just been made"
        assert row.notified_at is not None, "it kept the row and threw away the record of telling"

        # The next ordinary thing to happen to the pull request, which is where the second ping
        # would land.
        await notifying_sync_service.sync(pr_event("labeled", updated_at="2026-08-11T10:30:00Z"))

        assert len(threads.posts) == told, "it asked her again for a review nobody asked for twice"


class TestTwoDeliveriesPlacedByTheOrderTheyArrived:
    """What separates two deliveries GitHub stamped with the same second.

    The timestamps cannot: GitHub stamps to the second and an item opened with a reviewer already
    on it is two events milliseconds apart, so equal is the ordinary case. Nothing in a payload
    says which came first either. The deliveries themselves are numbered, though: the queue gives
    each one a number as it is written down, which is the order it reached this bot.

    That order only matters because things reorder. The worker leases by that same number, so
    deliveries are handled in arrival order until one fails: a delivery that backs off is skipped
    until its next attempt and the one behind it goes first. Then the older payload is the last to
    be believed, and with equal timestamps nothing turned it away.
    """

    async def test_the_older_one_is_turned_away_when_it_lands_last(
        self,
        registered: Repository,
        notifying_sync_service: ItemSyncService,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        pr_event,
    ) -> None:
        # The request arrived second and is handled first, which one transient failure does.
        await notifying_sync_service.sync(
            pr_event("review_requested", requested_reviewers=[payloads.user("monalisa", 200)]),
            arrived=2,
        )
        told = len(threads.posts)

        # The `opened` payload, from before she was asked, carrying the same second.
        result = await notifying_sync_service.sync(
            pr_event("opened", requested_reviewers=[]), arrived=1
        )

        assert result.outcome is SyncOutcome.STALE, "the older delivery was believed"
        db_session.expire_all()
        row = await db_session.scalar(
            select(ItemAssignment).where(ItemAssignment.role_type == ActorRole.REVIEWER)
        )
        assert row is not None, "the older delivery deleted the request the newer one made"
        assert len(threads.posts) == told

    async def test_a_sync_with_no_number_is_not_placed_behind_a_row_that_has_one(
        self,
        registered: Repository,
        notifying_sync_service: ItemSyncService,
        pr_event,
    ) -> None:
        """`/pr`, `/issue` and every board poll arrive with no number to offer, against a row a
        delivery has already numbered. That is the ordinary case rather than a corner of one, and
        there is nothing in it to compare: not knowing when this one arrived is not evidence that
        it arrived first. Treating a missing number as though it were zero puts every command
        behind every delivery, and the item silently stops being rebuilt or re-rendered.
        """
        await notifying_sync_service.sync(
            pr_event("review_requested", requested_reviewers=[payloads.user("monalisa", 200)]),
            arrived=7,
        )

        result = await notifying_sync_service.sync(pr_event("opened", requested_reviewers=[]))

        assert result.outcome is SyncOutcome.SYNCED, "a sync with no number was judged as older"

    async def test_a_numbered_delivery_is_not_placed_against_a_row_that_has_none(
        self,
        registered: Repository,
        notifying_sync_service: ItemSyncService,
        pr_event,
    ) -> None:
        """The other way round: a row written before the numbers were kept, or last written by a
        command, has none to be compared against."""
        await notifying_sync_service.sync(
            pr_event("review_requested", requested_reviewers=[payloads.user("monalisa", 200)])
        )

        result = await notifying_sync_service.sync(
            pr_event("opened", requested_reviewers=[]), arrived=1
        )

        assert result.outcome is SyncOutcome.SYNCED, "it invented an order it could not know"

    async def test_the_newer_one_still_goes_through_when_it_lands_last(
        self,
        registered: Repository,
        notifying_sync_service: ItemSyncService,
        pr_event,
    ) -> None:
        """The ordinary order, which must not be turned away by the same comparison."""
        await notifying_sync_service.sync(pr_event("opened", requested_reviewers=[]), arrived=1)

        result = await notifying_sync_service.sync(
            pr_event("review_requested", requested_reviewers=[payloads.user("monalisa", 200)]),
            arrived=2,
        )

        assert result.outcome is SyncOutcome.SYNCED


class TestAReviewSubmittedUnderANewName:
    """The review closes the request by matching a login, and the reviewer may have changed it.

    The row records the name they had when GitHub asked them. The review payload carries the name
    they have now, and nothing between the two updates the row: a rename reaches this bot only on
    the next `pull_request` event, and a review does not send one. So the login on the row and the
    login on the review disagree for as long as that takes, which is usually until somebody
    touches the pull request again.

    The account id is on both and says they are the same person. Every other place that matches a
    stored person was moved onto it; this one closes the review request and was left behind.
    """

    async def test_the_request_is_closed_anyway(
        self,
        registered: Repository,
        db_sessionmaker,
        sync_service: ItemSyncService,
        db_session: AsyncSession,
        pr_event,
    ) -> None:
        await sync_service.sync(pr_event("opened"))

        # Same account, the name GitHub uses now.
        renamed = payloads.pull_request_review_event()
        renamed["review"]["user"] = payloads.user("mona-lisa", 200)
        review = parse_review_event("submitted", renamed)
        assert review is not None
        await ReviewRequestLedger(db_sessionmaker).fulfilled(review)

        db_session.expire_all()
        row = await db_session.scalar(
            select(ItemAssignment).where(ItemAssignment.role_type == ActorRole.REVIEWER)
        )
        assert row is not None
        assert row.fulfilled_at is not None, "the review they gave closed nothing"

    async def test_so_they_are_not_asked_for_it_again(
        self,
        registered: Repository,
        db_sessionmaker,
        sync_service: ItemSyncService,
        notifying_sync_service: ItemSyncService,
        threads: FakeThreadGateway,
        pr_event,
    ) -> None:
        """What the stamp is for. Synced without the notifier first, so the ping is still owed
        when the review lands, which is what happens when the ping was handed back after Discord
        refused it. A request the review has answered is not owed one.
        """
        await sync_service.sync(pr_event("opened"))

        renamed = payloads.pull_request_review_event()
        renamed["review"]["user"] = payloads.user("mona-lisa", 200)
        review = parse_review_event("submitted", renamed)
        assert review is not None
        await ReviewRequestLedger(db_sessionmaker).fulfilled(review)

        await notifying_sync_service.sync(pr_event("labeled"))

        assert [content for _, content in threads.posts] == [], (
            "it asked them to review what they had already reviewed"
        )


class TestReRequestingAReviewAfterOneWasGiven:
    """The single moment the reviewer ping exists for, and it used to say nothing at all.

    GitHub drops a reviewer from `requested_reviewers` the moment they submit, and sends no
    `pull_request` event saying so.

    Since issue #67 the author's push does arrive, as `synchronize`, and reconciling the list
    against it deletes the row, so on a sequence where somebody pushes between the review and the
    re-request the ping would come back anyway. What this class pins is the sequence where nobody
    does: a reviewer approving with a note, and the author asking again after replying to it. The
    reviewer GitHub names at the top of the `review_requested` event is what closes that one, and
    it is what makes the ping work whether or not a push happened to intervene.
    """

    async def test_the_reviewer_is_pinged_again(
        self,
        registered: Repository,
        db_sessionmaker,
        notifying_sync_service: ItemSyncService,
        threads: FakeThreadGateway,
        pr_event,
    ) -> None:
        await opened_with_nobody_asked(notifying_sync_service, pr_event)
        await notifying_sync_service.sync(pr_event("review_requested"))
        review = parse_review_event("submitted", payloads.pull_request_review_event())
        assert review is not None
        await ReviewRequestLedger(db_sessionmaker).fulfilled(review)

        # Later than the review, because that is the only thing a request made after one can be.
        # A closed request is reopened by a payload newer than the review that closed it, which
        # is what separates somebody clicking re-request from a delivery still retrying from
        # before it. That rests on GitHub advancing `pull_request.updated_at` when a review is
        # requested, which it does because requesting one changes the pull request. If that ever
        # turns out to be wrong, this is the test that says so, and the fix is to find another
        # way to tell the two apart rather than to widen the comparison.
        result = await notifying_sync_service.sync(
            pr_event("review_requested", updated_at="2026-08-12T09:00:00Z")
        )

        assert result.notified == ("monalisa",)
        assert sum("Review requested" in content for _, content in threads.posts) == 2

    async def test_the_request_is_closed_when_the_review_lands(
        self,
        registered: Repository,
        db_sessionmaker,
        db_session: AsyncSession,
        notifying_sync_service: ItemSyncService,
        pr_event,
    ) -> None:
        """Closed, not removed.

        Removing it let a `pull_request` delivery retried after the review put the request
        straight back, because the payload it was captured with still lists the reviewer. What
        matters is that the request is answered, and the stamp is what says so to anything that
        arrives later.
        """
        await notifying_sync_service.sync(pr_event("opened"))

        review = parse_review_event("submitted", payloads.pull_request_review_event())
        assert review is not None
        await ReviewRequestLedger(db_sessionmaker).fulfilled(review)

        db_session.expire_all()
        rows = (
            await db_session.scalars(
                select(ItemAssignment).where(ItemAssignment.role_type == ActorRole.REVIEWER)
            )
        ).all()
        assert [(row.github_username, row.fulfilled_at is not None) for row in rows] == [
            ("monalisa", True)
        ]

    async def test_somebody_else_reviewing_leaves_the_request_alone(
        self,
        registered: Repository,
        db_sessionmaker,
        db_session: AsyncSession,
        notifying_sync_service: ItemSyncService,
        pr_event,
    ) -> None:
        await notifying_sync_service.sync(pr_event("opened"))
        payload = payloads.pull_request_review_event()
        payload["review"]["user"] = payloads.user("someone-else", 900)

        review = parse_review_event("submitted", payload)
        assert review is not None
        await ReviewRequestLedger(db_sessionmaker).fulfilled(review)

        db_session.expire_all()
        row = await db_session.scalar(
            select(ItemAssignment).where(ItemAssignment.role_type == ActorRole.REVIEWER)
        )
        assert row is not None and row.github_username == "monalisa"

    async def test_a_review_on_something_untracked_does_nothing(
        self, registered: Repository, db_sessionmaker, pr_event
    ) -> None:
        payload = payloads.pull_request_review_event()
        payload["pull_request"]["number"] = 999

        review = parse_review_event("submitted", payload)
        assert review is not None
        await ReviewRequestLedger(db_sessionmaker).fulfilled(review)


class TestAPingInterruptedMidFlight:
    """The worker cancels a handler when its deadline passes, often inside the Discord call.

    discord.py sleeps through a rate limit rather than failing, so the post is exactly where a
    delivery tends to be when its sixty seconds run out.
    """

    async def test_a_cancelled_post_leaves_the_ping_owed(
        self, registered: Repository, db_sessionmaker, db_session: AsyncSession, pr_event
    ) -> None:
        threads = _HangingOnPost()
        service = _notifying(db_sessionmaker, threads)
        await opened_with_nobody_asked(service, pr_event)

        await _cancelled_in_the_ping(service, threads, pr_event("review_requested"))

        # The hand-back is shielded, so it commits on its own schedule rather than before the
        # cancellation comes back. That it happens is the point; that it is instant is not.
        assert await _owed_again(db_session), "the ping was claimed and never handed back"

    async def test_the_owed_ping_goes_out_on_the_retry(
        self, registered: Repository, db_sessionmaker, db_session: AsyncSession, pr_event
    ) -> None:
        threads = _HangingOnPost()
        service = _notifying(db_sessionmaker, threads)
        await opened_with_nobody_asked(service, pr_event)
        await _cancelled_in_the_ping(service, threads, pr_event("review_requested"))
        assert await _owed_again(db_session), "the ping was claimed and never handed back"

        threads.hanging = False
        result = await service.sync(pr_event("review_requested"))

        assert result.notified == ("monalisa",)


def _notifying(db_sessionmaker, threads: FakeThreadGateway) -> ItemSyncService:
    return build_item_sync(
        db_sessionmaker,
        threads,
        PullRequestPolicy(),
        ActorNotifier(
            db_sessionmaker, threads, role=ActorRole.REVIEWER, render=format_reviewer_ping
        ),
    )


class _HangingOnPost(FakeThreadGateway):
    """A gateway whose post never returns, the way a rate-limited one behaves.

    `posting` is set on the way in, so a test can cancel once the sync has reached the ping
    rather than after a wait it hopes is long enough.
    """

    def __init__(self) -> None:
        super().__init__()
        self.hanging = True
        self.posting = asyncio.Event()

    async def post(self, **kwargs) -> int:
        self.posting.set()
        if self.hanging:
            await asyncio.sleep(60)
        return await super().post(**kwargs)


async def _cancelled_in_the_ping(service: ItemSyncService, threads: _HangingOnPost, snapshot):
    """Cancel a sync where the worker's deadline usually lands, which is inside the post.

    Driven off the gateway rather than off a clock. Everything before the ping is several
    database round trips and a thread creation, and on a loaded machine that outlasts a deadline
    short enough to be worth writing, which puts the cancellation somewhere these tests are not
    about and leaves them passing for the wrong reason. The worker uses `wait_for`, so what it
    sees is a TimeoutError; what the notifier sees is the cancellation either way, and that is
    the half under test here.
    """
    syncing = asyncio.create_task(service.sync(snapshot))
    await asyncio.wait_for(threads.posting.wait(), timeout=10)
    syncing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await syncing


async def _owed_again(session: AsyncSession, timeout: float = 5.0) -> bool:
    """Whether the reviewer's ping is unclaimed again, waiting briefly for the hand-back."""
    async with asyncio.timeout(timeout):
        while True:
            session.expire_all()
            row = await session.scalar(
                select(ItemAssignment).where(ItemAssignment.role_type == ActorRole.REVIEWER)
            )
            if row is not None and row.notified_at is None:
                return True
            await asyncio.sleep(0.02)


class TestHandingAClaimBackWhateverCaseItArrivesIn:
    """The hand-back matches on the login, and matching nothing is the worst outcome here.

    A ping is claimed before it is sent, so a row whose claim is not handed back is stamped as
    told while nobody was told, and nothing revisits it. The column holds logins folded, because
    the one thing that writes it folds on the way in, and the three other methods on this store
    that take logins fold before comparing. This one did not, and it worked only because its one
    caller hands back exactly what the claim returned, which came out of that column already
    folded.
    """

    async def test_a_login_in_the_case_github_uses_still_finds_its_row(
        self, registered: Repository, db_sessionmaker, db_session: AsyncSession, pr_event
    ) -> None:
        service = build_item_sync(db_sessionmaker, FakeThreadGateway(), PullRequestPolicy())
        await service.sync(pr_event("opened"))
        item_id = await db_session.scalar(select(ItemAssignment.tracked_item_id))
        assert item_id is not None
        store = ItemAssignmentStore

        async with db_sessionmaker() as session, session.begin():
            claimed = await store(session).claim_notifications(item_id, ActorRole.REVIEWER)
        assert list(claimed) == ["monalisa"], "nothing was claimed, so this proves nothing"

        # What GitHub calls them, which is not what the column holds, and with no account id
        # beside it, which is what a row written before that column existed hands back.
        async with db_sessionmaker() as session, session.begin():
            await store(session).release_notifications(
                item_id, ActorRole.REVIEWER, {"MonaLisa": None}
            )

        db_session.expire_all()
        row = await db_session.scalar(
            select(ItemAssignment).where(ItemAssignment.role_type == ActorRole.REVIEWER)
        )
        assert row is not None
        assert row.notified_at is None, "the claim was never handed back, so the ping is lost"


class TestHandingAClaimBackAfterTheNameHasMoved:
    """The hand-back has to find the row the claim came from, and the login is not stable.

    A ping is claimed and stamped before it is sent, so a claim that is not handed back leaves the
    row saying somebody was told while nobody was. The gap it has to survive is the whole Discord
    post: the worker allows each delivery sixty seconds and discord.py sleeps through a rate limit
    rather than failing, which is long enough for a second delivery carrying a rename to commit in
    the middle of it.
    """

    async def test_the_row_is_found_under_the_name_it_has_now(
        self, registered: Repository, db_sessionmaker, db_session: AsyncSession, pr_event
    ) -> None:
        service = build_item_sync(db_sessionmaker, FakeThreadGateway(), PullRequestPolicy())
        await service.sync(pr_event("opened"))
        item_id = await db_session.scalar(select(ItemAssignment.tracked_item_id))
        assert item_id is not None

        async with db_sessionmaker() as session, session.begin():
            claimed = await ItemAssignmentStore(session).claim_notifications(
                item_id, ActorRole.REVIEWER
            )
        assert claimed == {"monalisa": 200}, "nothing was claimed, so this proves nothing"

        # The post is still in flight, and the rename lands.
        await service.sync(
            pr_event("labeled", requested_reviewers=[payloads.user("mona-lisa", 200)])
        )

        # Now the post gives up.
        async with db_sessionmaker() as session, session.begin():
            await ItemAssignmentStore(session).release_notifications(
                item_id, ActorRole.REVIEWER, claimed
            )

        db_session.expire_all()
        row = await db_session.scalar(
            select(ItemAssignment).where(ItemAssignment.role_type == ActorRole.REVIEWER)
        )
        assert row is not None
        assert row.github_username == "mona-lisa", "the rename never landed"
        assert row.notified_at is None, "the ping is stamped as sent and nobody received it"


class TestAReviewerWhoseLoginSomebodyElseNowHolds:
    """The ping is the mention that notifies, and it is the one built from a stored name.

    Everywhere else a mention is built the payload is in hand and carries the account's id. The
    ping resolves from `item_assignments` long after that payload has gone, so without the id
    recorded on the row it is the one place a stranger who took a freed login inherits somebody
    else's Discord account and gets a real notification for a review nobody asked them for.
    """

    async def test_the_stranger_is_named_rather_than_mentioned(
        self,
        registered: Repository,
        db_sessionmaker,
        db_session: AsyncSession,
        threads: FakeThreadGateway,
        pr_event,
    ) -> None:
        # Alice linked when `monalisa` was hers, under the id she had then.
        await UserLinkStore(db_session).link(
            guild_id=1, github_username="monalisa", github_user_id=111, discord_user_id=555
        )
        await db_session.commit()
        service = build_item_sync(
            db_sessionmaker,
            threads,
            PullRequestPolicy(),
            ActorNotifier(
                db_sessionmaker, threads, role=ActorRole.REVIEWER, render=format_reviewer_ping
            ),
        )

        await opened_with_nobody_asked(service, pr_event)

        # The payload's `monalisa` is account 200, which is somebody else.
        await service.sync(pr_event("review_requested"))

        assert threads.posts == [(threads.created[0].thread_id, "Review requested from monalisa.")]
        assert "<@555>" not in threads.metadata_of(threads.created[0].thread_id)

    async def test_the_person_who_linked_is_still_mentioned(
        self,
        registered: Repository,
        db_sessionmaker,
        db_session: AsyncSession,
        threads: FakeThreadGateway,
        pr_event,
    ) -> None:
        await UserLinkStore(db_session).link(
            guild_id=1, github_username="monalisa", github_user_id=200, discord_user_id=555
        )
        await db_session.commit()
        service = build_item_sync(
            db_sessionmaker,
            threads,
            PullRequestPolicy(),
            ActorNotifier(
                db_sessionmaker, threads, role=ActorRole.REVIEWER, render=format_reviewer_ping
            ),
        )

        await opened_with_nobody_asked(service, pr_event)

        await service.sync(pr_event("review_requested"))

        assert threads.posts == [(threads.created[0].thread_id, "Review requested from <@555>.")]


class TestAReviewerWhoRenamedTheirAccount:
    """A rename is one person, and matching on the name read it as two.

    `replace` makes the stored people match the payload, and it matched on the login alone. So a
    reviewer renaming their GitHub account looked like the one who was asked leaving and a
    stranger arriving: the row was deleted and a fresh one inserted with `notified_at` empty, and
    the next ordinary event on the item announced a review request nobody had re-made.

    Renaming is ordinary housekeeping, and the announcement is not free. Where the new name is
    already linked it tells the same person twice for one request, which is the one thing
    `notified_at` exists to stop.
    """

    async def test_the_request_row_survives_it(
        self,
        registered: Repository,
        notifying_sync_service: ItemSyncService,
        db_session: AsyncSession,
        threads: FakeThreadGateway,
        pr_event,
    ) -> None:
        await notifying_sync_service.sync(pr_event("opened"))
        told = len(threads.posts)

        # The same account, id 200, under the name GitHub uses now.
        renamed = payloads.pull_request_event("labeled")
        renamed["pull_request"]["requested_reviewers"] = [payloads.user("mona-lisa", 200)]
        snapshot = parse_pull_request_event("labeled", renamed)
        assert snapshot is not None
        await notifying_sync_service.sync(snapshot)

        assert threads.posts[told:] == [], "it announced a request nobody made again"
        db_session.expire_all()
        rows = (
            await db_session.scalars(
                select(ItemAssignment).where(ItemAssignment.role_type == ActorRole.REVIEWER)
            )
        ).all()
        assert len(rows) == 1, "the rename left two rows for one person"
        assert rows[0].github_username == "mona-lisa", "the row kept the name they left behind"
        assert rows[0].notified_at is not None, "the record of having told them was thrown away"

    async def test_two_of_them_swapping_names_does_not_fail_the_delivery(
        self,
        registered: Repository,
        notifying_sync_service: ItemSyncService,
        db_session: AsyncSession,
        threads: FakeThreadGateway,
        pr_event,
    ) -> None:
        """One reviewer takes the name another has just freed, and both are on this item.

        GitHub frees a name the moment it is left, so this needs nothing unusual: 300 renames,
        200 takes what 300 left, and both happened between two events on the item, so both
        arrive together. Following a rename by giving the row its new name then wrote a name the
        other row was still holding, and the unique constraint refused it. That raises out of
        the delivery rather than being handled anywhere, so the item stops mirroring entirely
        until sixteen attempts have run out over two hours.

        The names are what they are afterwards, and neither is told again, which is the whole
        reason for following a rename at all.
        """
        await notifying_sync_service.sync(
            pr_event(
                "opened",
                requested_reviewers=[payloads.user("mona", 200), payloads.user("hub", 300)],
            )
        )
        told = len(threads.posts)

        await notifying_sync_service.sync(
            pr_event(
                "labeled",
                requested_reviewers=[payloads.user("hub", 200), payloads.user("mona", 300)],
            )
        )

        assert threads.posts[told:] == [], "it announced a request nobody made again"
        db_session.expire_all()
        rows = (
            await db_session.scalars(
                select(ItemAssignment).where(ItemAssignment.role_type == ActorRole.REVIEWER)
            )
        ).all()
        assert sorted((row.github_user_id, row.github_username) for row in rows) == [
            (200, "hub"),
            (300, "mona"),
        ]
        assert all(row.notified_at is not None for row in rows), "a record of telling them went"

    async def test_a_login_handed_straight_from_one_person_to_another(
        self,
        registered: Repository,
        notifying_sync_service: ItemSyncService,
        db_session: AsyncSession,
        pr_event,
    ) -> None:
        """One reviewer leaves and another takes the login they freed, both in one payload.

        Nothing unusual is needed for it: GitHub releases a name the moment an account is renamed
        or deleted, and both facts reach this bot on the same next event. What arrives is a
        payload naming a login the item already has a row for, belonging to a different account.

        The row is the departed person's and the name is all the two have in common, so it goes.
        Matching it by name and keeping it left the item addressing an account that is not on it
        any more, for the rest of the pull request's life, with nothing to say so: no later
        payload rewrites the account on a login that already exists.
        """
        await notifying_sync_service.sync(
            pr_event(
                "opened",
                requested_reviewers=[payloads.user("alice", 1), payloads.user("bob", 2)],
            )
        )

        # alice is gone and bob is called alice now.
        await notifying_sync_service.sync(
            pr_event(
                "labeled",
                requested_reviewers=[payloads.user("alice", 2)],
                updated_at="2026-08-11T10:30:00Z",
            )
        )

        db_session.expire_all()
        rows = (
            await db_session.scalars(
                select(ItemAssignment).where(ItemAssignment.role_type == ActorRole.REVIEWER)
            )
        ).all()
        assert [(row.github_username, row.github_user_id) for row in rows] == [("alice", 2)]
        assert rows[0].notified_at is not None, "the person GitHub asked was made to look new"

    async def test_a_row_that_never_knew_the_account_learns_it(
        self,
        registered: Repository,
        notifying_sync_service: ItemSyncService,
        db_session: AsyncSession,
        pr_event,
    ) -> None:
        """Rows written before the account was stored match on the name and nothing else.

        They cannot be repaired from outside, because GitHub can say what a login is called now
        and not who held it when the row was written. The payload that next names them can, and
        it is the only thing that can, so the row stops being a guess from then on.
        """
        await notifying_sync_service.sync(pr_event("opened"))
        # Committed, so the sync's own session can see it. An uncommitted write here would leave
        # the sync reading the id it already had and the test proving nothing.
        await db_session.execute(update(ItemAssignment).values(github_user_id=None))
        await db_session.commit()

        await notifying_sync_service.sync(pr_event("labeled"))

        db_session.expire_all()
        row = await db_session.scalar(
            select(ItemAssignment).where(ItemAssignment.role_type == ActorRole.REVIEWER)
        )
        assert row is not None
        assert row.github_user_id == 200, "the row is still matching on the name alone"

    async def test_somebody_genuinely_leaving_still_loses_their_row(
        self,
        registered: Repository,
        notifying_sync_service: ItemSyncService,
        db_session: AsyncSession,
        pr_event,
    ) -> None:
        """The other side of it: a different account is a different person, whatever it is
        called, and the row that says they were asked has to go."""
        await notifying_sync_service.sync(pr_event("opened"))

        await notifying_sync_service.sync(
            pr_event(
                "labeled",
                requested_reviewers=[payloads.user("somebody-else", 900)],
                updated_at="2026-08-11T10:30:00Z",
            )
        )

        db_session.expire_all()
        rows = (
            await db_session.scalars(
                select(ItemAssignment.github_username).where(
                    ItemAssignment.role_type == ActorRole.REVIEWER
                )
            )
        ).all()
        assert sorted(rows) == ["somebody-else"]
