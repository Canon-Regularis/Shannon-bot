"""Several delivery workers in one process, started and stopped as one. Issue #215."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from datetime import timedelta

from shannon.logs import bound
from shannon.services.delivery.worker import DeliveryWorker, discord_answered
from shannon.services.stopping import ReadyCheck, StopSignal

logger = logging.getLogger(__name__)


class DeliveryWorkers:
    """The delivery workers of this process, behind the two calls that start and stop one.

    They share nothing but the queue, which is what keeps the deliveries about one item in order
    between them. One task to whoever runs this, so a stop waits for all of them in the time it
    takes to wait for one.
    """

    def __init__(
        self,
        workers: Sequence[DeliveryWorker],
        *,
        gateway_wait: timedelta | None,
        process: str = "main",
    ) -> None:
        """`process` is what the log calls this process, with each worker's number behind it."""
        self._workers = tuple(workers)
        self._process = process
        self._gateway_wait = gateway_wait
        self._stop = StopSignal()

    def stop(self) -> None:
        """Ask every worker to finish the delivery it is on and come back."""
        self._stop.stop()
        for worker in self._workers:
            worker.stop()

    async def run_forever(self, wait_for_ready: ReadyCheck | None = None) -> None:
        """Work the queue with all of them until asked to stop, or until one of them dies.

        One that dies stops the rest: each finishes the delivery it is on, and then its error is
        raised, so the process restarts with all of them rather than carrying on with fewer.
        """
        # Waited for once here and not once in each, so the log says it once.
        if wait_for_ready is not None and not await discord_answered(
            self._stop, wait_for_ready, within=self._gateway_wait
        ):
            return

        loops: list[asyncio.Task[None]] = []
        for number, worker in enumerate(self._workers, start=1):
            # A task keeps what it was started with, so each goes on carrying its own name.
            with bound(worker=f"{self._process}/{number}"):
                loops.append(
                    asyncio.create_task(worker.run_forever(), name=f"delivery worker {number}")
                )
        try:
            ended, _ = await asyncio.wait(loops, return_when=asyncio.FIRST_COMPLETED)
            if not self._stop.requested:
                # Said now: what the others are still on can take a minute.
                for loop in ended:
                    logger.error("the %s %s, stopping the others", loop.get_name(), _ending(loop))
            self.stop()
            await asyncio.wait(loops)
        except asyncio.CancelledError:
            # Once each, because a second cancel would cut into the first one's hand-back.
            for loop in loops:
                loop.cancel()
            # Gathered and not only waited for, so that what each ends with is read.
            await asyncio.gather(*loops, return_exceptions=True)
            raise

        for loop in loops:
            if loop.cancelled():
                # Awaited, it would end this task as cancelled too, which reads as a shutdown
                # nobody asked for and restarts nothing.
                raise RuntimeError(f"the {loop.get_name()} {_ending(loop)}")
            loop.result()


def _ending(loop: asyncio.Task[None]) -> str:
    if loop.cancelled():
        return "was cancelled by nobody"
    error = loop.exception()
    return "ended without an error" if error is None else f"died of {type(error).__name__}: {error}"
