from __future__ import annotations

import logging
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shannon.db.stores.channel_mappings import ChannelMappingStore
from shannon.db.stores.installations import InstallationStore
from shannon.db.stores.repositories import RepositoryStore
from shannon.domain.enums import ObjectType
from shannon.domain.errors import (
    DuplicateRegistrationError,
    NotInstalledError,
    NotProvenError,
)
from shannon.domain.models import RepositorySnapshot
from shannon.github import people
from shannon.github.errors import GitHubError, GitHubRefusedError, GitHubUnavailableError
from shannon.github.installations import Installation
from shannon.github.urls import parse_repository_url

# Where somebody is sent to install the App. The slug is read from GitHub rather than
# configured, so the URL is built rather than written down whole.
INSTALL_URL = "https://github.com/apps/{slug}/installations/new"

logger = logging.getLogger(__name__)


class ReadsRepositories(Protocol):
    """Reading a repository, and what one account may do to it.

    Two questions and no more, so the service that can bind a repository holds nothing that could
    write to one. The same shape as `unregistration.ReadsPermissions`, widened by the one call
    this path also needs.
    """

    async def get_repository(
        self, owner: str, name: str, *, account: str = ""
    ) -> RepositorySnapshot: ...

    async def permission_for(self, owner: str, name: str, login: str) -> str: ...


class FindsInstallations(Protocol):
    """Asking GitHub whether the App is installed on a repository, and what it is called."""

    async def installed_on(self, owner: str, name: str) -> Installation | None: ...

    async def app_slug(self) -> str: ...


@dataclass(frozen=True, slots=True)
class RegistrationResult:
    repository_id: int
    full_name: str
    html_url: str
    pr_channel_id: int


class RepositoryRegistrationService:
    """Binds one GitHub repository to one Discord guild."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        github: ReadsRepositories,
        installations: FindsInstallations | None = None,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._github = github
        # Left out, the installation check is skipped and a 404 from reading the repository
        # speaks for itself.
        self._installations = installations

    async def register(
        self, *, guild_id: int, channel_id: int, link: str, login: str
    ) -> RegistrationResult:
        """Register a repository against a guild, for somebody GitHub says administers it.

        Raises UnparseableLinkError for a bad link, NotInstalledError when the GitHub App is not
        installed on the repository or its installation is suspended, NotProvenError when `login`
        does not administer the repository, GitHubNotFoundError when it is installed and the
        repository still cannot be read, and
        DuplicateRegistrationError when either side of the binding is taken. The installation is
        checked before the repository is read: read first, a private repository answers 404 and
        the person goes and checks a link that was perfectly correct.

        The link may name a repository that has since been renamed or transferred (#371). GitHub
        sends such a link on, so everything after the lookup goes by the account and the name the
        repository has now. What is said before somebody is shown to administer it names it as the
        link does instead: where a private repository went is not for anybody else to learn.

        `login` must be one GitHub vouched for a moment ago rather than one out of `user_links`,
        for the reason `/unregister` gives: anybody with the Admin role in the server can put
        what they like in there. Issue #135.
        """
        ref = parse_repository_url(link)
        installation = await self._installation_for(ref.owner, ref.name)
        await self._remember(installation)
        if installation is not None and installation.suspended:
            # Said here, after the suspension is written down and before anything asks GitHub as
            # the App: a suspended installation mints no token, so every question after this one
            # would fail and the member would be told something untrue about why (#268).
            raise NotInstalledError(
                f"The GitHub App's installation covering {ref.owner}/{ref.name} is suspended, so "
                "this bot can read nothing there. Run /register again once it has been unsuspended "
                "on GitHub."
            )
        # Read before the permission is asked about, for the name it has now. Asked by the old one
        # under the new account, GitHub answers 404 for a repository renamed and then transferred,
        # and that reads as somebody who administers nothing.
        called = f"{ref.owner}/{ref.name}"
        with _failing_as(called):
            snapshot = await self._github.get_repository(
                ref.owner,
                ref.name,
                account=installation.account_login if installation is not None else "",
            )
            await self._refuse_anybody_who_does_not_administer(snapshot, login, called=called)

        async with self._sessionmaker() as session, session.begin():
            repositories = RepositoryStore(session)
            existing = await repositories.get_by_guild(guild_id)
            if existing is not None:
                raise DuplicateRegistrationError(
                    f"This server is already registered to {existing.repo_name}."
                )

            elsewhere = await repositories.get_by_github_id(snapshot.github_repo_id)
            if elsewhere is not None:
                raise DuplicateRegistrationError(
                    f"{snapshot.full_name} is already registered to another server."
                )

            try:
                repository = await repositories.add(
                    github_repo_id=snapshot.github_repo_id,
                    repo_name=snapshot.full_name,
                    repo_url=snapshot.html_url,
                    discord_guild_id=guild_id,
                    private=snapshot.private,
                    owner_id=snapshot.owner_id,
                )
            except IntegrityError as conflict:
                # Two people running /register at the same moment both get past the checks
                # above, so the database settles it. Either unique index can refuse: this server
                # taken, or this repository taken by another server. Which one is only in the
                # driver's error, so the loser is told it was one of the two and a retry says which.
                raise DuplicateRegistrationError(
                    "This server or this repository was registered a moment ago. "
                    "Run /register again to see which."
                ) from conflict
            await ChannelMappingStore(session).set(
                repository_id=repository.id,
                object_type=ObjectType.PR,
                discord_channel_id=channel_id,
            )
            result = RegistrationResult(
                repository_id=repository.id,
                full_name=snapshot.full_name,
                html_url=snapshot.html_url,
                pr_channel_id=channel_id,
            )

        logger.info(
            "registered %s to guild %s%s",
            result.full_name,
            guild_id,
            " (private)" if snapshot.private else "",
        )
        return result

    async def _remember(self, installation: Installation | None) -> None:
        """Write the installation down before anything asks GitHub a question as this bot.

        Before, and in its own transaction, because every token-bearing call below resolves its
        token through this row. It used to be written on the way past inside the transaction that
        does the binding, which is after the repository has already been read: on an owner whose
        row no webhook ever wrote, the first `/register` read the repository anonymously, and a
        private one answered 404 and was reported as a repository that does not exist.

        The permission check added for #135 makes that worse rather than better — an anonymous
        collaborators call is a guaranteed 404, which reads as `none`, so every first registration
        for a fresh owner would refuse somebody who does administer it.

        Whether it is suspended is written as GitHub said it, rather than left to the store's
        default. Passing nothing used to clear a suspension the map already held (#268). The
        account is GitHub's too, rather than the one in the link: after a transfer the link names
        somebody this installation does not cover (#371).
        """
        if installation is None:
            return
        async with self._sessionmaker() as session, session.begin():
            await InstallationStore(session).remember(
                installation_id=installation.installation_id,
                account_login=installation.account_login,
                account_id=installation.account_id,
                suspended=installation.suspended,
            )

    async def _refuse_anybody_who_does_not_administer(
        self, repository: RepositorySnapshot, login: str, *, called: str
    ) -> None:
        """Whether GitHub says this account administers the repository about to be bound.

        Admin is the only permission that may bind, and the same bar `/unregister` sets to unbind.
        Symmetric on purpose: mirroring a repository into a Discord channel is a disclosure, and
        whoever owns the repository is the one entitled to make it.

        Asked of GitHub every time rather than recorded, which is what makes the answer worth
        anything: a proof says who somebody is, and what they may do is re-derived. `permission_for`
        answers `none` to a 404, so an account GitHub has never heard of fails closed.

        `called` is what the person called the repository, and the refusal calls it that.
        """
        permission = await self._github.permission_for(repository.owner, repository.name, login)
        if permission == people.ADMIN:
            return
        logger.info(
            "refusing to register %s for github:%s, who has %r",
            repository.full_name,
            login,
            permission,
        )
        raise NotProvenError(
            f"You are signed in as {login}, who does not have admin on {called}. Only "
            "somebody who can administer the repository can mirror it into a Discord server."
        )

    async def _installation_for(self, owner: str, name: str) -> Installation | None:
        """Which installation covers this repository, refusing if none does."""
        if self._installations is None:
            return None

        installation = await self._installations.installed_on(owner, name)
        if installation is not None:
            return installation

        slug = await self._installations.app_slug()
        where = f" {INSTALL_URL.format(slug=slug)}" if slug else ""
        raise NotInstalledError(
            f"This bot cannot see {owner}/{name}. Install the GitHub App on it and run "
            f"/register again.{where}",
            logged="this bot cannot see the repository in the link.",
        )


@contextmanager
def _failing_as(called: str) -> Generator[None]:
    """Say that GitHub failed about `called`, and keep what it was really asked for the log.

    The two whose own words a reply repeats, and those words carry the address that was asked or
    the account a token was wanted for. Both are where the repository is now, which the person
    running the command may have no right to know (#371). The rest are replied to in fixed words.
    """
    try:
        yield
    except (GitHubUnavailableError, GitHubRefusedError) as error:
        raise GitHubError(
            f"It would not answer about {called}. Try again in a moment.", logged=error.logged
        ) from error
