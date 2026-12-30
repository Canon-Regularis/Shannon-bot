"""Which copy of this process reads the project boards. Issue #214.

Two pollers racing on one card can each undo the other's finished move. So the copies agree on one
through a lock in the database they already share, and the others stand by until it is free.

The lock is held by a database SESSION, unlike every other lock here, because the lead is kept for
as long as the process runs and no transaction may stay open for that long. `ItemLock` says why a
session lock on a pooled connection is dangerous: a cancelled task can hand the connection back
with the lock still on it. So this has a connection of its own, outside the pool, and letting go of
the lead is closing that connection.

That is also what frees the lead when its holder dies: Postgres lets go of it with the session. It
needs a direct connection to Postgres. A pooler that hands one session to several clients, such as
PgBouncer in transaction mode, would break it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any, Protocol, cast

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from shannon.db.locks import try_to_lead_the_poll
from shannon.db.session import build_lead_engine

logger = logging.getLogger(__name__)

# How long the database is given to answer a question about the lead. A holder that cannot ask
# cannot know it still holds it, so past this the lead counts as lost.
ANSWER_SECONDS = 5.0

# How long the goodbye may take when the lead is given back. Short, because it runs after a poller
# that was cancelled has finished its last card, inside `CANCEL_GRACE_SECONDS`, and because cutting
# the connection instead frees the lead just as well.
GOODBYE_SECONDS = 1.0


@dataclass(frozen=True, slots=True)
class _Line:
    """The connection, and the driver's own half of it.

    Both, because SQLAlchemy refuses to hand the second one out once it knows the connection is
    broken, which is just when it is needed.
    """

    connection: AsyncConnection
    driver: _Terminates

    @classmethod
    async def open(cls, engine: AsyncEngine) -> _Line:
        connection = await engine.connect()
        raw = await connection.get_raw_connection()
        return cls(connection, cast(_Terminates, raw.driver_connection))


class _Terminates(Protocol):
    """What this needs of an asyncpg connection: dropping the socket at once, without a word.
    Postgres sees it close and lets go of the lock."""

    def terminate(self) -> None: ...


class PollLead:
    """The lead over the project boards, as one copy sees it. Used by one task at a time."""

    def __init__(self, engine: AsyncEngine, *, answers_within: float = ANSWER_SECONDS) -> None:
        self._engine = build_lead_engine(engine)
        self._answers_within = answers_within
        # Kept while standing by as well, so asking again costs a query and not a new connection.
        self._line: _Line | None = None
        self._held = False

    async def take(self) -> bool:
        """Whether this copy has the lead, taking it where it is free. Never waits for it.

        Raises where the database cannot be asked, as every other read of a pass does.
        """
        had_it = self._held
        if await self.still_held():
            return True
        try:
            line = self._line
            if line is None:
                line = await _within(self._answers_within, self._dial())
            self._held = await self._ask(line, try_to_lead_the_poll(line.connection))
        except BaseException:
            await self._hang_up(politely=False)
            raise
        if had_it and self._held:
            # The answer to the warning `still_held` has just logged. `BoardLead` says who leads
            # only when that changes, and here it has not.
            logger.info("this copy leads the project boards again")
        return self._held

    async def still_held(self) -> bool:
        """Whether the lead this copy took is still its own.

        The lock lasts exactly as long as the session, so a session that answers still has it.
        """
        if self._line is None or not self._held:
            return False
        try:
            await self._ask(self._line, self._line.connection.execute(text("SELECT 1")))
        except Exception as error:
            logger.warning(
                "lost the database connection that holds the lead over the project boards, so this "
                "copy stands for it again: %s",
                # The first line of it: SQLAlchemy puts the statement and a link under that.
                next(iter(str(error).splitlines()), type(error).__name__),
            )
            await self._hang_up(politely=False)
            return False
        except BaseException:
            await self._hang_up(politely=False)
            raise
        return True

    async def give_back(self) -> None:
        """Let go of the lead, so that another copy can take it at once. Never raises."""
        await self._hang_up(politely=True)

    async def aclose(self) -> None:
        """What the container calls on everything it opened."""
        await self.give_back()

    async def _dial(self) -> _Line:
        """Kept from in here, and not by the caller, so a connection that opened in the moment its
        caller was cancelled is still found and closed."""
        self._line = await _Line.open(self._engine)
        return self._line

    async def _ask[T](self, line: _Line, question: Coroutine[Any, Any, T]) -> T:
        return await _within(self._answers_within, question, or_else=line.driver.terminate)

    async def _hang_up(self, *, politely: bool) -> None:
        """Close the connection, and the lead goes with it. Cut rather than closed where the
        database has stopped answering, or takes too long over the goodbye."""
        line, self._line, self._held = self._line, None, False
        if line is None:
            return
        if not politely:
            line.driver.terminate()
        with contextlib.suppress(Exception):
            await _within(GOODBYE_SECONDS, line.connection.close(), or_else=line.driver.terminate)


async def _within[T](
    seconds: float, work: Coroutine[Any, Any, T], *, or_else: Callable[[], object] | None = None
) -> T:
    """Do one thing on the connection, in the time it is given.

    Watched from outside rather than run under `asyncio.timeout`. Cancelling a query has asyncpg
    open a second socket for the cancel and wait on it with nothing bounding it, see
    `build_probe_engine`. So a query that runs out of time has its connection cut under it by
    `or_else`, and is not waited for. Without an `or_else` the work itself is cancelled.
    """
    step = asyncio.create_task(work)
    # Read whoever is left to hear it: unread, a failure would reach the log a second time.
    step.add_done_callback(lambda ended: ended.cancelled() or ended.exception())
    try:
        await asyncio.wait({step}, timeout=seconds)
    finally:
        if not step.done():
            (or_else or step.cancel)()
    if not step.done():
        raise TimeoutError(f"the database did not answer within {seconds}s")
    return step.result()
