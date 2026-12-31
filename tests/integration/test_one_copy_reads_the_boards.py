"""Several copies of the process, and one of them reading the boards. Issue #214.

Two pollers racing on one card could each put its row back and undo the other's finished move, for
good. Each copy here is a poller of its own on one database, one GitHub and one Discord, which is
what two running copies share. `test_poll_lead` has the lock itself.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from contextvars import copy_context
from functools import partial

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from shannon.db.models import Repository, TrackedItem
from shannon.db.poll_lead import PollLead
from shannon.db.stores.tracked_items import TrackedItemStore
from shannon.discord_bot.panels import Panel
from shannon.discord_bot.threads import Notify, ThreadHandle
from shannon.domain.enums import ObjectType, Status
from shannon.domain.models import IssueSnapshot, PullRequestSnapshot
from shannon.services.card_fates import CARD_READ_SPACING_SECONDS
from shannon.services.leading import HoldsTheLead
from shannon.services.projects import ProjectPoller
from shannon.services.sync.items import build_item_sync
from shannon.services.sync.one_at_a_time import ItemLock
from shannon.services.sync.policies import IssuePolicy, PullRequestPolicy, TicketPolicy
from shannon.services.workflow import ItemWorkflow, build_item_workflow
from tests.fakes.board_credentials import FakeBoardCredentials
from tests.fakes.boards import PROJECT, FakeBoard, card, wraps
from tests.fakes.github import FakeGitHubClient
from tests.fakes.lead import FakeLead
from tests.fakes.threads import FakeThreadGateway
from tests.support.db import blocked_on_a_row, link_board, map_channel, register_repository
from tests.support.waiting import until

pytestmark = pytest.mark.integration

REPO_FULL = "canon-regularis/shannon-bot"


class SlowDiscord(FakeThreadGateway):
    """Holds the next rewrite of a thread until a test lets it go on."""

    def __init__(self) -> None:
        super().__init__()
        self.hold_the_next_update = False
        self.holding = asyncio.Event()
        self.go_on = asyncio.Event()

    async def update(
        self,
        *,
        thread_id: int,
        message_id: int | None,
        name: str,
        panel: Panel,
        notify: Notify = None,
    ) -> ThreadHandle:
        if self.hold_the_next_update:
            self.hold_the_next_update = False
            self.holding.set()
            await self.go_on.wait()
        return await super().update(
            thread_id=thread_id, message_id=message_id, name=name, panel=panel, notify=notify
        )


class SlowGitHub(FakeGitHubClient):
    """Holds the next label it is asked to add until a test lets it go on."""

    hold_the_next_label = False

    def __init__(
        self,
        *,
        pull_requests: dict[tuple[str, int], PullRequestSnapshot],
        issues: dict[tuple[str, int], IssueSnapshot],
    ) -> None:
        super().__init__(pull_requests=pull_requests, issues=issues)
        self.holding = asyncio.Event()
        self.go_on = asyncio.Event()

    async def add_label(self, owner: str, name: str, number: int, label: str) -> None:
        if self.hold_the_next_label:
            self.hold_the_next_label = False
            self.holding.set()
            await self.go_on.wait()
        await super().add_label(owner, name, number, label)


class InterruptedLead(FakeLead):
    """Lets something else happen just before the first change of a pass."""

    def __init__(self, meanwhile: Callable[[], Awaitable[object]]) -> None:
        super().__init__()
        self._meanwhile = meanwhile

    async def still_held(self) -> bool:
        if self.checked == 0:
            await self._meanwhile()
        return await super().still_held()


class Copies:
    """Copies of the process, all on one database, one GitHub and one Discord."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        github: SlowGitHub,
        threads: SlowDiscord,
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
def threads() -> SlowDiscord:
    return SlowDiscord()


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
    threads: SlowDiscord,
    pr_event,
    issue_event,
) -> Copies:
    """A pull request and an issue mirrored from their own webhooks, neither seen on a board."""
    github = SlowGitHub(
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

    async def test_a_slow_move_does_not_undo_a_newer_one(
        self, copies: Copies, pull: int, db_session: AsyncSession
    ) -> None:
        """The old leader is still in GitHub with a move while the new one makes the next. Written
        over, the newer one is lost where its column is recorded last: nothing looks again."""
        seen = FakeBoard(wraps(ObjectType.PR, pull, column="In Review"))
        await copies.start(seen, FakeLead()).run_once()
        old = copies.start(FakeBoard(wraps(ObjectType.PR, pull, column="Backlog")), FakeLead())
        new = copies.start(FakeBoard(wraps(ObjectType.PR, pull, column="Done")), FakeLead())
        copies.github.hold_the_next_label = True
        moving = asyncio.create_task(old.run_once())
        await until(copies.github.holding.is_set)

        assert await new.run_once() == 1
        copies.github.go_on.set()

        assert await moving == 0
        assert await columns(db_session, pull) == ["Done"]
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


async def test_a_status_set_just_before_a_move_ends_with_the_card_and_the_item_agreeing(
    copies: Copies, pull: int, db_session: AsyncSession
) -> None:
    """One copy is enough for this. The pass has read the card in Done, and somebody's `/status`
    then moves it to Backlog. The older move is still made, and its column has to be written down
    with it: the card is seen to differ, and the next pass puts the item where the card is."""
    board = FakeBoard(wraps(ObjectType.PR, pull, column="In Review"))
    await copies.start(board, FakeLead()).run_once()
    row = await row_of(db_session, pull)
    thread_id, row_id = row.discord_thread_id, row.id
    assert thread_id is not None

    async def put_back() -> None:
        await copies.workflow().set_status(thread_id=thread_id, status=Status.BACKLOG, acting=1)
        async with copies.sessionmaker() as session, session.begin():
            await TrackedItemStore(session).remember_column(row_id, "Backlog")

    board.items = [wraps(ObjectType.PR, pull, column="Done")]
    lead = InterruptedLead(put_back)
    await copies.start(board, lead).run_once()
    assert lead.checked > 0, "nothing came in between"
    assert (await row_of(db_session, pull)).status is Status.DONE
    board.items = [wraps(ObjectType.PR, pull, column="Backlog")]
    await copies.start(board, FakeLead()).run_once()

    assert await columns(db_session, pull) == ["Backlog"]
    assert (await row_of(db_session, pull)).status is Status.BACKLOG


class TestTheFirstLookAtACard:
    """A card nobody has seen before is written off where its item already agrees with it, or has
    a status somebody chose. Either may be a move another writer is still making.

    A poller started while this test holds the item is started `outside` it: a task inherits what
    its maker holds, and would walk past the lock as another copy never could."""

    @pytest.mark.parametrize("column", ["In Review", "Done"], ids=["agrees", "disagrees"])
    async def test_a_move_undone_while_the_lead_changed_is_made_again(
        self,
        column: str,
        copies: Copies,
        pull: int,
        db_session: AsyncSession,
    ) -> None:
        """The old leader has written the status and is in Discord when the new one looks. Discord
        then fails, so the status is taken back: written off by then, the move is lost for good."""
        old = copies.start(FakeBoard(wraps(ObjectType.PR, pull, column="In Review")), FakeLead())
        new = copies.start(FakeBoard(wraps(ObjectType.PR, pull, column=column)), FakeLead())
        copies.threads.hold_the_next_update = True
        moving = asyncio.create_task(old.run_once())
        await until(copies.threads.holding.is_set)

        looking = asyncio.create_task(new.run_once())
        await blocked_on_a_row(copies.sessionmaker, looking)
        copies.threads.fail_next_update = True
        copies.threads.go_on.set()

        assert (await moving, await looking) == (0, 0)
        assert await columns(db_session, pull) == [None], "a move nobody made was written off"
        assert await new.run_once() == 1
        assert await columns(db_session, pull) == [column]

    async def test_a_move_that_went_through_meanwhile_is_not_written_over(
        self, copies: Copies, pull: int, db_session: AsyncSession
    ) -> None:
        """The old leader moved the card to In Review, and it was dragged on to Done before the new
        one looked. Written down as seen in Done, the item would stay in review for good. The old
        one has let go of the item by the time it records the column, so only the row is held."""
        row = await row_of(db_session, pull)
        row_id = row.id
        row.status = Status.IN_REVIEW
        # Paired with its card already, or the pass would wait for the row there and not where it
        # looks at the card.
        row.project_item_id = 700
        await db_session.commit()
        poller = copies.start(FakeBoard(wraps(ObjectType.PR, pull, column="Done")), FakeLead())

        async with copies.sessionmaker() as session, session.begin():
            await TrackedItemStore(session).remember_column(row_id, "In Review")
            looking = asyncio.create_task(poller.run_once())
            await blocked_on_a_row(copies.sessionmaker, looking)
        assert await looking == 0
        assert await columns(db_session, pull) == ["In Review"]

        assert await poller.run_once() == 1
        assert await columns(db_session, pull) == ["Done"]
        assert (await row_of(db_session, pull)).status is Status.DONE

    async def test_an_item_held_too_long_is_looked_at_again(
        self,
        copies: Copies,
        pull: int,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setattr("shannon.services.projects.ItemLock", partial(ItemLock, wait_for=0.05))
        row = await row_of(db_session, pull)
        row.status = Status.IN_REVIEW
        await db_session.commit()
        poller = copies.start(FakeBoard(wraps(ObjectType.PR, pull, column="In Review")), FakeLead())

        outside = copy_context()
        async with ItemLock(copies.sessionmaker).held(pull):
            assert await asyncio.create_task(poller.run_once(), context=outside) == 0
        assert await columns(db_session, pull) == [None]
        assert errors(caplog.records) == []

        await poller.run_once()
        assert await columns(db_session, pull) == ["In Review"]

    async def test_an_item_that_is_gone_is_passed_over(
        self,
        copies: Copies,
        pull: int,
        db_session: AsyncSession,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """`/unregister` deletes a repository's rows, and a pass may be in the middle of them."""
        row = await row_of(db_session, pull)
        row.status = Status.IN_REVIEW
        await db_session.commit()
        poller = copies.start(FakeBoard(wraps(ObjectType.PR, pull, column="In Review")), FakeLead())

        outside = copy_context()
        async with ItemLock(copies.sessionmaker).held(pull):
            looking = asyncio.create_task(poller.run_once(), context=outside)
            await blocked_on_a_row(copies.sessionmaker, looking)
            await db_session.delete(row)
            await db_session.commit()

        assert await looking == 0
        assert errors(caplog.records) == []
