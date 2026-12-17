from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shannon.db.models import ChannelMapping, ItemAssignment, Repository, TrackedItem
from shannon.db.stores.assignments import ItemAssignmentStore
from shannon.db.stores.tracked_items import TrackedItemStore
from shannon.discord_bot.threads import ThreadHandle
from shannon.domain.enums import ActorRole, ObjectType, Status
from shannon.domain.models import Actor
from shannon.domain.time import as_utc
from shannon.services.channels import ChannelMappingService
from shannon.services.sync.items import SyncOutcome, build_item_sync
from shannon.services.sync.policies import IssuePolicy, PullRequestPolicy, channel_fallbacks
from tests.fakes.threads import FakeThreadGateway
from tests.support import github_payloads as payloads
from tests.support.db import blocked_on_a_row, register_repository

pytestmark = pytest.mark.integration


async def test_two_events_for_a_new_pull_request_at_once_create_one_item(
    registered: Repository,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    db_session: AsyncSession,
    pr_event,
) -> None:
    """GitHub fires `opened` and `labeled` together for a pull request opened with labels.

    They carry different delivery ids, so the duplicate guard lets both through, and both find
    no tracked item yet.
    """
    threads = FakeThreadGateway()
    service = build_item_sync(db_sessionmaker, threads, PullRequestPolicy())

    results = await asyncio.gather(
        service.sync(pr_event("opened")),
        service.sync(pr_event("labeled")),
        return_exceptions=True,
    )

    failures = [r for r in results if isinstance(r, BaseException)]
    assert failures == [], f"a concurrent delivery raised: {failures}"
    assert await db_session.scalar(select(func.count()).select_from(TrackedItem)) == 1


async def test_two_events_for_a_new_issue_at_once_create_one_item(
    registered: Repository,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    db_session: AsyncSession,
    issue_event,
) -> None:
    threads = FakeThreadGateway()
    service = build_item_sync(db_sessionmaker, threads, IssuePolicy())

    results = await asyncio.gather(
        service.sync(issue_event("opened")),
        service.sync(issue_event("assigned")),
        return_exceptions=True,
    )

    failures = [r for r in results if isinstance(r, BaseException)]
    assert failures == [], f"a concurrent delivery raised: {failures}"
    assert await db_session.scalar(select(func.count()).select_from(TrackedItem)) == 1


async def test_a_burst_of_deliveries_still_leaves_one_item(
    registered: Repository,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    db_session: AsyncSession,
    pr_event,
) -> None:
    threads = FakeThreadGateway()
    service = build_item_sync(db_sessionmaker, threads, PullRequestPolicy())

    results = await asyncio.gather(
        *(service.sync(pr_event("edited", title=f"Title {n}")) for n in range(6)),
        return_exceptions=True,
    )

    failures = [r for r in results if isinstance(r, BaseException)]
    assert failures == [], f"a concurrent delivery raised: {failures}"
    assert all(r.outcome is SyncOutcome.SYNCED for r in results if not isinstance(r, BaseException))
    assert await db_session.scalar(select(func.count()).select_from(TrackedItem)) == 1


async def test_two_people_running_set_channel_at_once_leave_one_mapping(
    registered: Repository,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    db_session: AsyncSession,
) -> None:
    """Both find nothing mapped, and a read-then-write would have both insert."""
    service = ChannelMappingService(db_sessionmaker, channel_fallbacks())

    results = await asyncio.gather(
        *(
            service.assign(
                guild_id=registered.discord_guild_id,
                object_type=ObjectType.PR,
                channel_id=channel,
            )
            for channel in (100, 200, 300)
        ),
        return_exceptions=True,
    )

    failures = [r for r in results if isinstance(r, BaseException)]
    assert failures == [], f"a concurrent /set_channel raised: {failures}"
    mappings = (
        await db_session.scalars(
            select(ChannelMapping).where(ChannelMapping.object_type == ObjectType.PR)
        )
    ).all()
    assert len(mappings) == 1
    assert mappings[0].discord_channel_id in (100, 200, 300)


async def test_two_people_setting_the_pull_request_channel_at_once_pin_one_row(
    db_sessionmaker: async_sessionmaker[AsyncSession],
    db_session: AsyncSession,
) -> None:
    """Issue #134. Each of these gives issues a row of their own before moving pull requests, and
    all three read the pull request channel before any of them has moved it.

    So the answer has to be 99, the channel the issue threads are actually in, and not whichever
    caller happened to win. A pin that could land on one of the channels being set would be the
    bug it exists to prevent, arrived at through a race instead of through a second run.

    Registered by hand rather than through the `registered` fixture, which maps issues and would
    leave nothing to pin.
    """
    await register_repository(db_session, channel_id=99)
    service = ChannelMappingService(db_sessionmaker, channel_fallbacks())

    results = await asyncio.gather(
        *(
            service.assign(guild_id=1, object_type=ObjectType.PR, channel_id=channel)
            for channel in (100, 200, 300)
        ),
        return_exceptions=True,
    )

    failures = [r for r in results if isinstance(r, BaseException)]
    assert failures == [], f"a concurrent /set_channel raised: {failures}"
    db_session.expire_all()
    issues = (
        await db_session.scalars(
            select(ChannelMapping).where(ChannelMapping.object_type == ObjectType.ISSUE)
        )
    ).all()
    assert len(issues) == 1, "the pin inserted more than once"
    assert issues[0].discord_channel_id == 99, "issues were pinned to a channel they were never in"


async def test_two_syncs_adding_the_same_reviewer_at_once_do_not_collide(
    registered: Repository,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    db_session: AsyncSession,
    pr_event,
) -> None:
    """Two syncs of an item that already exists, which nothing serialises.

    A new item is serialised by the upsert in `get_or_create`: the loser blocks on the
    tracked_items row and sees the winner's assignments. An existing item has no such gate, so
    both callers read no reviewer, both insert, and the unique constraint takes the loser's whole
    sync down. `/pr` is run precisely when a delivery for that item is in flight, so this shape
    is common.
    """
    service = build_item_sync(db_sessionmaker, FakeThreadGateway(), PullRequestPolicy())
    await service.sync(pr_event("opened", requested_reviewers=[]))

    item_id = await db_session.scalar(select(TrackedItem.id))
    assert item_id is not None

    async def request_the_same_reviewer(session: AsyncSession) -> None:
        await ItemAssignmentStore(session).replace(
            tracked_item_id=item_id,
            role=ActorRole.REVIEWER,
            actors=[Actor(login="monalisa", github_user_id=200)],
        )

    async with db_sessionmaker() as first, db_sessionmaker() as second:
        await first.begin()
        await second.begin()

        await request_the_same_reviewer(first)
        # Started while the first holds the row uncommitted, so it waits on the index rather
        # than racing by luck. This is the interleaving, made to happen rather than hoped for.
        loser = asyncio.create_task(request_the_same_reviewer(second))
        await blocked_on_a_row(db_sessionmaker, loser)

        await first.commit()
        await loser
        await second.commit()

    assert (
        await db_session.scalar(
            select(func.count())
            .select_from(ItemAssignment)
            .where(ItemAssignment.role_type == ActorRole.REVIEWER)
        )
    ) == 1


async def test_a_rename_does_not_take_back_a_ping_claimed_while_it_ran(
    registered: Repository,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    db_session: AsyncSession,
    pr_event,
) -> None:
    """The notifier stamps a row and commits in its own transaction, holding no item lock.

    That is deliberate: it runs after the sync transaction has committed, so the two are not
    serialised against each other and a sync carrying a rename reads the row before the stamp
    lands. A rename written as a whole-row read and write then puts the old value back, and the
    reviewer is told a second time for one request, which is the single thing that column exists
    to stop. Writing one column instead has no such window: the statement waits on the row and
    Postgres re-reads it before applying, so the stamp survives.

    Sequenced rather than timed. The claim holds its transaction open while the sync reads, which
    is the interleaving that loses the stamp, and a sleep would only sometimes produce it.
    """
    service = build_item_sync(db_sessionmaker, FakeThreadGateway(), PullRequestPolicy())
    await service.sync(pr_event("opened"))
    item_id = await db_session.scalar(select(ItemAssignment.tracked_item_id))
    assert item_id is not None

    may_read = asyncio.Event()
    claim_done = asyncio.Event()

    async def claim() -> None:
        async with db_sessionmaker() as session, session.begin():
            await ItemAssignmentStore(session).claim_notifications(item_id, ActorRole.REVIEWER)
            may_read.set()
            await claim_done.wait()

    async def rename() -> None:
        await may_read.wait()
        async with db_sessionmaker() as session, session.begin():
            renaming = ItemAssignmentStore(session)
            # Reads the rows while the claim is still uncommitted, so it sees no stamp.
            reading = asyncio.create_task(
                renaming.replace(
                    tracked_item_id=item_id,
                    role=ActorRole.REVIEWER,
                    actors=[Actor(login="mona-lisa", github_user_id=200)],
                )
            )
            try:
                # Let it get as far as the write, which parks on the row the claim is holding.
                await blocked_on_a_row(db_sessionmaker, reading)
            finally:
                # Set whatever happened above. `claim` is waiting on it inside an open
                # transaction, and giving up without setting it leaves that task pending on an
                # event nobody will set, holding a connection into the fixture's teardown.
                claim_done.set()
            await reading

    await asyncio.gather(claim(), rename())

    db_session.expire_all()
    row = await db_session.scalar(
        select(ItemAssignment).where(ItemAssignment.role_type == ActorRole.REVIEWER)
    )
    assert row is not None
    assert row.github_username == "mona-lisa", "the rename never landed, so this proves nothing"
    assert row.notified_at is not None, "the rename put the claim back and will ping them twice"


async def test_a_later_sync_cannot_push_the_high_water_mark_back_down(
    registered: Repository,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    db_session: AsyncSession,
    pr_event,
) -> None:
    """`github_updated_at` is what tells a late delivery from a current one.

    Nothing serialises two syncs of an item that exists, so both read the mark before either
    commits and whichever commits last writes from a read that is by then out of date. Carrying
    the older timestamp, it drags the mark back down, and the next genuinely late delivery reads
    as current. The lock step decides from this same field.

    Interleaved by hand. Gathering them proves nothing: once the first commits, the staleness
    guard turns the rest away before they reach the write.
    """
    service = build_item_sync(db_sessionmaker, FakeThreadGateway(), PullRequestPolicy())
    await service.sync(pr_event("opened", updated_at="2026-08-10T12:00:00Z"))

    item_id = await db_session.scalar(select(TrackedItem.id))
    assert item_id is not None

    async with db_sessionmaker() as ahead, db_sessionmaker() as behind:
        await ahead.begin()
        await behind.begin()

        # Both read the same mark, because neither has written yet.
        newer = await TrackedItemStore(ahead).get_by_id(item_id)
        older = await TrackedItemStore(behind).get_by_id(item_id)
        assert newer is not None and newer.github_updated_at is not None
        assert older is not None and older.github_updated_at is not None
        assert as_utc(newer.github_updated_at) == as_utc(older.github_updated_at)

        TrackedItemStore(ahead).raise_updated_at(newer, datetime(2026, 8, 10, 18, 0, tzinfo=UTC))
        await ahead.commit()

        # Carrying the older timestamp and a read that is now out of date, and committing last.
        TrackedItemStore(behind).raise_updated_at(older, datetime(2026, 8, 10, 13, 0, tzinfo=UTC))
        await behind.commit()

    db_session.expunge_all()
    stored = await db_session.scalar(select(TrackedItem.github_updated_at))
    assert stored is not None
    assert as_utc(stored) == datetime(2026, 8, 10, 18, 0, tzinfo=UTC), (
        "an older sync pushed the mark back down, so the next late delivery reads as current"
    )


class TestAnItemThatWentAwayBetweenTwoStatements:
    """`get_or_create` inserts, and on a conflict reads back the row that won instead.

    Both statements take their own snapshot, so a repository unregistered in the moment between
    them leaves the insert doing nothing and the read finding nothing. Neither statement is
    wrong and the method has nothing to return.

    Simulated at the read rather than raced, because the two statements are inside one method
    call and nothing can be interleaved between them from outside. What is under test is what
    the caller is handed: `None` flowing on becomes an AttributeError several frames later with
    nothing in it naming the item, so this stops there and says which item it was.
    """

    async def test_it_says_which_item_rather_than_returning_nothing(
        self, registered: Repository, db_sessionmaker: async_sessionmaker[AsyncSession]
    ) -> None:
        class _RowIsGone(TrackedItemStore):
            async def get(self, **kwargs) -> None:
                return None

        async with db_sessionmaker() as session, session.begin():
            store = _RowIsGone(session)
            # A first call so the second one conflicts and takes the read-back path.
            await _create(TrackedItemStore(session))

            with pytest.raises(RuntimeError, match=f"{ObjectType.PR.value} {payloads.PR_ID}"):
                await _create(store)


async def test_a_sync_decides_it_is_current_only_once_nobody_else_is_writing(
    registered: Repository,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    db_session: AsyncSession,
    pr_event,
) -> None:
    """The staleness decision is made from one read and acted on several statements later.

    Read committed gives no snapshot stability inside a transaction, so with nothing held both
    syncs of an item read the mark before either commits, both answer "not superseded", and
    neither takes the stale exit. The one carrying the older payload then writes its whole
    snapshot over the newer one: title, state and priority, and the reviewers, whose rows
    `replace` deletes and reinserts with `notified_at` cleared, so somebody the newer payload had
    removed goes back on the item and is pinged for it a second time.

    Made to happen rather than hoped for, the way the collision above is: the row is held by
    somebody mid-write while the sync starts, so it waits on the row rather than on luck.
    """
    service = build_item_sync(db_sessionmaker, FakeThreadGateway(), PullRequestPolicy())
    snapshot = pr_event("opened")
    await service.sync(snapshot)
    newer = datetime(2026, 8, 20, 12, 0, tzinfo=UTC)

    async with db_sessionmaker() as holder:
        await holder.begin()
        store = TrackedItemStore(holder)
        held = await store.get(
            repository_id=registered.id,
            object_type=ObjectType.PR,
            github_object_id=snapshot.github_object_id,
            lock=True,
        )
        assert held is not None
        store.raise_updated_at(held, newer)
        await holder.flush()

        # The same delivery arriving again, which is what a retry is, while somebody newer is
        # part way through writing.
        catching_up = asyncio.create_task(service.sync(snapshot))
        await blocked_on_a_row(db_sessionmaker, catching_up)

        await holder.commit()
        result = await catching_up

    assert result.outcome is SyncOutcome.STALE, "it decided from what it read before the write"
    db_session.expire_all()
    item = await db_session.scalar(select(TrackedItem))
    assert item is not None and item.github_updated_at is not None
    assert as_utc(item.github_updated_at) == newer, "the older payload wrote over the newer one"


async def test_a_brand_new_item_is_judged_against_whoever_created_it_first(
    registered: Repository,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    db_session: AsyncSession,
    pr_event,
) -> None:
    """The staleness question the row lock cannot answer, because there is no row yet.

    A pull request opened with a reviewer already on it is two deliveries milliseconds apart:
    `opened`, listing nobody, and `review_requested`, listing them. `ItemLock` has two syncs of
    this build take turns, so the race needs a writer outside it, such as a replica still on the
    previous build during a rolling deploy. The holder transaction below stands in for one.
    Neither finds an item to lock, so both used to answer "not superseded". The one carrying
    `opened` then wrote its whole payload over the other's, and `replace` deletes the rows of
    anyone it does not list, so the reviewer's row went with it, `notified_at` and all. Nobody
    was pinged, both deliveries were recorded as processed, and the next ordinary event
    re-inserted the reviewer with `notified_at` empty and pinged them for a request nobody had
    made.

    Raced deterministically: the newer sync holds its transaction open, which parks the older
    one on the unique index inside the insert, which is exactly where it lands in production.
    """
    service = build_item_sync(db_sessionmaker, FakeThreadGateway(), PullRequestPolicy())
    newer = pr_event("review_requested", updated_at="2026-08-10T18:00:05Z")
    older = pr_event("opened", updated_at="2026-08-10T18:00:00Z", requested_reviewers=[])

    async with db_sessionmaker() as holder:
        await holder.begin()
        item = await TrackedItemStore(holder).get_or_create(
            repository_id=registered.id,
            object_type=ObjectType.PR,
            github_object_id=payloads.PR_ID,
            github_object_number=7,
            github_url="https://github.com/Canon-Regularis/Shannon-bot/pull/7",
            title="What the newer delivery called it",
            github_state="open",
            status=Status.NOT_REVIEWED,
            github_updated_at=as_utc(newer.updated_at),
        )
        await ItemAssignmentStore(holder).replace(
            tracked_item_id=item.id,
            role=ActorRole.REVIEWER,
            actors=[Actor(login="monalisa", github_user_id=200)],
        )
        await holder.flush()

        catching_up = asyncio.create_task(service.sync(older))
        await blocked_on_a_row(db_sessionmaker, catching_up)

        await holder.commit()
        await catching_up

    db_session.expire_all()
    stored = await db_session.scalar(select(TrackedItem))
    assert stored is not None and stored.github_updated_at is not None
    assert stored.title == "What the newer delivery called it", "the older payload won"
    assert as_utc(stored.github_updated_at) == datetime(2026, 8, 10, 18, 0, 5, tzinfo=UTC)

    reviewers = (
        await db_session.scalars(
            select(ItemAssignment.github_username).where(
                ItemAssignment.role_type == ActorRole.REVIEWER
            )
        )
    ).all()
    assert list(reviewers) == ["monalisa"], "the older payload deleted the review request"


async def test_a_brand_new_item_whose_thread_the_winner_already_opened_is_turned_away(
    registered: Repository,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    db_session: AsyncSession,
    pr_event,
) -> None:
    """The same race, run slowly enough that the winner got as far as Discord.

    The thread is what separates the two answers. Without one, the older delivery still has
    work to do, because something has to open the thread and nothing else is going to; it just
    must not believe its own payload while doing it. With one, there is nothing left to do at
    all, and saying so is what keeps a second thread from being opened for the same item.
    """
    threads = FakeThreadGateway()
    service = build_item_sync(db_sessionmaker, threads, PullRequestPolicy())
    newer = pr_event("edited", updated_at="2026-08-10T18:00:05Z", title="Renamed since")
    older = pr_event("opened", updated_at="2026-08-10T18:00:00Z")

    async with db_sessionmaker() as holder:
        await holder.begin()
        item = await TrackedItemStore(holder).get_or_create(
            repository_id=registered.id,
            object_type=ObjectType.PR,
            github_object_id=payloads.PR_ID,
            github_object_number=7,
            github_url="https://github.com/Canon-Regularis/Shannon-bot/pull/7",
            title="Renamed since",
            github_state="open",
            status=Status.NOT_REVIEWED,
            github_updated_at=as_utc(newer.updated_at),
        )
        item.discord_thread_id = 4242
        item.discord_message_id = 99
        await holder.flush()

        catching_up = asyncio.create_task(service.sync(older))
        await blocked_on_a_row(db_sessionmaker, catching_up)

        await holder.commit()
        result = await catching_up

    assert result.outcome is SyncOutcome.STALE
    assert result.thread_id == 4242
    assert threads.created == [], "it opened a second thread for an item that had one"
    db_session.expire_all()
    assert (await db_session.scalar(select(TrackedItem.title))) == "Renamed since"


async def test_a_brand_new_item_the_loser_knows_more_about_is_still_written(
    registered: Repository,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    db_session: AsyncSession,
    pr_event,
) -> None:
    """The other way round from the test above, and the half the guard is easy to get wrong on.

    Whichever sync of a brand-new item reaches the insert second is not necessarily the one
    carrying the older payload: GitHub sends several events for a new item together and the
    queue hands them out in parallel, so the second one in may well be the newer. It has the
    same two facts in front of it as the loser above, and only one of them says to stop.

    Turning away on either fact rather than on both drops that delivery outright: the newer
    title, state and people never land, and nothing revisits it, because the row it would have
    corrected already carries a timestamp newer than the one that wrote it.
    """
    threads = FakeThreadGateway()
    service = build_item_sync(db_sessionmaker, threads, PullRequestPolicy())
    older = pr_event("opened", updated_at="2026-08-10T18:00:00Z", title="What the first one said")
    newer = pr_event("edited", updated_at="2026-08-10T18:00:05Z", title="What it is really called")

    async with db_sessionmaker() as holder:
        await holder.begin()
        item = await TrackedItemStore(holder).get_or_create(
            repository_id=registered.id,
            object_type=ObjectType.PR,
            github_object_id=payloads.PR_ID,
            github_object_number=7,
            github_url="https://github.com/Canon-Regularis/Shannon-bot/pull/7",
            title="What the first one said",
            github_state="open",
            status=Status.NOT_REVIEWED,
            github_updated_at=as_utc(older.updated_at),
        )
        # The winner got as far as Discord, which is the only state that reaches the guard.
        item.discord_thread_id = 4242
        item.discord_message_id = 99
        await holder.flush()

        catching_up = asyncio.create_task(service.sync(newer))
        await blocked_on_a_row(db_sessionmaker, catching_up)

        await holder.commit()
        result = await catching_up

    assert result.outcome is SyncOutcome.SYNCED, "the newer delivery was thrown away"
    db_session.expire_all()
    stored = await db_session.scalar(select(TrackedItem))
    assert stored is not None and stored.github_updated_at is not None
    assert stored.title == "What it is really called"
    assert as_utc(stored.github_updated_at) == datetime(2026, 8, 10, 18, 0, 5, tzinfo=UTC)


async def test_two_syncs_of_one_item_do_not_share_the_discord_phase(
    registered: Repository,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    issue_event,
) -> None:
    """The Discord phase is the one part of a sync that nothing used to order.

    The row's lock settles what happens in the database and is let go at the commit, which comes
    before the first Discord call. Two syncs of one item could therefore be talking to Discord
    at the same time, in either order, and whichever finished last decided what the thread
    looked like however old its payload was: a superseded close was watched locking a thread the
    reopen beside it had just unlocked.

    Both payloads carry the same `updated_at` so that neither is turned away as stale and both
    reach Discord, which is what there has to be two of for this to prove anything.

    Nothing about the outcome is asserted, only that the two phases do not overlap. That is the
    property on its own, and it is the one every guard downstream is allowed to assume.
    """
    threads = _RecordsWhoIsInside()
    service = build_item_sync(db_sessionmaker, threads, IssuePolicy())
    await service.sync(issue_event("opened", updated_at="2026-08-01T10:00:00Z"))
    threads.inside.clear()

    await asyncio.gather(
        service.sync(issue_event("edited", title="one", updated_at="2026-08-01T11:00:00Z")),
        service.sync(issue_event("edited", title="two", updated_at="2026-08-01T11:00:00Z")),
    )

    assert threads.inside == ["in", "out", "in", "out"], (
        f"the two syncs were in Discord together: {threads.inside}"
    )


async def _create(store: TrackedItemStore) -> TrackedItem:
    return await store.get_or_create(
        repository_id=1,
        object_type=ObjectType.PR,
        github_object_id=payloads.PR_ID,
        github_object_number=7,
        github_url="https://github.com/Canon-Regularis/Shannon-bot/pull/7",
        title="Add the webhook endpoint",
        github_state="open",
        status=Status.NOT_REVIEWED,
    )


class _RecordsWhoIsInside(FakeThreadGateway):
    """Writes down when a sync enters the Discord phase and when it leaves it.

    The first one in holds the door open until the second joins it, so that an overlap happens
    if one is allowed to. A plain sleep was not enough: the other sync has a whole database
    round of its own to get through first, and it took longer than any sleep worth writing, so
    the two took turns on timing alone and the test passed with the lock taken out.

    The wait has to give up rather than hang, because when the lock is doing its job the second
    one is not coming: it is queued behind this one and cannot reach here until this returns.
    Giving up is therefore the passing case, and it costs the test that one second.
    """

    def __init__(self) -> None:
        super().__init__()
        self.inside: list[str] = []
        self._joined = asyncio.Event()
        self._entered = 0

    async def update(self, **kwargs) -> ThreadHandle:
        self.inside.append("in")
        self._entered += 1
        if self._entered > 1:
            self._joined.set()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._joined.wait(), timeout=1)
        handle = await super().update(**kwargs)
        self.inside.append("out")
        return handle
