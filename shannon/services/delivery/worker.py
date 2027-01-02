from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol

from shannon import metrics
from shannon.config import Settings
from shannon.discord_bot.errors import SignedOutError
from shannon.domain.enums import DeliveryStatus
from shannon.domain.errors import PermanentError, ShannonError
from shannon.domain.json import JsonObject
from shannon.github.errors import GitHubRateLimitError
from shannon.github.webhooks.events import WebhookOutcome
from shannon.logs import hide
from shannon.metrics import Work
from shannon.services.delivery.queue import Delivery, DeliveryQueue
from shannon.services.retrying import cause_of
from shannon.services.stopping import Readiness, ReadyCheck, StopSignal

logger = logging.getLogger(__name__)


class Dispatch(Protocol):
    """Handing a delivery to whatever handles that event type.

    The router satisfies this by shape; nothing here imports it.
    """

    async def dispatch(
        self,
        event: str,
        action: str | None,
        payload: JsonObject,
        arrived: int | None = None,
    ) -> WebhookOutcome: ...


class SpentLinks(Protocol):
    """The one-time links `/link`, `/register`, `/unregister` and `/board` hand out, which nothing
    else clears.

    Swept on this loop's hourly prune, which suits a table that gains a row per link handed out
    and loses none.
    """

    async def prune(self, *, keep_for: timedelta) -> int: ...


@dataclass(frozen=True, slots=True)
class WorkerSettings:
    """How hard the worker tries, and how long it holds on.

    The defaults survive roughly two hours of Discord being unreachable.
    """

    poll_interval: timedelta = timedelta(seconds=2)
    # One, so that several workers share a burst instead of the first one taking it whole.
    batch_size: int = 1
    # Sixteen attempts is what those two hours cost; growth stops at the cap after the ninth.
    max_attempts: int = 16
    first_backoff: timedelta = timedelta(seconds=5)
    max_backoff: timedelta = timedelta(minutes=15)
    # Long enough for a whole batch of deliveries each running to the timeout: a lease that
    # expires mid-batch lets a second replica take deliveries this one is still working. Also how
    # long the later deliveries for an item wait when the worker holding one is killed outright.
    lease: timedelta = timedelta(minutes=15)
    # How long the first batch waits on Discord before going ahead without it. Long enough for a
    # slow login, short enough that a gateway which is never coming back does not take the queue
    # with it. Deliberately not an environment knob. None waits for as long as it takes, for a
    # process that is of no use without Discord and has another one beside it that works on.
    gateway_wait: timedelta | None = timedelta(minutes=5)
    delivery_timeout: timedelta = timedelta(seconds=60)
    retention: timedelta = timedelta(days=7)
    # A stringified exception can be enormous and `last_error` is read by a person. The
    # column is Text, so this is a readability limit and not a schema one.
    error_limit: int = 2000
    prune_interval: timedelta = timedelta(hours=1)
    # A link is worth following for ten minutes. A day of spent ones is a short trail for anybody
    # asking who asked to link, register, unregister or authorise a board, and when.
    link_retention: timedelta = timedelta(days=1)

    @classmethod
    def from_settings(cls, settings: Settings) -> WorkerSettings:
        return cls(
            poll_interval=timedelta(seconds=settings.worker_poll_seconds),
            batch_size=settings.worker_batch_size,
            max_attempts=settings.worker_max_attempts,
            max_backoff=timedelta(seconds=settings.worker_max_backoff_seconds),
            lease=timedelta(seconds=settings.worker_lease_seconds),
            delivery_timeout=timedelta(seconds=settings.worker_delivery_timeout_seconds),
            retention=timedelta(days=settings.delivery_retention_days),
        )

    def backoff_for(self, attempts: int) -> timedelta:
        """Double the wait each time, up to the cap."""
        # The exponent is clamped because `2 ** attempts` is computed before the cap applies.
        # `grown` is annotated because `2 ** n` is `Any` to a type checker: a negative exponent
        # would make it a float, which `min` below would then hand back untyped.
        grown: timedelta = self.first_backoff * 2 ** min(max(attempts, 0), 32)
        return min(grown, self.max_backoff)

    def total_backoff(self) -> timedelta:
        """How long a delivery is held before it is given up on, at least.

        Longer where GitHub's rate limit asks for waits longer than the backoff's.
        """
        return sum(
            (self.backoff_for(attempt) for attempt in range(self.max_attempts - 1)),
            timedelta(),
        )


async def discord_answered(
    stop: StopSignal, ready: ReadyCheck, *, within: timedelta | None
) -> bool:
    """Wait for Discord before the first batch. False once a stop was asked for instead.

    A delivery leased before Discord is connected fails against a client with no session, spending
    attempts on a problem that fixes itself.

    The wait is bounded because the discord.py client reconnects for ever by design: a gateway
    outage, blocked egress, or a handshake that never completes leaves `wait_until_ready()`
    unfired, and the worker then leases and prunes nothing for the life of the process while
    `/health` still reports it alive. With no `within` it waits for as long as it takes.
    """
    logger.info("waiting for Discord before working through the queue")
    seconds = within.total_seconds() if within is not None else None
    readiness = await stop.until_ready(ready, timeout=seconds)
    if readiness is Readiness.STOPPED:
        logger.info("asked to stop before Discord ever connected")
        return False
    if readiness is Readiness.TIMED_OUT:
        logger.error("Discord has not connected after %.0fs, working the queue without it", seconds)
    return True


class DeliveryWorker:
    """Does the work the webhook endpoint no longer does inline.

    GitHub gives an endpoint ten seconds and never redelivers, so the route writes the delivery
    down and everything slow, meaning every Discord call, happens here.
    """

    def __init__(
        self,
        queue: DeliveryQueue,
        dispatch: Dispatch,
        settings: WorkerSettings | None = None,
        links: SpentLinks | None = None,
        *,
        sweeps: bool = True,
    ) -> None:
        self._queue = queue
        self._dispatch = dispatch
        self._settings = settings or WorkerSettings()
        self._links = links
        # Whether the hourly clear-out is this one's to do. One loop of a process is enough.
        self._sweeps = sweeps
        self._stop = StopSignal()
        # What is still leased here though nobody is working on it, because the database could not
        # take it back at the time.
        self._not_handed_back: Sequence[Delivery] = ()

    def stop(self) -> None:
        """Ask the worker to finish the delivery it is on and come back."""
        self._stop.stop()

    async def run_once(self) -> int:
        """Work through one batch, returning how many deliveries were handled.

        Deliveries are handled one at a time in arrival order, so two events for the same item
        keep their order. Two in two workers do as well: the lease gives a worker nothing about an
        item another one holds a delivery for.
        """
        await self._hand_back(self._not_handed_back)
        deliveries = await self._queue.lease(
            limit=self._settings.batch_size, lease_for=self._settings.lease
        )

        for index, delivery in enumerate(deliveries):
            if self._stop.requested:
                # Anything not started is handed straight back, or it sits locked for the whole
                # lease while the replacement process polls a queue that looks empty.
                await self._hand_back(deliveries[index:])
                return index
            # Around the hand-backs as well as the work, or the lines that say what became of a
            # delivery would be the ones without its id. Issue #216.
            with delivery.in_the_log():
                await self._see_through(delivery, behind=deliveries[index:])
        return len(deliveries)

    async def _see_through(self, delivery: Delivery, *, behind: Sequence[Delivery]) -> None:
        """Handle one, and give up the lease on it and those behind it if it cannot be finished.

        `behind` starts with this one.
        """
        try:
            await self._handle(delivery)
        except SignedOutError as error:
            await self._hand_back(behind)
            # The process is about to be stopped for it. Until then this takes the next delivery
            # and hands it back, once a poll.
            logger.warning("handed a delivery back: %s", error)
            raise
        except Exception as error:
            # Only the queue write recording the outcome reaches here; a database that cannot take
            # it leaves this delivery and every one behind it leased and PROCESSING until the lease
            # runs out. Released from this one inclusive: `release` moves only rows still held
            # under this lease, so an outcome that did commit is left alone.
            logger.warning(
                "the outcome of delivery %s (%s) may not have been recorded: %s",
                delivery.delivery_id,
                delivery.described,
                type(error).__name__,
            )
            await self._hand_back(behind)
            raise
        except asyncio.CancelledError:
            # Cancelled mid-delivery: hand back the batch rather than let it sit out the lease, from
            # this one inclusive. Its handler has already unwound, and while its row stays held
            # every later delivery about the same item waits for it (#215). One cancel is delivered
            # once, so this await is an ordinary one and the release is waited for to its end. The
            # shield is for a second cancel, which ends the wait and leaves the release running; if
            # the process ends before it finishes, those rows wait out the lease instead (#272). So
            # do rows a database that is away cannot take back: that failure is only logged, or it
            # would replace the cancel and the loop would run on.
            try:
                await asyncio.shield(self._hand_back(behind))
            except Exception:
                logger.exception("could not hand back what a cancelled worker still held")
            raise

    async def _hand_back(self, deliveries: Sequence[Delivery]) -> None:
        """Give up the lease on these, or remember to before the next batch is taken.

        A database that is away for a moment would otherwise leave them held for the whole lease by
        a worker with nothing in hand, and everything behind them about the same items with them.
        Trying again is harmless however late: `release` moves only what this lease still holds.

        A cancel that lands here would undo the release part way, so the release is a task of its
        own and is waited for to its end before the cancel goes on.
        """
        if not deliveries:
            return
        self._not_handed_back = deliveries
        release = asyncio.ensure_future(self._queue.release(deliveries))
        try:
            await asyncio.shield(release)
        except asyncio.CancelledError:
            await asyncio.wait({release})
            if not release.cancelled() and release.exception() is None:
                self._handed_back(deliveries, release.result())
            raise
        self._handed_back(deliveries, release.result())

    def _handed_back(self, deliveries: Sequence[Delivery], moved: Collection[int]) -> None:
        """Each says so itself, or the log would end at a delivery's start."""
        self._not_handed_back = ()
        for delivery in deliveries:
            with delivery.in_the_log():
                logger.info(
                    "handed delivery %s (%s) back to the queue, with no attempt counted"
                    if delivery.id in moved
                    else "delivery %s (%s) was not held any more, so nothing was handed back",
                    delivery.delivery_id,
                    delivery.described,
                )

    async def run_forever(self, wait_for_ready: ReadyCheck | None = None) -> None:
        """Work the queue until asked to stop.

        `wait_for_ready` holds the first batch back until Discord is connected.
        """
        if wait_for_ready is not None and not await discord_answered(
            self._stop, wait_for_ready, within=self._settings.gateway_wait
        ):
            return

        pruned_after = 0.0
        loop = asyncio.get_running_loop()

        while not self._stop.requested:
            try:
                handled = await self.run_once()

                if self._sweeps and loop.time() >= pruned_after:
                    # Rescheduled whatever happens: moving it only on success would retry a
                    # failing prune on every poll for as long as the failure lasts.
                    pruned_after = loop.time() + self._settings.prune_interval.total_seconds()
                    await self._sweep()

                # Straight back round while there is a backlog, so a burst drains at once.
                if handled < self._settings.batch_size:
                    await self._wait()
            except asyncio.CancelledError:
                raise
            except SignedOutError:
                # Said where the delivery was handed back.
                await self._wait()
            except Exception:
                # A bad batch must not kill the loop, or every later delivery waits for a restart.
                logger.exception("the delivery worker hit an error, carrying on")
                await self._wait()

    async def _wait(self) -> None:
        """Sleep until the next poll, or wake at once if a stop arrives.

        Waiting on the sleep alone spends the shutdown grace on an idle worker, and an interval
        longer than the grace has it cancelled and reported as one that would not stop (#272).
        """
        await self._stop.sleep(self._settings.poll_interval.total_seconds())

    async def _sweep(self) -> None:
        """The hourly clear-out, over every table that grows and nothing else empties."""
        removed = await self._queue.prune(keep_for=self._settings.retention)
        if removed:
            logger.info("pruned %s finished deliveries", removed)

        if self._links is None:
            return
        spent = await self._links.prune(keep_for=self._settings.link_retention)
        if spent:
            logger.info("pruned %s spent verification links", spent)

    async def _handle(self, delivery: Delivery) -> None:
        # Said before the work, so one cut off by a killed process was not simply never seen.
        logger.info("started delivery %s (%s)", delivery.delivery_id, delivery.described)
        started = time.monotonic()
        try:
            outcome = await asyncio.wait_for(
                self._dispatch.dispatch(
                    delivery.event_type,
                    delivery.action,
                    delivery.payload,
                    # Arrival order, the only thing separating two deliveries GitHub stamped
                    # with the same second.
                    delivery.id,
                ),
                timeout=self._settings.delivery_timeout.total_seconds(),
            )
        except asyncio.CancelledError:
            raise
        except SignedOutError:
            # Nothing was wrong with the delivery, so no attempt is counted: `run_once` hands it
            # back for a process that is signed in.
            raise
        except PermanentError as error:
            # A missing permission or a channel that cannot hold threads does not heal on its own.
            logger.error(
                "delivery %s (%s) cannot be handled: %s",
                delivery.delivery_id,
                delivery.described,
                error.message,
            )
            await self._queue.give_up(delivery, error=self._reason(error))
            return
        except Exception as error:
            await self._reschedule(delivery, error)
            return

        # Before it is recorded, and worded as no more than that: a lease that ran out meanwhile is
        # the next line, from the queue.
        logger.info(
            "handled delivery %s (%s) in %.1fs: %s",
            delivery.delivery_id,
            delivery.described,
            time.monotonic() - started,
            outcome,
        )
        await self._queue.finish(
            delivery,
            DeliveryStatus.PROCESSED
            if outcome is WebhookOutcome.PROCESSED
            else DeliveryStatus.IGNORED,
        )

    def _reason(self, error: Exception) -> str:
        # A TimeoutError from `wait_for` has no message, and "TimeoutError: " reads as cut off.
        # Not runtime's `why`: services import nothing from runtime.
        # Kept in the row, which the log's own hiding does not reach (#216).
        text = hide(str(error))
        named = f"{type(error).__name__}: {text}" if text else type(error).__name__
        return named[: self._settings.error_limit]

    async def _reschedule(self, delivery: Delivery, error: Exception) -> None:
        attempts = delivery.attempts + 1
        reason = self._reason(error)
        giving_up = attempts >= self._settings.max_attempts
        # A ShannonError is an expected failure and its message says it all. Anything else is a
        # bug or an untranslated library error, and only a traceback finds it. Traced on the
        # first attempt and at the give-up, so one bug is not traced sixteen times.
        trace = (
            error if not isinstance(error, ShannonError) and (attempts == 1 or giving_up) else None
        )

        if giving_up:
            logger.error(
                "giving up on delivery %s (%s) after %s attempts: %s",
                delivery.delivery_id,
                delivery.described,
                attempts,
                reason,
                exc_info=trace,
            )
            await self._queue.give_up(delivery, error=reason)
            return

        delay = self._settings.backoff_for(delivery.attempts)
        if isinstance(error, GitHubRateLimitError):
            # Asking again before then cannot succeed. It spends an attempt, and GitHub lengthens
            # a secondary limit for requests made during one. Past the cap on the backoff where
            # GitHub says so, since a primary limit can have most of an hour left to run.
            delay = max(delay, timedelta(seconds=error.wait))
        logger.warning(
            "delivery %s (%s) failed (attempt %s), retrying in %ss: %s",
            delivery.delivery_id,
            delivery.described,
            attempts,
            int(delay.total_seconds()),
            reason,
            exc_info=trace,
        )
        await self._queue.retry_later(delivery, error=reason, delay=delay)
        metrics.recorder.retry(Work.DELIVERY, cause_of(error))
