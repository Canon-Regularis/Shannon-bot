"""What a chain of pull requests stacked by hand tells its layers, and when. Issue #289.

Three things only: a layer is the bottom now, one below it closed, and the whole chain landed. It
never says one joined, moved or left, because each of those is an opening, a closing or a base
change that the thread shows already.
"""

from __future__ import annotations

from itertools import permutations

import pytest

from shannon.domain.stacks import Note, StackLayer, note_key
from tests.support.chains import Repo, chained, pull

pytestmark = pytest.mark.unit


def _three() -> Repo:
    return chained(pull(7), pull(8, "feat-7"), pull(9, "feat-8"))


class TestForming:
    def test_nobody_is_told(self) -> None:
        repo = Repo(pull(7), pull(8, "feat-7"))

        found = repo.deliver(8, "opened")

        assert found.writes
        assert not found.lines
        assert not found.notes


class TestTheBottom:
    def test_the_lowest_open_layer_is_told_once_all_below_it_merged(self) -> None:
        repo = _three()
        repo.set(7, state="merged")

        repo.deliver(7, "closed")
        repo.set(8, base_ref="main")
        repo.deliver(8, "edited")

        assert repo.told == [(8, Note.BOTTOM, 7, 0)]

    def test_any_layer_s_delivery_says_it(self) -> None:
        """#7's own failed after its row was written, and #9 is pushed to before the retry."""
        repo = _three()
        repo.set(7, state="merged")

        repo.deliver(9)

        assert repo.told == [(8, Note.BOTTOM, 7, 0)]

    def test_a_delivery_of_another_chain_does_not(self) -> None:
        repo = _three()
        repo.rows[20] = pull(20)
        repo.set(7, state="merged")

        assert not repo.plan(20).notes

    def test_nobody_is_told_above_a_closed_layer(self) -> None:
        repo = _three()
        repo.set(7, state="closed")

        repo.deliver(7, "closed")

        assert Note.BOTTOM not in [note for _, note, _, _ in repo.told]

    def test_nobody_is_told_while_an_open_layer_is_below(self) -> None:
        repo = _three()
        repo.rows[10] = pull(10, "feat-7")
        repo.set(8, state="merged")

        repo.deliver(8, "closed")

        assert repo.told == []

    @pytest.mark.parametrize("native", [True, False])
    def test_nobody_is_told_while_the_branch_below_is_an_open_pull_request_s(
        self, native: bool
    ) -> None:
        """#8 was moved onto #6 and merged into it before that link was made."""
        repo = chained(pull(8), pull(9, "feat-8"))
        repo.rows[6] = pull(6, chain=(42, 1, 1) if native else None, native=native)
        repo.set(8, state="merged", base_ref="feat-6")

        repo.deliver(8, "closed")

        assert repo.told == []

        repo.set(6, state="merged")
        repo.deliver(9)

        assert repo.told == [(9, Note.BOTTOM, 8 if native else 6, 0)]

    @pytest.mark.parametrize("native", [True, False])
    def test_its_own_merge_does_not_make_the_branch_below_one_in_use(self, native: bool) -> None:
        """#7 went into open #9's branch, and has the lower number of the two."""
        repo = chained(pull(7), pull(8, "feat-7"))
        repo.rows[9] = pull(9, chain=(42, 1, 1) if native else None, native=native, merged_before=1)
        repo.set(7, state="merged", base_ref="feat-9")

        repo.deliver(7, "closed")

        assert repo.told == []

    def test_nor_do_two_of_its_own(self) -> None:
        """#7 and then #8 went into the branch of #20, which is in a GitHub stack."""
        repo = chained(pull(7), pull(8, "feat-7"), pull(9, "feat-8"))
        repo.rows[20] = pull(20, chain=(42, 1, 1), native=True, merged_before=2)
        repo.set(7, state="merged", base_ref="feat-20")
        repo.set(8, state="merged", base_ref="feat-20")

        repo.deliver(8, "closed")

        assert repo.told == []

    def test_nor_does_one_of_the_line_beside_it(self) -> None:
        """#2 went into #20's branch too, and keeps the place on it while #5 is on #2."""
        repo = chained(pull(20), pull(2, "feat-20"), pull(5, "feat-2"))
        repo.rows |= {3: pull(3, "feat-20"), 4: pull(4, "feat-3")}
        repo.deliver(4, "opened")
        repo.set(2, state="merged")
        repo.set(3, state="merged")
        repo.set(20, merged_before=2)

        repo.deliver(3, "closed")

        assert repo.chains() == {3: [3, 4], 20: [20, 2, 5]}
        assert repo.told == []

    @pytest.mark.parametrize(
        "newer",
        [
            pull(30, "release", head="feat-6", state="merged"),
            pull(30, "release", head="feat-6", merged_before=2),
        ],
        ids=["merged", "open, with work landed before it"],
    )
    def test_nobody_is_told_while_one_open_pull_request_from_the_branch_is_below(
        self, newer: StackLayer
    ) -> None:
        """#8 went into the branch of #6. A newer pull request from it changes nothing."""
        repo = chained(pull(8), pull(9, "feat-8"))
        repo.rows |= {6: pull(6, names_stack=True), 30: newer}
        repo.set(8, state="merged", base_ref="feat-6")

        repo.deliver(8, "closed")

        assert repo.told == []

    def test_nobody_is_told_above_a_merged_layer_with_a_closed_one_below(self) -> None:
        repo = _three()
        repo.set(8, state="merged")
        repo.deliver(8, "closed")
        repo.set(9, base_ref="feat-7")
        repo.deliver(9, "edited")
        repo.set(7, state="closed")

        repo.deliver(7, "closed")

        assert repo.told == [(9, Note.BLOCKED, 7, 7)]

    def test_a_long_lived_branch_does_not_stop_it(self) -> None:
        """With a release pull request always open, nobody on `develop` would ever be told."""
        repo = chained(pull(7, "develop"), pull(8, "feat-7"))
        repo.rows[50] = pull(50, head="develop", merged_before=2)
        repo.set(7, state="merged")

        repo.deliver(7, "closed")

        assert repo.told == [(8, Note.BOTTOM, 7, 0)]

    @pytest.mark.parametrize(
        "middle",
        ["open", "merged"],
        ids=["an open layer on it too", "a layer merged into the one below"],
    )
    def test_only_the_layers_that_went_in_are_not_counted(self, middle: str) -> None:
        """Another pull request went into #11's branch before it, so it is one in use. A layer of
        the line that did not go in there is no reason to think otherwise."""
        repo = chained(pull(7), pull(8, "feat-7"), pull(9, "feat-8"))
        repo.rows[11] = pull(11, merged_before=2)
        repo.set(8, state=middle, base_ref="feat-11" if middle == "open" else "feat-7")
        repo.set(7, state="merged", base_ref="feat-11")

        repo.deliver(7, "closed")

        assert [(told, note) for told, note, _, _ in repo.told] == [
            (8 if middle == "open" else 9, Note.BOTTOM)
        ]

    def test_a_branch_nobody_opened_a_pull_request_from_does_not_stop_it(self) -> None:
        repo = chained(pull(7, "develop"), pull(8, "feat-7"))
        repo.set(7, state="merged")

        repo.deliver(7, "closed")

        assert repo.told == [(8, Note.BOTTOM, 7, 0)]

    def test_a_release_opened_before_the_chain_does_not_stop_it(self) -> None:
        """#6 is older than #7, so #7 is not one of the merges it had before it."""
        repo = chained(pull(7, "develop"), pull(8, "feat-7"))
        repo.rows[6] = pull(6, head="develop", merged_before=1)
        repo.set(7, state="merged")

        repo.deliver(7, "closed")

        assert repo.told == [(8, Note.BOTTOM, 7, 0)]

    @pytest.mark.parametrize(
        ("last", "told"),
        [("closed", []), ("merged", [(4, Note.BOTTOM, 3, 0)])],
    )
    def test_nobody_is_told_on_the_branch_of_one_that_closed(
        self, last: str, told: list[tuple[int, Note, int, int]]
    ) -> None:
        """#3 went into #1's branch while #2 had the place on it, and then #1 finished as well.
        #4 is on that branch now. An older pull request from it does not count."""
        repo = Repo(
            pull(1, state=last),
            pull(3, "feat-1", state="merged", chain=(3, 1, 2)),
            pull(4, "feat-1", chain=(3, 2, 2)),
        )
        repo.rows[0] = pull(0, head="feat-1", state="closed" if last == "merged" else "merged")

        repo.deliver(4)

        assert repo.told == told

    def test_an_open_pull_request_from_the_default_branch_does_not_stop_it(self) -> None:
        """#20 brings `main` into #7's branch."""
        repo = chained(pull(7), pull(8, "feat-7"))
        repo.rows[20] = pull(20, "feat-7", head="main", merged_before=1)
        repo.set(7, state="merged")

        repo.deliver(7, "closed")

        assert repo.told == [(8, Note.BOTTOM, 7, 0)]

    def test_nobody_is_told_where_the_branch_below_is_not_known(self) -> None:
        repo = _three()
        repo.set(7, state="merged", base_ref="")

        assert not repo.deliver(7, "closed").notes

    def test_new_work_put_under_it_makes_it_the_bottom_again(self) -> None:
        repo = _three()
        repo.set(7, state="merged")
        repo.deliver(7, "closed")
        repo.rows[12] = pull(12)
        repo.set(8, base_ref="feat-12")
        repo.deliver(8, "edited")
        repo.set(12, state="merged")

        repo.deliver(12, "closed")

        assert [(told, note) for told, note, _, _ in repo.told] == [
            (8, Note.BOTTOM),
            (8, Note.BOTTOM),
        ]


class TestBlocked:
    def test_every_open_layer_above_the_closed_one_is_told(self) -> None:
        repo = _three()
        repo.set(7, state="closed")

        repo.deliver(7, "closed")

        assert repo.told == [(8, Note.BLOCKED, 7, 7), (9, Note.BLOCKED, 7, 7)]

    def test_a_layer_below_or_already_merged_is_not(self) -> None:
        repo = chained(pull(7), pull(8, "feat-7"), pull(9, "feat-8"), pull(10, "feat-9"))
        repo.set(9, state="merged")
        repo.set(8, state="closed")

        repo.deliver(8, "closed")

        assert repo.told == [(10, Note.BLOCKED, 7, 8)]

    def test_each_close_is_told(self) -> None:
        repo = _three()
        for action, state in (("closed", "closed"), ("reopened", "open"), ("closed", "closed")):
            repo.set(8, state=state)
            repo.deliver(8, action)

        assert repo.told == [(9, Note.BLOCKED, 7, 8)] * 2

    def test_a_close_taken_after_the_reopen_is_not(self) -> None:
        assert not _three().plan(8, "closed").notes

    def test_a_closed_layer_edited_later_is_not_a_close(self) -> None:
        repo = _three()
        repo.set(8, state="closed")

        assert not repo.plan(8, "edited").notes


class TestLanded:
    def test_every_layer_is_told_once_the_last_merged(self) -> None:
        """With another chain still open beside it, as a busy repository has."""
        repo = chained(pull(7), pull(8, "feat-7"), pull(9, "feat-8"), pull(20), pull(21, "feat-20"))
        for number in (7, 8, 9):
            repo.set(number, state="merged", base_ref="main")
            repo.deliver(number, "closed")

        landed = [told for told, note, _, _ in repo.told if note is Note.LANDED]
        assert landed == [7, 8, 9]

    def test_the_branch_it_landed_on_is_named(self) -> None:
        repo = chained(pull(7, "develop"), pull(8, "feat-7"))
        repo.set(7, state="merged")
        repo.set(8, state="merged", base_ref="develop")

        assert {note.into for note in repo.plan(8, "closed").notes} == {"develop"}

    @pytest.mark.parametrize("order", list(permutations((7, 8, 9))))
    def test_told_once_each_at_most_whatever_order_a_landing_comes_in(
        self, order: tuple[int, ...]
    ) -> None:
        repo = _three()
        for number in order:
            repo.set(number, state="merged", base_ref="main")
            repo.deliver(number, "closed")

        landed = [told for told, note, _, _ in repo.told if note is Note.LANDED]
        assert len(landed) == len(set(landed))
        assert len(landed) != 1

    def test_not_from_the_top_down(self) -> None:
        """Each layer went into the one below, and each step was told."""
        repo = _three()
        for number in (9, 8, 7):
            repo.set(number, state="merged")
            repo.deliver(number, "closed")

        assert repo.told == []

    def test_not_a_layer_merged_into_a_branch_that_had_landed(self) -> None:
        repo = chained(pull(7), pull(8, "feat-7"))
        repo.set(7, state="merged")
        repo.set(8, state="merged")

        assert not repo.plan(8, "closed").notes

    def test_not_with_a_layer_closed(self) -> None:
        repo = _three()
        repo.set(7, state="closed")
        repo.set(8, state="merged", base_ref="main")
        repo.set(9, state="merged", base_ref="main")

        assert not repo.plan(9, "closed").notes

    def test_not_on_a_later_edit(self) -> None:
        repo = chained(pull(7), pull(8, "feat-7"))
        repo.set(7, state="merged")
        repo.set(8, state="merged", base_ref="main")

        assert not repo.plan(8, "edited").notes

    def test_not_one_that_was_in_no_chain(self) -> None:
        assert not Repo(pull(7, state="merged")).plan(7, "closed").notes

    def test_not_one_in_a_github_stack(self) -> None:
        layers = (
            pull(7, state="merged", chain=(42, 1, 2), native=True),
            pull(8, state="merged", chain=(42, 2, 2), native=True),
        )

        assert not Repo(*layers).plan(8, "closed").notes

    def test_one_layer_left_behind_has_not_landed_as_a_chain(self) -> None:
        """#8 went elsewhere after #7 merged, and #7's close is delivered again."""
        repo = Repo(pull(7, state="merged", chain=(7, 1, 2)), pull(8, "feat-20"))

        assert not repo.deliver(7, "closed").notes


class TestTheKeys:
    def test_a_chain_and_a_stack_of_the_same_number_are_two_things(self) -> None:
        assert note_key(Note.LANDED, 7) == "stack-landed:n7"
        assert note_key(Note.LANDED, 7, native=False) == "stack-landed:c7"

    def test_each_note_s(self) -> None:
        repo = _three()
        repo.set(7, state="merged")
        bottom = repo.plan(7, "closed").notes
        repo.set(8, state="closed")
        blocked = repo.plan(8, "closed").notes

        assert [note.key for note in bottom] == ["stack-bottom:c7"]
        assert [note.key for note in blocked] == ["stack-blocked:c7:8:d1"]
