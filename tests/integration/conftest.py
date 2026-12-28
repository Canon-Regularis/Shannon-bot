"""Fixtures for the tier that needs a real PostgreSQL.

The database fixtures live here rather than in the root conftest because nothing under
tests/unit uses them. Keeping them out of reach is what makes a unit test that secretly needs a
database fail at collection instead of quietly skipping.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from shannon.db.base import Base
from shannon.db.models import Repository
from shannon.db.session import build_sessionmaker
from shannon.discord_bot.formatting import format_assignee_ping, format_reviewer_ping
from shannon.domain.enums import ActorRole, ObjectType
from shannon.github.webhooks.issues import parse_issue_event
from shannon.github.webhooks.pull_request import parse_pull_request_event
from shannon.services.delivery.queue import WebhookDeliveryQueue
from shannon.services.sync.items import ItemSyncService, build_item_sync
from shannon.services.sync.notifications import ActorNotifier
from shannon.services.sync.policies import IssuePolicy, PullRequestPolicy
from tests.fakes.github import FakeGitHubClient
from tests.fakes.threads import FakeThreadGateway
from tests.support import github_payloads as payloads
from tests.support.db import map_channel, register_repository
from tests.support.layers import Layers
from tests.support.stack import registered_stack

# Every table, and it has to stay every table: one left out here is one whose rows survive into
# the next test, which shows up as a test passing or failing according to what ran before it.
TABLES = (
    "reminders",
    "logged_messages",
    "logged_conversations",
    "item_assignments",
    "mirrored_notes",
    "tracked_items",
    "channel_mappings",
    "user_links",
    "team_links",
    "muted_members",
    "webhook_events",
    "identity_verifications",
    "verified_identities",
    "board_authorizations",
    "github_installations",
    "repositories",
)


@pytest.fixture(scope="session")
def database_url() -> str:
    url = os.environ.get("SHANNON_TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.skip("SHANNON_TEST_DATABASE_URL is not set")
    return url


@pytest.fixture(scope="session")
def prepared_database(database_url: str) -> str:
    """Rebuild the schema once per test session, straight from the models."""

    async def rebuild() -> None:
        engine = create_async_engine(database_url, poolclass=NullPool)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)
            await connection.run_sync(Base.metadata.create_all)
        await engine.dispose()

    asyncio.run(rebuild())
    return database_url


@pytest_asyncio.fixture
async def db_engine(prepared_database: str) -> AsyncIterator[AsyncEngine]:
    """An engine on an empty database.

    Built and disposed inside each test's own event loop, because pooled asyncpg connections
    cannot cross loops. Pooling within a test is what keeps the integration tier from paying a
    fresh connection handshake for every session the services open.
    """
    engine = create_async_engine(prepared_database, pool_size=10, max_overflow=10)
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f"TRUNCATE {', '.join(TABLES)} RESTART IDENTITY CASCADE"))
        yield engine
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def db_session(db_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """A session built the way production builds them (#268).

    With SQLAlchemy's default of autoflush on, a store that forgot a flush it needs would pass
    here and read stale rows in production.
    """
    async with build_sessionmaker(db_engine)() as session:
        yield session


@pytest.fixture
def db_sessionmaker(db_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return build_sessionmaker(db_engine)


@pytest.fixture
def queue(db_sessionmaker: async_sessionmaker[AsyncSession]) -> WebhookDeliveryQueue:
    return WebhookDeliveryQueue(db_sessionmaker)


@pytest.fixture
async def registered(db_session: AsyncSession) -> Repository:
    """A repository with both channel mappings, as /register then /set_channel leave things."""
    repository = await register_repository(db_session)
    await map_channel(db_session, repository, ObjectType.ISSUE, channel_id=98)
    return repository


@pytest.fixture
def threads() -> FakeThreadGateway:
    return FakeThreadGateway()


@pytest_asyncio.fixture
async def layers(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    threads: FakeThreadGateway,
) -> AsyncIterator[Layers]:
    """A registered repository taking deliveries, with no pull request in it yet. Issue #289."""
    github = FakeGitHubClient()
    async with registered_stack(db_engine, db_session, threads, github=github) as client:
        yield Layers(client, github, threads, db_sessionmaker)


@pytest.fixture
def sync_service(
    db_sessionmaker: async_sessionmaker[AsyncSession], threads: FakeThreadGateway
) -> ItemSyncService:
    """Pull request sync without the notifier, for tests that are not about pinging."""
    return build_item_sync(db_sessionmaker, threads, PullRequestPolicy())


@pytest.fixture
def notifying_sync_service(
    db_sessionmaker: async_sessionmaker[AsyncSession], threads: FakeThreadGateway
) -> ItemSyncService:
    return build_item_sync(
        db_sessionmaker,
        threads,
        PullRequestPolicy(),
        ActorNotifier(
            db_sessionmaker, threads, role=ActorRole.REVIEWER, render=format_reviewer_ping
        ),
    )


@pytest.fixture
def issue_service(
    db_sessionmaker: async_sessionmaker[AsyncSession], threads: FakeThreadGateway
) -> ItemSyncService:
    return build_item_sync(db_sessionmaker, threads, IssuePolicy())


@pytest.fixture
def notifying_issue_service(
    db_sessionmaker: async_sessionmaker[AsyncSession], threads: FakeThreadGateway
) -> ItemSyncService:
    return build_item_sync(
        db_sessionmaker,
        threads,
        IssuePolicy(),
        ActorNotifier(
            db_sessionmaker, threads, role=ActorRole.ASSIGNEE, render=format_assignee_ping
        ),
    )


@pytest.fixture
def pr_event():
    def build(action: str = "opened", **overrides: object):
        snapshot = parse_pull_request_event(
            action, payloads.pull_request_event(action, **overrides)
        )
        assert snapshot is not None, f"payload for {action} did not parse"
        return snapshot

    return build


@pytest.fixture
def issue_event():
    def build(action: str = "opened", **overrides: object):
        snapshot = parse_issue_event(action, payloads.issue_event(action, **overrides))
        assert snapshot is not None, f"payload for {action} did not parse"
        return snapshot

    return build


@pytest.fixture
async def thread_id(registered: Repository, sync_service: ItemSyncService, pr_event) -> int:
    """A pull request already mirrored, which is where most of these tests start."""
    result = await sync_service.sync(pr_event("opened"))
    assert result.thread_id is not None
    return result.thread_id
