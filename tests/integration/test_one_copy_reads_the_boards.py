"""Several copies of the process, and one of them reading the boards. Issue #214.

Two pollers racing on one card could each put its row back and undo the other's finished move, for
good. Each copy here is a poller of its own on one database, one GitHub and one Discord, which is
what two running copies share. `test_poll_lead` has the lock itself.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from shannon.db.models import Repository, TrackedItem
from shannon.db.poll_lead import PollLead
from shannon.domain.enums import ObjectType, Status
from shannon.services.card_fates import CARD_READ_SPACING_SECONDS
from shannon.services.leading import HoldsTheLead
from shannon.services.projects import ProjectPoller
from shannon.services.sync.items import build_item_sync
from shannon.services.sync.policies import IssuePolicy, PullRequestPolicy, TicketPolicy
from shannon.services.workflow import ItemWorkflow, build_item_workflow
from tests.fakes.board_credentials import FakeBoardCredentials
from tests.fakes.boards import PROJECT, FakeBoard, card, wraps
from tests.fakes.github import FakeGitHubClient
from tests.fakes.lead import FakeLead
from tests.fakes.threads import FakeThreadGateway
from tests.support.db import link_board, map_channel, register_repository
from tests.support.waiting import until

pytestmark = pytest.mark.integration

REPO_FULL = "canon-regularis/shannon-bot"


class Copies:
    """Copies of the process, all on one database, one GitHub and one Discord."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
    ) -> None:
        self.sessionmaker = sessionmaker
        self.github = github
        self.threads = threads

    def workflow(self) -> ItemWorkflow:
        return build_item_workflow(
            self.sessionmaker,
            self.github,
            self.threads,
            pr_sync=build_item_sync(self.sessionmaker, self.threads, PullRequestPolicy()),
            issue_sync=build_item_sync(self.sessionmaker, self.threads, IssuePolicy()),
            authorisations=FakeBoardCredentials(),
        )

    def start(
        self,
        board: FakeBoard,
        lead: HoldsTheLead,
        *,
        polling: bool = True,
        clock: Callable[[], float] = lambda: 0.0,
    ) -> ProjectPoller:
        return ProjectPoller(
            self.sessionmaker,
            board,
            build_item_sync(self.sessionmaker, self.threads, TicketPolicy()),
            self.workflow(),
            self.threads,
            lead,
            polling=polling,
            interval=0.01,
            may_set_status=True,
            clock=clock,
        )


@pytest.fixture
def threads() -> FakeThreadGateway:
    return FakeThreadGateway()


@pytest.fixture
async def registered(db_session: AsyncSession) -> Repository:
    repository = await register_repository(db_session)
    await map_channel(db_session, repository, ObjectType.ISSUE, channel_id=98)
    await map_channel(db_session, repository, ObjectType.TICKET, channel_id=97)
    await link_board(db_session, repository)
    return repository


@pytest.fixture
async def copies(
    registered: Repository,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    threads: FakeThreadGateway,
    pr_event,
    issue_event,
) -> Copies:
    """A pull request and an issue mirrored from their own webhooks, neither seen on a board."""
    github = FakeGitHubClient(
        pull_requests={(REPO_FULL, 7): pr_event("opened")},
        issues={(REPO_FULL, 12): issue_event("opened")},
    )
    await build_item_sync(db_sessionmaker, threads, PullRequestPolicy()).sync(pr_event("opened"))
    await build_item_sync(db_sessionmaker, threads, IssuePolicy()).sync(issue_event("opened"))
    return Copies(db_sessionmaker, github, threads)


@pytest.fixture
def pull(copies: Copies, pr_event) -> int:
    return pr_event("opened").github_object_id


@pytest.fixture
def issue(copies: Copies, issue_event) -> int:
    return issue_event("opened").github_object_id


async def row_of(session: AsyncSession, github_object_id: int) -> TrackedItem:
    session.expire_all()
    row = await session.scalar(
        select(TrackedItem).where(TrackedItem.github_object_id == github_object_id)
    )
    assert row is not None
    return row


async def columns(session: AsyncSession, *items: int) -> list[str | None]:
    return [(await row_of(session, item)).project_column for item in items]


def errors(records: list[logging.LogRecord]) -> list[str]:
    """What was logged as gone wrong. A card that failed is logged and stepped over, so counting
    what a pass changed does not tell a pass that ended from one that failed on every card."""
    return [record.getMessage() for record in records if record.levelno >= logging.ERROR]


@asynccontextmanager
async def running(*pollers: ProjectPoller) -> AsyncIterator[None]:
    tasks = [asyncio.create_task(poller.run_forever()) for poller in pollers]
    try:
        yield
    finally:
        for poller in pollers:
            poller.stop()
        await asyncio.gather(*tasks)


class TestTwoCopiesTogether:
    async def test_one_reads_the_board_and_a_card_is_moved_once(
        self, copies: Copies, pull: int, db_engine: AsyncEngine, db_session: AsyncSession
    ) -> None:
        """What the issue asks for: both allowed to poll, and no card moved twice."""
        boards = [FakeBoard(wraps(ObjectType.PR, pull, column="In Review")) for _ in range(2)]
        leads = [PollLead(db_engine) for _ in boards]
        pollers = [copies.start(board, lead) for board, lead in zip(boards, leads, strict=True)]

        async with running(*pollers):
            await until(lambda: max(len(board.reads) for board in boards) >= 5)
            # The other one has had its turns too: it stands for the lead on the same interval.
            assert min(len(board.reads) for board in boards) == 0, "both copies read the board"

        assert await columns(db_session, pull) == ["In Review"]
        assert len(copies.threads.updates) == 1, "the card was moved by both"

    async def test_the_other_takes_over_when_the_first_stops(
        self, copies: Copies, db_engine: AsyncEngine
    ) -> None:
        first, second = FakeBoard(), FakeBoard()
        stopping = copies.start(first, PollLead(db_engine))

        async with running(stopping):
            await until(lambda: len(first.reads) > 0)
            async with running(copies.start(second, PollLead(db_engine))):
                stopping.stop()
                await until(lambda: len(second.reads) > 0)
                read_by_then = len(first.reads)
                await until(lambda: len(second.reads) > 3)
                assert len(first.reads) == read_by_then

    async def test_one_reads_on_when_the_leaders_session_is_killed(
        self, copies: Copies, db_engine: AsyncEngine
    ) -> None:
        """Whichever gets there first, and never both: the one that lost it stands again."""
        boards = [FakeBoard(), FakeBoard()]

        async with running(*(copies.start(board, PollLead(db_engine)) for board in boards)):
            await until(lambda: any(board.reads for board in boards))
            async with db_engine.connect() as connection:
                killed = await connection.scalars(
                    text(
                        "SELECT pg_terminate_backend(pid) FROM pg_locks "
                        "WHERE locktype = 'advisory' AND classid = 8535 AND granted AND database "
                        "= (SELECT oid FROM pg_database WHERE datname = current_database())"
                    )
                )
                assert list(killed) == [True]
            before = [len(board.reads) for board in boards]
            await until(
                lambda: max(len(b.reads) - n for b, n in zip(boards, before, strict=True)) > 5
            )
            after = [len(board.reads) for board in boards]
            await until(
                lambda: max(len(b.reads) - n for b, n in zip(boards, after, strict=True)) > 5
            )
            grew = [len(b.reads) - n for b, n in zip(boards, after, strict=True)]
            assert min(grew) == 0, "both copies read the board"

    async def test_one_that_may_not_poll_never_stands_for_the_lead(self, copies: Copies) -> None:
        board, lead = FakeBoard(), FakeLead()

        assert await copies.start(board, lead, polling=False).run_once() == 0

        assert (lead.taken, board.reads) == (0, [])


class TestTheLeadGoesPartWay:
    """Another copy may have begun by then, so nothing more is changed on this pass."""

    @pytest.fixture(autouse=True)
    def nothing_went_wrong(self, caplog: pytest.LogCaptureFixture) -> Iterator[None]:
        yield
        assert errors(caplog.get_records("call")) == []

    async def test_no_further_board_is_read(self, copies: Copies, db_session: AsyncSession) -> None:
        other = await register_repository(
            db_session,
            guild_id=2,
            channel_id=199,
            github_repo_id=555,
            repo_name="canon-regularis/other",
        )
        await link_board(db_session, other, project_number=PROJECT + 1)
        board, lead = FakeBoard(card(item_id=901)), FakeLead()
        lead.changes_left = 0
        poller = copies.start(board, lead)

        await poller.run_once()
        assert [number for _, number in board.reads] == [PROJECT]

        lead.leads, lead.changes_left = True, None
        await poller.run_once()
        assert [number for _, number in board.reads] == [PROJECT, PROJECT, PROJECT + 1]

    async def test_no_further_draft_is_mirrored(self, copies: Copies) -> None:
        lead = FakeLead()
        lead.changes_left = 1
        before = len(copies.threads.created)
        poller = copies.start(FakeBoard(card(item_id=901), card(item_id=902)), lead)

        await poller.run_once()
        assert len(copies.threads.created) == before + 1

        lead.leads, lead.changes_left = True, None
        assert await poller.run_once() == 1, "the card left over was never mirrored"

    async def test_no_further_card_is_moved(
        self, copies: Copies, pull: int, issue: int, db_session: AsyncSession
    ) -> None:
        """Asked once to pair the cards with their items, and once for the card it moves."""
        lead = FakeLead()
        lead.changes_left = 2
        board = FakeBoard(
            wraps(ObjectType.PR, pull, column="In Review", item_id=701),
            wraps(ObjectType.ISSUE, issue, column="In Progress", item_id=702),
        )
        poller = copies.start(board, lead)

        await poller.run_once()
        assert await columns(db_session, pull, issue) == ["In Review", None]
        assert (await row_of(db_session, issue)).status is Status.NOT_REVIEWED

        lead.leads, lead.changes_left = True, None
        assert await poller.run_once() == 1
        assert await columns(db_session, pull, issue) == ["In Review", "In Progress"]

    async def test_the_move_in_hand_is_finished_and_the_next_one_of_that_card_is_made(
        self, copies: Copies, pull: int, db_session: AsyncSession
    ) -> None:
        """Left unwritten, the column would say nobody had seen the card, and its next move would
        be taken for a first look at an item somebody had already given a status."""
        lead = FakeLead()
        lead.changes_left = 2
        board = FakeBoard(wraps(ObjectType.PR, pull, column="In Review"))

        await copies.start(board, lead).run_once()
        assert await columns(db_session, pull) == ["In Review"]

        board.items = [wraps(ObjectType.PR, pull, column="Done")]
        assert await copies.start(board, FakeLead()).run_once() == 1
        assert (await row_of(db_session, pull)).status is Status.DONE

    async def test_no_card_is_paired_with_its_item(
        self, copies: Copies, pull: int, db_session: AsyncSession
    ) -> None:
        lead = FakeLead()
        lead.changes_left = 0
        poller = copies.start(FakeBoard(wraps(ObjectType.PR, pull, column="In Review")), lead)

        await poller.run_once()

        assert (await row_of(db_session, pull)).project_item_id is None

    @pytest.mark.parametrize("missing", [False, True], ids=["listed", "left out"])
    async def test_no_further_card_is_archived(self, copies: Copies, missing: bool) -> None:
        cards = [card(item_id=901), card(item_id=902)]
        await copies.start(FakeBoard(*cards), FakeLead()).run_once()
        archived = [card(item_id=901, archived=True), card(item_id=902, archived=True)]
        board = FakeBoard(*archived)
        if missing:
            board.items, board.unlisted = [], archived
        lead = FakeLead()
        lead.changes_left = 0 if missing else 1

        await copies.start(board, lead).run_once()

        assert len(copies.threads.shuts) == lead_let(missing)

    async def test_no_deleted_card_is_let_go_of(
        self, copies: Copies, db_session: AsyncSession
    ) -> None:
        await copies.start(FakeBoard(card(item_id=901)), FakeLead()).run_once()
        now = [0.0]
        lead = FakeLead()
        poller = copies.start(FakeBoard(), lead, clock=lambda: now[0])
        await poller.run_once()

        now[0] += CARD_READ_SPACING_SECONDS
        lead.changes_left = 0
        await poller.run_once()

        assert (await row_of(db_session, 901)).discord_thread_id is not None

    async def test_no_converted_card_is_handed_over(
        self, copies: Copies, issue: int, db_session: AsyncSession
    ) -> None:
        await copies.start(FakeBoard(card(item_id=901)), FakeLead()).run_once()
        lead = FakeLead()
        lead.changes_left = 0
        converted = FakeBoard(wraps(ObjectType.ISSUE, issue, item_id=901))

        await copies.start(converted, lead).run_once()

        assert (await row_of(db_session, 901)).discord_thread_id is not None
        assert copies.threads.posts == []


def lead_let(missing: bool) -> int:
    """How many cards the pass may have archived before the lead went."""
    return 0 if missing else 1


async def test_a_card_missing_once_starts_again_after_another_copys_turn(
    copies: Copies, db_session: AsyncSession
) -> None:
    """A deletion needs two answers a few seconds apart. One from before another copy led is not
    the first of a pair, however soon after this copy leads again the next one comes."""
    await copies.start(FakeBoard(card(item_id=901)), FakeLead()).run_once()
    now = [0.0]
    lead, board = FakeLead(), FakeBoard()
    poller = copies.start(board, lead, clock=lambda: now[0])
    await poller.run_once()
    lead.leads = False
    await poller.run_once()
    lead.leads = True

    now[0] += 3600.0
    await poller.run_once()
    assert len(board.card_reads) == 2
    assert (await row_of(db_session, 901)).discord_thread_id is not None

    now[0] += CARD_READ_SPACING_SECONDS
    await poller.run_once()
    assert (await row_of(db_session, 901)).discord_thread_id is None
