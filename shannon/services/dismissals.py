"""Saying in its thread that a review was dismissed. Issue #348.

The thread shows an approval or a request for changes as the message it arrived as, and that
message stays as it was when the review is dismissed. Whoever reads the thread goes on believing
it. So the dismissal gets a line of its own, underneath, where the conversation has got to.

GitHub's delivery names whose review it was and who dismissed it, and not what the review was or
why it was dismissed: GitHub rewrites the review before it sends it. Its list of what happened to
the pull request has both, so that is read once the thread is known to want either answer.

GitHub not answering is weighed the way a review asking for changes weighs it (issue #263). A
refusal will say the same on every retry, so the line goes out at once without what the review
was. An outage, a rate limit, a read that ran out of time or a dismissal GitHub has not listed yet
usually passes, so a young one is held back for it: the delivery fails before anything is claimed
and comes round again. Once it is too old to wait for, the line goes out without the answer.

A dismissed request for changes can also be the last thing that stood between a pull request and
everybody approving, and no review is coming to notice it. So the round-up is asked for then, and
only then: `EveryoneApprovedLine.after_a_dismissal` says why a dismissed approval is not. A review
GitHub would not describe finishes nothing either, because nobody knows which of the two it was.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shannon.discord_bot.panels import Panel
from shannon.domain.enums import ObjectType
from shannon.domain.json import JsonObject
from shannon.domain.models import Dismissal, DismissedReview, RepositorySnapshot
from shannon.domain.tracking import TrackedEvent
from shannon.github.client import ReadsDismissals
from shannon.github.errors import (
    GitHubAuthError,
    GitHubRateLimitError,
    GitHubRefusedError,
    GitHubUnavailableError,
)
from shannon.github.webhooks.events import REVIEW_DISMISSED, EventHandler, WebhookOutcome
from shannon.services.locating import in_its_thread
from shannon.services.review_threads import still_worth_waiting_for
from shannon.services.sync.announcements import ClaimedLine

logger = logging.getLogger(__name__)

# How the line is worded, injected so this module holds no Discord vocabulary.
RendersDismissal = Callable[[DismissedReview, Dismissal | None], Panel]

# Asking whether everybody left has approved, for one pull request.
AsksForTheRoundUp = Callable[[RepositorySnapshot, int], Awaitable[None]]

Parses = Callable[[str, JsonObject], DismissedReview | None]


class SaysDismissals(Protocol):
    """Saying a review was dismissed, and whether this thread wanted any of it."""

    async def dismissed(self, review: DismissedReview) -> bool: ...


class DismissalLine:
    """Says once that a review was dismissed, and asks whether that finished the reviewing."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        line: ClaimedLine,
        github: ReadsDismissals,
        *,
        render: RendersDismissal,
        approved: AsksForTheRoundUp,
        read_within: timedelta,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._sessionmaker = sessionmaker
        self._line = line
        self._github = github
        self._render = render
        self._approved = approved
        # How long the read may take, which has to leave the rest of the delivery room inside the
        # deadline the worker gives it: the claim and the post still come after this.
        self._read_within = read_within
        self._now = now

    async def dismissed(self, review: DismissedReview) -> bool:
        """Say it, then ask for the round-up. False where this thread wants neither.

        The line first, so "Approved" lands under the dismissal that made it true. A round-up
        that fails brings the delivery back, and by then the line's claim is taken.
        """
        async with self._sessionmaker() as session:
            found = await in_its_thread(
                session,
                repository=review.repository,
                number=review.item_number,
                object_type=ObjectType.PR,
                about="a dismissed review",
            )
        if found is None:
            return False

        # Issue #163. Two switches, because these are two lines: this one is about a review and
        # sits with them, and the round-up has a kind of its own, which it checks again itself.
        # Asked here as well so a thread that turned both off costs no call to GitHub.
        says_it = found.tracking.wants(TrackedEvent.COMMENTS)
        if not says_it and not found.tracking.wants(TrackedEvent.APPROVALS):
            logger.info(
                "the thread of tracked item %s has comments and approvals off, so a dismissed "
                "review on %s#%s goes unsaid",
                found.tracked_item_id,
                review.repository.full_name,
                review.item_number,
            )
            return False

        dismissal = await self._what_it_was(review)
        if says_it:
            await self._line.say_once(
                tracked_item_id=found.tracked_item_id,
                thread_id=found.thread_id,
                note_key=review.note_key,
                panel=self._render(review, dismissal),
                # Nobody, rather than no opinion: a mention somebody typed into the reason must
                # not ring whoever it names.
                notify=(),
                guild_id=found.guild_id,
            )
        if dismissal is not None and dismissal.verdict == "changes_requested":
            await self._approved(review.repository, review.item_number)
        return True

    async def _what_it_was(self, review: DismissedReview) -> Dismissal | None:
        """What GitHub lists about this dismissal, or None when it will not or cannot say.

        Raises only for a GitHub that cannot be reached, does not answer in time or has not
        listed the dismissal yet, while it is young enough to wait for.
        """
        try:
            async with asyncio.timeout(self._read_within.total_seconds()):
                return await self._listed(review)
        except (GitHubUnavailableError, GitHubRateLimitError, TimeoutError):
            if still_worth_waiting_for(review.dismissed_at, self._now()):
                raise
            logger.warning(
                "GitHub could not say what review %s on %s#%s was before it was dismissed, and "
                "it is too old to wait any longer, so its line does not say",
                review.review_id,
                review.repository.full_name,
                review.item_number,
                exc_info=True,
            )
        except (GitHubAuthError, GitHubRefusedError):
            logger.warning(
                "GitHub refused to say what review %s on %s#%s was before it was dismissed, so "
                "its line does not say",
                review.review_id,
                review.repository.full_name,
                review.item_number,
                exc_info=True,
            )
        return None

    async def _listed(self, review: DismissedReview) -> Dismissal | None:
        listed = await self._github.list_dismissals(review.repository, review.item_number)
        if listed is None:
            logger.info(
                "GitHub no longer has %s#%s, so the line about review %s does not say what it was",
                review.repository.full_name,
                review.item_number,
                review.review_id,
            )
            return None
        for dismissal in listed:
            if dismissal.review_id == review.review_id:
                return dismissal
        # Nothing promises that the list has the dismissal by the time the delivery is handled. The
        # same error as GitHub being away, because the answer is the same: ask again shortly.
        raise GitHubUnavailableError(
            f"GitHub does not list the dismissal of review {review.review_id} on "
            f"{review.repository.full_name}#{review.item_number} yet"
        )


def build_review_handler(
    notes: EventHandler, dismissals: SaysDismissals, parse: Parses
) -> EventHandler:
    """The one handler `pull_request_review` has, over the two things a delivery of it can be.

    A review submitted or edited is a note, and goes to the mirror and what hangs off it. A
    dismissal is not one: mirrored, it would rewrite or repeat the message the review went out
    as, and the ledger behind the mirror would read it as somebody answering a review request.
    """

    async def handle(
        action: str, payload: JsonObject, arrived: int | None = None
    ) -> WebhookOutcome:
        if action != REVIEW_DISMISSED:
            return await notes(action, payload, arrived)
        review = parse(action, payload)
        if review is None or not await dismissals.dismissed(review):
            return WebhookOutcome.IGNORED
        return WebhookOutcome.PROCESSED

    return handle
