from __future__ import annotations

from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

# What the background work holds when all of it is busy: `LETTING_GO_AT_ONCE` thread deletions
# and `TRANSCRIBING_AT_ONCE` transcriptions in `discord_bot.client`, then the project poller and the
# reminder sender at two apiece - `ItemLock.held` keeps a connection for the length of the block and
# the work inside it opens its own - the delivery worker at three, because a line about a merge
# stack is said while `StackLock.held` keeps one more, and the transcript flusher, which takes no
# lock, at one. Stated here as a literal because `db` is below `discord_bot`
# and may not read it; `test_the_pool_covers_what_holds_it` is what holds the two in step. Each
# further delivery worked on at once (`SHANNON_WORKER_CONCURRENCY`) adds three.
#
# Anyone raising a limit there has to raise this with it. Left unchanged, what runs out is the
# webhook endpoint, which is the one caller GitHub will not wait for.
DELIVERY_CONNECTIONS = 3
BACKGROUND_CONNECTIONS = 2 + 8 + 2 + 2 + DELIVERY_CONNECTIONS + 1

# Slash commands and webhook deliveries on top of that, neither bounded by anything here. A
# command that syncs takes two as well.
SPARE_CONNECTIONS = 10
BURST_CONNECTIONS = 10

# A process that only works through the queue has nothing else to hold one. Two on top of what its
# deliveries hold, for the hourly clear-out and a hand-back that has to be tried again. Issue #215.
WORKER_SPARE_CONNECTIONS = 2

# Under the ten seconds GitHub allows the endpoint, so a saturated pool answers 503 inside the
# budget rather than timing out. GitHub retries neither on its own, so the delivery waits for
# someone to press Redeliver on it. SQLAlchemy's own default is thirty.
POOL_TIMEOUT_SECONDS = 5.0

# A connection is not kept forever: an idle socket dropped by a NAT in between is reported to
# neither end, and the pre-ping that would discover it is itself what hangs on a dead one.
POOL_RECYCLE_SECONDS = 1800


# Said on every engine: an error from the database then names the statement and not what was in it.
# What a failed insert carried was whole Discord messages and one-time link states, printed by
# whoever logged the error and kept in `webhook_events.last_error`. Issue #216.
HIDE_WHAT_A_STATEMENT_CARRIED = True


def build_engine(database_url: str, *, echo: bool = False, deliveries: int = 1) -> AsyncEngine:
    """Build the engine, saying which setting is wrong when the URL will not parse.

    `deliveries` is how many are worked on at once, each with its own connections.

    SQLAlchemy's own message, "Could not parse SQLAlchemy URL from string ''", names nothing an
    operator can change; blank is usual, from `SHANNON_DATABASE_URL=` empty in a copied `.env`.
    """
    further = DELIVERY_CONNECTIONS * (deliveries - 1)
    return _pooled(
        database_url,
        echo=echo,
        size=BACKGROUND_CONNECTIONS + further + SPARE_CONNECTIONS,
        overflow=BURST_CONNECTIONS,
    )


def build_worker_engine(database_url: str, *, deliveries: int) -> AsyncEngine:
    """The engine of a process that only works through the queue. Issue #215.

    Small, because there can be several of these and one Postgres gives out a hundred connections
    in all.
    """
    return _pooled(
        database_url,
        size=DELIVERY_CONNECTIONS * deliveries,
        overflow=WORKER_SPARE_CONNECTIONS,
    )


def _pooled(database_url: str, *, size: int, overflow: int, echo: bool = False) -> AsyncEngine:
    try:
        return create_async_engine(
            database_url,
            echo=echo,
            pool_pre_ping=True,
            pool_size=size,
            max_overflow=overflow,
            pool_timeout=POOL_TIMEOUT_SECONDS,
            pool_recycle=POOL_RECYCLE_SECONDS,
            hide_parameters=HIDE_WHAT_A_STATEMENT_CARRIED,
        )
    except (ArgumentError, ValueError):
        # Neither repeated nor chained. A password with a colon in it is read as a port, and the
        # error about the port then quotes the rest of the password. Issue #216.
        raise ArgumentError(
            "SHANNON_DATABASE_URL is not a database URL. It should look like "
            "postgresql+asyncpg://user:password@host:5432/database"
        ) from None


def build_probe_engine(engine: AsyncEngine) -> AsyncEngine:
    """A second engine, for asking whether the database answers.

    A cancelled pre-ping has SQLAlchemy terminate the asyncpg connection, which opens a second
    socket for the cancel and waits on it unbounded: one health check stalled eleven minutes.
    """
    return create_async_engine(
        engine.url,
        poolclass=NullPool,
        pool_pre_ping=False,
        hide_parameters=HIDE_WHAT_A_STATEMENT_CARRIED,
    )


# When Postgres decides that a holder of the lead which has gone quiet is gone: ten seconds, then
# three probes five seconds apart. Only for a machine or a network that vanished, because a process
# that dies closes its socket. The server's own default is two hours, with no board read meanwhile.
# The last one, in milliseconds, is the same limit for an answer the holder never acknowledged:
# Linux sends no probes while one is outstanding, and would go on resending it for a quarter hour.
LEAD_KEEPALIVE = {
    "tcp_keepalives_idle": "10",
    "tcp_keepalives_interval": "5",
    "tcp_keepalives_count": "3",
    "tcp_user_timeout": "25000",
}


def build_lead_engine(engine: AsyncEngine) -> AsyncEngine:
    """An engine for the one connection that holds the lead over the project boards. Issue #214.

    Outside the pool, so the pool stays the size it is and no other caller can be handed the
    connection with the lock on it. Autocommit, because the lead is kept for as long as the process
    runs, and a transaction left open for that long would hold back vacuum.
    """
    return create_async_engine(
        engine.url,
        poolclass=NullPool,
        pool_pre_ping=False,
        isolation_level="AUTOCOMMIT",
        connect_args={"server_settings": LEAD_KEEPALIVE},
        hide_parameters=HIDE_WHAT_A_STATEMENT_CARRIED,
    )


def build_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Build the sessions every service and every integration test runs on (#268).

    `autoflush` is off so a write reaches the database only where a store flushes on purpose: to
    take a row lock now, to get a generated id back, or because a later query in the same
    transaction depends on it. Never as a side effect of a read.

    `expire_on_commit` is off because services read the rows they wrote after the commit, and an
    expired attribute would lazy load, which an async session cannot do.
    """
    return async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
