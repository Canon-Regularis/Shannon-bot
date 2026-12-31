"""A worker process from its queue to Discord, with only GitHub stood in for. Issue #215.

The real client, gateway, container and lifespan, over a real queue, against Discord's REST API on
loopback. Whatever stops the process from posting must leave the delivery as it was found, because
the main process can still handle it.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from shannon.api.app import create_worker_app
from shannon.config import Settings
from shannon.container import build_container
from shannon.db.models import Repository, TrackedItem, WebhookEvent
from shannon.discord_bot.rest_client import RestThreadGateway, SignedInClient
from shannon.domain.enums import DeliveryStatus
from shannon.runtime.worker_lifespan import build_worker_lifespan
from shannon.services.delivery.queue import WebhookDeliveryQueue
from tests.fakes.github import FakeGitHubClient, FakeGitHubTransport
from tests.support import github_payloads as payloads
from tests.support.discord_api import GUILD, TOKEN, DiscordApi, discord_api
from tests.support.signing import SECRET
from tests.support.waiting import until

pytestmark = pytest.mark.integration

CHANNELS = (98, 99)


@pytest.fixture
async def api(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[DiscordApi]:
    async with discord_api(monkeypatch) as api:
        for channel in CHANNELS:
            api.channel(channel)
        yield api


@pytest.fixture
async def migrated(db_engine: AsyncEngine) -> AsyncEngine:
    """The startup check reads alembic_version, which the test schema does not create."""
    async with db_engine.begin() as connection:
        await connection.execute(
            text("CREATE TABLE IF NOT EXISTS alembic_version (version_num varchar(32))")
        )
    return db_engine


@asynccontextmanager
async def a_worker_process(
    engine: AsyncEngine, halt: Callable[[], None], *, token: str = TOKEN, concurrency: int = 1
) -> AsyncIterator[FastAPI]:
    """What `shannon.worker` builds, on the test's engine and with GitHub stood in for."""
    settings = Settings(
        github_webhook_secret=SecretStr(SECRET),
        discord_token=SecretStr(token),
        worker_concurrency=concurrency,
        worker_poll_seconds=0.05,
    )
    client = SignedInClient()
    container = build_container(
        threads=RestThreadGateway(client),
        settings=settings,
        engine=engine,
        github=FakeGitHubClient(),
        board_transport=FakeGitHubTransport(),
        needs_discord=True,
    )
    app = create_worker_app(
        settings=settings, lifespan=build_worker_lifespan(client, container, settings, halt)
    )
    async with app.router.lifespan_context(app):
        yield app


class Halts:
    def __init__(self) -> None:
        self.asked = 0

    def __call__(self) -> None:
        self.asked += 1


async def events(session: AsyncSession) -> list[tuple[DeliveryStatus, int]]:
    session.expire_all()
    rows = (await session.scalars(select(WebhookEvent).order_by(WebhookEvent.id))).all()
    return [(row.status, row.attempts) for row in rows]


async def done(session: AsyncSession, count: int) -> None:
    async with asyncio.timeout(20):
        while [status for status, _ in await events(session)].count(
            DeliveryStatus.PROCESSED
        ) < count:
            await asyncio.sleep(0.05)


async def test_it_opens_a_thread_for_each_of_a_burst(
    registered: Repository,
    migrated: AsyncEngine,
    db_session: AsyncSession,
    queue: WebhookDeliveryQueue,
    api: DiscordApi,
) -> None:
    halts = Halts()
    for number in range(1, 7):
        await queue.enqueue(
            f"delivery-{number}", "issues", payloads.issue_event("opened", id=number, number=number)
        )

    async with a_worker_process(migrated, halts, concurrency=3) as app:
        await done(db_session, 6)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            health = (await client.get("/health")).json()

    items = (await db_session.scalars(select(TrackedItem))).all()
    threads = {item.discord_thread_id for item in items}
    assert len(items) == len(threads) == 6
    assert threads <= set(api.channels)
    assert (health["healthy"], health["role"], health["bot"]) == (True, "worker", True)
    assert halts.asked == 0


async def test_a_token_reset_while_it_works_costs_no_delivery_an_attempt(
    registered: Repository,
    migrated: AsyncEngine,
    db_session: AsyncSession,
    queue: WebhookDeliveryQueue,
    api: DiscordApi,
) -> None:
    halts = Halts()

    async with a_worker_process(migrated, halts):
        await until(lambda: any(one.path == "oauth2/applications/@me" for one in api.asked))
        api.token = "a-new-one"
        await queue.enqueue("delivery-1", "issues", payloads.issue_event("opened"))
        await until(lambda: halts.asked == 1)

    assert await events(db_session) == [(DeliveryStatus.PENDING, 0)]


@pytest.mark.parametrize("wrong", ["the token", "discord is down"])
async def test_a_sign_in_that_fails_takes_nothing(
    registered: Repository,
    migrated: AsyncEngine,
    db_session: AsyncSession,
    queue: WebhookDeliveryQueue,
    api: DiscordApi,
    wrong: str,
) -> None:
    halts = Halts()
    await queue.enqueue("delivery-1", "issues", payloads.issue_event("opened"))
    if wrong == "discord is down":
        await api.server.close()

    async with a_worker_process(migrated, halts, token="wrong" if wrong == "the token" else TOKEN):
        # Once for the client, and once for the worker that was waiting for it.
        await until(lambda: halts.asked == 2, timeout=30)

    assert await events(db_session) == [(DeliveryStatus.PENDING, 0)]


@pytest.mark.parametrize(
    ("server", "status", "attempts"),
    [
        pytest.param(200, DeliveryStatus.FAILED, 1, id="a missing permission"),
        pytest.param(403, DeliveryStatus.PENDING, 1, id="taken out of the server"),
        pytest.param(404, DeliveryStatus.PENDING, 1, id="taken out and forgotten"),
    ],
)
async def test_a_refusal_is_final_only_where_the_bot_is_still_in_the_server(
    registered: Repository,
    migrated: AsyncEngine,
    db_session: AsyncSession,
    queue: WebhookDeliveryQueue,
    api: DiscordApi,
    server: int,
    status: DeliveryStatus,
    attempts: int,
) -> None:
    """Discord refuses both the same way. The main process tells them apart by its cache, which
    this one has not got."""
    for channel in CHANNELS:
        api.refuses[f"channels/{channel}"] = 403
    if server != 200:
        api.refuses[f"guilds/{GUILD}"] = server
    await queue.enqueue("delivery-1", "issues", payloads.issue_event("opened"))

    async with a_worker_process(migrated, Halts()):
        async with asyncio.timeout(20):
            while (await events(db_session))[0][1] == 0:
                await asyncio.sleep(0.05)

    assert await events(db_session) == [(status, attempts)]
