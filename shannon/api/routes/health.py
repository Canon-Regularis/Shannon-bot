from __future__ import annotations

import logging
from typing import Literal, Protocol

from fastapi import APIRouter, Request, Response, status
from pydantic import BaseModel

from shannon.api.dependencies import SettingsDep

logger = logging.getLogger(__name__)

router = APIRouter(tags=["health"])


# Which kind of process answers: the one that does everything, or one that only works through the
# queue (`python -m shannon.worker`). Issue #215.
Role = Literal["main", "worker"]


class Liveness(Protocol):
    """What the process can say about itself from the outside.

    None from one of the last three means this kind of process does not run it, which is not the
    same as one that stopped.
    """

    @property
    def role(self) -> Role: ...

    async def database_reachable(self) -> bool: ...

    def worker_running(self) -> bool: ...

    def bot_connected(self) -> bool: ...

    def poller_running(self) -> bool | None: ...

    def flusher_running(self) -> bool | None: ...

    def reminders_running(self) -> bool | None: ...


class HealthResponse(BaseModel):
    healthy: bool
    database: bool
    worker: bool
    bot: bool
    # Null in a worker process, which runs none of the three.
    poller: bool | None
    flusher: bool | None
    reminders: bool | None
    role: Role
    # Which commit is answering: a change that was merged and never pulled reads from outside
    # exactly like a change that does not work.
    version: str


@router.get("/health", response_model=HealthResponse)
async def health(request: Request, response: Response, settings: SettingsDep) -> HealthResponse:
    """Whether this process is doing its job, not merely listening.

    A stopped worker or an unreachable database leaves the webhook route accepting deliveries and
    answering 200 to every one of them, with nothing behind it that will ever act on them.
    """
    build = settings.build

    # Read without a default: `create_app` always sets it, to None until the lifespan has built
    # the worker it reports on.
    liveness: Liveness | None = request.app.state.liveness
    if liveness is None:
        # Nothing was wired in, which is how the route-level tests run: listening is all that
        # can honestly be claimed.
        return HealthResponse(
            healthy=True,
            database=True,
            worker=True,
            bot=True,
            poller=True,
            flusher=True,
            reminders=True,
            role="main",
            version=build,
        )

    database = await liveness.database_reachable()
    worker = liveness.worker_running()
    bot = liveness.bot_connected()
    poller = liveness.poller_running()
    flusher = liveness.flusher_running()
    reminders = liveness.reminders_running()

    # The board, the flusher and the reminder sender are reported without being counted: webhooks
    # still arrive and threads are still written without them, so failing the check would have an
    # orchestrator restart a working process. None of the three has anything wired to halt the
    # process when it dies, which is why each is reported at all.
    healthy = database and worker and bot

    if not healthy:
        logger.warning("reporting unhealthy: database=%s worker=%s bot=%s", database, worker, bot)
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    else:
        # Only while the rest is working: in an unhealthy process these are consequences, not
        # more things to go and look at. Each its own line, so the log says which task went.
        if poller is False:
            logger.warning("the board is no longer being read, though everything else is working")
        if flusher is False:
            logger.warning(
                "captured conversations are no longer being published, though everything else "
                "is working"
            )
        if reminders is False:
            logger.warning("reminders are no longer being sent, though everything else is working")

    return HealthResponse(
        healthy=healthy,
        database=database,
        worker=worker,
        bot=bot,
        poller=poller,
        flusher=flusher,
        reminders=reminders,
        role=liveness.role,
        version=build,
    )
