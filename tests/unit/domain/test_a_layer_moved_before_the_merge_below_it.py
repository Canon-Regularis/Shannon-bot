"""A layer GitHub moved before the merge below it was worked through. Issue #347.

`#9` merges and its branch is deleted, so GitHub sends `closed` for `#9` and `edited` for the layer
on it, which now targets what `#9` went into. The two are worked through in whatever order they get
there. Until the `closed` is, the rows read as if somebody had moved that layer off an open pull
request, and the chain below it read as landed while it was still open.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from itertools import permutations

import pytest

from shannon.domain.chains import in_doubt
from shannon.domain.stacks import Note
from tests.support.chains import Repo, chained, pull

pytestmark = pytest.mark.unit

# What a delivery writes on the row, and what it is.
Step = tuple[int, str, dict[str, object]]


def _closed(number: int, into: str) -> Step:
    return number, "closed", {"state": "merged", "base_ref": into}


def _moved(number: int, onto: str) -> Step:
    return number, "edited", {"base_ref": onto}


def _three() -> Repo:
    return chained(pull(7), pull(9, "feat-7"), pull(11, "feat-9"))


def _orders(*steps: Step) -> Iterable[Sequence[Step]]:
    """Every order they can count in: the sync turns away one that is older than its row."""
    for order in permutations(steps):
        if all(
            [step for step in order if step[0] == number]
            == [step for step in steps if step[0] == number]
            for number in {step[0] for step in steps}
        ):
            yield order


def _run(
    steps: Sequence[Step], *, make: Callable[[], Repo] = _three, merged: dict[int, str]
) -> Repo:
    """The deliveries in this order, all of it having happened on GitHub already."""
    repo = make()
    repo.merged = merged
    for number, action, fields in steps:
        repo.set(number, **fields)
        repo.deliver(number, action)
    return repo


def _landed(repo: Repo) -> list[int]:
    return [told for told, note, _, _ in repo.told if note is Note.LANDED]


class TestTheOrder:
    def test_the_move_before_the_merge_leaves_what_the_other_order_does(self) -> None:
        steps = [_closed(7, "main"), _moved(9, "main"), _closed(9, "main"), _moved(11, "main")]
        merged = {7: "main", 9: "main"}
        expected = _run(steps, merged=merged)

        found = _run([*steps[:2], steps[3], steps[2]], merged=merged)

        assert found.chains() == expected.chains() == {7: [7, 9, 11]}
        assert found.told == expected.told
        assert not _landed(found)
        assert (found.asked, expected.asked) == ([9], [])

    @pytest.mark.parametrize("trunk", ["main", "develop"])
    def test_every_order_of_a_landing_ends_the_same(self, trunk: str) -> None:
        """`#11` is still open at the end, so no order may say the chain landed."""
        steps = [_closed(7, trunk), _moved(9, trunk), _closed(9, trunk), _moved(11, trunk)]
        orders = list(_orders(*steps))
        assert len(orders) == 12

        for order in orders:
            repo = _run(
                order,
                make=lambda: chained(pull(7, trunk), pull(9, "feat-7"), pull(11, "feat-9")),
                merged={7: trunk, 9: trunk},
            )

            assert repo.chains() == {7: [7, 9, 11]}, order
            assert not _landed(repo), order
            assert [line[:2] for line in repo.told].count((11, Note.BOTTOM)) == 1, order

    def test_every_order_with_the_last_merge_too_tells_every_layer_once(self) -> None:
        steps = [
            _closed(7, "main"),
            _moved(9, "main"),
            _closed(9, "main"),
            _moved(11, "main"),
            _closed(11, "main"),
        ]
        orders = list(_orders(*steps))
        assert len(orders) == 30

        for order in orders:
            repo = _run(order, merged={7: "main", 9: "main", 11: "main"})

            assert repo.chains() == {7: [7, 9, 11]}, order
            assert sorted(_landed(repo)) == [7, 9, 11], order

    def test_every_order_with_the_middle_merged_into_the_bottom_first(self) -> None:
        """`#9` went into `feat-7` and `#7` into `main`, so `#11` was moved twice. The one below it
        that its row does not match has merged, and the one to ask about is further down."""
        steps = [
            _closed(9, "feat-7"),
            _moved(11, "feat-7"),
            _closed(7, "main"),
            _moved(11, "main"),
        ]

        for order in _orders(*steps):
            repo = _run(order, merged={9: "feat-7", 7: "main"})

            assert repo.chains() == {7: [7, 11]}, order
            assert not _landed(repo), order

    def test_two_merges_still_on_their_way_are_both_asked_about(self) -> None:
        repo = _run([_moved(11, "main")], merged={7: "main", 9: "main"})

        assert repo.asked == [9, 7]
        assert repo.chains() == {7: [7, 9, 11]}

    def test_a_layer_somebody_moved_leaves_and_is_asked_about_once(self) -> None:
        repo = _run([_moved(11, "main")], merged={})
        assert repo.chains() == {7: [7, 9]}

        repo.deliver(11)

        assert repo.asked == [9]

    def test_so_does_one_moved_elsewhere_after_the_merge(self) -> None:
        repo = _run([_moved(11, "feat-20")], merged={9: "main"})

        assert 11 not in repo.chains().get(7, [])


class TestWhoIsInDoubt:
    def test_the_open_layer_under_one_that_left_its_branch(self) -> None:
        repo = _three()
        repo.set(11, base_ref="main")

        assert in_doubt(repo.rows) == [9]

    def test_each_of_several_chains_has_its_own(self) -> None:
        repo = chained(pull(7), pull(8, "feat-7"), pull(20), pull(21, "feat-20"))
        repo.set(8, base_ref="main")
        repo.set(21, base_ref="main")

        assert in_doubt(repo.rows) == [7, 20]

    def test_the_one_under_a_layer_that_has_merged_since(self) -> None:
        repo = _three()
        repo.set(11, state="merged", base_ref="main")

        assert in_doubt(repo.rows) == [9]

    def test_the_one_further_down_where_the_nearest_has_merged_elsewhere(self) -> None:
        repo = _three()
        repo.set(9, state="merged")
        repo.set(11, base_ref="main")

        assert in_doubt(repo.rows) == [7]

    @pytest.mark.parametrize(
        "repo",
        [
            pytest.param(_three(), id="as opened"),
            pytest.param(Repo(pull(7), pull(9, "main")), id="in no chain"),
            pytest.param(
                chained(pull(7), pull(8, "feat-7"), pull(9, "feat-7"), pull(10, "feat-8")),
                id="a fork",
            ),
        ],
    )
    def test_nobody(self, repo: Repo) -> None:
        assert in_doubt(repo.rows) == []

    def test_nobody_in_a_landing_in_its_own_order(self) -> None:
        repo = _run(
            [_closed(7, "main"), _moved(9, "main"), _closed(9, "main"), _moved(11, "main")],
            merged={},
        )

        assert repo.asked == []

    def test_nobody_in_one_merged_from_the_top_down(self) -> None:
        steps = [_closed(11, "feat-9"), _closed(9, "feat-7"), _closed(7, "main")]

        assert _run(steps, merged={}).asked == []

    def test_nobody_where_the_merged_branch_was_kept(self) -> None:
        repo = _three()
        repo.set(9, state="merged")

        assert in_doubt(repo.rows) == []

    def test_nobody_under_a_layer_whose_base_is_not_known(self) -> None:
        repo = _three()
        repo.set(11, base_ref="")

        assert in_doubt(repo.rows) == []

    def test_nobody_in_a_stack_github_keeps(self) -> None:
        rows = [
            pull(7, chain=(42, 1, 2), native=True),
            pull(9, "main", chain=(42, 2, 2), native=True),
        ]

        assert in_doubt(Repo(*rows).rows) == []

    def test_nobody_while_github_makes_a_stack_of_the_chain(self) -> None:
        """The middle one's delivery names the stack first. Nobody moved, so there is no doubt."""
        repo = _three()
        repo.set(9, names_stack=True)

        assert in_doubt(repo.rows) == []

    def test_nobody_in_a_chain_that_is_finished(self) -> None:
        rows = [
            pull(7, state="merged", chain=(7, 1, 2)),
            pull(9, "develop", state="merged", chain=(7, 2, 2)),
        ]

        assert in_doubt(Repo(*rows).rows) == []
