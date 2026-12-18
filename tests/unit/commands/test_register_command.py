from __future__ import annotations

from unittest.mock import MagicMock

import discord
import pytest

from shannon.commands._permissions import REGISTER_ROLES
from shannon.commands._replies import words_for
from shannon.commands.register import build_register_command
from shannon.discord_bot.permissions import PermissionGate
from shannon.discord_bot.responses import REFUSED
from shannon.discord_bot.slash import SlashCommand
from shannon.domain.enums import VerificationPurpose
from shannon.domain.errors import DuplicateRegistrationError, UnparseableLinkError
from shannon.github.errors import GitHubNotFoundError, GitHubRateLimitError, GitHubUnavailableError
from shannon.services.registration import RegistrationResult
from tests.fakes.discord_objects import (
    FakeInteraction,
    FakeMember,
)
from tests.fakes.grants import FakeGrants
from tests.support.commands import press
from tests.unit.commands.conftest import (
    FakeVerification,
    administrator,
    default_gate,
    developer,
    gate_with,
    project_manager,
)

LINK = "https://github.com/Canon-Regularis/Shannon-bot"
RESULT = RegistrationResult(
    repository_id=1,
    full_name="Canon-Regularis/Shannon-bot",
    html_url=LINK,
    pr_channel_id=99,
)


class StubRegistration:
    def __init__(
        self, *, result: RegistrationResult | None = RESULT, error: Exception | None = None
    ):
        self.result = result
        self.error = error
        self.calls: list[dict[str, object]] = []

    async def register(
        self, *, guild_id: int, channel_id: int, link: str, login: str
    ) -> RegistrationResult:
        self.calls.append(
            {"guild_id": guild_id, "channel_id": channel_id, "link": link, "login": login}
        )
        if self.error is not None:
            raise self.error
        assert self.result is not None
        return self.result


def command(
    service: StubRegistration,
    verification: FakeVerification | None = None,
    gate: PermissionGate | None = None,
) -> SlashCommand:
    """Proved by default, so every test that is not about #135 reads as it always did."""
    return build_register_command(
        service,
        verification if verification is not None else FakeVerification(),
        gate or default_gate(),
    )


async def run(
    service: StubRegistration,
    member: FakeMember,
    link: str = LINK,
    verification: FakeVerification | None = None,
) -> FakeInteraction:
    interaction = FakeInteraction(guild_id=1, channel_id=99, user=member)
    await press(command(service, verification), interaction, link)
    return interaction


async def test_a_project_manager_can_register() -> None:
    service = StubRegistration()

    interaction = await run(service, project_manager())

    assert service.calls == [{"guild_id": 1, "channel_id": 99, "link": LINK, "login": "octocat"}]
    assert "Registered Canon-Regularis/Shannon-bot" in interaction.reply
    assert "<#99>" in interaction.reply


async def test_an_administrator_can_register() -> None:
    service = StubRegistration()

    await run(service, administrator())

    assert len(service.calls) == 1


async def test_a_developer_cannot_register() -> None:
    service = StubRegistration()

    interaction = await run(service, developer())

    assert service.calls == []
    assert "You need one of these roles to use /register" in interaction.reply


async def test_a_member_with_no_roles_cannot_register() -> None:
    service = StubRegistration()

    interaction = await run(service, FakeMember())

    assert service.calls == []
    assert "/register" in interaction.reply


async def test_an_invalid_link_is_reported_without_calling_github() -> None:
    service = StubRegistration(error=UnparseableLinkError("'x' is not a github.com link"))

    interaction = await run(service, project_manager(), link="x")

    assert "That link did not work" in interaction.reply
    assert "not a github.com link" in interaction.reply


async def test_a_missing_repository_is_reported_plainly() -> None:
    service = StubRegistration(error=GitHubNotFoundError("GitHub has nothing at /repos/a/b"))

    interaction = await run(service, project_manager())

    assert interaction.said == "GitHub could not find that repository."


async def test_a_guild_that_already_registered_is_told_so() -> None:
    service = StubRegistration(
        error=DuplicateRegistrationError("This server is already registered to owner/other")
    )

    interaction = await run(service, project_manager())

    assert interaction.said == "This server is already registered to owner/other"


async def test_a_repository_bound_elsewhere_is_told_so() -> None:
    service = StubRegistration(
        error=DuplicateRegistrationError("owner/repo is already registered to another server")
    )

    interaction = await run(service, project_manager())

    assert "already registered to another server" in interaction.reply


@pytest.mark.parametrize(
    "error",
    [
        GitHubRateLimitError("GitHub rate limit reached"),
        GitHubUnavailableError("GitHub returned 502 for /repos/a/b"),
    ],
)
async def test_github_trouble_is_reported_rather_than_raised(error: Exception) -> None:
    """What matters here is that the person is told at all. Which words they get is the reply
    table's business, and it says something different for a spent quota than for an outage."""
    service = StubRegistration(error=error)

    interaction = await run(service, project_manager())

    assert interaction.said == words_for(error)
    assert "GitHub" in interaction.reply


async def test_a_database_failure_is_not_swallowed() -> None:
    """An unexpected failure should surface, not be reported to the user as a link problem."""
    service = StubRegistration(error=RuntimeError("connection pool exhausted"))

    with pytest.raises(RuntimeError):
        await run(service, project_manager())


async def test_running_outside_a_guild_is_refused() -> None:
    service = StubRegistration()
    interaction = FakeInteraction(guild_id=None, channel_id=None, user=administrator())

    await press(command(service), interaction, LINK)

    assert service.calls == []
    assert interaction.said == "Run this inside a server channel."


async def test_the_command_defers_before_doing_slow_work() -> None:
    service = StubRegistration()
    interaction = FakeInteraction(guild_id=1, channel_id=99, user=project_manager())

    await press(command(service), interaction, LINK)

    assert interaction.response.deferred is True
    assert interaction.followup.messages != []


async def test_a_rejected_user_is_answered_without_deferring() -> None:
    service = StubRegistration()
    interaction = FakeInteraction(guild_id=1, channel_id=99, user=developer())

    await press(command(service), interaction, LINK)

    assert interaction.response.deferred is False
    assert interaction.response.messages != []


async def test_registering_where_threads_cannot_be_opened_is_refused() -> None:
    """The channel becomes the home for pull request threads, so it has to be able to hold one.

    A slash command run inside a thread reports that thread as its channel. Catching it here is
    the last moment somebody is watching; the sync path reaches it hours later with nobody left
    to tell.
    """
    service = StubRegistration()
    interaction = FakeInteraction(
        guild_id=1, channel_id=99, user=project_manager(), channel=MagicMock(spec=discord.Thread)
    )

    await press(command(service), interaction, LINK)

    assert "text or forum channel" in interaction.reply
    assert service.calls == []


def forum_channel(*, requires_a_tag: bool = False) -> MagicMock:
    stub = MagicMock(spec=discord.ForumChannel)
    # Set explicitly. Left to the mock this is a truthy Mock, so every forum would look like one
    # demanding a tag, and a forum that demands one is refused.
    stub.flags = discord.ChannelFlags(require_tag=requires_a_tag)
    return stub


async def test_a_forum_channel_is_accepted() -> None:
    service = StubRegistration()
    interaction = FakeInteraction(
        guild_id=1, channel_id=99, user=project_manager(), channel=forum_channel()
    )

    await press(command(service), interaction, LINK)

    assert service.calls == [{"guild_id": 1, "channel_id": 99, "link": LINK, "login": "octocat"}]


async def test_a_forum_that_demands_a_tag_is_refused_while_somebody_is_looking() -> None:
    """Nothing here picks a tag, so Discord refuses every post with a 400 the queue retries.

    Left to the sync path, the first pull request burns sixteen attempts over two hours and is
    then dropped, with one log line and nobody told.
    """
    service = StubRegistration()
    interaction = FakeInteraction(
        guild_id=1,
        channel_id=99,
        user=project_manager(),
        channel=forum_channel(requires_a_tag=True),
    )

    await press(command(service), interaction, LINK)

    assert service.calls == [], "it registered a channel that will refuse every thread"
    assert "Require Tags" in interaction.reply


class TestProvingYouAdministerIt:
    """Issue #135. A Discord role said who could bind a repository, and a guild administrator
    holds that role automatically in every server this bot was invited to.

    So the role was never evidence of anything on GitHub: anybody who administered any server
    could mirror any repository the App is installed on, private ones included, into a channel of
    their choosing. GitHub is asked now, and the role gate stays in front of it.
    """

    async def test_the_first_run_hands_out_a_link_and_binds_nothing(self) -> None:
        service = StubRegistration()
        verification = FakeVerification(proved=None)

        interaction = await run(service, project_manager(), verification=verification)

        assert service.calls == [], "it bound a repository before anybody had proved anything"
        assert verification.links_handed_out == 1
        assert verification.purposes == [VerificationPurpose.REGISTER]
        assert "/register again" in interaction.said

    async def test_the_first_run_says_to_come_back_with_the_same_link(self) -> None:
        """The repository is read off the argument rather than off a stored row, unlike
        `/unregister`, so a second run with a different link is refused with no way to tell why."""
        interaction = await run(
            StubRegistration(), project_manager(), verification=FakeVerification(proved=None)
        )

        assert "same repository link" in interaction.said

    async def test_the_second_run_binds_as_the_account_that_signed_in(self) -> None:
        service = StubRegistration()

        await run(service, project_manager(), verification=FakeVerification(proved="monalisa"))

        assert service.calls[0]["login"] == "monalisa"

    async def test_a_deployment_that_cannot_ask_github_refuses(self) -> None:
        """Rather than falling back to the role check. A control somebody can turn off by leaving
        a setting out is not one, and nobody inside Discord could tell that it had been."""
        service = StubRegistration()
        verification = FakeVerification(can_prove_identity=False)

        interaction = await run(service, project_manager(), verification=verification)

        assert service.calls == []
        assert verification.links_handed_out == 0, "it started a round trip it cannot finish"
        assert "client secret" in interaction.said
        assert "SHANNON_DISCORD_CLIENT_SECRET" in interaction.said

    async def test_the_refusal_reads_as_it_did_before_its_list_of_settings_was_shared(
        self,
    ) -> None:
        """Written out whole. Its second sentence is `/link`'s list of settings since #267, and the
        two have to join on exactly one space for the reply to read as it did before."""
        interaction = await run(
            StubRegistration(),
            project_manager(),
            verification=FakeVerification(can_prove_identity=False),
        )

        assert interaction.said == (
            "This bot cannot check who you are on GitHub, so it will not bind a repository to "
            "this server. An admin needs to set the GitHub App's client secret, this deployment's "
            "public URL, SHANNON_DISCORD_CLIENT_ID and SHANNON_DISCORD_CLIENT_SECRET."
        )

    async def test_it_refuses_before_handing_out_a_link_to_somebody_without_the_role(self) -> None:
        """The role gate stays first. Minting a link writes an unauthenticated row, so an ungated
        command lets any member make the bot mint them at will."""
        service = StubRegistration()
        verification = FakeVerification(proved=None)

        await run(service, developer(), verification=verification)

        assert verification.links_handed_out == 0
        assert service.calls == []


class TestGitHubNeverStandsInForTheRole:
    """Issue #94. A server that lets GitHub stand in for a role elsewhere does not let it here: it
    could never apply, since GitHub is asked about the repository this server registered and
    there is none until this has run."""

    async def test_a_member_github_would_vouch_for_is_refused_as_before(self) -> None:
        grants = FakeGrants(None)
        service = StubRegistration()
        verification = FakeVerification()
        interaction = FakeInteraction(guild_id=1, channel_id=99, user=FakeMember())
        await press(command(service, verification, gate_with(grants)), interaction, LINK)

        assert grants.asked == [], "GitHub was asked about a grant that could never apply"
        assert interaction.response.deferred is False
        assert interaction.response.messages == [
            f"{REFUSED} {default_gate().denial('register', REGISTER_ROLES)}"
        ]
        assert interaction.followup.messages == []
        assert verification.links_handed_out == 0
        assert service.calls == []
