"""Every advisory-lock key space this project takes, in one place.

Postgres has one advisory-lock namespace per database, shared by everything that connects, so two
locks that happen to pick the same key serialise each other with nothing to say why. Each module
used to defend its own key with a comment naming the others, and those comments had already
drifted apart. A new lock adds its key space here. Issue #268.

Why the spaces in use cannot collide:

- The one-bigint form, `pg_advisory_xact_lock(key)`, is the guild id, and `hold_guild` is the only
  thing that takes it.
- The two-integer form, `pg_advisory_xact_lock(first, second)`, leads with one of the constants
  below. Postgres records the two forms apart (`objsubid` 1 and 2 in `pg_locks`), so no guild id
  can ever equal a two-integer key, whatever its value.
- `pg_try_advisory_lock(first, second)` is held by a session and not by a transaction, and shares
  its keys with the two-integer form. So it leads with a constant of its own like any other.
- Two-integer spaces stay apart from each other because each has its own first key, and
  `test_the_lock_spaces_never_share_a_key` holds them distinct.

Plain ints rather than an enum, so what is bound is exactly the value it always was and the locks
are the same locks they were before this module existed.
"""

from __future__ import annotations

import math
from typing import Final

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

# One writer at a time per tracked item, around a whole sync (`services.sync.one_at_a_time`).
ONE_ITEM_AT_A_TIME: Final = 8_531

# One writer at a time per GitHub account in the installation map (`stores.installations`).
ONE_ACCOUNT_AT_A_TIME: Final = 8_532

# One link at a time per project board (`services.boards`, through `hold_board`). Issue #308.
ONE_BOARD_AT_A_TIME: Final = 8_533

# One reconcile at a time per merge stack, and one at a time per repository for the chains made by
# hand (`services.sync.stacks`, through `hold_stack`). Issue #289.
ONE_STACK_AT_A_TIME: Final = 8_534

# One copy of the process reading the project boards (`db.poll_lead`). Issue #214.
ONE_BOARD_POLLER: Final = 8_535

# One worker at a time choosing deliveries to lease (`stores.webhook_events`). Issue #215.
ONE_LEASE_AT_A_TIME: Final = 8_536

# How long whoever is choosing may say nothing to Postgres, or leave an answer unread, before its
# transaction is ended and the queue is free again. Choosing is two statements and a commit, so only
# a process that froze or a machine that vanished part way comes near it, and without this it would
# hold up every worker until the server gave up on the connection: two hours, by default.
CHOOSING_GOES_QUIET_AFTER: Final = "5s"


async def hold_guild(session: AsyncSession, guild_id: int) -> None:
    """Hold the guild's link lock until this transaction ends.

    The one-bigint space, keyed on the guild id itself. A function rather than a constant because
    this space has no first key to name, and `UserLinkStore` takes it from two places.
    """
    await session.execute(select(func.pg_advisory_xact_lock(guild_id)))


async def hold_board(session: AsyncSession, *, owner: str, project_number: int) -> None:
    """Hold one board's link lock until this transaction ends. Issue #308.

    Two links of the same board from two servers each lock only their own repository's rows, so
    without this neither sees the other's uncommitted row and both are told the board is theirs.

    Keyed on the owner the board is read under, lowercased, with its number: GitHub keeps board
    numbers per account and its logins ignore case, which is how `RepositoryStore.mirroring`
    compares them too, so `acme` #3 and `ACME` #3 are one key. Hashed to fit the second integer.
    Two unrelated boards that hash alike only wait for each other for one transaction.
    """
    key = f"{owner.lower()}#{project_number}"
    await session.execute(
        select(func.pg_advisory_xact_lock(ONE_BOARD_AT_A_TIME, func.hashtext(key)))
    )


async def hold_stack(
    session: AsyncSession, *, repository_id: int, key: str, wait_seconds: float
) -> None:
    """Hold one merge stack until this transaction ends, waiting no longer than given. Issue #289.

    The reconcile reads the stored layers, asks GitHub for the stack, says what changed and then
    writes it down. Two of those running at once for one stack could each say what their own
    answer showed and keep whichever wrote last, so the second waits for the first. A repository's
    chains share one key, taken on every lifecycle delivery of a pull request in it: those are
    worked out from the rows, and the key is let go of while GitHub is asked about one (#347).

    Keyed on the repository row and the stack's key there, hashed to fit the second integer: two
    stacks that hash alike only take turns. The wait is bounded here, in the database, for the
    reason `ItemLock` gives: cancelling a task parked in `pg_advisory_xact_lock` has asyncpg wait
    on a second socket with nothing bounding it. A wait cut short raises the driver's lock-not-
    available error, which the caller turns into its own.

    `set_config(..., true)` scopes the deadline to this transaction, so it goes back with the
    connection and no later borrower inherits it. Rounded up to a whole millisecond and never
    below one, because Postgres reads `0` as no limit at all.
    """
    milliseconds = max(1, math.ceil(wait_seconds * 1000))
    await session.execute(select(func.set_config("lock_timeout", f"{milliseconds}ms", True)))
    await session.execute(
        select(
            func.pg_advisory_xact_lock(ONE_STACK_AT_A_TIME, func.hashtext(f"{repository_id}#{key}"))
        )
    )


async def hold_the_queue(session: AsyncSession) -> None:
    """Be the only one choosing deliveries to lease until this transaction ends. Issue #215.

    Which deliveries may be leased depends on which ones other workers hold, and two workers
    choosing at once cannot see what the other is taking: each could lease one of two deliveries
    about the same item. Taken in a statement of its own, before the lease, because a statement
    sees the table as it was when it began: one that waited here itself would then choose from
    what was there before the wait.
    """
    await session.execute(
        select(
            func.set_config("idle_in_transaction_session_timeout", CHOOSING_GOES_QUIET_AFTER, True),
            # The first is silence between two statements. This one is an answer nobody reads: a
            # batch of large bodies does not fit the socket, and sending it is not being idle.
            func.set_config("tcp_user_timeout", CHOOSING_GOES_QUIET_AFTER, True),
            func.pg_advisory_xact_lock(ONE_LEASE_AT_A_TIME, 0),
        )
    )


async def try_to_lead_the_poll(connection: AsyncConnection) -> bool:
    """Take the lead over the project boards for this session, or answer False at once. Issue #214.

    The one lock here that outlives its transaction, so it goes only with the session: the caller
    owns the connection and closes it to let go. `PollLead` is that caller, and the only one. There
    is one poller per database, so the second key says nothing and is always 0.
    """
    held = await connection.scalar(select(func.pg_try_advisory_lock(ONE_BOARD_POLLER, 0)))
    return bool(held)
