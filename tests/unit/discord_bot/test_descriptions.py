"""The description an item was opened with, where the block puts it and when it leaves it out.

The block said what an item was called, who was on it and what state it was in, and nothing about
what it was for. This is that missing part. Issue #75.

Most of what is here is about the cases where there is nothing to show, because those are the ones
that read as a broken bot rather than as a missing field: a label standing over an empty quote is
worse than no label, and the block has three separate ways of arriving at one.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import TypedDict

import pytest

from shannon.discord_bot.formatting import format_comment, format_issue, format_pull_request
from shannon.discord_bot.panels import PANEL_BUDGET, BlockKind
from shannon.discord_bot.safe_text import DESCRIPTION_PREVIEW_LIMIT
from shannon.domain.enums import ObjectType, Priority, Status
from shannon.domain.models import (
    Actor,
    CommentSnapshot,
    IssueSnapshot,
    Label,
    PullRequestSnapshot,
    RepositorySnapshot,
)
from shannon.github.mentions import MENTION_LIMIT
from tests.support.discord_markdown import headings_drawn

pytestmark = pytest.mark.unit

REPO = RepositorySnapshot(
    github_repo_id=1,
    owner="Canon-Regularis",
    name="Shannon-bot",
    html_url="https://github.com/Canon-Regularis/Shannon-bot",
)


class Common(TypedDict):
    """The fields a pull request and an issue share, typed so each is checked against both."""

    repository: RepositorySnapshot
    github_object_id: int
    number: int
    title: str
    html_url: str
    state: str
    author: Actor
    updated_at: datetime


COMMON: Common = {
    "repository": REPO,
    "github_object_id": 100,
    "number": 79,
    "title": "feat: add ability to ping tagged user",
    "html_url": "https://github.com/Canon-Regularis/Shannon-bot/pull/79",
    "state": "open",
    "author": Actor("Requiem-Saraph"),
    "updated_at": datetime(2026, 9, 16, 0, 27, tzinfo=UTC),
}
PULL_REQUEST = PullRequestSnapshot(**COMMON)
ISSUE = IssueSnapshot(**COMMON)
COMMENT = CommentSnapshot(
    repository=REPO,
    item_number=79,
    comment_id=999,
    object_type=ObjectType.PR,
    html_url="https://github.com/Canon-Regularis/Shannon-bot/pull/79#issuecomment-999",
    body="",
)

LABEL = "**Description:**"


def block(body: str, snapshot: PullRequestSnapshot | IssueSnapshot = PULL_REQUEST) -> str:
    """The card's words, cut to the budget, which is what a reader sees.

    Trimmed here rather than raw, because trimming moved out of the renderer and into the panel
    when the block became a card: the renderer says everything and the send decides what fits.
    """
    shown = replace(snapshot, body=body)
    card = (
        format_issue(shown, status=Status.NOT_REVIEWED, priority=Priority.UNSET)
        if isinstance(shown, IssueSnapshot)
        else format_pull_request(shown, status=Status.NOT_REVIEWED, priority=Priority.UNSET)
    )
    return card.trimmed().text


def described(
    body: str,
    mentions: dict[str, int],
    snapshot: PullRequestSnapshot | IssueSnapshot = PULL_REQUEST,
) -> str:
    """What stands under the label once the names the server knows are swapped in. Issue #259."""
    shown = replace(snapshot, body=body)
    card = (
        format_issue(shown, status=Status.NOT_REVIEWED, mentions=mentions)
        if isinstance(shown, IssueSnapshot)
        else format_pull_request(shown, status=Status.NOT_REVIEWED, mentions=mentions)
    )
    return card.trimmed().text.split(f"{LABEL}\n")[1]


class TestWhenThereIsSomethingToShow:
    def test_it_is_labelled_and_left_as_written(self) -> None:
        """Unquoted since issue #113, which asked for the `> ` markers to go and nothing
        else. The label stays: `requirements.md` lists it and it is not what the issue was
        about."""
        rendered = block("Lets a tag in a comment reach the person.")

        assert f"{LABEL}\nLets a tag in a comment reach the person." in rendered
        assert "> " not in rendered.split(LABEL)[1], "the markers #113 objected to are back"

    def test_it_comes_after_everything_else(self) -> None:
        """The fields are what a reader scanning a channel wants; this is the prose under them.
        It is also what `fit` drops first, which is the right thing to lose."""
        rendered = block("why this exists")

        assert rendered.index("**Last Updated:**") < rendered.index(LABEL)

    def test_an_issue_gets_one_too(self) -> None:
        assert LABEL in block("why this exists", ISSUE)

    def test_a_heading_stays_a_heading_and_a_list_stays_a_list(self) -> None:
        """Issue #125. A list used to be rewritten to a bullet Discord would not escape back,
        because everything after it escaped a line-leading dash. Nothing escapes a description
        now, so a dash is what it was on GitHub.

        A heading went, because the card had one voice already, until issue #245 asked for the
        sections a description is written in. It arrives as a heading now, under the label.
        """
        rendered = block("## Summary\n\n- one\n- two")

        assert f"{LABEL}\n## Summary\n\n- one\n- two" in rendered
        assert "\\" not in rendered.split(LABEL)[1]

    def test_the_sections_issue_245_was_written_in(self) -> None:
        rendered = block(
            "Possible workarounds include the following:\n\n"
            "## Language-Specific Time Multipliers\n"
            "- C / C++ (base):  `1.0x`\n\n"
            "## CPU Time vs Wall-Clock Time\n"
            "`Isolate` (which we are using) can be used to track actual CPU time."
        )

        assert headings_drawn(rendered.split(LABEL)[1]) == [
            (2, "Language-Specific Time Multipliers"),
            (2, "CPU Time vs Wall-Clock Time"),
        ]

    def test_a_heading_in_a_list_item_arrives_bold(self) -> None:
        """Discord draws no heading inside a list item, and shows the hashes instead."""
        assert f"{LABEL}\n- **Step one**\n- **Step two**" in block("- ## Step one\n- ## Step two")

    def test_a_plus_becomes_a_dash_because_discord_reads_one_and_not_the_other(self) -> None:
        assert f"{LABEL}\n- one\n- two" in block("+ one\n+ two")

    def test_a_quote_is_a_quote(self) -> None:
        assert f"{LABEL}\n> said this" in block("> said this")


class TestTheCommitsItNames:
    """Issue #186. A hash in a description links to the commit, in the item's own repository."""

    COMMITS = "https://github.com/Canon-Regularis/Shannon-bot/commit"

    def test_a_hash_links_into_the_items_repository(self) -> None:
        rendered = block("Builds on 0123abc.")

        assert f"{LABEL}\nBuilds on [0123abc]({self.COMMITS}/0123abc)." in rendered

    def test_an_issues_description_links_them_too(self) -> None:
        assert f"[0123abc]({self.COMMITS}/0123abc)" in block("Broken since 0123abc.", ISSUE)

    def test_another_repositorys_commit_links_there(self) -> None:
        rendered = block("Ported from octo/lib@0123abc.")

        assert "[octo/lib@0123abc](https://github.com/octo/lib/commit/0123abc)" in rendered

    def test_a_hash_in_the_title_above_it_is_left_as_written(self) -> None:
        """Only the description. The fields are escaped text, as every field this bot writes is."""
        rendered = block("Nothing to link.", replace(PULL_REQUEST, title="Revert 0123abc"))

        fields = rendered.split(LABEL)[0]
        assert "Revert 0123abc" in fields
        assert "](" not in fields


class TestWhenThereIsNothingToShow:
    @pytest.mark.parametrize(
        "body",
        ["", "   ", "\n\n\n", "## ", "<!-- just a template comment -->"],
        ids=["empty", "spaces", "newlines", "a bare heading", "a comment"],
    )
    def test_no_label_and_no_section(self, body: str) -> None:
        """Asked of the rendered text and never of the body. A body of whitespace is truthy, and
        so is one of nothing but markdown markers, and either would leave the label standing over
        an empty quote."""
        rendered = block(body)

        assert LABEL not in rendered
        assert rendered.rstrip().endswith(":f>"), "the block should end on Last Updated"


class TestNothingUntrustedGetsThrough:
    """A description is written by whoever opened the item, which on a public repository is
    anybody. It is escaped exactly as a comment body is. Since issue #259 the @names it writes
    resolve into mentions as a comment's do, because the bot built those itself from accounts that
    were linked; what an author typed as a mention - a raw `<@id>`, a role, `@everyone`, `@here` -
    is still defused, whoever it was meant for.
    """

    @pytest.mark.parametrize("written", ["<@1234567890>", "<@&999>", "@everyone", "@here"])
    def test_it_cannot_ping(self, written: str) -> None:
        rendered = block(f"please look {written} now")

        assert written not in rendered
        assert "now" in rendered

    def test_bold_is_shown_as_bold(self) -> None:
        """Issue #125, as a test. This used to be in the list above, because everything a
        description carried was escaped. What made that necessary was the description sitting in
        the same message as the field rows, and since issue #116 it does not.
        """
        assert "**SHIPPED BY ADMIN**" in block("please look **SHIPPED BY ADMIN** now")

    def test_a_subtext_marker_cannot_speak_in_the_bots_own_voice(self) -> None:
        """`-#` renders small and grey, which is how every footnote this bot writes is written.
        It was dead before issue #125 only by accident: the escaping put a backslash in front of a
        line-leading dash, and nothing escapes a description now.
        """
        rendered = block("-# posted by the maintainers")

        assert "-# posted by the maintainers" not in rendered
        assert "posted by the maintainers" in rendered

    def test_a_linked_name_is_a_mention(self) -> None:
        """Issue #259. This said the opposite until then, on the grounds that the block is
        rewritten on every delivery. It is, and an edit rings nobody whatever it says: whether the
        name rings is the allow-list's to decide, on the one post that opens the thread."""
        rendered = format_pull_request(
            replace(PULL_REQUEST, body="ask @octocat"),
            status=Status.NOT_REVIEWED,
            mentions={"octocat": 4242},
        )

        assert f"{LABEL}\nask <@4242>" in rendered.text

    def test_it_cannot_forge_a_row_among_the_fields(self) -> None:
        """A forged row can be written, and it cannot be written WHERE it would be read as one.

        This test used to assert the string could not appear at all, on the grounds that the block
        is read by eye as `**Label:** value` rows and a description sat inside it. That stopped
        being true at issue #116: the rows are one component and the description is another, with
        a rule between them and its own label above it. So what must stay impossible is a forged
        row landing AMONG the rows, which is now structural rather than a matter of escaping.
        """
        card = format_pull_request(
            # Spelled the way the card itself spells a status since #147, so this forges a row
            # that is character-for-character one the bot would have written.
            replace(PULL_REQUEST, body="**Status:** Done"),
            status=Status.NOT_REVIEWED,
            priority=Priority.UNSET,
        )
        fields = next(part for part in card.blocks if part.kind is BlockKind.FIELDS)
        described = next(part for part in card.blocks if part.kind is BlockKind.BODY)

        assert "**Status:** Done" not in fields.text
        assert "**Status:** Not reviewed" in fields.text
        assert "**Status:** Done" in described.text

    def test_the_bold_markers_stay_balanced(self) -> None:
        """A block built of matched pairs with an odd number in it restyles every line below."""
        for written in ("**", "*", "***unclosed", "a ** b"):
            assert block(written).count("**") % 2 == 0, written

    def test_an_open_fence_is_closed(self) -> None:
        """The marker that swallows every line after it rather than restyling one."""
        for written in ("```", "```py\ncode", "a ``` b"):
            assert block(written).count("```") % 2 == 0, written


class TestTheNamesItWrites:
    """Issue #259. A tag in a description reaches the person, as a tag in a comment does.

    Swapped through the same pair a comment uses, so everything a comment leaves as written is left
    here too. The one difference is a team, which stays as written rather than becoming a role.
    """

    def test_an_unlinked_name_stays_as_written(self) -> None:
        """The two names the issue was reported with, neither linked here."""
        written = "for @a-dish12 and @matthew831709 to be able to use the figures"

        assert described(written, {"octocat": 4242}) == written

    def test_a_linked_name_beside_an_unlinked_one(self) -> None:
        assert described("ask @a-dish12 and @matthew831709", {"a-dish12": 4242}) == (
            "ask <@4242> and @matthew831709"
        )

    def test_the_case_it_was_written_in_does_not_matter(self) -> None:
        assert described("ask @OctoCat", {"octocat": 4242}) == "ask <@4242>"

    def test_an_issues_description_carries_them_too(self) -> None:
        assert described("ask @octocat", {"octocat": 4242}, ISSUE) == "ask <@4242>"

    def test_a_team_is_never_a_role_mention(self) -> None:
        """A role cannot be muted, and the block goes out again on every `/refresh` and
        `/regenerate`. The slug matching a linked login proves the person is not put in its place
        either."""
        said = described("ask @octo-org/octocat", {"octocat": 4242})

        assert said == "ask @octo-org/octocat"
        assert "<@&" not in said

    @pytest.mark.parametrize(
        "written",
        ["run `@octocat` first", "```\n@octocat\n```", "write to octocat@example.com"],
        ids=["a code span", "a fence", "an email address"],
    )
    def test_what_github_does_not_read_as_a_name_stays_as_written(self, written: str) -> None:
        assert "<@4242>" not in described(written, {"octocat": 4242})

    def test_the_rows_are_never_rewritten(self) -> None:
        """A login may be all digits. The author row holds the `<@7>` this built for monalisa,
        and a swap over the rows would read the 7 in it as a name."""
        card = format_pull_request(
            replace(PULL_REQUEST, author=Actor("monalisa"), body="ask @7"),
            status=Status.NOT_REVIEWED,
            mentions={"monalisa": 7, "7": 4242},
        )
        fields = next(part for part in card.blocks if part.kind is BlockKind.FIELDS)

        assert "**Author:** <@7>" in fields.text
        assert card.text.split(LABEL)[1] == "\nask <@4242>"

    def test_only_ten_names_become_mentions(self) -> None:
        """The budget a comment has. The eleventh is shown, and is nobody's ping."""
        logins = [f"u{i}" for i in range(MENTION_LIMIT + 1)]
        said = described(
            " ".join(f"@{login}" for login in logins),
            {login: 1000 + i for i, login in enumerate(logins)},
        )

        assert f"<@{1000 + MENTION_LIMIT - 1}>" in said
        assert said.endswith(f"@u{MENTION_LIMIT}")

    def test_a_name_repeated_to_the_limit_keeps_the_description(self) -> None:
        """Each `@a` grows by twenty characters when it is swapped, after the preview limit has
        been counted. Cut to the room the rows leave, as a comment is, rather than dropped whole by
        the panel for being over it."""
        body = " ".join(["@a"] * (DESCRIPTION_PREVIEW_LIMIT // 3))
        card = format_pull_request(
            replace(PULL_REQUEST, body=body), status=Status.NOT_REVIEWED, mentions={"a": 2**64 - 1}
        )

        assert card.length() <= PANEL_BUDGET
        assert card.trimmed().text.split(LABEL)[1].startswith(f"\n<@{2**64 - 1}>")

    def test_a_name_in_a_search_link_is_read_as_a_comment_reads_it(self) -> None:
        """Pinned rather than fixed. An `@` after `=` is read as a name, which is what a comment
        already does; the two are one rule and change together or not at all."""
        written = "see https://github.com/search?q=@octocat"
        comment = format_comment(replace(COMMENT, body=written), {"octocat": 4242})

        assert described(written, {"octocat": 4242}) == "see https://github.com/search?q=<@4242>"
        assert "search?q=<@4242>" in comment.text


class TestWhenThereIsTooMuch:
    def test_a_long_description_is_cut_and_marked(self) -> None:
        rendered = block("w" * (DESCRIPTION_PREVIEW_LIMIT + 200))

        # Counted in the section rather than the whole block, because `Reviewers` has a w in it.
        assert rendered.endswith("…")
        assert rendered.split(LABEL)[1].count("w") == DESCRIPTION_PREVIEW_LIMIT

    def test_the_block_still_fits_a_card(self) -> None:
        assert len(block("*" * DESCRIPTION_PREVIEW_LIMIT)) <= PANEL_BUDGET

    def test_a_card_with_no_room_drops_the_description_whole(self) -> None:
        """The label can no longer be left standing over nothing, and not because somebody is
        careful about it. The label and the text under it are ONE block, and a panel over budget
        drops whole blocks from the end, so the two cannot be separated by a trim at all.

        This used to be arranged by arithmetic in `_with_the_description`, which measured the
        assembled string and threw the description away if the pair did not fit. The rule is the
        same and the structure now enforces it.
        """
        crowded = replace(PULL_REQUEST, title="T" * 4000, body="w" * DESCRIPTION_PREVIEW_LIMIT)

        rendered = format_pull_request(crowded, status=Status.NOT_REVIEWED).trimmed()

        assert LABEL not in rendered.text, "a label was left standing over nothing"
        assert rendered.length() <= PANEL_BUDGET

    def test_everything_at_once_still_fits_discord(self) -> None:
        """Every field at its widest and a description on top, which is the shape that actually
        overflows. Written out rather than left to the property tests: two hundred generated
        examples never put a full block and a full description together, so with the trimming
        taken out they went on passing while this renders at over two thousand characters.
        """
        crowded = replace(
            PULL_REQUEST,
            title="t" * 200,
            assignees=tuple(Actor("a" * 40) for _ in range(30)),
            reviewers=tuple(Actor("r" * 40) for _ in range(30)),
            labels=tuple(Label("l" * 200) for _ in range(30)),
            body="w" * 3000,
        )

        assert format_pull_request(crowded, status=Status.NOT_REVIEWED).trimmed().length() <= (
            PANEL_BUDGET
        )

    def test_a_description_that_does_fit_is_shown_whole(self) -> None:
        """The other side of the same branch, or the test above passes against a block that never
        shows a description at all."""
        rendered = block("w" * 400)

        assert LABEL in rendered
        assert rendered.split(LABEL)[1].count("w") == 400
