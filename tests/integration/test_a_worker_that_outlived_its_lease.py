"""A worker reports on a delivery only while it still holds it. Issue #215.

A row whose lease ran out and which another worker took is PROCESSING too, so the status alone let
the first worker write its late outcome over a delivery the second was in the middle of.
"""

from __future__ import annotations

import logging
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shannon.db.models import WebhookEvent
from shannon.domain.enums import DeliveryStatus
from shannon.services.delivery.queue import Delivery, WebhookDeliveryQueue

pytestmark = pytest.mark.integration

LEASE = timedelta(minutes=5)
EDITED = {"action": "edited", "repository": {"id": 1}, "issue": {"number": 1}}


class TestAWorkerThatOutlivedItsLease:
    """Its delivery is with another worker now, and PROCESSING like before."""

    @pytest.fixture
    async def taken_over(
        self, queue: WebhookDeliveryQueue, db_session: AsyncSession
    ) -> tuple[Delivery, Delivery]:
        await queue.enqueue("a-1", "issues", EDITED)
        [late] = await queue.lease(limit=1, lease_for=timedelta(seconds=-1))
        [current] = await queue.lease(limit=1, lease_for=LEASE)
        return late, current

    async def test_nothing_it_reports_is_recorded(
        self,
        queue: WebhookDeliveryQueue,
        db_session: AsyncSession,
        taken_over: tuple[Delivery, Delivery],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        late, current = taken_over

        with caplog.at_level(logging.WARNING):
            await queue.finish(late, DeliveryStatus.IGNORED)
            await queue.retry_later(late, error="too late", delay=LEASE)
            await queue.give_up(late, error="too late")
        await queue.release([late])

        event = await db_session.scalar(select(WebhookEvent))
        assert event is not None
        assert (event.status, event.locked_until, event.attempts, event.last_error) == (
            DeliveryStatus.PROCESSING,
            current.held_until,
            0,
            None,
        )
        assert caplog.text.count("delivery a-1 (issues.edited) was no longer held") == 3

    async def test_the_worker_that_has_it_still_can(
        self,
        queue: WebhookDeliveryQueue,
        db_session: AsyncSession,
        taken_over: tuple[Delivery, Delivery],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _, current = taken_over

        with caplog.at_level(logging.WARNING):
            await queue.finish(current, DeliveryStatus.PROCESSED)

        assert await db_session.scalar(select(WebhookEvent.status)) == DeliveryStatus.PROCESSED
        assert caplog.text == ""

    async def test_a_lease_nobody_else_took_still_counts(
        self, queue: WebhookDeliveryQueue, db_session: AsyncSession
    ) -> None:
        """Late, and nobody noticed: the work was done, so doing it again would be a waste."""
        await queue.enqueue("a-1", "issues", EDITED)
        [late] = await queue.lease(limit=1, lease_for=timedelta(seconds=-1))

        await queue.finish(late, DeliveryStatus.PROCESSED)

        assert await db_session.scalar(select(WebhookEvent.status)) == DeliveryStatus.PROCESSED
