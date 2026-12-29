"""Pull requests stacked by hand, driven through the endpoint and the worker. Issue #289."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shannon.db.models import TrackedItem
from shannon.domain.tracking import TrackedEvent
from shannon.github import mapping
from tests.fakes.github import FakeGitHubClient
from tests.fakes.threads import FakeThreadGateway
from tests.support import github_payloads as payloads
from tests.support.db import track
from tests.support.stack import DeliveryClient, deliver

REPO_FULL = f"{payloads.OWNER}/{payloads.REPO}".lower()
OPENED_AT = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)


class Layers:
    """What GitHub holds for each pull request, and a delivery for every change made to one.

    Pull request `n` comes from `feat-<n>`. What a change makes of it is kept, so a later delivery
    and the read a redraw makes both say the same.
    """

    def __init__(
        self,
        client: DeliveryClient,
        github: FakeGitHubClient,
        threads: FakeThreadGateway,
        sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        self.client = client
        self.github = github
        self.threads = threads
        self.sessionmaker = sessionmaker
        self._pulls: dict[int, dict[str, Any]] = {}
        self._sent = 0
        self._taken = 0

    def payload(self, action: str, number: int, **changes: Any) -> dict[str, Any]:
        """The body of a delivery that makes these changes, which GitHub answers with from now on.

        `base` is a branch name, and `changes` becomes the payload's own top-level block.
        """
        self._sent += 1
        top: dict[str, Any] = {
            name: changes.pop(name) for name in ("changes", "repository") if name in changes
        }
        if "base" in changes:
            changes["base"] = {"ref": changes["base"], "repo": payloads.repository()}
        body = self._pulls.setdefault(
            number,
            {
                "number": number,
                "id": payloads.PR_ID + number,
                "html_url": f"https://github.com/{payloads.OWNER}/{payloads.REPO}/pull/{number}",
                "title": f"Layer {number}",
                "head": {"ref": f"feat-{number}", "sha": "c" * 40, "repo": payloads.repository()},
                "requested_reviewers": [],
                "assignees": [],
            },
        )
        body.update(changes)
        body["updated_at"] = (OPENED_AT + timedelta(minutes=self._sent)).isoformat()
        repository = mapping.repository(payloads.repository())
        assert repository is not None
        snapshot = mapping.pull_request(payloads.pull_request(**body), repository)
        assert snapshot is not None
        self.github.pull_requests[(REPO_FULL, number)] = snapshot
        return {**payloads.pull_request_event(action, **body), **top}

    async def send(self, action: str, number: int, **changes: Any) -> None:
        payload = self.payload(action, number, **changes)
        await deliver(self.client, "pull_request", payload, delivery=f"d{self._sent}")

    async def take(self, payload: dict[str, Any], *, expect_retries: bool = False) -> str:
        """Deliver a body `payload` made earlier, and answer with the delivery's id. Issue #347."""
        self._taken += 1
        delivery = f"taken{self._taken}"
        await deliver(
            self.client,
            "pull_request",
            payload,
            delivery=delivery,
            expect_retries=expect_retries,
        )
        return delivery

    async def opened(self, number: int, base: str = "main", **changes: Any) -> None:
        await self.send("opened", number, base=base, **changes)

    async def moved(self, number: int, base: str) -> None:
        """Given another base, as `edited` says it."""
        await self.take(self.moving(number, base))

    def moving(self, number: int, base: str) -> dict[str, Any]:
        """The body of that `edited`, for a test that delivers it later."""
        was = self._pulls[number]["base"]["ref"]
        return self.payload("edited", number, base=base, changes={"base": {"ref": {"from": was}}})

    async def merged(self, number: int, **changes: Any) -> None:
        await self.send("closed", number, **MERGED, **changes)

    async def closed(self, number: int) -> None:
        await self.send("closed", number, state="closed")

    async def stack_off(self, number: int) -> None:
        """`/track stack off`, run in this pull request's thread."""
        await track(
            self.sessionmaker,
            thread_id=await self.thread(number),
            on=(),
            off=(TrackedEvent.STACK,),
        )

    async def row(self, number: int) -> TrackedItem:
        async with self.sessionmaker() as session:
            found = await session.scalar(
                select(TrackedItem).where(TrackedItem.github_object_number == number)
            )
        assert found is not None
        return found

    async def thread(self, number: int) -> int:
        thread_id = (await self.row(number)).discord_thread_id
        assert thread_id is not None
        return thread_id

    async def said(self, number: int, words: str = "") -> list[str]:
        """The headed lines posted in one pull request's thread, those with these words."""
        thread = await self.thread(number)
        return [
            text
            for posted, text in self.threads.posts
            if posted == thread and text.startswith("###") and words in text
        ]

    async def block(self, number: int) -> str:
        return self.threads.metadata_of(await self.thread(number))

    async def place(self, number: int) -> tuple[int | None, int | None, int | None, bool | None]:
        row = await self.row(number)
        return row.stack_number, row.stack_position, row.stack_size, row.stack_native


MERGED: dict[str, Any] = {
    "state": "closed",
    "merged": True,
    "merged_at": "2026-12-27T13:00:00Z",
}
