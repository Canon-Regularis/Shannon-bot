"""What a pull request's reviews currently say, reduced from every one ever submitted.

Issue #155. GitHub hands back the whole history rather than the current state, so the reduction
is where "everyone approved" is actually decided, and getting it wrong is the difference between
announcing agreement and announcing it when somebody has asked for changes.

Two rules carry the file. A comment left after an approval must not clear it, because a comment
is a note rather than a verdict and GitHub's own rule ignores it too. And a dismissal MUST clear
one, because a dismissed review is the same row rewritten — which is the whole reason this is
read from GitHub rather than tallied from the webhooks that arrive, since `dismissed` is not an
action this bot subscribes to. It leaves its author with no verdict at all, so it holds up nobody
else's approval either (issue #346).
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import String

from shannon.db.models import MirroredNote
from shannon.domain.models import Actor, RepositorySnapshot, ReviewSnapshot
from shannon.services.reviews import approval_round, latest_verdicts

pytestmark = pytest.mark.unit

REPO = RepositorySnapshot(
    github_repo_id=1,
    owner="Canon-Regularis",
    name="Shannon-bot",
    html_url="https://github.com/Canon-Regularis/Shannon-bot",
)


def a_review(review_id: int, state: str, login: str | None = "monalisa") -> ReviewSnapshot:
    return ReviewSnapshot(
        repository=REPO,
        item_number=7,
        review_id=review_id,
        state=state,
        author=Actor(login, 200) if login is not None else None,
        body="",
        html_url="",
        created_at=datetime(2026, 8, 11, 11, 0, tzinfo=UTC),
    )


class TestWhatCounts:
    def test_nothing_reduces_to_nothing(self) -> None:
        """Which is not the same as everybody approving, and the caller has to tell them apart:
        every verdict in an empty mapping is an approval."""
        assert latest_verdicts([]) == {}

    def test_one_approval_is_one_verdict(self) -> None:
        assert latest_verdicts([a_review(1, "approved")]) == {"monalisa": "approved"}

    def test_the_rest_api_spelling_is_flattened(self) -> None:
        """REST sends the state uppercased and webhooks send it lowercased, which is what
        `ReviewSnapshot.verdict` exists to settle. This reads one, so it reads the REST one."""
        assert latest_verdicts([a_review(1, "APPROVED")]) == {"monalisa": "approved"}

    def test_two_people_are_two_entries(self) -> None:
        found = latest_verdicts(
            [a_review(1, "approved", "octocat"), a_review(2, "changes_requested", "monalisa")]
        )

        assert found == {"octocat": "approved", "monalisa": "changes_requested"}

    def test_one_person_under_two_spellings_is_one_entry(self) -> None:
        """GitHub answers in whatever case an account uses, and the caller's other lists are
        lowered too, so anything else would count somebody twice."""
        found = latest_verdicts(
            [a_review(1, "approved", "Alice"), a_review(2, "approved", "alice")]
        )

        assert found == {"alice": "approved"}


class TestWhatReplacesWhat:
    def test_the_later_verdict_wins(self) -> None:
        found = latest_verdicts([a_review(1, "changes_requested"), a_review(2, "approved")])

        assert found == {"monalisa": "approved"}

    def test_a_comment_does_not_clear_an_approval(self) -> None:
        """The rule this reduction exists for. Somebody approves, then answers a question in the
        thread; GitHub wraps that answer in a `commented` review, and counting it would leave a
        pull request looking unreviewed by the person who had just approved it."""
        found = latest_verdicts([a_review(1, "approved"), a_review(2, "commented")])

        assert found == {"monalisa": "approved"}

    def test_a_started_review_nobody_submitted_does_not_count(self) -> None:
        """GitHub shows a viewer only their own pending reviews, so an App token ordinarily sees
        none — but one that was visible would otherwise read as a verdict nobody gave."""
        assert latest_verdicts([a_review(1, "pending")]) == {}

    def test_a_dismissal_does_clear_an_approval(self) -> None:
        """The other half, and the reason this is read from GitHub at all. Dismissing rewrites
        the review in place, and `dismissed` is not an action this bot subscribes to — so a tally
        kept from the webhooks that arrive would go on counting an approval somebody took back.
        """
        found = latest_verdicts([a_review(1, "dismissed"), a_review(2, "commented")])

        assert found == {}

    def test_a_dismissal_leaves_everybody_elses_verdict(self) -> None:
        """Issue #346. Left as a verdict, it kept the round from finishing until its author came
        back, however many others approved. A review is often dismissed because they will not."""
        found = latest_verdicts([a_review(1, "dismissed", "alice"), a_review(2, "approved")])

        assert found == {"monalisa": "approved"}

    def test_a_dismissal_does_not_bring_back_what_it_replaced(self) -> None:
        """The later review is what they last said. With it gone they have said nothing, and not
        the thing they had already changed their mind about."""
        found = latest_verdicts([a_review(1, "approved"), a_review(2, "dismissed")])

        assert found == {}

    def test_a_verdict_after_a_dismissal_counts(self) -> None:
        found = latest_verdicts([a_review(1, "dismissed"), a_review(2, "changes_requested")])

        assert found == {"monalisa": "changes_requested"}

    def test_the_order_is_the_id_and_not_the_order_they_arrived(self) -> None:
        """GitHub documents chronological order but does not promise it, and a review's id is
        assigned when it is submitted. Handed the same two rows backwards, the answer must not
        change."""
        forwards = [a_review(1, "changes_requested"), a_review(2, "approved")]

        assert latest_verdicts(list(reversed(forwards))) == latest_verdicts(forwards)


class TestAnAccountThatHasGone:
    def test_it_is_skipped_rather_than_counted(self) -> None:
        """GitHub answers with a null user for a deleted account. It cannot be counted either
        way: there is nobody to attribute the verdict to, and nobody who could change it."""
        found = latest_verdicts([a_review(1, "approved", None), a_review(2, "approved")])

        assert found == {"monalisa": "approved"}

    def test_a_pull_request_reviewed_only_by_one_reduces_to_nothing(self) -> None:
        assert latest_verdicts([a_review(1, "approved", None)]) == {}


HEAD = "a" * 40


class TestWhichRoundOfApprovals:
    """What the round-up is claimed under. Issue #346.

    The commit alone was the key, so an approval taken back and given again without a push found
    it claimed and nobody was told.
    """

    def test_a_first_round_is_the_commit_alone(self) -> None:
        """The key every claim had before rounds were counted, so those claims still hold."""
        assert approval_round(HEAD, [a_review(1, "approved")]) == f"approved:{HEAD}"

    def test_another_approval_with_nothing_taken_back_is_the_same_round(self) -> None:
        once = [a_review(1, "approved")]

        assert approval_round(HEAD, [*once, a_review(2, "approved")]) == approval_round(HEAD, once)

    @pytest.mark.parametrize("state", ["dismissed", "changes_requested"])
    def test_an_approval_lost_starts_another(self, state: str) -> None:
        found = approval_round(HEAD, [a_review(1, state), a_review(2, "approved")])

        assert found == f"approved:{HEAD}:1"

    def test_every_loss_starts_one_of_its_own(self) -> None:
        reviews = [
            a_review(1, "dismissed"),
            a_review(2, "changes_requested"),
            a_review(3, "dismissed", "alice"),
            a_review(4, "approved"),
        ]

        assert approval_round(HEAD, reviews) == f"approved:{HEAD}:3"

    @pytest.mark.parametrize("state", ["commented", "pending"])
    def test_a_review_that_is_no_verdict_starts_none(self, state: str) -> None:
        found = approval_round(HEAD, [a_review(1, "approved"), a_review(2, state)])

        assert found == f"approved:{HEAD}"

    def test_the_rest_api_spelling_is_counted(self) -> None:
        """The spelling this is always handed, since the reviews are read over REST."""
        found = approval_round(HEAD, [a_review(1, "DISMISSED"), a_review(2, "APPROVED")])

        assert found == f"approved:{HEAD}:1"

    def test_an_account_deleted_since_does_not_bring_an_old_round_back(self) -> None:
        """Its review stays on GitHub's list with nobody on it. Left out of the count, it would
        take the key back to one already claimed, and the round would go unsaid."""
        before = [a_review(1, "changes_requested", "alice"), a_review(2, "approved")]
        since = [a_review(1, "changes_requested", None), a_review(2, "approved")]

        assert approval_round(HEAD, since) == approval_round(HEAD, before)

    def test_another_commit_is_another_round(self) -> None:
        reviews = [a_review(1, "dismissed"), a_review(2, "approved")]

        assert approval_round("b" * 40, reviews) != approval_round(HEAD, reviews)

    def test_the_key_fits_where_it_is_kept(self) -> None:
        many = [a_review(number, "dismissed") for number in range(10_000)]

        column = MirroredNote.__table__.c.note_key.type
        assert isinstance(column, String) and column.length is not None
        assert len(approval_round(HEAD, many)) <= column.length
