from __future__ import annotations

import asyncio
import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import inspect, make_url, text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from shannon.db.base import Base
from shannon.domain.enums import DeliveryStatus

pytestmark = pytest.mark.integration

ROOT = Path(__file__).parents[2]
SCRATCH_DATABASE = "shannon_migration_check"

# These tests are deliberately synchronous. Alembic's env.py drives the migration with
# asyncio.run, which cannot be called from inside a running event loop.


@pytest.fixture
def migration_url(database_url: str) -> Iterator[str]:
    """A throwaway database with nothing in it, so migrations start from truly empty."""
    base = make_url(database_url)
    # str() on a SQLAlchemy URL masks the password as literal asterisks, which then get sent
    # to the server as the password.
    admin = base.set(database="postgres").render_as_string(hide_password=False)
    scratch = base.set(database=SCRATCH_DATABASE).render_as_string(hide_password=False)

    asyncio.run(_recreate(admin, SCRATCH_DATABASE))
    try:
        yield scratch
    finally:
        asyncio.run(_drop(admin, SCRATCH_DATABASE))


def alembic_config(url: str) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    # Both paths are made absolute because the working directory in CI is not guaranteed.
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.set_main_option("sqlalchemy.url", url)
    return config


def test_migrations_apply_to_an_empty_database(migration_url: str) -> None:
    command.upgrade(alembic_config(migration_url), "head")

    tables = asyncio.run(_table_names(migration_url))
    assert tables == {
        "alembic_version",
        "board_authorizations",
        "channel_mappings",
        "github_installations",
        "identity_verifications",
        "item_assignments",
        "logged_conversations",
        "logged_messages",
        "mirrored_notes",
        "muted_members",
        "reminders",
        "repositories",
        "team_links",
        "tracked_items",
        "user_links",
        "verified_identities",
        "webhook_events",
    }


def test_the_migration_and_the_models_agree(migration_url: str) -> None:
    """The check that stops the two drifting apart.

    An ORM change without a matching revision produces a diff here, which is the failure that
    would otherwise only show up as a confusing error in production.
    """
    command.upgrade(alembic_config(migration_url), "head")

    differences = asyncio.run(_diff(migration_url))

    assert differences == [], f"migration does not match the models: {differences}"


def test_the_live_index_covers_exactly_the_live_statuses(migration_url: str) -> None:
    """The one thing the schema diff above cannot see, and the models say it can.

    Alembic's PostgreSQL comparison ignores an index's WHERE clause, so widening, narrowing or
    deleting the predicate on `ix_webhook_events_live` all leave `compare_metadata` answering
    with nothing. That index is what keeps the lease off a full table scan, and its predicate is
    the whole reason it stays small however long deliveries are kept, so it is worth reading out
    of the database rather than trusting.

    Read from `pg_indexes` rather than from the model, so what is checked is what a deployment
    actually has: a sixth delivery status added to `live()` without a migration fails here.
    """
    command.upgrade(alembic_config(migration_url), "head")

    definition = asyncio.run(_index_definition(migration_url, "ix_webhook_events_live"))

    assert definition is not None, "the index the lease depends on is not there"
    named = set(re.findall(r"'([A-Z_]+)'::", definition))
    assert named == {status.value for status in DeliveryStatus.live()}, definition


def test_the_thread_lookups_have_an_index_to_use(migration_url: str) -> None:
    """The indexes 0024 added, read out of the database rather than out of the models.

    0004 dropped the first of these saying it would come back in the same revision as the query
    that needed it. That query arrived eight days later and the index did not, and nothing was
    watching, so the promise was the only record and it was in a migration nobody reopens. This
    is the record now: the index, and the query it is for.

    The partial one needs reading out of `pg_indexes` for the reason the test above gives -
    Alembic's comparison ignores a WHERE clause, so a predicate that stopped matching the query
    would leave the schema diff answering with nothing.
    """
    command.upgrade(alembic_config(migration_url), "head")

    wanted = {
        # `locate`, so every workflow command and every `/label` autocomplete keystroke.
        "ix_tracked_items_discord_thread_id": "(discord_thread_id)",
        # `forget_channel`, once per channel Discord deletes.
        "ix_tracked_items_discord_channel_id": "(discord_channel_id)",
        # `open_for_thread`, once per captured message.
        "ix_logged_conversations_open_thread": "(discord_thread_id) WHERE (stopped_at IS NULL)",
    }
    for name, shape in wanted.items():
        definition = asyncio.run(_index_definition(migration_url, name))
        assert definition is not None, f"{name} is not there"
        assert definition.endswith(shape), definition


def test_every_item_starts_with_no_choice_of_lines_made(migration_url: str) -> None:
    """0038's default, read out of the database: Alembic's comparison ignores server defaults.

    Issue #163. The empty object is the decision that every existing thread follows the defaults
    from the moment this ships - tag and commit lines going quiet everywhere - and a default that
    stopped being `{}` would quietly backfill a choice nobody made.
    """
    command.upgrade(alembic_config(migration_url), "head")

    nullable, default = asyncio.run(_column(migration_url, "tracked_items", "tracking"))

    assert nullable == "NO"
    assert default == "'{}'::jsonb"


def test_a_proof_from_before_0039_did_not_come_through_discord(migration_url: str) -> None:
    """0039's default, read out of the database: Alembic's comparison ignores server defaults.

    Issue #94. A proof is about to be able to let somebody in, and before `0033` a forwarded link
    signed in whoever clicked it, so nothing on an older row says whose account it really names.
    A default that stopped being false would hand every one of those rows the benefit of a doubt
    that only ever raises access.
    """
    command.upgrade(alembic_config(migration_url), "head")

    nullable, default = asyncio.run(
        _column(migration_url, "verified_identities", "through_discord")
    )

    assert nullable == "NO"
    assert default == "false"


def test_a_proof_already_kept_is_not_backfilled_as_one_that_came_through_discord(
    migration_url: str,
) -> None:
    """The same decision for a row that was there when `0039` ran, which is the row it is for.

    Rows written between `0033` and `0039` are genuine, and nothing on them says so either, so
    they are treated as the older ones are: their members run `/link` once more.
    """
    config = alembic_config(migration_url)
    command.upgrade(config, "0038")
    asyncio.run(
        _run(
            migration_url,
            "INSERT INTO verified_identities "
            "(discord_guild_id, discord_user_id, github_login, github_user_id, verified_at) "
            "VALUES (1, 42, 'octocat', 583231, now())",
        )
    )

    command.upgrade(config, "head")

    assert (
        asyncio.run(_run(migration_url, "SELECT through_discord FROM verified_identities")) is False
    )


def test_a_conversation_learns_its_channel_only_from_an_item_still_in_its_thread(
    migration_url: str,
) -> None:
    """0040's fill. Issue #306.

    A conversation whose item still points at its thread is in that item's channel. One whose
    item has since moved to another thread is not, since a relocation leaves the conversation on
    the old thread in the old channel. Filled from the item, the new channel would be named, and
    a deleted channel would stop the wrong conversation, which is the bug. It stays unknown, and
    the next channel deletion asks Discord.
    """
    config = alembic_config(migration_url)
    command.upgrade(config, "0039")
    for statement in (
        "INSERT INTO repositories (id, github_repo_id, repo_name, repo_url, discord_guild_id) "
        "VALUES (1, 10, 'octocat/hello', 'https://github.com/octocat/hello', 1)",
        # Item 1 is still in thread 500, in channel 98. Item 2 was moved: it now points at
        # thread 601 in channel 4242, and its conversation is on thread 600.
        "INSERT INTO tracked_items (id, repository_id, github_object_id, github_object_type, "
        "github_object_number, github_url, title, github_state, status, priority, "
        "discord_thread_id, discord_channel_id) VALUES "
        "(1, 1, 801, 'ISSUE', 1, 'https://github.com/octocat/hello/issues/1', 'One', 'open', "
        "'BACKLOG', 'UNSET', 500, 98), "
        "(2, 1, 802, 'ISSUE', 2, 'https://github.com/octocat/hello/issues/2', 'Two', 'open', "
        "'BACKLOG', 'UNSET', 601, 4242)",
        "INSERT INTO logged_conversations (id, tracked_item_id, discord_thread_id, "
        "started_by_discord_user_id, started_at) VALUES (1, 1, 500, 7, now()), "
        "(2, 2, 600, 7, now())",
    ):
        asyncio.run(_run(migration_url, statement))

    command.upgrade(config, "head")

    still_there = "SELECT discord_channel_id FROM logged_conversations WHERE id = 1"
    moved_on = "SELECT discord_channel_id FROM logged_conversations WHERE id = 2"
    assert asyncio.run(_run(migration_url, still_there)) == 98
    assert asyncio.run(_run(migration_url, moved_on)) is None


def test_a_pull_request_from_before_0041_is_in_no_stack(migration_url: str) -> None:
    """0041 fills nothing, and nor does 0042. Issue #289.

    GitHub is the only source for a stack, so a row from before learns its place from a later
    delivery. Both counters start level, so no block is owed a redraw it does not need, and the
    row counts as listed, so nothing leaves it out of a block before a list has been read.
    """
    config = alembic_config(migration_url)
    command.upgrade(config, "0040")
    for statement in (
        "INSERT INTO repositories (id, github_repo_id, repo_name, repo_url, discord_guild_id) "
        "VALUES (1, 10, 'octocat/hello', 'https://github.com/octocat/hello', 1)",
        "INSERT INTO tracked_items (id, repository_id, github_object_id, github_object_type, "
        "github_object_number, github_url, title, github_state, status, priority) VALUES "
        "(1, 1, 801, 'PR', 1, 'https://github.com/octocat/hello/pull/1', 'One', 'open', "
        "'BACKLOG', 'UNSET')",
    ):
        asyncio.run(_run(migration_url, statement))

    command.upgrade(config, "head")

    placed = (
        "SELECT coalesce(stack_number, stack_position, stack_size) IS NULL AND stack_native IS NULL"
        " AND pr_base_ref IS NULL AND pr_head_ref IS NULL AND pr_names_stack IS NULL"
        " AND stack_revision = 0 AND stack_shown_revision = 0 AND stack_listed"
        " AND stack_thread_seen IS NULL AND stack_place_revision = 0"
        " AND stack_payload_updated_at IS NULL AND stack_payload_delivery_id IS NULL"
        " FROM tracked_items WHERE id = 1"
    )
    assert asyncio.run(_run(migration_url, placed)) is True


def test_going_back_from_0042_clears_the_chains_and_keeps_the_stacks(migration_url: str) -> None:
    """The build at 0041 would draw a chain's place as a GitHub stack's. Issue #289."""
    config = alembic_config(migration_url)
    command.upgrade(config, "0042")
    for statement in (
        "INSERT INTO repositories (id, github_repo_id, repo_name, repo_url, discord_guild_id) "
        "VALUES (1, 10, 'octocat/hello', 'https://github.com/octocat/hello', 1)",
        "INSERT INTO tracked_items (id, repository_id, github_object_id, github_object_type, "
        "github_object_number, github_url, title, github_state, status, priority, stack_number, "
        "stack_position, stack_size, stack_native, stack_thread_seen, stack_revision) VALUES "
        "(1, 1, 801, 'PR', 1, 'https://github.com/octocat/hello/pull/1', 'One', 'open', "
        "'BACKLOG', 'UNSET', 1, 1, 2, false, 501, 3), "
        "(2, 1, 802, 'PR', 2, 'https://github.com/octocat/hello/pull/2', 'Two', 'open', "
        "'BACKLOG', 'UNSET', 42, 1, 2, true, 502, 3)",
    ):
        asyncio.run(_run(migration_url, statement))

    command.downgrade(config, "0041")

    read = (
        "SELECT concat_ws(' ', coalesce(stack_number, 0), coalesce(stack_position, 0), "
        "coalesce(stack_size, 0), coalesce(stack_native::text, 'none'), "
        "coalesce(stack_thread_seen, 0), stack_revision) FROM tracked_items WHERE id = "
    )
    assert asyncio.run(_run(migration_url, read + "1")) == "0 0 0 none 0 4"
    assert asyncio.run(_run(migration_url, read + "2")) == "42 1 2 true 502 3"


def test_0043_fills_nothing_and_goes_back(migration_url: str) -> None:
    """A delivery from before says nothing about its subject, and the queue is kept both ways."""
    config = alembic_config(migration_url)
    command.upgrade(config, "0042")
    stored = (
        "INSERT INTO webhook_events (id, github_delivery_id, event_type, payload_hash, status, "
        "payload) VALUES (1, 'before', 'issues', 'x', 'PENDING', '{}')"
    )
    asyncio.run(_run(migration_url, stored))

    command.upgrade(config, "0043")
    assert asyncio.run(_run(migration_url, "SELECT subject IS NULL FROM webhook_events")) is True

    command.downgrade(config, "0042")
    kept = "SELECT status FROM webhook_events WHERE github_delivery_id = 'before'"
    assert asyncio.run(_run(migration_url, kept)) == "PENDING"


@pytest.mark.parametrize(
    "column", ["stack_revision", "stack_shown_revision", "stack_place_revision"]
)
def test_every_stack_counter_starts_at_nothing(migration_url: str, column: str) -> None:
    """0041's defaults, read out of the database: Alembic's comparison ignores server defaults."""
    command.upgrade(alembic_config(migration_url), "head")

    nullable, default = asyncio.run(_column(migration_url, "tracked_items", column))

    assert nullable == "NO"
    assert default == "0"


def test_a_layer_counts_as_listed_until_a_list_leaves_it_out(migration_url: str) -> None:
    command.upgrade(alembic_config(migration_url), "head")

    nullable, default = asyncio.run(_column(migration_url, "tracked_items", "stack_listed"))

    assert nullable == "NO"
    assert default == "true"


def test_a_layer_is_placed_whole_or_not_at_all(migration_url: str) -> None:
    """0041's check, read out of the database: Alembic's comparison does not see CHECK.

    A stack number with no place in it cannot be drawn, and a place outside the stack's size is
    no place, so the database refuses both rather than leave the reconcile to read one back.
    """
    command.upgrade(alembic_config(migration_url), "head")

    definition = asyncio.run(
        _run(
            migration_url,
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conname = 'ck_tracked_items_stack_whole'",
        )
    )

    assert isinstance(definition, str), "the check is not there"
    for clause in (
        "stack_number IS NULL",
        "stack_position IS NOT NULL",
        "stack_size IS NOT NULL",
        "stack_native IS NOT NULL",
        "stack_position >= 1",
        "stack_position <= stack_size",
    ):
        assert clause in definition, definition


def test_migrations_roll_back(migration_url: str) -> None:
    config = alembic_config(migration_url)
    command.upgrade(config, "head")

    command.downgrade(config, "base")

    assert asyncio.run(_table_names(migration_url)) == {"alembic_version"}


def test_migrations_are_reapplyable_after_a_rollback(migration_url: str) -> None:
    config = alembic_config(migration_url)
    command.upgrade(config, "head")
    command.downgrade(config, "base")

    command.upgrade(config, "head")

    assert asyncio.run(_diff(migration_url)) == []


def test_there_is_exactly_one_head() -> None:
    """Two heads mean two revisions claim the same parent, and `upgrade head` becomes ambiguous."""
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(alembic_config("postgresql+asyncpg://unused/unused"))

    assert len(script.get_heads()) == 1


async def _index_definition(url: str, name: str) -> str | None:
    engine = create_async_engine(url, poolclass=NullPool)
    async with engine.connect() as connection:
        found = await connection.scalar(
            text("SELECT indexdef FROM pg_indexes WHERE indexname = :name"), {"name": name}
        )
    await engine.dispose()
    return found


async def _column(url: str, table: str, column: str) -> tuple[str, str]:
    """Whether a column may be null, and its default, as PostgreSQL holds them."""
    engine = create_async_engine(url, poolclass=NullPool)
    async with engine.connect() as connection:
        found = (
            await connection.execute(
                text(
                    "SELECT is_nullable, column_default FROM information_schema.columns "
                    "WHERE table_name = :table AND column_name = :column"
                ),
                {"table": table, "column": column},
            )
        ).one()
    await engine.dispose()
    return found[0], found[1]


async def _run(url: str, statement: str) -> object:
    """One statement in its own transaction, and the first column of what it answered, if any."""
    engine = create_async_engine(url, poolclass=NullPool)
    async with engine.begin() as connection:
        result = await connection.execute(text(statement))
        found = result.scalar() if result.returns_rows else None
    await engine.dispose()
    return found


async def _recreate(admin_url: str, name: str) -> None:
    engine = create_async_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    async with engine.connect() as connection:
        await connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        await connection.execute(text(f'CREATE DATABASE "{name}"'))
    await engine.dispose()


async def _drop(admin_url: str, name: str) -> None:
    engine = create_async_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    async with engine.connect() as connection:
        await connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    await engine.dispose()


async def _table_names(url: str) -> set[str]:
    engine = create_async_engine(url, poolclass=NullPool)
    async with engine.connect() as connection:
        names = await connection.run_sync(lambda sync: set(inspect(sync).get_table_names()))
    await engine.dispose()
    return names


async def _diff(url: str) -> list:
    engine = create_async_engine(url, poolclass=NullPool)
    async with engine.connect() as connection:
        differences = await connection.run_sync(
            lambda sync: compare_metadata(MigrationContext.configure(sync), Base.metadata)
        )
    await engine.dispose()
    return differences
