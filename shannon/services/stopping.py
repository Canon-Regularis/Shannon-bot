"""How a long-lived loop is asked to stop, and how its waits notice.

The delivery worker, the board poller, the transcript flusher and the reminder sender each wait:
for Discord, or for their next pass. A stop has to end either wait at once. Each loop kept its own
copy of this, and the copies drifted (#272), so there is one now.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from enum import Enum, auto

# What the lifespan hands over to wait for Discord.
ReadyCheck = Callable[[], Awaitable[None]]


class Readiness(Enum):
    """How a wait for Discord ended."""

    READY = auto()
    STOPPED = auto()
    TIMED_OUT = auto()


class StopSignal:
    """A stop, published as something waitable.

    A flag alone is not enough: a wait for Discord or for the next pass reaches no check until it
    is over.
    """

    def __init__(self) -> None:
        self._stopped = asyncio.Event()

    def stop(self) -> None:
        self._stopped.set()

    @property
    def requested(self) -> bool:
        return self._stopped.is_set()

    async def sleep(self, seconds: float) -> None:
        """Sleep, or wake at once if a stop arrives.

        Waiting on the sleep alone spends the shutdown grace on an idle loop, and a wait longer
        than the grace has the loop cancelled and reported as one that would not stop (#272).
        """
        with suppress(TimeoutError):
            await asyncio.wait_for(self._stopped.wait(), timeout=seconds)

    async def until_ready(self, ready: ReadyCheck, *, timeout: float | None = None) -> Readiness:
        """Wait for `ready`, and give up the moment a stop is asked for instead.

        Waiting on the gateway alone leaves the stop unnoticed until the shutdown grace runs out.
        With no `timeout` this waits for as long as it takes. An error from `ready` is raised,
        since a bot that stopped before connecting is a failure.
        """
        ready_task = asyncio.ensure_future(ready())
        stopped = asyncio.ensure_future(self._stopped.wait())
        try:
            await asyncio.wait(
                {ready_task, stopped}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
            )
            if not ready_task.done() and not stopped.done():
                return Readiness.TIMED_OUT
        finally:
            stopped.cancel()
            if not ready_task.done():
                ready_task.cancel()

        # Checked before the flag, so a gateway that failed is reported rather than read as an
        # ordinary stop when both finish together.
        if (
            ready_task.done()
            and not ready_task.cancelled()
            and (failed := ready_task.exception()) is not None
        ):
            raise failed
        return Readiness.STOPPED if self.requested else Readiness.READY
