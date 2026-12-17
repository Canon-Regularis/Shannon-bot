"""Which label a delivery moved, read off the delivery rather than worked out.

The metadata block lists every label an item has and is rewritten on every event, so nothing
needed to know which one changed until the thread had to say so out loud. GitHub already knows:
it sends one delivery per label and names that label at the top level.
"""

from __future__ import annotations

import pytest

from shannon.domain.enums import Priority, Status
from shannon.github.labels import own_column, status_label
from shannon.github.webhooks.labels import LABEL_ACTIONS, parse_label_move

# Every status label, in today's spelling and the one before issue #246.
STATUS_NAMES = [
    *(status_label(own_column(status)).name for status in Status),
    *(status.value for status in Status),
]

pytestmark = pytest.mark.unit


def a_delivery(name: str = "bug") -> dict:
    return {"label": {"name": name, "color": "d73a4a"}, "issue": {"number": 7}}


def test_a_label_going_on_is_read_as_added() -> None:
    move = parse_label_move("labeled", a_delivery("high priority"))

    assert move is not None
    assert move.name == "high priority"
    assert move.added is True


def test_a_label_coming_off_is_read_as_removed() -> None:
    move = parse_label_move("unlabeled", a_delivery("high priority"))

    assert move is not None
    assert move.added is False


def test_the_two_actions_that_name_a_label_are_the_only_ones_read() -> None:
    """Every other action carries the whole label list and nothing about what changed, so there
    is no move in it to announce. `opened` on an item created with four labels is the case: the
    delivery lists all four and names none of them as having moved. GitHub sends the moves
    separately, as four more deliveries arriving in the same second."""
    assert set(LABEL_ACTIONS) == {"labeled", "unlabeled"}
    for action in ("opened", "edited", "closed", "reopened", "assigned", "unassigned"):
        assert parse_label_move(action, a_delivery()) is None, action


@pytest.mark.parametrize(
    "label",
    [None, "bug", [], {}, {"name": ""}, {"name": 7}, {"color": "d73a4a"}],
    ids=["missing", "a string", "a list", "empty", "empty name", "a number", "no name"],
)
def test_a_delivery_that_says_nothing_usable_about_a_label_is_not_announced(label: object) -> None:
    """None rather than raising, because this decides whether to say something and nothing else.
    The item sync still handles the delivery in full; only the line is lost."""
    payload: dict[str, object] = {"issue": {"number": 7}}
    if label is not None:
        payload["label"] = label

    assert parse_label_move("labeled", payload) is None


class TestWhatTheLabelMeans:
    """Classified where the move is built, so nothing downstream has to ask twice and get a
    different answer from the one the delivery was read with."""

    @pytest.mark.parametrize("name", ["priority: High", "HIGH"])
    def test_our_own_spelling_of_a_priority_is_carried_as_one(self, name: str) -> None:
        """Today's, and the one before issue #246."""
        move = parse_label_move("labeled", a_delivery(name))

        assert move is not None
        assert move.priority is Priority.HIGH
        assert not move.is_status

    @pytest.mark.parametrize(
        ("name", "level"),
        [
            ("urgent", Priority.HIGH),
            ("critical", Priority.HIGH),
            ("priority: medium", Priority.MEDIUM),
            ("p-low", Priority.LOW),
            ("HIGH_PRIORITY", Priority.HIGH),
        ],
    )
    def test_whatever_the_repository_already_spells_it_is_read_as_one(
        self, name: str, level: Priority
    ) -> None:
        """Priority has been read off whatever spelling a repository uses since MVP 2, and the
        line announcing one has to agree with the `Priority:` field above it or the two say
        different things about the same label."""
        move = parse_label_move("labeled", a_delivery(name))

        assert move is not None
        assert move.priority is level

    def test_a_priority_coming_off_still_says_which_one(self) -> None:
        """Read off the name, which does not change with the direction. A line about a cleared
        priority has to know it is about a priority before it can say so."""
        move = parse_label_move("unlabeled", a_delivery("urgent"))

        assert move is not None
        assert move.priority is Priority.HIGH
        assert move.added is False

    @pytest.mark.parametrize("name", STATUS_NAMES)
    def test_each_status_is_carried_as_one(self, name: str) -> None:
        move = parse_label_move("labeled", a_delivery(name))

        assert move is not None
        assert move.is_status
        assert move.priority is Priority.UNSET

    def test_a_column_this_bot_has_no_status_for_is_a_status_all_the_same(self) -> None:
        """Issue #246: `/status Ready To Merge` writes this, and the line says a status was set."""
        move = parse_label_move("labeled", a_delivery("status: Ready To Merge"))

        assert move is not None
        assert move.is_status

    def test_an_ordinary_label_is_neither(self) -> None:
        move = parse_label_move("labeled", a_delivery("good first issue"))

        assert move is not None
        assert move.priority is Priority.UNSET
        assert not move.is_status

    @pytest.mark.parametrize("name", [*STATUS_NAMES, "status: High priority"])
    def test_the_two_groups_cannot_both_claim_a_label(self, name: str) -> None:
        """The renderer tests one group and then the other, so this says that order is a
        formality rather than a precedence rule nobody wrote down. Numbered priority schemes are
        deliberately unread, which is what keeps a `P1` out of both groups as well. A column
        called `High priority` is a status label and only that."""
        move = parse_label_move("labeled", a_delivery(name))

        assert move is not None
        assert move.priority is Priority.UNSET, f"{name} was read as a priority too"
