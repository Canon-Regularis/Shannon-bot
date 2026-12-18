"""A slash command's interaction, as the commands read it. Issue #207.

Everything below a decorated callback takes an `Invocation` rather than a `discord.Interaction`.
The callback is the boundary: Discord hands it the real interaction, it wraps that once in a
`DiscordInvocation`, and nothing it calls names discord.py at all. A test hands the same callback
a stand-in, and the stand-in is checked against `Invocation` like any other protocol.

Why a wrapper, and not a protocol the real interaction satisfies on its own: that was tried, and
pyright refuses it. `Interaction.response` and `Interaction.followup` are discord.py
`CachedSlotProperty` descriptors, and pyright compares the descriptor itself when it matches a
protocol, so it reports `is_done` as missing from a `response` that has it. Every way of declaring
the member fails the same way. What does work, in both checkers, is reading the attribute, which
resolves it, and handing the result on. So
`DiscordInvocation` reads each one in a property, where the checkers see the real type going in
and hold it to the protocol coming out.

The protocols name what is used and no more. An `Invocation` that offered everything an
interaction does would be one more thing for a stand-in to drift from, and the parts nothing reads
are parts nothing tests.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol, overload

import discord
from discord import ui


class SentReply(Protocol):
    """A followup Discord sent, which a reply that goes deletes itself through. Issue #240."""

    async def delete(self) -> None: ...


class Responds(Protocol):
    """The first answer to an interaction: one only, or a defer that promises one later."""

    def is_done(self) -> bool: ...

    async def defer(self, *, ephemeral: bool = ...) -> object: ...

    # Two shapes, as discord.py declares them: a card is components and no content at all, and
    # leaving `content` out is what selects it.
    @overload
    async def send_message(self, *, view: ui.LayoutView, ephemeral: bool = ...) -> object: ...

    @overload
    async def send_message(self, content: str, *, ephemeral: bool = ...) -> object: ...

    # Both shapes at once, which is what a call is matched against at runtime: the conformance
    # table reads this one, since an overload alone leaves nothing behind to read.
    async def send_message(
        self, content: str | None = None, *, view: ui.LayoutView = ..., ephemeral: bool = ...
    ) -> object: ...


class FollowsUp(Protocol):
    """Every answer after the first, each handing back the message it sent.

    `wait` is always True here. discord.py forces it for an interaction's followups, and saying so
    is what types the call as handing the message back.
    """

    @overload
    async def send(
        self, *, view: ui.LayoutView, ephemeral: bool = ..., wait: Literal[True]
    ) -> SentReply: ...

    @overload
    async def send(
        self, content: str, *, ephemeral: bool = ..., wait: Literal[True]
    ) -> SentReply: ...

    async def send(
        self,
        content: str | None = None,
        *,
        view: ui.LayoutView = ...,
        ephemeral: bool = ...,
        wait: Literal[True],
    ) -> SentReply: ...


class Caller(Protocol):
    """Whoever ran the command.

    Only the id is read off it by name. The permission gate takes it as it is and reads the roles
    and the server permissions itself, since a member who left between running the command and
    being checked carries neither, and the gate already knows how to read that as no.
    """

    @property
    def id(self) -> int: ...


class Invocation(Protocol):
    """One run of a slash command: who ran it, where, and the way to answer them."""

    @property
    def user(self) -> Caller: ...

    @property
    def guild_id(self) -> int | None: ...

    @property
    def channel_id(self) -> int | None: ...

    @property
    def response(self) -> Responds: ...

    @property
    def followup(self) -> FollowsUp: ...

    async def delete_original_response(self) -> None: ...


class DiscordInvocation:
    """A real interaction, as an `Invocation`. Built once, at the top of a decorated callback."""

    def __init__(self, interaction: discord.Interaction) -> None:
        self._interaction = interaction

    @property
    def user(self) -> Caller:
        return self._interaction.user

    @property
    def guild_id(self) -> int | None:
        return self._interaction.guild_id

    @property
    def channel_id(self) -> int | None:
        return self._interaction.channel_id

    @property
    def response(self) -> Responds:
        return self._interaction.response

    @property
    def followup(self) -> FollowsUp:
        return self._interaction.followup

    async def delete_original_response(self) -> None:
        await self._interaction.delete_original_response()


@dataclass(frozen=True, slots=True)
class Permits:
    """What somebody may do in a channel, as plain values.

    Not a protocol over `discord.Permissions`, which cannot satisfy one for the same reason the
    interaction cannot: each flag is a descriptor, and pyright matches the descriptor rather than
    the `bool` it reads as. So a callback reads the flags it was sent into this, and the helpers
    under it take this.
    """

    view_channel: bool
    send_messages: bool
    send_messages_in_threads: bool
    manage_threads: bool
    mention_everyone: bool


def permits(permissions: discord.Permissions) -> Permits:
    """The flags the commands read, off what Discord sent."""
    return Permits(
        view_channel=permissions.view_channel,
        send_messages=permissions.send_messages,
        send_messages_in_threads=permissions.send_messages_in_threads,
        manage_threads=permissions.manage_threads,
        mention_everyone=permissions.mention_everyone,
    )
