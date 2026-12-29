"""What a dismissed review looks like in its thread. Issue #348.

The whole text is asserted rather than a part of it, the way the approval and draft lines are: a
line that names the wrong person, or calls an approval a request for changes, is the failure this
file is for.

The names are plain text and the renderer takes no account map, so it cannot ring anybody. That
is asserted off the words, because a `<@id>` in them is what delivers a notification.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from shannon.discord_bot.formatting import format_dismissal, format_review
from shannon.discord_bot.panels import PANEL_BUDGET, Accent, BlockKind
from shannon.discord_bot.timestamps import as_timestamp
from shannon.domain.models import (
    Actor,
    Dismissal,
    DismissedReview,
    RepositorySnapshot,
    ReviewSnapshot,
)

pytestmark = pytest.mark.unit

WRITTEN = datetime(2026, 8, 11, 11, 0, tzinfo=UTC)
ALICE = Actor("alice", 200)
BOB = Actor("bob", 300)
URL = "https://github.com/acme/widget/pull/7#pullrequestreview-41"
REPO = RepositorySnapshot(
    github_repo_id=1, owner="acme", name="widget", html_url="https://github.com/acme/widget"
)


def a_dismissed_review(
    author: Actor | None = ALICE, by: Actor | None = BOB, html_url: str = URL
) -> DismissedReview:
    return DismissedReview(
        repository=REPO,
        item_number=7,
        review_id=41,
        html_url=html_url,
        author=author,
        dismissed_by=by,
    )


def a_dismissal(
    verdict: str = "changes_requested", reason: str = "", by_commit: bool = False
) -> Dismissal:
    return Dismissal(review_id=41, verdict=verdict, reason=reason, by_commit=by_commit)


class TestTheSentence:
    @pytest.mark.parametrize(
        ("verdict", "noun"),
        [
            ("approved", "approval"),
            ("changes_requested", "request for changes"),
            ("commented", "review"),
            ("something_new", "review"),
            ("", "review"),
        ],
    )
    def test_it_says_what_the_review_was(self, verdict: str, noun: str) -> None:
        said = format_dismissal(a_dismissed_review(), a_dismissal(verdict))

        assert said.text == f"**bob** dismissed **alice**'s {noun}\n<{URL}>"

    def test_the_reason_goes_under_it_and_above_the_link(self) -> None:
        said = format_dismissal(a_dismissed_review(), a_dismissal(reason="All addressed now"))

        assert [(block.kind, block.text) for block in said.blocks] == [
            (BlockKind.HEADING, "**bob** dismissed **alice**'s request for changes"),
            (BlockKind.BODY, "All addressed now"),
            (BlockKind.FOOTNOTE, f"<{URL}>"),
        ]

    def test_somebody_dismissing_their_own_review_is_named_once(self) -> None:
        """By login and whatever its case, because GitHub logins do not tell cases apart."""
        said = format_dismissal(a_dismissed_review(by=Actor("Alice")), a_dismissal("approved"))

        assert said.text == f"**Alice** dismissed their own approval\n<{URL}>"

    def test_a_push_that_dismissed_it_names_nobody_as_doing_it(self) -> None:
        """GitHub names whoever pushed, and all they did was push."""
        said = format_dismissal(a_dismissed_review(), a_dismissal("approved", by_commit=True))

        assert said.text == f"**alice**'s approval was dismissed by a new commit\n<{URL}>"

    def test_a_push_by_the_reviewer_is_still_a_push(self) -> None:
        said = format_dismissal(
            a_dismissed_review(by=ALICE), a_dismissal("approved", by_commit=True)
        )

        assert said.text.startswith("**alice**'s approval was dismissed by a new commit")

    def test_without_github_saying_what_it_was_it_does_not_guess(self) -> None:
        said = format_dismissal(a_dismissed_review(), None)

        assert said.text == f"**bob** dismissed **alice**'s review\n<{URL}>"

    def test_a_review_with_no_link_has_no_last_line(self) -> None:
        said = format_dismissal(a_dismissed_review(html_url=""), None)

        assert said.text == "**bob** dismissed **alice**'s review"

    def test_it_looks_like_the_reviews_it_sits_with(self) -> None:
        assert format_dismissal(a_dismissed_review(), None).accent is Accent.SAID


class TestAccountsGitHubNoLongerHas:
    def test_a_reviewer_who_is_gone(self) -> None:
        said = format_dismissal(a_dismissed_review(author=None), a_dismissal())

        assert said.text.startswith("**bob** dismissed **Unknown**'s request for changes")

    def test_whoever_dismissed_it_is_gone(self) -> None:
        said = format_dismissal(a_dismissed_review(by=None), a_dismissal())

        assert said.text.startswith("**Unknown** dismissed **alice**'s request for changes")

    def test_two_of_them_are_not_one_person(self) -> None:
        said = format_dismissal(a_dismissed_review(author=None, by=None), a_dismissal())

        assert said.text.startswith("**Unknown** dismissed **Unknown**'s request for changes")


class TestTheReason:
    @pytest.mark.parametrize("typed", ["@alice", "@everyone", "<@200>", "<@&300>"])
    def test_a_name_in_it_is_no_live_mention(self, typed: str) -> None:
        said = format_dismissal(a_dismissed_review(), a_dismissal(reason=f"{typed} is away"))

        assert "is away" in said.text
        assert "<@" not in said.text
        assert "@everyone" not in said.text

    def test_a_long_one_is_cut_and_the_link_kept(self) -> None:
        said = format_dismissal(a_dismissed_review(), a_dismissal(reason="word " * 2000))

        assert len(said.text) <= PANEL_BUDGET
        assert said.text.endswith(f"<{URL}>")

    @pytest.mark.parametrize("nothing", ["", "   ", "<!-- fill this in -->"])
    def test_one_that_shows_nothing_leaves_no_empty_block(self, nothing: str) -> None:
        said = format_dismissal(a_dismissed_review(), a_dismissal(reason=nothing))

        assert [block.kind for block in said.blocks] == [BlockKind.HEADING, BlockKind.FOOTNOTE]


def test_an_edit_to_a_dismissed_review_does_not_say_its_author_dismissed_it() -> None:
    """GitHub sends the review's standing with an edit to its text, and the mirror words the
    message from it. The person named there wrote the review, and the time is when they did."""
    said = format_review(
        ReviewSnapshot(
            repository=REPO,
            item_number=7,
            review_id=41,
            state="dismissed",
            author=ALICE,
            body="On reflection",
            html_url=URL,
            created_at=WRITTEN,
        )
    )

    heading = f"**alice** left a since-dismissed review {as_timestamp(WRITTEN)}"
    assert said.text == f"{heading}\nOn reflection\n<{URL}>"
