"""Being the one copy that reads the project boards, as the poller sees it. Issue #214.

`db.poll_lead` holds the lock. This says in the log who has the lead, once per change of hands and
not once per pass, and gives the poller one call to make before it touches a card.
"""

from __future__ import annotations

import logging
from typing import Protocol

# The poller's name, for the reason `card_fates` gives: operators read its log as one stream.
logger = logging.getLogger("shannon.services.projects")


class HoldsTheLead(Protocol):
    """The lead over the project boards, which one copy of this process has at a time."""

    async def take(self) -> bool: ...

    async def still_held(self) -> bool: ...

    async def give_back(self) -> None: ...


class LeadLostError(Exception):
    """Another copy may be reading the boards now, so this pass has to end where it stands.

    Not a `ShannonError`, because those are one card's or one board's bad moment and are stepped
    over. Every handler in the poller that steps over a card lets this one through.
    """


class BoardLead:
    """The lead, for the length of a pass and between passes."""

    def __init__(self, lead: HoldsTheLead) -> None:
        self._lead = lead
        # None until the first answer, so either answer is news the first time.
        self._leading: bool | None = None

    async def take(self) -> bool:
        """Whether this copy may read the boards now."""
        try:
            leading = await self._lead.take()
        except Exception:
            # Nobody knows who leads while the database cannot be asked, so whoever does once it
            # answers again is news.
            self._leading = None
            raise
        if leading is not self._leading:
            self._leading = leading
            # A session and not a copy, because that is all the lock tells. It may be this copy's
            # own old connection, which Postgres holds on to for a while after the network drops.
            logger.info(
                "this copy reads the project boards now"
                if leading
                else "another database session leads the project boards, so this copy stands by"
            )
        return leading

    async def must_hold(self) -> None:
        """Raise unless this copy still has the lead. Asked before each card is changed.

        The card in hand is finished either way, and no other is begun. Once at the start of a pass
        is not enough: a pass over many cards is minutes of GitHub and Discord calls, and what it
        read at the start is out of date once another copy has begun.
        """
        if not await self._lead.still_held():
            self._leading = None
            raise LeadLostError

    async def give_back(self) -> None:
        await self._lead.give_back()
