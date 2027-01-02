"""Mirroring a project board that nobody will send us events about.

A board answers with every card every time it is asked, so the whole job is working out which of
them moved. Getting that wrong is not a wrong thread, it is forty threads rewritten on every poll,
every couple of seconds, until Discord starts refusing, which is why most of what is pinned here is
what does NOT happen.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shannon.db.models import COLUMN_WIDTH, TITLE_WIDTH, Repository, TrackedItem
from shannon.db.stores.repositories import RepositoryStore
from shannon.db.stores.thread_pointers import ThreadPointerStore
from shannon.db.stores.tracked_items import TrackedItemStore
from shannon.discord_bot.errors import DiscordGatewayError
from shannon.discord_bot.safe_text import CARD_FIELD_LIMIT
from shannon.domain.enums import ObjectType, Priority, Status
from shannon.domain.models import Actor, TrackedSnapshot
from shannon.domain.tracking import TrackedEvent
from shannon.github.errors import (
    GitHubAuthError,
    GitHubNotFoundError,
    GitHubRateLimitError,
    GitHubUnavailableError,
)
from shannon.github.projects import BoardColumn, BoardItem
from shannon.services.card_fates import (
    ARCHIVED_CARD_RECHECK_SECONDS,
    CARD_READ_SPACING_SECONDS,
    MISSED_CARD_RECHECK_SECONDS,
)
from shannon.services.projects import UNVALIDATED_POLL_SECONDS, ProjectPoller
from shannon.services.sync.items import SyncResult, build_item_sync
from shannon.services.sync.policies import IssuePolicy, PullRequestPolicy, TicketPolicy
from shannon.services.workflow import (
    ItemMovedError,
    ItemWorkflow,
    WorkflowOutcome,
    WorkflowRefusedError,
    build_item_workflow,
)
from tests.fakes.board_credentials import FakeBoardCredentials
from tests.fakes.boards import PROJECT, FakeBoard, card, filled, wraps
from tests.fakes.github import FakeGitHubClient
from tests.fakes.lead import FakeLead
from tests.fakes.threads import FakeThreadGateway
from tests.support import github_payloads as payloads
from tests.support.db import link_board, map_channel, register_repository, track
from tests.support.numbers import Numbers
from tests.support.waiting import until

pytestmark = pytest.mark.integration

# Cards stamped after the one `filled()` builds, which is what makes a poll look again:
# the draft half is gated on the timestamp moving, because if GitHub says a card has not
# been touched then nothing about it can have changed.
LATER = datetime(2026, 8, 21, 10, 0, tzinfo=UTC)
LATER_STILL = datetime(2026, 8, 22, 10, 0, tzinfo=UTC)

TICKET_CHANNEL = 4242
REPO_FULL = "canon-regularis/shannon-bot"


@pytest.fixture
async def registered(db_session: AsyncSession) -> Repository:
    """A repository with both channel mappings and board PROJECT linked to it.

    What /register, /set_channel and /board link leave behind. Every test here used to be handed its
    board by the environment instead, through an arm the poller no longer has: since issue #170 a
    board is read under the authorisation of whoever linked it, and one named in the environment
    had nobody behind it. So the board is linked on the row, which is the only way there is.
    """
    repository = await register_repository(db_session)
    await map_channel(db_session, repository, ObjectType.ISSUE, channel_id=98)
    await link_board(db_session, repository)
    return repository


@pytest.fixture
async def board_channel(registered: Repository, db_session: AsyncSession) -> None:
    """Tickets have no channel fallback, so one has to be mapped before they go anywhere."""
    await map_channel(db_session, registered, ObjectType.TICKET, channel_id=TICKET_CHANNEL)


@pytest.fixture
def github_client(pr_event, issue_event) -> FakeGitHubClient:
    """GitHub holding the two items a board might wrap."""
    return FakeGitHubClient(
        pull_requests={(REPO_FULL, 7): pr_event("opened")},
        issues={(REPO_FULL, 12): issue_event("opened")},
    )


@pytest.fixture
def workflow(
    db_sessionmaker: async_sessionmaker[AsyncSession],
    github_client: FakeGitHubClient,
    threads: FakeThreadGateway,
) -> ItemWorkflow:
    return build_item_workflow(
        db_sessionmaker,
        github_client,
        threads,
        pr_sync=build_item_sync(db_sessionmaker, threads, PullRequestPolicy()),
        issue_sync=build_item_sync(db_sessionmaker, threads, IssuePolicy()),
        authorisations=FakeBoardCredentials(),
    )


@pytest.fixture
def poller_for(
    db_sessionmaker: async_sessionmaker[AsyncSession],
    threads: FakeThreadGateway,
    workflow: ItemWorkflow,
):
    def build(
        board: FakeBoard,
        *,
        polling: bool = True,
        may_set_status: bool = True,
        clock: Callable[[], float] = time.monotonic,
    ) -> ProjectPoller:
        """Allowed to move things unless a test says otherwise. Off is the shipped default and
        has its own tests; every other test here is about what a board that may move does."""
        return ProjectPoller(
            db_sessionmaker,
            board,
            build_item_sync(db_sessionmaker, threads, TicketPolicy()),
            workflow,
            threads,
            FakeLead(),
            polling=polling,
            interval=0.01,
            may_set_status=may_set_status,
            clock=clock,
        )

    return build


async def stored_tickets(session: AsyncSession) -> list[TrackedItem]:
    session.expire_all()
    rows = await session.scalars(
        select(TrackedItem).where(TrackedItem.github_object_type == ObjectType.TICKET)
    )
    return list(rows.all())


class RenamedWhileRead(FakeBoard):
    """A board read in the same breath as the account owning the repository renames itself: the
    delivery saying so commits after the pass has copied the row, before its cards are synced."""

    def __init__(
        self, sessionmaker: async_sessionmaker[AsyncSession], *items: BoardItem, to: str
    ) -> None:
        super().__init__(*items)
        self._sessionmaker = sessionmaker
        self._to = to

    async def list_board_items(self, owner: str, project_number: int) -> Sequence[BoardItem]:
        async with self._sessionmaker() as session, session.begin():
            repositories = RepositoryStore(session)
            repository = await repositories.get_by_guild(1)
            assert repository is not None
            await repositories.follow_rename(
                repository,
                repo_name=self._to,
                repo_url=f"https://github.com/{self._to}",
                owner_id=payloads.OWNER_ID,
            )
        return await super().list_board_items(owner, project_number)


class TestReadingABoard:
    async def test_a_card_gets_a_thread_in_the_ticket_channel(
        self, board_channel: None, poller_for, threads: FakeThreadGateway
    ) -> None:
        synced = await poller_for(FakeBoard(card())).run_once()

        assert synced == 1
        assert len(threads.created) == 1
        assert threads.created[0].channel_id == TICKET_CHANNEL

    async def test_the_thread_is_named_for_the_card_with_no_number_in_front(
        self, board_channel: None, poller_for, threads: FakeThreadGateway
    ) -> None:
        """A card has no number, so `#0 Write the poller` would be a number invented for it."""
        await poller_for(FakeBoard(card())).run_once()

        assert threads.created[0].name == "Write the poller"

    async def test_the_block_is_the_rows_a_draft_card_can_fill(
        self, board_channel: None, poller_for, threads: FakeThreadGateway
    ) -> None:
        """Was "the three lines the requirements ask for" until issue #166, which routed this
        block through the same row builder the other two use and let it show `Type` and the
        `Last Updated` the board already sends and this threw away.

        `requirements.md` is amended rather than overruled in silence - the same way it already
        was for the pull request block, three times over.

        Still only what this card HAS. No author, assignees or tags: `card()` leaves the issue
        #182 metadata empty by default, and the block leaves out a row with nothing in it rather
        than showing `None`. The unit test beside this one says which rows are left out and why.
        """
        await poller_for(FakeBoard(card())).run_once()

        thread = threads.created[0]
        assert thread.metadata_message_id is not None
        block = thread.messages[thread.metadata_message_id]
        assert block.splitlines() == [
            "**Ticket Name:** Write the poller",
            "**Type:** Ticket",
            f"**GitHub Link:** https://github.com/users/Canon-Regularis/projects/{PROJECT}",
            "**Status:** In review",
            "**Last Updated:** <t:1787220000:f>",
        ]

    async def test_the_column_becomes_the_status(
        self, board_channel: None, poller_for, db_session: AsyncSession
    ) -> None:
        await poller_for(FakeBoard(card(column="Backlog"))).run_once()

        assert (await stored_tickets(db_session))[0].status is Status.BACKLOG

    async def test_a_column_nobody_taught_us_leaves_the_status_alone(
        self, board_channel: None, poller_for, db_session: AsyncSession
    ) -> None:
        await poller_for(FakeBoard(card(column="Needs design input"))).run_once()

        assert (await stored_tickets(db_session))[0].status is Status.NOT_REVIEWED

    async def test_it_asks_about_the_owner_of_the_registered_repository(
        self, board_channel: None, poller_for
    ) -> None:
        board = FakeBoard(card())

        await poller_for(board).run_once()

        assert board.reads == [("Canon-Regularis", PROJECT)]

    async def test_a_board_owned_somewhere_else_is_read_under_that_owner(
        self, board_channel: None, poller_for, registered: Repository, db_session: AsyncSession
    ) -> None:
        """Scraping the owner off the repository is not a near miss when the board belongs to
        another account. That number is a sequence GitHub keeps per account, so the scraped
        owner can have a board with it too, and reading it mirrors a stranger's cards in here."""
        await link_board(db_session, registered, project_owner="acme")
        board = FakeBoard(card())

        await poller_for(board).run_once()

        assert board.reads == [("acme", PROJECT)]

    async def test_a_board_owned_elsewhere_does_not_rename_this_repository(
        self, board_channel: None, poller_for, registered: Repository, db_session: AsyncSession
    ) -> None:
        """Two owners that are the same account often enough to invite one field, and the cost
        of collapsing them was not a log line. Every mirrored card carries a repository snapshot,
        and the sync handed that snapshot's name to `follow_rename`, which wrote it to the
        `repositories` row. One poll renamed the registered repository to the board owner's -
        and the board owner was scraped back out of that row next poll, so the wrong board was
        read from then on. A ticket's repository is not followed at all any more, so this holds
        twice over.
        """
        await link_board(db_session, registered, project_owner="acme")
        # Read before the poll: asserting on the attribute afterwards is a lazy load on an
        # expired instance outside the greenlet rather than an assertion.
        repository_id, name = registered.id, registered.repo_name

        await poller_for(FakeBoard(card())).run_once()

        db_session.expire_all()
        stored = await db_session.get(Repository, repository_id)
        assert stored is not None
        assert stored.repo_name == name

    async def test_a_pass_that_copied_the_row_before_a_rename_does_not_put_the_old_name_back(
        self,
        board_channel: None,
        poller_for,
        registered: Repository,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Found reviewing #201. A draft card has no repository on GitHub, so it is synced with
        the copy of the row the pass took when it began. Followed, that copy put back a name a
        delivery had replaced since - and across owners, with no id to prove the account the
        same, it would read as a move: the board taken off its linker, and the log naming a move
        that never happened."""
        registered.project_linked_by = 555
        await link_board(db_session, registered)
        repository_id = registered.id
        renamed = f"{payloads.OWNER}-renamed/{payloads.REPO}"

        with caplog.at_level(logging.WARNING, logger="shannon.db.stores.repositories"):
            await poller_for(RenamedWhileRead(db_sessionmaker, card(), to=renamed)).run_once()

        db_session.expire_all()
        stored = await db_session.get(Repository, repository_id)
        assert stored is not None
        assert (stored.repo_name, stored.project_owner) == (renamed, None)
        assert stored.project_linked_by == 555, "a board came off its linker for nothing"
        assert "nothing on record" not in caplog.text


class TestABoardAndMoreThanOneServer:
    """This bot is invited to a server rather than built into one, so several may register.

    The board used to be one process-wide pair of settings, so nothing said which server it
    belonged to and the poller refused to run at all with a second one registered - it stopped
    itself and told the operator to set the number to zero. That was never a guard against a hard
    problem; it was the shape of a missing column. A board recorded against a repository answers
    the question the refusal was standing in for, so the refusal is gone.
    """

    async def test_a_second_server_no_longer_stops_the_mirror(
        self, board_channel: None, poller_for, db_session: AsyncSession
    ) -> None:
        """It used to take the whole feature down for every server to protect one ambiguity.
        Affordable while there could be one board; not affordable now that one server's typo
        would stop everybody else's board being read."""
        await register_repository(
            db_session, guild_id=2, channel_id=500, github_repo_id=999, repo_name="other/repo"
        )
        poller = poller_for(FakeBoard(card()))

        await poller.run_once()

        assert poller.stopping is False

    async def test_two_servers_each_with_their_own_board_are_both_read(
        self, board_channel: None, poller_for, db_session: AsyncSession, registered: Repository
    ) -> None:
        """What the refusal was standing in front of, and the whole point of the column. Two
        servers, two boards, both mirrored, neither guessed at."""
        other = await register_repository(
            db_session, guild_id=2, channel_id=500, github_repo_id=999, repo_name="other/repo"
        )
        registered.project_number = PROJECT
        other.project_number = 77
        await db_session.commit()
        board = FakeBoard(card())

        await poller_for(board).run_once()

        assert sorted(board.reads) == [("Canon-Regularis", PROJECT), ("other", 77)]

    @pytest.fixture
    async def two_boards(self, db_session: AsyncSession, registered: Repository) -> FakeBoard:
        """Two servers' boards, the older repository's read first, so the other is only reached
        past it."""
        other = await register_repository(
            db_session, guild_id=2, channel_id=500, github_repo_id=999, repo_name="other/repo"
        )
        registered.project_number = PROJECT
        other.project_number = 77
        await db_session.commit()
        return FakeBoard()

    async def test_one_boards_failure_leaves_the_boards_after_it_read(
        self,
        board_channel: None,
        poller_for,
        two_boards: FakeBoard,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A failure that keeps hitting one board, such as a big board's listing timing out, used
        to end every pass at that board. It is read first every pass, so the boards after it were
        never read, and the loop's traceback named none of them."""
        two_boards.errors = {("Canon-Regularis", PROJECT): GitHubUnavailableError("Server Error")}
        poller = poller_for(two_boards)

        with caplog.at_level(logging.DEBUG, logger=POLLER):
            for _ in range(3):
                await poller.run_once()

        assert two_boards.reads.count(("other", 77)) == 3, "the boards after it were not read"
        warned = logged(caplog, logging.WARNING)
        assert len(warned) == 1, "a board that keeps failing was loud on every pass"
        assert f"board {PROJECT} belonging to 'Canon-Regularis'" in warned[0]
        assert REPO_FULL.split("/")[1] in warned[0].lower(), "it did not name the repository"
        assert "Server Error" in warned[0], "it did not say what went wrong"
        assert len(logged(caplog, logging.DEBUG)) == 2
        assert "Traceback" not in caplog.text

    async def test_a_board_that_reads_again_is_news_when_it_fails_again(
        self,
        board_channel: None,
        poller_for,
        two_boards: FakeBoard,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Once per failure, not once per process."""
        failing = ("Canon-Regularis", PROJECT)
        poller = poller_for(two_boards)

        with caplog.at_level(logging.WARNING, logger=POLLER):
            two_boards.errors = {failing: GitHubUnavailableError("Server Error")}
            await poller.run_once()
            two_boards.errors = {}
            await poller.run_once()
            two_boards.errors = {failing: GitHubUnavailableError("Server Error again")}
            await poller.run_once()

        assert len(logged(caplog, logging.WARNING)) == 2


class TestNotDoingWorkTwice:
    """A board answers with everything every time. Most of a poll is deciding to do nothing."""

    async def test_a_card_that_has_not_moved_is_not_synced_again(
        self, board_channel: None, poller_for, threads: FakeThreadGateway
    ) -> None:
        board = FakeBoard(card())
        poller = poller_for(board)
        await poller.run_once()
        edits_after_first = len(threads.renames) + len(threads.posts)

        synced = await poller.run_once()

        assert synced == 0, "an unchanged board was mirrored a second time"
        assert len(threads.created) == 1
        assert len(threads.renames) + len(threads.posts) == edits_after_first

    async def test_a_card_the_board_lists_twice_is_mirrored_once(
        self, board_channel: None, poller_for, threads: FakeThreadGateway
    ) -> None:
        """A cursor is not a snapshot. GitHub pages a list by cursor and says outright that one
        edited while it is being read can hand the same row back on two pages, which is exactly
        what a board being dragged about during a poll is. The stored state is read once for the
        whole board, so the second copy still reads as unmirrored.
        """
        board = FakeBoard(card(), card())

        mirrored = await poller_for(board).run_once()

        assert mirrored == 1, "one card listed twice was mirrored twice"
        assert len(threads.created) == 1
        assert threads.updates == [], "a thread nothing had changed was rewritten"

    async def test_a_card_that_moved_is_synced_again(
        self, board_channel: None, poller_for, db_session: AsyncSession
    ) -> None:
        board = FakeBoard(card(column="Backlog"))
        poller = poller_for(board)
        await poller.run_once()

        board.items = [card(column="Done", at="2026-08-20T11:00:00Z")]
        synced = await poller.run_once()

        assert synced == 1
        assert (await stored_tickets(db_session))[0].status is Status.DONE

    async def test_one_thread_per_card_however_often_the_board_is_read(
        self, board_channel: None, poller_for, threads: FakeThreadGateway
    ) -> None:
        board = FakeBoard(card(column="Backlog"))
        poller = poller_for(board)

        for hour, column in enumerate(["Todo", "In Progress", "Done"], start=11):
            board.items = [card(column=column, at=f"2026-08-20T{hour}:00:00Z")]
            await poller.run_once()

        assert len(threads.created) == 1


class TestWhenThereIsNothingToDo:
    async def test_a_server_with_no_board_linked_reads_nothing(
        self, board_channel: None, poller_for, registered: Repository, db_session: AsyncSession
    ) -> None:
        """A board is one a repository has linked and nothing else, so a registered server with
        none is read for nothing. Polling a board nobody asked for spends API calls on nothing."""
        registered.project_number = None
        await db_session.commit()
        board = FakeBoard(card())

        synced = await poller_for(board).run_once()

        assert synced == 0
        assert board.reads == [], "a board was read with none linked"

    async def test_a_replica_told_not_to_poll_reads_nothing(
        self, board_channel: None, poller_for, db_session: AsyncSession, registered: Repository
    ) -> None:
        """Still a way to keep one copy out of it, though no longer what keeps two apart: since
        issue #214 the copies elect one poller, and `test_one_copy_reads_the_boards` has that.
        """
        registered.project_number = PROJECT
        await db_session.commit()
        board = FakeBoard(card())

        synced = await poller_for(board, polling=False).run_once()

        assert synced == 0
        assert board.reads == [], "a replica told not to poll read a board anyway"

    async def test_an_unregistered_guild_reads_nothing(
        self, db_sessionmaker: async_sessionmaker[AsyncSession], poller_for
    ) -> None:
        """The process runs before anybody has run /register, which is not an error."""
        board = FakeBoard(card())

        synced = await poller_for(board).run_once()

        assert synced == 0
        assert board.reads == []


class TestTheLoop:
    async def test_an_unreadable_board_is_said_once_rather_than_every_pass(
        self, board_channel: None, poller_for, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A pass runs every couple of seconds since issue #189, and a board nobody's
        authorisation stands behind - every board linked before issue #170, until somebody links
        it again - used to put this line in the log on every one of them."""
        board = FakeBoard(card())
        board.error = GitHubAuthError("nobody's authorisation stands behind board 3")
        poller = poller_for(board)

        with caplog.at_level("WARNING", logger="shannon.services.projects"):
            for _ in range(3):
                await poller.run_once()

        assert caplog.text.count("could not read board") == 1

    async def test_a_board_that_reads_again_is_news_when_it_breaks_again(
        self, board_channel: None, poller_for, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Once is per breakage rather than per process: a board that came back and then went
        again is something an operator has not been told about yet."""
        board = FakeBoard(card())
        poller = poller_for(board)

        with caplog.at_level("WARNING", logger="shannon.services.projects"):
            board.error = GitHubAuthError("revoked")
            await poller.run_once()
            board.error = None
            await poller.run_once()
            board.error = GitHubAuthError("revoked again")
            await poller.run_once()

        assert caplog.text.count("could not read board") == 2

    @pytest.mark.parametrize(
        "refusal",
        [
            GitHubNotFoundError("nothing at /orgs/acme/projectsV2/3"),
            GitHubAuthError("GitHub refused the request for /orgs/acme/projectsV2/3 (403)"),
        ],
        ids=["not found", "refused"],
    )
    async def test_a_board_it_cannot_read_says_which_settings_to_check(
        self,
        board_channel: None,
        poller_for,
        registered: Repository,
        db_session: AsyncSession,
        caplog: pytest.LogCaptureFixture,
        refusal: Exception,
    ) -> None:
        """Left to the loop's catch-all this is a traceback every poll that never says what was
        asked for.

        Both answers, because an operator cannot act on the difference between them: a token not
        authorised for an organisation answers 404 as readily as 403. Naming the token as well as
        the board, because it is the likeliest cause of the three and was the one left out.

        The repository is named too. There can be several boards now, so a line saying only that
        board 12 failed is one nobody can act on when two servers each have one.
        """
        await link_board(db_session, registered, project_owner="acme")
        board = FakeBoard(card())
        board.error = refusal

        with caplog.at_level("WARNING", logger="shannon.services.projects"):
            assert await poller_for(board).run_once() == 0

        assert "/board show" in caplog.text, "it did not say where to see whose it is"
        assert "/board link again" in caplog.text, (
            "it did not name the one cause a reader can act on: nobody has authorised it"
        )
        # The owner as the line formats it, because both refusals name acme in their own text.
        assert "belonging to 'acme'" in caplog.text, "it did not name the board's owner"
        assert REPO_FULL.split("/")[1] in caplog.text.lower(), "it did not name the repository"
        assert "Traceback" not in caplog.text

    async def test_a_board_it_cannot_read_does_not_end_the_loop(
        self, board_channel: None, poller_for
    ) -> None:
        """A board unreadable this minute is usually readable the next, and a poller that dies
        takes the feature with it until somebody restarts the process."""
        board = FakeBoard(card())
        board.error = RuntimeError("GitHub is having a moment")
        poller = poller_for(board)

        running = asyncio.create_task(poller.run_forever())
        # Waited for rather than slept through. A read is a database round trip and a fake call,
        # and on a loaded machine two of them do not fit inside any sleep short enough to write,
        # so a fixed wait here passes when the box is quiet and fails when it is not.
        await until(lambda: len(board.reads) > 1)
        poller.stop()
        await asyncio.wait_for(running, timeout=5)

        assert len(board.reads) > 1, "it gave up after the first failure"

    async def test_a_spent_rate_limit_is_waited_out_rather_than_polled_through(
        self, board_channel: None, poller_for
    ) -> None:
        """GitHub answers a spent limit with the moment the window reopens, and the client
        already works that out and hands it over. Nothing read it, so the poller went back every
        interval for the whole window: a full board read every poll that cannot succeed, and for a
        secondary limit GitHub lengthens the block for every request made during one.

        The board is held, not the loop: the loop goes on at its interval, and this board sits
        each pass out until the window GitHub named is over.

        The sleep below is not waiting for something to happen, which is why it is a sleep. It
        gives the failure two hundred intervals of room to appear in, against a wait of thirty
        seconds, and the point is that nothing happens in it.
        """
        board = FakeBoard(card())
        board.error = GitHubRateLimitError("GitHub rate limit reached", retry_after=30)
        poller = poller_for(board)

        running = asyncio.create_task(poller.run_forever())
        await until(lambda: len(board.reads) >= 1)
        await asyncio.sleep(0.2)
        poller.stop()
        await asyncio.wait_for(running, timeout=5)

        assert len(board.reads) == 1, "it read the board again inside the window GitHub named"

    async def test_a_rate_limit_on_one_boards_read_holds_that_board_alone(
        self,
        board_channel: None,
        poller_for,
        db_session: AsyncSession,
        registered: Repository,
        caplog: pytest.LogCaptureFixture,
        numbers: Numbers,
    ) -> None:
        """Each board is read under its own linker's grant, so a spent limit is that person's
        budget and nobody else's. It used to stop every board in every server for the window."""
        other = await register_repository(
            db_session, guild_id=2, channel_id=500, github_repo_id=999, repo_name="other/repo"
        )
        registered.project_number = PROJECT
        other.project_number = 77
        await db_session.commit()
        board = FakeBoard()
        # The older repository's board, which is read first, so the other is only reached past it.
        board.errors = {
            ("Canon-Regularis", PROJECT): GitHubRateLimitError("rate limit", retry_after=30)
        }
        clock = Clock()
        poller = poller_for(board, clock=clock)

        with caplog.at_level("WARNING", logger=POLLER):
            assert await poller.run_once() == 0
        clock.advance(29)
        await poller.run_once()

        assert board.reads.count(("other", 77)) == 2, (
            "the other board waited out a limit not its own"
        )
        assert board.reads.count(("Canon-Regularis", PROJECT)) == 1, "read inside its window"
        assert numbers.counted("shannon_retries_total") == {("github_rate_limit", "board"): 1}
        warned = logged(caplog, logging.WARNING)
        assert len(warned) == 1
        assert f"board {PROJECT} belonging to 'Canon-Regularis'" in warned[0]
        assert REPO_FULL.split("/")[1] in warned[0].lower(), "it did not name the repository"

        clock.advance(1)
        await poller.run_once()
        assert board.reads.count(("Canon-Regularis", PROJECT)) == 2, "held past its window"


class TestHowOftenTheBoardIsRead:
    """Issue #189. The interval is short because a read is usually free - and it stops being short
    for a board where it is not.

    GitHub answers an unchanged board with 304: no body, and no rate-limit budget spent. That is
    what makes two seconds affordable where sixty used to be the careful number. But the validator
    behind it hashes ONE response body, so a board too big for a single page cannot be checked that
    way, and every read of one is its whole megabyte. Reading a megabyte every two seconds is the
    one way this change could cost more than it saved, so a board like that is polled on the slow
    clock instead. The guard fails in the safe direction: such a board gets slower, never dearer.
    """

    async def test_a_cheap_board_is_read_again_at_the_interval(
        self, board_channel: None, poller_for, threads: FakeThreadGateway
    ) -> None:
        """The ordinary case, and what the whole change is for.

        An EMPTY board, here and in the test below, and that is the load-bearing part rather than
        tidiness. A board with a card on it spends the first pass mirroring: a thread, several
        queries and a Discord write, which is far longer than the interval being measured. A
        version of this that polled a board with a card passed with the guard ripped out, because
        the window it allowed was swallowed by one pass's own work and no second pass ever began.
        An empty board makes a pass cost nothing, so what is left to measure is the wait.
        """
        board = FakeBoard(cheap=True)
        poller = poller_for(board)

        running = asyncio.create_task(poller.run_forever())
        await until(lambda: len(board.reads) >= 5)
        poller.stop()
        await asyncio.wait_for(running, timeout=5)

        assert len(board.reads) >= 5, "it did not go back round at the interval"

    async def test_a_board_too_big_to_check_cheaply_is_not_read_again_at_the_interval(
        self, board_channel: None, poller_for, threads: FakeThreadGateway
    ) -> None:
        """The guard. `cheap=False` is a board that has outgrown one page, so every read is its
        whole body - and at the fast interval that is a megabyte every couple of seconds, for ever.

        The sleep is not waiting for something to happen, which is why it is a sleep: against an
        interval of a hundredth of a second it gives the failure twenty passes of room to appear
        in, and the point is that it does not.
        """
        board = FakeBoard(cheap=False)
        poller = poller_for(board)

        running = asyncio.create_task(poller.run_forever())
        await until(lambda: len(board.reads) >= 1)
        await asyncio.sleep(0.2)
        poller.stop()
        await asyncio.wait_for(running, timeout=5)

        assert len(board.reads) == 1, "it read a board it cannot check cheaply at the fast interval"

    async def test_the_slow_clock_is_said_once_rather_than_every_pass(
        self, board_channel: None, poller_for, threads: FakeThreadGateway, caplog
    ) -> None:
        """A board polling thirty times less often than its neighbour is not something anybody
        should have to infer from a graph, so it is logged - but once, because at the fast interval
        a line per pass is eighteen hundred an hour and that is how a log becomes unreadable.
        """
        board = FakeBoard(card(), cheap=False)
        poller = poller_for(board)

        with caplog.at_level("INFO"):
            await poller.run_once()
            await poller.run_once()
            await poller.run_once()

        assert caplog.text.count("cannot be checked without reading the whole of it") == 1

    async def test_a_board_that_becomes_cheap_is_read_at_the_interval_again(
        self, board_channel: None, poller_for, threads: FakeThreadGateway
    ) -> None:
        """The other arm, and not a hypothetical: the fields a read asks for change when somebody
        adds a column, which changes the request, which is a board that could not be validated
        becoming one that can. Nothing here should be a one-way door.

        The clock is moved past the slow wait by hand: only a read can find out the board has
        become cheap, and the board is not read again until its slow wait is over.
        """
        now = [1000.0]
        board = FakeBoard(cheap=False)
        poller = poller_for(board, clock=lambda: now[0])

        await poller.run_once()
        board.cheap = True
        now[0] += UNVALIDATED_POLL_SECONDS

        running = asyncio.create_task(poller.run_forever())
        await until(lambda: len(board.reads) >= 5)
        poller.stop()
        await asyncio.wait_for(running, timeout=5)

        assert len(board.reads) >= 5

    async def test_a_big_board_slows_itself_and_no_other_board(
        self, board_channel: None, poller_for, db_session: AsyncSession, registered: Repository
    ) -> None:
        """Each board keeps its own clock. The wait used to be one flag for the whole pass, so one
        board too big for a page put every small board, in every server, on the slow clock too,
        while the log line said it was that board alone."""
        other = await register_repository(
            db_session, guild_id=2, channel_id=500, github_repo_id=999, repo_name="other/repo"
        )
        registered.project_number = PROJECT
        other.project_number = 77
        await db_session.commit()
        board = FakeBoard()
        board.expensive = {("other", 77)}
        now = [1000.0]
        poller = poller_for(board, clock=lambda: now[0])

        for _ in range(3):
            await poller.run_once()
            now[0] += 2.0

        assert board.reads.count(("Canon-Regularis", PROJECT)) == 3, "the small board was slowed"
        assert board.reads.count(("other", 77)) == 1, "the big board was read at the fast interval"

    async def test_a_big_board_is_read_again_once_its_slow_wait_is_over(
        self, board_channel: None, poller_for
    ) -> None:
        """Held back, not forgotten: the slow clock is a minute between reads, not a stop."""
        board = FakeBoard(cheap=False)
        now = [1000.0]
        poller = poller_for(board, clock=lambda: now[0])

        await poller.run_once()
        now[0] += UNVALIDATED_POLL_SECONDS - 1
        await poller.run_once()
        assert len(board.reads) == 1, "it was read before its slow wait was over"

        now[0] += 1
        await poller.run_once()
        assert len(board.reads) == 2, "it was not read again once its slow wait was over"

    async def test_a_big_board_whose_read_fails_stays_on_the_slow_clock(
        self, board_channel: None, poller_for
    ) -> None:
        """A read that fails on a later page has already paid for the pages before it. The slow
        clock used to be set only after a read came back, so a failing big board was read in full
        every pass until GitHub recovered."""
        board = FakeBoard(cheap=False)
        now = [1000.0]
        poller = poller_for(board, clock=lambda: now[0])

        await poller.run_once()
        now[0] += UNVALIDATED_POLL_SECONDS
        board.error = GitHubUnavailableError("Server Error")
        await poller.run_once()
        assert len(board.reads) == 2

        now[0] += UNVALIDATED_POLL_SECONDS - 1
        await poller.run_once()
        assert len(board.reads) == 2, "a big board whose read failed was read at the fast interval"

        now[0] += 1
        await poller.run_once()
        assert len(board.reads) == 3, "it was not read again once its slow wait was over"

    async def test_a_board_never_read_whole_is_not_slowed_by_a_failing_read(
        self, board_channel: None, poller_for
    ) -> None:
        """Only a board a read has shown to be big goes on the slow clock. One that has never
        been read whole has shown nothing, so its failures are retried at the interval."""
        board = FakeBoard(cheap=False)
        board.error = GitHubUnavailableError("Server Error")
        now = [1000.0]
        poller = poller_for(board, clock=lambda: now[0])

        await poller.run_once()
        now[0] += 2.0
        await poller.run_once()

        assert len(board.reads) == 2, "a board never read whole was put on the slow clock"


class TestABoardThatMayNotSetAStatus:
    """The shipped default, and the reason for it.

    Moving an item is a project manager's job in Discord. A board is the other way an item's
    status can change, and it does not pass through that check at all: nothing GitHub sends with
    a board says who dragged the card, so the poller cannot ask the question the command asks.
    Anybody with access to the board could otherwise do what only a project manager is allowed to
    do in the server.

    Off, the board still does everything else it does. It is the mirror that stops deciding.
    """

    @pytest.fixture
    async def mirrored_pr(
        self,
        registered: Repository,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        pr_event,
    ) -> int:
        """A pull request already mirrored, and the GitHub id it was stored under."""
        snapshot = pr_event("opened")
        await build_item_sync(db_sessionmaker, threads, PullRequestPolicy()).sync(snapshot)
        return snapshot.github_object_id

    async def test_it_mirrors_the_card_and_leaves_the_status_alone(
        self, mirrored_pr: int, poller_for, db_session: AsyncSession
    ) -> None:
        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="In Review"))
        poller = poller_for(board, may_set_status=False)

        assert await poller.run_once() == 0, "the board moved something it may not move"

        db_session.expire_all()
        item = await db_session.scalar(
            select(TrackedItem).where(TrackedItem.github_object_type == ObjectType.PR)
        )
        assert item is not None
        assert item.status is Status.NOT_REVIEWED, "the board set a status it may not set"

    async def test_the_card_is_not_asked_about_again(
        self, mirrored_pr: int, poller_for, github_client
    ) -> None:
        """A final answer rather than a bad moment, so the column is written down. Otherwise the
        card would come round on every poll for as long as the setting is off, which is for
        ever, costing a GitHub read each time."""
        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="In Review"))
        poller = poller_for(board, may_set_status=False)
        await poller.run_once()

        reads = len(github_client.pull_request_calls)
        assert await poller.run_once() == 0
        assert await poller.run_once() == 0

        assert github_client.pull_request_calls[reads:] == [], "it asked GitHub on every poll"

    async def test_turning_it_on_is_what_lets_the_board_decide(
        self, mirrored_pr: int, poller_for, db_session: AsyncSession
    ) -> None:
        """The other side of it, so this pins a setting rather than a removal."""
        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="In Review"))

        assert await poller_for(board, may_set_status=True).run_once() == 1

        db_session.expire_all()
        item = await db_session.scalar(
            select(TrackedItem).where(TrackedItem.github_object_type == ObjectType.PR)
        )
        assert item is not None
        assert item.status is Status.IN_REVIEW


class BoardColumnsOf:
    """The workflow's view of a board's columns, as the container wires `BoardColumns` in."""

    def __init__(self, *columns: BoardColumn) -> None:
        self.board = columns

    async def columns(self, guild_id: int, *, fresh: bool = False) -> tuple[BoardColumn, ...]:
        return self.board


class TestABoardMoveIsLabelledAsTheBoardHasIt:
    """Issue #246, with the board's columns wired in as they are in production: a card moved on
    the board gets the board's own column as its label, in the board's colour."""

    @pytest.fixture
    def workflow(
        self,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        github_client: FakeGitHubClient,
        threads: FakeThreadGateway,
    ) -> ItemWorkflow:
        github_client.label_colours_by_repo[REPO_FULL] = {"backend": "1d76db"}
        return build_item_workflow(
            db_sessionmaker,
            github_client,
            threads,
            pr_sync=build_item_sync(db_sessionmaker, threads, PullRequestPolicy()),
            issue_sync=build_item_sync(db_sessionmaker, threads, IssuePolicy()),
            authorisations=FakeBoardCredentials(),
            columns=BoardColumnsOf(
                BoardColumn("Todo", "BLUE"),
                BoardColumn("In Progress", "YELLOW"),
                BoardColumn("Ready To Merge", "ORANGE"),
                BoardColumn("Done", "GREEN"),
            ),
        )

    @pytest.fixture
    async def mirrored_pr(
        self,
        registered: Repository,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        pr_event,
    ) -> int:
        snapshot = pr_event("opened")
        await build_item_sync(db_sessionmaker, threads, PullRequestPolicy()).sync(snapshot)
        return snapshot.github_object_id

    async def test_the_label_is_the_boards_column_in_its_colour(
        self, mirrored_pr: int, poller_for, github_client: FakeGitHubClient
    ) -> None:
        await poller_for(
            FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="In Progress"))
        ).run_once()

        assert github_client.labels[(REPO_FULL, 7)] == ["backend", "status: In Progress"]
        assert github_client.label_colours_by_repo[REPO_FULL]["status: In Progress"] == "d4a72c"

    async def test_a_column_with_no_status_is_labelled_and_coloured_too(
        self, mirrored_pr: int, poller_for, github_client: FakeGitHubClient
    ) -> None:
        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="In Progress"))
        poller = poller_for(board)
        await poller.run_once()
        board.items = [wraps(ObjectType.PR, mirrored_pr, column="Ready To Merge")]

        assert await poller.run_once() == 1
        assert github_client.labels[(REPO_FULL, 7)] == ["backend", "status: Ready To Merge"]
        assert github_client.label_colours_by_repo[REPO_FULL]["status: Ready To Merge"] == "fb8500"


class TestCardsWrappingSomethingAlreadyMirrored:
    """The half of "mirror board movement" that is not about drafts.

    An issue on a board already has a thread from its own webhooks. Moving its card has to move
    that thread, not open a second one, and it goes through the same path a person takes with a
    command so the GitHub label and the Discord block cannot end up disagreeing.
    """

    @pytest.fixture
    async def mirrored_pr(
        self,
        registered: Repository,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        pr_event,
    ) -> int:
        """A pull request already mirrored, and the GitHub id it was stored under."""
        snapshot = pr_event("opened")
        await build_item_sync(db_sessionmaker, threads, PullRequestPolicy()).sync(snapshot)
        return snapshot.github_object_id

    async def test_a_card_moving_moves_the_status_of_the_item_it_wraps(
        self, mirrored_pr: int, poller_for, db_session: AsyncSession
    ) -> None:
        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="In review"))

        moved = await poller_for(board).run_once()

        assert moved == 1
        db_session.expire_all()
        item = await db_session.scalar(
            select(TrackedItem).where(TrackedItem.github_object_type == ObjectType.PR)
        )
        assert item is not None
        assert item.status is Status.IN_REVIEW

    async def test_it_does_not_open_a_second_thread(
        self, mirrored_pr: int, poller_for, threads: FakeThreadGateway
    ) -> None:
        before = len(threads.created)

        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="In Progress"))
        await poller_for(board).run_once()

        assert len(threads.created) == before, "the board opened a thread the item already had"

    async def test_the_github_label_follows_the_board(
        self, mirrored_pr: int, poller_for, github_client: FakeGitHubClient
    ) -> None:
        """It goes through the workflow, so the board and the labels stay in agreement. This
        workflow is handed no board columns, so the label is this bot's own name for the status;
        `TestABoardMoveIsLabelledAsTheBoardHasIt` holds the board's own spelling."""
        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="In Progress"))
        await poller_for(board).run_once()

        assert "status: In review" in github_client.labels[(REPO_FULL, 7)]

    async def test_a_column_with_no_status_moves_the_label_and_keeps_the_status(
        self,
        mirrored_pr: int,
        poller_for,
        github_client: FakeGitHubClient,
        db_session: AsyncSession,
    ) -> None:
        """Issue #246. A card dragged to `Ready To Merge` used to be passed over, so its label
        went on saying the column it had left."""
        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="In Progress"))
        poller = poller_for(board)
        await poller.run_once()
        board.items = [wraps(ObjectType.PR, mirrored_pr, column="Ready To Merge")]

        assert await poller.run_once() == 1
        assert github_client.labels[(REPO_FULL, 7)] == ["backend", "status: Ready To Merge"]
        db_session.expire_all()
        item = await db_session.scalar(
            select(TrackedItem).where(TrackedItem.github_object_type == ObjectType.PR)
        )
        assert item is not None
        assert item.status is Status.IN_REVIEW
        assert item.project_column == "Ready To Merge"

    async def test_a_card_already_in_the_right_column_does_nothing(
        self, mirrored_pr: int, poller_for, github_client: FakeGitHubClient
    ) -> None:
        """The stored status is compared, not a timestamp: a card and an issue keep two
        different clocks, and a card edited for any other reason must not re-assert a status."""
        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="Not reviewed"))

        moved = await poller_for(board).run_once()

        assert moved == 0
        assert github_client.label_calls == []

    async def test_a_column_nobody_taught_us_moves_the_label_and_not_the_status(
        self,
        mirrored_pr: int,
        poller_for,
        db_session: AsyncSession,
        github_client: FakeGitHubClient,
    ) -> None:
        """Issue #246. A first look at an item nobody has decided about lets the board fill it
        in, as it does for any other column: the label follows the card, and with no status to
        take from the column the item keeps NOT_REVIEWED. The column is written down, which is
        what stops the same card being looked at again on every poll for ever."""
        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="Needs design input"))

        assert await poller_for(board).run_once() == 1

        assert github_client.labels[(REPO_FULL, 7)] == ["backend", "status: Needs design input"]
        db_session.expire_all()
        item = await db_session.scalar(
            select(TrackedItem).where(TrackedItem.github_object_type == ObjectType.PR)
        )
        assert item is not None
        assert item.status is Status.NOT_REVIEWED
        assert item.project_column == "Needs design input"

    async def test_a_first_look_at_a_decided_item_in_such_a_column_leaves_it_alone(
        self,
        mirrored_pr: int,
        poller_for,
        workflow: ItemWorkflow,
        threads: FakeThreadGateway,
        github_client: FakeGitHubClient,
    ) -> None:
        """The first-look rule, the same as for any other column."""
        await workflow.set_status(thread_id=threads.created[0].thread_id, status=Status.BACKLOG)
        before = list(github_client.label_calls)
        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="Needs design input"))

        assert await poller_for(board).run_once() == 0
        assert github_client.label_calls == before

    async def test_a_card_wrapping_something_untracked_is_left_alone(
        self, board_channel: None, poller_for
    ) -> None:
        """A board can hold issues from repositories this guild never registered."""
        board = FakeBoard(wraps(ObjectType.ISSUE, 999_999))

        assert await poller_for(board).run_once() == 0

    async def test_a_status_the_item_cannot_hold_is_logged_and_skipped(
        self,
        registered: Repository,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        poller_for,
        github_client: FakeGitHubClient,
        issue_event,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A closed issue is DONE and refuses anything else. The board may disagree with GitHub;
        it may not win, and it must not take the poll down with it."""
        closed = issue_event("closed", state="closed", closed_at="2026-08-11T12:00:00Z")
        await build_item_sync(db_sessionmaker, threads, IssuePolicy()).sync(closed)
        # The workflow re-reads the item from GitHub rather than trusting the stored copy, so
        # GitHub is where it has to be closed for the refusal to be the real one.
        github_client.issues[(REPO_FULL, 12)] = closed
        # Seen in Done first, which is where a closed issue belongs, so the refusal below comes
        # from a move rather than from the first look at a card nobody had recorded.
        board = FakeBoard(wraps(ObjectType.ISSUE, closed.github_object_id, column="Done"))
        poller = poller_for(board)
        await poller.run_once()

        board.items = [wraps(ObjectType.ISSUE, closed.github_object_id, column="Backlog")]
        with caplog.at_level("INFO", logger="shannon.services.projects"):
            moved = await poller.run_once()

        assert moved == 0
        assert "does not apply" in caplog.text


async def test_cancelling_the_loop_ends_it_rather_than_being_swallowed(
    board_channel: None, poller_for, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The loop survives a board it cannot read, which is one instruction away from surviving
    being told to die. `except Exception` cannot catch a cancellation today, so this holds by
    itself; it is pinned because widening that clause is a one-word edit and the symptom is a
    shutdown that hangs until something kills the process."""
    reading = asyncio.Event()
    board = FakeBoard(card())

    async def block(owner: str, project_number: int):
        reading.set()
        await asyncio.sleep(60)
        return []

    monkeypatch.setattr(board, "list_board_items", block)
    poller = poller_for(board)

    running = asyncio.create_task(poller.run_forever())
    # Cancelled while it is reading the board, not while it is waiting out the interval. The
    # wait sits outside the try, so a cancellation there leaves by a different door and this
    # passes without the clause it is named for ever running.
    await asyncio.wait_for(reading.wait(), timeout=5)
    running.cancel()

    with pytest.raises(asyncio.CancelledError):
        await running
    assert running.cancelled()


class TestWhatAReviewFound:
    """Cases an adversarial pass over the poller turned up, each of which shipped broken."""

    async def test_a_card_recorded_but_never_shown_is_tried_again(
        self, board_channel: None, poller_for, threads: FakeThreadGateway
    ) -> None:
        """The row is committed before the Discord call that gives it a thread.

        So a card can be stored as current with nothing to show for it, and a filter comparing
        only timestamps would never look at it again. Nothing else rescues a draft: an issue
        gets another webhook, a draft has only this poll.
        """
        threads.fail_next_create = True
        board = FakeBoard(card())
        poller = poller_for(board)

        assert await poller.run_once() == 0, "a card Discord refused was counted as mirrored"

        assert await poller.run_once() == 1, "the card was recorded and then never retried"
        assert len(threads.created) == 1

    async def test_one_bad_card_does_not_take_the_rest_with_it(
        self, board_channel: None, poller_for, threads: FakeThreadGateway
    ) -> None:
        """The wrapped half already isolated each card; the draft half did not, and it runs
        first, so one card Discord refused skipped every draft after it and every wrapped card
        as well."""
        threads.fail_next_create = True
        board = FakeBoard(
            card(item_id=901, title="First"),
            card(item_id=902, title="Second"),
            card(item_id=903, title="Third"),
        )

        mirrored = await poller_for(board).run_once()

        assert mirrored == 2, "a card that failed took the ones after it down too"
        assert sorted(t.name for t in threads.created) == ["Second", "Third"]

    async def test_a_workflow_command_in_a_ticket_thread_is_refused_in_words(
        self, board_channel: None, poller_for, threads: FakeThreadGateway, workflow: ItemWorkflow
    ) -> None:
        """A draft has no repository page and no labels, so there is nothing to set. Without a
        refusal the kind lookup raised KeyError, which reaches the person who ran the command as
        "Something went wrong here" and the log as a traceback."""
        await poller_for(FakeBoard(card())).run_once()
        thread_id = threads.created[0].thread_id

        with pytest.raises(WorkflowRefusedError, match="no GitHub labels to set"):
            await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)

        with pytest.raises(WorkflowRefusedError, match="Move its card on the board"):
            await workflow.set_priority(thread_id=thread_id, priority=Priority.HIGH)


class TestTheBoardDoesNotOverruleACommand:
    """The board moves things; it does not get to win an argument it was not part of.

    Before this, `_move_tracked` compared the card's column against the item's stored status and
    acted whenever they differed. A reviewer running /set_ready_for_merge on a pull request whose
    card still sat in `In Progress` had the decision reverted by the next poll, silently, inside
    the interval, because a standing disagreement and a fresh move looked identical from here.
    """

    @pytest.fixture
    async def mirrored_pr(
        self,
        registered: Repository,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        pr_event,
    ) -> int:
        snapshot = pr_event("opened")
        await build_item_sync(db_sessionmaker, threads, PullRequestPolicy()).sync(snapshot)
        return snapshot.github_object_id

    async def test_a_card_that_has_not_moved_leaves_a_command_alone(
        self,
        mirrored_pr: int,
        poller_for,
        workflow: ItemWorkflow,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
    ) -> None:
        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="In Progress"))
        poller = poller_for(board)
        await poller.run_once()

        thread_id = threads.created[0].thread_id
        await workflow.set_status(thread_id=thread_id, status=Status.IN_REVIEW)

        assert await poller.run_once() == 0, "the board overruled a command"
        db_session.expire_all()
        item = await db_session.scalar(
            select(TrackedItem).where(TrackedItem.github_object_type == ObjectType.PR)
        )
        assert item is not None
        assert item.status is Status.IN_REVIEW

    async def test_a_card_that_does_move_is_still_followed(
        self,
        mirrored_pr: int,
        poller_for,
        workflow: ItemWorkflow,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
    ) -> None:
        """The other half. Ignoring a genuine move would be the same defect the other way up."""
        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="In Progress"))
        poller = poller_for(board)
        await poller.run_once()
        await workflow.set_status(thread_id=threads.created[0].thread_id, status=Status.IN_REVIEW)

        board.items = [wraps(ObjectType.PR, mirrored_pr, column="Backlog")]

        assert await poller.run_once() == 1
        db_session.expire_all()
        item = await db_session.scalar(
            select(TrackedItem).where(TrackedItem.github_object_type == ObjectType.PR)
        )
        assert item is not None
        assert item.status is Status.BACKLOG

    async def test_the_first_look_fills_in_an_item_nobody_has_decided_about(
        self, mirrored_pr: int, poller_for, db_session: AsyncSession
    ) -> None:
        """A freshly mirrored pull request is NOT_REVIEWED, which is nobody's opinion."""
        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="In Progress"))

        assert await poller_for(board).run_once() == 1
        db_session.expire_all()
        item = await db_session.scalar(
            select(TrackedItem).where(TrackedItem.github_object_type == ObjectType.PR)
        )
        assert item is not None
        assert item.status is Status.IN_REVIEW

    async def test_the_first_look_does_not_overwrite_a_decision(
        self,
        mirrored_pr: int,
        poller_for,
        workflow: ItemWorkflow,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A board added after the fact must not undo what was decided before it existed."""
        await workflow.set_status(thread_id=threads.created[0].thread_id, status=Status.IN_REVIEW)
        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="Backlog"))

        with caplog.at_level("INFO", logger="shannon.services.projects"):
            assert await poller_for(board).run_once() == 0

        assert "first look at its card" in caplog.text
        db_session.expire_all()
        item = await db_session.scalar(
            select(TrackedItem).where(TrackedItem.github_object_type == ObjectType.PR)
        )
        assert item is not None
        assert item.status is Status.IN_REVIEW

    async def test_a_move_the_item_cannot_take_is_not_asked_about_again(
        self,
        registered: Repository,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        poller_for,
        github_client: FakeGitHubClient,
        issue_event,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A refusal is still a move. Remembering only what worked would repeat the same
        complaint on every poll for the life of the process."""
        closed = issue_event("closed", state="closed", closed_at="2026-08-11T12:00:00Z")
        await build_item_sync(db_sessionmaker, threads, IssuePolicy()).sync(closed)
        github_client.issues[(REPO_FULL, 12)] = closed
        board = FakeBoard(wraps(ObjectType.ISSUE, closed.github_object_id, column="Done"))
        poller = poller_for(board)
        await poller.run_once()

        # The move that gets refused. Recorded anyway, so the next poll sees no move at all.
        board.items = [wraps(ObjectType.ISSUE, closed.github_object_id, column="Backlog")]
        await poller.run_once()

        with caplog.at_level("INFO", logger="shannon.services.projects"):
            await poller.run_once()

        assert "does not apply" not in caplog.text, "it complained about the same card twice"


class TestWhenSomethingElseGoesWrongMidPoll:
    """A failure that is not the board disagreeing must not be reported as if it were."""

    @pytest.fixture
    async def mirrored_pr(
        self,
        registered: Repository,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        pr_event,
    ) -> int:
        snapshot = pr_event("opened")
        await build_item_sync(db_sessionmaker, threads, PullRequestPolicy()).sync(snapshot)
        return snapshot.github_object_id

    async def test_a_github_outage_is_not_logged_as_a_column_mismatch(
        self,
        mirrored_pr: int,
        poller_for,
        github_client: FakeGitHubClient,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Every GitHub and Discord failure is a ShannonError, so catching that alone reported an
        outage as forty cards with unsuitable columns."""
        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="In Progress"))
        github_client.error = GitHubUnavailableError("GitHub is down")

        with caplog.at_level("INFO", logger="shannon.services.projects"):
            moved = await poller_for(board).run_once()

        assert moved == 0
        assert "could not move" in caplog.text
        assert "does not apply" not in caplog.text, "an outage was reported as a bad column"

    async def test_a_card_wrapping_nothing_identifiable_is_passed_over(
        self, board_channel: None, poller_for
    ) -> None:
        """`content_id` is the only handle on what a card wraps. Without it there is no row to
        find, and a card that reached here without one is one the parser could not read."""
        board = FakeBoard(
            BoardItem(
                item_id=800,
                kind=ObjectType.ISSUE,
                title="A card with no content id",
                column="Done",
                html_url="https://github.com/x",
                content_id=None,
            )
        )

        assert await poller_for(board).run_once() == 0


class TestASecondReviewFound:
    """A move that failed for a bad reason must not be written off as seen."""

    @pytest.fixture
    async def mirrored_pr(
        self,
        registered: Repository,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        pr_event,
    ) -> int:
        snapshot = pr_event("opened")
        await build_item_sync(db_sessionmaker, threads, PullRequestPolicy()).sync(snapshot)
        return snapshot.github_object_id

    async def test_a_move_that_failed_is_tried_again_when_github_recovers(
        self,
        mirrored_pr: int,
        poller_for,
        github_client: FakeGitHubClient,
        db_session: AsyncSession,
    ) -> None:
        """The column used to be written before the move was attempted, so a rate limit or a 500
        left the card recorded in its new column with the old status, and no later poll ever
        looked at it again. Nothing else rederives a status from a board."""
        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="In review"))
        poller = poller_for(board)
        github_client.error = GitHubUnavailableError("GitHub is down")

        assert await poller.run_once() == 0

        github_client.error = None
        assert await poller.run_once() == 1, "the failed move was written off as seen"
        db_session.expire_all()
        item = await db_session.scalar(
            select(TrackedItem).where(TrackedItem.github_object_type == ObjectType.PR)
        )
        assert item is not None
        assert item.status is Status.IN_REVIEW

    async def test_a_card_first_seen_with_no_status_is_still_remembered(
        self,
        mirrored_pr: int,
        poller_for,
        workflow: ItemWorkflow,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
    ) -> None:
        """A card added to a board carries no Status until somebody picks one, so this is what
        most cards look like on the poll that first sees them.

        Nothing moved and nothing was ever seen look identical at the top of the loop, so the
        card was passed over without its column being written down. That leaves the column null,
        null means never seen, and the first-look guard is still armed when the Status is finally
        set: the move that sets it is read as a first look at the card and dropped, and no later
        poll revisits it because the column then matches.
        """
        await workflow.set_status(thread_id=threads.created[0].thread_id, status=Status.IN_REVIEW)
        poller = poller_for(FakeBoard(wraps(ObjectType.PR, mirrored_pr, column=None)))
        assert await poller.run_once() == 0

        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="Backlog"))

        assert await poller_for(board).run_once() == 1, "the first real move was written off"
        db_session.expire_all()
        item = await db_session.scalar(
            select(TrackedItem).where(TrackedItem.github_object_type == ObjectType.PR)
        )
        assert item is not None
        assert item.status is Status.BACKLOG

    async def test_a_card_that_reads_as_having_no_column_keeps_the_one_it_had(
        self, mirrored_pr: int, poller_for, db_session: AsyncSession
    ) -> None:
        """One card with no column and a board whose Status field cannot be read look the same.

        The second is the one that cannot be survived: every card on the board reads blank at
        once, and believing it means writing the blank over every remembered column, so the poll
        after the field comes back reads the whole board as having moved and drives all of it
        through the status commands. Whatever anybody had set by hand goes with it.

        Nothing is lost by keeping the old column instead. A card with no column carries no
        status to move to, so it is passed over either way, and the memory that is kept is one
        the card is no longer in, which the next real move still differs from.
        """
        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="In Progress"))
        poller = poller_for(board)
        await poller.run_once()

        board.items = [wraps(ObjectType.PR, mirrored_pr, column=None)]
        await poller.run_once()

        db_session.expire_all()
        item = await db_session.scalar(
            select(TrackedItem).where(TrackedItem.github_object_type == ObjectType.PR)
        )
        assert item is not None
        assert item.project_column == "In Progress", "the blank was written over the memory"

    async def test_a_card_dragged_back_where_it_came_from_is_still_a_move(
        self,
        mirrored_pr: int,
        poller_for,
        workflow: ItemWorkflow,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
    ) -> None:
        """What keeping the stale memory costs, and it was said to cost nothing.

        The guard against a blank board keeps the column a card has left, on the grounds that
        the next real move differs from it. One move does not: the one that goes back where it
        came from. The card then reads as never having moved, and that move is dropped and never
        revisited, because nothing else advances the column.

        Told apart by reading the whole board rather than one card: this one is blank while its
        neighbour is not, so it is somebody clearing a Status rather than the field going.
        """
        board = FakeBoard(
            wraps(ObjectType.PR, mirrored_pr, column="In Progress"),
            card(item_id=901, title="A card that keeps its column"),
        )
        poller = poller_for(board)
        await poller.run_once()

        # The Status cleared on that one card, and a decision taken by hand in the meantime.
        board.items = [
            wraps(ObjectType.PR, mirrored_pr, column=None),
            card(item_id=901, title="A card that keeps its column"),
        ]
        await poller.run_once()
        await workflow.set_status(thread_id=threads.created[0].thread_id, status=Status.IN_REVIEW)

        # Dragged back into the column it started in.
        board.items = [
            wraps(ObjectType.PR, mirrored_pr, column="In Progress"),
            card(item_id=901, title="A card that keeps its column"),
        ]

        assert await poller.run_once() == 1, "the move back was read as no move at all"
        db_session.expire_all()
        item = await db_session.scalar(
            select(TrackedItem).where(TrackedItem.github_object_type == ObjectType.PR)
        )
        assert item is not None
        assert item.status is Status.IN_REVIEW

    async def test_a_board_that_goes_blank_does_not_restate_itself_when_it_comes_back(
        self,
        mirrored_pr: int,
        poller_for,
        workflow: ItemWorkflow,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
    ) -> None:
        """The whole failure, end to end: read the board, lose the Status field, get it back.

        A board's Status field is matched by name, so renaming it is enough, and the ids are
        looked up per board. In between, somebody decides an item is not what the board says and
        sets it by hand. That decision has to survive the field coming back.
        """
        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="In Progress"))
        poller = poller_for(board)
        await poller.run_once()

        # The Status field renamed, which every card answers by carrying no column at all.
        board.items = [wraps(ObjectType.PR, mirrored_pr, column=None)]
        await poller.run_once()

        # Somebody looks at the item and decides otherwise while the board cannot be read.
        # BACKLOG rather than a status the board's own column reads as: `In Progress` below
        # maps to IN_REVIEW, so a decision spelled that way would agree with the board and the
        # guard would be proved by nothing.
        await workflow.set_status(thread_id=threads.created[0].thread_id, status=Status.BACKLOG)

        # The field comes back, unchanged, saying what it said before.
        board.items = [wraps(ObjectType.PR, mirrored_pr, column="In Progress")]

        assert await poller.run_once() == 0, "a board that had not moved restated itself"
        db_session.expire_all()
        item = await db_session.scalar(
            select(TrackedItem).where(TrackedItem.github_object_type == ObjectType.PR)
        )
        assert item is not None
        assert item.status is Status.BACKLOG, "the board overwrote a decision"

    async def test_a_cleared_column_does_not_re_arm_the_first_look_guard(
        self,
        mirrored_pr: int,
        poller_for,
        workflow: ItemWorkflow,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
    ) -> None:
        """The whole point of the distinction: after a clear, the next real move still lands."""
        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="In Progress"))
        poller = poller_for(board)
        await poller.run_once()
        await workflow.set_status(thread_id=threads.created[0].thread_id, status=Status.IN_REVIEW)

        board.items = [wraps(ObjectType.PR, mirrored_pr, column=None)]
        await poller.run_once()
        board.items = [wraps(ObjectType.PR, mirrored_pr, column="Backlog")]

        assert await poller.run_once() == 1, "the move after a cleared column was dropped"
        db_session.expire_all()
        item = await db_session.scalar(
            select(TrackedItem).where(TrackedItem.github_object_type == ObjectType.PR)
        )
        assert item is not None
        assert item.status is Status.BACKLOG

    async def test_a_cleared_column_is_not_a_move(
        self,
        mirrored_pr: int,
        poller_for,
        github_client: FakeGitHubClient,
        db_session: AsyncSession,
    ) -> None:
        """No Status says nothing about where the item is. Its label stays the board's, and the
        poll costs no GitHub or Discord call for it. A neighbour keeps its column, so this is
        somebody clearing one card rather than the field going."""
        board = FakeBoard(
            wraps(ObjectType.PR, mirrored_pr, column="In Progress"),
            card(item_id=901, title="A card that keeps its column"),
        )
        poller = poller_for(board)
        await poller.run_once()
        before = list(github_client.label_calls)
        board.items = [
            wraps(ObjectType.PR, mirrored_pr, column=None),
            card(item_id=901, title="A card that keeps its column"),
        ]

        assert await poller.run_once() == 0
        assert github_client.label_calls == before
        db_session.expire_all()
        item = await db_session.scalar(
            select(TrackedItem).where(TrackedItem.github_object_type == ObjectType.PR)
        )
        assert item is not None
        assert item.project_column == "", "the clear was not written down"

    async def test_a_board_gone_blank_is_not_a_move_on_any_poll(
        self,
        mirrored_pr: int,
        poller_for,
        github_client: FakeGitHubClient,
        db_session: AsyncSession,
    ) -> None:
        """Every card blank at once is the Status field going, not a clear. The column is kept,
        and nothing is sent round for any card, on this poll or the next."""
        board = FakeBoard(
            wraps(ObjectType.PR, mirrored_pr, column="In Progress"),
            card(item_id=901, title="A card on the same board"),
        )
        poller = poller_for(board)
        await poller.run_once()
        before = list(github_client.label_calls)
        board.items = [
            wraps(ObjectType.PR, mirrored_pr, column=None),
            card(item_id=901, title="A card on the same board", column=None),
        ]

        assert await poller.run_once() == 0
        assert await poller.run_once() == 0
        assert github_client.label_calls == before
        db_session.expire_all()
        item = await db_session.scalar(
            select(TrackedItem).where(TrackedItem.github_object_type == ObjectType.PR)
        )
        assert item is not None
        assert item.project_column == "In Progress"


class TestABoardWhoseStatusFieldCannotBeRead:
    """Said once per board, not once per card every pass.

    Nothing is written while the field is gone, so every pass finds the same cards in the same
    state. A line per card was one every 2 seconds for each of them, for as long as it lasted.
    """

    @pytest.fixture
    async def mirrored(
        self,
        registered: Repository,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        pr_event,
        issue_event,
    ) -> tuple[int, int]:
        """A pull request and an issue, both already mirrored from their own webhooks."""
        pull = pr_event("opened")
        issue = issue_event("opened")
        await build_item_sync(db_sessionmaker, threads, PullRequestPolicy()).sync(pull)
        await build_item_sync(db_sessionmaker, threads, IssuePolicy()).sync(issue)
        return pull.github_object_id, issue.github_object_id

    @staticmethod
    def cards(mirrored: tuple[int, int], column: str | None) -> list[BoardItem]:
        pull, issue = mirrored
        return [
            wraps(ObjectType.PR, pull, column=column, item_id=700),
            wraps(ObjectType.ISSUE, issue, column=column, item_id=701),
        ]

    @staticmethod
    def said_blank(caplog: pytest.LogCaptureFixture) -> list[str]:
        return [line for line in logged(caplog) if "Status field that cannot be read" in line]

    async def test_two_blank_passes_say_it_once(
        self, mirrored: tuple[int, int], poller_for, caplog: pytest.LogCaptureFixture
    ) -> None:
        board = FakeBoard(*self.cards(mirrored, "In Progress"))
        poller = poller_for(board)
        await poller.run_once()
        board.items = self.cards(mirrored, None)

        with caplog.at_level(logging.DEBUG, logger=POLLER):
            await poller.run_once()
            await poller.run_once()

        said = self.said_blank(caplog)
        assert len(said) == 1, said
        assert f"board {PROJECT}" in said[0], "it did not name the board"
        assert REPO_FULL.split("/")[1] in said[0].lower(), "it did not name the repository"
        # Still there for whoever turns DEBUG on, one per card per pass.
        kept = [line for line in logged(caplog, logging.DEBUG) if "not forgetting" in line]
        assert len(kept) == 4

    async def test_a_board_that_reads_again_and_goes_blank_says_it_again(
        self, mirrored: tuple[int, int], poller_for, caplog: pytest.LogCaptureFixture
    ) -> None:
        board = FakeBoard(*self.cards(mirrored, "In Progress"))
        poller = poller_for(board)
        await poller.run_once()

        with caplog.at_level(logging.INFO, logger=POLLER):
            board.items = self.cards(mirrored, None)
            await poller.run_once()
            board.items = self.cards(mirrored, "In Progress")
            await poller.run_once()
            board.items = self.cards(mirrored, None)
            await poller.run_once()

        assert len(self.said_blank(caplog)) == 2

    async def test_a_board_whose_cards_never_had_a_column_says_nothing(
        self, mirrored: tuple[int, int], poller_for, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Not readable either, but nothing is refused, so there is nothing to report."""
        poller = poller_for(FakeBoard(*self.cards(mirrored, None)))

        with caplog.at_level(logging.INFO, logger=POLLER):
            await poller.run_once()
            await poller.run_once()

        assert self.said_blank(caplog) == []


class TestABoardNobodyFinishedSettingUp:
    """Tickets have no channel fallback, so a board configured before `/set_channel` mirrors
    nothing at all. What it must not do is say so once per card, once a poll, for ever."""

    async def test_the_missing_channel_is_said_once_rather_than_once_per_card(
        self, registered: Repository, poller_for, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Nothing about any one card decided this: the sync refuses on the repository or on the
        channel, so every card after the first is refused identically, and each one opens a
        session and runs two queries to learn the same thing. On a board of any size that is the
        whole log, every interval, until somebody notices the one line that matters.
        """
        board = FakeBoard(*(card(item_id=900 + n, title=f"Card {n}") for n in range(6)))

        with caplog.at_level("WARNING"):
            assert await poller_for(board).run_once() == 0

        per_card = [r for r in caplog.records if "has no channel mapped" in r.getMessage()]
        assert len(per_card) == 1, f"six cards were each asked and refused: {len(per_card)} times"
        assert any("run /set_channel" in r.getMessage() for r in caplog.records), (
            "it stopped without saying what to do about it"
        )


class TestOneCardTakingTheWholeBoardWithIt:
    """A poll reads the whole board, and used to act on all of it or on none of it.

    Every failure here has the same shape. A card that raises where nobody wrote a branch ends
    `run_once` half way, so the cards behind it and the wrapped half after them are skipped, and
    since nothing was recorded the next poll reads the same board and stops at the same card. It
    does not right itself and it does not degrade: the feature is off, for the life of the
    process, and the only sign of it is one traceback every poll.
    """

    @pytest.fixture
    async def mirrored(
        self,
        registered: Repository,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        pr_event,
        issue_event,
    ) -> tuple[int, int]:
        """A pull request and an issue, both already mirrored from their own webhooks."""
        pull = pr_event("opened")
        issue = issue_event("opened")
        await build_item_sync(db_sessionmaker, threads, PullRequestPolicy()).sync(pull)
        await build_item_sync(db_sessionmaker, threads, IssuePolicy()).sync(issue)
        return pull.github_object_id, issue.github_object_id

    async def test_a_draft_wider_than_its_row_is_cut_rather_than_ending_the_poll(
        self, board_channel: None, poller_for, db_session: AsyncSession
    ) -> None:
        """GitHub caps an issue title at 256 characters, comfortably inside the row. A draft
        card's Title is a free text field with no cap at all, so a card anybody with write
        access can make raised out of the flush, past the per-card handling, and killed the
        board mirror until somebody happened to edit that one card.
        """
        board = FakeBoard(
            card(item_id=901, title="A" * (TITLE_WIDTH + 200)),
            card(item_id=902, title="An ordinary card"),
        )

        mirrored = await poller_for(board).run_once()

        assert mirrored == 2, "one wide card took the cards behind it with it"
        assert {len(row.title) for row in await stored_tickets(db_session)} == {
            TITLE_WIDTH,
            len("An ordinary card"),
        }

    async def test_a_status_column_wider_than_its_row_is_cut_and_the_card_behind_it_still_moves(
        self, mirrored: tuple[int, int], poller_for, db_session: AsyncSession
    ) -> None:
        """The board's Status is matched by field name and never by field type, so what reaches
        here can be free text somebody pasted in. The card behind it is the point: this half of
        the poll had no per-card handling at all, so the first raise ended the lot.
        """
        pull, issue = mirrored
        wide = "Backlog " + "z" * 400
        board = FakeBoard(
            wraps(ObjectType.PR, pull, column=wide, item_id=701),
            wraps(ObjectType.ISSUE, issue, column="In Progress", item_id=702),
        )

        assert await poller_for(board).run_once() == 1, "a wide column took the next card with it"

        db_session.expire_all()
        rows = (await db_session.scalars(select(TrackedItem).order_by(TrackedItem.id))).all()
        by_type = {row.github_object_type: row for row in rows}
        assert by_type[ObjectType.PR].project_column == wide[:COLUMN_WIDTH]
        assert by_type[ObjectType.ISSUE].status is Status.IN_REVIEW

    async def test_a_card_the_sync_refused_is_not_counted_as_mirrored(
        self, registered: Repository, poller_for, threads: FakeThreadGateway
    ) -> None:
        """Tickets have no channel fallback, so a board configured before anybody ran
        `/set_channel` mirrors nothing at all. Counting the attempt had every poll report a
        board being mirrored, for ever, directly under the warning saying the opposite.
        """
        board = FakeBoard(card(item_id=901), card(item_id=902))

        assert await poller_for(board).run_once() == 0
        assert threads.created == []

    async def test_a_draft_the_sync_did_not_expect_to_fail_on_is_still_only_one_card(
        self,
        board_channel: None,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        threads: FakeThreadGateway,
        workflow: ItemWorkflow,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Not every failure is a ShannonError. The one that got here first was a card too wide
        for its column, which arrives as a DBAPIError out of the flush.
        """
        sync = ExplodingSync()
        board = FakeBoard(card(item_id=901), card(item_id=902))
        poller = ProjectPoller(
            db_sessionmaker, board, sync, workflow, threads, FakeLead(), interval=0.01
        )

        with caplog.at_level("ERROR", logger="shannon.services.projects"):
            assert await poller.run_once() == 0

        assert sync.calls == 2, "the first surprise took the card behind it with it"
        assert "could not mirror the card" in caplog.text

    async def test_a_move_the_workflow_did_not_expect_to_fail_on_is_still_only_one_card(
        self,
        mirrored: tuple[int, int],
        db_sessionmaker: async_sessionmaker[AsyncSession],
        threads: FakeThreadGateway,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        pull, issue = mirrored
        moves = ExplodingWorkflow()
        board = FakeBoard(
            wraps(ObjectType.PR, pull, column="In Progress", item_id=701),
            wraps(ObjectType.ISSUE, issue, column="In Progress", item_id=702),
        )
        poller = ProjectPoller(
            db_sessionmaker,
            board,
            build_item_sync(db_sessionmaker, threads, TicketPolicy()),
            moves,
            threads,
            FakeLead(),
            interval=0.01,
            may_set_status=True,
        )

        with caplog.at_level("ERROR", logger="shannon.services.projects"):
            assert await poller.run_once() == 0

        assert moves.calls == 2, "the first surprise took the card behind it with it"
        assert "could not move the card" in caplog.text

    async def test_the_poller_does_not_write_the_column_it_just_read_back(
        self,
        mirrored: tuple[int, int],
        db_sessionmaker: async_sessionmaker[AsyncSession],
        threads: FakeThreadGateway,
    ) -> None:
        """The poller takes the same path a person does, and has to say one thing differently.

        It calls this BECAUSE a card moved, so telling the board would send GitHub the column it has
        just read. It terminates either way - the next poll finds nothing further changed - so the
        cost is a wasted write per moved card rather than a loop. Worth pinning rather than leaving
        as something the next person to read `set_status` has to work out.
        """
        pull, _ = mirrored
        moves = RememberingWorkflow()
        poller = ProjectPoller(
            db_sessionmaker,
            FakeBoard(wraps(ObjectType.PR, pull, column="In Progress", item_id=701)),
            build_item_sync(db_sessionmaker, threads, TicketPolicy()),
            moves,
            threads,
            FakeLead(),
            interval=0.01,
            may_set_status=True,
        )

        await poller.run_once()

        assert moves.acted_as == [None], (
            "the poller named somebody as having moved the card, and nobody did"
        )


class TestProgressRecordedForAStepThatFailed:
    """The other shape a permanently wrong card takes, and the harder one to see.

    Nothing raises out of the poll and nothing is logged as an error. A run gets half way, writes
    down the half it did, and the next poll reads that half as the whole and skips the card. The
    board and Discord then disagree for ever about an item nobody will touch again.
    """

    @pytest.fixture
    async def mirrored_pr(
        self,
        registered: Repository,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        pr_event,
    ) -> int:
        snapshot = pr_event("opened")
        await build_item_sync(db_sessionmaker, threads, PullRequestPolicy()).sync(snapshot)
        return snapshot.github_object_id

    async def test_a_move_to_done_whose_lock_was_refused_locks_on_the_next_poll(
        self, mirrored_pr: int, poller_for, threads: FakeThreadGateway
    ) -> None:
        """Locking is a separate permission on Discord's side and the last step of finishing an
        item, so it is the likeliest of them to fail on its own. The status was already written
        by then, and matching statuses used to end the card: a finished pull request kept an
        open thread for ever, and no poll ever looked at it again.
        """
        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="In review"))
        poller = poller_for(board)
        await poller.run_once()

        board.items = [wraps(ObjectType.PR, mirrored_pr, column="Done")]
        threads.fail_next_shut = True
        assert await poller.run_once() == 0

        thread_id = threads.created[0].thread_id
        assert threads.threads[thread_id].locked is False

        assert await poller.run_once() == 1, "the lock nobody got round to was written off as done"
        assert threads.threads[thread_id].locked is True

    async def test_a_cards_very_first_move_is_retried_when_discord_drops_it(
        self, mirrored_pr: int, poller_for, threads: FakeThreadGateway
    ) -> None:
        """The retry above works because that card had been seen before. The first one cannot.

        A move is several steps: the label goes to GitHub, the status goes to the row, and the
        thread is rewritten last. When the last step fails the column is deliberately not
        recorded, so the card comes round again, and that is the whole of the retry.

        For a card nobody has recorded a column for, the failed attempt has already put the
        status on the row, and a null column means never seen. The next poll reads that pair as
        the first look at a card that happens to agree with its item, writes the column down and
        returns. Nothing calls the move again. GitHub carries the new label, the row carries the
        new status, and the block at the top of the thread carries the old one for good, because
        nothing else rederives a status from a board.
        """
        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="In Review"))
        poller = poller_for(board)
        threads.fail_next_update = True

        assert await poller.run_once() == 0, "the move it could not finish was reported as done"

        assert await poller.run_once() == 1, "the card was written off without being moved"
        block = threads.metadata_of(threads.created[0].thread_id)
        assert "**Status:** In review" in block, "the thread still shows the old status"

    async def test_a_card_whose_thread_is_gone_does_not_come_round_for_ever(
        self, mirrored_pr: int, poller_for, threads: FakeThreadGateway, github_client
    ) -> None:
        """A thread deleted while the bot is offline leaves the pointer on the row.

        The gateway listener only hears about a deletion it is connected for, so a thread removed
        during a restart is never let go of. The next thing to touch the item rebuilds it, and for
        a card that is the re-render inside the move.

        Except where the move has nothing to write. A card dragged between two columns that stand
        for the same status, which is what renaming a Status field or having both Doing and In
        Progress does, reaches the branch that skips the render and goes straight to the lock. The
        lock is the one step that needs the thread to exist, and it cannot be reached without
        going past the step that would have rebuilt it.

        The refusal is then read as a bad moment worth another go, and the column is what ends a
        retry, so it never ends: a GitHub read, a Discord fetch and two warnings for that card on
        every poll, for ever, with nothing able to clear it.
        """
        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="In Progress"))
        poller = poller_for(board)
        await poller.run_once()
        opened = threads.created[0].thread_id
        threads.threads.pop(opened)

        board.items = [wraps(ObjectType.PR, mirrored_pr, column="Doing")]
        await poller.run_once()

        reads = len(github_client.pull_request_calls)
        assert await poller.run_once() == 0
        assert await poller.run_once() == 0
        assert github_client.pull_request_calls[reads:] == [], "it asks GitHub on every poll"

    async def test_a_move_discord_will_never_accept_is_not_tried_every_minute(
        self,
        mirrored_pr: int,
        poller_for,
        threads: FakeThreadGateway,
        github_client,
        db_session: AsyncSession,
    ) -> None:
        """A channel deleted, the bot removed from the server, a permission taken away: each of
        those makes the render fail with an answer no waiting changes.

        The retry below is for a bad moment. These are not bad moments, and the branch that
        writes off a permanently refused lock a few lines down says why: nothing else advances
        the column, so a card whose move cannot be carried out comes round on every poll for as
        long as the refusal lasts, and every card the team finishes joins the set and never
        leaves it. A GitHub read and a Discord call each, once a poll, growing with the team's
        throughput, for a channel that is not coming back.
        """
        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="In Review"))
        poller = poller_for(board)
        assert await poller.run_once() == 1, "the first move never happened"

        # A move a pull request is allowed to make, so the refusal under test is Discord's and
        # not the workflow declining the status itself.
        board.items = [wraps(ObjectType.PR, mirrored_pr, column="In review")]
        threads.refuses_every_update = True
        assert await poller.run_once() == 0, "it reported a move Discord refused outright"

        reads = len(github_client.pull_request_calls)
        assert await poller.run_once() == 0
        assert await poller.run_once() == 0

        assert github_client.pull_request_calls[reads:] == [], "it asked GitHub on every poll"

    async def test_a_token_that_may_no_longer_write_is_not_asked_every_minute(
        self, mirrored_pr: int, poller_for, threads: FakeThreadGateway, github_client
    ) -> None:
        """A token narrowed from write to read, or a scope somebody removed. Reads keep working
        and only the label write is refused, so the poller reaches the card and fails on it.

        That is not a bad moment. Nothing else advances the column, so the card is asked about
        on every poll for as long as the token is wrong, and every card moved after it joins the
        set and never leaves. Each one costs a GitHub read and a Discord call a poll, so a
        handful of them spend the whole hour's quota on cards that cannot move, and then nothing
        needing GitHub works either.

        A refused write is not permanent everywhere, deliberately. A token being rotated is
        minutes long and a delivery has two hours of attempts precisely so it can sit that out.
        The poller has no such budget, so it is the poller that writes the card off.
        """
        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="In Review"))
        poller = poller_for(board)
        github_client.write_error = GitHubAuthError("Resource not accessible by personal token")

        assert await poller.run_once() == 0, "it reported a move GitHub refused"

        reads = len(github_client.pull_request_calls)
        assert await poller.run_once() == 0
        assert await poller.run_once() == 0

        assert github_client.pull_request_calls[reads:] == [], "it asked GitHub on every poll"

    async def test_a_rate_limit_on_a_card_stops_the_whole_pass(
        self, mirrored_pr: int, poller_for, github_client
    ) -> None:
        """The one failure that is about the pass rather than about the card.

        Every other refusal is handled per card so one bad card cannot end the poll. A rate limit
        is the opposite: GitHub is asking this process to wait, and carrying on to the next card
        is what lengthens a secondary limit rather than waiting it out. The only thing that can
        wait is the loop above, so it has to get there.
        """
        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="In Review"))
        poller = poller_for(board)
        github_client.write_error = GitHubRateLimitError("slow down", retry_after=60)

        with pytest.raises(GitHubRateLimitError) as caught:
            await poller.run_once()

        assert caught.value.retry_after == 60, "the wait GitHub asked for did not come out"

    async def test_a_rate_limit_on_a_card_is_waited_out_by_every_board(
        self, mirrored_pr: int, poller_for, github_client, numbers: Numbers
    ) -> None:
        """A card is moved through the App installation, not a linker's grant, so its limit holds
        the whole loop, not one board. The sleep gives two hundred intervals of room for a read
        that must not happen."""
        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="In Review"))
        poller = poller_for(board)
        github_client.write_error = GitHubRateLimitError("slow down", retry_after=60)

        running = asyncio.create_task(poller.run_forever())
        await until(lambda: len(board.reads) >= 1)
        await asyncio.sleep(0.2)
        poller.stop()
        await asyncio.wait_for(running, timeout=5)

        assert len(board.reads) == 1, "it read a board again inside the window GitHub named"
        assert numbers.counted("shannon_retries_total") == {("github_rate_limit", "all_boards"): 1}

    async def test_a_wrapped_card_listed_twice_is_only_acted_on_once(
        self, mirrored_pr: int, poller_for, github_client
    ) -> None:
        """The draft half refused a repeat and the wrapped half did not, in the same function.

        The reason given for the draft guard is a property of the read rather than of drafts: a
        board is paged by cursor, and GitHub documents that a list edited while it is being paged
        can hand the same row back on two pages, which is what a board being dragged is. The
        state both halves judge against is read once for the whole board and never written to, so
        the second copy is judged against the state before the first was acted on.

        For a wrapped card that cost a second GitHub read of the item on every poll that saw it,
        against the same rate limit the board read and every command draw on, and made the pass
        report two moves where one had happened.
        """
        board = FakeBoard(
            wraps(ObjectType.PR, mirrored_pr, column="In Review"),
            wraps(ObjectType.PR, mirrored_pr, column="In Review"),
        )
        reads = len(github_client.pull_request_calls)

        moved = await poller_for(board).run_once()

        assert moved == 1, "one card moving was counted twice"
        assert len(github_client.pull_request_calls) - reads == 1, "it read the item twice"

    async def test_a_lock_no_permission_will_ever_grant_is_not_asked_for_every_minute(
        self, mirrored_pr: int, poller_for, threads: FakeThreadGateway, github_client
    ) -> None:
        """The retry above is for a bad moment. A missing permission is not one.

        Nothing else advances the column, so a card whose lock is refused comes round on every
        poll for as long as the refusal lasts. When the refusal is a permission, that is for
        ever, and every card the team ever finishes joins the set and never leaves it: a GitHub
        read and a Discord call each, once a poll, growing with throughput.

        The move itself did land, so it is written off as carried through, which is what the
        column records, and the reason is said once rather than once a poll.
        """
        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="In review"))
        poller = poller_for(board)
        await poller.run_once()

        board.items = [wraps(ObjectType.PR, mirrored_pr, column="Done")]
        threads.refuses_every_shut = True
        assert await poller.run_once() == 1, "the move it did carry out was reported as none"

        reads = len(github_client.pull_request_calls)
        assert await poller.run_once() == 0
        assert await poller.run_once() == 0
        assert github_client.pull_request_calls[reads:] == [], "it asked GitHub every poll"

    async def test_a_lock_refused_while_out_of_the_server_is_not_written_off(
        self,
        registered: Repository,
        mirrored_pr: int,
        poller_for,
        threads: FakeThreadGateway,
    ) -> None:
        """The same refusal, from a bot that has been removed rather than never allowed.

        Discord answers the two identically, and the write-off above is the wrong answer for one
        of them. Nobody is watching a poll, the column is what would send the card round again,
        and it is deliberately not written. So an admin removing the bot for five minutes left
        every card finished in that window recorded as moved with its thread open, and no poll
        ever looked at one of them again.
        """
        guild_id = registered.discord_guild_id
        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="In review"))
        poller = poller_for(board)
        await poller.run_once()

        board.items = [wraps(ObjectType.PR, mirrored_pr, column="Done")]
        threads.refuses_every_shut = True
        threads.removed_from.add(guild_id)

        assert await poller.run_once() == 0, "the move was written off while the bot was out"

        threads.refuses_every_shut = False
        threads.removed_from.clear()

        assert await poller.run_once() == 1, "the card never came round again"
        assert threads.threads[threads.created[0].thread_id].locked is True

    async def test_an_item_that_moved_under_a_poll_is_not_written_off(
        self,
        mirrored_pr: int,
        poller_for,
        workflow: ItemWorkflow,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A card whose item somebody moved while the poll waited its turn is not a card that
        was dealt with.

        The column is the only thing that brings a card round again, so what this must not do is
        write it down. Nothing else rederives a status from a board: recorded once, the card
        matches from then on and no poll looks at it again. The status commands raise a refusal
        for a board asking something the item cannot hold, which is final and is written off on
        purpose, and this must not be read as one of those.
        """
        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="In review"))
        poller = poller_for(board)
        await poller.run_once()

        board.items = [wraps(ObjectType.PR, mirrored_pr, column="Done")]
        moving = workflow.set_status
        first = {"go": True}

        async def moved_while_this_waited(**kwargs):
            if first["go"]:
                first["go"] = False
                raise ItemMovedError("somebody moved it while this was running")
            return await moving(**kwargs)

        monkeypatch.setattr(workflow, "set_status", moved_while_this_waited)

        assert await poller.run_once() == 0, "a card nothing was done to was counted as moved"
        assert await poller.run_once() == 1, "the card was written off and never came round again"

    async def test_a_draft_whose_thread_edit_was_refused_is_mirrored_again(
        self, board_channel: None, poller_for, threads: FakeThreadGateway
    ) -> None:
        """The row is committed before the Discord call that shows it, deliberately, and a
        delivery that fails after it is retried by the worker. A card has no worker: it comes
        back only when GitHub's timestamp beats the stored one, and the failed sync had just
        made those equal.
        """
        board = FakeBoard(card())
        poller = poller_for(board)
        await poller.run_once()
        thread_id = threads.created[0].thread_id

        board.items = [card(title="Write the poller, properly", at="2026-08-21T10:00:00Z")]
        threads.fail_next_update = True
        assert await poller.run_once() == 0

        assert await poller.run_once() == 1, "a refused edit left the thread wrong for ever"
        assert threads.threads[thread_id].name == "Write the poller, properly"

    async def test_a_draft_whose_very_first_message_was_refused_is_mirrored_again(
        self, board_channel: None, poller_for, threads: FakeThreadGateway
    ) -> None:
        """The same repair, on the mirror that has nothing stored to put back.

        Opening a thread and writing the first message in it are two Discord calls and two
        permissions, so a server that grants Create Public Threads and not Send Messages in
        Threads refuses the second every time. The thread is real by then and the sync attaches
        it on purpose, so the row ends up holding both the card's timestamp and a thread id.

        Putting the mark back used to be skipped whenever nothing had been stored before, on the
        grounds that a card with no timestamp or no thread is offered again anyway. This row has
        both, so neither escape applied: the card compared its own timestamp with itself for
        ever, and Discord kept an empty thread named after it with no block in it.
        """
        board = FakeBoard(card())
        poller = poller_for(board)
        threads.fail_next_first_message = True

        assert await poller.run_once() == 0
        empty = threads.created[0]
        assert empty.metadata_message_id is None, "nothing was refused, so this proves nothing"

        assert await poller.run_once() == 1, "the card was never offered again"
        assert threads.threads[empty.thread_id].metadata_message_id is not None
        assert len(threads.created) == 1, "it opened a second thread beside the empty one"


class ExplodingSync:
    """A sync that fails the way nobody wrote a branch for, counting how often it was asked."""

    def __init__(self) -> None:
        self.calls = 0

    async def sync(
        self,
        snapshot: TrackedSnapshot,
        *,
        settles_the_lock: bool = True,
        arrived: int | None = None,
        read_after: int | None = None,
    ) -> SyncResult:
        self.calls += 1
        raise RuntimeError("something nobody wrote a branch for")


class RememberingWorkflow:
    """Records how it was asked, for the one thing the poller says differently from a person."""

    def __init__(self) -> None:
        # Who the poller said was acting. None is the answer that matters: a board write is made
        # AS somebody since issue #170, and no member asked for a poll.
        self.acted_as: list[int | None] = []

    async def set_status(
        self,
        *,
        thread_id: int,
        status: Status | None,
        column: str = "",
        acting: int | None = None,
    ) -> WorkflowOutcome:
        self.acted_as.append(acting)
        return WorkflowOutcome("Canon-Regularis/Shannon-bot", 7, changed=True)


class ExplodingWorkflow:
    """The same, for the half of the poll that moves an item somebody else already mirrored."""

    def __init__(self) -> None:
        self.calls = 0

    async def set_status(
        self,
        *,
        thread_id: int,
        status: Status | None,
        column: str = "",
        acting: int | None = None,
    ) -> WorkflowOutcome:
        self.calls += 1
        raise RuntimeError("something nobody wrote a branch for")


class TestACardThatIsAlreadyDoneWhenItIsFirstMirrored:
    """Turning ticket mirroring on against a board that has been in use for a while.

    A deleted thread is the rare way in. This is the ordinary one: somebody runs `/set_channel`
    for tickets, and the first poll mirrors everything on the board at once, including whatever
    is already sitting in Done. Every one of those threads is opened for the first time with the
    row already reading DONE.
    """

    async def test_the_first_poll_does_not_arrive_with_the_thread_shut(
        self, board_channel: None, poller_for, threads: FakeThreadGateway
    ) -> None:
        poller = poller_for(FakeBoard(card(column="Done")))

        await poller.run_once()

        opened = threads.created[0].thread_id
        assert threads.threads[opened].locked is False, "it arrived shut before anybody saw it"
        assert threads.shut_calls == [], (
            "it touched the lock at all, which costs a call per card. Against `shut_calls`: `shuts`"
            " records only a lock that MOVED, so this held whether the call was made or not"
        )

    async def test_a_card_dragged_back_out_of_done_is_not_left_shut(
        self,
        board_channel: None,
        poller_for,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
    ) -> None:
        """What makes shutting it on the way in unrecoverable rather than merely wrong.

        Nothing in this bot unlocks a thread a card coming back out of Done would need: the one
        lock a ticket thread gets is its card archived off the board (issue #198), lifted when the
        card comes back, and a column is not that. The sync's unlock is reached only by
        `locked` answering False and `TicketPolicy` answers None to everything, the branch that
        shuts a new thread runs only for a thread being opened, and `/status In review` refuses a
        ticket thread outright because the workflow is built for pull requests and issues. So a
        card shut in Done and then dragged back to In Progress would be live work nobody in
        Discord could reply to, with no way back short of a moderator doing it by hand.
        """
        board = FakeBoard(card(column="Done"))
        poller = poller_for(board)
        await poller.run_once()
        opened = threads.created[0].thread_id

        board.items = [card(column="In Progress", at="2026-08-20T11:00:00Z")]
        assert await poller.run_once() == 1, "the move was never picked up"

        db_session.expire_all()
        item = await db_session.scalar(
            select(TrackedItem).where(TrackedItem.github_object_type == ObjectType.TICKET)
        )
        assert item is not None
        assert item.status is Status.IN_REVIEW, "the column never reached the row"
        assert threads.threads[opened].locked is False, "live work in a thread nobody can answer"


class TestATicketWhoseThreadSomebodyDeleted:
    """A draft card has no webhook, so nothing else was ever going to notice.

    An issue or a pull request is told again by its next delivery, and the write path turns the
    refusal into a replacement. A draft's only visitor is the poller, which decides whether to
    look at a card by comparing timestamps against a row that still holds a thread id, so it
    passes the card over without a Discord call and without a log line. A card parked in Done
    that nobody edits again is mirrored nowhere, permanently, and nothing says so.

    Discord does say so, on the gateway. Letting go of the pointer when it does is what puts a
    draft back on the same footing as everything else.
    """

    async def test_the_poller_alone_never_notices(
        self, board_channel: None, poller_for, threads: FakeThreadGateway
    ) -> None:
        board = FakeBoard(card())
        poller = poller_for(board)
        await poller.run_once()
        opened = threads.created[0].thread_id
        threads.threads.pop(opened)

        calls = len(threads.created)
        assert await poller.run_once() == 0
        assert await poller.run_once() == 0

        assert len(threads.created) == calls, "it rebuilt something without being told"

    async def test_letting_go_of_the_pointer_is_what_rebuilds_it(
        self,
        board_channel: None,
        poller_for,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        db_session: AsyncSession,
    ) -> None:
        board = FakeBoard(card())
        poller = poller_for(board)
        await poller.run_once()
        opened = threads.created[0].thread_id
        threads.threads.pop(opened)

        # What the gateway listener does when Discord reports the deletion.
        item = await db_session.scalar(
            select(TrackedItem).where(TrackedItem.github_object_type == ObjectType.TICKET)
        )
        assert item is not None
        async with db_sessionmaker() as session, session.begin():
            await ThreadPointerStore(session).forget_thread(item.id, dead_thread_id=opened)

        assert await poller.run_once() == 1, "the card was never mirrored again"
        rebuilt = threads.created[-1].thread_id
        assert rebuilt != opened
        assert rebuilt in threads.threads

    async def test_a_rebuilt_card_in_done_is_still_open_to_replies(
        self,
        board_channel: None,
        poller_for,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        db_session: AsyncSession,
    ) -> None:
        """A card in Done is DONE on the row, and its thread was never locked for it.

        The board put that status there, not a person, and `TicketPolicy.locked` answers None to
        every snapshot on purpose: a column is not a closed state, and a card moves back out of
        Done. Shutting a rebuilt thread because the row says DONE would invent a lock the
        original never had, and nothing would take it off again - the only lock the poller lifts
        is the one archiving set (issue #198) - so the card would come back out of Done into a
        thread nobody could answer in.

        The pull request rule this sits next to is the opposite and for the opposite reason: its
        DONE is `/status Done`, which locks, and the row is the only record of it.
        """
        board = FakeBoard(card(column="Done"))
        poller = poller_for(board)
        await poller.run_once()
        opened = threads.created[0].thread_id
        assert threads.threads[opened].locked is False, "the poller locked it on the way in"
        threads.threads.pop(opened)

        item = await db_session.scalar(
            select(TrackedItem).where(TrackedItem.github_object_type == ObjectType.TICKET)
        )
        assert item is not None
        assert item.status is Status.DONE, (
            "the column never reached the row, so this proves nothing"
        )
        async with db_sessionmaker() as session, session.begin():
            await ThreadPointerStore(session).forget_thread(item.id, dead_thread_id=opened)

        assert await poller.run_once() == 1
        rebuilt = threads.created[-1].thread_id
        assert threads.threads[rebuilt].locked is False, "the replacement came back shut"


class TestSayingWhatMovedOnACard:
    """Issue #182. A card's board metadata changed, so its thread is told - once, in one line.

    The block at the top of the thread is rewritten on every poll that sees a card move, and a
    reader scrolling past it learns nothing about WHAT moved. This is the line that says so.

    One line listing every field rather than a line each, which is the shape a poll gives it: a
    board read sees a card's fields together, so somebody dragging a card and setting its points in
    the same minute did one thing and hears about it once.

    A card's fields are its labels, so since issue #163 the line is only said in a thread that
    asked for them, and every test here about what it says asks first.
    """

    CARD = 505

    def lines(self, threads: FakeThreadGateway) -> list[str]:
        """Every change line posted, which is every post that is not a metadata block."""
        return [said for _, said in threads.posts if "Ticket updated" in said]

    async def asking(
        self, sessionmaker: async_sessionmaker[AsyncSession], threads: FakeThreadGateway
    ) -> None:
        """What `/track labels on` leaves behind in the card's thread, once it has one."""
        await track(sessionmaker, thread_id=threads.created[0].thread_id, on=(TrackedEvent.LABELS,))

    async def first_seen(
        self,
        poller_for,
        threads: FakeThreadGateway,
        sessionmaker: async_sessionmaker[AsyncSession],
    ) -> int:
        """A card already mirrored, with its fields recorded and its thread asking for the line.
        Answers its thread id."""
        await poller_for(FakeBoard(filled())).run_once()
        await self.asking(sessionmaker, threads)
        return threads.created[0].thread_id

    async def test_a_card_seen_for_the_first_time_says_nothing(
        self, board_channel: None, poller_for, threads: FakeThreadGateway
    ) -> None:
        """The most important rule in this half, and the loudest way to get it wrong.

        Nothing is stored for a card nobody has polled, so every field reads as having changed from
        nothing. Announcing that would mean every card on a board posting every field it has, all
        at once, the minute this shipped. The block the sync just wrote IS the announcement for a
        card nobody has seen.
        """
        await poller_for(FakeBoard(filled())).run_once()

        assert self.lines(threads) == []

    async def test_a_card_that_already_had_a_thread_and_no_record_says_nothing(
        self,
        board_channel: None,
        poller_for,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """Every card on every board, the minute this ships - and the case the test above cannot
        reach.

        That one polls a card once, when it has no thread yet, so it is silent for a reason this
        rule does not own: there was nowhere to say anything. THIS one has a thread already and no
        recorded fields, which is exactly what a card mirrored before the column existed looks
        like. Without the guard, a board of fifty cards posts fifty messages naming every field it
        has, all at once, the first time the poller runs after a deploy.

        A mutation that dropped the guard and read a missing record as an empty one passed every
        other test in this class. This is the one that fails - in a thread that asked for the
        line, or it would fail to say anything for the thread's reason instead.
        """
        await poller_for(FakeBoard(filled())).run_once()
        await self.asking(db_sessionmaker, threads)
        # Put the row back the way a deploy finds it: mirrored, with a thread, and never recorded.
        await db_session.execute(
            update(TrackedItem)
            .where(TrackedItem.github_object_type == ObjectType.TICKET)
            .values(shown_fields=None)
        )
        await db_session.commit()

        await poller_for(
            FakeBoard(replace(filled(), priority_name="LOW", updated_at=LATER))
        ).run_once()

        assert self.lines(threads) == [], "a deploy announced a card nobody had touched"

    async def test_and_the_poll_after_that_one_does_say_what_moved(
        self,
        board_channel: None,
        poller_for,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """The other half, so the test above is a baseline being written rather than a card going
        permanently quiet. Recorded once, silent once, ordinary from then on."""
        await poller_for(FakeBoard(filled())).run_once()
        await self.asking(db_sessionmaker, threads)
        await db_session.execute(
            update(TrackedItem)
            .where(TrackedItem.github_object_type == ObjectType.TICKET)
            .values(shown_fields=None)
        )
        await db_session.commit()
        await poller_for(
            FakeBoard(replace(filled(), priority_name="LOW", updated_at=LATER))
        ).run_once()

        await poller_for(
            FakeBoard(replace(filled(), priority_name="MEDIUM", updated_at=LATER_STILL))
        ).run_once()

        assert "Priority: LOW → MEDIUM" in self.lines(threads)[0]

    async def test_a_changed_field_says_one_line(
        self,
        board_channel: None,
        poller_for,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        await self.first_seen(poller_for, threads, db_sessionmaker)

        moved = replace(filled(), priority_name="LOW", updated_at=LATER)
        await poller_for(FakeBoard(moved)).run_once()

        said = self.lines(threads)
        assert len(said) == 1
        assert "Priority: HIGH → LOW" in said[0]
        # `Updated` rides along on every line, because the poll only looks at a card whose
        # timestamp moved - so it is always one of the things that did.
        assert "Updated: <t:" in said[0]

    async def test_three_changed_fields_still_say_one_line(
        self,
        board_channel: None,
        poller_for,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """Not three. A single drag that also set two fields is one action and one notification."""
        await self.first_seen(poller_for, threads, db_sessionmaker)

        moved = replace(
            filled(),
            column="Done",
            priority_name="LOW",
            story_point="13",
            updated_at=LATER,
        )
        await poller_for(FakeBoard(moved)).run_once()

        said = self.lines(threads)
        assert len(said) == 1, "a field got a line of its own"
        for expected in ("Status: In Progress → Done", "Priority: HIGH → LOW"):
            assert expected in said[0]
        assert "Story Point: 05 → 13" in said[0]

    async def test_a_card_nobody_touched_never_reaches_the_comparison(
        self,
        board_channel: None,
        poller_for,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """The guard, and that this is not once a poll. A board is read whole every poll, so a
        card nobody touched is offered again for ever - and stopped before any of this by the
        timestamp not having moved. That gate is what makes the rest cheap: a quiet board asks the
        database nothing and says nothing.
        """
        await self.first_seen(poller_for, threads, db_sessionmaker)

        await poller_for(FakeBoard(filled())).run_once()

        assert self.lines(threads) == []

    async def test_a_re_stamp_with_nothing_else_says_only_that(
        self,
        board_channel: None,
        poller_for,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """A newer timestamp and not one other field different, which is GitHub re-stamping a card.

        It used to be silent and is not any more, because issue #182 asked for `Updated` to be
        reported like the rest. What makes that tolerable rather than noise is that the title and
        the description are watched too: the two edits that move a timestamp without moving
        anything else here now name themselves, so a line carrying ONLY a timestamp means what it
        says instead of hiding a change the reader cannot see.
        """
        await self.first_seen(poller_for, threads, db_sessionmaker)

        await poller_for(FakeBoard(replace(filled(), updated_at=LATER))).run_once()

        said = self.lines(threads)
        assert len(said) == 1
        assert said[0].count("-# ") == 1, "something other than the timestamp was reported"
        assert "Updated: <t:" in said[0]

    async def test_a_card_with_no_timestamp_is_compared_every_poll_and_stays_quiet(
        self,
        board_channel: None,
        poller_for,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """The one card the timestamp gate does not stop, and the reason the comparison keeps its
        own guard.

        `_has_moved` syncs a card with no `updated_at` unconditionally - deliberately, because
        GitHub always sends one, so that arm is a guard rather than a case and re-syncing is a
        wasted edit where skipping is a change nobody sees. The cost is that such a card reaches
        this comparison on EVERY poll, with a stored record and a thread to post in. Nothing moved,
        so nothing is said; without the guard it would post an empty line once a poll for as long
        as the card existed, which is the worst failure available here.
        """
        timeless = replace(filled(), updated_at=None)
        await poller_for(FakeBoard(timeless)).run_once()
        await self.asking(db_sessionmaker, threads)

        await poller_for(FakeBoard(timeless)).run_once()

        assert self.lines(threads) == []

    async def test_a_creator_changing_is_never_named(
        self,
        board_channel: None,
        poller_for,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """ "Updates to all aside from creator", which is the issue's own words. A card's creator
        does not change in practice, and being told who made something is not news about it
        moving - so it is shown in the block and never announced.

        The line is not empty any more, because the timestamp moved and a timestamp that moved is
        reported. What this pins is the one field left out of the comparison: the creator is
        nowhere in it, under either name.
        """
        await self.first_seen(poller_for, threads, db_sessionmaker)

        moved = replace(filled(), creator=Actor("somebody-else"), updated_at=LATER)
        await poller_for(FakeBoard(moved)).run_once()

        said = self.lines(threads)[0]
        assert "Creator" not in said
        assert "somebody-else" not in said

    async def test_a_renamed_card_names_its_title(
        self,
        board_channel: None,
        poller_for,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """Watched BECAUSE `Updated` is. A title edit moves the timestamp and nothing else here,
        so without this the line would report that a card changed without saying what - and after
        its column, the title is the commonest thing about a card to change."""
        await self.first_seen(poller_for, threads, db_sessionmaker)

        moved = replace(filled(), title="Write the poller properly", updated_at=LATER)
        await poller_for(FakeBoard(moved)).run_once()

        assert "Ticket Name: Write the poller → Write the poller properly" in self.lines(threads)[0]

    async def test_a_rewritten_description_names_itself_and_is_cut(
        self,
        board_channel: None,
        poller_for,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """The other edit that moves a timestamp on its own, and the one that would break the
        message if it were not cut: a description runs to seven hundred characters, two values of
        one would be most of what Discord takes, and the block directly above carries it in full.
        """
        await self.first_seen(poller_for, threads, db_sessionmaker)

        moved = replace(filled(), body="x" * 400, updated_at=LATER)
        await poller_for(FakeBoard(moved)).run_once()

        said = self.lines(threads)[0]
        assert "Description: what the card asks for →" in said
        assert said.count("x") == CARD_FIELD_LIMIT, "the new description was not cut"
        # `cut` keeps the whole budget and then appends its mark, so the count is the
        # limit exactly rather than one short of it.
        assert "…" in said

    async def test_a_field_set_for_the_first_time_reads_from_none(
        self,
        board_channel: None,
        poller_for,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """A board that gained a field, or a card somebody finally filled in. "None to General" is
        what setting it did, so that is what it says."""
        await poller_for(FakeBoard(replace(filled(), area=None))).run_once()
        await self.asking(db_sessionmaker, threads)

        await poller_for(FakeBoard(replace(filled(), updated_at=LATER))).run_once()

        assert "Area: None → General" in self.lines(threads)[0]

    async def test_a_created_stamp_is_watched_like_the_rest(
        self,
        board_channel: None,
        poller_for,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """`Created` is in the watched set because issue #182's field list named it, and this is
        the test that says so.

        The cause here is artificial and the behaviour is not. A real card's created-at cannot
        change, so nothing else in this class can ever make this row appear - which is precisely
        why it needs its own test: dropping the row from the watched set broke no test at all, and
        a field the issue asked for that nothing checks is the kind of gap nobody finds.
        """
        await poller_for(FakeBoard(replace(filled(), created_at=LATER))).run_once()
        await self.asking(db_sessionmaker, threads)

        moved = replace(filled(), created_at=LATER_STILL, updated_at=LATER)
        await poller_for(FakeBoard(moved)).run_once()

        said = self.lines(threads)[0]
        assert "Created: <t:" in said
        assert said.count("Created") == 1, "the Last Updated row was read as this one"

    async def test_a_discord_refusal_costs_the_line_and_not_the_record(
        self,
        board_channel: None,
        poller_for,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Recorded first, said second. A refusal before the write would say the same thing on
        every poll until somebody granted the permission, which is worse than missing it once.

        Proved by the poll AFTER the refusal: the record landed, so there is nothing left to say.
        """
        await self.first_seen(poller_for, threads, db_sessionmaker)
        threads.post_error = DiscordGatewayError("Missing Access")

        with caplog.at_level("WARNING", logger="shannon.services.projects"):
            await poller_for(
                FakeBoard(replace(filled(), priority_name="LOW", updated_at=LATER))
            ).run_once()

        assert "could not say what moved" in caplog.text
        threads.post_error = None

        await poller_for(
            FakeBoard(replace(filled(), priority_name="LOW", updated_at=LATER_STILL))
        ).run_once()

        # Not an empty line any more: the second poll carries a third timestamp, and a
        # timestamp that moved is reported. What proves the record landed is the PRIORITY being
        # absent - that was the change the refused line carried, and nothing says it twice.
        said = self.lines(threads)[0]
        assert "Priority" not in said, "it said the change it had already recorded"
        assert "Updated: <t:" in said

    async def test_a_thread_that_never_asked_hears_nothing_and_its_record_still_moves(
        self,
        board_channel: None,
        poller_for,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """Off until somebody asks, issue #163. Recorded all the same, so a thread that asks later
        hears what moves from then on rather than everything that moved while it was not asking.
        """
        await poller_for(FakeBoard(filled())).run_once()
        await poller_for(
            FakeBoard(replace(filled(), priority_name="LOW", updated_at=LATER))
        ).run_once()
        assert self.lines(threads) == []

        await self.asking(db_sessionmaker, threads)
        await poller_for(
            FakeBoard(replace(filled(), priority_name="MEDIUM", updated_at=LATER_STILL))
        ).run_once()

        said = self.lines(threads)
        assert len(said) == 1
        assert "Priority: LOW → MEDIUM" in said[0], "it caught up on a move nobody asked to hear"


# ---------------------------------------------------------------------------------------
# Somebody clicks Convert to issue on a draft card.
#
# The card survives it: its project item id does not change and its thread does not know
# anything happened. What it WRAPS changes, so it leaves the half of the poll that mirrors
# drafts and enters the half that moves items somebody else already mirrored - which finds
# them by the id of the thing they wrap. The ticket row is keyed by the CARD id, so nothing
# ever visits it again: a thread frozen at the last draft render, and a second one opened by
# the issue's own webhook. Two threads, one piece of work.
# ---------------------------------------------------------------------------------------
CARD = 901
ISSUE_BEHIND_IT = 12


async def ticket(session: AsyncSession) -> TrackedItem | None:
    session.expire_all()
    return await session.scalar(
        select(TrackedItem).where(TrackedItem.github_object_type == ObjectType.TICKET)
    )


def said_in(threads: FakeThreadGateway, thread_id: int) -> list[str]:
    return [body for where, body in threads.posts if where == thread_id]


async def let_go_elsewhere(sessionmaker: async_sessionmaker[AsyncSession], card_id: int) -> None:
    """Let go of a card's thread from outside the pass, as a thread deleted on Discord is.

    Nothing the pass read before this can see it. Only the guard on the pointer can.
    """
    async with sessionmaker() as session, session.begin():
        row = await session.scalar(
            select(TrackedItem).where(
                TrackedItem.github_object_type == ObjectType.TICKET,
                TrackedItem.github_object_id == card_id,
            )
        )
        assert row is not None
        if row.discord_thread_id is not None:
            await ThreadPointerStore(session).forget_thread(
                row.id, dead_thread_id=row.discord_thread_id
            )


class TestHandingTheThreadOver:
    @pytest.fixture
    async def mirrored_draft(
        self,
        registered: Repository,
        board_channel: None,
        poller_for,
        db_session: AsyncSession,
    ) -> int:
        """A draft card with a thread, exactly as an ordinary poll leaves it."""
        await poller_for(FakeBoard(card(item_id=CARD))).run_once()
        row = await ticket(db_session)
        assert row is not None and row.discord_thread_id is not None
        return row.discord_thread_id

    @pytest.fixture
    def converted(self) -> FakeBoard:
        """The same card, now wrapping an issue. Same item id - that is the difficulty."""
        return FakeBoard(wraps(ObjectType.ISSUE, ISSUE_BEHIND_IT, item_id=CARD))

    async def test_the_draft_thread_is_let_go_of(
        self, mirrored_draft: int, poller_for, converted: FakeBoard, db_session: AsyncSession
    ) -> None:
        """The pointer, not the row. The row is the idempotency guard: the card is offered again
        on every poll for ever, and a null pointer is what makes the second visit do nothing."""
        await poller_for(converted).run_once()

        row = await ticket(db_session)
        assert row is not None, "the row was deleted rather than emptied"
        assert row.discord_thread_id is None

    async def test_the_old_thread_is_told_where_to_go_once(
        self, mirrored_draft: int, poller_for, converted: FakeBoard, threads: FakeThreadGateway
    ) -> None:
        """A thread that simply stops is how somebody sits waiting in it.

        Said once, not once a poll. The card stays on the board and is offered on every
        poll for ever, so the null pointer left behind is what stops a second visit saying
        it again - which is most of why the row is kept rather than deleted.
        """
        poller = poller_for(converted)
        await poller.run_once()
        await poller.run_once()

        said = said_in(threads, mirrored_draft)
        assert len(said) == 1, "it handed the same thread over twice"
        assert "### 🟣 Converted" in said[0]
        assert "This thread is locked and archived." in said[0]

    async def test_it_names_the_issue_rather_than_a_thread(
        self, mirrored_draft: int, poller_for, converted: FakeBoard, threads: FakeThreadGateway
    ) -> None:
        """The issue's own thread is opened by its `opened` webhook, which may not have arrived
        and may still be being retried - so a thread id here would be a guess. The issue's page
        exists the moment GitHub converted it, which is why the race needs no ordering rule."""
        await poller_for(converted).run_once()

        said = "\n".join(said_in(threads, mirrored_draft))
        assert "https://github.com/" in said

    async def test_the_old_thread_ends_locked_and_archived(
        self, mirrored_draft: int, poller_for, converted: FakeBoard, threads: FakeThreadGateway
    ) -> None:
        """Both halves, because the shut happens twice and only the second one archives.

        `threads.shuts` cannot see this. It records transitions of `locked`, and the second shut
        changes only `archived` - so the obvious assertion, `(thread, True) in shuts`, passes
        whether the second shut exists or not, which is to say it asserts nothing about the
        ordering this whole path is built around. The state the thread is left in is the only
        witness. Archived but unlocked and it quietly reopens on the next reply; locked but
        unarchived and it sits in the channel list until Discord's own window closes it.
        """
        await poller_for(converted).run_once()

        thread = threads.threads[mirrored_draft]
        assert (thread.locked, thread.archived) == (True, True)

    async def test_it_shuts_posts_and_shuts_again(
        self, mirrored_draft: int, poller_for, converted: FakeBoard, threads: FakeThreadGateway
    ) -> None:
        """The order, pinned directly. Shut first so the line can say whether the lock landed,
        then post, then shut again because posting reopens an archived thread.

        Two asks and one transition is the signature of exactly this sequence: `shut_calls` records
        every ask and `shuts` only the ones that changed `locked`.
        """
        await poller_for(converted).run_once()

        assert threads.shut_calls == [(mirrored_draft, True), (mirrored_draft, True)]
        assert threads.shuts == [(mirrored_draft, True)]
        assert threads.unarchived == [mirrored_draft], "the post did not reopen what the shut shut"

    async def test_a_refused_post_costs_the_line_and_keeps_the_lock(
        self,
        mirrored_draft: int,
        poller_for,
        converted: FakeBoard,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Forget first, say second. The pointer is already gone by the time Discord is asked, so
        a refusal costs the signpost - not the hand-over itself, which is the part that matters.

        The LOCK survives it now, which it did not before: the shut is asked for first, so a thread
        whose signpost was refused is still closed rather than left open with nothing said in it.
        """
        threads.post_error = DiscordGatewayError("Missing Access")

        with caplog.at_level("WARNING", logger="shannon.services.projects"):
            await poller_for(converted).run_once()

        db_session.expire_all()
        row = await ticket(db_session)
        assert row is not None and row.discord_thread_id is None, "the pointer survived"
        assert "could not hand thread" in caplog.text

        thread = threads.threads[mirrored_draft]
        assert (thread.locked, thread.archived) == (True, True), "a refused line cost the lock"

    async def test_a_refused_shut_costs_the_lock_and_says_nothing_about_it(
        self,
        mirrored_draft: int,
        poller_for,
        converted: FakeBoard,
        threads: FakeThreadGateway,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The other arm, and the reason the line is told whether the lock landed.

        A server without Manage Threads refuses the shut. The hand-over still has to happen and
        the signpost is the only thing that will ever tell a reader of this thread where the work
        went - so the line goes in regardless, minus the sentence it can no longer stand behind.
        Claiming a lock here would tell somebody they cannot reply somewhere they can.
        """
        threads.refuses_every_shut = True

        with caplog.at_level("WARNING", logger="shannon.services.projects"):
            await poller_for(converted).run_once()

        said = said_in(threads, mirrored_draft)
        assert len(said) == 1, "the signpost went down with the lock"
        assert "https://github.com/" in said[0], "it stopped saying where the work went"
        assert "locked" not in said[0], "it claimed a lock Discord refused"
        # Whole, because the line is a helper shared with a deleted card's thread and finished
        # by its caller: the fragment alone would pass with the caller's half gone.
        handed_to = converted.items[0].html_url
        assert (
            f"could not shut thread {mirrored_draft} before handing it over to {handed_to}"
            in caplog.text
        )

        assert threads.threads[mirrored_draft].locked is False

    async def test_a_second_poll_hands_nothing_over_again(
        self, mirrored_draft: int, poller_for, converted: FakeBoard, threads: FakeThreadGateway
    ) -> None:
        """The null pointer is what stops it. The card stays on the board and is offered on every
        poll for ever, so without that this would say the same line once a poll."""
        poller = poller_for(converted)

        await poller.run_once()
        once = len(said_in(threads, mirrored_draft))
        await poller.run_once()

        assert len(said_in(threads, mirrored_draft)) == once

    async def test_a_card_that_was_never_a_draft_here_is_left_alone(
        self, board_channel: None, poller_for, threads: FakeThreadGateway
    ) -> None:
        """A card id and a ticket row's id are the same number only because the poller wrote it
        that way. A wrapped card whose id matches no ticket has nothing to hand over."""
        await poller_for(
            FakeBoard(wraps(ObjectType.ISSUE, ISSUE_BEHIND_IT, item_id=404404))
        ).run_once()

        assert threads.posts == []
        # The lock, not only the line. Under shut-first the lock is the FIRST thing the hand-over
        # does, so a guard that stopped holding here would shut a live thread before anything was
        # ever posted into it, and watching only the posts would not notice.
        assert threads.shut_calls == []

    async def test_a_draft_that_is_still_a_draft_is_left_alone(
        self, mirrored_draft: int, poller_for, threads: FakeThreadGateway
    ) -> None:
        """The guard is that the card WRAPS something now. A draft polled again is an ordinary
        card and must keep its thread."""
        before = len(said_in(threads, mirrored_draft))

        await poller_for(FakeBoard(card(item_id=CARD))).run_once()

        assert len(said_in(threads, mirrored_draft)) == before
        # And it is still a thread somebody can reply in. The hand-over shuts before it speaks, so
        # a draft wrongly taken for converted would be locked on every poll while saying nothing.
        assert threads.threads[mirrored_draft].locked is False

    async def test_a_pass_reads_what_the_repository_tracks_once(
        self,
        mirrored_draft: int,
        poller_for,
        converted: FakeBoard,
        threads: FakeThreadGateway,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The hand-over reads the same map the moves compare against. That read is every tracked
        item of the repository, on every pass of every board, so a second one is a cost paid every
        couple of seconds for an answer the first already gave."""
        reads = 0
        board_state = TrackedItemStore.board_state

        async def counted(store: TrackedItemStore, *, repository_id: int) -> object:
            nonlocal reads
            reads += 1
            return await board_state(store, repository_id=repository_id)

        monkeypatch.setattr(TrackedItemStore, "board_state", counted)

        await poller_for(converted).run_once()

        assert reads == 1
        assert len(said_in(threads, mirrored_draft)) == 1, "the hand-over stopped happening"

    async def test_a_thread_let_go_of_before_its_turn_is_not_told(
        self,
        registered: Repository,
        board_channel: None,
        poller_for,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Two cards converted in one pass, and the second's thread let go of elsewhere while the
        first is handed over. The map the pass read still points at it, so only the guard on the
        pointer knows: a thread it did not let go of is not this pass's to shut or tell."""
        other = CARD + 1
        await poller_for(FakeBoard(card(item_id=CARD), card(item_id=other))).run_once()
        first = await thread_of(db_session, CARD)
        second = await thread_of(db_session, other)
        assert first is not None and second is not None

        set_shut = threads.set_shut

        async def letting_the_other_go(*, thread_id: int, shut: bool) -> None:
            if thread_id == first:
                await let_go_elsewhere(db_sessionmaker, other)
            await set_shut(thread_id=thread_id, shut=shut)

        monkeypatch.setattr(threads, "set_shut", letting_the_other_go)

        await poller_for(
            FakeBoard(
                wraps(ObjectType.ISSUE, ISSUE_BEHIND_IT, item_id=CARD),
                wraps(ObjectType.ISSUE, ISSUE_BEHIND_IT + 1, item_id=other),
            )
        ).run_once()

        assert len(said_in(threads, first)) == 1
        assert said_in(threads, second) == [], "a thread let go of elsewhere was told"
        assert (second, True) not in threads.shut_calls


class TestRememberingWhichCardWrapsWhat:
    """The pairing the whole board-write path stands on, and the only place it can be learnt.

    GitHub answers no per-item project lookup, so "which card wraps this issue" is answerable
    only by reading a board whole and inverting it - which is what a poll already does. Nothing
    else in the codebase ever sees both ids.
    """

    @pytest.fixture
    async def mirrored(
        self,
        registered: Repository,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        pr_event,
        issue_event,
    ) -> tuple[int, int]:
        """A pull request and an issue, both already mirrored from their own webhooks."""
        pull = pr_event("opened")
        issue = issue_event("opened")
        await build_item_sync(db_sessionmaker, threads, PullRequestPolicy()).sync(pull)
        await build_item_sync(db_sessionmaker, threads, IssuePolicy()).sync(issue)
        return pull.github_object_id, issue.github_object_id

    async def test_a_wrapped_cards_id_is_written_against_its_item(
        self, mirrored: tuple[int, int], poller_for, db_session: AsyncSession
    ) -> None:
        pull, _ = mirrored

        await poller_for(FakeBoard(wraps(ObjectType.PR, pull, item_id=701))).run_once()

        db_session.expire_all()
        item = await db_session.scalar(
            select(TrackedItem).where(TrackedItem.github_object_id == pull)
        )
        assert item is not None
        assert item.project_item_id == 701

    async def test_it_is_learnt_even_when_the_card_has_not_moved(
        self, mirrored: tuple[int, int], poller_for, db_session: AsyncSession
    ) -> None:
        """The whole reason it is its own pass. A card that has not moved returns early without
        writing anything, and on a real board that is nearly every card on nearly every poll -
        so hung off a move, a board stable since the deploy would never record a single id and
        no /status on it would have anywhere to write."""
        pull, _ = mirrored
        board = FakeBoard(wraps(ObjectType.PR, pull, column="In Progress", item_id=701))
        poller = poller_for(board, may_set_status=False)

        await poller.run_once()
        await poller.run_once()

        db_session.expire_all()
        item = await db_session.scalar(
            select(TrackedItem).where(TrackedItem.github_object_id == pull)
        )
        assert item is not None and item.project_item_id == 701

    async def test_a_card_whose_item_is_not_tracked_here_pairs_nothing(
        self, board_channel: None, poller_for, db_session: AsyncSession
    ) -> None:
        await poller_for(FakeBoard(wraps(ObjectType.ISSUE, 999999, item_id=702))).run_once()

        db_session.expire_all()
        paired = await db_session.scalars(
            select(TrackedItem).where(TrackedItem.project_item_id.is_not(None))
        )
        assert list(paired) == []

    async def test_the_pairing_is_not_inverted(
        self, mirrored: tuple[int, int], poller_for, db_session: AsyncSession
    ) -> None:
        """Both are integers, so swapping them type-checks, passes every other test and writes a
        row id where a card id belongs. Asserted against the two numbers being different."""
        pull, _ = mirrored

        await poller_for(FakeBoard(wraps(ObjectType.PR, pull, item_id=701))).run_once()

        db_session.expire_all()
        item = await db_session.scalar(
            select(TrackedItem).where(TrackedItem.github_object_id == pull)
        )
        assert item is not None
        assert item.project_item_id != item.id, "it stored the row id rather than the card id"


class TestACommandLandingWhileTheBoardIsBeingRead:
    """The poll reads the board, mirrors drafts, and only then reads what it last saw.

    Mirroring drafts is Discord round trips, so that gap is seconds wide. A `/status` landing in it
    was compared STALE board against FRESH memory: the card looked as though somebody had dragged it
    back to where the listing said, so the poller "mirrored" that and undid the command. The column
    it had read before the command ran was written straight over the one the command wrote, and with
    a board allowed to set a status the status went with it.

    `_move_tracked`'s own docstring is the invariant this broke - it acts on a card having MOVED, by
    comparing against the column it last saw - and a comparison whose two halves were taken seconds
    apart cannot answer that question.
    """

    @pytest.fixture
    async def mirrored_pr(
        self,
        registered: Repository,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        pr_event,
    ) -> int:
        snapshot = pr_event("opened")
        await build_item_sync(db_sessionmaker, threads, PullRequestPolicy()).sync(snapshot)
        return snapshot.github_object_id

    async def test_a_status_set_mid_poll_is_not_reverted(
        self,
        mirrored_pr: int,
        poller_for,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        db_session: AsyncSession,
    ) -> None:
        tracked_id = await db_session.scalar(select(TrackedItem.id))
        assert tracked_id is not None
        async with db_sessionmaker() as session, session.begin():
            # Where a previous poll left it, so the first-look guard is not what saves this.
            store = TrackedItemStore(session)
            item = await store.get_by_id(tracked_id, lock=True)
            assert item is not None
            item.status = Status.BACKLOG
            await store.remember_column(tracked_id, "Backlog")

        board = FakeBoard(wraps(ObjectType.PR, mirrored_pr, column="Backlog"))
        poller = poller_for(board)

        async def a_command_lands(*args: object, **kwargs: object) -> int:
            """What `/status In review` writes while the drafts are being mirrored: the row, and -
            with board writes on - the column the card was moved to."""
            async with db_sessionmaker() as session, session.begin():
                store = TrackedItemStore(session)
                item = await store.get_by_id(tracked_id, lock=True)
                assert item is not None
                item.status = Status.IN_REVIEW
                await store.remember_column(tracked_id, "In review")
            return 0

        poller._mirror_drafts = a_command_lands

        await poller.run_once()

        db_session.expire_all()
        item = await db_session.scalar(select(TrackedItem).where(TrackedItem.id == tracked_id))
        assert item is not None
        assert item.status is Status.IN_REVIEW, "the poll undid a command that landed mid-read"
        assert item.project_column == "In review", "it wrote the column it read before the command"


class TestRelinkingABoard:
    """`/board link` lets go of the card ids, and has to let go of the columns with them.

    A column name belongs to its board exactly as a card id does. Kept across a relink it is wrong
    twice over: the poller compares the new board's listing against a column from the old one and
    reads a move where nothing moved, and the guard that stops the board overwriting a decision
    cannot fire, because it only arms when no column is remembered at all.
    """

    async def test_it_forgets_the_column_as_well_as_the_card(
        self,
        registered: Repository,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        db_session: AsyncSession,
        pr_event,
    ) -> None:
        snapshot = pr_event("opened")
        await build_item_sync(db_sessionmaker, threads, PullRequestPolicy()).sync(snapshot)
        tracked_id = await db_session.scalar(select(TrackedItem.id))
        assert tracked_id is not None
        async with db_sessionmaker() as session, session.begin():
            store = TrackedItemStore(session)
            await store.remember_cards({tracked_id: 74106766})
            await store.remember_column(tracked_id, "Approved")

        async with db_sessionmaker() as session, session.begin():
            await TrackedItemStore(session).forget_the_board(registered.id)

        db_session.expire_all()
        item = await db_session.scalar(select(TrackedItem).where(TrackedItem.id == tracked_id))
        assert item is not None
        assert item.project_item_id is None
        assert item.project_column is None, "a column from the old board survived the relink"


# --------------------------------------------------------------------------------------------------
# Issue #198: a draft card archived, restored or deleted on the board says so in its thread.
# --------------------------------------------------------------------------------------------------

BOARD_PAGE = f"https://github.com/users/{payloads.OWNER}/projects/{PROJECT}"


class Clock:
    """A monotonic clock a test moves by hand, for the spacing of cards asked about on their own."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class Hourly(Clock):
    """A clock an hour on whenever it is read, so every wait has run out each time it is asked.

    For the tests about what an answer DOES rather than when it is asked: each pass may ask, and a
    deletion's second answer arrives on the very next one.
    """

    def __call__(self) -> float:
        self.now += ARCHIVED_CARD_RECHECK_SECONDS + 1
        return self.now


@pytest.fixture
async def draft_thread(
    registered: Repository, board_channel: None, poller_for, db_session: AsyncSession
) -> int:
    """A draft card with a thread, exactly as an ordinary poll leaves it."""
    await poller_for(FakeBoard(card(item_id=CARD))).run_once()
    row = await ticket(db_session)
    assert row is not None and row.discord_thread_id is not None
    return row.discord_thread_id


async def thread_of(session: AsyncSession, card_id: int) -> int | None:
    session.expire_all()
    return await session.scalar(
        select(TrackedItem.discord_thread_id).where(
            TrackedItem.github_object_type == ObjectType.TICKET,
            TrackedItem.github_object_id == card_id,
        )
    )


# The poller's logger, by name: operators read the poller as one stream, so its lines keep this
# name wherever the code that says them lives.
POLLER = "shannon.services.projects"


def logged(caplog: pytest.LogCaptureFixture, level: int = logging.INFO) -> list[str]:
    """What the poller said at exactly `level`, under its own logger name and no other."""
    return [
        one.getMessage() for one in caplog.records if (one.name, one.levelno) == (POLLER, level)
    ]


def missing(*cards: BoardItem) -> FakeBoard:
    """A board whose listing leaves these cards out, though GitHub still has every one of them."""
    board = FakeBoard()
    board.unlisted = list(cards)
    return board


class TestArchivingACard:
    """A card archived on the board shuts its thread, says so once, and is not mirrored again
    until it comes back. The listing marks it; nothing has to be asked."""

    async def test_the_thread_is_shut(
        self, draft_thread: int, poller_for, threads: FakeThreadGateway
    ) -> None:
        await poller_for(FakeBoard(card(item_id=CARD, archived=True))).run_once()

        thread = threads.threads[draft_thread]
        assert (thread.locked, thread.archived) == (True, True)

    async def test_it_says_so_once(
        self, draft_thread: int, poller_for, threads: FakeThreadGateway
    ) -> None:
        poller = poller_for(FakeBoard(card(item_id=CARD, archived=True)))
        await poller.run_once()
        await poller.run_once()

        said = said_in(threads, draft_thread)
        assert len(said) == 1, "the same card was announced as archived twice"
        assert "### 📦 Archived" in said[0]
        assert "Restore the card on the board to reopen it here." in said[0]

    async def test_it_shuts_posts_and_shuts_again(
        self, draft_thread: int, poller_for, threads: FakeThreadGateway
    ) -> None:
        """The order every end state here keeps: shut so the line can claim it, post, and shut
        again because posting reopens an archived thread."""
        await poller_for(FakeBoard(card(item_id=CARD, archived=True))).run_once()

        assert threads.shut_calls == [(draft_thread, True), (draft_thread, True)]
        assert threads.shuts == [(draft_thread, True)]
        assert threads.unarchived == [draft_thread], "the post did not reopen what the shut shut"

    async def test_the_row_remembers_it(
        self, draft_thread: int, poller_for, db_session: AsyncSession
    ) -> None:
        """The pointer is KEPT, unlike a conversion's: this thread comes back with its card."""
        await poller_for(FakeBoard(card(item_id=CARD, archived=True))).run_once()

        row = await ticket(db_session)
        assert row is not None
        assert (row.github_state, row.discord_thread_locked, row.discord_thread_id) == (
            "archived",
            True,
            draft_thread,
        )

    async def test_an_archived_card_is_not_mirrored(
        self, draft_thread: int, poller_for, threads: FakeThreadGateway, db_session: AsyncSession
    ) -> None:
        """Edited while archived, and nothing moves. What was recorded before it went is what the
        restore compares against, so every edit made meanwhile is said when it comes back."""
        before = await ticket(db_session)
        assert before is not None
        stamp, fields = before.github_updated_at, before.shown_fields

        edited = card(item_id=CARD, title="Renamed in the archive", at="2026-08-21T10:00:00Z")
        await poller_for(FakeBoard(replace(edited, archived=True))).run_once()

        row = await ticket(db_session)
        assert row is not None
        assert (row.title, row.github_updated_at, row.shown_fields) == (
            "Write the poller",
            stamp,
            fields,
        )
        assert not any("Ticket updated" in body for _, body in threads.posts)

    async def test_a_card_archived_before_it_was_ever_mirrored_gets_no_thread(
        self,
        registered: Repository,
        board_channel: None,
        poller_for,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
    ) -> None:
        await poller_for(FakeBoard(card(item_id=CARD, archived=True))).run_once()

        assert threads.created == []
        assert await ticket(db_session) is None

    async def test_a_refused_shut_is_written_off_and_said_without_a_lock(
        self,
        draft_thread: int,
        poller_for,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A server that will not let the bot close a thread will not let it on the next pass
        either, so it is asked once - and told nothing about a lock it does not have."""
        threads.refuses_every_shut = True
        poller = poller_for(FakeBoard(card(item_id=CARD, archived=True)))

        with caplog.at_level("WARNING", logger="shannon.services.projects"):
            await poller.run_once()
            await poller.run_once()

        said = said_in(threads, draft_thread)
        assert len(said) == 1
        assert "This card was archived on the board." in said[0]
        assert "locked" not in said[0]
        row = await ticket(db_session)
        assert row is not None
        assert (row.github_state, row.discord_thread_locked) == ("archived", None)
        assert threads.shut_calls == [(draft_thread, True)], "a refusal was asked again"
        assert "could not shut thread" in caplog.text

    async def test_a_shut_discord_could_not_make_for_a_moment_is_tried_again(
        self, draft_thread: int, poller_for, threads: FakeThreadGateway, db_session: AsyncSession
    ) -> None:
        """Discord first and the row second, because here the row is the retry: written first,
        it would say archived over a thread nobody shut, and nothing would look again."""
        threads.fail_next_shut = True
        poller = poller_for(FakeBoard(card(item_id=CARD, archived=True)))

        await poller.run_once()

        row = await ticket(db_session)
        assert row is not None
        assert row.github_state == "open", "a shut that never happened was written down"
        assert said_in(threads, draft_thread) == []

        await poller.run_once()

        thread = threads.threads[draft_thread]
        assert (thread.locked, thread.archived) == (True, True)
        assert len(said_in(threads, draft_thread)) == 1

    async def test_a_refused_line_costs_the_line_and_keeps_the_shut(
        self, draft_thread: int, poller_for, threads: FakeThreadGateway, db_session: AsyncSession
    ) -> None:
        threads.post_error = DiscordGatewayError("Missing Access")

        await poller_for(FakeBoard(card(item_id=CARD, archived=True))).run_once()

        thread = threads.threads[draft_thread]
        assert (thread.locked, thread.archived) == (True, True)
        row = await ticket(db_session)
        assert row is not None
        assert row.github_state == "archived"

    async def test_a_thread_somebody_deleted_is_let_go_of(
        self, draft_thread: int, poller_for, threads: FakeThreadGateway, db_session: AsyncSession
    ) -> None:
        """Nothing to shut or tell. Kept, the pointer would leave the card with no thread when it
        comes back; let go, it comes back to a new one."""
        threads.threads.pop(draft_thread)

        await poller_for(FakeBoard(card(item_id=CARD, archived=True))).run_once()

        row = await ticket(db_session)
        assert row is not None
        assert (row.github_state, row.discord_thread_id) == ("archived", None)

    async def test_two_cards_archived_together_are_both_shut(
        self,
        registered: Repository,
        board_channel: None,
        poller_for,
        threads: FakeThreadGateway,
    ) -> None:
        second = card(item_id=CARD + 1, title="Second")
        await poller_for(FakeBoard(card(item_id=CARD), second)).run_once()

        await poller_for(
            FakeBoard(card(item_id=CARD, archived=True), replace(second, archived=True))
        ).run_once()

        assert len(threads.threads) == 2
        assert all((one.locked, one.archived) == (True, True) for one in threads.threads.values())

    async def test_archiving_is_not_counted_as_mirroring(
        self, draft_thread: int, poller_for
    ) -> None:
        assert await poller_for(FakeBoard(card(item_id=CARD, archived=True))).run_once() == 0


class TestArchivingACardTheReadLeavesOut:
    """Where GitHub's listing leaves the archive out, an archived card is simply missing - and a
    missing card proves nothing, so it is asked about on its own before anything is believed."""

    async def test_a_card_gone_from_the_read_is_asked_about_on_its_own(
        self, draft_thread: int, poller_for, threads: FakeThreadGateway
    ) -> None:
        board = missing(card(item_id=CARD, archived=True))

        await poller_for(board).run_once()

        assert board.card_reads == [(payloads.OWNER, PROJECT, CARD)]
        thread = threads.threads[draft_thread]
        assert (thread.locked, thread.archived) == (True, True)
        assert "### 📦 Archived" in said_in(threads, draft_thread)[0]

    async def test_an_archived_card_is_asked_about_again_only_after_an_hour(
        self, draft_thread: int, poller_for
    ) -> None:
        """Asked at all only so a card deleted out of the archive is noticed. Its thread is already
        shut, so an hour's wait costs nothing anybody can see, and every ten seconds would."""
        clock = Clock()
        board = missing(card(item_id=CARD, archived=True))
        poller = poller_for(board, clock=clock)
        await poller.run_once()

        clock.advance(ARCHIVED_CARD_RECHECK_SECONDS - 1)
        await poller.run_once()
        assert len(board.card_reads) == 1, "an archived card was asked about inside the hour"

        clock.advance(1)
        await poller.run_once()
        assert len(board.card_reads) == 2

    async def test_one_card_is_asked_about_at_a_time(
        self, registered: Repository, board_channel: None, poller_for
    ) -> None:
        """Each question is a request against the linker's budget, where an unchanged listing
        costs none - so they are spaced per board, however many cards went missing."""
        await poller_for(FakeBoard(card(item_id=CARD), card(item_id=CARD + 1))).run_once()
        clock = Clock()
        board = missing(card(item_id=CARD, archived=True), card(item_id=CARD + 1, archived=True))
        poller = poller_for(board, clock=clock)

        await poller.run_once()
        clock.advance(CARD_READ_SPACING_SECONDS - 1)
        await poller.run_once()
        assert len(board.card_reads) == 1, "a second card was asked about inside the spacing"

        clock.advance(1)
        await poller.run_once()
        assert [read[2] for read in board.card_reads] == [CARD, CARD + 1]

    async def test_a_shut_discord_could_not_make_is_asked_about_again_at_once(
        self, draft_thread: int, poller_for, threads: FakeThreadGateway
    ) -> None:
        """GitHub has already said what became of the card and only Discord is behind, so it is
        due at the board's very next question rather than after its ten-minute wait."""
        clock = Clock()
        board = missing(card(item_id=CARD, archived=True))
        threads.fail_next_shut = True
        poller = poller_for(board, clock=clock)
        await poller.run_once()
        clock.advance(CARD_READ_SPACING_SECONDS)

        await poller.run_once()

        assert len(board.card_reads) == 2
        thread = threads.threads[draft_thread]
        assert (thread.locked, thread.archived) == (True, True)

    async def test_a_card_still_open_is_asked_about_before_an_archived_one(
        self, registered: Repository, board_channel: None, poller_for
    ) -> None:
        """One of those missing is the news. An archived one is only being watched for deletion."""
        second = card(item_id=CARD + 1, title="Second")
        await poller_for(FakeBoard(card(item_id=CARD), second)).run_once()
        await poller_for(FakeBoard(card(item_id=CARD, archived=True), second)).run_once()
        board = missing(card(item_id=CARD, archived=True), second)

        await poller_for(board).run_once()

        assert [read[2] for read in board.card_reads] == [CARD + 1]


class TestRestoringACard:
    """A card brought back from the archive opens its thread again, says so, and the ordinary line
    saying what changed follows - for everything edited while it was away."""

    @pytest.fixture
    async def archived_thread(self, draft_thread: int, poller_for) -> int:
        await poller_for(FakeBoard(card(item_id=CARD, archived=True))).run_once()
        return draft_thread

    async def test_the_thread_opens_again(
        self, archived_thread: int, poller_for, threads: FakeThreadGateway
    ) -> None:
        await poller_for(FakeBoard(card(item_id=CARD))).run_once()

        thread = threads.threads[archived_thread]
        assert (thread.locked, thread.archived) == (False, False)

    async def test_it_says_so_once(
        self, archived_thread: int, poller_for, threads: FakeThreadGateway
    ) -> None:
        poller = poller_for(FakeBoard(card(item_id=CARD)))
        await poller.run_once()
        await poller.run_once()

        restored = [body for body in said_in(threads, archived_thread) if "Restored" in body]
        assert len(restored) == 1
        assert "This thread is open again." in restored[0]

    async def test_the_row_remembers_it(
        self, archived_thread: int, poller_for, db_session: AsyncSession
    ) -> None:
        await poller_for(FakeBoard(card(item_id=CARD))).run_once()

        row = await ticket(db_session)
        assert row is not None
        assert (row.github_state, row.discord_thread_locked, row.discord_thread_id) == (
            "open",
            False,
            archived_thread,
        )

    async def test_what_changed_while_it_was_away_follows(
        self,
        registered: Repository,
        board_channel: None,
        poller_for,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        db_sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        """Restored first, then what moved - against the fields recorded before it was archived,
        which an archived card is never synced over. In a thread that asked for that line, which
        is a card's labels, issue #163."""
        await poller_for(FakeBoard(filled())).run_once()
        row = await ticket(db_session)
        assert row is not None and row.discord_thread_id is not None
        thread_id = row.discord_thread_id
        await track(db_sessionmaker, thread_id=thread_id, on=(TrackedEvent.LABELS,))
        edited = replace(filled(), priority_name="LOW", updated_at=LATER)

        await poller_for(FakeBoard(replace(edited, archived=True))).run_once()
        await poller_for(FakeBoard(edited)).run_once()

        said = said_in(threads, thread_id)
        assert [heading.split("\n")[0] for heading in said[:2]] == [
            "### 📦 Archived",
            "### 📤 Restored",
        ]
        assert "Ticket updated" in said[2]
        assert "Priority: HIGH → LOW" in said[2]

    async def test_a_card_restored_untouched_says_only_that(
        self, archived_thread: int, poller_for, threads: FakeThreadGateway
    ) -> None:
        await poller_for(FakeBoard(card(item_id=CARD))).run_once()

        said = said_in(threads, archived_thread)
        assert len(said) == 2
        assert "Restored" in said[1]
        assert not any("Ticket updated" in body for body in said)

    async def test_restoring_does_not_wait_for_the_timestamp(
        self, archived_thread: int, poller_for, threads: FakeThreadGateway
    ) -> None:
        """Whether GitHub stamps a card it unarchives is not something this may assume. The card
        here comes back with exactly the timestamp it was archived with."""
        await poller_for(FakeBoard(card(item_id=CARD))).run_once()

        assert threads.threads[archived_thread].locked is False

    async def test_a_reopen_discord_could_not_make_for_a_moment_holds_the_mirror_back(
        self,
        archived_thread: int,
        poller_for,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
    ) -> None:
        """Synced anyway, the sync would write `open` over `archived`, and the reopen would never
        be tried again over a card that is plainly back."""
        threads.fail_next_shut = True
        renamed = card(item_id=CARD, title="Renamed while away", at="2026-08-21T10:00:00Z")
        poller = poller_for(FakeBoard(renamed))

        await poller.run_once()

        row = await ticket(db_session)
        assert row is not None
        assert (row.github_state, row.title) == ("archived", "Write the poller")

        await poller.run_once()

        row = await ticket(db_session)
        assert row is not None
        assert (row.github_state, row.title) == ("open", "Renamed while away")
        assert threads.threads[archived_thread].locked is False

    async def test_a_refused_reopen_is_written_off_and_promises_nothing(
        self,
        archived_thread: int,
        poller_for,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        threads.lacks_manage_threads = True

        with caplog.at_level("WARNING", logger="shannon.services.projects"):
            await poller_for(FakeBoard(card(item_id=CARD))).run_once()

        row = await ticket(db_session)
        assert row is not None
        assert row.github_state == "open"
        assert threads.threads[archived_thread].locked is True
        assert "needs Manage Threads" in caplog.text
        # And no line either: only Manage Threads may unarchive a locked thread, so the post is
        # refused too, and the warning is the only place this is said.
        assert not any("Restored" in body for body in said_in(threads, archived_thread))

    async def test_a_reopen_refused_where_the_line_is_not_says_nothing_of_the_thread(
        self, archived_thread: int, poller_for, threads: FakeThreadGateway
    ) -> None:
        """Discord refusing the reopen and not the line: the card is back, and the thread is not
        said to be open again, because it is not."""
        threads.refuses_every_shut = True

        await poller_for(FakeBoard(card(item_id=CARD))).run_once()

        restored = [body for body in said_in(threads, archived_thread) if "Restored" in body]
        assert len(restored) == 1
        assert "open again" not in restored[0]

    async def test_a_thread_somebody_deleted_is_rebuilt_on_the_same_pass(
        self, archived_thread: int, poller_for, threads: FakeThreadGateway, db_session: AsyncSession
    ) -> None:
        threads.threads.pop(archived_thread)

        await poller_for(FakeBoard(card(item_id=CARD))).run_once()

        row = await ticket(db_session)
        assert row is not None
        assert row.github_state == "open"
        assert row.discord_thread_id not in (None, archived_thread)

    async def test_a_card_the_read_missed_is_restored_from_its_own_answer(
        self, archived_thread: int, poller_for, threads: FakeThreadGateway, db_session: AsyncSession
    ) -> None:
        """Back on the board, says GitHub, though this read did not show it. That is back."""
        await poller_for(missing(card(item_id=CARD))).run_once()

        row = await ticket(db_session)
        assert row is not None
        assert row.github_state == "open"
        assert threads.threads[archived_thread].locked is False


class TestDeletingACard:
    """A card deleted from the board ends its thread the way a converted one's is ended - once
    GitHub has said twice, on two passes, that it has no such card. One answer could be a board
    whose access changed between the read and the question, and letting a thread go is for good."""

    async def test_one_missing_answer_is_not_enough(
        self, draft_thread: int, poller_for, threads: FakeThreadGateway, db_session: AsyncSession
    ) -> None:
        board = FakeBoard()

        await poller_for(board, clock=Hourly()).run_once()

        assert board.card_reads == [(payloads.OWNER, PROJECT, CARD)]
        row = await ticket(db_session)
        assert row is not None
        assert (row.github_state, row.discord_thread_id) == ("open", draft_thread)
        assert said_in(threads, draft_thread) == []

    async def test_the_second_one_lets_the_thread_go(
        self, draft_thread: int, poller_for, db_session: AsyncSession
    ) -> None:
        poller = poller_for(FakeBoard(), clock=Hourly())
        await poller.run_once()
        await poller.run_once()

        row = await ticket(db_session)
        assert row is not None, "the row was deleted rather than emptied"
        assert (row.github_state, row.discord_thread_id) == ("deleted", None)

    async def test_it_is_said_once(
        self, draft_thread: int, poller_for, threads: FakeThreadGateway
    ) -> None:
        poller = poller_for(FakeBoard(), clock=Hourly())
        for _ in range(4):
            await poller.run_once()

        said = said_in(threads, draft_thread)
        assert len(said) == 1
        assert "### 🗑️ Deleted" in said[0]
        assert "This thread is locked and archived." in said[0]

    async def test_it_shuts_posts_and_shuts_again(
        self, draft_thread: int, poller_for, threads: FakeThreadGateway
    ) -> None:
        poller = poller_for(FakeBoard(), clock=Hourly())
        await poller.run_once()
        await poller.run_once()

        assert threads.shut_calls == [(draft_thread, True), (draft_thread, True)]
        assert threads.shuts == [(draft_thread, True)]
        thread = threads.threads[draft_thread]
        assert (thread.locked, thread.archived) == (True, True)

    async def test_a_refused_shut_still_lets_go_and_says_nothing_about_locks(
        self,
        draft_thread: int,
        poller_for,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        threads.refuses_every_shut = True
        poller = poller_for(FakeBoard(), clock=Hourly())
        with caplog.at_level("WARNING", logger="shannon.services.projects"):
            await poller.run_once()
            await poller.run_once()

        row = await ticket(db_session)
        assert row is not None
        assert row.discord_thread_id is None
        said = said_in(threads, draft_thread)
        assert len(said) == 1
        assert "locked" not in said[0]
        assert (
            f"could not shut thread {draft_thread} before saying its card {CARD} was deleted"
            in caplog.text
        )

    async def test_a_refused_line_costs_the_line_not_the_hand_off(
        self, draft_thread: int, poller_for, threads: FakeThreadGateway, db_session: AsyncSession
    ) -> None:
        threads.post_error = DiscordGatewayError("Missing Access")
        poller = poller_for(FakeBoard(), clock=Hourly())
        await poller.run_once()
        await poller.run_once()

        row = await ticket(db_session)
        assert row is not None
        assert (row.github_state, row.discord_thread_id) == ("deleted", None)
        thread = threads.threads[draft_thread]
        assert (thread.locked, thread.archived) == (True, True)

    async def test_a_card_back_on_the_read_clears_the_suspicion(
        self, draft_thread: int, poller_for, db_session: AsyncSession
    ) -> None:
        """A 404, then the card listed after all: the next 404 is a first answer again."""
        board = FakeBoard()
        poller = poller_for(board, clock=Hourly())
        await poller.run_once()
        board.items = [card(item_id=CARD)]
        await poller.run_once()
        board.items = []

        await poller.run_once()

        row = await ticket(db_session)
        assert row is not None
        assert (row.github_state, row.discord_thread_id) == ("open", draft_thread)

    async def test_an_archived_card_deleted_from_the_archive_says_so(
        self, draft_thread: int, poller_for, threads: FakeThreadGateway, db_session: AsyncSession
    ) -> None:
        board = FakeBoard(card(item_id=CARD, archived=True))
        poller = poller_for(board, clock=Hourly())
        await poller.run_once()
        board.items = []

        await poller.run_once()
        await poller.run_once()

        said = said_in(threads, draft_thread)
        assert "### 📦 Archived" in said[0]
        assert "### 🗑️ Deleted" in said[-1]
        row = await ticket(db_session)
        assert row is not None
        assert (row.github_state, row.discord_thread_id) == ("deleted", None)

    async def test_the_second_answer_is_asked_for_as_soon_as_the_board_may_ask(
        self, draft_thread: int, poller_for, db_session: AsyncSession
    ) -> None:
        """No ten-minute wait for it: the spacing per board is pace enough, and a deletion left
        half believed is a thread left open over a card that has gone."""
        clock = Clock()
        poller = poller_for(FakeBoard(), clock=clock)
        await poller.run_once()
        clock.advance(CARD_READ_SPACING_SECONDS)

        await poller.run_once()

        row = await ticket(db_session)
        assert row is not None
        assert (row.github_state, row.discord_thread_id) == ("deleted", None)

    async def test_a_deletion_half_believed_is_confirmed_before_anything_else(
        self,
        registered: Repository,
        board_channel: None,
        poller_for,
        db_session: AsyncSession,
    ) -> None:
        """Second answers first, so a deletion is never queued behind cards that are merely out
        of the read's reach."""
        await poller_for(FakeBoard(card(item_id=CARD), card(item_id=CARD + 1))).run_once()
        board = missing(card(item_id=CARD + 1))
        poller = poller_for(board, clock=Hourly())

        await poller.run_once()
        await poller.run_once()

        assert [read[2] for read in board.card_reads] == [CARD, CARD]
        assert await thread_of(db_session, CARD) is None

    async def test_a_surprise_while_saying_so_still_lets_the_thread_go(
        self,
        draft_thread: int,
        poller_for,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Let go of first and said second, as a conversion is: nothing that goes wrong in Discord
        can leave a deleted card's thread waiting to be told again."""

        async def surprising(*, thread_id: int, shut: bool) -> None:
            raise RuntimeError("a surprise")

        poller = poller_for(FakeBoard(), clock=Hourly())
        await poller.run_once()
        monkeypatch.setattr(threads, "set_shut", surprising)

        with caplog.at_level("ERROR", logger="shannon.services.projects"):
            await poller.run_once()

        row = await ticket(db_session)
        assert row is not None
        assert (row.github_state, row.discord_thread_id) == ("deleted", None)
        assert f"could not follow card {CARD}" in caplog.text

    async def test_a_thread_let_go_of_while_github_was_asked_is_not_told(
        self,
        draft_thread: int,
        poller_for,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The thread is let go of elsewhere between the pass reading its tickets and GitHub's
        second answer. The pass's copy still points at it, so only the guard on the pointer knows
        the thread is no longer this card's to shut or tell."""
        board = LetGoWhileAsked(db_sessionmaker)
        poller = poller_for(board, clock=Hourly())
        await poller.run_once()
        board.armed = True

        with caplog.at_level("INFO", logger=POLLER):
            await poller.run_once()

        assert said_in(threads, draft_thread) == []
        assert threads.shut_calls == []
        assert not any("was let go of" in line for line in logged(caplog))


class LetGoWhileAsked(FakeBoard):
    """A board whose card is let go of elsewhere while GitHub is asked about it, once armed."""

    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        super().__init__()
        self._sessionmaker = sessionmaker
        self.armed = False

    async def read_card(self, owner: str, project_number: int, card_id: int) -> BoardItem | None:
        if self.armed:
            await let_go_elsewhere(self._sessionmaker, card_id)
        return await super().read_card(owner, project_number, card_id)


class TestAThreadThatTurnedStateOff:
    """Issue #163. A card archived, restored, deleted or converted is the board's answer to
    closed, reopened and merged, and a thread can turn those lines off the same way. Only the line
    goes: the thread is shut or opened again exactly as it would have been, and the second shut
    goes with the line, because all it ever put back was what posting the line undid."""

    @pytest.fixture
    async def quiet_thread(
        self, draft_thread: int, db_sessionmaker: async_sessionmaker[AsyncSession]
    ) -> int:
        await track(db_sessionmaker, thread_id=draft_thread, off=(TrackedEvent.STATE,))
        return draft_thread

    async def test_an_archived_card_is_shut_once_and_says_nothing(
        self, quiet_thread: int, poller_for, threads: FakeThreadGateway, caplog
    ) -> None:
        with caplog.at_level("INFO", logger=POLLER):
            await poller_for(FakeBoard(card(item_id=CARD, archived=True))).run_once()

        assert said_in(threads, quiet_thread) == []
        assert (
            f"thread {quiet_thread} has state off, so this did not tell thread {quiet_thread} "
            "its card was archived"
        ) in logged(caplog)
        thread = threads.threads[quiet_thread]
        assert (thread.locked, thread.archived) == (True, True)
        assert threads.shut_calls == [(quiet_thread, True)]

    async def test_a_restored_card_is_opened_again_and_says_nothing(
        self, quiet_thread: int, poller_for, threads: FakeThreadGateway, caplog
    ) -> None:
        await poller_for(FakeBoard(card(item_id=CARD, archived=True))).run_once()

        with caplog.at_level("INFO", logger=POLLER):
            await poller_for(FakeBoard(card(item_id=CARD))).run_once()

        assert said_in(threads, quiet_thread) == []
        assert (
            f"thread {quiet_thread} has state off, so this did not tell thread {quiet_thread} "
            "its card is back on the board"
        ) in logged(caplog)
        thread = threads.threads[quiet_thread]
        assert (thread.locked, thread.archived) == (False, False)

    async def test_a_deleted_card_is_let_go_of_and_says_nothing(
        self,
        quiet_thread: int,
        poller_for,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        caplog,
    ) -> None:
        poller = poller_for(FakeBoard(), clock=Hourly())
        with caplog.at_level("INFO", logger=POLLER):
            await poller.run_once()
            await poller.run_once()

        assert said_in(threads, quiet_thread) == []
        assert (
            f"thread {quiet_thread} has state off, so this did not tell thread {quiet_thread} "
            "its card was deleted"
        ) in logged(caplog)
        row = await ticket(db_session)
        assert row is not None
        assert (row.github_state, row.discord_thread_id) == ("deleted", None)
        thread = threads.threads[quiet_thread]
        assert (thread.locked, thread.archived) == (True, True)

    async def test_a_converted_card_is_handed_over_and_says_nothing(
        self,
        quiet_thread: int,
        poller_for,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        caplog,
    ) -> None:
        converted = wraps(ObjectType.ISSUE, ISSUE_BEHIND_IT, item_id=CARD)
        with caplog.at_level("INFO", logger=POLLER):
            await poller_for(FakeBoard(converted)).run_once()

        assert said_in(threads, quiet_thread) == []
        assert (
            f"thread {quiet_thread} has state off, so this did not hand thread {quiet_thread} "
            f"over to {converted.html_url}"
        ) in logged(caplog)
        row = await ticket(db_session)
        assert row is not None and row.discord_thread_id is None
        thread = threads.threads[quiet_thread]
        assert (thread.locked, thread.archived) == (True, True)


class TestACardTheReadMissed:
    """A read can leave a card out without saying so - a board past its page cap, a page GitHub
    garbled, a card dragged in the middle of the read. GitHub still has it, so nothing happens."""

    async def test_a_card_github_still_has_keeps_its_thread(
        self, draft_thread: int, poller_for, threads: FakeThreadGateway, db_session: AsyncSession
    ) -> None:
        poller = poller_for(missing(card(item_id=CARD)), clock=Hourly())
        await poller.run_once()
        await poller.run_once()

        row = await ticket(db_session)
        assert row is not None
        assert (row.github_state, row.discord_thread_id) == ("open", draft_thread)
        assert said_in(threads, draft_thread) == []
        assert threads.shut_calls == []

    async def test_it_is_not_asked_about_again_for_ten_minutes(
        self, draft_thread: int, poller_for
    ) -> None:
        """Its absence is the board's shape, not news about the card."""
        clock = Clock()
        board = missing(card(item_id=CARD))
        poller = poller_for(board, clock=clock)
        await poller.run_once()

        clock.advance(MISSED_CARD_RECHECK_SECONDS - 1)
        await poller.run_once()
        assert len(board.card_reads) == 1

        clock.advance(1)
        await poller.run_once()
        assert len(board.card_reads) == 2

    async def test_a_github_that_will_not_say_does_nothing(
        self,
        draft_thread: int,
        poller_for,
        db_session: AsyncSession,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        board = FakeBoard()
        board.card_error = GitHubUnavailableError("Server Error")

        with caplog.at_level("WARNING", logger="shannon.services.projects"):
            await poller_for(board, clock=Hourly()).run_once()

        row = await ticket(db_session)
        assert row is not None
        assert (row.github_state, row.discord_thread_id) == ("open", draft_thread)
        assert "could not ask GitHub about card" in caplog.text

    async def test_a_question_github_could_not_answer_waits_its_turn_again(
        self, draft_thread: int, poller_for
    ) -> None:
        """Counted as asked before the answer, so a GitHub that is down is not asked on every
        pass the spacing allows."""
        clock = Clock()
        board = FakeBoard()
        board.card_error = GitHubUnavailableError("Server Error")
        poller = poller_for(board, clock=clock)
        await poller.run_once()

        clock.advance(CARD_READ_SPACING_SECONDS)
        await poller.run_once()
        assert len(board.card_reads) == 1, "a failed question was asked again before its wait"

        clock.advance(MISSED_CARD_RECHECK_SECONDS - CARD_READ_SPACING_SECONDS)
        await poller.run_once()
        assert len(board.card_reads) == 2

    async def test_a_refusal_is_not_a_deletion(
        self, draft_thread: int, poller_for, db_session: AsyncSession
    ) -> None:
        board = FakeBoard()
        board.card_error = GitHubAuthError("Bad credentials")
        poller = poller_for(board, clock=Hourly())
        for _ in range(3):
            await poller.run_once()

        row = await ticket(db_session)
        assert row is not None
        assert (row.github_state, row.discord_thread_id) == ("open", draft_thread)

    async def test_a_rate_limit_holds_the_board_and_the_pass_goes_on(
        self, draft_thread: int, poller_for, threads: FakeThreadGateway, db_session: AsyncSession
    ) -> None:
        """The question spends the linker's budget, as the listing does, so its limit holds this
        board alone. The listing already came back, and the rest of the pass is Discord and the
        installation, so it still runs: a new card on the board is mirrored all the same."""
        board = FakeBoard(card(item_id=CARD + 1, title="A card added meanwhile"))
        board.card_error = GitHubRateLimitError("API rate limit exceeded", retry_after=60)
        clock = Clock()
        poller = poller_for(board, clock=clock)

        assert await poller.run_once() == 1, "the rest of the pass did not run"
        assert await thread_of(db_session, CARD + 1) is not None

        clock.advance(59)
        await poller.run_once()
        assert len(board.reads) == 1, "the board was read inside the window GitHub named"

        clock.advance(1)
        await poller.run_once()
        assert len(board.reads) == 2, "the board was held past its window"

    async def test_a_rate_limit_does_not_cut_a_big_boards_slow_wait_short(
        self, draft_thread: int, poller_for
    ) -> None:
        board = FakeBoard(cheap=False)
        board.card_error = GitHubRateLimitError("API rate limit exceeded", retry_after=1)
        clock = Clock()
        poller = poller_for(board, clock=clock)

        await poller.run_once()
        clock.advance(UNVALIDATED_POLL_SECONDS - 1)
        await poller.run_once()

        assert len(board.reads) == 1, "a short limit put a big board back on the fast clock"

    async def test_a_card_that_became_an_issue_is_left_to_the_hand_over(
        self, draft_thread: int, poller_for, threads: FakeThreadGateway, db_session: AsyncSession
    ) -> None:
        board = missing(wraps(ObjectType.ISSUE, ISSUE_BEHIND_IT, item_id=CARD))

        await poller_for(board, clock=Hourly()).run_once()

        row = await ticket(db_session)
        assert row is not None
        assert (row.github_state, row.discord_thread_id) == ("open", draft_thread)
        assert said_in(threads, draft_thread) == []


class TestOnlyThisBoardsCardsAreAskedAbout:
    """A relink leaves the old board's ticket rows behind. Asked about on the new board, each of
    their cards would answer that GitHub has no such card - and be shut as deleted."""

    async def test_a_card_from_the_board_this_server_used_to_mirror_is_not_asked_about(
        self,
        draft_thread: int,
        poller_for,
        registered: Repository,
        db_session: AsyncSession,
    ) -> None:
        await link_board(db_session, registered, project_owner="acme")
        board = FakeBoard()
        poller = poller_for(board, clock=Hourly())
        for _ in range(3):
            await poller.run_once()

        assert board.card_reads == []
        assert await thread_of(db_session, CARD) == draft_thread

    async def test_a_different_number_is_a_different_board(
        self,
        draft_thread: int,
        poller_for,
        registered: Repository,
        db_session: AsyncSession,
    ) -> None:
        await link_board(db_session, registered, project_number=PROJECT + 1)
        board = FakeBoard()

        await poller_for(board, clock=Hourly()).run_once()

        assert board.card_reads == []

    async def test_the_owner_is_matched_however_it_was_written(
        self,
        draft_thread: int,
        poller_for,
        registered: Repository,
        db_session: AsyncSession,
    ) -> None:
        await link_board(db_session, registered, project_owner=payloads.OWNER.lower())
        board = FakeBoard()

        await poller_for(board, clock=Hourly()).run_once()

        assert [read[2] for read in board.card_reads] == [CARD]

    async def test_a_card_on_the_read_needs_no_proof_of_board(
        self,
        draft_thread: int,
        poller_for,
        registered: Repository,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
    ) -> None:
        """A card id is GitHub's and unique across every board, so a listed card is this board's
        whatever its row says the board was."""
        await link_board(db_session, registered, project_owner="acme")

        await poller_for(FakeBoard(card(item_id=CARD, archived=True))).run_once()

        assert threads.threads[draft_thread].locked is True

    async def test_a_missing_card_is_asked_about_under_its_boards_owner(
        self,
        registered: Repository,
        board_channel: None,
        poller_for,
        db_session: AsyncSession,
    ) -> None:
        """The board's owner, which is not always the repository's: a board named by its owner is
        read under that owner, and so is any card of it asked about on its own."""
        await link_board(db_session, registered, project_owner="acme")
        on_acme = f"https://github.com/orgs/acme/projects/{PROJECT}"
        await poller_for(FakeBoard(replace(card(item_id=CARD), html_url=on_acme))).run_once()
        board = FakeBoard()

        await poller_for(board).run_once()

        assert board.card_reads == [("acme", PROJECT, CARD)]


class BoardsApart(FakeBoard):
    """Each board lists only its own cards. `FakeBoard` lists the same ones on every board."""

    def __init__(self, boards: dict[tuple[str, int], list[BoardItem]]) -> None:
        super().__init__()
        self.boards = boards

    async def list_board_items(self, owner: str, project_number: int) -> Sequence[BoardItem]:
        self.reads.append((owner, project_number))
        return list(self.boards.get((owner, project_number), []))


class TestEachBoardSpacesItsOwnQuestions:
    """The spacing is against the linker's budget, and each board is read under whoever linked it,
    so one board's question never makes another board wait."""

    async def test_two_boards_are_both_asked_in_one_pass(
        self,
        registered: Repository,
        board_channel: None,
        poller_for,
        db_session: AsyncSession,
    ) -> None:
        other = await register_repository(
            db_session, guild_id=2, channel_id=500, github_repo_id=999, repo_name="other/repo"
        )
        await map_channel(db_session, other, ObjectType.TICKET, channel_id=TICKET_CHANNEL + 1)
        await link_board(db_session, other, project_number=PROJECT + 1)
        on_other = f"https://github.com/users/other/projects/{PROJECT + 1}"
        other_card = replace(card(item_id=CARD + 1), html_url=on_other)
        await poller_for(
            BoardsApart(
                {
                    (payloads.OWNER, PROJECT): [card(item_id=CARD)],
                    ("other", PROJECT + 1): [other_card],
                }
            )
        ).run_once()
        assert await thread_of(db_session, CARD) is not None
        assert await thread_of(db_session, CARD + 1) is not None
        board = FakeBoard()

        await poller_for(board, clock=Clock()).run_once()

        assert sorted(board.card_reads) == [
            (payloads.OWNER, PROJECT, CARD),
            ("other", PROJECT + 1, CARD + 1),
        ]


class TestABotOutOfItsServer:
    """Discord refuses a bot that has been removed exactly as it refuses a missing permission, and
    that refusal is written off - so while the bot is out, nothing is tried, and nothing is
    written off that would never be tried again once it is back."""

    async def test_an_archived_card_waits_for_the_bot_to_come_back(
        self, draft_thread: int, poller_for, threads: FakeThreadGateway, db_session: AsyncSession
    ) -> None:
        threads.removed_from = {1}
        poller = poller_for(FakeBoard(card(item_id=CARD, archived=True)))

        await poller.run_once()

        assert threads.shut_calls == []
        row = await ticket(db_session)
        assert row is not None
        assert row.github_state == "open"

        threads.removed_from = set()
        await poller.run_once()

        thread = threads.threads[draft_thread]
        assert (thread.locked, thread.archived) == (True, True)

    async def test_a_card_coming_back_is_held_out_of_its_sync_until_it_can_be_reopened(
        self, draft_thread: int, poller_for, threads: FakeThreadGateway, db_session: AsyncSession
    ) -> None:
        """Synced while the bot is out, the row would say `open` and the reopen would never come."""
        await poller_for(FakeBoard(card(item_id=CARD, archived=True))).run_once()
        threads.removed_from = {1}
        back = card(item_id=CARD, title="Renamed while away", at="2026-08-21T10:00:00Z")
        poller = poller_for(FakeBoard(back))

        await poller.run_once()

        row = await ticket(db_session)
        assert row is not None
        assert (row.github_state, row.title) == ("archived", "Write the poller")

        threads.removed_from = set()
        await poller.run_once()

        row = await ticket(db_session)
        assert row is not None
        assert (row.github_state, row.title) == ("open", "Renamed while away")
        assert threads.threads[draft_thread].locked is False

    async def test_a_gateway_that_cannot_say_counts_as_out(
        self,
        draft_thread: int,
        poller_for,
        threads: FakeThreadGateway,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Not connected yet, during a start or a reconnect: waiting suits that too."""

        async def not_connected(guild_id: int) -> bool:
            raise DiscordGatewayError("not connected")

        monkeypatch.setattr(threads, "is_in", not_connected)

        await poller_for(FakeBoard(card(item_id=CARD, archived=True))).run_once()

        assert threads.shut_calls == []

    async def test_a_missing_card_is_not_asked_about_or_let_go(
        self, draft_thread: int, poller_for, threads: FakeThreadGateway, db_session: AsyncSession
    ) -> None:
        """Two answers of "no such card" would let its thread go, and the shut that goes with it
        is one Discord would refuse and the poller would write off."""
        threads.removed_from = {1}
        board = FakeBoard()
        poller = poller_for(board, clock=Hourly())
        for _ in range(3):
            await poller.run_once()

        assert board.card_reads == []
        assert threads.shut_calls == []
        assert said_in(threads, draft_thread) == []
        row = await ticket(db_session)
        assert row is not None
        assert (row.github_state, row.discord_thread_id) == ("open", draft_thread)

        threads.removed_from = set()
        await poller.run_once()

        assert board.card_reads == [(payloads.OWNER, PROJECT, CARD)]


class TestKeepingACardsBoardPage:
    """The page is what tells a missing card to be this board's, and it names the board's owner -
    so a listed card keeps it current, and an account renamed since does not hide its cards."""

    async def test_a_renamed_owners_page_is_taken_from_the_read(
        self,
        draft_thread: int,
        poller_for,
        registered: Repository,
        db_session: AsyncSession,
    ) -> None:
        renamed = f"https://github.com/users/Canon-Renamed/projects/{PROJECT}"
        await link_board(db_session, registered, project_owner="Canon-Renamed")

        await poller_for(FakeBoard(replace(card(item_id=CARD), html_url=renamed))).run_once()

        row = await ticket(db_session)
        assert row is not None
        assert row.github_url == renamed

    async def test_a_page_that_is_not_this_boards_is_not_taken(
        self, draft_thread: int, poller_for, db_session: AsyncSession
    ) -> None:
        fallback = f"https://github.com/users/unknown/projects/{PROJECT}"

        await poller_for(FakeBoard(replace(card(item_id=CARD), html_url=fallback))).run_once()

        row = await ticket(db_session)
        assert row is not None
        assert row.github_url == BOARD_PAGE


class TestAnUnreadableBoardSettlesNothing:
    async def test_nothing_is_asked_and_nothing_is_shut(
        self, draft_thread: int, poller_for, threads: FakeThreadGateway
    ) -> None:
        board = FakeBoard()
        board.error = GitHubAuthError("nobody's authorisation stands behind board 12")

        await poller_for(board, clock=Hourly()).run_once()

        assert board.card_reads == []
        assert threads.shut_calls == []


class TestAConvertedCardThatWasArchived:
    async def test_the_hand_over_runs_and_nothing_is_said_about_archiving(
        self, draft_thread: int, poller_for, threads: FakeThreadGateway, db_session: AsyncSession
    ) -> None:
        """A conversion is a conversion wherever the card sits."""
        converted = wraps(ObjectType.ISSUE, ISSUE_BEHIND_IT, item_id=CARD)

        await poller_for(FakeBoard(replace(converted, archived=True))).run_once()

        said = said_in(threads, draft_thread)
        assert len(said) == 1
        assert "### 🟣 Converted" in said[0]
        row = await ticket(db_session)
        assert row is not None
        assert row.discord_thread_id is None

    async def test_an_archived_card_wrapping_a_pull_request_is_neither_paired_nor_moved(
        self,
        registered: Repository,
        threads: FakeThreadGateway,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        pr_event,
        poller_for,
        db_session: AsyncSession,
    ) -> None:
        """Archiving is how work is put away, so the board's column for it is no instruction."""
        pull = pr_event("opened")
        await build_item_sync(db_sessionmaker, threads, PullRequestPolicy()).sync(pull)
        archived = replace(wraps(ObjectType.PR, pull.github_object_id, item_id=701), archived=True)

        await poller_for(FakeBoard(archived)).run_once()

        db_session.expire_all()
        item = await db_session.scalar(
            select(TrackedItem).where(TrackedItem.github_object_id == pull.github_object_id)
        )
        assert item is not None
        assert (item.project_item_id, item.project_column) == (None, None)


class TestOneCardsSurpriseIsOnlyThatCard:
    async def test_the_rest_of_the_board_is_still_followed(
        self,
        registered: Repository,
        board_channel: None,
        poller_for,
        threads: FakeThreadGateway,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        second = card(item_id=CARD + 1, title="Second")
        await poller_for(FakeBoard(card(item_id=CARD), second)).run_once()
        first_thread = await thread_of(db_session, CARD)
        second_thread = await thread_of(db_session, CARD + 1)
        assert first_thread is not None and second_thread is not None
        real = threads.set_shut

        async def surprising(*, thread_id: int, shut: bool) -> None:
            if thread_id == first_thread:
                raise RuntimeError("a surprise")
            await real(thread_id=thread_id, shut=shut)

        monkeypatch.setattr(threads, "set_shut", surprising)

        with caplog.at_level("ERROR", logger="shannon.services.projects"):
            await poller_for(
                FakeBoard(card(item_id=CARD, archived=True), replace(second, archived=True))
            ).run_once()

        assert threads.threads[second_thread].locked is True
        assert f"could not follow card {CARD}" in caplog.text

    async def test_a_surprise_over_a_missing_card_is_said_and_survived(
        self,
        draft_thread: int,
        poller_for,
        threads: FakeThreadGateway,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        async def surprising(*, thread_id: int, shut: bool) -> None:
            raise RuntimeError("a surprise")

        monkeypatch.setattr(threads, "set_shut", surprising)

        with caplog.at_level("ERROR", logger="shannon.services.projects"):
            await poller_for(missing(card(item_id=CARD, archived=True))).run_once()

        assert f"could not follow card {CARD}" in caplog.text


class TestWhatFollowingACardSaysInTheLog:
    """Issue #198. The lines an operator reads to learn what became of a card's thread, at INFO
    and under the poller's own logger, word for word."""

    async def test_an_archived_card(self, draft_thread: int, poller_for, caplog) -> None:
        with caplog.at_level("INFO", logger=POLLER):
            await poller_for(FakeBoard(card(item_id=CARD, archived=True))).run_once()

        assert f"card {CARD} was archived, so thread {draft_thread} was shut" in logged(caplog)

    async def test_a_deleted_card_is_said_at_each_of_its_two_answers(
        self, draft_thread: int, poller_for, caplog
    ) -> None:
        poller = poller_for(FakeBoard(), clock=Hourly())

        with caplog.at_level("INFO", logger=POLLER):
            await poller.run_once()
            first = logged(caplog)
            await poller.run_once()

        asked_again = (
            f"card {CARD} is not on its board any more; asking once more before letting thread "
            f"{draft_thread} go"
        )
        let_go = f"card {CARD} was deleted from the board, so thread {draft_thread} was let go of"
        assert asked_again in first and let_go not in first
        assert let_go in logged(caplog)


class TestARelinkTypedInAnotherCase:
    """GitHub logins are case-insensitive, so a board relinked as `canon-regularis` is the board
    that was linked as `Canon-Regularis`, and keeps the clocks the poller holds for it."""

    async def test_the_cards_asked_about_share_one_spacing(
        self,
        draft_thread: int,
        poller_for,
        registered: Repository,
        db_session: AsyncSession,
    ) -> None:
        clock = Clock()
        board = FakeBoard()
        poller = poller_for(board, clock=clock)
        await poller.run_once()
        await link_board(db_session, registered, project_owner=payloads.OWNER.lower())

        clock.advance(CARD_READ_SPACING_SECONDS - 1)
        await poller.run_once()
        assert len(board.card_reads) == 1, "the relink asked inside the board's spacing"

        clock.advance(1)
        await poller.run_once()
        assert board.card_reads[1] == (payloads.OWNER.lower(), PROJECT, CARD)

    async def test_a_big_board_stays_on_its_slow_clock(
        self,
        board_channel: None,
        poller_for,
        registered: Repository,
        db_session: AsyncSession,
    ) -> None:
        clock = Clock()
        board = FakeBoard(cheap=False)
        poller = poller_for(board, clock=clock)
        await poller.run_once()
        await link_board(db_session, registered, project_owner=payloads.OWNER.lower())

        clock.advance(UNVALIDATED_POLL_SECONDS - 1)
        await poller.run_once()
        assert board.reads == [(payloads.OWNER, PROJECT)], (
            "the relink was read at the fast interval"
        )

        clock.advance(1)
        await poller.run_once()
        assert board.reads[1] == (payloads.OWNER.lower(), PROJECT)
