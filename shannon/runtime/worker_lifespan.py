"""Startup and shutdown of a process that only works through the queue. Issue #215."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager
from typing import Protocol

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncEngine

from shannon.config import Settings
from shannon.db.session import build_probe_engine
from shannon.runtime.lifespan import (
    CLOSE_SECONDS,
    ClosesDown,
    Gateway,
    RunsDeliveries,
    gateway_ready,
    prove_the_database,
    wind_down,
)
from shannon.runtime.liveness import ProcessLiveness
from shannon.runtime.supervision import (
    ProcessTasks,
    Shutdown,
    ask_the_process_to_stop,
    safely,
    watch,
)


class WorkerParts(ClosesDown, Protocol):
    """What a worker process needs of the wiring, which is a small part of what is in it."""

    @property
    def engine(self) -> AsyncEngine: ...
    @property
    def workers(self) -> RunsDeliveries: ...


def build_worker_lifespan(
    bot: Gateway,
    container: WorkerParts,
    settings: Settings,
    halt: Callable[[], None] = ask_the_process_to_stop,
) -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:
    """Sign in to Discord, then work the queue, and stop both in the order the main process does.

    Nothing else is started: the poller, the flusher, the reminder sender and the set of logged
    threads all belong to the main process, and so does everything that arrives from outside.

    Either of the two ending stops the process, so that it is restarted. There is nothing left for
    it to do without its workers, and nothing they can do without Discord.
    """

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        await prove_the_database(container.engine)

        probes = build_probe_engine(container.engine)
        shutdown = Shutdown()
        token = settings.discord_token.get_secret_value()
        bot_task = watch("Discord client", bot.start(token), shutdown, halt)
        ready = gateway_ready(bot, bot_task)
        tasks = ProcessTasks(
            worker_task=watch(
                "delivery worker", container.workers.run_forever(ready), shutdown, halt
            ),
            bot_task=bot_task,
            poller_task=None,
            flusher_task=None,
            reminders_task=None,
        )
        try:
            app.state.liveness = ProcessLiveness(
                engine=probes, tasks=tasks, gateway_is_up=bot.gateway_is_up, role="worker"
            )
            yield
        finally:
            # Before anything stops, for the reason `lifespan._close` gives.
            shutdown.asked = True
            container.workers.stop()
            await wind_down(bot, container, settings, tasks)
            await safely("close the health probe engine", probes.dispose(), within=CLOSE_SECONDS)

    return lifespan
