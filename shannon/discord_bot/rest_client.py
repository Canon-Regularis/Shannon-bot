"""Discord over its REST API alone, for a process that posts and hears nothing. Issue #215.

Discord allows a bot one gateway connection, and the main process has it: a second one would be
sent every message and every slash command as well. A process that only works through the queue
needs none of that, so it signs in, sends its requests, and never connects.
"""

from __future__ import annotations

import asyncio
import functools
import logging

import discord
from discord.http import Route

from shannon.discord_bot.client import (
    build_intents,
    reopen_the_global_gate_when_cancelled,
    who_may_be_rung,
)
from shannon.discord_bot.errors import (
    DiscordGatewayError,
    DiscordUnreachableError,
    SignedOutError,
)
from shannon.discord_bot.observing import counts_requests, times_the_waits
from shannon.discord_bot.threads import UNREACHABLE, DiscordThreadGateway
from shannon.domain.text import in_one_line

logger = logging.getLogger(__name__)

UNAUTHORIZED = 401


class SignedInClient(discord.Client):
    """A discord.py client that is signed in and never connects.

    It has no command tree. `ShannonBot` tells Discord its slash commands each time it signs in,
    and a client that did the same with none would take every command away.
    """

    def __init__(self) -> None:
        # The intents are for a connection this never makes, and discord.py will not go without.
        super().__init__(
            intents=build_intents(),
            allowed_mentions=who_may_be_rung(),
            http_trace=counts_requests(),
        )
        reopen_the_global_gate_when_cancelled(self.http)
        times_the_waits(self.http)
        self._notice_when_signed_out()
        self._signed_in = asyncio.Event()
        self._over = asyncio.Event()
        self._refused: discord.HTTPException | None = None

    def _notice_when_signed_out(self) -> None:
        """Treat a 401 on any request as the end of this client.

        Discord answers one to a token that was reset, and goes on answering it: every delivery
        this process took from then on would fail, sixteen times over, while the main process may
        have the new token already.

        Wraps the method on this one client, as the wrapper under it does.
        """
        request = self.http.request

        @functools.wraps(request)
        async def unless_signed_out(route: Route, **kwargs: object) -> object:
            try:
                return await request(route, **kwargs)  # type: ignore[arg-type]
            except discord.HTTPException as error:
                # Signing in answers for its own refusal, as `LoginFailure`.
                if error.status != UNAUTHORIZED or not self._signed_in.is_set():
                    raise
                self._refused = error
                self._over.set()
                raise SignedOutError("Discord no longer accepts this process's token") from error

        self.http.request = unless_signed_out  # type: ignore[method-assign]

    async def start(self, token: str, *, reconnect: bool = True) -> None:
        """Sign in, and return only once the client is closed or Discord has signed it out."""
        await self.login(token)
        self._signed_in.set()
        logger.info("signed in to Discord as %s, with no gateway connection", self.user)
        await self._over.wait()
        if self._refused is not None:
            raise SignedOutError(
                "Discord no longer accepts SHANNON_DISCORD_TOKEN, so it was probably reset"
            ) from self._refused

    async def wait_until_ready(self) -> None:
        await self._signed_in.wait()

    def is_ready(self) -> bool:
        return self._signed_in.is_set() and not self._over.is_set()

    def gateway_is_up(self) -> bool:
        """Whether Discord can be reached, as far as a client with no connection can tell."""
        return self.is_ready()

    async def close(self) -> None:
        self._over.set()
        await super().close()


class RestThreadGateway(DiscordThreadGateway):
    """The thread gateway over a client that is signed in and not connected.

    Everything in it that looks in discord.py's cache first finds the cache empty and asks Discord.
    Two things have no request behind them there, so they are answered here.
    """

    async def is_in(self, guild_id: int) -> bool:
        """Asked of Discord, since a client with no connection is told of no servers.

        Whatever is not an answer raises, and never as a permanent error: the caller is deciding
        whether a refusal it already has is final, and an outage must not make it so.
        """
        self._require_a_connection()
        try:
            await self._client.fetch_guild(guild_id, with_counts=False)
        except (discord.NotFound, discord.Forbidden):
            return False
        except discord.HTTPException as error:
            raise DiscordGatewayError(
                f"Discord would not say whether the bot is in server {guild_id}: "
                f"{in_one_line(error)}"
            ) from error
        except UNREACHABLE as error:
            raise DiscordUnreachableError(
                f"could not reach Discord to ask whether the bot is in server {guild_id}: "
                f"{type(error).__name__} {in_one_line(error)}"
            ) from error
        return True

    def _require_a_connection(self) -> None:
        if not self._client.is_ready():
            raise SignedOutError("this process is not signed in to Discord")
