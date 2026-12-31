"""What a delivery is about, which is what keeps the deliveries about one thing in order. #215.

Every event one item can arrive on has to give the same answer, or two workers could each take
one and finish them the wrong way round.
"""

from __future__ import annotations

from typing import Any

import pytest

from shannon.github.webhooks.events import SUPPORTED_EVENTS
from shannon.github.webhooks.subjects import subject_of
from tests.support import github_payloads as payloads

pytestmark = pytest.mark.unit

A_PULL_REQUEST = f"item:{payloads.REPO_ID}#7"
AN_ISSUE = f"item:{payloads.REPO_ID}#12"


def installed(**overrides: Any) -> dict[str, Any]:
    installation: dict[str, Any] = {"id": 42, "account": {"login": "Octocat", "id": 583231}}
    return {"action": "created", "installation": installation | overrides}


SUBJECTS = {
    "pull_request": (payloads.pull_request_event(), A_PULL_REQUEST),
    "pull_request_review": (payloads.pull_request_review_event(), A_PULL_REQUEST),
    "pull_request_review_comment": (payloads.pull_request_review_comment_event(), A_PULL_REQUEST),
    "check_suite": (payloads.check_suite_event(), A_PULL_REQUEST),
    "issues": (payloads.issue_event(), AN_ISSUE),
    "issue_comment": (payloads.issue_comment_event(), AN_ISSUE),
    "installation": (installed(), "account:octocat"),
    "installation_repositories": (installed(), "account:octocat"),
}


@pytest.mark.parametrize("event", SUPPORTED_EVENTS)
def test_every_event_the_bot_acts_on_says_what_it_is_about(event: str) -> None:
    """Over `SUPPORTED_EVENTS`, so an event added there without a subject fails here."""
    payload, subject = SUBJECTS[event]

    assert subject_of(event, payload) == subject


def test_a_comment_on_a_pull_request_is_about_the_pull_request() -> None:
    """GitHub sends it as a comment on an issue."""
    payload = payloads.issue_comment_event(on=payloads.pull_request_as_issue())

    assert subject_of("issue_comment", payload) == A_PULL_REQUEST


def test_the_same_number_in_another_repository_is_another_item() -> None:
    payload = payloads.pull_request_event() | {"repository": payloads.repository(id=999)}

    assert subject_of("pull_request", payload) == "item:999#7"


def test_a_renamed_repository_is_still_the_same_one() -> None:
    renamed = payloads.repository(name="other", full_name="somebody/other")

    assert (
        subject_of("pull_request", payloads.pull_request_event() | {"repository": renamed})
        == A_PULL_REQUEST
    )


@pytest.mark.parametrize("numbers", [(5, 7), (7, 5)])
def test_a_check_suite_that_heads_several_goes_with_the_newest(numbers: tuple[int, int]) -> None:
    """The one that may have been opened a moment ago, and that nothing is stored for yet."""
    assert subject_of("check_suite", payloads.check_suite_event(numbers=numbers)) == A_PULL_REQUEST


def test_a_reinstall_is_about_the_same_account() -> None:
    """It has a new installation id, and arrives beside the one that says the old is gone."""
    assert subject_of("installation", installed(id=43)) == "account:octocat"


@pytest.mark.parametrize(
    ("event", "payload"),
    [
        pytest.param("pull_request", {}, id="nothing"),
        pytest.param("pull_request", {"pull_request": {"number": 7}}, id="no-repository"),
        pytest.param(
            "issues", {"repository": {"id": "1"}, "issue": {"number": 7}}, id="an-id-of-text"
        ),
        pytest.param("issues", {"repository": {"id": 1}, "issue": {}}, id="no-number"),
        pytest.param("issues", {"repository": [1], "issue": 7}, id="nothing-is-an-object"),
        pytest.param("check_suite", payloads.check_suite_event(numbers=()), id="heads-nothing"),
        pytest.param("installation", {"installation": {"id": 42}}, id="no-account"),
    ],
)
def test_a_body_that_does_not_say_is_about_nothing(event: str, payload: dict[str, Any]) -> None:
    assert subject_of(event, payload) is None
