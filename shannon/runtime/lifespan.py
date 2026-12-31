"""Startup and shutdown, in the order they have to happen."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager
from typing import Protocol

from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from shannon.config import Settings
from shannon.db.session import build_probe_engine
from shannon.runtime.liveness import ProcessLiveness
from shannon.runtime.supervision import (
    ProcessTasks,
    Shutdown,
    ask_the_process_to_stop,
    cancel,
    safely,
    stop,
    watch,
    why,
)
from shannon.services.stopping import ReadyCheck
from shannon.services.verification import GitHubIdentityVerification

logger = logging.getLogger(__name__)

# Long enough for a cold connection and a first query on a loaded server, short enough that an
# orchestrator sees a process that failed to start rather than one that never answers.
STARTUP_CHECK_SECONDS = 15.0

# How long the loops still running once every grace is over are given to unwind, all together
# (#272). Above the ten seconds a cancelled loop may wait for a thread Discord has been asked for
# (`CLAIM_GRACE_SECONDS`), and a test holds it there. A loop still running after it is named and
# left, never cancelled again, and runs on only while the closes after it do: in a container
# started with an init the process ends as soon as shutdown does, so a hand-back not finished by
# then is lost and its rows wait out the lease.
CANCEL_GRACE_SECONDS = 12.0

# How long each thing is given to close: the Discord client, the bot's task, then the container
# (#272). Each closes at once while what is at the other end answers, so this is what a peer gone
# quiet can cost. Without it discord.py waits thirty seconds for the far end of the websocket, and
# a pooled connection to a dead database for as long as the kernel retries. On a halt no
# orchestrator is counting, and a close that never ends is a process that is never restarted.
CLOSE_SECONDS = 5.0


class ClosesDown(Protocol):
    """The wiring once every loop is over: one thing left to close."""

    async def aclose(self) -> None: ...


class ProcessParts(ClosesDown, Protocol):
    """What owning the process needs of the wiring, and nothing else.

    Container satisfies this by shape, so starting and stopping does not depend on the
    composition root.
    """

    # A mutable protocol member is invariant, so `Container.conversations: ConversationLog` would
    # be refused where the narrower `ReloadsConversations` is asked for; hence read-only.
    @property
    def engine(self) -> AsyncEngine: ...
    @property
    def workers(self) -> RunsDeliveries: ...
    @property
    def poller(self) -> PollsABoard: ...
    @property
    def conversations(self) -> ReloadsConversations: ...
    @property
    def flusher(self) -> FlushesTranscripts: ...
    @property
    def reminders(self) -> SendsReminders: ...
    @property
    def verification(self) -> GitHubIdentityVerification | None: ...


class RunsDeliveries(Protocol):
    """The delivery workers as the lifespan sees them: one thing to start and to stop."""

    async def run_forever(self, wait_for_ready: ReadyCheck | None = None) -> None: ...

    def stop(self) -> None: ...


class PollsABoard(Protocol):
    """The project poller as the lifespan sees it.

    GitHub sends no project webhook for a personal account, so a board is polled by a second
    long-lived task rather than handled behind the queue.
    """

    @property
    def enabled(self) -> bool: ...

    async def run_forever(self) -> None: ...

    def stop(self) -> None: ...


class ReloadsConversations(Protocol):
    """Filling the set of threads being captured."""

    async def reload(self) -> None: ...


class FlushesTranscripts(Protocol):
    """The transcript flusher as the lifespan sees it.

    Unlike polling, which a replica can have switched off, publishing a conversation is on in
    every deployment, so there is no `enabled` flag to branch on.
    """

    async def run_forever(self) -> None: ...

    def stop(self) -> None: ...


class SendsReminders(Protocol):
    """The reminder sender as the lifespan sees it. Issue #229.

    Handed the gateway's readiness the way the worker is: a reminder goes to Discord and nowhere
    else, so there is nothing for it to do before the connection is up.
    """

    async def run_forever(self, wait_for_ready: ReadyCheck) -> None: ...

    def stop(self) -> None: ...


class Gateway(Protocol):
    """The Discord connection as this process uses it.

    Named here rather than importing the client, so starting and stopping the process does not
    depend on discord.py.
    """

    async def start(self, token: str) -> None: ...

    async def wait_until_ready(self) -> None: ...

    def gateway_is_up(self) -> bool:
        """Whether Discord can be reached right now, which discord.py's own `is_ready` is not.

        That reports whether the cache has ever been filled: it is set once and cleared only by
        `close`, so a connection that came up and later died still reads as ready.
        """
        ...

    async def close(self) -> None: ...


async def require_database(engine: AsyncEngine) -> None:
    """Prove the database answers and has been migrated before the port opens.

    Building an engine connects to nothing, so without this a wrong password or an unmigrated
    database still reaches "startup complete" and passes a health check while every delivery
    fails behind it. Deadlined because asyncpg's sixty seconds bound the handshake and not the
    query, and uvicorn opens no listening socket until startup returns: a server that accepts the
    connection and then goes quiet would leave the process unable to serve or to be stopped.
    """
    async with asyncio.timeout(STARTUP_CHECK_SECONDS), engine.connect() as connection:
        # Proves migrations have been applied at least once, not that they are at head: checking
        # head would mean loading the Alembic environment into the running app.
        await connection.execute(text("SELECT 1 FROM alembic_version LIMIT 1"))


async def prove_the_database(engine: AsyncEngine) -> None:
    """`require_database`, saying what to look at when it does not."""
    try:
        await require_database(engine)
    except Exception as error:
        logger.error(
            "cannot reach the database, or it has never been migrated: %s. "
            "Check SHANNON_DATABASE_URL and run `alembic upgrade head`.",
            why(error),
        )
        raise


def gateway_ready(bot: Gateway, bot_task: asyncio.Task[None]) -> ReadyCheck:
    """Wait for the gateway, and give up if the bot stops trying to reach it.

    `wait_until_ready` waits on an event only ever set once a connection succeeds, so a bad token
    leaves it waiting for the rest of the process's life while the endpoint goes on accepting
    deliveries that no worker ever leases.
    """

    async def connected() -> None:
        ready = asyncio.ensure_future(bot.wait_until_ready())
        try:
            await asyncio.wait({ready, bot_task}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            ready.cancel()

        if bot_task.done():
            raise RuntimeError("the Discord bot stopped before it ever connected")

        # The wait can fail as well as end, and a failure nobody reads would pass for a
        # connection (#272).
        ready.result()

    return connected


async def _load_conversations(conversations: ReloadsConversations) -> None:
    """Fill the set of threads being captured, or say that this is the step that failed.

    Deadlined like `require_database`, and for its reason: a lock held on this one table passes
    that check and then leaves a process that cannot serve or be stopped. No strict bound is meant,
    because a session closing after the deadline can overrun it (#272).
    """
    try:
        async with asyncio.timeout(STARTUP_CHECK_SECONDS):
            await conversations.reload()
    except Exception as error:
        logger.error("could not load which conversations are being logged: %s", why(error))
        raise


async def _start(
    bot: Gateway,
    container: ProcessParts,
    settings: Settings,
    shutdown: Shutdown,
    halt: Callable[[], None],
) -> ProcessTasks:
    """Bring up the gateway, then the worker and the loops beside it.

    The worker waits for the gateway rather than racing it: acting on a delivery before Discord
    is connected only wastes an attempt.

    Only the bot and the worker pass `halt`. A process whose poller, flusher or reminder sender
    died still mirrors everything the webhooks bring it, and what the flusher has not published or
    the sender not sent waits in its table until a process with a working one picks it up.
    """
    bot_task: asyncio.Task[None] | None = None
    ready: ReadyCheck | None = None

    # Before the gateway, not after: a message cannot arrive before the connection is up, so this
    # is the last moment the set can be filled without a race. A conversation left out is one
    # armed in the database and captured by nothing.
    await _load_conversations(container.conversations)

    token = settings.discord_token.get_secret_value()
    if token:
        # discord.py reconnects on its own, so this task ending at all means it gave up. The
        # worker waits for the gateway only once, at the start, so a connection lost after that
        # leaves it leasing deliveries that all fail.
        bot_task = watch("Discord bot", bot.start(token), shutdown, halt)
        ready = gateway_ready(bot, bot_task)
    else:
        logger.warning("SHANNON_DISCORD_TOKEN is not set, running without the bot")

    worker_task = watch("delivery worker", container.workers.run_forever(ready), shutdown, halt)
    flusher_task = watch("transcript flusher", container.flusher.run_forever(), shutdown)

    # Starting a task that returns at once would have the done callback report the poller as
    # stopped, on every boot, wherever SHANNON_POLL_BOARDS is off.
    poller_task: asyncio.Task[None] | None = None
    if container.poller.enabled:
        poller_task = watch("project poller", container.poller.run_forever(), shutdown)

    # Only where there is a gateway: without one a sender would wait for a connection that never
    # comes, and a reminder has nowhere else to go.
    reminders_task: asyncio.Task[None] | None = None
    if ready is not None:
        reminders_task = watch("reminder sender", container.reminders.run_forever(ready), shutdown)

    return ProcessTasks(
        worker_task=worker_task,
        bot_task=bot_task,
        poller_task=poller_task,
        flusher_task=flusher_task,
        reminders_task=reminders_task,
    )


async def _close(
    bot: Gateway,
    container: ProcessParts,
    settings: Settings,
    shutdown: Shutdown,
    tasks: ProcessTasks,
) -> None:
    """Stop everything, in the order it depends on each other, within a time that adds up.

    Every wait here has a limit and `stop_grace_period` is above their sum, which a test holds. A
    cancel of the task running this is not swallowed: it ends the shutdown where it stands.
    """
    # Set before anything stops, so the done callbacks can tell a task that failed from one that
    # was told to finish.
    shutdown.asked = True

    # Asked to stop rather than cancelled, and all of them before any is waited for. The delivery
    # in hand finishes and the rest of the batch goes back on the queue instead of sitting locked
    # for the whole lease. A comment half sent may land with nothing recording that it did, and the
    # batch would then publish twice. A reminder cut off between Discord taking it and its row
    # going is sent a second time once the claim lapses.
    container.workers.stop()
    container.poller.stop()
    container.flusher.stop()
    container.reminders.stop()
    await wind_down(bot, container, settings, tasks)


async def wind_down(
    bot: Gateway, container: ClosesDown, settings: Settings, tasks: ProcessTasks
) -> None:
    """Wait for the loops, which have been asked to stop, then close what they were using."""
    # Before the gateway closes, since what they are finishing may still have to reach it.
    await stop(
        tasks.loops(),
        grace=settings.worker_shutdown_grace_seconds,
        cancel_within=CANCEL_GRACE_SECONDS,
    )
    if tasks.bot_task is not None:
        await safely("close the Discord client", bot.close(), within=CLOSE_SECONDS)
        await cancel([tasks.bot_task], within=CLOSE_SECONDS)
    await safely("close the container", container.aclose(), within=CLOSE_SECONDS)


def build_lifespan(
    bot: Gateway,
    container: ProcessParts,
    settings: Settings,
    halt: Callable[[], None] = ask_the_process_to_stop,
) -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:
    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        await prove_the_database(container.engine)

        probes = build_probe_engine(container.engine)
        # The OAuth routes read this off app state: they are entered from outside the process
        # rather than called by anything inside it.
        app.state.verification = container.verification

        shutdown = Shutdown()
        tasks = await _start(bot, container, settings, shutdown, halt)
        try:
            # /health reads this: a dead worker leaves the endpoint answering 200 to deliveries
            # nothing will act on. `gateway_is_up` is safe at any point in a client's life: it
            # reads a flag the client keeps from its own connect and disconnect events, and
            # discord.py's `is_ready` behind it checks the sentinel before the event.
            app.state.liveness = ProcessLiveness(
                engine=probes, tasks=tasks, gateway_is_up=bot.gateway_is_up
            )
            yield
        finally:
            await _close(bot, container, settings, shutdown, tasks)
            # Not in the budget: this engine keeps no connections, so there is nothing to close
            # that could take any of the time it is allowed.
            await safely("close the health probe engine", probes.dispose(), within=CLOSE_SECONDS)

    return lifespan
