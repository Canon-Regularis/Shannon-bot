from __future__ import annotations

import logging
from typing import Protocol

import discord
from discord import app_commands

from shannon.commands._guards import NOT_IN_A_SERVER
from shannon.commands._permissions import REGISTER_ROLES
from shannon.commands._replies import reply_for
from shannon.commands._words import SIGN_IN_SETTINGS
from shannon.db.stores.identities import ProvedAccount
from shannon.discord_bot.invocation import DiscordInvocation
from shannon.discord_bot.permissions import PermissionGate
from shannon.discord_bot.responses import defer, done, owed, refused, reply
from shannon.discord_bot.slash import SlashCommand
from shannon.discord_bot.threads import why_threads_will_not_open
from shannon.domain.enums import VerificationPurpose
from shannon.domain.errors import ShannonError
from shannon.services.registration import RegistrationResult

logger = logging.getLogger(__name__)

NOT_CONFIGURED = (
    "This bot cannot check who you are on GitHub, so it will not bind a repository to this "
    f"server. {SIGN_IN_SETTINGS}"
)


class RegistersRepositories(Protocol):
    """Binding a GitHub repository to this server."""

    async def register(
        self, *, guild_id: int, channel_id: int, link: str, login: str
    ) -> RegistrationResult: ...


class VerifiesIdentity(Protocol):
    """Proving which GitHub account somebody holds, right now.

    `proved_just_now` rather than ever: binding a repository discloses everything in it to a
    Discord channel, so what matters is that the person is at the keyboard having just come back
    from the browser, not that they once were.

    `can_prove_identity` rather than `configured`: since #201's review a link needs Discord as
    well as GitHub, and `/link` says why.
    """

    @property
    def can_prove_identity(self) -> bool: ...

    async def proved_just_now(
        self, *, guild_id: int, discord_user_id: int
    ) -> ProvedAccount | None: ...

    async def link_for(
        self, *, guild_id: int, discord_user_id: int, purpose: VerificationPurpose
    ) -> str: ...


def build_register_command(
    service: RegistersRepositories, verification: VerifiesIdentity, gate: PermissionGate
) -> SlashCommand:
    """Two runs, for the reason `/unregister` takes two. Issue #135.

    A Discord role said who could bind a repository, and a guild administrator holds that role
    automatically in every server this bot was invited to. So anybody who administered any server
    could mirror any repository the App is installed on — including a private one they had no
    GitHub relationship with — into a channel of their choosing.

    The role gate stays, and stays first: minting a link writes an unauthenticated row, and
    somebody who could not run the command anyway is not told how the deployment is configured.
    """

    @app_commands.command(
        name="register", description="Bind a GitHub repository to this Discord server"
    )
    @app_commands.describe(github_repo_link="Link to the GitHub repository")
    @app_commands.guild_only()
    async def register(interaction: discord.Interaction, github_repo_link: str) -> None:
        invocation = DiscordInvocation(interaction)
        if invocation.guild_id is None or invocation.channel_id is None:
            await reply(invocation, refused(NOT_IN_A_SERVER))
            return
        # The role alone, and not the tier guard, so GitHub never stands in for it here even
        # where a server lets it elsewhere (issue #94). It could never apply: GitHub is asked
        # about the repository this server registered, there is none before this runs, and once
        # there is one this refuses as already registered. Sent through anyway, somebody would be
        # asked to sign in to GitHub for nothing, and that sign-in replaces the proof every other
        # grant they hold rests on. GitHub's own admin check below is what decides this command.
        if not gate.allows(invocation.user, REGISTER_ROLES):
            await reply(invocation, refused(gate.denial("register", REGISTER_ROLES)))
            return
        # The channel this was run in becomes the home for pull request threads. Refusing here
        # is the last chance to say so: the sync path hits it hours later with nobody to tell.
        refusal = why_threads_will_not_open(interaction.channel)
        if refusal is not None:
            await reply(invocation, refused(f"Threads cannot be opened here. {refusal}"))
            return
        # Above the browser trip rather than after it: sending somebody to GitHub and then
        # refusing them on something already known is a round trip spent for nothing.
        if not verification.can_prove_identity:
            await reply(invocation, refused(NOT_CONFIGURED))
            return

        await defer(invocation)
        # Outside the try, as `/link` leaves its own `link_for`: neither of these raises a
        # `ShannonError`, so a try around them reads as guarding the proof when all it can catch
        # is the service's refusal (#267).
        proved = await verification.proved_just_now(
            guild_id=invocation.guild_id, discord_user_id=invocation.user.id
        )
        if proved is None:
            link = await verification.link_for(
                guild_id=invocation.guild_id,
                discord_user_id=invocation.user.id,
                purpose=VerificationPurpose.REGISTER,
            )
            await reply(
                invocation,
                owed(
                    "First, prove to GitHub that you administer this repository. Open this "
                    "link in your browser and sign in - Discord checks that it is you first "
                    "- then run /register again with the same repository "
                    f"link:\n{link}"
                ),
            )
            return

        try:
            result = await service.register(
                guild_id=invocation.guild_id,
                channel_id=invocation.channel_id,
                link=github_repo_link,
                login=proved.login,
            )
        except ShannonError as error:
            # Worded as every other command words it, so one search finds them all (#267).
            logger.warning("/register could not finish: %s", error.message)
            await reply(invocation, reply_for(error, noun="repository"))
        else:
            await reply(
                invocation,
                done(
                    f"Registered {result.full_name}. Pull request threads will appear "
                    f"in <#{result.pr_channel_id}>."
                ),
            )

    # `app_commands.command()` leaves the command's binding type unknown, and
    # `discord_bot/slash.py` says why `Any` is the only truthful thing to put in.
    return register  # pyright: ignore[reportUnknownVariableType]
