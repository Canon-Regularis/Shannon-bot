from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Protocol

import discord
from discord import app_commands
from discord.http import HTTPClient, Route

from shannon import metrics
from shannon.discord_bot.capture import (
    CapturedMessage,
    Said,
    captured,
    from_a_person,
    has_words,
)
from shannon.discord_bot.invocation import DiscordInvocation
from shannon.discord_bot.observing import counts_requests, times_the_waits
from shannon.discord_bot.panels import Panel
from shannon.discord_bot.responses import reply
from shannon.discord_bot.slash import Installable
from shannon.discord_bot.threads import UNREACHABLE
from shannon.metrics import Connection

logger = logging.getLogger(__name__)

# Injected because the mapping knows the service errors, and nothing in this package should.
ExplainError = Callable[[BaseException], Panel]

ThreadGone = Callable[[int], Awaitable[None]]
ChannelGone = Callable[[int], Awaitable[None]]
Connected = Callable[[], Awaitable[None]]

# Deleting a channel deletes every thread in it, and discord.py dispatches an event for each at
# once, each a transaction against the pool the delivery worker and every slash command share:
# nine hundred threads made an ordinary query wait sixteen seconds.
LETTING_GO_AT_ONCE = 2
# Separate from the housekeeping limit above so capture cannot queue behind a channel deletion,
# and bounded because it is still a write per message in an armed thread.
TRANSCRIBING_AT_ONCE = 8


class CapturesMessages(Protocol):
    """What capturing a thread needs of the store that holds the transcripts.

    Named here rather than imported: which table holds a thread id is not this package's business.
    `is_logging` is synchronous because `on_message` asks it of every message in the server, and a
    database answer would scan a column that carries no index on purpose.
    """

    def is_logging(self, thread_id: int) -> bool: ...

    def nothing_to_capture(self, thread_id: int) -> None: ...

    async def capture(self, message: CapturedMessage) -> None: ...

    async def forget(self, message_ids: Sequence[int]) -> None: ...


def build_intents(*, capture_messages: bool = False) -> discord.Intents:
    """The gateway intents this bot asks Discord for.

    `message_content` is privileged: a Developer Portal toggle, and Discord's approval past a
    hundred servers, which is why it is behind a setting. Without it every message arrives with
    `content` empty. `members` is not needed: the one member lookup, when a board link is
    followed, is a REST fetch of a single member, which needs no intent. Turning it on would set
    `chunk_guilds_at_startup`, delaying the READY the delivery worker waits on.
    """
    intents = discord.Intents.default()
    intents.message_content = capture_messages
    return intents


def who_may_be_rung() -> discord.AllowedMentions:
    """Whom a message may notify, for every client that posts what GitHub says.

    GitHub bodies are mirrored verbatim, so `everyone` stays off. Roles stay on for team-review
    mentions, and `defuse_mentions` neutralises every mention GitHub wrote. `everyone=False` also
    takes @everyone out of the per-message allow-lists `/mentions` writes: theirs leaves it at a
    truthy sentinel that discord.py merges over this.
    """
    return discord.AllowedMentions(everyone=False, roles=True, users=True, replied_user=False)


def reopen_the_global_gate_when_cancelled(http: HTTPClient) -> None:
    """Make a cancelled REST call leave Discord reachable for every call after it (#290).

    On a global 429, discord.py 2.7.1 shuts a gate every request waits at, sleeps out the limit,
    and opens the gate again, with no try/finally. A call cancelled during that sleep leaves it
    shut, and every later request waits there until a restart, while the websocket, and so
    `/health`, stays up. The delivery worker's deadline cancels writes, so one deadline inside
    such a sleep would stop every thread post, edit and lookup, and hang every slash command that
    makes one before it replies, as `/refresh` and `/regenerate` do.

    So a cancelled call opens the gate again, if it is still shut, and stays cancelled: nothing it
    was sending lands late or twice. Only a cancel: the sleep is the one thing between shutting
    and opening, and nothing else can come out of it, so any other error leaves the gate alone.

    The gate opens at once, before the limit is over, and whichever call was cancelled: the one
    that shut it, one waiting at it, or one already past it while another sleeps out the limit.
    The requests waiting then go out early, meet the limit again and are retried by discord.py.
    Each of those 429s counts towards the invalid requests Discord tolerates, which is a cost the
    issue accepted: telling which call shut the gate would mean reaching further into discord.py.

    Wraps the method on this one client: discord.py's own calls look it up on the instance, so
    every one of them, the login included, goes through this. Delete it once discord.py opens the
    gate in a `finally`; the control test in tests/unit/discord_bot/test_client.py says when.
    """
    request = http.request

    @functools.wraps(request)
    async def cancelled_or_not(route: Route, **kwargs: object) -> object:
        try:
            return await request(route, **kwargs)  # type: ignore[arg-type]
        except asyncio.CancelledError:
            gate = http._global_over  # pyright: ignore[reportPrivateUsage]
            if not gate.is_set():
                gate.set()
            raise

    http.request = cancelled_or_not  # type: ignore[method-assign]


class ShannonBot(discord.Client):
    """Slash commands only, so a bare Client with a command tree is enough.

    Commands are handed in rather than built here: they need services that need this client, so it
    has to exist first.
    """

    def __init__(
        self,
        *,
        explain_error: ExplainError,
        capture_messages: bool = False,
    ) -> None:
        super().__init__(
            intents=build_intents(capture_messages=capture_messages),
            allowed_mentions=who_may_be_rung(),
            http_trace=counts_requests(),
        )
        reopen_the_global_gate_when_cancelled(self.http)
        times_the_waits(self.http)
        self.tree = app_commands.CommandTree(self)
        # Assignment is how discord.py documents installing this, and mypy has no way to say so.
        self.tree.on_error = self._command_failed  # type: ignore[method-assign]
        self._explain_error = explain_error
        # Handed in after construction, as the command list is: what they call needs this client.
        self._thread_gone: ThreadGone | None = None
        self._channel_gone: ChannelGone | None = None
        self._connected_hook: Connected | None = None
        self._letting_go = asyncio.Semaphore(LETTING_GO_AT_ONCE)
        self._capturing: CapturesMessages | None = None
        self._transcribing = asyncio.Semaphore(TRANSCRIBING_AT_ONCE)
        self._pending: list[Installable] = []
        # `is_ready` cannot answer this: it reports whether the cache has ever been filled, is set
        # once when READY arrives and cleared only by `close`, so a connection that came up and
        # later died still reads as ready.
        self._connected = False

    async def _command_failed(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        """An unanswered interaction leaves the person with a spinner until Discord gives up."""
        # Named, because the traceback does not say it. This is one handler for every
        # command and the frames under it are discord.py's own dispatch, so an operator
        # reading this learns what went wrong and not what to run again. None is reachable:
        # an interaction Discord could not resolve to a command carries no command.
        command = interaction.command
        logger.error(
            "the slash command %s failed",
            command.qualified_name if command is not None else "(unknown)",
            exc_info=error,
        )
        # An error handler that raises is worse than not having one: discord.py logs a second
        # traceback and the person is still left waiting. The interaction may also have expired
        # or already been answered, and neither is worth a stack trace. A dropped connection,
        # which discord.py re-raises raw after its own retries, is one line rather than the
        # stray-task traceback it used to be: the person never got an answer, and the log should
        # say so (#269).
        try:
            with contextlib.suppress(discord.HTTPException):
                await reply(DiscordInvocation(interaction), self._explain_error(error))
        except UNREACHABLE as unreachable:
            # The type alone: its text can hold the address of the answer, and the token that lets
            # anybody give it is part of that address. Issue #216.
            logger.warning(
                "could not reach Discord to answer the failed slash command: %s",
                type(unreachable).__name__,
            )

    def install(self, *commands: Installable) -> None:
        self._pending.extend(commands)

    def tell_when_a_channel_goes(self, gone: ChannelGone) -> None:
        self._channel_gone = gone

    def tell_when_a_message_arrives(self, capturing: CapturesMessages) -> None:
        self._capturing = capturing

    def tell_when_a_thread_goes(self, gone: ThreadGone) -> None:
        self._thread_gone = gone

    def tell_when_connected(self, connected: Connected) -> None:
        """Called on each new session: at startup, and after a reconnect that could not resume.

        Not on a resumed session, which Discord replays what was missed into. A new session
        replays nothing, so whatever was deleted while the bot was away is told by nothing else.
        """
        self._connected_hook = connected

    async def setup_hook(self) -> None:
        """Register the installed commands with Discord, once, at startup.

        A global sync rather than a per-guild one: this bot is invited to a server rather than built
        into one. A per-guild sync appears at once and is what to reach for while developing.
        """
        metrics.recorder.discord_connected(False)
        for command in self._pending:
            self.tree.add_command(command)
        await self.tree.sync()
        logger.info(
            "registered %s slash commands with Discord; a global sync can take up to an hour to "
            "appear in a server, so they may not be typeable yet",
            len(self._pending),
        )

    async def on_ready(self) -> None:
        self._note_the_connection(Connection.OPENED)
        logger.info("connected to Discord as %s", self.user)
        if self._connected_hook is None:
            return
        try:
            await self._connected_hook()
        except Exception as error:
            # As in `on_guild_channel_delete`: one line, no traceback, never silence. The next new
            # session tries again.
            logger.warning(
                "could not check the logged threads against Discord, so one deleted while the "
                "bot was away may still be logged: %r",
                error,
            )

    async def on_resumed(self) -> None:
        """A reconnection that resumes an existing session sends this and no READY.

        Watching only for READY would report a gateway that is up as down.
        """
        self._note_the_connection(Connection.RESUMED)
        logger.info("the connection to Discord came back")

    async def on_disconnect(self) -> None:
        """discord.py reconnects for ever by design, so this is not an error.

        It is recorded because a gateway that has stopped answering leaves the task running and the
        cache filled, so the health check has no other way to know.
        """
        # Said again for every attempt to come back that fails, and it was lost once.
        if self._connected:
            self._note_the_connection(Connection.LOST)
        logger.info("lost the connection to Discord, waiting for it to come back")

    def _note_the_connection(self, event: Connection) -> None:
        self._connected = event is not Connection.LOST
        metrics.recorder.discord_connection(event)
        metrics.recorder.discord_connected(self._connected)

    def gateway_is_up(self) -> bool:
        """Whether Discord can be reached right now, for the health check to answer with.

        A reconnection in progress reads as down while it lasts, which the health check's own start
        period and retries cover.
        """
        return self._connected and self.is_ready()

    async def on_message(self, message: Said) -> None:
        """One of these for every message in every channel of every server this bot is in.

        The order of the checks below is the design: the set lookup rules out almost everything. A
        dropped transcript line is gone and nothing rebuilds it, so a failure here is logged with
        its traceback rather than in one line as it is in the deletion handlers below.

        Discord hands this a `discord.Message`, which satisfies `Said`. `discord.Client` declares
        no `on_message` of its own, so taking the protocol overrides nothing. Issue #207.
        """
        if self._capturing is None:
            return
        if not self._capturing.is_logging(message.channel.id):
            return
        if not from_a_person(message):
            return
        if not has_words(message):
            self._capturing.nothing_to_capture(message.channel.id)
            return

        async with self._transcribing:
            try:
                await self._capturing.capture(captured(message))
            except Exception:
                logger.exception(
                    "could not keep a message from thread %s, so it will not be published",
                    message.channel.id,
                )

    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        """Drop a message somebody deleted before it was published.

        Edits are deliberately not honoured: whether one landed would depend on whether the quiet
        gap elapsed first. The raw event rather than `on_message_delete`, which discord.py
        dispatches only for a message it still has cached; nothing here is cached.
        """
        await self._forget(payload.channel_id, [payload.message_id])

    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        """A bulk delete sends this and no per-message deletion.

        Without it a moderator clearing a stretch of a thread would leave every message in it still
        queued to publish.
        """
        await self._forget(payload.channel_id, sorted(payload.message_ids))

    async def _forget(self, channel_id: int, message_ids: Sequence[int]) -> None:
        if self._capturing is None:
            return
        if not self._capturing.is_logging(channel_id):
            return
        async with self._transcribing:
            try:
                await self._capturing.forget(message_ids)
            except Exception:
                logger.exception(
                    "could not drop deleted messages from thread %s, so they may still publish",
                    channel_id,
                )

    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        """A channel has gone, and with it every thread that was in it.

        The per-thread events Discord sends alongside this cover only the threads discord.py still
        had cached, and it drops one the moment the thread archives, which Discord does by itself
        after a few days of quiet. So a quiet thread is announced by nothing else.
        """
        if self._channel_gone is None:
            return
        async with self._letting_go:
            try:
                await self._channel_gone(channel.id)
            except Exception as error:
                # One line and no traceback, which a channel of several hundred threads would
                # otherwise be several hundred of; but not nothing, since what is missed here is
                # never repaired. Letting go is two writes, the pointer and then the transcript,
                # and either can be the one that failed. `%r` because a bare TimeoutError says
                # nothing through str().
                logger.warning(
                    "could not finish letting go of the threads in deleted channel %s, so a "
                    "thread pointer (a draft card mirrored nowhere) or a transcript log may "
                    "still be held for them: %r",
                    channel.id,
                    error,
                )

    async def on_raw_thread_delete(self, payload: discord.RawThreadDeleteEvent) -> None:
        """Let go of a thread somebody removed, before anything writes to it again.

        A pull request or an issue is told again by its next webhook, and the write path turns the
        refusal into a replacement thread. A draft card on a project board has no webhook: the
        poller sees a row still holding a thread id and passes over the card without a Discord call,
        so a card parked in Done is mirrored nowhere, permanently, and nothing says so.
        """
        if self._thread_gone is None:
            return
        async with self._letting_go:
            try:
                await self._thread_gone(payload.thread_id)
            except Exception as error:
                # As in `on_guild_channel_delete`: one line, no traceback, never silence. #269.
                logger.warning(
                    "could not finish letting go of deleted thread %s, so its thread pointer (a "
                    "draft card mirrored nowhere) or its transcript log may still be held: %r",
                    payload.thread_id,
                    error,
                )
