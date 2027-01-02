"""Turning GitHub's project board JSON into cards this bot can mirror.

The shapes here come from GitHub's published REST documentation for user-owned Projects v2, not
from a live board: the token this was built with cannot read projects. Every field is checked
before it is read for that reason, so a shape that turns out to differ costs one unread card
rather than a poll that dies.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, ClassVar

import pytest

from shannon.domain.enums import ObjectType, Priority, Status
from shannon.github.errors import (
    GitHubAuthError,
    GitHubNotFoundError,
    GitHubRateLimitError,
    GitHubRefusedError,
    GitHubUnavailableError,
    NoStatusFieldError,
)
from shannon.github.paging import PagedRead
from shannon.github.projects import (
    PAGE_SIZE,
    UNREADABLE,
    BoardColumn,
    CardMove,
    HttpProjectBoards,
    parse_item,
)
from shannon.metrics import Operation
from tests.fakes.board_credentials import FakeBoardCredentials

PROJECT = 3

# What an issue card carries in place of a draft's bare title.
WRAPPED = {
    "id": 2807646438,
    "number": 1093,
    "title": "Code scanning: status at the org level",
    "html_url": "https://github.com/monalisa/hello-world/issues/1093",
    "state": "open",
}


def draft(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": 74106766,
        "node_id": "PVTI_lADNJr_OAJfQ484EaseO",
        "project_url": f"https://api.github.com/users/monalisa/projectsV2/{PROJECT}",
        "content_type": "DraftIssue",
        "archived_at": None,
        "updated_at": "2026-08-17T19:08:55Z",
        "content": {"title": "Write the migration runbook", "body": None},
        "fields": [
            {
                "id": 39516,
                "name": "Title",
                "data_type": "title",
                "value": {"raw": "Write the migration runbook", "html": "Write the runbook"},
            },
            {
                "id": 39518,
                "name": "Status",
                "data_type": "single_select",
                "value": {
                    "id": "0b6e37be",
                    "name": {"raw": "In Progress", "html": "In Progress"},
                    "color": "GRAY",
                },
            },
        ],
    }
    payload.update(overrides)
    return payload


class FakeJson:
    """An HTTP client that answers each path with whatever it was given.

    `get_pages` is a generator because the real one is: the project endpoints paginate by a
    cursor in the Link header, so the client follows it rather than counting pages, and a fake
    that answered with a plain list would let a caller that still counted pages pass.
    """

    def __init__(self, pages: list[Any] | None = None, *, etag: str | None = None, **bodies: Any):
        self.bodies = bodies
        self.pages = pages
        self.calls: list[tuple[str, dict[str, Any]]] = []
        # What this board hands out as a validator, and None by default. A board that offers none
        # is one the reader cannot cache against, so every test written before conditional reads
        # existed keeps reading the board whole exactly as it did. A test about the conditional
        # path names an etag and gets a board that answers 304 to its own.
        self.etag = etag
        self.asked_with: list[str | None] = []

    async def get_json(self, path: str, *, operation: Operation, **params: Any) -> Any:
        self.calls.append((path, params))
        if path.endswith("/fields"):
            return self.bodies.get("fields", [])
        if "/items/" in path:
            # One card read on its own, issue #198. Before the board's own path, which it is under.
            return self.bodies.get("card", {})
        if "/projectsV2/" in path:
            # One board, opened by number. `list_board_items` pages instead, so nothing else
            # reaches this by that path.
            return self.bodies.get("one_board", {})
        if path.endswith("/projectsV2"):
            return self.bodies.get("boards", [])
        # The account lookup that decides the prefix. A person by default, which is the prefix
        # every board was read under before there was a choice.
        return self.bodies.get("account", {"type": "User"})

    async def get_pages(
        self, path: str, *, operation: Operation, **params: Any
    ) -> AsyncIterator[Any]:
        self.calls.append((path, params))
        if path.endswith("/projectsV2"):
            yield self.bodies.get("boards", [])
            return
        for page in self.pages if self.pages is not None else [self.bodies.get("items", [])]:
            yield page

    async def get_pages_since(
        self,
        path: str,
        *,
        operation: Operation,
        etag: str | None = None,
        owner: str = "",
        **params: Any,
    ) -> PagedRead:
        """The conditional read, modelled closely enough to be worth testing against.

        It answers 304 only to its OWN validator, which is what GitHub does: a tag from a different
        request describes a different body, so it cannot match.

        The validator is withheld for a list that arrived in more than one page, because the real
        client withholds it there for a reason worth preserving in the fake - GitHub's ETag covers
        one response body, so one page of several speaks for none of the rest. A fake that handed
        one out anyway would let a reader that trusted it pass.
        """
        self.calls.append((path, params))
        self.asked_with.append(etag)
        if etag is not None and etag == self.etag:
            return PagedRead(etag=etag, pages=None)

        pages = tuple(self.pages) if self.pages is not None else (self.bodies.get("items", []),)
        return PagedRead(etag=self.etag if len(pages) == 1 else None, pages=pages)


class TestReadingOneCard:
    def test_a_draft_card_becomes_a_ticket(self) -> None:
        item = parse_item(draft(), PROJECT)

        assert item is not None
        assert item.item_id == 74106766
        assert item.title == "Write the migration runbook"
        assert item.column == "In Progress"

    def test_the_column_is_read_out_of_the_nested_name(self) -> None:
        """A single-select value's `name` is an object here, unlike every other name in this
        API. Read as a string it comes back None and every card looks statusless."""
        item = parse_item(draft(), PROJECT)

        assert item is not None
        assert item.column == "In Progress"

    def test_a_card_links_to_the_board_it_lives_on(self) -> None:
        """A draft has no page of its own, so the board is the nearest true link."""
        item = parse_item(draft(), PROJECT)

        assert item is not None
        assert item.html_url == f"https://github.com/users/monalisa/projects/{PROJECT}"

    def test_a_card_with_no_status_set_has_no_column(self) -> None:
        item = parse_item(draft(fields=[]), PROJECT)

        assert item is not None
        assert item.column is None
        assert item.title == "Write the migration runbook", "it lost the title with the fields"


# The board's own fields, as a real board answered for a real draft card. Copied from the wire
# rather than invented: a single-select carries its chosen option under a `name` that is itself a
# `{raw, html}` pair, a story point is a single-select of zero-padded strings and not a number, and
# an iteration is the one shape in this API that is nobody else's.
BOARD_FIELDS: list[dict[str, Any]] = [
    {
        "id": 353672863,
        "name": "Assignees",
        "data_type": "assignees",
        "value": [
            {"login": "hubot", "id": 100, "avatar_url": "https://avatars.githubusercontent.com/u/1"}
        ],
    },
    {
        "id": 353672865,
        "name": "Labels",
        "data_type": "labels",
        "value": [{"name": "high priority", "color": "b60205"}],
    },
    {
        "id": 353672876,
        "name": "Priority",
        "data_type": "single_select",
        "value": {"id": "79628723", "name": {"raw": "HIGH", "html": "HIGH"}, "color": "RED"},
    },
    {
        "id": 353672877,
        "name": "Story Point",
        "data_type": "single_select",
        "value": {"id": "61c53f5d", "name": {"raw": "21", "html": "21"}, "color": "PINK"},
    },
    {
        "id": 353672878,
        "name": "Iteration",
        "data_type": "iteration",
        "value": {
            "id": "01da4d3e",
            "start_date": "2026-06-15",
            "duration": 16,
            "title": {"raw": "Iteration 1", "html": "Iteration 1"},
            "completed": True,
        },
    },
    {
        "id": 353672879,
        "name": "Area",
        "data_type": "single_select",
        "value": {
            "id": "d82f6c73",
            "name": {"raw": "General", "html": "General"},
            "color": "ORANGE",
        },
    },
]


class TestTheMetadataACardCarries:
    """Issue #182. The read asks for the board's own fields now, so a card arrives with metadata.

    Every payload here was observed rather than imagined - a real draft on a real board, through
    the same endpoint this code calls. That matters more than usual, because two of these shapes
    were guessed wrong in planning: a story point reads like a number and is a single-select of
    zero-padded options, and the iteration shape appears nowhere else in this project.
    """

    def carrying(self) -> Any:
        return parse_item(
            draft(
                creator={"login": "octocat", "id": 1, "avatar_url": "https://avatars.example/u/1"},
                created_at="2026-10-03T01:47:18Z",
                content={"title": "Write the migration runbook", "body": "test description"},
                fields=[*draft()["fields"], *BOARD_FIELDS],
            ),
            PROJECT,
        )

    def test_the_creator_comes_off_the_item_rather_than_its_fields(self) -> None:
        """Along with the created-at beside it. Neither is a project field: they describe the
        card's place on the board, so they are there whatever fields the board has."""
        item = self.carrying()

        assert item.creator is not None and item.creator.login == "octocat"
        assert item.creator.avatar_url == "https://avatars.example/u/1"
        assert item.created_at is not None and item.created_at.year == 2026

    def test_the_assignees_are_a_list_of_people(self) -> None:
        assert [person.login for person in self.carrying().assignees] == ["hubot"]

    def test_the_labels_keep_their_colour(self) -> None:
        labels = self.carrying().labels

        assert [(label.name, label.color) for label in labels] == [("high priority", "b60205")]

    def test_a_single_select_reads_its_chosen_option(self) -> None:
        item = self.carrying()

        assert item.priority_name == "HIGH"
        assert item.area == "General"

    def test_a_story_point_keeps_the_padding_the_board_gave_it(self) -> None:
        """`21` here, but `05` on the board that prompted this: the options are zero-padded
        strings rather than numbers, so nothing may read them as integers."""
        assert self.carrying().story_point == "21"

    def test_an_iteration_reads_its_title_and_nothing_else(self) -> None:
        """The one field shape that is nobody else's. GitHub sends the start date, the duration
        and whether it finished alongside the name, and a one-line row in a thread wants none of
        that."""
        assert self.carrying().iteration == "Iteration 1"

    def test_a_drafts_own_text_is_read(self) -> None:
        """Documented as impossible until a real draft was read off a real board: a card wrapping
        an issue has its body mirrored from its own webhook, and a DRAFT keeps its text under
        `content` and has nowhere else to keep it."""
        assert self.carrying().body == "test description"

    def test_a_card_with_none_of_them_set_carries_none_of_them(self) -> None:
        """Which is every card on a board that has not got these fields, and the reason the block
        leaves a row out rather than rendering it empty. The default fixture has Title and Status
        and nothing else."""
        item = parse_item(draft(), PROJECT)

        assert item is not None
        assert item.creator is None
        assert item.created_at is None
        assert (item.assignees, item.labels) == ((), ())
        assert (item.priority_name, item.story_point, item.iteration, item.area) == (
            None,
            None,
            None,
            None,
        )
        assert item.body == ""

    def test_a_field_whose_value_is_null_carries_nothing(self) -> None:
        """A card on a board that HAS the field with nothing chosen in it, which is a different
        payload from the field being absent and has to read the same way."""
        unset = [{"id": 353672878, "name": "Iteration", "value": None}]
        item = parse_item(draft(fields=[*draft()["fields"], *unset]), PROJECT)

        assert item is not None
        assert item.iteration is None


class TestCardsThatWrapSomethingElse:
    """Not skipped. A card wrapping an issue is most of what a board actually holds, and moving
    it is most of what "mirror board movement" means; the poller uses the content id to find the
    thread that issue already has rather than opening a second one."""

    @pytest.mark.parametrize(
        ("content_type", "expected"),
        [("Issue", ObjectType.ISSUE), ("PullRequest", ObjectType.PR)],
    )
    def test_it_is_read_and_says_what_it_wraps(
        self, content_type: str, expected: ObjectType
    ) -> None:
        item = parse_item(draft(content_type=content_type, content=WRAPPED), PROJECT)

        assert item is not None
        assert item.kind is expected
        assert item.is_draft is False

    def test_it_carries_the_id_the_wrapped_item_was_stored_under(self) -> None:
        """The same id its own webhook arrived with, which is how the tracked row is found."""
        item = parse_item(draft(content_type="Issue", content=WRAPPED), PROJECT)

        assert item is not None
        assert item.content_id == 2807646438

    def test_it_links_to_the_item_rather_than_to_the_board(self) -> None:
        """Unlike a draft, an issue has a page of its own worth pointing at."""
        item = parse_item(draft(content_type="Issue", content=WRAPPED), PROJECT)

        assert item is not None
        assert item.html_url == "https://github.com/monalisa/hello-world/issues/1093"

    def test_a_draft_wraps_nothing(self) -> None:
        item = parse_item(draft(), PROJECT)

        assert item is not None
        assert item.kind is ObjectType.TICKET
        assert item.is_draft is True
        assert item.content_id is None

    def test_a_kind_of_card_nobody_has_taught_us_is_skipped(self) -> None:
        assert parse_item(draft(content_type="Redacted"), PROJECT) is None


class TestArchivedCards:
    """Issue #198. An archived card used to be dropped as it was read, which made it look exactly
    like a deleted one - absent - while the two ask opposite things of a thread: one comes back,
    the other never does. So it is read like any card and marked, and nothing that mirrors a card
    is handed one."""

    def test_an_archived_card_is_read_and_marked(self) -> None:
        card = parse_item(draft(archived_at="2026-01-01T00:00:00Z"), PROJECT)

        assert card is not None
        assert (card.title, card.archived) == ("Write the migration runbook", True)

    @pytest.mark.parametrize(
        "payload",
        [draft(), {key: value for key, value in draft().items() if key != "archived_at"}],
        ids=["null", "missing"],
    )
    def test_a_card_on_the_board_is_not_marked(self, payload: dict[str, Any]) -> None:
        card = parse_item(payload, PROJECT)

        assert card is not None
        assert card.archived is False

    def test_an_archived_card_wrapping_an_issue_is_read_too(self) -> None:
        """A conversion is a conversion wherever the card sits, and the hand-over must see it."""
        card = parse_item(
            draft(content_type="Issue", content=WRAPPED, archived_at="2026-01-01T00:00:00Z"),
            PROJECT,
        )

        assert card is not None
        assert (card.kind, card.archived) == (ObjectType.ISSUE, True)

    async def test_a_read_hands_archived_cards_back_with_the_rest(self) -> None:
        client = FakeJson(items=[draft(), draft(id=2, archived_at="2026-01-01T00:00:00Z")])

        items = await HttpProjectBoards(client, FakeBoardCredentials()).list_board_items(
            "monalisa", PROJECT
        )

        assert [(item.item_id, item.archived) for item in items] == [(74106766, False), (2, True)]

    async def test_an_unchanged_board_still_says_which_cards_are_archived(self) -> None:
        """A 304 replays the cards parsed last time, and the mark is part of what was parsed."""
        client = FakeJson(items=[draft(archived_at="2026-01-01T00:00:00Z")], etag='"v1"')
        boards = HttpProjectBoards(client, FakeBoardCredentials())
        await boards.list_board_items("monalisa", PROJECT)

        again = await boards.list_board_items("monalisa", PROJECT)

        assert client.asked_with[-1] == '"v1"', "the second read was not the conditional one"
        assert [item.archived for item in again] == [True]


class CardPathFails(FakeJson):
    """A client whose card path raises, the way the real one does for a status it maps."""

    def __init__(self, error: Exception, **bodies: Any) -> None:
        super().__init__(**bodies)
        self.error = error

    async def get_json(self, path: str, *, operation: Operation, **params: Any) -> Any:
        if "/items/" in path:
            self.calls.append((path, params))
            raise self.error
        return await super().get_json(path, operation=operation, **params)


class AccountLookupFails(FakeJson):
    """A client whose account lookup answers 404, before any card is asked about."""

    async def get_json(self, path: str, *, operation: Operation, **params: Any) -> Any:
        if path.startswith("/users/") and "/projectsV2" not in path:
            raise GitHubNotFoundError("no such account")
        return await super().get_json(path, operation=operation, **params)


class TestReadingOneCardOnItsOwn:
    """Issue #198. A card the board's listing has stopped showing is asked about by itself, and the
    poller lets a thread go for good on the strength of the answer - so None, which it reads as
    deleted, must mean GitHub has no such card and nothing else."""

    async def test_it_asks_at_the_cards_own_path_as_the_board_is_read(self) -> None:
        client = FakeJson(card=draft())

        found = await HttpProjectBoards(client, FakeBoardCredentials(reads="gho_linker")).read_card(
            "monalisa", PROJECT, 74106766
        )

        assert found is not None
        assert (found.item_id, found.archived) == (74106766, False)
        asked = [(path, params.get("token")) for path, params in client.calls if "/items/" in path]
        assert asked == [(f"/users/monalisa/projectsV2/{PROJECT}/items/74106766", "gho_linker")]

    async def test_it_asks_under_an_organisations_prefix(self) -> None:
        client = FakeJson(account={"type": "Organization"}, card=draft())

        await HttpProjectBoards(client, FakeBoardCredentials()).read_card("acme", PROJECT, 74106766)

        assert any(
            path == f"/orgs/acme/projectsV2/{PROJECT}/items/74106766" for path, _ in client.calls
        )

    async def test_an_archived_card_says_so(self) -> None:
        client = FakeJson(card=draft(archived_at="2026-01-01T00:00:00Z"))

        found = await HttpProjectBoards(client, FakeBoardCredentials()).read_card(
            "monalisa", PROJECT, 74106766
        )

        assert found is not None
        assert found.archived is True

    async def test_a_card_github_does_not_have_is_none(self) -> None:
        client = CardPathFails(GitHubNotFoundError("Not Found"))

        found = await HttpProjectBoards(client, FakeBoardCredentials()).read_card(
            "monalisa", PROJECT, 74106766
        )

        assert found is None

    @pytest.mark.parametrize(
        "error",
        [
            GitHubAuthError("Bad credentials"),
            GitHubUnavailableError("Server Error"),
            GitHubRateLimitError("API rate limit exceeded", retry_after=60),
        ],
        ids=["auth", "unavailable", "rate-limit"],
    )
    async def test_a_refusal_is_not_read_as_a_deletion(self, error: Exception) -> None:
        client = CardPathFails(error)

        with pytest.raises(type(error)):
            await HttpProjectBoards(client, FakeBoardCredentials()).read_card(
                "monalisa", PROJECT, 74106766
            )

    async def test_an_account_lookup_that_is_not_found_is_not_a_deletion(self) -> None:
        """The account is asked about before the card, and its 404 says the board will not open -
        not that the card has gone. Only the card's own path may answer None."""
        client = AccountLookupFails(card=draft())

        with pytest.raises(GitHubNotFoundError):
            await HttpProjectBoards(client, FakeBoardCredentials()).read_card(
                "monalisa", PROJECT, 74106766
            )

    async def test_an_answer_that_is_not_a_card_is_not_read_as_a_deletion(self) -> None:
        client = FakeJson(card={"message": "something else entirely"})

        with pytest.raises(GitHubUnavailableError, match="not a card"):
            await HttpProjectBoards(client, FakeBoardCredentials()).read_card(
                "monalisa", PROJECT, 74106766
            )

    async def test_a_board_nobodys_authorisation_stands_behind_is_not_asked(self) -> None:
        client = FakeJson(card=draft())

        with pytest.raises(GitHubAuthError):
            await HttpProjectBoards(client, FakeBoardCredentials(reads="")).read_card(
                "monalisa", PROJECT, 74106766
            )

        assert client.calls == [], "GitHub was asked with no authorisation behind it"


class TestWhatIsNotMirrored:
    def test_a_card_with_no_title_anywhere_is_skipped(self) -> None:
        assert parse_item(draft(fields=[], content={}), PROJECT) is None

    @pytest.mark.parametrize("payload", [None, "a string", [], 7])
    def test_anything_that_is_not_a_card_is_skipped(self, payload: Any) -> None:
        assert parse_item(payload, PROJECT) is None

    def test_a_card_with_an_unreadable_id_is_skipped(self) -> None:
        assert parse_item(draft(id="PVTI_notanumber"), PROJECT) is None


class TestReadingABoard:
    async def test_it_asks_for_the_fields_it_needs_by_id(self) -> None:
        """Items come back carrying only their title unless the request names the fields, and
        the names are integer ids that have to be looked up first."""
        client = FakeJson(
            fields=[{"id": 39516, "name": "Title"}, {"id": 39518, "name": "Status"}],
            items=[draft()],
        )

        items = await HttpProjectBoards(client, FakeBoardCredentials()).list_board_items(
            "monalisa", PROJECT
        )

        assert len(items) == 1
        assert f"/users/monalisa/projectsV2/{PROJECT}/fields" in [path for path, _ in client.calls]
        listed = next(params for path, params in client.calls if path.endswith("/items"))
        assert listed["fields"] == "39516,39518"
        assert listed["per_page"] == 100
        assert "page" not in listed, "it counted pages instead of following the cursor"

    async def test_the_field_ids_are_looked_up_once_and_kept(self) -> None:
        """They change only when somebody edits the board's columns, and this runs every minute."""
        client = FakeJson(fields=[{"id": 39518, "name": "Status"}], items=[draft()])
        boards = HttpProjectBoards(client, FakeBoardCredentials())

        await boards.list_board_items("monalisa", PROJECT)
        await boards.list_board_items("monalisa", PROJECT)

        assert sum(path.endswith("/fields") for path, _ in client.calls) == 1

    async def test_a_board_with_no_status_field_still_reads(self) -> None:
        """Worth a warning rather than a failure: the cards are real, they just have no column,
        and a board whose Status was renamed should not stop the whole mirror."""
        client = FakeJson(fields=[{"id": 1, "name": "Title"}], items=[draft(fields=[])])

        items = await HttpProjectBoards(client, FakeBoardCredentials()).list_board_items(
            "monalisa", PROJECT
        )

        assert [item.column for item in items] == [None]

    async def test_an_answer_with_no_status_field_is_asked_again_next_time(self) -> None:
        """The ids are looked up once and kept, which is right for an answer worth keeping.

        Title alone is not one. Without the Status id the request never asks for the field, so
        every card comes back with no column, and remembering that answer read the board that
        way for the life of the process rather than for one poll. A renamed field is one edit to
        undo, and the poll after it should see the board again.
        """
        client = FakeJson(fields=[{"id": 1, "name": "Title"}], items=[draft(fields=[])])
        boards = HttpProjectBoards(client, FakeBoardCredentials())

        await boards.list_board_items("monalisa", PROJECT)
        await boards.list_board_items("monalisa", PROJECT)

        assert sum(path.endswith("/fields") for path, _ in client.calls) == 2

    async def test_an_answer_that_is_not_a_list_reads_as_an_empty_board(self) -> None:
        client = FakeJson(fields={"message": "Not Found"}, items={"message": "Not Found"})

        # A tuple rather than a list, and not merely because the return type says `Sequence`. The
        # cards from a read are now KEPT and handed out again on a 304, so a mutable answer would
        # let one caller's `.append` or `.clear` rewrite what every later poll believes the board
        # holds. Immutable is what makes sharing them safe.
        assert (
            await HttpProjectBoards(client, FakeBoardCredentials()).list_board_items(
                "monalisa", PROJECT
            )
            == ()
        )


class TestReadingABoardOnlyWhenItChanged:
    """Issue #189. A board nobody touched is read for nothing at all.

    The items endpoint honours `If-None-Match`, and a 304 to it spends no rate-limit budget and
    carries no body. That is the whole reason the poll interval could drop from sixty seconds to
    two: the expensive part of a poll was the megabyte, and an unchanged board no longer sends one.

    What every test here is really about is the one way this could be worse than useless. A wrong
    "nothing changed" is not a slow update, it is an update that never arrives - so the rule for
    when a validator may be kept is narrow, and these pin it from both sides.
    """

    def _board(self, rows: list[Any], *, etag: str | None = '"v1"') -> FakeJson:
        return FakeJson(
            fields=[{"id": 1, "name": "Title"}, {"id": 2, "name": "Status"}],
            items=rows,
            etag=etag,
        )

    async def test_the_first_read_asks_with_no_validator(self) -> None:
        """Nothing has been seen yet, so there is nothing to ask with."""
        client = self._board([draft()])
        boards = HttpProjectBoards(client, FakeBoardCredentials())

        await boards.list_board_items("monalisa", PROJECT)

        assert client.asked_with == [None]

    async def test_the_next_read_asks_with_the_validator_it_was_given(self) -> None:
        """The saving does not happen unless the question gets asked."""
        client = self._board([draft()])
        boards = HttpProjectBoards(client, FakeBoardCredentials())

        await boards.list_board_items("monalisa", PROJECT)
        await boards.list_board_items("monalisa", PROJECT)

        assert client.asked_with == [None, '"v1"']

    async def test_an_unchanged_board_answers_with_the_cards_it_already_parsed(self) -> None:
        """Sound by construction rather than by hope. A 304 means the body was byte-identical, and
        `parse_item` is a pure function of the body, so re-parsing could only produce these.
        """
        client = self._board([draft()])
        boards = HttpProjectBoards(client, FakeBoardCredentials())

        first = await boards.list_board_items("monalisa", PROJECT)
        again = await boards.list_board_items("monalisa", PROJECT)

        assert again == first
        assert [item.item_id for item in again] == [74106766]

    async def test_a_changed_board_is_parsed_again_rather_than_remembered(self) -> None:
        """The other arm, and the one a cache gets wrong. A 200 carries a new body, so the cards
        come out of it and the ones kept from last time go.

        The title is overridden on the `Title` FIELD rather than on `content`, because that is
        where a card's name is read from - which is the sort of thing a test asserting only an id
        would not have noticed either way.
        """
        client = self._board([draft()])
        boards = HttpProjectBoards(client, FakeBoardCredentials())

        first = await boards.list_board_items("monalisa", PROJECT)
        # A different board behind a different validator, which is what an edit looks like.
        client.bodies["items"] = [
            draft(
                id=99,
                fields=[
                    {
                        "id": 39516,
                        "name": "Title",
                        "data_type": "title",
                        "value": {"raw": "Something else", "html": "Something else"},
                    }
                ],
            )
        ]
        client.etag = '"v2"'
        moved = await boards.list_board_items("monalisa", PROJECT)

        assert [item.item_id for item in moved] == [99]
        assert [item.title for item in moved] == ["Something else"]
        assert moved != first, "it answered with the cards it had kept"

    async def test_a_full_page_keeps_no_validator(self) -> None:
        """THE soundness test. GitHub's ETag hashes one response body, so a FULL page cannot prove
        there is nothing behind it: a board of exactly `PAGE_SIZE` cards that gains one leaves page
        one byte-identical, and a 304 against that validator would hide the new card for ever. A
        304 carries no Link header, so there is nothing to ask afterwards either.

        An unfull page cannot be hiding anything, and that is the only case worth trusting.
        """
        client = self._board([draft(id=index) for index in range(1, PAGE_SIZE + 1)])
        boards = HttpProjectBoards(client, FakeBoardCredentials())

        read = await boards.list_board_items("monalisa", PROJECT)
        await boards.list_board_items("monalisa", PROJECT)

        assert len(read) == PAGE_SIZE, "the fixture did not fill the page"
        assert client.asked_with == [None, None], "it kept a validator a full page cannot justify"

    async def test_a_page_one_short_of_full_keeps_its_validator(self) -> None:
        """The boundary from the other side, so the rule is pinned rather than merely satisfied."""
        client = self._board([draft(id=index) for index in range(1, PAGE_SIZE)])
        boards = HttpProjectBoards(client, FakeBoardCredentials())

        await boards.list_board_items("monalisa", PROJECT)
        await boards.list_board_items("monalisa", PROJECT)

        assert client.asked_with == [None, '"v1"']

    async def test_a_board_read_in_several_pages_keeps_no_validator(self) -> None:
        """A validator covering page one of three covers nothing, so none is kept and the board is
        read whole on every poll - correct, and simply not optimised."""
        client = FakeJson(
            [[draft(id=1)], [draft(id=2)]],
            fields=[{"id": 1, "name": "Title"}, {"id": 2, "name": "Status"}],
            etag='"v1"',
        )
        boards = HttpProjectBoards(client, FakeBoardCredentials())

        read = await boards.list_board_items("monalisa", PROJECT)
        await boards.list_board_items("monalisa", PROJECT)

        assert [item.item_id for item in read] == [1, 2], "it did not read every page"
        assert client.asked_with == [None, None]

    async def test_a_board_that_grows_past_one_page_stops_being_trusted(self) -> None:
        """The transition, which is the case a rule checked only on the first read would miss. The
        board is cached while it fits in a page and must stop being cached the moment it does not.
        """
        client = self._board([draft(id=1)])
        boards = HttpProjectBoards(client, FakeBoardCredentials())

        await boards.list_board_items("monalisa", PROJECT)
        client.pages = [[draft(id=1)], [draft(id=2)]]
        client.etag = '"v2"'
        await boards.list_board_items("monalisa", PROJECT)
        await boards.list_board_items("monalisa", PROJECT)

        assert client.asked_with == [None, '"v1"', None], "it kept a paged board's validator"

    async def test_whether_a_recheck_is_cheap_is_answered_for_the_poller(self) -> None:
        """The contract the poller's cadence rests on, asked of the real reader rather than of a
        stand-in.

        Every other test in this class reads the decision off the validator that went out on the
        wire, which is the behaviour but not the promise. This is the promise, and it had no test
        at all until the coverage floor said so: a poller that believed a paged board was cheap
        would read a megabyte every two seconds for ever.
        """
        client = self._board([draft()])
        boards = HttpProjectBoards(client, FakeBoardCredentials())

        assert not boards.can_recheck_cheaply("monalisa", PROJECT), "nothing has been read yet"

        await boards.list_board_items("monalisa", PROJECT)
        assert boards.can_recheck_cheaply("monalisa", PROJECT)

        # Grown past one page, so there is no validator that speaks for the whole of it.
        client.pages = [[draft(id=1)], [draft(id=2)]]
        client.etag = '"v2"'
        await boards.list_board_items("monalisa", PROJECT)

        assert not boards.can_recheck_cheaply("monalisa", PROJECT)

    async def test_a_board_that_offers_no_validator_is_read_whole_every_time(self) -> None:
        """GitHub sending no ETag at all. Nothing to ask with, so nothing is kept."""
        client = self._board([draft()], etag=None)
        boards = HttpProjectBoards(client, FakeBoardCredentials())

        await boards.list_board_items("monalisa", PROJECT)
        await boards.list_board_items("monalisa", PROJECT)

        assert client.asked_with == [None, None]

    async def test_two_boards_are_remembered_apart(self) -> None:
        """One reader serves every board, so a validator belongs to a board rather than to the
        reader. Keyed on the pair, because a project number is a sequence GitHub keeps per account.
        """
        client = self._board([draft()])
        boards = HttpProjectBoards(client, FakeBoardCredentials())

        await boards.list_board_items("monalisa", PROJECT)
        await boards.list_board_items("octocat", PROJECT)

        assert client.asked_with == [None, None], "it asked one board with another's validator"


class TestListingTheBoardsAnOwnerHas:
    """What `/board link` offers. Over the same prefix the reads use, deliberately: a picker on a
    path of its own could offer a board the poller then cannot open."""

    async def test_it_lists_them(self) -> None:
        client = FakeJson(
            boards=[
                {"number": 3, "title": "Roadmap"},
                {"number": 7, "title": {"raw": "Bugs", "html": "Bugs"}},
            ]
        )

        listed = await HttpProjectBoards(client, FakeBoardCredentials()).list_boards(
            "monalisa", token="gho_chooser"
        )

        assert [(one.number, one.title) for one in listed] == [(3, "Roadmap"), (7, "Bugs")]

    async def test_an_organisation_is_listed_under_orgs(self) -> None:
        client = FakeJson(account={"type": "Organization"}, boards=[{"number": 3, "title": "R"}])

        await HttpProjectBoards(client, FakeBoardCredentials()).list_boards(
            "acme", token="gho_chooser"
        )

        assert any(path == "/orgs/acme/projectsV2" for path, _ in client.calls)

    @pytest.mark.parametrize(
        "row",
        [
            {"number": 3},
            {"title": "Roadmap"},
            {"number": "3", "title": "Roadmap"},
            {"number": 3, "title": ""},
            {"number": 3, "title": {"html": "Roadmap"}},
            "not an object",
            None,
        ],
    )
    async def test_a_row_it_cannot_use_is_passed_over(self, row: Any) -> None:
        """A board with no readable title is not refused for tidiness: the title is the whole of
        what a picker shows, and an entry reading `#7` with nothing beside it is a choice nobody
        can make."""
        client = FakeJson(boards=[row, {"number": 9, "title": "Real"}])

        listed = await HttpProjectBoards(client, FakeBoardCredentials()).list_boards(
            "monalisa", token="gho_chooser"
        )

        assert [one.number for one in listed] == [9]

    async def test_an_answer_that_is_not_a_list_is_no_boards(self) -> None:
        client = FakeJson(boards={"message": "Not Found"})

        listed = await HttpProjectBoards(client, FakeBoardCredentials()).list_boards(
            "monalisa", token="gho_chooser"
        )

        assert listed == []

    async def test_both_requests_carry_the_choosers_own_credential(self) -> None:
        """Issue #201: the account lookup AND the listing. The listing went out with none, which
        the client answers with the App installation's token, so a private board was never offered
        to the person who could open it."""
        client = FakeJson(boards=[{"number": 3, "title": "Roadmap"}])

        await HttpProjectBoards(client, FakeBoardCredentials()).list_boards(
            "monalisa", token="gho_chooser"
        )

        assert [params.get("token") for _, params in client.calls] == [
            "gho_chooser",
            "gho_chooser",
        ]


class TestOpeningOneBoard:
    """So that "this token cannot see that board" is a sentence the person who typed it reads,
    rather than a warning once a minute in a log nobody is watching."""

    async def test_it_answers_the_board(self) -> None:
        client = FakeJson(one_board={"number": 3, "title": "Roadmap"})

        found = await HttpProjectBoards(client, FakeBoardCredentials()).get_board(
            "monalisa", PROJECT, token="gho_linker"
        )

        assert found is not None
        assert (found.number, found.title) == (3, "Roadmap")

    async def test_it_asks_under_the_owners_own_kind(self) -> None:
        client = FakeJson(account={"type": "Organization"}, one_board={"number": 3, "title": "R"})

        await HttpProjectBoards(client, FakeBoardCredentials()).get_board(
            "acme", PROJECT, token="gho_linker"
        )

        assert any(path == f"/orgs/acme/projectsV2/{PROJECT}" for path, _ in client.calls)

    async def test_a_body_it_cannot_read_is_no_board(self) -> None:
        client = FakeJson(one_board={"message": "Not Found"})

        found = await HttpProjectBoards(client, FakeBoardCredentials()).get_board(
            "monalisa", PROJECT, token="gho_linker"
        )

        assert found is None

    async def test_both_requests_carry_the_openers_own_credential(self) -> None:
        """Issue #201: linking a board opens it to prove it exists, and that check went out with
        no credential - which the client answers with the App installation's token. A private
        board was refused with a sentence blaming an authorisation that was never sent."""
        client = FakeJson(one_board={"number": 3, "title": "Roadmap"})

        await HttpProjectBoards(client, FakeBoardCredentials()).get_board(
            "monalisa", PROJECT, token="gho_linker"
        )

        assert [params.get("token") for _, params in client.calls] == ["gho_linker", "gho_linker"]


class TestWhichKindOfAccountOwnsTheBoard:
    """A login names one account of one kind: GitHub keeps users and organisations in a single
    namespace, so `acme` cannot be both. The wrong prefix is therefore not a slower way to the
    same board, it is a 404 — which is the answer every organisation's board gave here until the
    kind was asked about rather than assumed.
    """

    async def test_an_organisations_board_is_read_under_orgs(self) -> None:
        client = FakeJson(account={"type": "Organization"}, items=[draft()])

        await HttpProjectBoards(client, FakeBoardCredentials()).list_board_items("acme", PROJECT)

        boards = [path for path, _ in client.calls if "/projectsV2/" in path]
        assert boards
        assert all(path.startswith(f"/orgs/acme/projectsV2/{PROJECT}") for path in boards)

    async def test_a_persons_board_is_still_read_under_users(self) -> None:
        client = FakeJson(account={"type": "User"}, items=[draft()])

        await HttpProjectBoards(client, FakeBoardCredentials()).list_board_items(
            "monalisa", PROJECT
        )

        assert any(
            path.startswith(f"/users/monalisa/projectsV2/{PROJECT}") for path, _ in client.calls
        )

    async def test_the_kind_is_asked_once_and_kept(self) -> None:
        """It changes when an account is converted, which is not a thing that happens between
        two polls a minute apart, and this would otherwise be a second request every time."""
        client = FakeJson(account={"type": "Organization"}, items=[draft()])
        boards = HttpProjectBoards(client, FakeBoardCredentials())

        await boards.list_board_items("acme", PROJECT)
        await boards.list_board_items("acme", PROJECT)

        assert sum(path == "/users/acme" for path, _ in client.calls) == 1

    async def test_the_lookup_carries_the_boards_own_credential(self) -> None:
        """The board is read with a token of its own, and an organisation can be private. Asked
        anonymously this is both a possible 404 and a share of an IP-wide hourly allowance."""
        client = FakeJson(account={"type": "Organization"}, items=[draft()])

        await HttpProjectBoards(client, FakeBoardCredentials()).list_board_items("acme", PROJECT)

        asked = next(params for path, params in client.calls if path == "/users/acme")
        assert asked["owner"] == "acme"

    async def test_the_owner_is_escaped_into_the_path(self) -> None:
        """It reaches here from a setting somebody typed, and every other interpolation in this
        client is quoted."""
        client = FakeJson(account={"type": "Organization"}, items=[])

        await HttpProjectBoards(client, FakeBoardCredentials()).list_board_items("a b/c", PROJECT)

        assert all("a b/c" not in path for path, _ in client.calls if "projectsV2" in path)
        assert any("a%20b%2Fc" in path for path, _ in client.calls)

    @pytest.mark.parametrize("account", [{"type": 7}, {}, ["not an object"], None])
    async def test_an_answer_it_cannot_read_is_taken_as_a_person(
        self, account: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Which is how every board was read before there was a choice, so an unreadable answer
        costs an organisation what it already had rather than breaking a working board."""
        client = FakeJson(account=account, items=[draft()])

        with caplog.at_level("WARNING"):
            await HttpProjectBoards(client, FakeBoardCredentials()).list_board_items(
                "acme", PROJECT
            )

        assert any(path.startswith(f"/users/acme/projectsV2/{PROJECT}") for path, _ in client.calls)
        assert "kind of account" in caplog.text

    async def test_an_answer_it_cannot_read_is_complained_about_once(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Same shape as the fields warning, same reason. The REQUEST still repeats - a guess must
        not decide the prefix for the life of the process - but the line about it does not.
        """
        client = FakeJson(account={}, items=[draft()])
        boards = HttpProjectBoards(client, FakeBoardCredentials())

        with caplog.at_level("WARNING"):
            await boards.list_board_items("acme", PROJECT)
            await boards.list_board_items("acme", PROJECT)
            await boards.list_board_items("acme", PROJECT)

        assert caplog.text.count("did not say what kind of account") == 1
        assert sum(path == "/users/acme" for path, _ in client.calls) == 3, (
            "it stopped asking, which is the thing that must not be cached"
        )

    async def test_an_owner_github_names_after_all_can_be_complained_about_again(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The other arm: an answer arriving clears the record, so a later blip is heard."""
        client = FakeJson(account={}, items=[draft()])
        boards = HttpProjectBoards(client, FakeBoardCredentials())

        await boards.list_board_items("acme", PROJECT)
        client.bodies["account"] = {"type": "User"}
        await boards.list_board_items("acme", PROJECT)

        # Remembered now, so the prefix is settled and the lookup stops; clearing it is what a
        # fresh reader would see, which is the case this is really about. `caplog` is cleared with
        # it because it collects for the whole test, so the first read's warning would otherwise
        # still be sitting in it when the third one is counted.
        boards._kinds.clear()
        client.bodies["account"] = {}
        caplog.clear()
        with caplog.at_level("WARNING"):
            await boards.list_board_items("acme", PROJECT)

        assert caplog.text.count("did not say what kind of account") == 1, (
            "it stayed quiet about an owner GitHub stopped naming"
        )

    async def test_an_answer_it_cannot_read_is_asked_again_next_poll(self) -> None:
        """A guess is not an answer worth keeping. Remembered, one blip would decide the prefix
        for the life of the process, and an organisation's board would stay dead until a
        restart nobody knew to do."""
        client = FakeJson(account={}, items=[draft()])
        boards = HttpProjectBoards(client, FakeBoardCredentials())

        await boards.list_board_items("acme", PROJECT)
        await boards.list_board_items("acme", PROJECT)

        assert sum(path == "/users/acme" for path, _ in client.calls) == 2


class TestFieldsInShapesNobodyPromised:
    """The OpenAPI description leaves a field value untyped, so every shape is possible.

    These are the ones that would otherwise read as a wrong value rather than as no value, which
    is the difference between one blank card and a board that quietly says the wrong thing.
    """

    def test_an_option_whose_raw_is_not_a_string_is_no_column(self) -> None:
        """A Number field's value is documented nowhere. Reading `raw` blindly would put an int
        where a column name goes, and status_from_column would never match it again.

        Nested under `name` on purpose: a value with no `name` at all never reaches the text
        reader, so a test that left it out would pass without exercising this.
        """
        item = parse_item(
            draft(fields=[{"name": "Status", "value": {"name": {"raw": 7, "html": "7"}}}]),
            PROJECT,
        )

        assert item is not None
        assert item.column is None

    def test_a_title_whose_raw_is_not_a_string_falls_through_to_the_content(self) -> None:
        """The same reader, on the field that decides whether a card is mirrored at all."""
        item = parse_item(draft(fields=[{"name": "Title", "value": {"raw": 7}}]), PROJECT)

        assert item is not None
        assert item.title == "Write the migration runbook", "it took a number for a title"

    @pytest.mark.parametrize("value", [7, [], {"html": "In Progress"}, None])
    def test_any_other_shape_reads_as_no_value(self, value: Any) -> None:
        item = parse_item(draft(fields=[{"name": "Status", "value": value}]), PROJECT)

        assert item is not None
        assert item.column is None

    def test_a_bare_string_value_is_taken_as_it_is(self) -> None:
        """The nesting is documented by example only, so the flat form has to work too."""
        item = parse_item(draft(fields=[{"name": "Status", "value": "Done"}]), PROJECT)

        assert item is not None
        assert item.column == "Done"

    def test_a_card_with_no_project_url_still_gets_a_link(self) -> None:
        """The owner is only carried in that URL. Without it the link cannot name anybody, and a
        card with no link at all would be worse than one pointing at the wrong board."""
        item = parse_item(draft(project_url=None), PROJECT)

        assert item is not None
        assert item.html_url == f"https://github.com/users/unknown/projects/{PROJECT}"

    def test_a_draft_on_an_organisations_board_links_to_that_board(self) -> None:
        """The kind of owner is half the path, not decoration. `/users/` and `/orgs/` are two
        different pages, and only one of them exists for any given board."""
        item = parse_item(
            draft(project_url=f"https://api.github.com/orgs/acme/projectsV2/{PROJECT}"), PROJECT
        )

        assert item is not None
        assert item.html_url == f"https://github.com/orgs/acme/projects/{PROJECT}"

    def test_a_project_url_naming_neither_kind_falls_back(self) -> None:
        """A shape this bot has not seen. Guessing an owner out of it would put a real login on
        a board it may not own, so it says so instead."""
        item = parse_item(
            draft(project_url=f"https://api.github.com/teams/acme/projectsV2/{PROJECT}"), PROJECT
        )

        assert item is not None
        assert item.html_url == f"https://github.com/users/unknown/projects/{PROJECT}"

    @pytest.mark.parametrize("stamp", ["not a date", "2026-13-45T99:00:00Z", "", None, 7])
    def test_a_timestamp_it_cannot_read_is_no_timestamp(self, stamp: Any) -> None:
        """A card with no readable timestamp is always synced, which is a wasted edit rather
        than a card that never updates again."""
        item = parse_item(draft(updated_at=stamp), PROJECT)

        assert item is not None
        assert item.updated_at is None


@pytest.mark.parametrize("content_type", [["DraftIssue"], {"a": 1}, 7, None])
def test_a_content_type_that_is_not_a_string_is_skipped(content_type: Any) -> None:
    """A dict lookup on an unhashable key raises rather than answering None, and one malformed
    card would have ended the whole poll rather than being passed over."""
    assert parse_item(draft(content_type=content_type), PROJECT) is None


class TestTheStatusFieldsChoices:
    """A write needs the ID of the option it moves a card to, not its name.

    They ride along on the `/fields` answer the reader already makes, so keeping them costs no
    second call. Every row is checked before it is read, like every other shape in this module:
    these came from published documentation rather than from a board.
    """

    def fields(self, status: dict[str, Any]) -> list[Any]:
        return [{"id": 39516, "name": "Title"}, status]

    async def test_the_options_are_kept_with_their_ids(self) -> None:
        client = FakeJson(
            fields=self.fields(
                {
                    "id": 39518,
                    "name": "Status",
                    "options": [
                        {"id": "0b6e37be", "name": {"raw": "Todo", "html": "Todo"}},
                        {"id": "aa1c2d3e", "name": "In Progress"},
                    ],
                }
            ),
            items=[draft()],
        )
        boards = HttpProjectBoards(client, FakeBoardCredentials())

        await boards.list_board_items("monalisa", PROJECT)
        found = boards._fields[("monalisa", PROJECT)]

        assert [(one.option_id, one.name) for one in found.status.options] == [
            ("0b6e37be", "Todo"),
            ("aa1c2d3e", "In Progress"),
        ]

    async def test_the_order_github_gave_them_is_kept(self) -> None:
        """It is the board's own left-to-right order, which is the tiebreak when two columns
        mean the same thing to this bot."""
        client = FakeJson(
            fields=self.fields(
                {
                    "id": 39518,
                    "name": "Status",
                    "options": [
                        {"id": "c", "name": "Done"},
                        {"id": "a", "name": "Todo"},
                        {"id": "b", "name": "In Progress"},
                    ],
                }
            ),
            items=[],
        )
        boards = HttpProjectBoards(client, FakeBoardCredentials())

        await boards.list_board_items("monalisa", PROJECT)

        assert [one.option_id for one in boards._fields[("monalisa", PROJECT)].status.options] == [
            "c",
            "a",
            "b",
        ]

    @pytest.mark.parametrize(
        "row",
        [
            {"name": "Todo"},
            {"id": 7, "name": "Todo"},
            {"id": "a"},
            {"id": "a", "name": ""},
            {"id": "a", "name": {"html": "Todo"}},
            "not an object",
            None,
        ],
    )
    async def test_a_choice_it_cannot_read_is_passed_over(self, row: Any) -> None:
        """An option id is a STRING here while a field id is an int, so an int id is a shape
        this cannot use rather than one to coerce."""
        client = FakeJson(
            fields=self.fields(
                {"id": 39518, "name": "Status", "options": [row, {"id": "ok", "name": "Done"}]}
            ),
            items=[],
        )
        boards = HttpProjectBoards(client, FakeBoardCredentials())

        await boards.list_board_items("monalisa", PROJECT)

        assert [one.option_id for one in boards._fields[("monalisa", PROJECT)].status.options] == [
            "ok"
        ]

    @pytest.mark.parametrize("listed", [None, {}, "nope", 7])
    async def test_a_field_with_no_readable_choices_has_none(self, listed: Any) -> None:
        """A board can be read and mirrored without them. Only a write needs them, and a write
        with nothing to choose from does nothing rather than guessing."""
        status: dict[str, Any] = {"id": 39518, "name": "Status"}
        if listed is not None:
            status["options"] = listed
        client = FakeJson(fields=self.fields(status), items=[])
        boards = HttpProjectBoards(client, FakeBoardCredentials())

        await boards.list_board_items("monalisa", PROJECT)

        assert boards._fields[("monalisa", PROJECT)].status.options == ()

    async def test_the_status_id_is_right_on_a_board_with_no_title_field(self) -> None:
        """The bug this shape exists to prevent. `wanted` is built positionally, so it is
        `(status_id,)` here and `(title_id, status_id)` on an ordinary board - a writer reaching
        for `wanted[1]` is wrong on the first and right on the second."""
        client = FakeJson(fields=[{"id": 39518, "name": "Status"}], items=[])
        boards = HttpProjectBoards(client, FakeBoardCredentials())

        await boards.list_board_items("monalisa", PROJECT)
        found = boards._fields[("monalisa", PROJECT)]

        assert found.wanted == (39518,)
        assert found.status.field_id == 39518

    async def test_the_status_id_is_right_on_an_ordinary_board(self) -> None:
        client = FakeJson(fields=self.fields({"id": 39518, "name": "Status"}), items=[])
        boards = HttpProjectBoards(client, FakeBoardCredentials())

        await boards.list_board_items("monalisa", PROJECT)
        found = boards._fields[("monalisa", PROJECT)]

        assert found.wanted == (39516, 39518)
        assert found.status.field_id == 39518

    async def test_a_board_with_no_status_field_is_complained_about_once(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The answer is deliberately not cached, so the read repeats on every poll - which issue
        #189 turned from a line a minute into a line every couple of seconds. Loud the first time
        and DEBUG after it: what it reports cannot change between two polls, and a warning that
        repeats eighteen hundred times an hour is one whoever reads the log learns to scroll past.
        """
        client = FakeJson(fields=[{"id": 1, "name": "Title"}], items=[])
        boards = HttpProjectBoards(client, FakeBoardCredentials())

        with caplog.at_level("WARNING"):
            await boards.list_board_items("monalisa", PROJECT)
            await boards.list_board_items("monalisa", PROJECT)
            await boards.list_board_items("monalisa", PROJECT)

        assert caplog.text.count("no 'Status' field") == 1

    async def test_a_board_that_gets_its_status_field_back_can_complain_again(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The other arm, and the reason this is a set rather than a flag: staying quiet for ever
        would mean a board that loses the field a SECOND time says nothing about it at all.

        The two cache clears are what make this test about anything. A board that answers with a
        Status field gets cached, and a cached board never re-reads its fields - so without
        clearing, the third read never reaches the complaint and the test passes having proven
        nothing. `caplog` is cleared for the same kind of reason: it collects for the whole test,
        so the first read's warning is still in it when the third one is counted.
        """
        client = FakeJson(fields=[{"id": 1, "name": "Title"}], items=[])
        boards = HttpProjectBoards(client, FakeBoardCredentials())

        await boards.list_board_items("monalisa", PROJECT)
        client.bodies["fields"] = [{"id": 1, "name": "Title"}, {"id": 2, "name": "Status"}]
        await boards.list_board_items("monalisa", PROJECT)

        client.bodies["fields"] = [{"id": 1, "name": "Title"}]
        boards._fields.clear()
        caplog.clear()
        with caplog.at_level("WARNING"):
            await boards.list_board_items("monalisa", PROJECT)

        assert caplog.text.count("no 'Status' field") == 1, (
            "it stayed quiet about a field the board lost a second time"
        )

    async def test_a_board_with_no_status_field_caches_nothing_at_all(self) -> None:
        """One entry holds the ids and the choices together so this rule cannot be honoured for
        one and missed for the other: two caches can disagree about whether a board has a Status
        field, and one cannot."""
        client = FakeJson(fields=[{"id": 1, "name": "Title"}], items=[])
        boards = HttpProjectBoards(client, FakeBoardCredentials())

        await boards.list_board_items("monalisa", PROJECT)

        assert boards._fields == {}


class FakeWriter:
    """The PATCH half, which is a separate Protocol from the read half on purpose."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.sent: list[tuple[str, str, Any]] = []
        # Whose authorisation the write went out under. Its own list so the `sent` assertions read
        # as they did, and recorded at all because since issue #170 this is the difference between
        # a card moved by somebody and a card moved by one shared account on their behalf.
        self.sent_as: list[str] = []

    async def patch_json(
        self, path: str, *, operation: Operation, owner: str, token: str = "", json: Any
    ) -> None:
        self.sent.append((path, owner, json))
        self.sent_as.append(token)
        if self.error is not None:
            raise self.error


def a_board(**fields: Any) -> dict[str, Any]:
    status: dict[str, Any] = {
        "id": 39518,
        "name": "Status",
        "options": [
            {"id": "opt-todo", "name": "Todo"},
            {"id": "opt-doing", "name": "In Progress"},
            {"id": "opt-done", "name": "Done"},
        ],
    }
    status.update(fields)
    return status


class TestMovingACard:
    """The write. Its body shape came from published documentation like every other shape in
    this module, so what is pinned here is the decisions around it rather than GitHub's answer:
    which path, which ids, and the three ways it declines to write at all."""

    def boards(self, writer: FakeWriter | None, **bodies: Any) -> HttpProjectBoards:
        client = FakeJson(fields=[{"id": 39516, "name": "Title"}, a_board()], **bodies)
        return HttpProjectBoards(client, FakeBoardCredentials(), writer=writer)

    async def test_it_patches_the_card_with_the_option_id(self) -> None:
        writer = FakeWriter()

        moved = await self.boards(writer).move_card(
            owner="monalisa",
            project_number=PROJECT,
            card_id=99,
            state=Status.IN_REVIEW,
            as_="gho_mover",
        )

        assert moved.outcome is CardMove.MOVED
        assert writer.sent == [
            (
                f"/users/monalisa/projectsV2/{PROJECT}/items/99",
                "monalisa",
                {"fields": [{"id": 39518, "value": "opt-doing"}]},
            )
        ]

    async def test_an_organisations_board_is_written_under_orgs(self) -> None:
        """For the same reason it is read under it: a login names one account of one kind, and
        the wrong prefix is a 404 rather than a longer route."""
        writer = FakeWriter()
        boards = self.boards(writer, account={"type": "Organization"})

        await boards.move_card(
            owner="acme", project_number=PROJECT, card_id=99, state=Status.DONE, as_="gho_mover"
        )

        assert writer.sent[0][0] == f"/orgs/acme/projectsV2/{PROJECT}/items/99"

    async def test_the_owner_goes_with_it_so_the_write_carries_a_credential(self) -> None:
        """An empty owner sends the PATCH out anonymous, GitHub answers 401, and the poller
        reads that as permanent and writes the card off for good."""
        writer = FakeWriter()

        await self.boards(writer).move_card(
            owner="monalisa", project_number=PROJECT, card_id=99, state=Status.DONE, as_="gho_mover"
        )

        assert writer.sent[0][1] == "monalisa"

    @pytest.mark.parametrize(
        ("status", "expected"),
        [
            (Status.NOT_REVIEWED, "opt-todo"),
            (Status.IN_REVIEW, "opt-doing"),
            (Status.DONE, "opt-done"),
        ],
    )
    async def test_the_column_is_chosen_through_the_words_a_board_may_use(
        self, status: Status, expected: str
    ) -> None:
        """Read through `status_from_column`, so a board saying Todo or In Progress works
        without an inverse table that could drift from the one this project already keeps."""
        writer = FakeWriter()

        await self.boards(writer).move_card(
            owner="monalisa", project_number=PROJECT, card_id=99, state=status, as_="gho_mover"
        )

        assert writer.sent[0][2]["fields"][0]["value"] == expected

    async def test_the_column_named_for_the_state_wins_over_a_synonym(self) -> None:
        """`In Progress` and `In Review` both mean IN_REVIEW. Board order alone would take
        whichever came first, which is how `/status In review` moved a card to In progress.
        The column called what the state is called wins; order only breaks a tie between
        two synonyms, neither of which is the name."""
        writer = FakeWriter()
        client = FakeJson(
            fields=[
                a_board(
                    options=[
                        {"id": "second", "name": "In Review"},
                        {"id": "first", "name": "In Progress"},
                    ]
                )
            ]
        )

        await HttpProjectBoards(client, FakeBoardCredentials(), writer=writer).move_card(
            owner="monalisa",
            project_number=PROJECT,
            card_id=99,
            state=Status.IN_REVIEW,
            as_="gho_mover",
        )

        assert writer.sent[0][2]["fields"][0]["value"] == "second"

    async def test_with_no_writer_it_writes_nothing(self) -> None:
        """Which is every deployment with SHANNON_BOARD_MAY_MOVE_CARDS off. The board is still
        read, with its linker's authorisation, so the column-order rule survives - but there is
        no writer to move a card with."""
        moved = await self.boards(None).move_card(
            owner="monalisa", project_number=PROJECT, card_id=99, state=Status.DONE, as_="gho_mover"
        )

        assert moved.outcome is CardMove.NO_WRITER

    async def test_a_board_whose_status_field_cannot_be_read_writes_nothing(self) -> None:
        writer = FakeWriter()
        client = FakeJson(fields=[{"id": 39516, "name": "Title"}])

        moved = await HttpProjectBoards(client, FakeBoardCredentials(), writer=writer).move_card(
            owner="monalisa", project_number=PROJECT, card_id=99, state=Status.DONE, as_="gho_mover"
        )

        assert moved.outcome is CardMove.UNREADABLE
        assert writer.sent == []

    async def test_a_board_with_no_column_meaning_that_status_writes_nothing(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Not a failure worth telling whoever ran the command: their change landed on GitHub
        and in Discord, and the board simply has nowhere to put it."""
        writer = FakeWriter()
        client = FakeJson(fields=[a_board(options=[{"id": "opt-todo", "name": "Todo"}])])

        with caplog.at_level("WARNING", logger="shannon.github.projects"):
            moved = await HttpProjectBoards(
                client, FakeBoardCredentials(), writer=writer
            ).move_card(
                owner="monalisa",
                project_number=PROJECT,
                card_id=99,
                state=Status.DONE,
                as_="gho_mover",
            )

        assert moved.outcome is CardMove.NO_COLUMN
        assert writer.sent == []
        assert "no column this bot reads as" in caplog.text
        assert "done, closed" in caplog.text, "it offered no column name to use"

    async def test_a_refusal_from_github_is_not_swallowed_here(self) -> None:
        """The caller decides what a failed write means. Here it only has to not pretend."""
        writer = FakeWriter(error=GitHubRefusedError("Could not resolve to a node"))

        with pytest.raises(GitHubRefusedError):
            await self.boards(writer).move_card(
                owner="monalisa",
                project_number=PROJECT,
                card_id=99,
                state=Status.DONE,
                as_="gho_mover",
            )


# The Status column of a real board, read off GitHub's own default project template:
# Backlog, Ready, In progress, In review, Done. Option ids are strings, and a name arrives as
# a {raw, html} pair rather than a bare string - both checked here rather than assumed.
DEFAULT_TEMPLATE = {
    "id": 353672864,
    "name": "Status",
    "data_type": "single_select",
    "options": [
        {"id": "f75ad846", "name": {"raw": "Backlog", "html": "Backlog"}, "color": "GREEN"},
        {"id": "e18bf179", "name": {"raw": "Ready", "html": "Ready"}, "color": "BLUE"},
        {
            "id": "47fc9ee4",
            "name": {"raw": "In progress", "html": "In progress"},
            "color": "YELLOW",
        },
        {"id": "aba860b9", "name": {"raw": "In review", "html": "In review"}, "color": "PURPLE"},
        {"id": "98236657", "name": {"raw": "Done", "html": "Done"}, "color": "ORANGE"},
    ],
}


class TestABoardFromGitHubsOwnTemplate:
    """The default template, which is what most boards actually look like.

    It carries BOTH `In progress` and `In review`, and this bot reads both as IN_REVIEW - which
    is right for reading a column back and not enough for writing one. Taken in board order,
    `/status In review` moved a card to `In progress`.
    """

    def moving(self, writer: FakeWriter) -> HttpProjectBoards:
        return HttpProjectBoards(
            FakeJson(fields=[{"id": 353672862, "name": "Title"}, DEFAULT_TEMPLATE]),
            FakeBoardCredentials(),
            writer=writer,
        )

    @pytest.mark.parametrize(
        ("status", "expected"),
        [
            (Status.BACKLOG, "f75ad846"),
            (Status.NOT_REVIEWED, "e18bf179"),
            (Status.IN_REVIEW, "aba860b9"),
            (Status.DONE, "98236657"),
        ],
    )
    async def test_each_status_lands_in_the_column_a_person_would_pick(
        self, status: Status, expected: str
    ) -> None:
        writer = FakeWriter()

        await self.moving(writer).move_card(
            owner="monalisa", project_number=PROJECT, card_id=99, state=status, as_="gho_mover"
        )

        assert writer.sent[0][2]["fields"][0]["value"] == expected

    async def test_in_review_does_not_land_in_in_progress(self) -> None:
        """The bug this ordering exists to prevent, named on its own so a change that brings it
        back cannot be read as a harmless reshuffle."""
        writer = FakeWriter()

        await self.moving(writer).move_card(
            owner="monalisa",
            project_number=PROJECT,
            card_id=99,
            state=Status.IN_REVIEW,
            as_="gho_mover",
        )

        assert writer.sent[0][2]["fields"][0]["value"] != "47fc9ee4", "it picked In progress"

    @pytest.mark.parametrize("state", list(Status))
    async def test_every_status_this_bot_has_lands_somewhere_on_the_template(
        self, state: Status
    ) -> None:
        """It did not use to. READY_FOR_MERGE had no column here - the template's `Ready`
        means work ready to be picked up, not work ready to merge - so `/status Ready for merge`
        could only ever decline on the commonest board there is, while the gate in front of DONE
        insisted on it. Retiring that status is what closed the gap, and this is the assertion
        that says so: on GitHub's own default board, every status now has somewhere to go."""
        writer = FakeWriter()

        moved = await self.moving(writer).move_card(
            owner="monalisa", project_number=PROJECT, card_id=99, state=state, as_="gho_mover"
        )

        assert moved.outcome is CardMove.MOVED, f"nowhere to put {state}"
        assert len(writer.sent) == 1, "it landed somewhere without writing, or wrote twice"

    async def test_the_status_field_id_is_the_one_the_write_addresses(self) -> None:
        writer = FakeWriter()

        await self.moving(writer).move_card(
            owner="monalisa", project_number=PROJECT, card_id=99, state=Status.DONE, as_="gho_mover"
        )

        assert writer.sent[0][2]["fields"][0]["id"] == 353672864


PRIORITY_FIELD_ROW = {
    "id": 353672876,
    "name": "Priority",
    "data_type": "single_select",
    "options": [
        {"id": "79628723", "name": {"raw": "HIGH", "html": "HIGH"}, "color": "RED"},
        {"id": "0a877460", "name": {"raw": "MEDIUM", "html": "MEDIUM"}, "color": "ORANGE"},
        {"id": "da944a9c", "name": {"raw": "LOW", "html": "LOW"}, "color": "YELLOW"},
    ],
}


class TestSettingAPriority:
    """A board may carry a Priority single-select, and a real one does - option names matching
    this bot's own, in capitals. It is optional where Status is not: a board without one mirrors
    perfectly well and simply cannot be told a priority.
    """

    def moving(self, writer: FakeWriter, *, with_priority: bool = True) -> HttpProjectBoards:
        rows: list[Any] = [{"id": 353672862, "name": "Title"}, DEFAULT_TEMPLATE]
        if with_priority:
            rows.append(PRIORITY_FIELD_ROW)
        return HttpProjectBoards(FakeJson(fields=rows), FakeBoardCredentials(), writer=writer)

    @pytest.mark.parametrize(
        ("priority", "expected"),
        [
            (Priority.HIGH, "79628723"),
            (Priority.MEDIUM, "0a877460"),
            (Priority.LOW, "da944a9c"),
        ],
    )
    async def test_each_priority_lands_in_its_own_option(
        self, priority: Priority, expected: str
    ) -> None:
        """`HIGH` on the board and `High` here are the same word once both are normalised."""
        writer = FakeWriter()

        await self.moving(writer).move_card(
            owner="monalisa", project_number=PROJECT, card_id=99, state=priority, as_="gho_mover"
        )

        assert writer.sent[0][2]["fields"][0]["value"] == expected

    async def test_it_addresses_the_priority_field_not_the_status_one(self) -> None:
        """The callee picks the field from what it was given, which is why one method over the
        union is safer than two: a caller cannot send a priority to the Status field."""
        writer = FakeWriter()

        await self.moving(writer).move_card(
            owner="monalisa",
            project_number=PROJECT,
            card_id=99,
            state=Priority.HIGH,
            as_="gho_mover",
        )

        assert writer.sent[0][2]["fields"][0]["id"] == 353672876

    async def test_a_synonym_is_read_the_way_a_label_would_be(self) -> None:
        """`urgent` means HIGH to this bot wherever it is written, so a board spelling its top
        column that way is understood - the same table that reads a priority off a label."""
        writer = FakeWriter()
        client = FakeJson(
            fields=[
                DEFAULT_TEMPLATE,
                {
                    "id": 353672876,
                    "name": "Priority",
                    "options": [{"id": "urgent-id", "name": "Urgent"}],
                },
            ]
        )

        await HttpProjectBoards(client, FakeBoardCredentials(), writer=writer).move_card(
            owner="monalisa",
            project_number=PROJECT,
            card_id=99,
            state=Priority.HIGH,
            as_="gho_mover",
        )

        assert writer.sent[0][2]["fields"][0]["value"] == "urgent-id"

    @pytest.mark.parametrize(("with_priority", "expected"), [(True, True), (False, False)])
    async def test_it_says_whether_the_board_takes_a_priority(
        self, with_priority: bool, expected: bool
    ) -> None:
        """What an unauthorised `/priority` asks before refusing anybody: on a board with no
        Priority field there is no write to authorise. Issue #201."""
        boards = self.moving(FakeWriter(), with_priority=with_priority)

        taken = await boards.takes(owner="monalisa", project_number=PROJECT, state=Priority.HIGH)

        assert taken is expected

    async def test_a_board_it_can_read_takes_a_status(self) -> None:
        boards = self.moving(FakeWriter(), with_priority=False)

        assert await boards.takes(owner="monalisa", project_number=PROJECT, state=Status.DONE)

    async def test_a_board_with_no_status_field_takes_nothing(self) -> None:
        client = FakeJson(fields=[{"id": 353672862, "name": "Title"}, PRIORITY_FIELD_ROW])
        boards = HttpProjectBoards(client, FakeBoardCredentials())

        taken = await boards.takes(owner="monalisa", project_number=PROJECT, state=Priority.HIGH)

        assert taken is False

    async def test_it_asks_as_the_board_is_read_and_not_at_all_without_anybody(self) -> None:
        """The member asking has no authorisation, which is why they are being asked about.
        So it is the BOARD's credential that goes out, and nothing where nobody's stands behind
        the board."""
        client = FakeJson(fields=[DEFAULT_TEMPLATE, PRIORITY_FIELD_ROW])
        boards = HttpProjectBoards(client, FakeBoardCredentials(reads=""))

        with pytest.raises(GitHubAuthError):
            await boards.takes(owner="monalisa", project_number=PROJECT, state=Priority.HIGH)

        assert client.calls == []

    async def test_a_board_with_no_priority_field_writes_nothing(self) -> None:
        """Not a misconfiguration. GitHub's default template ships no Priority field at all."""
        writer = FakeWriter()

        moved = await self.moving(writer, with_priority=False).move_card(
            owner="monalisa",
            project_number=PROJECT,
            card_id=99,
            state=Priority.HIGH,
            as_="gho_mover",
        )

        assert moved.outcome is CardMove.NO_FIELD
        assert writer.sent == []

    async def test_a_priority_field_with_no_usable_options_is_no_field(self) -> None:
        """One shape for nothing to write to, rather than two. A select with no options is a
        field a write can address and never satisfy."""
        writer = FakeWriter()
        client = FakeJson(
            fields=[DEFAULT_TEMPLATE, {"id": 353672876, "name": "Priority", "options": []}]
        )

        moved = await HttpProjectBoards(client, FakeBoardCredentials(), writer=writer).move_card(
            owner="monalisa",
            project_number=PROJECT,
            card_id=99,
            state=Priority.HIGH,
            as_="gho_mover",
        )

        assert moved.outcome is CardMove.NO_FIELD

    async def test_the_status_field_still_works_on_the_same_board(self) -> None:
        """Both selects live in one cache entry, so reading one must not disturb the other."""
        writer = FakeWriter()
        boards = self.moving(writer)

        await boards.move_card(
            owner="monalisa",
            project_number=PROJECT,
            card_id=99,
            state=Priority.HIGH,
            as_="gho_mover",
        )
        await boards.move_card(
            owner="monalisa", project_number=PROJECT, card_id=99, state=Status.DONE, as_="gho_mover"
        )

        assert [sent[2]["fields"][0]["id"] for sent in writer.sent] == [353672876, 353672864]

    async def test_the_request_asks_for_the_priority_field(self) -> None:
        """The opposite of what this asserted until issue #182, and the reason is the whole of why
        that issue needed a change to the READ at all.

        It used to say "`fields=` governs the READ, and nothing reads a card's priority back.
        Naming it there would send a field per card per poll that nothing parses." That was true
        and is not: a card's block shows its priority now, so the read has to ask for it. What the
        old reasoning still gets right is the cost, which is bytes rather than requests - the same
        one call per page, carrying more of each card.
        """
        client = FakeJson(
            fields=[{"id": 353672862, "name": "Title"}, DEFAULT_TEMPLATE, PRIORITY_FIELD_ROW],
            items=[],
        )

        await HttpProjectBoards(client, FakeBoardCredentials()).list_board_items(
            "monalisa", PROJECT
        )

        asked = next(params for path, params in client.calls if path.endswith("/items"))
        assert asked["fields"] == "353672862,353672864,353672876"

    async def test_a_board_without_the_newer_fields_is_still_read(self) -> None:
        """The common case for anybody else's board, and the rule the new fields are held to: a
        field the board has not got is a row a card has no value for, never a read that fails.

        Only Title and Status here, which is GitHub's own default template.
        """
        client = FakeJson(fields=[{"id": 353672862, "name": "Title"}, DEFAULT_TEMPLATE], items=[])

        await HttpProjectBoards(client, FakeBoardCredentials()).list_board_items(
            "monalisa", PROJECT
        )

        asked = next(params for path, params in client.calls if path.endswith("/items"))
        assert asked["fields"] == "353672862,353672864"


class TestSayingItOnce:
    """Nothing retries a card write, so this cannot repeat on a timer - the ceiling is the rate
    people run the command. A team whose board is missing a column would otherwise write a
    byte-identical line dozens of times a day."""

    # A board somebody has narrowed to two columns, which is the ordinary way to end up with
    # nowhere to put a status. The default template has a column for every one of them now.
    TWO_COLUMNS: ClassVar[dict[str, object]] = {
        "id": 353672864,
        "name": "Status",
        "options": [
            {"id": "47fc9ee4", "name": "In progress"},
            {"id": "98236657", "name": "Done"},
        ],
    }

    def moving(self, writer: FakeWriter) -> HttpProjectBoards:
        return HttpProjectBoards(
            FakeJson(fields=[self.TWO_COLUMNS]), FakeBoardCredentials(), writer=writer
        )

    async def test_the_same_complaint_is_said_once(self, caplog: pytest.LogCaptureFixture) -> None:
        boards = self.moving(FakeWriter())

        with caplog.at_level("WARNING", logger="shannon.github.projects"):
            await boards.move_card(
                owner="monalisa",
                project_number=PROJECT,
                card_id=99,
                state=Status.BACKLOG,
                as_="gho_mover",
            )
            await boards.move_card(
                owner="monalisa",
                project_number=PROJECT,
                card_id=99,
                state=Status.BACKLOG,
                as_="gho_mover",
            )

        assert caplog.text.count("has no column this bot reads as") == 1

    async def test_a_different_state_is_a_different_complaint(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Keyed on the state as well as the board. A board with no Backlog column almost
        certainly HAS a Done one, and keying on the board alone would swallow a real complaint
        about something else."""
        writer = FakeWriter()
        client = FakeJson(fields=[{"id": 39518, "name": "Status", "options": []}])
        boards = HttpProjectBoards(client, FakeBoardCredentials(), writer=writer)

        with caplog.at_level("WARNING", logger="shannon.github.projects"):
            await boards.move_card(
                owner="monalisa",
                project_number=PROJECT,
                card_id=99,
                state=Status.BACKLOG,
                as_="gho_mover",
            )
            await boards.move_card(
                owner="monalisa",
                project_number=PROJECT,
                card_id=99,
                state=Status.DONE,
                as_="gho_mover",
            )

        assert caplog.text.count("has no column this bot reads as") == 2


class TestOpeningABoardThatRefuses:
    """A 404 and a 403 are one answer here: the board cannot be opened with what this has.

    Left raw they reach whoever ran the command as GitHub's own sentence, which names neither
    the board nor the credential - and the credential is the likeliest cause and the one with
    four separate ways of being wrong.
    """

    class Refusing:
        """A client that refuses the board itself and answers everything else.

        All three `ReadsJson` members, including the one nothing here calls. A stand-in that
        claims a protocol and is missing a member passes at runtime for as long as no caller
        happens to reach it - `get_board` reaches `get_json` alone - and then stops the day one
        does. The checkers say so now that this file is held to them.
        """

        def __init__(self, error: Exception, *, at: str = f"/projectsV2/{PROJECT}") -> None:
            self.error = error
            # Which request refuses. The board itself by default; the account lookup in front of
            # it is the other place a person's credential is first spent.
            self.at = at

        async def get_json(self, path: str, *, operation: Operation, **params: Any) -> Any:
            if path.endswith(self.at):
                raise self.error
            return {"type": "User"}

        async def get_pages(
            self, path: str, *, operation: Operation, **params: Any
        ) -> AsyncIterator[Any]:
            yield []

        async def get_pages_since(
            self,
            path: str,
            *,
            operation: Operation,
            etag: str | None = None,
            owner: str = "",
            **params: Any,
        ) -> PagedRead:
            """Answers rather than raises, deliberately.

            These tests are about `get_board`, which never comes here. A member that raised where
            the protocol says it answers would be the same untruth as the missing one, pointing the
            other way: the next caller to reach it would get an exception the protocol does not
            promise instead of a card it does.
            """
            return PagedRead(etag=None, pages=([],))

    @pytest.mark.parametrize(
        "error",
        [
            GitHubAuthError("GitHub refused the request for /users/x/projectsV2/6 (403)"),
            GitHubNotFoundError("no such board"),
        ],
        ids=["refused", "not found"],
    )
    async def test_it_answers_no_board_rather_than_raising(self, error: Exception) -> None:
        found = await HttpProjectBoards(self.Refusing(error), FakeBoardCredentials()).get_board(
            "monalisa", PROJECT, token="gho_linker"
        )

        assert found is None

    @pytest.mark.parametrize(
        ("error", "shows"),
        [
            (GitHubAuthError("GitHub refused the request for /x (403)"), "403"),
            (GitHubNotFoundError("no such board"), "no such board"),
        ],
        ids=["refused", "not found"],
    )
    async def test_what_github_said_is_logged_before_it_is_folded(
        self, error: Exception, shows: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Folding is what costs the evidence. The reply lists what to check and cannot say
        which, so without this the one hard fact - 403 means a credential and 404 means a board -
        is thrown away at the moment somebody most needs it."""
        with caplog.at_level("WARNING", logger="shannon.github.projects"):
            await HttpProjectBoards(self.Refusing(error), FakeBoardCredentials()).get_board(
                "monalisa", PROJECT, token="gho_linker"
            )

        assert "could not open board" in caplog.text
        assert shows in caplog.text
        assert "monalisa" in caplog.text

    async def test_anything_else_still_raises(self) -> None:
        """Only the two that mean "you cannot open this" are folded. A rate limit is the whole
        process being asked to wait and must not read as a board that is not there."""
        boards = HttpProjectBoards(
            self.Refusing(GitHubRateLimitError("slow down")), FakeBoardCredentials()
        )

        with pytest.raises(GitHubRateLimitError):
            await boards.get_board("monalisa", PROJECT, token="gho_linker")

    @pytest.mark.parametrize(
        "error",
        [
            GitHubAuthError("GitHub refused the request for /users/monalisa (401)"),
            GitHubNotFoundError("GitHub has nothing at /users/monalisa"),
        ],
        ids=["a revoked grant", "a mistyped owner"],
    )
    async def test_an_account_lookup_that_refuses_is_no_board_either(
        self, error: Exception
    ) -> None:
        """Issue #201. The account lookup is the first request a person's credential is spent on,
        so a grant they revoked on GitHub answers 401 THERE, and a mistyped owner 404 - and both
        used to reach them as GitHub's raw sentence about a `/users/` path, which names neither the
        board nor the credential."""
        refusing = self.Refusing(error, at="/users/monalisa")

        found = await HttpProjectBoards(refusing, FakeBoardCredentials()).get_board(
            "monalisa", PROJECT, token="gho_revoked"
        )

        assert found is None


class TestTheOrderTheBoardIsIn:
    """What `/status` asks before it writes, and the real implementation of it.

    Driven through `HttpProjectBoards` rather than through the Protocol the service sees, because
    this project has twice shipped an untested real method behind a fake that satisfied its
    Protocol: the fake answers, every caller passes, and only the coverage floor notices.
    """

    def reading(self, *fields: object) -> tuple[HttpProjectBoards, FakeJson]:
        client = FakeJson(fields=list(fields))
        return HttpProjectBoards(client, FakeBoardCredentials(), writer=FakeWriter()), client

    async def asked(self, boards: HttpProjectBoards, *, frm: Status, to: Status):
        return await boards.order_for(owner="monalisa", project_number=PROJECT, frm=frm, to=to)

    async def test_the_columns_come_back_in_board_order(self) -> None:
        boards, _ = self.reading(DEFAULT_TEMPLATE)

        order = await self.asked(boards, frm=Status.NOT_REVIEWED, to=Status.DONE)

        assert order is not None
        assert order.columns == ("Backlog", "Ready", "In progress", "In review", "Done")

    async def test_a_named_column_wins_over_the_one_the_status_maps_to(self) -> None:
        """The point of naming one. `In progress` and `In review` both read as IN_REVIEW and the
        exact-name pass takes `In review`, so without a name to go on nothing could ever put a card
        in `In progress` - which is what made a filter over writable columns necessary, and what
        the picker offering the board's own columns removed the need for.

        Resolved here exactly as `move_card` resolves it, through one shared helper, because a rule
        measuring to one column while the write went to another would refuse moves it then made.
        """
        boards, _ = self.reading(DEFAULT_TEMPLATE)

        order = await boards.order_for(
            owner="monalisa",
            project_number=PROJECT,
            frm=Status.NOT_REVIEWED,
            to=Status.IN_REVIEW,
            column="In progress",
        )

        assert order is not None
        assert order.arriving == "In progress"

    async def test_a_named_column_the_board_does_not_have_falls_back(self) -> None:
        """It arrives from a picker that had three seconds and may have shown nothing, so what
        reaches here may be typed prose or a column from last week's board."""
        boards, _ = self.reading(DEFAULT_TEMPLATE)

        order = await boards.order_for(
            owner="monalisa",
            project_number=PROJECT,
            frm=Status.NOT_REVIEWED,
            to=Status.IN_REVIEW,
            column="Needs design input",
        )

        assert order is not None
        assert order.arriving == "In review"

    async def test_it_names_the_columns_the_two_statuses_are_written_to(self) -> None:
        """From the same picker `move_card` uses, which is what stops the rule and the write
        disagreeing about where a status goes."""
        boards, _ = self.reading(DEFAULT_TEMPLATE)

        order = await self.asked(boards, frm=Status.NOT_REVIEWED, to=Status.IN_REVIEW)

        assert order is not None
        assert (order.leaving, order.arriving) == ("Ready", "In review")

    async def test_a_status_the_board_has_no_column_for_is_empty_rather_than_absent(self) -> None:
        """Empty reads as nothing to reason about. A board narrowed to one column can still be
        asked about, and the rule then refuses nothing rather than raising."""
        boards, _ = self.reading(
            {"id": 39518, "name": "Status", "options": [{"id": "d", "name": "Done"}]}
        )

        order = await self.asked(boards, frm=Status.BACKLOG, to=Status.DONE)

        assert order is not None
        assert (order.leaving, order.arriving) == ("", "Done")

    async def test_a_board_with_no_status_field_answers_nothing(self) -> None:
        """Which the caller reads as no rule to apply, rather than as a board of no columns."""
        boards, _ = self.reading({"id": 1, "name": "Title"})

        assert await self.asked(boards, frm=Status.BACKLOG, to=Status.DONE) is None

    async def test_it_re_reads_the_fields_every_time(self) -> None:
        """The cache is dropped first, deliberately. It never expired, so a column added, renamed
        or REORDERED changed nothing until the process restarted - tolerable for a write, which
        fails visibly, and not for a rule derived from the order, which would go on quietly judging
        moves against a board somebody rearranged an hour ago."""
        boards, client = self.reading(DEFAULT_TEMPLATE)

        await self.asked(boards, frm=Status.BACKLOG, to=Status.DONE)
        await self.asked(boards, frm=Status.BACKLOG, to=Status.DONE)

        reads = [path for path, _ in client.calls if path.endswith("/fields")]
        assert len(reads) == 2, "a second command was judged against the first one's snapshot"

    async def test_the_write_after_it_reuses_what_it_just_read(self) -> None:
        """One extra read per command, not two. The refreshed entry is left in the cache so the
        `move_card` that follows does not go round again - and so the two agree."""
        boards, client = self.reading(DEFAULT_TEMPLATE)

        await self.asked(boards, frm=Status.BACKLOG, to=Status.DONE)
        await boards.move_card(
            owner="monalisa", project_number=PROJECT, card_id=99, state=Status.DONE, as_="gho_mover"
        )

        reads = [path for path, _ in client.calls if path.endswith("/fields")]
        assert len(reads) == 1


class TestABoardThatWasFixedAfterTheComplaint:
    """A write that finds no column doubts its own cached options, because it should.

    The complaint tells an operator to add or rename a column. They do, and nothing changed until
    the process restarted - the options were cached for its whole life - while `_warned` swallowed
    the repeat, so the log fell silent, which reads as fixed while the card still never moved.

    `/status` no longer needs this, because `order_for` refreshes on its way past. `/priority` does:
    it writes with no rule to check first and so never refreshes.
    """

    NARROW: ClassVar[dict[str, object]] = {
        "id": 353672864,
        "name": "Status",
        "options": [{"id": "98236657", "name": "Done"}],
    }

    async def test_a_second_attempt_reads_the_board_again(self) -> None:
        client = FakeJson(fields=[self.NARROW])
        boards = HttpProjectBoards(client, FakeBoardCredentials(), writer=FakeWriter())

        for _ in range(2):
            moved = await boards.move_card(
                owner="monalisa",
                project_number=PROJECT,
                card_id=99,
                state=Status.BACKLOG,
                as_="gho_mover",
            )
            assert moved.outcome is CardMove.NO_COLUMN

        reads = [path for path, _ in client.calls if path.endswith("/fields")]
        assert len(reads) == 2, "the operator added the column and this never looked again"

    async def test_a_write_that_lands_keeps_its_cache(self) -> None:
        """Only a failure is a reason to doubt it. A board that answered is read once."""
        client = FakeJson(fields=[self.NARROW])
        boards = HttpProjectBoards(client, FakeBoardCredentials(), writer=FakeWriter())

        for _ in range(2):
            moved = await boards.move_card(
                owner="monalisa",
                project_number=PROJECT,
                card_id=99,
                state=Status.DONE,
                as_="gho_mover",
            )
            assert moved.outcome is CardMove.MOVED

        reads = [path for path, _ in client.calls if path.endswith("/fields")]
        assert len(reads) == 1


class TestTheColumnsAPickerIsOffered:
    """What `/status` autocompletes over, read off the board itself.

    Its own tests rather than only the caching service's, because that service sees this through a
    Protocol and a fake satisfying one has hidden an untested real method here three times already:
    the fake answers, every caller passes, and only the coverage floor notices.
    """

    async def test_it_answers_the_columns_in_board_order(self) -> None:
        """Order, not a set. It is the order the rule measures a skipped column against, and it is
        the order somebody reads down the picker."""
        client = FakeJson(fields=[DEFAULT_TEMPLATE])
        boards = HttpProjectBoards(client, FakeBoardCredentials(), writer=FakeWriter())

        found = await boards.status_columns("monalisa", PROJECT)

        assert [column.name for column in found] == [
            "Backlog",
            "Ready",
            "In progress",
            "In review",
            "Done",
        ]

    async def test_each_column_carries_the_colour_the_board_shows_it_in(self) -> None:
        """Issue #246: a status label is coloured like its column."""
        client = FakeJson(fields=[DEFAULT_TEMPLATE])
        boards = HttpProjectBoards(client, FakeBoardCredentials(), writer=FakeWriter())

        found = await boards.status_columns("monalisa", PROJECT)

        assert found[0] == BoardColumn("Backlog", "GREEN")
        assert found[3] == BoardColumn("In review", "PURPLE")

    @pytest.mark.parametrize("colour", [None, "", 7])
    async def test_a_column_with_no_usable_colour_has_none(self, colour: object) -> None:
        """Left for the label to fall back on its status's own colour, rather than guessed."""
        option: dict[str, object] = {
            "id": "f75ad846",
            "name": {"raw": "Backlog", "html": "Backlog"},
        }
        if colour is not None:
            option["color"] = colour
        field = {"id": 1, "name": "Status", "data_type": "single_select", "options": [option]}
        boards = HttpProjectBoards(
            FakeJson(fields=[field]), FakeBoardCredentials(), writer=FakeWriter()
        )

        assert await boards.status_columns("monalisa", PROJECT) == (BoardColumn("Backlog"),)

    async def test_a_board_with_no_status_field_is_unreadable_rather_than_empty(self) -> None:
        """Empty is a server with no board, where a status label is one of this bot's own names
        and takes over the old label. A board that will not say what its columns are is no
        ground for that. The picker treats anything raised as nothing to offer."""
        boards = HttpProjectBoards(
            FakeJson(fields=[{"id": 1, "name": "Title"}]),
            FakeBoardCredentials(),
            writer=FakeWriter(),
        )

        with pytest.raises(NoStatusFieldError, match="no Status field"):
            await boards.status_columns("monalisa", PROJECT)

    async def test_it_reads_the_board_again_every_time(self) -> None:
        """This is the list somebody chooses FROM, so a stale one offers a column the board no
        longer has and hides one it does. The caller in front of it keeps the answer for a couple of
        minutes, which is what stops a keystroke being a GitHub call."""
        client = FakeJson(fields=[DEFAULT_TEMPLATE])
        boards = HttpProjectBoards(client, FakeBoardCredentials(), writer=FakeWriter())

        await boards.status_columns("monalisa", PROJECT)
        await boards.status_columns("monalisa", PROJECT)

        reads = [path for path, _ in client.calls if path.endswith("/fields")]
        assert len(reads) == 2, "a picker was offered a snapshot from the last command"


class TestWhoseAuthorisationTheWriteCarries:
    """Issue #170. The card move is the one place GitHub records a person, so the credential has to
    reach the WIRE - not merely be accepted by the method.

    This class exists because it nearly did not happen. The argument was threaded the whole way
    down and then dropped at the last call, so every write still went out with no credential at all
    while every other test here still passed: they assert what the workflow handed over, not what
    the writer sent. A mutation check found it by failing to find the line it meant to break.
    """

    def boards(self, writer: FakeWriter, *, board_token: str) -> HttpProjectBoards:
        client = FakeJson(fields=[{"id": 39516, "name": "Title"}, a_board()])
        return HttpProjectBoards(client, FakeBoardCredentials(reads=board_token), writer=writer)

    async def test_the_movers_authorisation_is_what_goes_out(self) -> None:
        writer = FakeWriter()

        await self.boards(writer, board_token="gho_the_board").move_card(
            owner="monalisa",
            project_number=PROJECT,
            card_id=99,
            state=Status.IN_REVIEW,
            as_="gho_the_mover",
        )

        assert writer.sent_as == ["gho_the_mover"]

    async def test_it_is_not_the_boards_own_authorisation(self) -> None:
        """The board's credential belongs to whoever LINKED it. Using that for a write would be the
        shared token again under another name: the history would name the linker whoever moved the
        card, which is the thing this change exists to stop.
        """
        writer = FakeWriter()

        await self.boards(writer, board_token="gho_the_board").move_card(
            owner="monalisa",
            project_number=PROJECT,
            card_id=99,
            state=Status.IN_REVIEW,
            as_="gho_the_mover",
        )

        assert writer.sent_as != ["gho_the_board"], (
            "the write went out as whoever linked the board rather than as whoever moved the card"
        )

    async def test_a_move_with_nobody_behind_it_is_refused_before_any_request(self) -> None:
        """Issue #271, for the reason `_read_as` gives under #201: an empty credential is not
        anonymous on its way through the transport, it is filled in with the App installation's.

        With a cold cache the move used to read the account's kind and the board's fields that way
        before the write went out with nothing - so the reads are what this checks, as well as the
        write. A card cannot be moved by nobody, and nobody's move asks GitHub nothing either.
        """
        client = FakeJson(fields=[{"id": 39516, "name": "Title"}, a_board()])
        writer = FakeWriter()
        boards = HttpProjectBoards(
            client, FakeBoardCredentials(reads="gho_the_board"), writer=writer
        )

        with pytest.raises(GitHubAuthError, match="nobody's authorisation"):
            await boards.move_card(
                owner="monalisa",
                project_number=PROJECT,
                card_id=99,
                state=Status.IN_REVIEW,
                as_="",
            )

        assert client.calls == [], "the board was read as the App on behalf of nobody"
        assert writer.sent_as == []

    async def test_with_no_writer_nobodys_move_is_still_no_writer(self) -> None:
        """Writes turned off is the first answer, whoever asked: it is what the deployment chose,
        and it holds for everybody."""
        client = FakeJson(fields=[{"id": 39516, "name": "Title"}, a_board()])

        moved = await HttpProjectBoards(client, FakeBoardCredentials()).move_card(
            owner="monalisa",
            project_number=PROJECT,
            card_id=99,
            state=Status.IN_REVIEW,
            as_="",
        )

        assert moved.outcome is CardMove.NO_WRITER


class TestABoardNobodysAuthorisationStandsBehind:
    """Issue #201. `reading` answers an empty string for a board with nobody's authorisation behind
    it - nobody linked it, the linker withdrew, two servers claim it - and an empty credential is
    not "anonymous" on its way through the client: it is filled in with the App installation's token
    for the owner. That only ever failed because the App holds no Projects permission, which is a
    thing an installation can be granted. So none of the three reads sends anything at all."""

    async def test_the_poll_is_refused_before_a_request(self) -> None:
        client = FakeJson(fields=[DEFAULT_TEMPLATE])
        boards = HttpProjectBoards(client, FakeBoardCredentials(reads=""))

        with pytest.raises(GitHubAuthError, match="nobody's authorisation"):
            await boards.list_board_items("monalisa", PROJECT)

        assert client.calls == [], "a request went out with no member's credential behind it"

    async def test_the_column_picker_is_refused_before_a_request(self) -> None:
        client = FakeJson(fields=[DEFAULT_TEMPLATE])
        boards = HttpProjectBoards(client, FakeBoardCredentials(reads=""))

        with pytest.raises(GitHubAuthError):
            await boards.status_columns("monalisa", PROJECT)

        assert client.calls == []

    async def test_the_order_check_is_refused_before_a_request(self) -> None:
        client = FakeJson(fields=[DEFAULT_TEMPLATE])
        boards = HttpProjectBoards(client, FakeBoardCredentials(reads=""))

        with pytest.raises(GitHubAuthError):
            await boards.order_for(
                owner="monalisa", project_number=PROJECT, frm=Status.BACKLOG, to=Status.IN_REVIEW
            )

        assert client.calls == []

    async def test_the_refusal_is_one_an_unreadable_board_is_already_caught_as(self) -> None:
        """No caller needed a new branch: the poller, `/refresh` and the order check all catch
        this pair already, as a board that will not open - which is what it is."""
        boards = HttpProjectBoards(FakeJson(), FakeBoardCredentials(reads=""))

        with pytest.raises(UNREADABLE):
            await boards.list_board_items("monalisa", PROJECT)
