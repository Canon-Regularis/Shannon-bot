from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta

from sqlalchemy import Update, delete, func, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from shannon.db.base import interval, rows_changed
from shannon.db.locks import hold_the_queue
from shannon.db.models import WebhookEvent
from shannon.domain.enums import DeliveryStatus
from shannon.domain.json import JsonObject


def _held(event_id: int, held_until: datetime) -> Update:
    """An update of a delivery, only while this worker still holds it.

    The one guard `finish`, `retry_later` and `give_up` share. Issue #268. Why the guard is there
    at all is on `finish`. PROCESSING alone would not do: a row whose lease ran out and which
    another worker took is PROCESSING too. The lease's own end tells the two apart, because each
    lease of a row ends later than the one before it. Issue #215.
    """
    return (
        update(WebhookEvent)
        .where(
            WebhookEvent.id == event_id,
            WebhookEvent.status == DeliveryStatus.PROCESSING,
            WebhookEvent.locked_until == held_until,
        )
        .execution_options(synchronize_session=False)
    )


class WebhookEventStore:
    """Data access for the delivery queue."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def enqueue(
        self,
        *,
        delivery_id: str,
        event_type: str,
        payload_hash: str,
        payload: JsonObject,
        subject: str | None,
    ) -> bool:
        """Write a delivery down, returning False if it was already here.

        The insert handles the conflict itself, because a read-then-write check would let two
        deliveries racing on the same id both through.
        """
        statement = (
            pg_insert(WebhookEvent)
            .values(
                github_delivery_id=delivery_id,
                event_type=event_type,
                payload_hash=payload_hash,
                payload=payload,
                subject=subject,
                status=DeliveryStatus.PENDING,
                attempts=0,
            )
            .on_conflict_do_nothing(index_elements=[WebhookEvent.github_delivery_id])
            .returning(WebhookEvent.id)
        )
        if (await self._session.execute(statement)).scalar_one_or_none() is not None:
            return True

        return await self._revive(delivery_id, payload, subject)

    async def _revive(self, delivery_id: str, payload: JsonObject, subject: str | None) -> bool:
        """Put a delivery that was given up on back on the queue, reporting whether it moved.

        GitHub's Redeliver button reuses the delivery id, so without this a FAILED delivery reads
        as a duplicate and nothing happens. Any other state is left alone.
        """
        changed = await rows_changed(
            self._session,
            update(WebhookEvent)
            .where(
                WebhookEvent.github_delivery_id == delivery_id,
                WebhookEvent.status == DeliveryStatus.FAILED,
            )
            .values(
                status=DeliveryStatus.PENDING,
                payload=payload,
                subject=subject,
                attempts=0,
                next_attempt_at=None,
                locked_until=None,
                last_error=None,
            )
            .execution_options(synchronize_session=False),
        )
        return bool(changed)

    async def lease(self, *, limit: int, lease_for: timedelta) -> Sequence[WebhookEvent]:
        """Take up to `limit` deliveries to work on, in the order they arrived.

        A payload is required, which excludes rows written before this table became a queue, and a
        row still PROCESSING past its lease is taken back, so work belonging to a worker that
        died is retried instead of sitting there forever.

        A delivery about something another worker holds a delivery about waits for it, however
        many others are taken past it. Issue #215. Several about one thing may go to one worker:
        it handles them one at a time, in this order. A delivery waiting for its next attempt
        holds nothing up, as it never has: that can be a quarter of an hour.

        One worker chooses at a time, so what each sees as held is what is held. `SKIP LOCKED` is
        for a row somebody is writing for another reason, such as a worker recording an outcome
        after its lease ran out: that is worth neither waiting for nor taking.
        """
        await hold_the_queue(self._session)

        now = func.now()
        spoken_for = select(WebhookEvent.subject).where(
            WebhookEvent.status == DeliveryStatus.PROCESSING,
            WebhookEvent.locked_until > now,
            # One null in the list would make NOT IN true of nothing at all.
            WebhookEvent.subject.is_not(None),
        )
        eligible = (
            select(WebhookEvent.id)
            .where(
                WebhookEvent.payload.is_not(None),
                WebhookEvent.subject.is_(None) | WebhookEvent.subject.not_in(spoken_for),
                or_(
                    (WebhookEvent.status == DeliveryStatus.PENDING)
                    & (
                        WebhookEvent.next_attempt_at.is_(None)
                        | (WebhookEvent.next_attempt_at <= now)
                    ),
                    (WebhookEvent.status == DeliveryStatus.PROCESSING)
                    & WebhookEvent.locked_until.is_not(None)
                    & (WebhookEvent.locked_until <= now),
                ),
            )
            .order_by(WebhookEvent.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
            .scalar_subquery()
        )

        # Claiming in the same statement that selects, so nothing can slip between the two.
        # Every deadline in this table is written and read against the database clock; one set
        # from the application clock would drift against the lease its worker believes it holds.
        claimed = (
            await self._session.scalars(
                update(WebhookEvent)
                .where(WebhookEvent.id.in_(eligible))
                .values(status=DeliveryStatus.PROCESSING, locked_until=now + interval(lease_for))
                .returning(WebhookEvent)
                .execution_options(synchronize_session=False)
            )
        ).all()

        # RETURNING makes no promise about order, and the order is the point.
        return sorted(claimed, key=lambda row: row.id)

    async def release(self, leases: Sequence[tuple[int, datetime]]) -> frozenset[int]:
        """Hand leased deliveries back without counting an attempt against them, and say which.

        Each by its id and when its lease ends, so one another worker has since taken is left to
        it. Leaving them locked would keep the replacement process from touching them until the
        lease ran out.
        """
        if not leases:
            return frozenset()
        moved = await self._session.scalars(
            update(WebhookEvent)
            .where(
                tuple_(WebhookEvent.id, WebhookEvent.locked_until).in_(leases),
                WebhookEvent.status == DeliveryStatus.PROCESSING,
            )
            .values(status=DeliveryStatus.PENDING, locked_until=None)
            .returning(WebhookEvent.id)
            .execution_options(synchronize_session=False)
        )
        return frozenset(moved)

    async def finish(self, event_id: int, status: DeliveryStatus, *, held_until: datetime) -> bool:
        """Record the outcome, on the row this worker still holds, and say whether it did.

        Guarded the way `release` is. A batch cannot outlive its lease by running long, because
        `Settings._lease_fits_a_batch` refuses a configuration where it could. A process or a
        machine that was suspended can, and what it then has to say is about a delivery another
        worker may have taken, and may be in the middle of.
        """
        return await self._record(
            _held(event_id, held_until).values(
                status=status, processed_at=func.now(), locked_until=None, last_error=None
            )
        )

    async def retry_later(
        self, event_id: int, *, held_until: datetime, error: str, delay: timedelta
    ) -> bool:
        """Send it round again, on the row this worker still holds. See `finish`."""
        return await self._record(
            _held(event_id, held_until).values(
                status=DeliveryStatus.PENDING,
                attempts=WebhookEvent.attempts + 1,
                next_attempt_at=func.now() + interval(delay),
                locked_until=None,
                last_error=error,
            )
        )

    async def give_up(self, event_id: int, *, held_until: datetime, error: str) -> bool:
        """Stop trying, on the row this worker still holds. See `finish`."""
        return await self._record(
            _held(event_id, held_until).values(
                status=DeliveryStatus.FAILED,
                attempts=WebhookEvent.attempts + 1,
                processed_at=func.now(),
                locked_until=None,
                last_error=error,
            )
        )

    async def _record(self, outcome: Update) -> bool:
        return bool(await rows_changed(self._session, outcome))

    async def prune(self, *, keep_for: timedelta) -> int:
        """Drop finished deliveries older than `keep_for`.

        The bodies hold issue titles and comment text from private repositories. Anything still
        pending is left alone however old it is.
        """
        return await rows_changed(
            self._session,
            delete(WebhookEvent)
            .where(
                WebhookEvent.status.in_(DeliveryStatus.terminal()),
                WebhookEvent.processed_at < func.now() - interval(keep_for),
            )
            # Without this the ORM asks the database to hand back every deleted primary key
            # so it can tell which loaded objects the DELETE hit. Nothing here holds those rows.
            .execution_options(synchronize_session=False),
        )
