"""`/link`: connect your GitHub account, with GitHub deciding which one.

Issue #144. This and `/verify` were the same command with different amounts of evidence behind
them. `/link` recorded a login somebody typed and asked GitHub only whether it existed, never
whose it was; `/verify` asked, and wrote the answer. Two commands, one of which could be wrong
about who somebody is, and nothing but the second one to tell them apart afterwards.

So there is one, and it is the one that asks. Nobody types a login: the account written down is
whatever `GET /user` answered for whoever signed in, so a typo binds nothing and a stranger's name
cannot be bound by mistake. Following the link is the whole of it — the row is written by the
click, in `redeem`, where GitHub's answer is.

The member argument exists so that **no** link is issued for somebody else, which is the inverse
of what it used to do. Naming a member posts a note in the channel asking them to run this
themselves and issues nothing. A link used to be a bearer credential, recorded as whoever it was
issued for by whoever opened it. Since #201's review Discord has to name that member before GitHub
is asked anything, so one in anybody else's hands is refused - and issuing nothing is still the
rule, because the person a link is for is the person who asked for it.

Gated on one of its two halves, which is unusual here and is the point. Connecting your own
account needs no role, because GitHub decides it and a gate would only stop somebody proving who
they are. Asking somebody else pings them in public, and a bot that will ping anybody on anybody's
say-so is a spam tool, so that half takes the tier that speaks for the server.
"""

from __future__ import annotations

import logging
from typing import Protocol

import discord
from discord import app_commands

from shannon.commands._guards import server_of
from shannon.commands._permissions import REGISTER_ROLES
from shannon.commands._replies import count_failure
from shannon.commands._words import SIGN_IN_SETTINGS
from shannon.discord_bot.errors import DiscordGatewayError
from shannon.discord_bot.invocation import DiscordInvocation, Invocation
from shannon.discord_bot.permissions import PermissionGate
from shannon.discord_bot.responses import defer, in_the_channel, owed, refused, reply
from shannon.discord_bot.slash import SlashCommand
from shannon.domain.enums import VerificationPurpose

logger = logging.getLogger(__name__)

NOT_CONFIGURED = (
    "This bot cannot check who you are on GitHub, so there is nothing to connect to. "
    f"{SIGN_IN_SETTINGS}"
)

CANNOT_POST = (
    "This bot cannot post in this channel, so nobody was asked. Give it Send Messages here, or "
    "ask them yourself: they run /link and nobody else has to do anything."
)


class ProvesIdentity(Protocol):
    """Asking GitHub who somebody is, which is the whole of what this command needs.

    Two members, not three. There is no "have they proved it yet" question any more, because
    there is no second run to ask it on: the link finishes the job when it is followed.

    `can_prove_identity` rather than `configured`. Since #201's review a link needs Discord as
    well as GitHub, and a deployment with only GitHub must refuse rather than hand out a link that
    nobody can follow.
    """

    @property
    def can_prove_identity(self) -> bool: ...

    async def link_for(
        self, *, guild_id: int, discord_user_id: int, purpose: VerificationPurpose
    ) -> str: ...


def build_link_command(verification: ProvesIdentity, gate: PermissionGate) -> SlashCommand:
    """Gated for one of its two halves, and no try/except around the service.

    It keeps a `gate` parameter, so `_permissions.UNGATED` stays a list of commands anybody may
    run whatever the arguments, and the tier this applies is held by the command's own tests
    rather than by that table.

    Nothing the service does raises a `ShannonError`: there is no login to doubt any more, which
    is what taking the argument away bought. A clause catching one would be a branch nothing can
    exercise under a coverage floor of a hundred per cent. The one `ShannonError` caught here is
    Discord refusing the public note, which `_ask_them` answers for.
    """

    @app_commands.command(
        name="link", description="Connect your GitHub account to your Discord account"
    )
    @app_commands.describe(member="Ask somebody else to connect theirs, in this channel")
    @app_commands.guild_only()
    async def link(interaction: discord.Interaction, member: discord.Member | None = None) -> None:
        invocation = DiscordInvocation(interaction)
        guild_id = await server_of(invocation)
        if guild_id is None:
            return

        # Above the branch, because neither half works without it: a deployment that cannot run
        # the round trip cannot link anybody, so asking somebody to go and try is no kinder.
        if not verification.can_prove_identity:
            await reply(invocation, refused(NOT_CONFIGURED))
            return

        # On identity rather than on presence. Naming yourself is a self-link, or somebody who
        # typed their own name would be refused for something they are allowed to do.
        if member is not None and member.id != invocation.user.id:
            await _ask_them(invocation, member.id, gate)
            return

        await defer(invocation)
        url = await verification.link_for(
            guild_id=guild_id,
            discord_user_id=invocation.user.id,
            purpose=VerificationPurpose.LINK,
        )
        await reply(
            invocation,
            owed(
                "Open this link in your browser and sign in to GitHub. Discord checks that it is "
                f"you first.\n{url}"
            ),
        )

    # `app_commands.command()` leaves the command's binding type unknown; one line here rather
    # than a suppression over the whole file.
    return link  # pyright: ignore[reportUnknownVariableType]


async def _ask_them(invocation: Invocation, member_id: int, gate: PermissionGate) -> None:
    """Ask somebody else to connect their account, and issue nothing.

    The note is public because it is addressed to them, and they are not the one watching for a
    reply. It carries no link: a link is only ever issued for whoever ran the command, so they
    run /link and get their own.
    """
    # The role alone, and not the tier guard, so GitHub never stands in for it here even where a
    # server lets it elsewhere (issue #94). The note has to be this interaction's first response,
    # since a public message can be nothing else, and asking GitHub means deferring first. After
    # a private defer, sending the note raises `InteractionResponded`, which is not the
    # `DiscordGatewayError` caught below, so the member would be told nothing at all.
    if not gate.allows(invocation.user, REGISTER_ROLES):
        await reply(invocation, refused(gate.denial("link", REGISTER_ROLES)))
        return

    try:
        await in_the_channel(
            invocation,
            f"<@{member_id}> — this server mirrors GitHub, and connecting your account is how "
            "its messages reach you by name. Run /link here to do it: you will get a "
            "private link to sign in with, and clicking it is the whole of it.",
        )
    except DiscordGatewayError as refusal:
        # An ephemeral reply always lands and a public one needs Send Messages, so this is the
        # one refusal this command has to answer for. Left to the tree's handler it would read
        # as "Something went wrong here", and the person owed an explanation would get none.
        logger.warning("could not ask %s to link in the channel: %s", member_id, refusal)
        count_failure(refusal)
        await reply(invocation, refused(CANNOT_POST))
