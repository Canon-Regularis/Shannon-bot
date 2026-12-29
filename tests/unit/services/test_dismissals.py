"""Which of the two things a `pull_request_review` delivery can be goes where. Issue #348."""

from __future__ import annotations

import pytest

from shannon.domain.json import JsonObject
from shannon.domain.models import DismissedReview, RepositorySnapshot
from shannon.github.webhooks.events import WebhookOutcome
from shannon.services.dismissals import build_review_handler

REVIEW = DismissedReview(
    repository=RepositorySnapshot(
        github_repo_id=1, owner="acme", name="widget", html_url="https://github.com/acme/widget"
    ),
    item_number=7,
    review_id=41,
    html_url="",
)


class Notes:
    def __init__(self) -> None:
        self.handled: list[tuple[str, int | None]] = []

    async def __call__(
        self, action: str, payload: JsonObject, arrived: int | None = None
    ) -> WebhookOutcome:
        self.handled.append((action, arrived))
        return WebhookOutcome.PROCESSED


class Dismissals:
    def __init__(self, wanted: bool = True) -> None:
        self.said: list[DismissedReview] = []
        self.wanted = wanted

    async def dismissed(self, review: DismissedReview) -> bool:
        self.said.append(review)
        return self.wanted


@pytest.mark.parametrize("action", ["submitted", "edited"])
async def test_a_note_goes_to_the_mirror_with_its_place_in_the_queue(action: str) -> None:
    notes, dismissals = Notes(), Dismissals()
    handler = build_review_handler(notes, dismissals, lambda action, payload: REVIEW)

    assert await handler(action, {}, 12) is WebhookOutcome.PROCESSED
    assert notes.handled == [(action, 12)]
    assert dismissals.said == []


async def test_a_dismissal_never_reaches_the_mirror() -> None:
    notes, dismissals = Notes(), Dismissals()
    handler = build_review_handler(notes, dismissals, lambda action, payload: REVIEW)

    assert await handler("dismissed", {}, 12) is WebhookOutcome.PROCESSED
    assert notes.handled == []
    assert dismissals.said == [REVIEW]


async def test_a_dismissal_nobody_wanted_is_ignored() -> None:
    handler = build_review_handler(
        Notes(), Dismissals(wanted=False), lambda action, payload: REVIEW
    )

    assert await handler("dismissed", {}) is WebhookOutcome.IGNORED


async def test_a_dismissal_that_cannot_be_read_is_ignored() -> None:
    dismissals = Dismissals()
    handler = build_review_handler(Notes(), dismissals, lambda action, payload: None)

    assert await handler("dismissed", {}) is WebhookOutcome.IGNORED
    assert dismissals.said == []
