"""Which pull requests stacked by hand make a chain, and what it is called. Issue #289.

GitHub keeps no list of a chain, so it is worked out from the branches on the rows alone. Worked
out wrongly it does more than draw a wrong row: a layer is told that nothing open is below it.
"""

from __future__ import annotations

from itertools import permutations

import pytest

from shannon.domain.stacks import Place
from tests.support.chains import Repo, chained, pull, written

pytestmark = pytest.mark.unit


class TestFindingOne:
    def test_a_pull_request_on_another_s_branch_stands_on_it(self) -> None:
        repo = chained(pull(7), pull(8, "feat-7"))

        assert repo.chains() == {7: [7, 8]}
        assert repo.rows[8].place == Place(7, 2, 2, native=False)

    @pytest.mark.parametrize("order", list(permutations((7, 8, 9))))
    def test_three_layers_are_one_chain_in_whatever_order_they_come(
        self, order: tuple[int, ...]
    ) -> None:
        every = {7: pull(7), 8: pull(8, "feat-7"), 9: pull(9, "feat-8")}
        repo = Repo()
        for number in order:
            repo.rows[number] = every[number]
            repo.deliver(number, "opened")

        assert repo.chains() == {7: [7, 8, 9]}

    def test_it_is_found_whoever_s_delivery_it_is(self) -> None:
        """A link learned by a label or a `/refresh` is written by the next delivery of any pull
        request, one in no chain included."""
        repo = Repo(pull(7), pull(8, "feat-7"), pull(20))

        repo.deliver(20)

        assert repo.chains() == {7: [7, 8]}

    def test_the_numbers_need_not_rise(self) -> None:
        repo = chained(pull(9), pull(7, "feat-9"))

        assert repo.chains() == {9: [9, 7]}

    def test_planning_again_writes_nothing(self) -> None:
        repo = chained(pull(7), pull(8, "feat-7"), pull(9, "feat-8"))

        assert repo.plan(8).empty

    def test_one_on_its_own_is_no_chain(self) -> None:
        assert Repo(pull(7), pull(8)).plan(7).empty

    def test_a_pull_request_whose_base_is_not_known_stands_on_nothing(self) -> None:
        assert Repo(pull(7, head=""), pull(8, "")).plan(8).empty

    def test_the_default_branch_is_nobody_s(self) -> None:
        """`main` into `production` is open for weeks in some repositories, and everything else
        targets `main`."""
        assert Repo(pull(7, "production", head="main"), pull(8)).plan(8).empty

    def test_a_layer_in_a_new_thread_has_the_whole_chain_redrawn(self) -> None:
        repo = chained(pull(7), pull(8, "feat-7"), pull(9, "feat-8"))
        repo.set(8, thread_id=1)

        assert written(repo.plan(7)) == [7, 8, 9]

    def test_two_on_each_other_s_branches_are_no_chain(self) -> None:
        assert Repo(pull(7, "feat-8"), pull(8, "feat-7"), pull(9)).plan(9).empty

    def test_one_on_a_loop_stands_on_the_layer_it_targets_and_no_further(self) -> None:
        """And stays so: read as a chain once and as a loop the next time, every delivery in the
        repository would redraw all three."""
        repo = chained(pull(7, "feat-8"), pull(8, "feat-7"), pull(9, "feat-8"))

        assert repo.chains() == {8: [8, 9]}
        assert repo.plan(9).empty

    def test_a_loop_that_forms_in_a_chain_is_let_go_of(self) -> None:
        repo = chained(pull(7), pull(8, "feat-7"))
        repo.set(7, base_ref="feat-8")

        repo.deliver(7, "edited")

        assert repo.chains() == {}


class TestSeveralOnOneBranch:
    def test_two_new_ones_are_neither_placed(self) -> None:
        assert Repo(pull(7), pull(8, "feat-7"), pull(10, "feat-7")).plan(10).empty

    def test_the_one_in_the_chain_keeps_the_place(self) -> None:
        repo = chained(pull(7), pull(8, "feat-7"))
        repo.rows[6] = pull(6, "feat-7")

        assert repo.plan(6, "opened").empty

    def test_of_two_in_the_chain_the_nearer_keeps_the_place(self) -> None:
        """#9 is moved down beside #8, which never moved."""
        repo = chained(pull(7), pull(8, "feat-7"), pull(9, "feat-8"))
        repo.set(9, base_ref="feat-7")

        repo.deliver(9, "edited")

        assert repo.chains() == {7: [7, 8]}
        assert repo.rows[9].place is None

    def test_the_one_waiting_can_have_a_chain_of_its_own_above_it(self) -> None:
        repo = chained(pull(7), pull(8, "feat-7"))
        repo.rows[10] = pull(10, "feat-7")
        repo.rows[11] = pull(11, "feat-10")

        repo.deliver(11, "opened")

        assert repo.chains() == {7: [7, 8], 10: [10, 11]}

    def test_the_one_waiting_takes_a_place_that_is_given_up(self) -> None:
        repo = chained(pull(7), pull(8, "feat-7"))
        repo.rows[10] = pull(10, "feat-7")
        repo.set(8, state="closed")

        repo.deliver(8, "closed")

        assert repo.chains() == {7: [7, 10]}
        assert repo.rows[8].place is None

    @pytest.mark.parametrize("state", ["merged", "closed"])
    def test_the_one_waiting_does_not_take_the_place_of_a_finished_layer_another_stands_on(
        self, state: str
    ) -> None:
        """Attached as they were found, #10 would take #7 before #8 was reached through #9."""
        repo = chained(pull(7), pull(8, "feat-7"), pull(9, "feat-8"))
        repo.rows[10] = pull(10, "feat-7")
        repo.set(8, state=state)

        repo.deliver(8, "closed")

        assert repo.chains() == {7: [7, 8, 9]}

    def test_a_branch_two_open_pull_requests_share_is_neither_s(self) -> None:
        rows = pull(7, head="shared"), pull(70, "release", head="shared"), pull(8, "shared")

        assert Repo(*rows).plan(8).empty

    def test_one_of_the_two_in_a_github_stack_counts(self) -> None:
        rows = (
            pull(7, head="shared", chain=(42, 1, 2), native=True),
            pull(70, "release", head="shared"),
            pull(8, "shared"),
        )

        assert Repo(*rows).plan(8).empty

    def test_one_written_down_above_it_is_not_what_it_stands_on(self) -> None:
        """#4 and #1 share a branch. Once #4 is in a chain with #3, taking it for the owner of the
        branch #3 targets would make a loop of the two, and the next delivery a chain again."""
        repo = chained(
            pull(1, names_stack=True), pull(3, "feat-1"), pull(4, "feat-3", head="feat-1")
        )

        assert repo.chains() == {3: [3, 4]}
        assert repo.plan(3).empty

    def test_the_open_layer_it_is_on_comes_before_a_merged_one_further_down(self) -> None:
        """#2 merged into `shared` once, and #4 is from it now. #6 targets it and is on #4."""
        repo = chained(
            pull(2, "shared", state="merged", chain=(2, 1, 3)),
            pull(3, "shared", chain=(2, 2, 3)),
            pull(4, "feat-3", head="shared", chain=(2, 3, 3)),
            pull(6, "shared"),
        )

        assert repo.chains() == {2: [2, 3, 4, 6]}
        assert repo.plan(6).empty

    def test_a_second_owner_does_not_break_a_link_already_made(self) -> None:
        repo = chained(pull(7, head="shared"), pull(8, "shared"))
        repo.rows[70] = pull(70, "release", head="shared")

        assert repo.plan(70, "opened").empty

    @pytest.mark.parametrize("last", ["merged", "closed"])
    def test_a_line_that_waited_takes_the_place_though_its_bottom_merged(self, last: str) -> None:
        """#3 waited beside #2 and went into #1's branch, and GitHub moved #4 there. Once #2 is
        finished too, #4 is on #1 alone, and has to hear what becomes of it."""
        repo = chained(pull(1), pull(2, "feat-1"))
        repo.rows |= {3: pull(3, "feat-1"), 4: pull(4, "feat-3")}
        repo.deliver(4, "opened")
        repo.set(3, state="merged")
        repo.set(4, base_ref="feat-1")
        repo.deliver(3, "closed")
        assert repo.chains() == {1: [1, 2], 3: [3, 4]}

        repo.set(2, state=last)
        repo.deliver(2, "closed")

        assert repo.chains()[1] == [1, 3, 4]
        assert repo.plan(4).empty
        repo.set(1, state="closed")
        assert [note.about for note in repo.deliver(1, "closed").notes] == [1]

    @pytest.mark.parametrize("last", ["merged", "closed"])
    def test_so_it_does_under_a_pull_request_with_a_higher_number(self, last: str) -> None:
        """What went into #20's branch before it are layers of the two chains, so it is still #20's
        and not a branch that work lands on."""
        repo = chained(pull(20), pull(2, "feat-20"))
        repo.rows |= {3: pull(3, "feat-20"), 4: pull(4, "feat-3")}
        repo.deliver(4, "opened")
        repo.set(3, state="merged")
        repo.set(4, base_ref="feat-20")
        repo.set(20, merged_before=1)
        repo.deliver(3, "closed")

        repo.set(2, state=last)
        repo.set(20, merged_before=2 if last == "merged" else 1)
        repo.deliver(2, "closed")

        assert repo.chains()[20] == [20, 3, 4]
        assert repo.plan(4).empty

    def test_so_it_does_where_the_other_moved_away(self) -> None:
        repo = chained(pull(20), pull(2, "feat-20"))
        repo.rows |= {
            3: pull(3, "feat-20", state="merged", chain=(3, 1, 2)),
            4: pull(4, "feat-20", chain=(3, 2, 2)),
        }
        repo.set(20, merged_before=1)
        repo.set(2, base_ref="main")

        repo.deliver(2, "edited")

        assert repo.chains() == {20: [20, 3, 4]}

    def test_so_it_does_with_two_layers_merged(self) -> None:
        repo = chained(pull(20), pull(2, "feat-20"))
        repo.rows |= {
            3: pull(3, "feat-20", state="merged", chain=(3, 1, 3)),
            4: pull(4, "feat-20", state="merged", chain=(3, 2, 3)),
            5: pull(5, "feat-20", chain=(3, 3, 3)),
        }
        repo.set(20, merged_before=2)
        repo.set(2, state="closed")

        repo.deliver(2, "closed")

        assert repo.chains() == {20: [20, 3, 4, 5]}

    def test_so_does_an_open_one_that_waited(self) -> None:
        repo = chained(pull(20), pull(2, "feat-20"))
        repo.rows[30] = pull(30, "feat-20")
        repo.set(2, state="merged")
        repo.set(20, merged_before=1)

        repo.deliver(2, "closed")

        assert repo.chains() == {20: [20, 30]}
        assert repo.plan(30).empty

    def test_a_layer_merged_into_a_branch_in_use_does_not_join_the_chain_of_its_owner(self) -> None:
        """#50 brings `develop` into #49, after #7 landed on `develop`. No layer was ever on it."""
        repo = Repo(
            pull(49, head="staging", chain=(49, 1, 2)),
            pull(50, "staging", head="develop", chain=(49, 2, 2), merged_before=1),
            pull(7, "develop", state="merged", chain=(7, 1, 2)),
            pull(8, "develop", chain=(7, 2, 2)),
        )

        assert not repo.plan(8).writes

    def test_a_layer_closed_at_the_fork_does_not_take_the_place(self) -> None:
        """Nothing of it is on the branch. It goes back in when it is opened again."""
        repo = chained(pull(3, "feat-1"), pull(4, "feat-3"))
        repo.rows[1] = pull(1)
        repo.set(3, state="closed")

        repo.deliver(1, "opened")
        assert repo.chains() == {3: [3, 4]}

        repo.set(3, state="open")
        repo.deliver(3, "reopened")
        assert repo.chains() == {1: [1, 3, 4]}

    def test_a_parent_moved_up_onto_the_line_it_took_in_is_its_top(self) -> None:
        """#2 went into #1's branch. #1 is then put on #4, which stands on #2: a loop that only
        #2 can end, since all it says is where #2 went."""
        repo = chained(pull(1), pull(2, "feat-1"), pull(4, "feat-2"))
        repo.set(2, state="merged")
        repo.set(1, base_ref="feat-4")

        repo.deliver(1, "edited")

        assert repo.chains() == {2: [2, 4, 1]}
        assert repo.plan(1).empty

        repo.set(1, base_ref="main")
        repo.deliver(1, "edited")
        assert repo.chains() == {1: [1, 2, 4]}

    def test_two_that_merged_in_such_a_loop_stay_together(self) -> None:
        """#3 went into #2's branch and #2 into #1's. Only #2 lets go: #3 is still on it."""
        repo = chained(pull(1), pull(2, "feat-1"), pull(3, "feat-2"), pull(5, "feat-3"))
        repo.set(3, state="merged")
        repo.set(2, state="merged")
        repo.set(1, base_ref="feat-5")

        repo.deliver(1, "edited")
        assert repo.chains() == {2: [2, 3, 5, 1]}

        repo.set(1, base_ref="main")
        repo.deliver(1, "edited")
        assert repo.chains() == {1: [1, 2, 3, 5]}

    def test_a_finished_layer_of_another_chain_is_no_part_of_a_loop(self) -> None:
        """#7 and #8 are on each other's branches. #2 merged into #1's, elsewhere."""
        repo = chained(pull(1), pull(2, "feat-1"), pull(4, "feat-2"))
        repo.set(2, state="merged")
        repo.rows |= {7: pull(7, "feat-8"), 8: pull(8, "feat-7"), 9: pull(9, "feat-8")}

        repo.deliver(9, "opened")

        assert 7 not in repo.chains()
        assert repo.chains()[1] == [1, 2, 4]

    def test_one_that_closed_ends_such_a_loop_too(self) -> None:
        repo = chained(pull(7), pull(8, "feat-7"), pull(9, "feat-8"))
        repo.set(8, state="closed")
        repo.set(7, base_ref="feat-9")

        repo.deliver(7, "edited")

        assert repo.chains() == {8: [8, 9, 7]}
        assert repo.plan(7).empty

    def test_a_layer_moved_up_from_below_does_not_take_the_place(self) -> None:
        """#7 leaves the bottom for #8's branch, where #9 already is."""
        repo = chained(pull(7), pull(8, "feat-7"), pull(9, "feat-8"))
        repo.set(8, base_ref="main")
        repo.set(7, base_ref="feat-8")

        repo.deliver(7, "edited")

        assert repo.chains() == {8: [8, 9]}


class TestAStackGitHubKeeps:
    def test_a_chain_whose_layers_all_name_one_is_given_up(self) -> None:
        """Before the stack is read, on another pull request's delivery."""
        repo = chained(pull(7), pull(8, "feat-7"), pull(20))
        for number in (7, 8):
            repo.set(number, names_stack=True)

        repo.deliver(20)

        assert repo.chains() == {}

    def test_nobody_is_chained_onto_a_layer_of_one(self) -> None:
        assert Repo(pull(7, chain=(42, 1, 1), native=True), pull(8, "feat-7")).plan(8).empty

    def test_its_layers_are_no_chain_before_they_are_placed_in_it(self) -> None:
        """Their branches are learned from a label, and any other pull request is pushed to before
        their own deliveries read the stack."""
        layers = pull(7, names_stack=True), pull(8, "feat-7", names_stack=True)

        assert Repo(*layers, pull(20)).plan(20).empty

    def test_a_layer_that_joins_one_leaves_its_chain(self) -> None:
        repo = chained(pull(7), pull(8, "feat-7"), pull(9, "feat-8"))
        repo.set(7, names_stack=True)

        repo.deliver(7, "stacked")

        assert repo.chains() == {8: [8, 9]}
        assert repo.rows[7].place is None

    def test_a_row_placed_in_one_is_never_written(self) -> None:
        repo = chained(pull(7), pull(8, "feat-7"))
        repo.rows[9] = pull(9, "feat-8", chain=(7, 1, 1), native=True)

        assert repo.plan(9).empty


class TestALongLivedBranch:
    def test_a_branch_in_use_before_its_pull_request_is_no_parent(self) -> None:
        """`develop` into `main`: closing it blocks nobody working on `develop`."""
        release = pull(50, head="develop", merged_before=1)

        assert Repo(release, pull(51, "develop")).plan(51, "opened").empty

    def test_a_link_already_made_outlives_it(self) -> None:
        """#7, opened first, was stacked on #9 and merged into it from the top down."""
        repo = chained(pull(9), pull(7, "feat-9"), pull(8, "feat-7"))
        repo.set(7, state="merged")
        repo.set(8, base_ref="feat-9")
        repo.set(9, merged_before=1)

        repo.deliver(7, "closed")

        assert repo.chains() == {9: [9, 7, 8]}


class TestLanding:
    @pytest.mark.parametrize("base", ["main", "develop"])
    def test_a_layer_github_moved_onto_the_merged_one_s_base_keeps_its_place(
        self, base: str
    ) -> None:
        """Even with an open pull request from that base, which it now targets as well."""
        repo = chained(pull(7, base), pull(8, "feat-7"), pull(9, "feat-8"))
        repo.rows[50] = pull(50, "production", head=base, merged_before=1)
        repo.set(7, state="merged")
        repo.set(8, base_ref=base)

        repo.deliver(8, "edited")

        assert repo.chains() == {7: [7, 8, 9]}

    def test_a_layer_whose_parent_kept_its_branch_keeps_its_place(self) -> None:
        repo = chained(pull(7), pull(8, "feat-7"))
        repo.set(7, state="merged")

        assert not repo.deliver(7, "closed").writes

    def test_a_layer_moved_off_a_closed_one_leaves_it(self) -> None:
        """The usual way to go on without it. They share a base, as after a merge."""
        repo = chained(pull(7), pull(8, "feat-7"))
        repo.set(7, state="closed")
        repo.deliver(7, "closed")
        repo.set(8, base_ref="main")

        repo.deliver(8, "edited")

        assert repo.chains() == {}

    def test_a_middle_layer_merged_into_the_one_below_stays_while_one_stands_on_it(self) -> None:
        repo = chained(pull(7), pull(8, "feat-7"), pull(9, "feat-8"))
        repo.set(8, state="merged")
        repo.set(9, base_ref="feat-7")

        repo.deliver(9, "edited")

        assert repo.chains() == {7: [7, 8, 9]}

    def test_a_merged_top_layer_drops_out(self) -> None:
        repo = chained(pull(7), pull(8, "feat-7"), pull(9, "feat-8"))
        repo.set(9, state="merged")

        repo.deliver(9, "closed")

        assert repo.chains() == {7: [7, 8]}

    def test_a_finished_chain_is_left_as_it_is(self) -> None:
        repo = chained(pull(7), pull(8, "feat-7"))
        repo.set(7, state="merged")
        repo.set(8, state="merged", base_ref="main")

        assert not repo.deliver(8, "closed").writes

    def test_a_reopened_layer_finds_its_place_again(self) -> None:
        repo = chained(pull(7), pull(8, "feat-7"))
        repo.set(7, state="merged")
        repo.set(8, state="closed")
        repo.deliver(8, "closed")
        repo.set(8, state="open")

        repo.deliver(8, "reopened")

        assert repo.chains() == {7: [7, 8]}

    def test_a_branch_name_used_again_is_the_open_one_s(self) -> None:
        repo = chained(pull(7), pull(8, "feat-7"))
        repo.set(7, state="closed")
        repo.rows[12] = pull(12, head="feat-7")

        repo.deliver(12, "opened")

        assert repo.chains() == {12: [12, 8]}

    def test_a_merged_pull_request_makes_no_new_link(self) -> None:
        assert Repo(pull(7), pull(8, "feat-7", state="merged")).plan(8, "closed").empty

    def test_nor_does_an_open_one_onto_a_merged_one(self) -> None:
        assert Repo(pull(7, state="merged"), pull(8, "feat-7")).plan(8, "opened").empty


class TestTheName:
    def test_a_layer_moved_away_leaves_the_rest_a_name_of_their_own(self) -> None:
        repo = chained(pull(7), pull(8, "feat-7"), pull(9, "feat-8"))
        repo.set(8, base_ref="main")

        repo.deliver(8, "edited")

        assert repo.chains() == {8: [8, 9]}
        assert repo.rows[7].place is None

    def test_a_chain_split_in_two_keeps_its_name_where_its_pull_request_is(self) -> None:
        repo = chained(pull(7), pull(8, "feat-7"), pull(9, "feat-8"), pull(10, "feat-9"))
        repo.set(9, base_ref="main")

        repo.deliver(9, "edited")

        assert repo.chains() == {7: [7, 8], 9: [9, 10]}

    def test_it_is_the_bottom_one_s_even_where_the_ones_above_were_found_first(self) -> None:
        repo = chained(pull(8, "feat-7"), pull(9, "feat-8"))
        assert repo.chains() == {8: [8, 9]}
        repo.rows[7] = pull(7)

        repo.deliver(7, "opened")

        assert repo.chains() == {7: [7, 8, 9]}

    def test_it_is_not_one_that_is_in_it_no_more(self) -> None:
        repo = chained(pull(7), pull(8, "feat-7"), pull(9, "feat-8"))
        repo.set(7, state="merged")
        repo.set(8, base_ref="release")

        repo.deliver(8, "edited")

        assert repo.chains() == {8: [8, 9]}

    def test_two_chains_joined_take_the_lower_one_s(self) -> None:
        repo = chained(pull(9), pull(10, "feat-9"), pull(20), pull(21, "feat-20"))
        assert repo.chains() == {9: [9, 10], 20: [20, 21]}
        repo.set(9, base_ref="feat-21")

        repo.deliver(9, "edited")

        assert repo.chains() == {20: [20, 21, 9, 10]}
