"""An event loop whose clock skips every wait, so a wait costs its length on the clock and no time.

For tests about how long something waits: a wait nothing ends still runs out, at once, and the
loop's clock says how long it was.
"""

from __future__ import annotations

import asyncio
import selectors


class SkippingSelector(selectors.DefaultSelector):
    """Moves the clock on instead of waiting, so a wait costs its own length and no time at all."""

    def __init__(self) -> None:
        super().__init__()
        self.now = 0.0

    def select(self, timeout: float | None = None) -> list[tuple[selectors.SelectorKey, int]]:
        if timeout is not None and timeout > 0:
            self.now += timeout
            timeout = 0
        return super().select(timeout)


class SkippingLoop(asyncio.SelectorEventLoop):
    """An event loop on that clock: exact, so real limits can be added up and measured."""

    def __init__(self) -> None:
        self.skipping = SkippingSelector()
        super().__init__(self.skipping)

    def time(self) -> float:
        return self.skipping.now
