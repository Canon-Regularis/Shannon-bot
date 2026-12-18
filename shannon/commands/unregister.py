"""`/unregister`: undo the binding, once GitHub has vouched for whoever is asking.

Run twice on purpose: a Discord interaction cannot wait on somebody opening a browser, so the
first run hands out a one-time link and the second one finishes the job.
"""

from __future__ import annotations

import logging
from typing import Protocol

import discord
from discord import app_commands

from shannon.commands._guards import in_a_server
from shannon.commands._permissions import REGISTER_ROLES
from shannon.commands._replies import reply_for
from shannon.commands._words import SIGN_IN_SETTINGS
from shannon.db.stores.identities import ProvedAccount
from shannon.discord_bot.invocation import DiscordInvocation
from shannon.discord_bot.permissions import PermissionGate
from shannon.discord_bot.responses import defer, done, owed, refused, reply
from shannon.discord_bot.slash import SlashCommand
from shannon.domain.enums import VerificationPurpose
from shannon.domain.errors import ShannonError
from shannon.services.unregistration import UnregisterOutcome

logger = logging.getLogger(__name__)

NOT_CONFIGURED = (
    "This bot cannot verify who you are on GitHub, so it will not unregister anything. "
    f"{SIGN_IN_SETTINGS}"
)


class VerifiesIdentity(Protocol):
    """Proving which GitHub account a Discord account belongs to.

    `proved_just_now` rather than whether they have ever proved anything: this permits an
    irreversible command, so what matters is that the person is at the keyboard now, having just
    come back from the browser.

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


class UnregistersRepositories(Protocol):
    """Unbinding a repository from this server."""

    async def unregister(
        self, *, guild_id: int, full_name: str, login: str
    ) -> UnregisterOutcome: ...


def build_unregister_command(
    service: UnregistersRepositories, verification: VerifiesIdentity, gate: PermissionGate
) -> SlashCommand:
    @app_commands.command(name="unregister", description="Unbind this server's GitHub repository")
    # A confirmation rather than a lookup: the server has exactly one repository. This is
    # irreversible and it cascades, so typing the name is the cheapest guard against an accident.
    @app_commands.describe(
        repository="The repository's full name, owner/name, to confirm you mean it"
    )
    @app_commands.guild_only()
    async def unregister(interaction: discord.Interaction, repository: str) -> None:
        invocation = DiscordInvocation(interaction)
        guild_id = await in_a_server(invocation, "unregister", gate, REGISTER_ROLES)
        if guild_id is None:
            return
        if not verification.can_prove_identity:
            # The role check is above this, so somebody who could not run the command anyway is
            # not told how the deployment is configured.
            await reply(invocation, refused(NOT_CONFIGURED))
            return

        await defer(invocation)
        # Outside the try for `/register`'s reason: only the service raises a `ShannonError`.
        proved = await verification.proved_just_now(
            guild_id=guild_id, discord_user_id=invocation.user.id
        )
        if proved is None:
            link = await verification.link_for(
                guild_id=guild_id,
                discord_user_id=invocation.user.id,
                purpose=VerificationPurpose.UNREGISTER,
            )
            await reply(
                invocation,
                owed(
                    "First, prove to GitHub that you can administer this repository. "
                    "Open this link in your browser and sign in - Discord checks that it is "
                    f"you first - then run /unregister again:\n{link}"
                ),
            )
            return

        try:
            outcome = await service.unregister(
                guild_id=guild_id, full_name=repository, login=proved.login
            )
        except ShannonError as error:
            # Worded as every other command words it, so one search finds them all (#267).
            logger.warning("/unregister could not finish: %s", error.message)
            await reply(invocation, reply_for(error, noun="repository"))
        else:
            await reply(invocation, done(_said(outcome)))

    # `app_commands.command()` leaves the command's binding type unknown; `discord_bot/slash.py`
    # explains why `Any` is the only truthful thing to put there.
    return unregister  # pyright: ignore[reportUnknownVariableType]


def _said(outcome: UnregisterOutcome) -> str:
    said = f"{outcome.full_name} is no longer mirrored in this server."
    if outcome.threads_orphaned:
        threads = "thread" if outcome.threads_orphaned == 1 else "threads"
        said += (
            f" The {outcome.threads_orphaned} {threads} already open stay where they are and stop "
            "updating; registering again opens new ones rather than reusing them."
        )
    return said
