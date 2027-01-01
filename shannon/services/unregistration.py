"""Undoing the binding between a repository and a Discord server.

What makes this safe to offer is not the Discord role. It is that the caller has proved to GitHub
that they hold admin on the repository, which is the one thing a role cannot establish and `/link`
cannot either.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shannon.db.stores.repositories import RepositoryStore
from shannon.db.stores.tracked_items import TrackedItemStore
from shannon.domain.errors import (
    NotProvenError,
    NotRegisteredError,
    RepositoryMismatchError,
)
from shannon.github import people

logger = logging.getLogger(__name__)


class ReadsPermissions(Protocol):
    """What one GitHub account may do to one repository.

    The only question asked of GitHub on the unregister path, so the service that can destroy a
    binding holds no handle that can also write a label.
    """

    async def permission_for(self, owner: str, name: str, login: str) -> str: ...


@dataclass(frozen=True, slots=True)
class UnregisterOutcome:
    """What was unbound, so the reply can say what has just been lost."""

    full_name: str
    threads_orphaned: int


class RepositoryUnregistrationService:
    """Unbinds a repository from a server, once somebody has proved they may."""

    def __init__(
        self, sessionmaker: async_sessionmaker[AsyncSession], github: ReadsPermissions
    ) -> None:
        self._sessionmaker = sessionmaker
        self._github = github

    async def unregister(self, *, guild_id: int, full_name: str, login: str) -> UnregisterOutcome:
        """Check the caller holds admin on the bound repository, then unbind it.

        `full_name` is a confirmation rather than a lookup: unbinding is irreversible and it
        cascades, so whoever runs the command has to name the thing. `login` must be one GitHub
        itself vouched for a moment ago, because anybody with the Admin role in the server can
        write what they like into `user_links`.
        """
        async with self._sessionmaker() as session:
            stored = await RepositoryStore(session).get_by_guild(guild_id)
        if stored is None:
            raise NotRegisteredError("This server has no repository registered.")

        if stored.repo_name.casefold() != full_name.strip().casefold():
            raise RepositoryMismatchError(
                f"This server is registered to {stored.repo_name}, not {full_name.strip()}. "
                "Run /unregister with the repository's full name to confirm.",
                logged=f"This server is registered to {stored.repo_name}, not to what was typed.",
            )

        owner, _, name = stored.repo_name.partition("/")
        permission = await self._github.permission_for(owner, name, login)
        if permission != people.ADMIN:
            logger.info(
                "refusing to unregister %s for github:%s, who has %r",
                stored.repo_name,
                login,
                permission,
            )
            raise NotProvenError(
                f"You are signed in as {login}, who does not have admin on {stored.repo_name}. "
                "Only somebody who can administer the repository can unregister it."
            )

        orphaned = await self._unbind(stored.id)
        logger.info(
            "unregistered %s from guild %s at the request of github:%s",
            stored.repo_name,
            guild_id,
            login,
        )
        return UnregisterOutcome(full_name=stored.repo_name, threads_orphaned=orphaned)

    async def _unbind(self, repository_id: int) -> int:
        """Delete the binding, counting the threads it leaves behind.

        Counted before the delete: the foreign keys cascade from `repositories` through
        `channel_mappings` and `tracked_items` on to the assignments and mirrored notes. The
        Discord threads themselves are untouched and stay in the channel.

        What is keyed by guild rather than by repository stays: `user_links`, `team_links`,
        `muted_members`, `verified_identities`, `board_authorizations`, `reminders` and any
        outstanding one-time links, whichever command issued them.
        A decision rather than an oversight. A server that unbinds one repository to bind
        another keeps who its members are on GitHub and who asked not to be pinged, and
        re-proving all of it would cost every member a browser visit for nothing.
        """
        async with self._sessionmaker() as session, session.begin():
            repositories = RepositoryStore(session)
            # The items before the repository row, the order an item sync and a board link take
            # them in. The delete locks the row first and the items only as it cascades, so it
            # could hold the row while a sync holding an item waited on it. `hold_every_item`.
            await TrackedItemStore(session).hold_every_item(repository_id)
            orphaned = await repositories.count_items(repository_id)
            await repositories.remove(repository_id)
        return orphaned
