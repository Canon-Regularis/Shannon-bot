"""What the log and the queue keep of a write the database refused. Issue #216.

The values of a statement are what people said. SQLAlchemy prints them after the statement, asyncpg
quotes the one it could not send, and Postgres quotes the row it would not take. One test for each,
with a captured Discord message, through the engine the processes build.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from shannon.db.models import LoggedMessage, WebhookEvent
from shannon.db.session import (
    build_engine,
    build_lead_engine,
    build_probe_engine,
    build_sessionmaker,
    build_worker_engine,
)
from shannon.discord_bot.capture import CapturedMessage
from shannon.github.webhooks.events import WebhookOutcome
from shannon.github.webhooks.router import EventRouter
from shannon.services.delivery.queue import WebhookDeliveryQueue
from shannon.services.delivery.worker import DeliveryWorker, WorkerSettings
from shannon.services.transcripts.log import ConversationLog
from tests.fakes.threads import FakeThreadGateway
from tests.support import github_payloads as payloads
from tests.support.log_lines import written

pytestmark = pytest.mark.integration

SAID = "my-very-private-words"
logger = logging.getLogger("shannon.test")


@pytest_asyncio.fixture
async def sessions(
    db_engine: AsyncEngine, prepared_database: str
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Over the engine the processes build, on the database `db_engine` has emptied."""
    engine = build_engine(prepared_database)
    yield build_sessionmaker(engine)
    await engine.dispose()


def message(thread_id: int, *, content: str = SAID) -> CapturedMessage:
    return CapturedMessage(
        thread_id=thread_id,
        message_id=501,
        author_id=77,
        author_display_name="alice",
        content=content,
        said_at=datetime(2027, 1, 1, tzinfo=UTC),
        mentions={},
    )


REFUSED = [
    # Postgres takes no NUL. Nothing but SQLAlchemy quotes this one.
    pytest.param(message(0, content=f"{SAID}\x00"), id="a character Postgres has no place for"),
    # Half of a pair, which cannot be sent at all, so it is asyncpg that quotes it.
    pytest.param(message(0, content=f"{SAID}\ud800"), id="a character that cannot be encoded"),
    # A column left empty, for which Postgres prints the whole row.
    pytest.param(
        replace(message(0), author_display_name=cast(Any, None)), id="a row with something missing"
    ),
]


@pytest.mark.parametrize("refused", REFUSED)
async def test_a_message_that_could_not_be_kept_is_not_in_the_log(
    refused: CapturedMessage,
    sessions: async_sessionmaker[AsyncSession],
    threads: FakeThreadGateway,
    thread_id: int,
) -> None:
    log = ConversationLog(sessions, threads)
    await log.start(thread_id=thread_id, by=77)

    with written() as lines:
        try:
            await log.capture(replace(refused, thread_id=thread_id))
        except Exception:
            # As `ShannonBot.on_message` logs it.
            logger.exception("could not keep a message from thread %s", thread_id)

    (line,) = lines.saying("could not keep a message")
    assert "INSERT INTO logged_messages" in line["exception"], "it does not say what failed"
    assert SAID not in lines.text
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(LoggedMessage)) == 0


@pytest.mark.parametrize("refused", REFUSED)
async def test_nor_is_it_kept_as_why_a_delivery_failed(
    refused: CapturedMessage,
    sessions: async_sessionmaker[AsyncSession],
    threads: FakeThreadGateway,
    thread_id: int,
) -> None:
    """`webhook_events.last_error` is the same text, and is there for a week."""
    log = ConversationLog(sessions, threads)
    await log.start(thread_id=thread_id, by=77)

    async def handler(*args: object, **kwargs: object) -> WebhookOutcome:
        await log.capture(replace(refused, thread_id=thread_id))
        return WebhookOutcome.PROCESSED

    router = EventRouter()
    router.register("issues", handler)
    queue = WebhookDeliveryQueue(sessions)
    await queue.enqueue("7c1e", "issues", payloads.issue_event("opened"))

    with written() as lines:
        worker = DeliveryWorker(queue, router, WorkerSettings(poll_interval=timedelta(hours=1)))
        assert await worker.run_once() == 1

    assert lines.saying("retrying in")
    assert SAID not in lines.text
    async with sessions() as session:
        kept = await session.scalar(
            select(WebhookEvent.last_error).where(WebhookEvent.github_delivery_id == "7c1e")
        )
    assert kept is not None
    assert "INSERT INTO logged_messages" in kept
    assert SAID not in kept


def test_every_engine_hides_them() -> None:
    url = "postgresql+asyncpg://shannon:shannon@127.0.0.1:5433/shannon"
    main = build_engine(url)
    engines = (
        main,
        build_worker_engine(url, deliveries=1),
        build_probe_engine(main),
        build_lead_engine(main),
    )

    assert all(engine.sync_engine.hide_parameters for engine in engines)
