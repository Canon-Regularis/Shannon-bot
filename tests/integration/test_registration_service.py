from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shannon.db.models import ChannelMapping, Repository
from shannon.db.stores.installations import InstallationStore
from shannon.db.stores.repositories import RepositoryStore
from shannon.domain.enums import ObjectType
from shannon.domain.errors import (
    DuplicateRegistrationError,
    NotInstalledError,
    NotProvenError,
    UnparseableLinkError,
)
from shannon.domain.models import RepositorySnapshot
from shannon.github.errors import GitHubNotFoundError
from shannon.github.installations import Installation
from shannon.github.webhooks.pull_request import parse_pull_request_event
from shannon.services.registration import RepositoryRegistrationService
from shannon.services.sync.items import build_item_sync
from shannon.services.sync.policies import PullRequestPolicy
from tests.fakes.github import FakeGitHubClient
from tests.fakes.threads import FakeThreadGateway
from tests.support import github_payloads as payloads
from tests.support.db import blocked_on_a_row, link_board

pytestmark = pytest.mark.integration

REPO_LINK = "https://github.com/Canon-Regularis/Shannon-bot"
# Whoever GitHub said was at the keyboard. Every test here is about something other than the
# proof, and the fake answers `admin` for anybody unless a test says otherwise (#135).
OCTOCAT = "octocat"
SNAPSHOT = RepositorySnapshot(
    github_repo_id=1255504909,
    owner="Canon-Regularis",
    name="Shannon-bot",
    html_url=REPO_LINK,
)


@pytest.fixture
def github() -> FakeGitHubClient:
    return FakeGitHubClient(repositories={"canon-regularis/shannon-bot": SNAPSHOT})


@pytest.fixture
def service(
    db_sessionmaker: async_sessionmaker[AsyncSession], github: FakeGitHubClient
) -> RepositoryRegistrationService:
    return RepositoryRegistrationService(db_sessionmaker, github)


async def test_registration_stores_repository_and_pr_channel(
    service: RepositoryRegistrationService, db_session: AsyncSession
) -> None:
    result = await service.register(guild_id=1, channel_id=10, login=OCTOCAT, link=REPO_LINK)

    assert result.full_name == "Canon-Regularis/Shannon-bot"
    assert result.pr_channel_id == 10

    repository = await db_session.scalar(select(Repository))
    assert repository is not None
    assert repository.github_repo_id == SNAPSHOT.github_repo_id
    assert repository.repo_name == "Canon-Regularis/Shannon-bot"
    assert repository.discord_guild_id == 1

    mapping = await db_session.scalar(select(ChannelMapping))
    assert mapping is not None
    assert mapping.object_type == ObjectType.PR
    assert mapping.discord_channel_id == 10


async def test_a_deep_link_still_registers_the_repository(
    service: RepositoryRegistrationService,
) -> None:
    result = await service.register(
        guild_id=1, channel_id=10, login=OCTOCAT, link=f"{REPO_LINK}/pull/7/files"
    )

    assert result.full_name == "Canon-Regularis/Shannon-bot"


async def test_second_registration_in_the_same_guild_is_rejected(
    service: RepositoryRegistrationService, github: FakeGitHubClient, db_session: AsyncSession
) -> None:
    github.repositories["other/repo"] = RepositorySnapshot(
        github_repo_id=999, owner="other", name="repo", html_url="https://github.com/other/repo"
    )
    await service.register(guild_id=1, channel_id=10, login=OCTOCAT, link=REPO_LINK)

    with pytest.raises(DuplicateRegistrationError, match="already registered to"):
        await service.register(
            guild_id=1, channel_id=11, login=OCTOCAT, link="https://github.com/other/repo"
        )

    assert len((await db_session.scalars(select(Repository))).all()) == 1


async def test_same_repository_in_a_second_guild_is_rejected(
    service: RepositoryRegistrationService, db_session: AsyncSession
) -> None:
    await service.register(guild_id=1, channel_id=10, login=OCTOCAT, link=REPO_LINK)

    with pytest.raises(DuplicateRegistrationError, match="already registered to another server"):
        await service.register(guild_id=2, channel_id=20, login=OCTOCAT, link=REPO_LINK)

    assert len((await db_session.scalars(select(Repository))).all()) == 1


async def test_unknown_repository_is_rejected(service: RepositoryRegistrationService) -> None:
    with pytest.raises(GitHubNotFoundError):
        await service.register(
            guild_id=1, channel_id=10, login=OCTOCAT, link="https://github.com/who/what"
        )


async def test_invalid_link_never_reaches_github(
    service: RepositoryRegistrationService, github: FakeGitHubClient
) -> None:
    with pytest.raises(UnparseableLinkError):
        await service.register(
            guild_id=1, channel_id=10, login=OCTOCAT, link="https://gitlab.com/owner/repo"
        )

    assert github.repository_calls == []


async def test_a_rejected_registration_leaves_no_rows_behind(
    service: RepositoryRegistrationService, db_session: AsyncSession
) -> None:
    await service.register(guild_id=1, channel_id=10, login=OCTOCAT, link=REPO_LINK)

    with pytest.raises(DuplicateRegistrationError):
        await service.register(guild_id=2, channel_id=20, login=OCTOCAT, link=REPO_LINK)

    mappings = (await db_session.scalars(select(ChannelMapping))).all()
    assert len(mappings) == 1


async def test_a_burst_of_registrations_leaves_one_repository_and_no_raw_database_error(
    service: RepositoryRegistrationService, db_session: AsyncSession
) -> None:
    """A double-clicked /register, or a whole team running it at once.

    Whether any of them actually overlaps is up to the scheduler, so this is about the outcome
    rather than the path: one winner, one row, and nobody holding a database error. The test
    below is the one that guarantees the losing path is taken.
    """
    results = await asyncio.gather(
        *(
            service.register(guild_id=1, channel_id=10 + n, login=OCTOCAT, link=REPO_LINK)
            for n in range(8)
        ),
        return_exceptions=True,
    )

    unexpected = [
        r
        for r in results
        if isinstance(r, BaseException) and not isinstance(r, DuplicateRegistrationError)
    ]
    assert unexpected == [], (
        f"a concurrent /register raised a database error at somebody: {unexpected}"
    )

    winners = [r for r in results if not isinstance(r, BaseException)]
    assert len(winners) == 1, f"{len(winners)} callers were told they had registered the repository"
    assert len((await db_session.scalars(select(Repository))).all()) == 1
    assert len((await db_session.scalars(select(ChannelMapping))).all()) == 1


async def test_a_registration_that_commits_between_the_check_and_the_insert(
    service: RepositoryRegistrationService,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    db_session: AsyncSession,
) -> None:
    """The losing path, arranged rather than raced.

    Somebody else's row exists but has not committed, so every check this caller makes comes
    back empty and it inserts, which is where it stops and waits. The other transaction then
    commits and the unique index refuses. That is a real sequence and the only one that reaches
    the branch, and leaving it to eight concurrent callers reaches it on some runs and not on
    others, which shows up as coverage that moves on its own.
    """
    async with db_sessionmaker() as blocker:
        await blocker.begin()
        blocker.add(
            Repository(
                github_repo_id=SNAPSHOT.github_repo_id,
                repo_name=SNAPSHOT.full_name,
                repo_url=SNAPSHOT.html_url,
                discord_guild_id=1,
            )
        )
        await blocker.flush()

        racing = asyncio.create_task(
            service.register(guild_id=1, channel_id=10, login=OCTOCAT, link=REPO_LINK)
        )
        await blocked_on_a_row(
            db_sessionmaker,
            racing,
            because=(
                "the registration finished without ever blocking on the index, so the row it "
                "was meant to collide with was not there"
            ),
        )

        await blocker.commit()

    with pytest.raises(DuplicateRegistrationError, match="a moment ago"):
        await racing

    db_session.expire_all()
    assert len((await db_session.scalars(select(Repository))).all()) == 1


async def test_another_server_registering_the_repository_first_is_not_called_this_server(
    service: RepositoryRegistrationService,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    db_session: AsyncSession,
) -> None:
    """The same race lost on the repository's index rather than the server's.

    This server has no row at all, so the refusal must not say it was registered.
    """
    async with db_sessionmaker() as blocker:
        await blocker.begin()
        blocker.add(
            Repository(
                github_repo_id=SNAPSHOT.github_repo_id,
                repo_name=SNAPSHOT.full_name,
                repo_url=SNAPSHOT.html_url,
                discord_guild_id=2,
            )
        )
        await blocker.flush()

        racing = asyncio.create_task(
            service.register(guild_id=1, channel_id=10, login=OCTOCAT, link=REPO_LINK)
        )
        await blocked_on_a_row(
            db_sessionmaker,
            racing,
            because=(
                "the registration finished without ever blocking on the index, so the row it "
                "was meant to collide with was not there"
            ),
        )

        await blocker.commit()

    with pytest.raises(DuplicateRegistrationError) as refused:
        await racing

    assert str(refused.value) == (
        "This server or this repository was registered a moment ago. "
        "Run /register again to see which."
    )
    db_session.expire_all()
    rows = (await db_session.scalars(select(Repository))).all()
    assert [row.discord_guild_id for row in rows] == [2]


class TestARepositoryRenamedOnGitHub:
    """Webhooks find a repository by its numeric id, but /pr compares the link by name."""

    async def test_the_stored_name_follows_the_rename(
        self,
        registered: Repository,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        db_session: AsyncSession,
        threads: FakeThreadGateway,
    ) -> None:
        service = build_item_sync(db_sessionmaker, threads, PullRequestPolicy())
        # Read before expiring, or the attribute reload would be sync IO in an async test.
        repository_id = registered.id

        await service.sync(_renamed_to("Shannon"))

        db_session.expire_all()
        stored = await db_session.get(Repository, repository_id)
        assert stored is not None
        assert stored.repo_name == "Canon-Regularis/Shannon"
        assert stored.repo_url == "https://github.com/Canon-Regularis/Shannon"

    async def test_a_transfer_to_another_account_leaves_the_board_behind(
        self,
        registered: Repository,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        db_session: AsyncSession,
        threads: FakeThreadGateway,
    ) -> None:
        """Found reviewing #201, end to end through a delivery. The row follows the repository to
        its new owner, and the board it had stays with the old one rather than turning into the new
        owner's board of the same number."""
        await link_board(db_session, registered)
        service = build_item_sync(db_sessionmaker, threads, PullRequestPolicy())
        repository_id = registered.id

        await service.sync(_transferred_to("Someone-Else", owner_id=424242))

        db_session.expire_all()
        stored = await db_session.get(Repository, repository_id)
        assert stored is not None
        assert stored.repo_name == "Someone-Else/Shannon-bot"
        assert (stored.project_owner, stored.github_owner_id) == ("Canon-Regularis", 424242)

    async def test_an_unchanged_name_is_left_alone(
        self,
        registered: Repository,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        db_session: AsyncSession,
        threads: FakeThreadGateway,
        pr_event,
    ) -> None:
        service = build_item_sync(db_sessionmaker, threads, PullRequestPolicy())
        repository_id, before = registered.id, registered.updated_at

        await service.sync(pr_event("edited"))

        db_session.expire_all()
        stored = await db_session.get(Repository, repository_id)
        assert stored is not None and stored.updated_at == before

    async def test_a_stale_delivery_does_not_put_the_old_name_back(
        self,
        registered: Repository,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        db_session: AsyncSession,
        threads: FakeThreadGateway,
    ) -> None:
        """Every payload carries the name as it was when GitHub sent it, late ones included."""
        service = build_item_sync(db_sessionmaker, threads, PullRequestPolicy())
        repository_id = registered.id
        await service.sync(_renamed_to("Shannon", at="2026-08-12T12:00:00Z"))

        await service.sync(_at_the_old_name(at="2026-08-01T12:00:00Z"))

        db_session.expire_all()
        stored = await db_session.get(Repository, repository_id)
        assert stored is not None
        assert stored.repo_name == "Canon-Regularis/Shannon"


def _renamed_to(name: str, *, at: str | None = None):
    """The same repository, under the name GitHub reports after a rename."""
    payload = payloads.pull_request_event("edited", **({"updated_at": at} if at else {}))
    payload["repository"]["name"] = name
    payload["repository"]["full_name"] = f"Canon-Regularis/{name}"
    payload["repository"]["html_url"] = f"https://github.com/Canon-Regularis/{name}"
    snapshot = parse_pull_request_event("edited", payload)
    assert snapshot is not None
    return snapshot


def _transferred_to(owner: str, *, owner_id: int):
    """The same repository, handed to another account."""
    payload = payloads.pull_request_event("edited")
    payload["repository"]["owner"] = payloads.user(owner, owner_id)
    payload["repository"]["full_name"] = f"{owner}/{payloads.REPO}"
    payload["repository"]["html_url"] = f"https://github.com/{owner}/{payloads.REPO}"
    snapshot = parse_pull_request_event("edited", payload)
    assert snapshot is not None
    return snapshot


def _at_the_old_name(*, at: str):
    payload = payloads.pull_request_event("edited", updated_at=at)
    snapshot = parse_pull_request_event("edited", payload)
    assert snapshot is not None
    return snapshot


class FakeInstallations:
    """Stands in for the token minter, answering only what registration asks of it."""

    def __init__(
        self,
        *,
        installation: int | None = 42,
        suspended: bool = False,
        slug: str = "shannon-bot",
        now_under: str = "",
        account_id: int | None = None,
    ) -> None:
        self.installation = installation
        # Whose the repository is now, where that is not the owner asked about.
        self.now_under = now_under
        self.account_id = account_id
        self.suspended = suspended
        self.slug = slug
        self.asked: list[tuple[str, str]] = []

    async def installed_on(self, owner: str, name: str) -> Installation | None:
        self.asked.append((owner, name))
        if self.installation is None:
            return None
        return Installation(
            installation_id=self.installation,
            account_login=self.now_under or owner,
            account_id=self.account_id,
            suspended=self.suspended,
        )

    async def app_slug(self) -> str:
        return self.slug


class TestARepositoryTheAppIsNotInstalledOn:
    """Issue #98, and the reason the whole GitHub App exists here.

    Before this, a private repository answered 404 from `GET /repos/...` and the reply said GitHub
    could not find it. The person went and checked the spelling of a link that was correct, and
    nothing anywhere mentioned that the bot simply had no access.
    """

    async def test_it_is_refused_before_github_is_asked_about_the_repository(
        self, db_sessionmaker: async_sessionmaker[AsyncSession]
    ) -> None:
        """The order is the fix rather than an optimisation. Read first and a private repository
        reports as missing; ask first and the answer is both true and actionable."""
        github = FakeGitHubClient()
        service = RepositoryRegistrationService(
            db_sessionmaker, github, FakeInstallations(installation=None)
        )

        with pytest.raises(NotInstalledError):
            await service.register(
                guild_id=1, channel_id=99, login=OCTOCAT, link="https://github.com/acme/secret"
            )

        assert github.repository_calls == [], "it went looking for a repository it cannot see"

    async def test_the_reply_says_what_to_do_about_it(
        self, db_sessionmaker: async_sessionmaker[AsyncSession]
    ) -> None:
        service = RepositoryRegistrationService(
            db_sessionmaker, FakeGitHubClient(), FakeInstallations(installation=None)
        )

        with pytest.raises(NotInstalledError) as refusal:
            await service.register(
                guild_id=1, channel_id=99, login=OCTOCAT, link="https://github.com/acme/secret"
            )

        assert "acme/secret" in refusal.value.message
        assert "https://github.com/apps/shannon-bot/installations/new" in refusal.value.message
        assert "acme" not in refusal.value.logged

    async def test_a_deployment_whose_slug_could_not_be_read_still_says_the_useful_part(
        self, db_sessionmaker: async_sessionmaker[AsyncSession]
    ) -> None:
        """The link makes the message nicer and is not the message. Failing the command because
        GitHub would not say what the App is called would be the wrong trade."""
        service = RepositoryRegistrationService(
            db_sessionmaker, FakeGitHubClient(), FakeInstallations(installation=None, slug="")
        )

        with pytest.raises(NotInstalledError) as refusal:
            await service.register(
                guild_id=1, channel_id=99, login=OCTOCAT, link="https://github.com/acme/secret"
            )

        assert "Install the GitHub App" in refusal.value.message
        assert "https://github.com/apps" not in refusal.value.message

    async def test_nothing_is_written_down(
        self, db_sessionmaker: async_sessionmaker[AsyncSession], db_session: AsyncSession
    ) -> None:
        service = RepositoryRegistrationService(
            db_sessionmaker, FakeGitHubClient(), FakeInstallations(installation=None)
        )

        with pytest.raises(NotInstalledError):
            await service.register(
                guild_id=1, channel_id=99, login=OCTOCAT, link="https://github.com/acme/secret"
            )

        assert await RepositoryStore(db_session).get_by_guild(1) is None


class TestARepositoryTheAppCanSee:
    async def test_registering_records_the_installation_on_the_way_past(
        self, db_sessionmaker: async_sessionmaker[AsyncSession], db_session: AsyncSession
    ) -> None:
        """`/register` is the one command that always knows the answer, so it is the cheapest
        place to learn it. Every call about that owner afterwards resolves from the database."""
        service = RepositoryRegistrationService(
            db_sessionmaker,
            FakeGitHubClient(repositories={"canon-regularis/shannon-bot": SNAPSHOT}),
            FakeInstallations(installation=42),
        )

        await service.register(guild_id=1, channel_id=99, login=OCTOCAT, link=REPO_LINK)

        found = await InstallationStore(db_session).for_owner("Canon-Regularis")
        assert found is not None
        assert found.installation_id == 42

    async def test_the_owners_account_is_recorded(
        self, db_sessionmaker: async_sessionmaker[AsyncSession], db_session: AsyncSession
    ) -> None:
        """Found reviewing #201: what later tells a transfer from a renamed account."""
        service = RepositoryRegistrationService(
            db_sessionmaker,
            FakeGitHubClient(
                repositories={"canon-regularis/shannon-bot": replace(SNAPSHOT, owner_id=80922799)}
            ),
            FakeInstallations(installation=42),
        )

        await service.register(guild_id=1, channel_id=99, login=OCTOCAT, link=REPO_LINK)

        stored = await RepositoryStore(db_session).get_by_guild(1)
        assert stored is not None
        assert stored.github_owner_id == 80922799

    async def test_a_private_repository_is_recorded_as_private(
        self, db_sessionmaker: async_sessionmaker[AsyncSession], db_session: AsyncSession
    ) -> None:
        """The whole point of the issue, end to end: it registers rather than reporting as
        missing, and the row says what it is."""
        service = RepositoryRegistrationService(
            db_sessionmaker,
            FakeGitHubClient(
                repositories={"canon-regularis/shannon-bot": replace(SNAPSHOT, private=True)}
            ),
            FakeInstallations(installation=42),
        )

        await service.register(guild_id=1, channel_id=99, login=OCTOCAT, link=REPO_LINK)

        stored = await RepositoryStore(db_session).get_by_guild(1)
        assert stored is not None
        assert stored.private is True

    async def test_a_service_built_without_the_check_behaves_as_it_always_did(
        self, db_sessionmaker: async_sessionmaker[AsyncSession]
    ) -> None:
        """The seam is optional so that everything written before the App existed goes on working,
        including a deployment that has not set one up yet."""
        service = RepositoryRegistrationService(
            db_sessionmaker,
            FakeGitHubClient(repositories={"canon-regularis/shannon-bot": SNAPSHOT}),
        )

        result = await service.register(guild_id=1, channel_id=99, login=OCTOCAT, link=REPO_LINK)

        assert result.full_name == "Canon-Regularis/Shannon-bot"


class TestWhatGitHubSaysAboutASuspension:
    """`/register` writes the installation down, and used to write it down as running whatever
    GitHub said. Issue #268.

    It never passed a suspension, and the store read that silence as "not suspended", so a
    `/register` against a paused App cleared the row the suspend webhook had written. Every call
    for that owner then tried a mint GitHub refuses. GitHub says which it is in the same answer
    that names the installation, so the row now carries that. And a suspended installation is
    refused in so many words, after it is written down: nothing it does as the App can work.
    """

    def _service(
        self, db_sessionmaker: async_sessionmaker[AsyncSession], *, suspended: bool
    ) -> RepositoryRegistrationService:
        return RepositoryRegistrationService(
            db_sessionmaker,
            FakeGitHubClient(repositories={"canon-regularis/shannon-bot": SNAPSHOT}),
            FakeInstallations(installation=42, suspended=suspended),
        )

    async def _suspended_here(self, db_session: AsyncSession) -> bool:
        db_session.expire_all()
        found = await InstallationStore(db_session).for_owner("Canon-Regularis")
        assert found is not None
        return found.suspended

    async def test_a_known_suspension_survives_registering(
        self, db_sessionmaker: async_sessionmaker[AsyncSession], db_session: AsyncSession
    ) -> None:
        async with db_sessionmaker() as session, session.begin():
            await InstallationStore(session).remember(
                installation_id=42, account_login="Canon-Regularis", suspended=True
            )

        with pytest.raises(NotInstalledError, match="is suspended"):
            await self._service(db_sessionmaker, suspended=True).register(
                guild_id=1, channel_id=99, login=OCTOCAT, link=REPO_LINK
            )

        assert await self._suspended_here(db_session) is True
        assert await RepositoryStore(db_session).get_by_guild(1) is None, "it bound one anyway"

    async def test_a_suspension_github_reports_is_recorded(
        self, db_sessionmaker: async_sessionmaker[AsyncSession], db_session: AsyncSession
    ) -> None:
        """A suspend webhook this bot missed, learnt from the answer `/register` asks for."""
        with pytest.raises(NotInstalledError, match="is suspended"):
            await self._service(db_sessionmaker, suspended=True).register(
                guild_id=1, channel_id=99, login=OCTOCAT, link=REPO_LINK
            )

        assert await self._suspended_here(db_session) is True

    async def test_an_installation_github_says_is_running_clears_a_stale_suspension(
        self, db_sessionmaker: async_sessionmaker[AsyncSession], db_session: AsyncSession
    ) -> None:
        """The other stale direction: an unsuspend webhook this bot missed."""
        async with db_sessionmaker() as session, session.begin():
            await InstallationStore(session).remember(
                installation_id=42, account_login="Canon-Regularis", suspended=True
            )

        await self._service(db_sessionmaker, suspended=False).register(
            guild_id=1, channel_id=99, login=OCTOCAT, link=REPO_LINK
        )

        assert await self._suspended_here(db_session) is False


class TestALinkToWhereTheRepositoryUsedToBe:
    """Issue #371. GitHub sends the old link of a renamed or transferred repository on to where it
    is now, in a browser and here. What is saved and asked after that has to be about the account
    and the name it has now: the link names somebody its installation does not cover.
    """

    OLD_LINK = "https://github.com/acme/old"

    def _github(self, now: str) -> FakeGitHubClient:
        owner, name = now.split("/")
        here = RepositorySnapshot(
            github_repo_id=5, owner=owner, name=name, html_url=f"https://github.com/{now}"
        )
        return FakeGitHubClient(repositories={"acme/old": here})

    async def test_a_renamed_one_is_registered_under_its_new_name(
        self, db_sessionmaker: async_sessionmaker[AsyncSession], db_session: AsyncSession
    ) -> None:
        github = self._github("acme/new")

        result = await RepositoryRegistrationService(
            db_sessionmaker, github, FakeInstallations()
        ).register(guild_id=1, channel_id=99, login=OCTOCAT, link=self.OLD_LINK)

        assert result.full_name == "acme/new"
        assert github.permission_calls == [("acme/new", OCTOCAT)]
        stored = await RepositoryStore(db_session).get_by_guild(1)
        assert stored is not None
        assert stored.repo_name == "acme/new"

    @pytest.mark.parametrize("now", ["hubot/old", "hubot/new"])
    async def test_a_transferred_one_is_saved_and_asked_about_under_its_new_owner(
        self,
        db_sessionmaker: async_sessionmaker[AsyncSession],
        db_session: AsyncSession,
        now: str,
    ) -> None:
        """The second was renamed first, so the new owner and the old name were never an address
        together."""
        github = self._github(now)

        result = await RepositoryRegistrationService(
            db_sessionmaker, github, FakeInstallations(now_under="hubot", account_id=9)
        ).register(guild_id=1, channel_id=99, login=OCTOCAT, link=self.OLD_LINK)

        assert result.full_name == now
        assert github.repositories_read_as == ["hubot"]
        assert github.permission_calls == [(now, OCTOCAT)]
        installations = InstallationStore(db_session)
        found = await installations.for_owner("hubot")
        assert found is not None
        assert (found.installation_id, found.account_id) == (42, 9)
        assert await installations.for_owner("acme") is None

    async def test_the_owner_it_left_keeps_an_installation_of_its_own(
        self, db_sessionmaker: async_sessionmaker[AsyncSession], db_session: AsyncSession
    ) -> None:
        """Both accounts have the App. Saving the new owner's installation under the old owner
        took the row of each away: one by its login and one by its id."""
        async with db_sessionmaker() as session, session.begin():
            await InstallationStore(session).remember(installation_id=41, account_login="acme")
            await InstallationStore(session).remember(installation_id=42, account_login="hubot")

        await RepositoryRegistrationService(
            db_sessionmaker, self._github("hubot/old"), FakeInstallations(now_under="hubot")
        ).register(guild_id=1, channel_id=99, login=OCTOCAT, link=self.OLD_LINK)

        found = [await InstallationStore(db_session).for_owner(o) for o in ("acme", "hubot")]
        assert [row.installation_id if row else None for row in found] == [41, 42]

    async def test_a_suspension_is_saved_under_the_new_owner_and_names_the_link(
        self, db_sessionmaker: async_sessionmaker[AsyncSession], db_session: AsyncSession
    ) -> None:
        """Nobody has shown they administer it at this point, so the reply does not say where a
        repository that may be private went."""
        service = RepositoryRegistrationService(
            db_sessionmaker,
            self._github("hubot/new"),
            FakeInstallations(now_under="hubot", suspended=True),
        )

        with pytest.raises(NotInstalledError, match="is suspended") as refusal:
            await service.register(guild_id=1, channel_id=99, login=OCTOCAT, link=self.OLD_LINK)

        assert "acme/old" in refusal.value.message
        assert "hubot" not in refusal.value.message
        found = await InstallationStore(db_session).for_owner("hubot")
        assert found is not None
        assert found.suspended is True

    async def test_somebody_who_does_not_administer_it_is_not_told_where_it_went(
        self, db_sessionmaker: async_sessionmaker[AsyncSession], db_session: AsyncSession
    ) -> None:
        github = self._github("hubot/new")
        github.permissions["stranger"] = "none"
        service = RepositoryRegistrationService(
            db_sessionmaker, github, FakeInstallations(now_under="hubot")
        )

        with pytest.raises(NotProvenError) as refusal:
            await service.register(guild_id=1, channel_id=99, login="stranger", link=self.OLD_LINK)

        assert "acme/old" in refusal.value.message
        assert "hubot" not in refusal.value.message
        assert await RepositoryStore(db_session).get_by_guild(1) is None


class TestOnlySomebodyWhoAdministersItMayBindIt:
    """Issue #135. The Discord role said who could bind a repository, and a guild administrator
    holds that role automatically in every server this bot was invited to.

    So the role was never evidence of anything on GitHub. Anybody who administered any server
    could mirror any repository the App is installed on — a private one included — into a channel
    of their choosing, and everything in it went with them: titles, bodies, every comment and
    review, inline file paths, commit messages, CI logs.
    """

    def _service(
        self, db_sessionmaker: async_sessionmaker[AsyncSession], github: FakeGitHubClient
    ) -> RepositoryRegistrationService:
        return RepositoryRegistrationService(
            db_sessionmaker, github, FakeInstallations(installation=42)
        )

    @pytest.mark.parametrize("permission", ["none", "read", "write"])
    async def test_anything_short_of_admin_is_refused(
        self, db_sessionmaker: async_sessionmaker[AsyncSession], permission: str
    ) -> None:
        """`write` is the one that matters here: it is the plausible weaker bar, and taking it
        would let any contributor disclose a private repository into a server of their choosing.
        `none` is what GitHub answers for an account it has no relationship on record for, which
        is how a 404 fails closed."""
        github = FakeGitHubClient(repositories={"canon-regularis/shannon-bot": SNAPSHOT})
        github.permissions["stranger"] = permission

        with pytest.raises(NotProvenError) as refusal:
            await self._service(db_sessionmaker, github).register(
                guild_id=1, channel_id=99, login="stranger", link=REPO_LINK
            )

        assert "does not have admin" in refusal.value.message
        assert "stranger" in refusal.value.message, "it did not name the account they signed in as"

    async def test_nothing_is_bound_when_the_answer_is_no(
        self, db_sessionmaker: async_sessionmaker[AsyncSession], db_session: AsyncSession
    ) -> None:
        github = FakeGitHubClient(repositories={"canon-regularis/shannon-bot": SNAPSHOT})
        github.permissions["stranger"] = "none"

        with pytest.raises(NotProvenError):
            await self._service(db_sessionmaker, github).register(
                guild_id=1, channel_id=99, login="stranger", link=REPO_LINK
            )

        assert await RepositoryStore(db_session).get_by_guild(1) is None

    async def test_an_admin_binds_it(
        self, db_sessionmaker: async_sessionmaker[AsyncSession], db_session: AsyncSession
    ) -> None:
        github = FakeGitHubClient(repositories={"canon-regularis/shannon-bot": SNAPSHOT})

        await self._service(db_sessionmaker, github).register(
            guild_id=1, channel_id=99, login=OCTOCAT, link=REPO_LINK
        )

        assert await RepositoryStore(db_session).get_by_guild(1) is not None
        assert github.permission_calls == [("canon-regularis/shannon-bot", OCTOCAT)]

    async def test_the_installation_is_written_down_before_github_is_asked_anything(
        self, db_sessionmaker: async_sessionmaker[AsyncSession], db_session: AsyncSession
    ) -> None:
        """The ordering this change forced, and a bug that predates it.

        Both `permission_for` and `get_repository` resolve their token through the installations
        table, and the row used to be written inside the transaction that binds — after the
        repository had already been read. On an owner no `installation` webhook ever wrote, the
        first `/register` read the repository anonymously: a public one worked by luck, a private
        one answered 404 and was reported as a repository that does not exist.

        Asking about a collaborator makes it worse rather than better, because an anonymous
        collaborators call is a guaranteed 404, which reads as `none`. Every first registration
        for a fresh owner would refuse somebody who does administer it. So the row is written
        first, and it stays written even when the answer is no.
        """
        github = FakeGitHubClient(repositories={"canon-regularis/shannon-bot": SNAPSHOT})
        github.permissions["stranger"] = "none"

        with pytest.raises(NotProvenError):
            await self._service(db_sessionmaker, github).register(
                guild_id=1, channel_id=99, login="stranger", link=REPO_LINK
            )

        found = await InstallationStore(db_session).for_owner("Canon-Regularis")
        assert found is not None, "the token every call below resolves through was never written"
        assert found.installation_id == 42
        assert github.permission_calls, "it never got as far as asking"
