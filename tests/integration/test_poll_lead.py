"""The lock that says which copy reads the project boards, on a real Postgres. Issue #214.

Two `PollLead`s on one database stand in for two copies of the process: each has a connection of
its own, which is all Postgres knows two copies apart by.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Coroutine
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from shannon.db.locks import ONE_BOARD_POLLER
from shannon.db.poll_lead import ANSWER_SECONDS, GOODBYE_SECONDS, PollLead
from shannon.db.session import LEAD_KEEPALIVE, build_lead_engine
from tests.support.proxy import FreezingProxy, freezing_proxy

pytestmark = pytest.mark.integration

# How long a database that is frozen from the start is waited for. Too short for one that has to
# answer first: a loaded machine can take longer than this to open a connection.
A_MOMENT = 1.0


async def holders(engine: AsyncEngine) -> list[int]:
    """The database sessions that hold the lead, asked of Postgres and not of the copies."""
    async with engine.connect() as connection:
        rows = await connection.scalars(
            text(
                "SELECT pid FROM pg_locks WHERE locktype = 'advisory' AND classid = :first "
                "AND objid = 0 AND objsubid = 2 AND granted "
                "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
            ),
            {"first": ONE_BOARD_POLLER},
        )
        return list(rows)


async def nobody_leads(engine: AsyncEngine) -> None:
    """Wait for Postgres to notice a session that has gone, which it does a moment later."""
    async with asyncio.timeout(10):
        while await holders(engine):
            await asyncio.sleep(0.01)


async def kill(engine: AsyncEngine, pid: int) -> None:
    async with engine.connect() as connection:
        await connection.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
    await nobody_leads(engine)


@pytest.fixture
async def ours(db_engine: AsyncEngine) -> AsyncIterator[PollLead]:
    lead = PollLead(db_engine)
    yield lead
    await lead.aclose()
    await nobody_leads(db_engine)


@pytest.fixture
async def theirs(ours: PollLead, db_engine: AsyncEngine) -> AsyncIterator[PollLead]:
    lead = PollLead(db_engine)
    yield lead
    await lead.aclose()


@pytest.fixture
async def proxy(db_engine: AsyncEngine) -> AsyncIterator[FreezingProxy]:
    url = db_engine.url
    async with freezing_proxy(url.host or "localhost", url.port or 5432) as running:
        yield running
    # A frozen proxy keeps its own half open until now, and the lead with it. So a test that also
    # uses `ours` names this fixture first, to have `ours` let go before it.
    await nobody_leads(db_engine)


def through(proxy: FreezingProxy, engine: AsyncEngine) -> AsyncEngine:
    return create_async_engine(
        engine.url.set(host="127.0.0.1", port=proxy.port), poolclass=NullPool
    )


async def cancelled_while_waiting(question: Coroutine[Any, Any, bool]) -> None:
    """Cancel a question a frozen database will not answer, and see it end in time."""
    asking = asyncio.create_task(question)
    await asyncio.sleep(0.2)
    asking.cancel()
    async with asyncio.timeout(GOODBYE_SECONDS + 1):
        with pytest.raises(asyncio.CancelledError):
            await asking


class TestWhoHasIt:
    async def test_two_that_ask_together_are_answered_differently(
        self, ours: PollLead, theirs: PollLead, db_engine: AsyncEngine
    ) -> None:
        answers = await asyncio.gather(ours.take(), theirs.take())

        assert sorted(answers) == [False, True]
        assert len(await holders(db_engine)) == 1

    async def test_the_one_that_has_it_keeps_it(self, ours: PollLead, theirs: PollLead) -> None:
        assert await ours.take() is True

        assert [await theirs.take(), await ours.take(), await theirs.take()] == [False, True, False]
        assert (await ours.still_held(), await theirs.still_held()) == (True, False)

    async def test_nobody_has_it_before_asking(self, ours: PollLead) -> None:
        assert await ours.still_held() is False

    async def test_given_back_it_is_free_at_once_however_often_it_was_asked_for(
        self, ours: PollLead, theirs: PollLead, db_engine: AsyncEngine
    ) -> None:
        """Letting go closes the session, and that frees the lock however often it was taken."""
        await ours.take()
        await ours.take()

        await ours.give_back()
        await nobody_leads(db_engine)

        assert await ours.still_held() is False
        assert await theirs.take() is True

    async def test_giving_back_what_was_never_taken_is_nothing(self, ours: PollLead) -> None:
        await ours.give_back()
        await ours.give_back()

    async def test_it_can_be_taken_again_after_it_was_given_back(self, ours: PollLead) -> None:
        await ours.take()
        await ours.give_back()

        assert await ours.take() is True

    async def test_standing_by_opens_one_connection_and_not_one_per_try(
        self, proxy: FreezingProxy, ours: PollLead, db_engine: AsyncEngine
    ) -> None:
        await ours.take()
        standing_by = PollLead(through(proxy, db_engine))

        assert [await standing_by.take() for _ in range(3)] == [False, False, False]
        assert proxy.opened == 1
        await standing_by.aclose()


class TestLosingIt:
    async def test_a_session_that_died_has_lost_it_and_says_so(
        self,
        ours: PollLead,
        theirs: PollLead,
        db_engine: AsyncEngine,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        await ours.take()
        await kill(db_engine, (await holders(db_engine))[0])
        assert await theirs.take() is True

        with caplog.at_level(logging.WARNING, logger="shannon.db.poll_lead"):
            assert await ours.still_held() is False

        assert "lost the database connection that holds the lead" in caplog.text
        assert await ours.take() is False, "both copies lead"

    async def test_a_session_that_died_is_replaced_where_nobody_else_took_over(
        self, ours: PollLead, db_engine: AsyncEngine, caplog: pytest.LogCaptureFixture
    ) -> None:
        """And said, once, or the log would end on the warning that the lead was lost."""
        with caplog.at_level(logging.INFO, logger="shannon.db.poll_lead"):
            await ours.take()
            (before,) = await holders(db_engine)
            await kill(db_engine, before)

            assert await ours.take() is True
            assert await ours.take() is True

        assert await holders(db_engine) != [before]
        assert caplog.text.count("this copy leads the project boards again") == 1

    async def test_a_database_that_goes_quiet_counts_as_lost_in_time(
        self, proxy: FreezingProxy, db_engine: AsyncEngine
    ) -> None:
        """A socket that stays open and answers nothing. Cancelling the question would have the
        driver open a second one for the cancel and wait on that with no limit."""
        lead = PollLead(through(proxy, db_engine))
        assert await lead.take() is True
        proxy.freeze()

        async with asyncio.timeout(ANSWER_SECONDS + GOODBYE_SECONDS + 1):
            assert await lead.still_held() is False

    async def test_a_database_that_never_answers_ends_the_attempt_in_time(
        self, proxy: FreezingProxy, db_engine: AsyncEngine
    ) -> None:
        lead = PollLead(through(proxy, db_engine), answers_within=A_MOMENT)
        proxy.freeze()

        async with asyncio.timeout(A_MOMENT + GOODBYE_SECONDS + 1):
            with pytest.raises(TimeoutError, match="did not answer within"):
                await lead.take()

        assert await lead.still_held() is False

    async def test_giving_it_back_to_a_database_gone_quiet_ends_in_time(
        self, proxy: FreezingProxy, db_engine: AsyncEngine
    ) -> None:
        lead = PollLead(through(proxy, db_engine), answers_within=30)
        assert await lead.take() is True
        proxy.freeze()

        async with asyncio.timeout(GOODBYE_SECONDS + 1):
            await lead.give_back()

        assert await lead.still_held() is False

    async def test_a_holder_cancelled_while_asking_keeps_no_lead(
        self, proxy: FreezingProxy, db_engine: AsyncEngine
    ) -> None:
        """A cancelled task that kept the lock is why every other lock here goes with its
        transaction. This one goes with its connection, so the cancel has to close that."""
        lead = PollLead(through(proxy, db_engine), answers_within=30)
        assert await lead.take() is True
        proxy.freeze()

        await cancelled_while_waiting(lead.still_held())

        assert await lead.still_held() is False

    async def test_a_copy_standing_by_cancelled_while_asking_can_ask_again(
        self, proxy: FreezingProxy, ours: PollLead, db_engine: AsyncEngine
    ) -> None:
        """On a new connection: the old one was cut under the question."""
        await ours.take()
        lead = PollLead(through(proxy, db_engine), answers_within=30)
        assert await lead.take() is False
        proxy.freeze()

        await cancelled_while_waiting(lead.take())
        proxy.thaw()

        assert await lead.take() is False
        assert proxy.opened == 2
        await lead.aclose()

    async def test_a_copy_cancelled_while_connecting_can_ask_again(
        self, proxy: FreezingProxy, db_engine: AsyncEngine
    ) -> None:
        lead = PollLead(through(proxy, db_engine), answers_within=30)
        proxy.freeze()

        await cancelled_while_waiting(lead.take())
        proxy.thaw()

        assert await lead.take() is True
        await lead.aclose()


async def test_the_session_that_leads_is_in_no_transaction(
    ours: PollLead, db_engine: AsyncEngine
) -> None:
    """It lasts as long as the process does, and a transaction that long holds back vacuum."""
    await ours.take()
    (pid,) = await holders(db_engine)

    async with db_engine.connect() as connection:
        state = await connection.scalar(
            text("SELECT state FROM pg_stat_activity WHERE pid = :pid"), {"pid": pid}
        )

    assert state == "idle"


async def test_postgres_is_told_to_notice_a_holder_that_vanished(db_engine: AsyncEngine) -> None:
    """Half a minute and not the two hours it waits by default, with no board read meanwhile."""
    async with build_lead_engine(db_engine).connect() as connection:
        told = {
            name: await connection.scalar(text("SELECT current_setting(:name)"), {"name": name})
            for name in LEAD_KEEPALIVE
        }
        server = await connection.scalar(text("SELECT version()"))

    # A server on a Mac has no such limit to set, and answers 0 whatever it is told. The CI's Nix
    # job runs one; what Shannon is deployed on is Linux.
    wanted = LEAD_KEEPALIVE | ({"tcp_user_timeout": "0"} if "darwin" in str(server) else {})
    assert told == wanted
    probes = int(told["tcp_keepalives_interval"]) * int(told["tcp_keepalives_count"])
    limit = int(told["tcp_keepalives_idle"]) + probes
    assert limit <= 30
    assert int(LEAD_KEEPALIVE["tcp_user_timeout"]) == limit * 1000
