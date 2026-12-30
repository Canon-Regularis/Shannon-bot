"""The lead over the project boards, for a poller that has no database to ask. Issue #214."""

from __future__ import annotations


class FakeLead:
    """Holds the lead until a test says otherwise, which is what a process on its own does."""

    def __init__(self, *, leads: bool = True) -> None:
        self.leads = leads
        # How many more changes it may make before another copy is found to have taken over.
        self.changes_left: int | None = None
        # What `take` raises, for a database that cannot be asked.
        self.error: Exception | None = None
        self.taken = 0
        self.checked = 0
        self.given_back = 0

    async def take(self) -> bool:
        self.taken += 1
        if self.error is not None:
            raise self.error
        return self.leads

    async def still_held(self) -> bool:
        self.checked += 1
        if self.changes_left is not None:
            if self.changes_left == 0:
                self.leads = False
            else:
                self.changes_left -= 1
        return self.leads

    async def give_back(self) -> None:
        self.given_back += 1
