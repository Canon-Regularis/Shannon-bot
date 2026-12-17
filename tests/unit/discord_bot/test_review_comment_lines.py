"""One inline review comment, as a line in a thread.

Issue #107. The comment body goes through the same quoting every other note does, so what is worth
pinning here is the half above it: which file and which line, said in a way that survives a path
somebody chose to be awkward about.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from shannon.discord_bot.formatting import format_review_comment
from shannon.discord_bot.panels import PANEL_BUDGET, BlockKind
from shannon.discord_bot.safe_text import REVIEW_PATH_LIMIT, clipped_path
from shannon.domain.models import Actor, RepositorySnapshot, ReviewCommentSnapshot

pytestmark = pytest.mark.unit

REPO = RepositorySnapshot(
    github_repo_id=1,
    owner="Canon-Regularis",
    name="Shannon-bot",
    html_url="https://github.com/Canon-Regularis/Shannon-bot",
)

COMMENT = ReviewCommentSnapshot(
    repository=REPO,
    item_number=7,
    comment_id=1,
    html_url="https://github.com/Canon-Regularis/Shannon-bot/pull/7#discussion_r1",
    body="This claim wants giving back on cancellation too.",
    path="shannon/services/notes.py",
    line=205,
    author=Actor("monalisa", 200),
    created_at=datetime(2026, 8, 11, 10, 30, tzinfo=UTC),
)


def said(snapshot: ReviewCommentSnapshot, mentions: Mapping[str, int] | None = None) -> str:
    """The heading, which is where the file and the line are."""
    return format_review_comment(snapshot, mentions=mentions).blocks[0].text


class TestWhereTheCommentIs:
    def test_a_single_line(self) -> None:
        assert said(COMMENT).startswith(
            "**monalisa** commented on `shannon/services/notes.py` L205"
        )

    def test_a_range(self) -> None:
        assert "L200-205" in said(replace(COMMENT, start_line=200))

    def test_a_whole_file_names_no_line(self) -> None:
        """A file-level comment empties both the current line and the original one, which is what
        tells it apart from one the diff has moved under."""
        line = said(replace(COMMENT, line=None))

        assert "`shannon/services/notes.py`" in line
        assert "L205" not in line
        assert "outdated" not in line

    def test_an_outdated_comment_says_so(self) -> None:
        """The number points at where the comment was written, not at where the file is now.
        Saying which is the difference between a stale pointer and a wrong one."""
        assert "L205 (outdated)" in said(replace(COMMENT, line=None, original_line=205))

    def test_a_comment_with_no_path_says_nothing_about_a_file(self) -> None:
        assert said(replace(COMMENT, path="")) == "**monalisa** commented <t:1786444200:f>"


class TestWhoLeftIt:
    def test_a_reply_is_told_apart_from_a_first_comment(self) -> None:
        """Two people talking on one line reads as two unrelated comments otherwise."""
        assert said(replace(COMMENT, in_reply_to_id=98765)).startswith("**monalisa** replied on")

    def test_a_linked_account_is_a_mention(self) -> None:
        assert said(COMMENT, mentions={"monalisa": 4242}).startswith("**<@4242>** commented")

    def test_an_unlinked_account_is_named_in_plain_text(self) -> None:
        assert said(COMMENT).startswith("**monalisa**")


BEEDWARE = Actor("beedware", 3001)
NEMETH = Actor("nemeth06", 3002)
REPLY = replace(COMMENT, in_reply_to_id=98765, replying_to=(BEEDWARE,))


class TestWhoItAnswers:
    """Issue #231. A reply names whoever wrote in its thread before it, which is who it rings."""

    def test_a_reply_names_whoever_it_answers(self) -> None:
        assert said(REPLY).startswith(
            "**monalisa** replied to beedware on `shannon/services/notes.py` L205"
        )

    def test_somebody_linked_is_a_mention(self) -> None:
        """The mention is what rings them. The allow-list beside it only permits that."""
        assert "replied to <@3030> on" in said(REPLY, mentions={"beedware": 3030})

    def test_everybody_it_answers_is_named_in_the_order_given(self) -> None:
        line = said(replace(REPLY, replying_to=(BEEDWARE, NEMETH)), mentions={"nemeth06": 3131})

        assert "replied to beedware, <@3131> on" in line

    def test_a_name_it_answers_is_escaped_like_the_authors(self) -> None:
        """A login is GitHub-authored text, wherever in the heading it goes."""
        assert "replied to foo\\_bar on" in said(replace(REPLY, replying_to=(Actor("foo_bar"),)))

    def test_a_comment_that_opens_a_thread_names_nobody_whatever_it_carries(self) -> None:
        """`in_reply_to_id` is asked first, so nothing but a reply can name anybody."""
        assert said(replace(REPLY, in_reply_to_id=None)).startswith("**monalisa** commented on")

    def test_a_reply_with_no_path_still_names_them(self) -> None:
        assert said(replace(REPLY, path="")) == "**monalisa** replied to beedware <t:1786444200:f>"

    def test_ten_long_names_still_leave_room_for_the_body_and_the_link(self) -> None:
        """The heading is the first block and a panel over budget drops from the end, so the
        names it answers must not be able to push the comment out of its own message."""
        crowd = tuple(Actor(f"{index:02d}" + "x" * 37) for index in range(10))
        rendered = format_review_comment(
            replace(REPLY, replying_to=crowd, path="a/" * 2000 + "module.py")
        )

        assert rendered.length() <= PANEL_BUDGET
        assert rendered.blocks[1].text == "This claim wants giving back on cancellation too."
        assert rendered.blocks[-1].text.endswith("#discussion_r1>")


class TestWhatItCarries:
    def test_the_body_is_a_block_of_its_own_with_nothing_on_the_front_of_it(self) -> None:
        """Unquoted since issue #113. The rule above it is what separates somebody else's
        words from the line naming where they wrote them."""
        body = format_review_comment(COMMENT).blocks[1]

        assert body.kind is BlockKind.BODY
        assert body.text == "This claim wants giving back on cancellation too."

    def test_the_link_back_is_the_last_block(self) -> None:
        last = format_review_comment(COMMENT).blocks[-1]

        assert last.kind is BlockKind.FOOTNOTE
        assert last.text == "<https://github.com/Canon-Regularis/Shannon-bot/pull/7#discussion_r1>"

    def test_an_empty_body_leaves_the_block_out_rather_than_drawing_a_rule(self) -> None:
        """An approval with nothing written on it is the common case, and a rule across an
        empty card reads as a renderer that gave up halfway."""
        rendered = format_review_comment(replace(COMMENT, body=""))

        assert [block.kind for block in rendered.blocks] == [
            BlockKind.HEADING,
            BlockKind.FOOTNOTE,
        ]
        assert "commented on" in rendered.text


class TestWhatTheBodyKeeps:
    """Issue #166. An inline note on a diff is a comment, and was stale in the same way."""

    def test_markup_is_shown_as_it_was_written(self) -> None:
        said = format_review_comment(replace(COMMENT, body="use `cls` here\n- not `self`")).text

        assert "`cls`" in said
        assert "- not `self`" in said

    def test_a_suggestion_block_survives(self) -> None:
        """The most common markdown in an inline comment by far, and the one most obviously
        broken when every backtick arrived backslashed."""
        fenced = "```suggestion\nreturn None\n```"

        said = format_review_comment(replace(COMMENT, body=fenced)).text

        assert fenced in said
        assert said.count("```") % 2 == 0

    def test_a_hash_in_the_body_links_to_its_commit(self) -> None:
        """Issue #186. An inline note on a diff names commits more often than anything else."""
        body = format_review_comment(replace(COMMENT, body="Moved here in 0123abc.")).blocks[1]

        assert body.text == (
            "Moved here in "
            "[0123abc](https://github.com/Canon-Regularis/Shannon-bot/commit/0123abc)."
        )

    def test_a_hash_inside_a_suggestion_stays_code(self) -> None:
        """A suggestion is code GitHub would apply, and a link in it would be applied with it."""
        fenced = "```suggestion\nrevert_to = 0123abc\n```"

        said = format_review_comment(replace(COMMENT, body=fenced)).text

        assert fenced in said
        assert "/commit/" not in said

    def test_a_suggestion_keeps_its_comments_and_its_added_lines(self) -> None:
        """Issue #245. The heading rule used to strip a comment's hash inside a suggestion, and the
        bullet rule turned an added line into a removed one."""
        fenced = "```suggestion\n# keep the lock\n+ return None\n```"

        said = format_review_comment(replace(COMMENT, body=fenced)).text

        assert fenced in said

    def test_a_heading_in_the_body_is_drawn(self) -> None:
        """Issue #245."""
        body = format_review_comment(replace(COMMENT, body="## Why\nIt leaks.")).blocks[1]

        assert body.text == "## Why\nIt leaks."


class TestAPathNobodyChoseCarefully:
    def test_a_mention_in_a_file_name_does_not_ring_anybody(self) -> None:
        """A code span stops markdown reading a name. It does not stop Discord reading a mention,
        and `<@1234>` is a legal file name on every platform this runs against."""
        line = said(replace(COMMENT, path="<@1234>.py"))

        assert "<@1234>" not in line
        assert "1234" in line

    def test_a_backtick_cannot_break_out_of_the_span(self) -> None:
        line = said(replace(COMMENT, path="we`ird.py"))

        assert line.count("``") >= 1

    def test_a_path_too_long_to_print_keeps_its_file_name(self) -> None:
        """Cut at the front, because the end of a path is the part anybody reading it wants."""
        clipped = clipped_path("a/" * 200 + "module.py")

        assert len(clipped) == REVIEW_PATH_LIMIT
        assert clipped.endswith("module.py")
        assert clipped.startswith("…")

    def test_a_short_path_is_left_alone(self) -> None:
        assert clipped_path("shannon/services/notes.py") == "shannon/services/notes.py"

    def test_a_path_long_enough_to_be_the_whole_message_still_leaves_room_for_the_rest(
        self,
    ) -> None:
        """The reason the limit exists. The file and line are the FIRST block of the card and
        a panel over budget drops from the end, so an unbounded path would take the body and the
        link with it rather than being cut itself."""
        rendered = format_review_comment(replace(COMMENT, path="a/" * 2000 + "module.py"))

        assert rendered.length() <= PANEL_BUDGET
        assert rendered.blocks[1].text == "This claim wants giving back on cancellation too."
        assert rendered.blocks[-1].text.endswith("#discussion_r1>")
