"""What a merge stack's lines and its block row look like. Issue #289.

The exact strings are asserted, as the other line files do: they are the whole of what a reader
sees. The one piece of somebody else's text is the branch a stack landed on, which is fenced and
defused, so a branch named after a member's mention rings nobody.
"""

from __future__ import annotations

import pytest

from shannon.discord_bot.formatting import (
    format_base_change,
    format_merged_here,
    format_stack_change,
    format_stack_note,
    format_stack_row,
)
from shannon.discord_bot.panels import Accent
from shannon.domain.stacks import (
    Change,
    Line,
    Neighbour,
    Note,
    Place,
    StackNote,
    StackView,
    note_key,
)

pytestmark = pytest.mark.unit


class TestALayersOwnPlace:
    def test_joining_says_where_it_sits(self) -> None:
        said = format_stack_change(Line(1, Change.JOINED, Place(42, 2, 3), None))

        assert said.text == "### 📚 Joined stack #42\nLayer 2 of 3."
        assert said.accent is Accent.SAID

    def test_moving_says_where_it_sits_now_and_where_it_was(self) -> None:
        said = format_stack_change(Line(1, Change.MOVED, Place(42, 3, 4), Place(42, 2, 3)))

        assert said.text == "### 📚 Moved in stack #42\nNow layer 3 of 4. Was 2 of 3."

    def test_moving_to_another_stack_names_the_old_one(self) -> None:
        said = format_stack_change(Line(1, Change.MOVED_STACK, Place(43, 1, 2), Place(42, 2, 3)))

        assert said.text == "### 📚 Moved to stack #43\nWas in stack #42. Now layer 1 of 2."

    def test_leaving_names_the_stack_it_left(self) -> None:
        said = format_stack_change(Line(1, Change.LEFT, None, Place(42, 2, 3)))

        assert said.text == "### 📚 Left stack #42"


class TestTheStackAroundIt:
    def test_a_new_bottom(self) -> None:
        said = format_stack_note(StackNote(1, Note.BOTTOM, 42, note_key(Note.BOTTOM, 42)))

        assert said.text == "### 📚 Now the bottom of stack #42\nEvery layer below it is merged."
        assert said.accent is Accent.SAID

    def test_a_block_names_the_layer_that_closed(self) -> None:
        said = format_stack_note(
            StackNote(1, Note.BLOCKED, 42, note_key(Note.BLOCKED, 42, about=101), about=101)
        )

        assert said.text == (
            "### ⛔ Blocked: #101 closed without merging\n#101 is below this one in stack #42."
        )
        assert said.accent is Accent.CLOSED

    def test_a_landing_counts_its_layers_and_names_its_branch(self) -> None:
        said = format_stack_note(
            StackNote(1, Note.LANDED, 42, note_key(Note.LANDED, 42), about=3, into="main")
        )

        assert said.text == "### ✅ Stack #42 landed\nAll 3 layers are merged into `main`."
        assert said.accent is Accent.MERGED

    def test_a_landing_whose_count_is_not_known_gives_none(self) -> None:
        said = format_stack_note(
            StackNote(1, Note.LANDED, 42, note_key(Note.LANDED, 42), about=0, into="main")
        )

        assert said.text == "### ✅ Stack #42 landed\nEvery layer not closed is merged into `main`."

    def test_a_one_layer_landing_says_so(self) -> None:
        said = format_stack_note(StackNote(1, Note.LANDED, 42, note_key(Note.LANDED, 42), about=1))

        assert said.text == "### ✅ Stack #42 landed\nIts one layer is merged."

    def test_a_branch_named_after_a_mention_rings_nobody(self) -> None:
        """Git allows `<@1234>` in a branch name; a code span alone would still ring them."""
        said = format_stack_note(
            StackNote(1, Note.LANDED, 42, note_key(Note.LANDED, 42), about=2, into="<@1234>")
        )

        assert "<@1234>" not in said.text
        assert said.text.startswith("### ✅ Stack #42 landed\nAll 2 layers are merged into `")


class TestTheBlockRow:
    def test_it_links_every_other_tracked_layer(self) -> None:
        row = format_stack_row(
            StackView(Place(42, 2, 3), (Neighbour(101, 1, 7001), Neighbour(103, 3, 7003)))
        )

        assert row == "#42 · layer 2 of 3 · #101 <#7001> · #103 <#7003>"

    def test_a_layer_with_no_thread_is_named_without_a_link(self) -> None:
        row = format_stack_row(StackView(Place(42, 1, 2), (Neighbour(102, 2, None),)))

        assert row == "#42 · layer 1 of 2 · #102"


class TestAChain:
    """Pull requests stacked by hand. #7 is a pull request here, never a stack's number."""

    def test_the_row_names_it_after_its_bottom_pull_request(self) -> None:
        place = Place(7, 2, 3, native=False)
        row = format_stack_row(StackView(place, (Neighbour(7, 1, 7007), Neighbour(9, 3, None))))

        assert row == "Chain from #7 · layer 2 of 3 · #7 <#7007> · #9"

    def test_the_bottom(self) -> None:
        said = format_stack_note(StackNote(1, Note.BOTTOM, 7, "k", native=False))

        assert said.text == (
            "### 📚 Now the bottom of the chain from #7\nEvery layer below it is merged."
        )

    def test_blocked(self) -> None:
        said = format_stack_note(StackNote(1, Note.BLOCKED, 7, "k", about=8, native=False))

        assert said.text == (
            "### ⛔ Blocked: #8 closed without merging\n#8 is below this one in the chain from #7."
        )

    def test_landed(self) -> None:
        said = format_stack_note(StackNote(1, Note.LANDED, 7, "k", into="main", native=False))

        assert said.text == (
            "### ✅ Chain from #7 landed\nEvery layer in it is merged into `main`."
        )


class TestTheBranchesAround:
    def test_a_new_base(self) -> None:
        said = format_base_change(now="main", was="feat-7")

        assert said.text == "### 🎯 Now targets `main`\nWas `feat-7`."

    def test_a_branch_named_like_a_mention_rings_nobody(self) -> None:
        said = format_base_change(now="<@1>", was="<@2>").text

        assert "<@1>" not in said
        assert "<@2>" not in said

    def test_a_merge_into_this_one_s_branch(self) -> None:
        assert format_merged_here(13, 7013).text == (
            "### 🟣 #13 was merged into this branch\n<#7013>"
        )
        assert format_merged_here(13, None).text == "### 🟣 #13 was merged into this branch"
