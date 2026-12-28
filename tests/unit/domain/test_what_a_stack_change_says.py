"""What a merge stack's layers are told when GitHub's stack and the rows disagree. Issue #289."""

from __future__ import annotations

import pytest

from shannon.domain.stacks import (
    GONE,
    Change,
    Delivered,
    LayerWrite,
    Line,
    Note,
    Place,
    StackLayer,
    StackPullRequest,
    StackRef,
    StackSnapshot,
    Write,
    line_key,
    note_key,
    own_plan,
    plan,
    view,
)
from shannon.domain.tracking import Tracking


def _layer(
    number: int,
    place: Place | None = None,
    *,
    state: str = "open",
    thread: int | None = None,
    listed: bool = True,
    seen: int | None = 0,
) -> StackLayer:
    """`seen` is the thread the stack last saw it in; 0 for the thread it is in now."""
    thread = thread if thread is not None else number * 100
    return StackLayer(
        tracked_item_id=number * 10,
        repository_id=1,
        number=number,
        state=state,
        thread_id=thread,
        guild_id=1,
        tracking=Tracking(),
        place=place,
        listed=listed,
        thread_seen=thread if seen == 0 else seen,
    )


def _pr(number: int, *, state: str = "open") -> StackPullRequest:
    return StackPullRequest(number=number, open=state == "open", merged=state == "merged")


def _stack(number: int, *layers: StackPullRequest, base: str = "main") -> StackSnapshot:
    return StackSnapshot(
        number=number, open=any(pr.open for pr in layers), base_ref=base, layers=layers
    )


def _stored(*layers: StackLayer) -> dict[int, StackLayer]:
    return {layer.number: layer for layer in layers}


def _delivered(
    number: int,
    action: str = "synchronize",
    *,
    arrived: int = 7,
    ref: StackRef | None = None,
    current: bool = True,
) -> Delivered:
    return Delivered(number=number, action=action, ref=ref, arrived=arrived, current=current)


class TestOneLayersOwnPlace:
    def test_a_pull_request_new_to_a_stack_joined_it(self) -> None:
        found = plan(
            delivered=_delivered(1, "stacked"),
            stored=_stored(_layer(1)),
            truths={42: _stack(42, _pr(1), _pr(2))},
        )

        assert found.lines == (Line(10, Change.JOINED, Place(42, 1, 2), None),)
        assert found.writes == (LayerWrite(10, Write.REMEMBER, Place(42, 1, 2)),)

    def test_one_already_written_down_where_github_says_is_quiet(self) -> None:
        found = plan(
            delivered=_delivered(1),
            stored=_stored(_layer(1, Place(42, 1, 2)), _layer(2, Place(42, 2, 2))),
            truths={42: _stack(42, _pr(1), _pr(2))},
        )

        assert found.empty

    def test_one_github_no_longer_lists_left(self) -> None:
        found = plan(
            delivered=_delivered(2),
            stored=_stored(_layer(1, Place(42, 1, 2)), _layer(2, Place(42, 2, 2))),
            truths={42: _stack(42, _pr(1))},
        )

        assert found.lines == (Line(20, Change.LEFT, None, Place(42, 2, 2)),)
        assert LayerWrite(20, Write.FORGET) in found.writes

    def test_only_the_delivered_layer_of_a_stack_that_is_gone_left(self) -> None:
        """The others may be a landing whose own deliveries have not caught their rows up."""
        found = plan(
            delivered=_delivered(1),
            stored=_stored(_layer(1, Place(42, 1, 2)), _layer(2, Place(42, 2, 2))),
            truths={42: GONE},
        )

        assert found.lines == (Line(10, Change.LEFT, None, Place(42, 1, 2)),)
        assert found.writes == (LayerWrite(10, Write.FORGET), LayerWrite(20, Write.UNLIST))

    def test_a_layer_left_out_of_the_list_is_unlisted_once(self) -> None:
        found = plan(
            delivered=_delivered(1),
            stored=_stored(_layer(1, Place(42, 1, 1)), _layer(2, Place(42, 2, 2), listed=False)),
            truths={42: _stack(42, _pr(1))},
        )

        assert found.empty

    def test_a_layer_listed_again_where_it_was_is_listed_quietly(self) -> None:
        found = plan(
            delivered=_delivered(1),
            stored=_stored(_layer(1, Place(42, 1, 2)), _layer(2, Place(42, 2, 2), listed=False)),
            truths={42: _stack(42, _pr(1), _pr(2))},
        )

        assert found.writes == (
            LayerWrite(20, Write.REMEMBER, Place(42, 2, 2)),
            LayerWrite(10, Write.TOUCH),
        )
        assert not found.lines

    def test_a_top_layer_landing_tells_nobody_below_it_left(self) -> None:
        """Merging the top merges every layer below at once; their rows catch up on their own
        deliveries, and until then they read open."""
        found = plan(
            delivered=_delivered(3, "closed", ref=StackRef(42, 3, 3)),
            stored=_stored(
                _layer(1, Place(42, 1, 3)),
                _layer(2, Place(42, 2, 3)),
                _layer(3, Place(42, 3, 3), state="merged"),
            ),
            truths={42: GONE},
        )

        assert not found.lines
        assert not [write for write in found.writes if write.write is Write.FORGET]

    def test_a_sibling_a_shorter_list_leaves_out_is_not_told_it_left(self) -> None:
        """#2 merged, which merges #1 too, and the list dropped both. #1's row has not caught up
        and still reads open: its own delivery says what happened to it."""
        found = plan(
            delivered=_delivered(2, "closed", ref=StackRef(42, 2, 4)),
            stored=_stored(
                _layer(1, Place(42, 1, 4)),
                _layer(2, Place(42, 2, 4), state="merged"),
                _layer(3, Place(42, 3, 4)),
            ),
            truths={42: _stack(42, _pr(3), _pr(4))},
        )

        assert not [line for line in found.lines if line.change is Change.LEFT]
        assert LayerWrite(10, Write.FORGET) not in found.writes
        assert LayerWrite(10, Write.UNLIST) in found.writes

    def test_a_layer_whose_payload_still_names_the_stack_is_not_told_it_left(self) -> None:
        found = plan(
            delivered=Delivered(2, "synchronize", StackRef(42, 2, 2)),
            stored=_stored(_layer(1, Place(42, 1, 2)), _layer(2, Place(42, 2, 2))),
            truths={42: _stack(42, _pr(1))},
        )

        assert not found.lines
        assert LayerWrite(20, Write.FORGET) not in found.writes

    def test_a_payload_naming_a_stack_that_lists_it_elsewhere_is_believed(self) -> None:
        """Written moments ago, the payload is newer than either list: 42 has not dropped #1 yet,
        and 43 has not caught up."""
        found = plan(
            delivered=Delivered(1, "stacked", StackRef(43, 1, 1)),
            stored=_stored(_layer(1)),
            truths={42: _stack(42, _pr(1)), 43: _stack(43, _pr(2))},
        )

        assert found.writes == (LayerWrite(10, Write.REMEMBER, Place(43, 1, 1)),)
        assert found.lines == (Line(10, Change.JOINED, Place(43, 1, 1), None),)

    def test_its_own_payload_moves_a_layer_to_a_stack_whose_list_is_behind(self) -> None:
        """Nothing else could: no other layer's delivery moves it to another stack."""
        found = plan(
            delivered=_delivered(5, "stacked", ref=StackRef(9, 2, 2)),
            stored=_stored(
                _layer(5, Place(7, 2, 2)), _layer(6, Place(7, 1, 2)), _layer(8, Place(9, 1, 1))
            ),
            truths={7: _stack(7, _pr(6), _pr(5)), 9: _stack(9, _pr(8))},
        )

        assert found.lines == (Line(50, Change.MOVED_STACK, Place(9, 2, 2), Place(7, 2, 2)),)
        assert LayerWrite(50, Write.REMEMBER, Place(9, 2, 2)) in found.writes

    def test_a_new_position_in_its_own_stack_waits_for_the_list(self) -> None:
        """Written now, the swap it may be half of would read as nothing when the list came."""
        found = plan(
            delivered=_delivered(1, ref=StackRef(42, 2, 2)),
            stored=_stored(_layer(1, Place(42, 1, 2))),
            truths={42: _stack(42, _pr(2))},
        )

        assert found.empty

    def test_a_list_that_shows_a_new_position_in_its_own_stack_is_believed(self) -> None:
        found = plan(
            delivered=_delivered(1, ref=StackRef(42, 2, 2)),
            stored=_stored(_layer(1, Place(42, 1, 2)), _layer(2, Place(42, 2, 2))),
            truths={42: _stack(42, _pr(2), _pr(1))},
        )

        assert set(found.lines) == {
            Line(10, Change.MOVED, Place(42, 2, 2), Place(42, 1, 2)),
            Line(20, Change.MOVED, Place(42, 1, 2), Place(42, 2, 2)),
        }

    def test_a_delivery_that_did_not_read_its_own_stack_says_nothing_of_leaving_it(self) -> None:
        """#5's row is in 7, its payload names 9 with no place, and only 9 was read."""
        found = plan(
            delivered=_delivered(5, ref=StackRef(9)),
            stored=_stored(_layer(5, Place(7, 1, 2))),
            truths={9: _stack(9, _pr(8))},
        )

        assert found.empty

    def test_a_payload_naming_a_stack_github_answered_404_for_places_nothing(self) -> None:
        """A close retried late, after a reopen was taken: the row reads open, the stack is gone."""
        found = plan(
            delivered=_delivered(5, "closed", ref=StackRef(42, 2, 2)),
            stored=_stored(_layer(5)),
            truths={42: GONE},
        )

        assert found.empty

    def test_a_payload_with_no_place_naming_a_stack_that_does_not_list_it_moves_nothing(
        self,
    ) -> None:
        found = plan(
            delivered=_delivered(1, ref=StackRef(43)),
            stored=_stored(_layer(1)),
            truths={43: _stack(43, _pr(2))},
        )

        assert found.empty

    def test_another_layer_with_no_place_is_placed_only_by_its_own_delivery(self) -> None:
        """#9 is listed in 42, which may be behind: its own delivery says where it is."""
        found = plan(
            delivered=_delivered(1, ref=StackRef(42, 1, 2)),
            stored=_stored(_layer(1, Place(42, 1, 2)), _layer(9)),
            truths={42: _stack(42, _pr(1), _pr(9))},
        )

        assert not [write for write in found.writes if write.tracked_item_id == 90]
        assert not found.lines

    def test_another_layer_in_a_stack_this_delivery_did_not_read_is_left_alone(self) -> None:
        found = plan(
            delivered=_delivered(6, ref=StackRef(7, 1, 2)),
            stored=_stored(_layer(5, Place(9, 2, 2)), _layer(6, Place(7, 1, 2))),
            truths={7: _stack(7, _pr(6), _pr(5))},
        )

        assert not found.lines
        assert not [write for write in found.writes if write.tracked_item_id == 50]

    def test_a_layer_github_already_lists_closed_is_not_said_to_have_moved(self) -> None:
        """Its row has not caught up yet; its own delivery says what happened to it."""
        found = plan(
            delivered=_delivered(2),
            stored=_stored(_layer(1, Place(42, 1, 2)), _layer(2, Place(42, 2, 2))),
            truths={42: _stack(42, _pr(2), _pr(1, state="closed"))},
        )

        assert not found.lines
        assert {write.tracked_item_id for write in found.writes} == {10, 20}

    def test_a_payload_naming_a_stack_that_does_not_list_it_yet_places_it(self) -> None:
        """As when GitHub cannot be read: the list is behind the payload."""
        found = plan(
            delivered=Delivered(5, "stacked", StackRef(43, 3, 3)),
            stored=_stored(_layer(5)),
            truths={43: _stack(43, _pr(1), _pr(2))},
        )

        assert found.lines == (Line(50, Change.JOINED, Place(43, 3, 3), None),)
        assert found.writes == (LayerWrite(50, Write.REMEMBER, Place(43, 3, 3)),)

    def test_a_closed_layer_is_not_placed_off_its_payload(self) -> None:
        found = plan(
            delivered=Delivered(5, "closed", StackRef(43, 3, 3)),
            stored=_stored(_layer(5, state="closed")),
            truths={43: _stack(43, _pr(1), _pr(2))},
        )

        assert not found.writes

    def test_one_that_moved_to_another_stack_is_told_once(self) -> None:
        """One line, not a left and a joined."""
        found = plan(
            delivered=_delivered(1),
            stored=_stored(_layer(1, Place(42, 1, 2))),
            truths={42: _stack(42, _pr(2)), 43: _stack(43, _pr(1))},
        )

        assert found.lines == (Line(10, Change.MOVED_STACK, Place(43, 1, 1), Place(42, 1, 2)),)

    def test_one_that_swapped_with_another_open_layer_moved(self) -> None:
        found = plan(
            delivered=_delivered(1),
            stored=_stored(_layer(1, Place(42, 1, 2)), _layer(2, Place(42, 2, 2))),
            truths={42: _stack(42, _pr(2), _pr(1))},
        )

        assert {line.tracked_item_id: line.change for line in found.lines} == {
            10: Change.MOVED,
            20: Change.MOVED,
        }

    def test_a_row_from_another_count_says_nothing_of_who_was_above(self) -> None:
        """#2 left [1, 2, 3] silently, so #1 and #3 were written down from [1, 3] and #2's row kept
        its place from the longer list. Back in [1, 2, 3], #3 is still above #2: 2 of 2 against 2
        of 3 is no evidence that #3 was below. Issue #289."""
        found = plan(
            delivered=_delivered(2, "stacked"),
            stored=_stored(
                _layer(1, Place(42, 1, 2)),
                _layer(2, Place(42, 2, 3), listed=False),
                _layer(3, Place(42, 2, 2)),
            ),
            truths={42: _stack(42, _pr(1), _pr(2), _pr(3))},
        )

        assert not [line for line in found.lines if line.change is Change.MOVED]

    def test_a_layer_added_on_top_moves_nobody(self) -> None:
        """The size changes, and is written down, and nobody below has moved."""
        found = plan(
            delivered=_delivered(3, "stacked"),
            stored=_stored(_layer(1, Place(42, 1, 2)), _layer(3)),
            truths={42: _stack(42, _pr(1), _pr(2), _pr(3))},
        )

        assert found.lines == (Line(30, Change.JOINED, Place(42, 3, 3), None),)
        assert LayerWrite(10, Write.REMEMBER, Place(42, 1, 3)) in found.writes

    def test_a_layer_leaving_from_below_moves_nobody(self) -> None:
        found = plan(
            delivered=_delivered(1),
            stored=_stored(
                _layer(1, Place(42, 1, 3)), _layer(2, Place(42, 2, 3)), _layer(3, Place(42, 3, 3))
            ),
            truths={42: _stack(42, _pr(2), _pr(3))},
        )

        assert [(line.tracked_item_id, line.change) for line in found.lines] == [(10, Change.LEFT)]

    def test_a_layer_below_merging_moves_nobody(self) -> None:
        found = plan(
            delivered=_delivered(1, "closed"),
            stored=_stored(_layer(1, Place(42, 1, 2), state="merged"), _layer(2, Place(42, 2, 2))),
            truths={42: _stack(42, _pr(1, state="merged"), _pr(2))},
        )

        assert not found.lines

    def test_a_merged_layer_dropped_from_the_list_moves_nobody(self) -> None:
        """Whether GitHub keeps a merged layer listed is not documented. Dropped, every layer above
        it counts one lower: written down, and said to nobody."""
        found = plan(
            delivered=_delivered(1, "closed", ref=StackRef(42, 1, 3)),
            stored=_stored(
                _layer(1, Place(42, 1, 3), state="merged"),
                _layer(2, Place(42, 2, 3)),
                _layer(3, Place(42, 3, 3)),
            ),
            truths={42: _stack(42, _pr(2), _pr(3))},
        )

        assert not found.lines
        assert found.writes == (
            LayerWrite(20, Write.REMEMBER, Place(42, 1, 2)),
            LayerWrite(30, Write.REMEMBER, Place(42, 2, 2)),
            LayerWrite(10, Write.TOUCH),
        )

    def test_a_layer_that_merged_keeps_its_place_as_history(self) -> None:
        found = plan(
            delivered=_delivered(1, "closed", ref=StackRef(42, 1, 2)),
            stored=_stored(_layer(1, Place(42, 1, 2), state="merged")),
            truths={42: GONE},
        )

        assert not any(write.write is Write.FORGET for write in found.writes)
        assert not found.lines

    def test_another_layer_that_merged_keeps_its_place_whatever_this_payload_says(self) -> None:
        """A merged or closed layer keeps its place as history, whatever a payload says."""
        found = plan(
            delivered=_delivered(2, "closed"),
            stored=_stored(_layer(1, Place(42, 1, 2), state="merged"), _layer(2, Place(42, 2, 2))),
            truths={42: GONE},
        )

        assert LayerWrite(10, Write.FORGET) not in found.writes

    def test_a_late_delivery_of_an_open_layer_does_not_tell_it_it_left(self) -> None:
        found = plan(
            delivered=_delivered(1, "opened", current=False),
            stored=_stored(_layer(1, Place(7, 1, 2)), _layer(2, Place(7, 2, 2))),
            truths={7: GONE},
        )

        assert not found.lines
        assert LayerWrite(10, Write.UNLIST) in found.writes
        assert LayerWrite(10, Write.FORGET) not in found.writes

    def test_a_layer_that_is_not_open_is_written_but_not_told(self) -> None:
        found = plan(
            delivered=_delivered(1),
            stored=_stored(_layer(1, state="closed")),
            truths={42: _stack(42, _pr(1, state="closed"))},
        )

        assert found.writes == (LayerWrite(10, Write.REMEMBER, Place(42, 1, 1)),)
        assert not found.lines

    def test_a_stack_this_delivery_did_not_read_is_left_alone(self) -> None:
        found = plan(
            delivered=_delivered(1),
            stored=_stored(_layer(1, Place(42, 1, 1)), _layer(9, Place(77, 1, 2))),
            truths={42: _stack(42, _pr(1))},
        )

        assert found.empty

    def test_an_untracked_layer_is_counted_but_not_planned_for(self) -> None:
        """Pull request 2 has no row: the size still counts it."""
        found = plan(
            delivered=_delivered(1, "stacked"),
            stored=_stored(_layer(1)),
            truths={42: _stack(42, _pr(2), _pr(1))},
        )

        assert found.writes == (LayerWrite(10, Write.REMEMBER, Place(42, 2, 2)),)

    def test_the_payload_s_stack_settles_a_pull_request_listed_twice(self) -> None:
        found = plan(
            delivered=Delivered(1, "stacked", StackRef(43, 1, 1)),
            stored=_stored(_layer(1)),
            truths={42: _stack(42, _pr(1)), 43: _stack(43, _pr(1))},
        )

        assert found.writes == (LayerWrite(10, Write.REMEMBER, Place(43, 1, 1)),)

    def test_a_layer_listed_twice_follows_its_own_newest_payload_out_of_its_row_s_stack(
        self,
    ) -> None:
        """#5 moved from stack 7 to stack 9 and GitHub's list for 7 has not caught up. Its own
        newest delivery names stack 9, which is where it is now."""
        found = plan(
            delivered=_delivered(5, ref=StackRef(9, 2, 2)),
            stored=_stored(
                _layer(5, Place(7, 2, 2)), _layer(6, Place(7, 1, 2)), _layer(8, Place(9, 1, 2))
            ),
            truths={7: _stack(7, _pr(6), _pr(5)), 9: _stack(9, _pr(8), _pr(5))},
        )

        assert found.lines == (Line(50, Change.MOVED_STACK, Place(9, 2, 2), Place(7, 2, 2)),)
        assert LayerWrite(50, Write.REMEMBER, Place(9, 2, 2)) in found.writes

    @pytest.mark.parametrize("own", ["gone", "behind"])
    def test_another_layer_is_not_moved_into_another_list_s_stack(self, own: str) -> None:
        """#5's own payload moved it to stack 9 while GitHub could not list it there yet. Stack 7's
        list, also behind, still holds it."""
        nine = None if own == "gone" else _stack(9, _pr(8))
        found = plan(
            delivered=_delivered(6, ref=StackRef(7, 1, 2)),
            stored=_stored(_layer(5, Place(9, 2, 2)), _layer(6, Place(7, 1, 2))),
            truths={7: _stack(7, _pr(6), _pr(5)), 9: nine},
        )

        assert not found.lines
        assert [w for w in found.writes if w.tracked_item_id == 50] == [
            LayerWrite(50, Write.UNLIST)
        ]

    def test_another_layer_listed_twice_stays_in_the_stack_its_row_holds(self) -> None:
        """#5 moved from stack 7 to stack 9 and GitHub's list for 7 has not caught up. #6's
        delivery names stack 7, but that says nothing about where #5 is now."""
        found = plan(
            delivered=_delivered(6, ref=StackRef(7, 1, 2)),
            stored=_stored(
                _layer(5, Place(9, 2, 2)), _layer(6, Place(7, 1, 2)), _layer(8, Place(9, 1, 2))
            ),
            truths={7: _stack(7, _pr(6), _pr(5)), 9: _stack(9, _pr(8), _pr(5))},
        )

        assert not found.lines
        assert not [write for write in found.writes if write.tracked_item_id == 50]

    def test_a_late_delivery_s_payload_does_not_settle_a_pull_request_listed_twice(self) -> None:
        """Its payload named the stack #1 was in before a newer delivery moved it."""
        found = plan(
            delivered=_delivered(1, ref=StackRef(42, 1, 1), current=False),
            stored=_stored(_layer(1, Place(43, 1, 1))),
            truths={42: _stack(42, _pr(1)), 43: _stack(43, _pr(1))},
        )

        assert not found.lines
        assert not found.writes


class TestTheNeighbours:
    def test_a_layer_whose_neighbours_changed_owes_its_block_a_redraw(self) -> None:
        found = plan(
            delivered=_delivered(3, "stacked"),
            stored=_stored(_layer(1, Place(42, 1, 3)), _layer(3)),
            truths={42: _stack(42, _pr(1), _pr(2), _pr(3))},
        )

        assert LayerWrite(10, Write.TOUCH) in found.writes

    def test_a_stack_where_nothing_changed_owes_nothing(self) -> None:
        found = plan(
            delivered=_delivered(1),
            stored=_stored(_layer(1, Place(42, 1, 2)), _layer(2, Place(42, 2, 2))),
            truths={42: _stack(42, _pr(1), _pr(2))},
        )

        assert not found.writes

    def test_a_layer_in_a_new_thread_owes_the_other_blocks_a_redraw(self) -> None:
        """Their blocks link the thread #2 was in, which somebody deleted; the sync opened it
        again. Each write notes the thread it was planned with."""
        found = plan(
            delivered=_delivered(1),
            stored=_stored(_layer(1, Place(42, 1, 2)), _layer(2, Place(42, 2, 2), seen=999)),
            truths={42: _stack(42, _pr(1), _pr(2))},
        )

        assert found.writes == (LayerWrite(10, Write.TOUCH), LayerWrite(20, Write.TOUCH))
        assert not found.lines

    def test_a_new_thread_in_a_stack_this_delivery_did_not_read_waits_for_its_read(self) -> None:
        found = plan(
            delivered=_delivered(1),
            stored=_stored(_layer(1, Place(42, 1, 2)), _layer(2, Place(43, 1, 2), seen=999)),
            truths={42: _stack(42, _pr(1), _pr(3))},
        )

        assert not [write for write in found.writes if write.tracked_item_id == 20]


class TestTheNotes:
    def test_the_lowest_open_layer_is_told_it_is_the_bottom(self) -> None:
        found = plan(
            delivered=_delivered(1, "closed"),
            stored=_stored(_layer(1, Place(42, 1, 3), state="merged"), _layer(2, Place(42, 2, 3))),
            truths={42: _stack(42, _pr(1, state="merged"), _pr(2), _pr(3))},
        )

        assert [(note.tracked_item_id, note.note) for note in found.notes] == [(20, Note.BOTTOM)]

    def test_a_layer_in_another_stack_is_not_told_it_is_the_bottom_of_a_list_behind(
        self,
    ) -> None:
        """#5 moved to stack 9 and GitHub's list for 7 still holds it above merged #4."""
        found = plan(
            delivered=_delivered(6, ref=StackRef(7, 3, 3)),
            stored=_stored(
                _layer(4, Place(7, 1, 3), state="merged"),
                _layer(5, Place(9, 2, 2)),
                _layer(6, Place(7, 3, 3)),
                _layer(8, Place(9, 1, 2)),
            ),
            truths={
                7: _stack(7, _pr(4, state="merged"), _pr(5), _pr(6)),
                9: _stack(9, _pr(8), _pr(5)),
            },
        )

        assert not [note for note in found.notes if note.note is Note.BOTTOM]

    def test_a_layer_moving_to_another_stack_is_not_told_it_is_the_bottom_of_the_old_one(
        self,
    ) -> None:
        """Its own payload moves #5 to stack 9 in this very plan."""
        found = plan(
            delivered=_delivered(5, ref=StackRef(9, 2, 2)),
            stored=_stored(
                _layer(4, Place(7, 1, 2), state="merged"),
                _layer(5, Place(7, 2, 2)),
                _layer(8, Place(9, 1, 2)),
            ),
            truths={7: _stack(7, _pr(4, state="merged"), _pr(5)), 9: _stack(9, _pr(8), _pr(5))},
        )

        assert LayerWrite(50, Write.REMEMBER, Place(9, 2, 2)) in found.writes
        assert not [note for note in found.notes if note.note is Note.BOTTOM]

    def test_a_layer_in_another_stack_is_not_told_it_is_blocked_by_a_list_behind(self) -> None:
        found = plan(
            delivered=_delivered(4, "closed", ref=StackRef(7, 1, 3)),
            stored=_stored(
                _layer(4, Place(7, 1, 3), state="closed"),
                _layer(5, Place(9, 2, 2)),
                _layer(6, Place(7, 3, 3)),
                _layer(8, Place(9, 1, 2)),
            ),
            truths={
                7: _stack(7, _pr(4, state="closed"), _pr(5), _pr(6)),
                9: _stack(9, _pr(8), _pr(5)),
            },
        )

        assert [n.tracked_item_id for n in found.notes if n.note is Note.BLOCKED] == [60]

    def test_a_layer_in_another_stack_is_not_told_that_a_list_behind_landed(self) -> None:
        found = plan(
            delivered=_delivered(6, "closed", ref=StackRef(7, 2, 2)),
            stored=_stored(
                _layer(5, Place(9, 2, 2), state="merged"),
                _layer(6, Place(7, 2, 2), state="merged"),
                _layer(8, Place(9, 1, 2), state="merged"),
            ),
            truths={
                7: _stack(7, _pr(5, state="merged"), _pr(6, state="merged")),
                9: _stack(9, _pr(8, state="merged"), _pr(5, state="merged")),
            },
        )

        landed = {(n.tracked_item_id, n.stack) for n in found.notes if n.note is Note.LANDED}
        assert landed == {(50, 9), (60, 7), (80, 9)}

    def test_the_first_layer_is_not_told_it_is_the_bottom(self) -> None:
        found = plan(
            delivered=_delivered(1),
            stored=_stored(_layer(1, Place(42, 1, 2))),
            truths={42: _stack(42, _pr(1), _pr(2))},
        )

        assert not found.notes

    def test_an_untracked_new_bottom_is_told_nothing(self) -> None:
        found = plan(
            delivered=_delivered(1, "closed"),
            stored=_stored(_layer(1, Place(42, 1, 2), state="merged")),
            truths={42: _stack(42, _pr(1, state="merged"), _pr(2))},
        )

        assert not [note for note in found.notes if note.note is Note.BOTTOM]

    def test_a_closed_layer_below_is_not_a_new_bottom(self) -> None:
        found = plan(
            delivered=_delivered(1, "closed"),
            stored=_stored(_layer(2, Place(42, 2, 3))),
            truths={42: _stack(42, _pr(1, state="closed"), _pr(2), _pr(3))},
        )

        assert not [note for note in found.notes if note.note is Note.BOTTOM]

    def test_a_layer_this_plan_takes_out_of_a_stack_is_not_told_it_is_its_bottom(self) -> None:
        """#5's payload names stack 9 with no usable place, so it left 7, whose list is behind."""
        found = plan(
            delivered=_delivered(5, ref=StackRef(9)),
            stored=_stored(
                _layer(4, Place(7, 1, 3), state="merged"),
                _layer(5, Place(7, 2, 3)),
                _layer(6, Place(7, 3, 3)),
            ),
            truths={
                7: _stack(7, _pr(4, state="merged"), _pr(5), _pr(6)),
                9: _stack(9, _pr(8)),
            },
        )

        assert found.lines == (Line(50, Change.LEFT, None, Place(7, 2, 3)),)
        assert not found.notes

    def test_a_layer_in_no_stack_is_told_no_note_from_another_layer_s_list(self) -> None:
        """Only #9's own delivery places it, and that one may be moving it elsewhere right now."""
        found = plan(
            delivered=_delivered(4, "closed"),
            stored=_stored(
                _layer(4, Place(7, 1, 3), state="closed"),
                _layer(9),
                _layer(5, Place(7, 3, 3)),
            ),
            truths={7: _stack(7, _pr(4, state="closed"), _pr(9), _pr(5))},
        )

        assert [(n.tracked_item_id, n.note) for n in found.notes] == [(50, Note.BLOCKED)]

    def test_a_listed_closing_layer_blocks_the_open_layers_listed_after_it(self) -> None:
        """#5 left without a delivery of its own yet; its row still says it is above #2."""
        found = plan(
            delivered=_delivered(2, "closed"),
            stored=_stored(
                _layer(1, Place(42, 1, 3)),
                _layer(2, Place(42, 2, 3), state="closed"),
                _layer(3, Place(42, 3, 3)),
                _layer(4, Place(42, 4, 4), state="closed"),
                _layer(5, Place(42, 3, 3)),
            ),
            truths={42: _stack(42, _pr(1), _pr(2, state="closed"), _pr(3), _pr(4, state="closed"))},
        )

        blocked = [note.tracked_item_id for note in found.notes if note.note is Note.BLOCKED]
        assert blocked == [30]

    def test_a_layer_placed_by_the_delivery_that_closes_it_still_blocks(self) -> None:
        """#2 was tracked after it joined and closed before any reconcile placed it."""
        found = plan(
            delivered=_delivered(2, "closed"),
            stored=_stored(
                _layer(1, Place(42, 1, 3)),
                _layer(2, None, state="closed"),
                _layer(3, Place(42, 3, 3)),
            ),
            truths={42: _stack(42, _pr(1), _pr(2, state="closed"), _pr(3))},
        )

        assert [n.tracked_item_id for n in found.notes if n.note is Note.BLOCKED] == [30]

    def test_an_open_row_where_the_payload_now_places_a_layer_is_unlisted(self) -> None:
        """#3 left silently and #5 took its place; GitHub could not be asked."""
        stale = _layer(3, Place(42, 3, 3))

        found = own_plan(_layer(5), StackRef(42, 3, 3), [stale, _layer(1, Place(42, 1, 3))])

        assert found.writes == (
            LayerWrite(50, Write.REMEMBER, Place(42, 3, 3)),
            LayerWrite(10, Write.TOUCH),
            LayerWrite(30, Write.UNLIST),
        )

    def test_a_move_by_payload_owes_both_stacks_a_redraw(self) -> None:
        """The old stack's blocks stop listing the layer, the new one's start; a layer in a stack
        this payload does not touch is left alone."""
        found = own_plan(
            _layer(5, Place(42, 2, 2)),
            StackRef(43, 1, 2),
            [_layer(1, Place(42, 1, 2)), _layer(2, Place(43, 2, 2)), _layer(3, Place(44, 1, 2))],
        )

        assert found.writes == (
            LayerWrite(50, Write.REMEMBER, Place(43, 1, 2)),
            LayerWrite(10, Write.TOUCH),
            LayerWrite(20, Write.TOUCH),
        )

    def test_a_layer_that_left_silently_and_then_closed_blocks_nobody(self) -> None:
        """Its payload names no stack and the list lacks it: it may have left, so it is below
        nobody as far as anything here can tell."""
        found = plan(
            delivered=_delivered(2, "closed"),
            stored=_stored(
                _layer(1, Place(7, 1, 3)),
                _layer(2, Place(7, 2, 3), state="closed"),
                _layer(3, Place(7, 3, 3)),
            ),
            truths={7: _stack(7, _pr(1), _pr(3))},
        )

        assert not [note for note in found.notes if note.note is Note.BLOCKED]

    def test_a_close_whose_list_shows_it_open_again_is_not_said(self) -> None:
        """Closed and reopened on GitHub before the close was worked through."""
        found = plan(
            delivered=_delivered(2, "closed", ref=StackRef(7, 2, 3)),
            stored=_stored(
                _layer(1, Place(7, 1, 3)),
                _layer(2, Place(7, 2, 3), state="closed"),
                _layer(3, Place(7, 3, 3)),
            ),
            truths={7: _stack(7, _pr(1), _pr(2), _pr(3))},
        )

        assert not [n for n in found.notes if n.note is Note.BLOCKED]

    def test_a_close_in_a_stack_it_has_since_left_is_not_said(self) -> None:
        """A retry of #2's close in stack 9, after it reopened, moved to 11 and closed there."""
        found = plan(
            delivered=_delivered(2, "closed", ref=StackRef(9, 2, 4), arrived=1),
            stored=_stored(
                _layer(1, Place(9, 1, 3)),
                _layer(2, Place(11, 1, 2), state="closed"),
                _layer(3, Place(9, 2, 3)),
                _layer(4, Place(9, 3, 3)),
                _layer(5, Place(11, 2, 2)),
            ),
            truths={
                9: _stack(9, _pr(1), _pr(3), _pr(4)),
                11: _stack(11, _pr(2, state="closed"), _pr(5)),
            },
        )

        assert not [n for n in found.notes if n.note is Note.BLOCKED]

    def test_every_open_layer_listed_above_a_close_is_blocked(self) -> None:
        found = plan(
            delivered=_delivered(1, "closed", ref=StackRef(42, 1, 3)),
            stored=_stored(
                _layer(1, Place(42, 1, 3), state="closed"),
                _layer(2, Place(42, 2, 3)),
                _layer(3, Place(42, 3, 3)),
            ),
            truths={42: _stack(42, _pr(1, state="closed"), _pr(2), _pr(3))},
        )

        notes = [n for n in found.notes if n.note is Note.BLOCKED]
        assert [n.tracked_item_id for n in notes] == [20, 30]
        assert {n.about for n in notes} == {1}

    def test_a_layer_github_lists_closed_above_is_not_told(self) -> None:
        """#3 closed first; its own delivery has not caught its row up yet."""
        found = plan(
            delivered=_delivered(2, "closed", ref=StackRef(7, 2, 4)),
            stored=_stored(
                _layer(2, Place(7, 2, 4), state="closed"),
                _layer(3, Place(7, 3, 4)),
                _layer(4, Place(7, 4, 4)),
            ),
            truths={7: _stack(7, _pr(1), _pr(2, state="closed"), _pr(3, state="closed"), _pr(4))},
        )

        assert [n.tracked_item_id for n in found.notes if n.note is Note.BLOCKED] == [40]

    def test_a_close_the_list_dropped_is_not_said(self) -> None:
        """Nothing else can say which layers were above it."""
        found = plan(
            delivered=_delivered(2, "closed", ref=StackRef(42, 2, 3)),
            stored=_stored(
                _layer(1, Place(42, 1, 3)),
                _layer(2, Place(42, 2, 3), state="closed"),
                _layer(3, Place(42, 3, 3)),
            ),
            truths={42: _stack(42, _pr(1), _pr(3))},
        )

        assert not [n for n in found.notes if n.note is Note.BLOCKED]

    def test_a_close_whose_stack_answers_404_is_not_said(self) -> None:
        found = plan(
            delivered=_delivered(1, "closed", ref=StackRef(9, 1, 2)),
            stored=_stored(_layer(1, Place(9, 1, 2), state="closed"), _layer(2, Place(9, 2, 2))),
            truths={9: GONE},
        )

        assert not [n for n in found.notes if n.note is Note.BLOCKED]

    def test_a_payload_naming_no_stack_counts_as_the_stack_the_list_is(self) -> None:
        found = plan(
            delivered=_delivered(2, "closed"),
            stored=_stored(_layer(2, Place(7, 2, 3), state="closed"), _layer(3, Place(7, 3, 3))),
            truths={7: _stack(7, _pr(1), _pr(2, state="closed"), _pr(3))},
        )

        assert [n.tracked_item_id for n in found.notes if n.note is Note.BLOCKED] == [30]

    def test_a_row_this_list_holds_counts_whatever_an_earlier_list_said(self) -> None:
        found = plan(
            delivered=_delivered(2, "closed", ref=StackRef(42)),
            stored=_stored(
                _layer(2, Place(42, 2, 3), state="closed"),
                _layer(3, Place(42, 3, 3), listed=False),
            ),
            truths={42: _stack(42, _pr(1), _pr(2, state="closed"), _pr(3))},
        )

        assert [n.tracked_item_id for n in found.notes if n.note is Note.BLOCKED] == [30]

    def test_a_close_a_reopen_already_undid_is_not_said(self) -> None:
        """The reopen was taken first, so the row reads open."""
        found = plan(
            delivered=_delivered(2, "closed", ref=StackRef(42)),
            stored=_stored(_layer(2, Place(42, 2, 3)), _layer(3, Place(42, 3, 3))),
            truths={42: _stack(42, _pr(1), _pr(2, state="closed"), _pr(3))},
        )

        assert not [n for n in found.notes if n.note is Note.BLOCKED]

    def test_each_close_of_a_layer_blocks_under_its_own_key(self) -> None:
        """One key per close, and the same key on its retry: a second close is said, a retry of
        one is not."""
        stored = _stored(_layer(2, Place(42, 2, 3), state="closed"), _layer(3, Place(42, 3, 3)))
        truths = {42: _stack(42, _pr(1), _pr(2, state="closed"), _pr(3))}

        def key(arrived: int) -> str:
            found = plan(
                delivered=_delivered(2, "closed", arrived=arrived), stored=stored, truths=truths
            )
            return next(n.key for n in found.notes if n.note is Note.BLOCKED)

        assert key(11) == key(11)
        assert key(11) != key(19)

    def test_a_layer_that_merged_blocks_nobody(self) -> None:
        found = plan(
            delivered=_delivered(1, "closed"),
            stored=_stored(_layer(1, Place(42, 1, 2), state="merged"), _layer(2, Place(42, 2, 2))),
            truths={42: _stack(42, _pr(1, state="merged"), _pr(2))},
        )

        assert not [note for note in found.notes if note.note is Note.BLOCKED]

    def test_a_stack_landed_is_told_to_every_layer_already_merged(self) -> None:
        """Pull request 2's own delivery has not caught its row up yet, so it waits for it."""
        found = plan(
            delivered=_delivered(1, "closed"),
            stored=_stored(_layer(1, Place(42, 1, 2), state="merged"), _layer(2, Place(42, 2, 2))),
            truths={42: _stack(42, _pr(1, state="merged"), _pr(2, state="merged"))},
        )

        landed = [note for note in found.notes if note.note is Note.LANDED]
        assert [(note.tracked_item_id, note.about, note.into) for note in landed] == [
            (10, 2, "main")
        ]
        assert landed[0].key == note_key(Note.LANDED, 42)

    def test_a_partial_landing_is_not_landed(self) -> None:
        found = plan(
            delivered=_delivered(1, "closed"),
            stored=_stored(_layer(1, Place(42, 1, 2), state="merged"), _layer(2, Place(42, 2, 2))),
            truths={42: _stack(42, _pr(1, state="merged"), _pr(2))},
        )

        assert not [note for note in found.notes if note.note is Note.LANDED]

    @pytest.mark.parametrize(
        "truth",
        [GONE, StackSnapshot(number=42, open=False, base_ref="main", layers=())],
        ids=["404", "closed and empty"],
    )
    def test_a_landing_is_said_only_from_a_list(self, truth: StackSnapshot | None) -> None:
        """A stack GitHub no longer lists may have dissolved rather than landed, and the rows
        cannot show which layers left with no event before they merged."""
        found = plan(
            delivered=_delivered(2, "closed", ref=StackRef(42, 2, 2)),
            stored=_stored(
                _layer(1, Place(42, 1, 2), state="merged"),
                _layer(2, Place(42, 2, 2), state="merged"),
            ),
            truths={42: truth},
        )

        assert not found.notes
        assert not [write for write in found.writes if write.write is not Write.TOUCH]

    @pytest.mark.parametrize("ref", [None, StackRef(43, 1, 2)], ids=["no stack", "another"])
    def test_a_merged_layer_keeps_its_place_whatever_its_close_names(
        self, ref: StackRef | None
    ) -> None:
        found = plan(
            delivered=_delivered(2, "closed", ref=ref),
            stored=_stored(_layer(1, Place(42, 1, 2)), _layer(2, Place(42, 2, 2), state="merged")),
            truths={42: GONE},
        )

        assert [write.write for write in found.writes if write.tracked_item_id == 20] == [
            Write.TOUCH
        ]
        assert not found.lines

    def test_a_stack_a_layer_left_is_not_read_as_landed(self) -> None:
        """#1 merged on its own and the rest were unstacked: the last one leaving must not tell
        #1 that the stack landed."""
        found = plan(
            delivered=_delivered(3, "edited"),
            stored=_stored(
                _layer(1, Place(7, 1, 3), state="merged"),
                _layer(3, Place(7, 3, 3)),
            ),
            truths={7: GONE},
        )

        assert LayerWrite(30, Write.FORGET) in found.writes
        assert not [note for note in found.notes if note.note is Note.LANDED]

    def test_a_listed_layer_closed_unmerged_neither_stops_a_landing_nor_hears_it(self) -> None:
        """GitHub's list says the stack is done: a layer listed closed neither stops the landing
        nor hears it, and no count is given."""
        found = plan(
            delivered=_delivered(3, "closed"),
            stored=_stored(
                _layer(1, Place(42, 1, 3), state="merged"),
                _layer(2, Place(42, 2, 3), state="closed"),
                _layer(3, Place(42, 3, 3), state="merged"),
            ),
            truths={
                42: _stack(
                    42, _pr(1, state="merged"), _pr(2, state="closed"), _pr(3, state="merged")
                )
            },
        )

        landed = [note for note in found.notes if note.note is Note.LANDED]
        assert {(note.tracked_item_id, note.about) for note in landed} == {(10, 0), (30, 0)}


class TestWhenTheStackCannotBeRead:
    def test_the_payload_places_its_own_pull_request(self) -> None:
        found = own_plan(_layer(1), StackRef(42, 2, 3))

        assert found.writes == (LayerWrite(10, Write.REMEMBER, Place(42, 2, 3)),)
        assert found.lines == (Line(10, Change.JOINED, Place(42, 2, 3), None),)

    def test_no_stack_on_the_payload_is_not_proof_it_left(self) -> None:
        assert own_plan(_layer(1, Place(42, 1, 2)), None).empty

    def test_a_payload_with_no_place_places_nothing(self) -> None:
        assert own_plan(_layer(1), StackRef(42)).empty

    def test_the_place_already_written_down_is_nothing_new(self) -> None:
        assert own_plan(_layer(1, Place(42, 2, 3)), StackRef(42, 2, 3)).empty

    def test_a_new_stack_number_is_a_move(self) -> None:
        found = own_plan(_layer(1, Place(42, 1, 2)), StackRef(43, 1, 1))

        assert [line.change for line in found.lines] == [Change.MOVED_STACK]

    def test_a_new_position_in_the_same_stack_is_left_for_the_list(self) -> None:
        """Written now, the swap it may be half of would read as nothing when the list came."""
        assert own_plan(_layer(1, Place(42, 1, 2)), StackRef(42, 2, 3)).empty

    def test_a_swap_first_seen_without_the_list_is_still_told_when_it_comes(self) -> None:
        me = _layer(1, Place(42, 1, 3))
        assert own_plan(me, StackRef(42, 2, 3)).empty

        found = plan(
            delivered=_delivered(2),
            stored=_stored(me, _layer(2, Place(42, 2, 3)), _layer(3, Place(42, 3, 3))),
            truths={42: _stack(42, _pr(2), _pr(1), _pr(3))},
        )

        assert {(line.tracked_item_id, line.change) for line in found.lines} == {
            (10, Change.MOVED),
            (20, Change.MOVED),
        }


class TestTheBlock:
    def test_it_lists_the_other_tracked_layers_bottom_first(self) -> None:
        me = _layer(2, Place(42, 2, 3))
        others = [_layer(3, Place(42, 3, 3)), me, _layer(1, Place(42, 1, 3)), _layer(9)]

        found = view(me, others)

        assert found is not None
        assert found.place == Place(42, 2, 3)
        assert [(n.number, n.position, n.thread_id) for n in found.others] == [
            (1, 1, 100),
            (3, 3, 300),
        ]

    def test_a_pull_request_in_no_stack_has_no_view(self) -> None:
        assert view(_layer(1), []) is None

    def test_a_history_row_whose_position_an_open_layer_holds_is_not_listed(self) -> None:
        """#1 merged at 1 of 3 and was dropped; a new layer on top brought the stack back to 3."""
        me = _layer(2, Place(42, 1, 3))
        others = [
            _layer(1, Place(42, 1, 3), state="merged"),
            _layer(3, Place(42, 2, 3)),
            _layer(5, Place(42, 3, 3)),
        ]

        found = view(me, others)

        assert found is not None
        assert [n.number for n in found.others] == [3, 5]

    def test_a_place_from_before_the_stack_was_counted_again_is_not_listed(self) -> None:
        """#1 closed and GitHub dropped it: the rest are 1 and 2 of 2, and #1 still says 1 of 3."""
        me = _layer(2, Place(42, 1, 2))
        others = [_layer(1, Place(42, 1, 3), state="closed"), _layer(3, Place(42, 2, 2))]

        found = view(me, others)

        assert found is not None
        assert [n.number for n in found.others] == [3]

    def test_a_row_a_list_left_out_is_not_in_anybody_s_block(self) -> None:
        """#2 left with no delivery of its own yet, and #3 took its place: #1 lists only #3."""
        me = _layer(1, Place(42, 1, 3))
        others = [
            _layer(2, Place(42, 2, 3), listed=False),
            _layer(3, Place(42, 2, 3)),
            _layer(4, Place(42, 3, 3)),
        ]

        found = view(me, others)

        assert found is not None
        assert [(n.number, n.position) for n in found.others] == [(3, 2), (4, 3)]

    def test_a_stale_open_row_at_the_layer_s_own_position_is_not_listed(self) -> None:
        """#5 left without its own delivery yet, and #3 has since taken its place."""
        me = _layer(3, Place(42, 2, 2))
        others = [_layer(1, Place(42, 1, 2)), _layer(5, Place(42, 2, 2))]

        found = view(me, others)

        assert found is not None
        assert [n.number for n in found.others] == [1]


class TestTheLineKey:
    def test_the_same_line_from_the_same_revision_has_the_same_key(self) -> None:
        line = Line(10, Change.MOVED, Place(42, 2, 3), Place(42, 1, 3))

        assert line_key(line, 4) == line_key(line, 4) == "stack:4:moved:n42:2/3"

    def test_a_different_line_from_the_same_revision_has_its_own_key(self) -> None:
        """A retry after GitHub's answer changed says the new line, not nothing."""
        before = Line(10, Change.MOVED, Place(42, 2, 3), Place(42, 1, 3))
        after = Line(10, Change.MOVED, Place(42, 2, 4), Place(42, 1, 3))
        left = Line(10, Change.LEFT, None, Place(42, 1, 3))

        assert len({line_key(before, 4), line_key(after, 4), line_key(left, 4)}) == 3
        assert line_key(left, 4) == "stack:4:left:n42:1/3"

    def test_the_longest_key_fits_its_column(self) -> None:
        line = Line(10, Change.MOVED_STACK, Place(2**31 - 1, 2**31 - 1, 2**31 - 1), None)

        assert len(line_key(line, 2**31 - 1)) <= 64
