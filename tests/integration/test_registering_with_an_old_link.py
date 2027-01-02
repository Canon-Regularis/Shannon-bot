"""`/register` with the old link of a repository, through the real client and the real tokens.

Issue #371. Three parts have to agree once a repository has moved: the lookup that finds the
installation, the row it is saved in, and the token every request after it is sent with. Each has
tests of its own with the others stood in for, which is how they could disagree. Here only GitHub
is a stand-in, and the repository is private, so the wrong token is answered as GitHub answers it:
with a 404.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shannon.commands._replies import words_for
from shannon.db.stores.installations import InstallationStore
from shannon.db.stores.repositories import RepositoryStore
from shannon.domain.errors import NotProvenError
from shannon.github.client import HttpGitHubClient
from shannon.github.errors import GitHubError
from shannon.github.installations import InstallationTokens
from shannon.github.transport import GitHubTransport
from shannon.services.installations import InstallationDirectory
from shannon.services.registration import RepositoryRegistrationService
from tests.unit.github.test_installation_tokens import CLIENT_ID, PEM

pytestmark = pytest.mark.integration

OLD_LINK = "https://github.com/acme/old"
REPOSITORY_ID = 5
# The App is on both accounts, which is the case with a wrong token to pick.
INSTALLATIONS = {"acme": 41, "hubot": 42}


class AGitHubThatMovedIt:
    """GitHub, with one private repository that `acme/old` is the old name of."""

    def __init__(self, now: str) -> None:
        self.owner, self.name = now.split("/")
        # Path and credential of every request, `app` standing for the App's own JWT.
        self.asked: list[tuple[str, str]] = []
        # What GitHub answers to any path ending this way, for a GitHub that fails partway.
        self.failing: dict[str, httpx.Response] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        credential = request.headers.get("Authorization", "").removeprefix("Bearer ")
        as_the_app = credential.count(".") == 2
        self.asked.append((path, "app" if as_the_app else credential))

        for ending, answer in self.failing.items():
            if path.endswith(ending):
                return answer
        if path.startswith("/repos/acme/old"):
            onward = path.removeprefix("/repos/acme/old")
            to = f"https://api.github.com/repositories/{REPOSITORY_ID}{onward}"
            return httpx.Response(301, headers={"Location": to}, json={"message": "Moved"})
        if as_the_app:
            return self._to_the_app(path)
        if credential != f"ghs_{INSTALLATIONS[self.owner]}":
            return httpx.Response(404, json={"message": "Not Found"})
        if path == f"/repositories/{REPOSITORY_ID}":
            return httpx.Response(200, json=self._repository())
        if path == f"/repos/{self.owner}/{self.name}/collaborators/octocat/permission":
            return httpx.Response(200, json={"permission": "admin", "user": {"id": 1}})
        return httpx.Response(404, json={"message": "Not Found"})

    def _to_the_app(self, path: str) -> httpx.Response:
        if path == f"/repositories/{REPOSITORY_ID}/installation":
            return httpx.Response(200, json=self._installation(self.owner))
        if path == "/app/installations":
            return httpx.Response(200, json=[self._installation(on) for on in INSTALLATIONS])
        minted = path.removeprefix("/app/installations/").removesuffix("/access_tokens")
        expires = (datetime.now(UTC) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return httpx.Response(201, json={"token": f"ghs_{minted}", "expires_at": expires})

    def _installation(self, on: str) -> dict[str, object]:
        number = INSTALLATIONS[on]
        return {
            "id": number,
            "account": {"login": on, "id": number * 10},
            "suspended_at": None,
        }

    def _repository(self) -> dict[str, object]:
        return {
            "id": REPOSITORY_ID,
            "name": self.name,
            "full_name": f"{self.owner}/{self.name}",
            "html_url": f"https://github.com/{self.owner}/{self.name}",
            "private": True,
            "owner": {"login": self.owner, "id": INSTALLATIONS[self.owner] * 10},
        }


@asynccontextmanager
async def registering(
    github: AGitHubThatMovedIt, sessionmaker: async_sessionmaker[AsyncSession]
) -> AsyncIterator[RepositoryRegistrationService]:
    """The service as the container wires it, each client following redirects or not as there."""
    at, base = httpx.MockTransport(github), "https://api.github.com"
    async with (
        httpx.AsyncClient(transport=at, base_url=base) as app_http,
        httpx.AsyncClient(transport=at, base_url=base, follow_redirects=True) as http,
    ):
        tokens = InstallationTokens(
            client_id=CLIENT_ID,
            private_key_pem=PEM,
            http=app_http,
            directory=InstallationDirectory(sessionmaker),
        )
        client = HttpGitHubClient(transport=GitHubTransport(tokens=tokens, http_client=http))
        yield RepositoryRegistrationService(sessionmaker, client, tokens)


@pytest.mark.parametrize(
    "now",
    [
        pytest.param("acme/new", id="renamed"),
        pytest.param("hubot/old", id="transferred"),
        pytest.param("hubot/new", id="renamed and then transferred"),
    ],
)
async def test_a_private_repository_registers_from_its_old_link(
    db_sessionmaker: async_sessionmaker[AsyncSession], db_session: AsyncSession, now: str
) -> None:
    github = AGitHubThatMovedIt(now)
    owner = now.split("/")[0]

    async with registering(github, db_sessionmaker) as service:
        result = await service.register(guild_id=1, channel_id=99, login="octocat", link=OLD_LINK)

    assert result.full_name == now
    stored = await RepositoryStore(db_session).get_by_guild(1)
    assert stored is not None
    assert (stored.repo_name, stored.github_owner_id) == (now, INSTALLATIONS[owner] * 10)
    found = await InstallationStore(db_session).for_owner(owner)
    assert found is not None
    assert (found.installation_id, found.account_id) == (
        INSTALLATIONS[owner],
        INSTALLATIONS[owner] * 10,
    )
    token = f"ghs_{INSTALLATIONS[owner]}"
    assert github.asked == [
        ("/repos/acme/old/installation", "app"),
        (f"/repositories/{REPOSITORY_ID}/installation", "app"),
        (f"/app/installations/{INSTALLATIONS[owner]}/access_tokens", "app"),
        ("/repos/acme/old", token),
        (f"/repositories/{REPOSITORY_ID}", token),
        (f"/repos/{now}/collaborators/octocat/permission", token),
    ]


async def test_somebody_who_does_not_administer_it_where_it_is_now_is_refused(
    db_sessionmaker: async_sessionmaker[AsyncSession], db_session: AsyncSession
) -> None:
    async with registering(AGitHubThatMovedIt("hubot/new"), db_sessionmaker) as service:
        with pytest.raises(NotProvenError, match="acme/old"):
            await service.register(guild_id=1, channel_id=99, login="stranger", link=OLD_LINK)

    assert await RepositoryStore(db_session).get_by_guild(1) is None


@pytest.mark.parametrize("status", [200, 401, 403, 422, 429, 500, 502])
@pytest.mark.parametrize("ending", ["/access_tokens", "/repositories/5", "/permission"])
async def test_a_github_that_fails_partway_does_not_say_where_it_went(
    db_sessionmaker: async_sessionmaker[AsyncSession], ending: str, status: int
) -> None:
    """Found reviewing #371. An error names the address asked or the account a token was for, and
    the reply repeats some of them word for word, before anybody is shown to administer it.

    The 200 is one with a body that is not JSON.
    """
    github = AGitHubThatMovedIt("hubot/new")
    github.failing[ending] = httpx.Response(status, content=b"<html>hubot/new</html>")

    async with registering(github, db_sessionmaker) as service:
        with pytest.raises((GitHubError, NotProvenError)) as failure:
            await service.register(guild_id=1, channel_id=99, login="stranger", link=OLD_LINK)

    said = words_for(failure.value, noun="repository")
    assert "hubot" not in said
    assert "new" not in said


async def test_what_was_really_asked_is_kept_for_the_log(
    db_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    github = AGitHubThatMovedIt("hubot/new")
    github.failing["/permission"] = httpx.Response(502)

    async with registering(github, db_sessionmaker) as service:
        with pytest.raises(GitHubError) as failure:
            await service.register(guild_id=1, channel_id=99, login="stranger", link=OLD_LINK)

    assert "acme/old" in failure.value.message
    assert "502 for /repos/hubot/new/collaborators" in failure.value.logged
