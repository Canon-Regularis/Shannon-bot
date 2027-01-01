from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Collection, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shannon.db.models import WebhookEvent
from shannon.db.stores.webhook_events import WebhookEventStore
from shannon.domain.enums import DeliveryStatus
from shannon.domain.json import JsonObject
from shannon.github.webhooks.subjects import number_in, repository_in, subject_of
from shannon.logs import bound

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Delivery:
    """A queued delivery, detached from the session that read it."""

    id: int
    delivery_id: str
    event_type: str
    payload: JsonObject
    attempts: int
    # When the lease it was taken under ends, which is also what shows it is still that lease.
    held_until: datetime

    @property
    def action(self) -> str | None:
        action = self.payload.get("action")
        return action if isinstance(action, str) else None

    @property
    def described(self) -> str:
        """What this delivery is about, for a log line somebody has to act on.

        Not the row's `subject`, which says the same for the lease and is no use to a reader.
        """
        name = repository_in(self.payload)
        number = number_in(self.payload)
        where = f"{name}#{number}" if name and number else name
        event = f"{self.event_type}.{self.action}" if self.action else self.event_type
        return f"{event} {where}" if where else event

    def in_the_log(self) -> AbstractContextManager[None]:
        """Everything written inside names this delivery. Issue #216."""
        number = number_in(self.payload)
        return bound(
            delivery_id=self.delivery_id,
            repository=repository_in(self.payload),
            github_object=f"#{number}" if number is not None else None,
            event=self.event_type,
            action=self.action,
            # The one being made now. `attempts` is how many have failed.
            attempt=self.attempts + 1,
        )


class DeliveryInbox(Protocol):
    """Writing a delivery down, which is all the webhook route ever does.

    Kept apart from `DeliveryQueue`: the route runs inside GitHub's ten second budget and the
    worker owns everything after that.
    """

    async def enqueue(self, delivery_id: str, event_type: str, payload: JsonObject) -> bool: ...


class DeliveryQueue(Protocol):
    """Taking deliveries and seeing them through, which is all the worker ever does.

    `enqueue` is absent: nothing that works the queue should be able to add to it.
    """

    async def lease(self, *, limit: int, lease_for: timedelta) -> Sequence[Delivery]: ...

    async def release(self, deliveries: Sequence[Delivery]) -> Collection[int]: ...

    async def finish(self, delivery: Delivery, status: DeliveryStatus) -> None: ...

    async def retry_later(self, delivery: Delivery, *, error: str, delay: timedelta) -> None: ...

    async def give_up(self, delivery: Delivery, *, error: str) -> None: ...

    async def prune(self, *, keep_for: timedelta) -> int: ...


def _leased(row: WebhookEvent) -> Delivery:
    # The lease has just written it, which the checker cannot know.
    assert row.locked_until is not None
    return Delivery(
        id=row.id,
        delivery_id=row.github_delivery_id,
        event_type=row.event_type,
        payload=row.payload or {},
        attempts=row.attempts,
        held_until=row.locked_until,
    )


class WebhookDeliveryQueue:
    """The delivery queue, backed by `webhook_events`.

    Each call runs in its own session, so a write is visible to a concurrent delivery at once.
    """

    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker

    async def enqueue(self, delivery_id: str, event_type: str, payload: JsonObject) -> bool:
        """Record a delivery, returning False if GitHub has sent it before."""
        body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        async with self._sessionmaker() as session, session.begin():
            accepted = await WebhookEventStore(session).enqueue(
                delivery_id=delivery_id,
                event_type=event_type,
                payload_hash=hashlib.sha256(body).hexdigest(),
                payload=payload,
                subject=subject_of(event_type, payload),
            )
        if not accepted:
            logger.info("delivery %s already seen, skipping", delivery_id)
        return accepted

    async def lease(self, *, limit: int, lease_for: timedelta) -> Sequence[Delivery]:
        async with self._sessionmaker() as session, session.begin():
            rows = await WebhookEventStore(session).lease(limit=limit, lease_for=lease_for)
            # Copied out while the session is open: the caller works on these long after the
            # leasing transaction has closed.
            return [_leased(row) for row in rows]

    async def release(self, deliveries: Sequence[Delivery]) -> Collection[int]:
        """Put these back, and answer with the ids of those that were still held to put back."""
        async with self._sessionmaker() as session, session.begin():
            return await WebhookEventStore(session).release(
                [(delivery.id, delivery.held_until) for delivery in deliveries]
            )

    async def finish(self, delivery: Delivery, status: DeliveryStatus) -> None:
        async with self._sessionmaker() as session, session.begin():
            recorded = await WebhookEventStore(session).finish(
                delivery.id, status, held_until=delivery.held_until
            )
        self._note(delivery, recorded)

    async def retry_later(self, delivery: Delivery, *, error: str, delay: timedelta) -> None:
        async with self._sessionmaker() as session, session.begin():
            recorded = await WebhookEventStore(session).retry_later(
                delivery.id, held_until=delivery.held_until, error=error, delay=delay
            )
        self._note(delivery, recorded)

    async def give_up(self, delivery: Delivery, *, error: str) -> None:
        async with self._sessionmaker() as session, session.begin():
            recorded = await WebhookEventStore(session).give_up(
                delivery.id, held_until=delivery.held_until, error=error
            )
        self._note(delivery, recorded)

    def _note(self, delivery: Delivery, recorded: bool) -> None:
        if not recorded:
            logger.warning(
                "delivery %s (%s) was no longer held by this worker, so its outcome was not "
                "recorded: the lease ran out, and another worker may have it",
                delivery.delivery_id,
                delivery.described,
            )

    async def prune(self, *, keep_for: timedelta) -> int:
        async with self._sessionmaker() as session, session.begin():
            return await WebhookEventStore(session).prune(keep_for=keep_for)
