"""The one stop signal the worker, the poller, the flusher and the sender share.

Each loop's own tests pin how that loop stops. These pin the signal itself, once. A wait nothing
ends is measured on `SkippingLoop`, whose clock skips every wait, so it costs no real time.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any

import pytest

from shannon.services.stopping import Readiness, StopSignal
from tests.support.loops import SkippingLoop
from tests.support.waiting import until

# Far longer than any test here is ever allowed to take.
NEVER = 3600.0


def on_a_skipping_clock(scenario: Callable[[], Coroutine[Any, Any, None]]) -> None:
    with asyncio.Runner(loop_factory=SkippingLoop) as runner:
        runner.run(scenario())


class Gateway:
    """A wait for Discord that never ends, and remembers being cancelled."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.cancelled = False

    async def __call__(self) -> None:
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


async def connected() -> None:
    return None


async def never_connects() -> None:
    raise RuntimeError("the bot stopped before it ever connected")


class TestTheFlag:
    def test_nothing_is_requested_until_a_stop(self) -> None:
        signal = StopSignal()
        assert signal.requested is False

        signal.stop()

        assert signal.requested is True

    def test_a_second_stop_changes_nothing(self) -> None:
        signal = StopSignal()
        signal.stop()
        signal.stop()

        assert signal.requested is True


class TestSleeping:
    def test_a_sleep_nothing_ends_lasts_its_length(self) -> None:
        async def scenario() -> None:
            signal = StopSignal()
            loop = asyncio.get_running_loop()
            started = loop.time()

            await signal.sleep(600)

            assert loop.time() - started == pytest.approx(600)
            assert signal.requested is False

        on_a_skipping_clock(scenario)

    def test_a_stop_ends_a_sleep_at_once(self) -> None:
        async def scenario() -> None:
            signal = StopSignal()
            loop = asyncio.get_running_loop()
            started = loop.time()
            loop.call_later(1, signal.stop)

            await signal.sleep(NEVER)

            assert loop.time() - started == pytest.approx(1)

        on_a_skipping_clock(scenario)

    async def test_a_stop_that_came_first_means_no_sleep(self) -> None:
        signal = StopSignal()
        signal.stop()

        await asyncio.wait_for(signal.sleep(NEVER), timeout=2)


class TestWaitingUntilReady:
    async def test_ready_is_ready(self) -> None:
        assert await StopSignal().until_ready(connected) is Readiness.READY

    async def test_a_stop_ends_the_wait_and_cancels_the_check(self) -> None:
        signal = StopSignal()
        gateway = Gateway()
        waiting = asyncio.ensure_future(signal.until_ready(gateway))
        await asyncio.wait_for(gateway.started.wait(), timeout=2)

        signal.stop()

        assert await asyncio.wait_for(waiting, timeout=2) is Readiness.STOPPED
        await until(lambda: gateway.cancelled)

    async def test_a_stop_that_came_first_is_stopped(self) -> None:
        signal = StopSignal()
        signal.stop()

        assert await signal.until_ready(Gateway()) is Readiness.STOPPED

    async def test_ready_and_stopped_together_is_stopped(self) -> None:
        signal = StopSignal()
        signal.stop()

        assert await signal.until_ready(connected) is Readiness.STOPPED

    async def test_a_failed_check_is_raised(self) -> None:
        with pytest.raises(RuntimeError, match="before it ever connected"):
            await StopSignal().until_ready(never_connects)

    async def test_a_failed_check_and_a_stop_together_raise_the_failure(self) -> None:
        """Checked before the flag, so a gateway that failed is not read as an ordinary stop."""
        signal = StopSignal()
        signal.stop()

        with pytest.raises(RuntimeError, match="before it ever connected"):
            await signal.until_ready(never_connects)

    async def test_a_check_that_was_cancelled_is_not_a_failure(self) -> None:
        async def cancelled() -> None:
            raise asyncio.CancelledError

        assert await StopSignal().until_ready(cancelled) is Readiness.READY

    def test_no_timeout_waits_as_long_as_it_takes(self) -> None:
        async def scenario() -> None:
            signal = StopSignal()
            gateway = Gateway()
            loop = asyncio.get_running_loop()
            started = loop.time()
            loop.call_later(NEVER, signal.stop)

            assert await signal.until_ready(gateway) is Readiness.STOPPED

            assert loop.time() - started == pytest.approx(NEVER)

        on_a_skipping_clock(scenario)

    def test_a_timeout_ends_the_wait_and_cancels_the_check(self) -> None:
        async def scenario() -> None:
            signal = StopSignal()
            gateway = Gateway()
            loop = asyncio.get_running_loop()
            started = loop.time()

            assert await signal.until_ready(gateway, timeout=300) is Readiness.TIMED_OUT

            assert loop.time() - started == pytest.approx(300)
            assert signal.requested is False
            await until(lambda: gateway.cancelled)

        on_a_skipping_clock(scenario)
