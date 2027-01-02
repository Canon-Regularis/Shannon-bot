from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Generator, Sequence
from dataclasses import dataclass
from typing import Final, NotRequired, Protocol, TypedDict

import aiohttp
import discord
from discord import ui

from shannon.discord_bot.errors import (
    ChannelNotFoundError,
    DiscordGatewayError,
    DiscordPermissionError,
    DiscordUnreachableError,
    SignedOutError,
    ThreadNotFoundError,
    ThreadStartedEmptyError,
    ThreadStartedSignedOutError,
    ThreadStartedWithoutPermissionError,
)
from shannon.discord_bot.layout import as_message
from shannon.discord_bot.observing import counted, counts
from shannon.discord_bot.panels import Panel
from shannon.domain.text import in_one_line
from shannon.metrics import ThreadOperation

logger = logging.getLogger(__name__)

# Who one message is allowed to notify, as Discord account ids. None means the caller has no
# opinion and the client's own `AllowedMentions` applies untouched; an empty sequence means
# nobody may be notified. Both are falsy, so every check here is `is None` and never `if notify`.
Notify = Sequence[int] | None

# Discord's own ceiling.
THREAD_NAME_LIMIT = 100

# The only channel types Discord will open a thread in.
THREADABLE = (discord.TextChannel, discord.ForumChannel)

# Everywhere a slash command can be run from, which is everywhere `post_in_channel` is asked to
# post (issue #229). A forum and a category have no message box of their own to run one in.
POSTABLE = (discord.TextChannel, discord.VoiceChannel, discord.StageChannel, discord.Thread)

# How long a browser waits on Discord to say who one member is, before that counts as no answer.
# The one caller is a board link being followed. It ends the WAIT and nothing else: discord.py's
# request runs on to its own end, for the reason `DiscordThreadGateway.member` gives. Found
# reviewing #201.
MEMBER_LOOKUP_SECONDS = 5

# Discord not reached at all, as distinct from Discord answering no. discord.py retries a reset
# connection itself and then re-raises the transport error raw rather than as one of its own: an
# `OSError`, which a `TimeoutError` is, or an aiohttp error that is not one, such as a server
# disconnecting. One tuple for every place that maps or catches them, `client` included, so they
# cannot drift apart. Issue #269.
UNREACHABLE = (aiohttp.ClientError, OSError)


class _Notified(TypedDict):
    """The allow-list keyword, present or absent.

    A TypedDict rather than a plain dict so the calls below stay checkable. discord.py overloads
    `send` and `create_thread` twelve ways; splatting a `dict[str, object]` into one tells the
    checker nothing about the keys, so every overload fails and each reports its own mismatch.
    That is where fifty-seven of this file's errors came from, on eleven lines.
    """

    allowed_mentions: NotRequired[discord.AllowedMentions]


def _may_notify(notify: Notify) -> _Notified:
    """No keyword rather than a permissive object.

    discord.py merges a per-call value over the client's and has no value meaning "leave it alone",
    so `users=True` would override a client default that had since changed. Only `users` is set,
    because un-merged this object's `everyone` is discord.py's truthy `default` sentinel and the
    payload would carry `parse: ['everyone', 'roles']`; the merge against the client's own strips it
    back out. The ids are wrapped because `AllowedMentions.to_dict` reads `.id` off each entry, so a
    bare int raises `AttributeError` inside discord.py before any request is made, which is not an
    `HTTPException` and walks past the translation below.
    """
    if notify is None:
        return {}
    return {
        "allowed_mentions": discord.AllowedMentions(
            users=[discord.Object(id=user_id) for user_id in notify]
        )
    }


async def _post(
    where: discord.abc.Messageable,
    content: str | None,
    view: ui.LayoutView | None,
    notify: Notify,
) -> discord.Message:
    """One message, carrying components or text and never both.

    Discord refuses a message with components beside content, and `as_message` already answers
    with one or the other. Written as a branch rather than a keyword dict because that is what
    lets discord.py's overloads be checked: the `LayoutView` overloads take no content, and
    nothing that hands over a dict can show it is not passing one.

    Anywhere that takes a message, not only a thread, since `post_in_channel` posts into channels
    as well (issue #229).
    """
    if view is None:
        return await where.send(content=content, **_may_notify(notify))
    return await where.send(view=view, **_may_notify(notify))


def why_threads_will_not_open(channel: object) -> str | None:
    """What is wrong with a channel as a home for this bot's threads, or None if nothing is.

    Asked by `/register` and `/set_channel` before either writes anything down: found out at sync
    time instead, a refused create is a 400 the queue retries for two hours and then drops.
    """
    if not isinstance(channel, THREADABLE):
        return "Use a text or forum channel."
    if isinstance(channel, discord.ForumChannel) and channel.flags.require_tag:
        return (
            "That forum requires a tag on every post, and this bot does not set one. "
            "Turn off Require Tags in the channel's settings, or pick another channel."
        )
    return _missing_thread_permission(channel)


def _missing_thread_permission(channel: discord.abc.GuildChannel) -> str | None:
    """The thread permissions this bot has not been given in a channel, or None if it has them all.

    A missing permission is permanent, so a channel accepted without one refuses every delivery
    afterwards: the queue drops each on its first attempt with a log line nobody reads, and the
    person who ran the command was told it worked. Asked of the bot rather than of the caller,
    because Discord will offer an administrator a channel this bot cannot see. Manage Threads shuts
    a finished item's thread and reopens one for a late comment, and the runtime path steps over a
    refusal so the mirror survives it, so a server without it would notice only that nothing had
    closed; the closing header says so too, for a permission taken away later. Read Message
    History is what rewriting the metadata block or a mirrored comment needs, so a server without
    it would see each thread appear once and never change. Nothing is checked where the guild is
    not cached, which is a client still starting.
    """
    me = getattr(getattr(channel, "guild", None), "me", None)
    if me is None:
        return None

    allowed = channel.permissions_for(me)
    # Read Message History in both: rewriting the metadata block or a mirrored comment fetches it
    # first, and Discord counts that fetch as reading history. Without it every rewrite is a
    # permanent refusal, which is the failure this check exists to catch at the door. Issue #269.
    if isinstance(channel, discord.ForumChannel):
        # A forum post is a thread, and creating one is Send Messages in the forum itself.
        wanted = (
            ("View Channel", allowed.view_channel),
            ("Send Messages", allowed.send_messages),
            ("Send Messages in Threads", allowed.send_messages_in_threads),
            ("Manage Threads", allowed.manage_threads),
            ("Read Message History", allowed.read_message_history),
        )
    else:
        # Opening the thread and writing in it are separate permissions in a text channel.
        wanted = (
            ("View Channel", allowed.view_channel),
            ("Create Public Threads", allowed.create_public_threads),
            ("Send Messages in Threads", allowed.send_messages_in_threads),
            ("Manage Threads", allowed.manage_threads),
            ("Read Message History", allowed.read_message_history),
        )

    missing = [name for name, held in wanted if not held]
    if not missing:
        return None
    return f"This bot has not been given {', '.join(missing)} there."


# The longest window Discord offers before it archives a quiet thread by itself. Its default of
# one day would archive most threads while their item was still open.
#
# `Final` so the value keeps its literal type. discord.py types this parameter as the four
# windows it accepts, and a plain `int` matches none of them.
ARCHIVE_AFTER_MINUTES: Final = 10080


@dataclass(frozen=True, slots=True)
class ThreadHandle:
    thread_id: int
    message_id: int | None = None


class OpensThreads(Protocol):
    async def create(
        self, *, channel_id: int, name: str, panel: Panel, notify: Notify = None
    ) -> ThreadHandle: ...

    async def update(
        self,
        *,
        thread_id: int,
        message_id: int | None,
        name: str,
        panel: Panel,
        notify: Notify = None,
    ) -> ThreadHandle: ...

    async def delete(self, *, thread_id: int) -> None: ...


class PostsToThread(Protocol):
    async def post(self, *, thread_id: int, panel: Panel, notify: Notify = None) -> int: ...


class PostsInChannels(Protocol):
    """Posting wherever a command was run, which may be a channel rather than a thread.

    Issue #229. A reminder goes off where it was asked for, and a slash command can be run in any
    channel. Its own role rather than a widening of `post`, whose callers rebuild a thread when it
    answers that one has gone: somewhere a reminder was asked for has nothing to rebuild.
    """

    async def post_in_channel(
        self, *, channel_id: int, panel: Panel, notify: Notify = None
    ) -> int: ...


class RevisesMessages(Protocol):
    """Rewriting one message already in a thread, in place.

    Its own role rather than part of `OpensThreads.update`, which rewrites the metadata block: that
    one renames the thread in the same breath and falls back to posting a replacement when the
    message has gone. Neither is wanted for a mirrored comment.
    """

    async def revise(self, *, thread_id: int, message_id: int, panel: Panel) -> bool: ...


class ShutsThread(Protocol):
    """Shut means locked against replies and archived out of the channel, in one edit - or two
    for a thread Discord has already archived by itself, which it will not edit otherwise."""

    async def set_shut(self, *, thread_id: int, shut: bool) -> None: ...


class ArchivesThreads(Protocol):
    """Whether a thread is archived, and archiving one without touching its lock. Issue #185.

    Apart from `ShutsThread`, which locks and archives together and is for an item that has
    finished. This is for putting a quiet thread back the way Discord left it after something wrote
    to it: archived out of the channel, and still open to anybody who replies.
    """

    async def is_archived(self, *, thread_id: int) -> bool: ...

    async def archive(self, *, thread_id: int) -> None: ...


class FindsThreads(Protocol):
    """Which channel a thread is in.

    The row records it too and is the cheaper answer, so this is for rows written before it did.
    """

    async def channel_of(self, *, thread_id: int) -> int | None: ...


class KnowsItsServers(Protocol):
    """Whether the bot is in a server now. Async because a process with no gateway connection has no
    list of its servers and has to ask Discord."""

    async def is_in(self, guild_id: int) -> bool: ...


class FindsMembers(Protocol):
    """A server's member as Discord has them now, or None where they are not in it."""

    async def member(self, *, guild_id: int, user_id: int) -> object | None: ...


class ThreadGateway(
    OpensThreads,
    PostsToThread,
    PostsInChannels,
    RevisesMessages,
    ShutsThread,
    ArchivesThreads,
    FindsThreads,
    KnowsItsServers,
    FindsMembers,
    Protocol,
):
    """Everything this project does to Discord threads and channels, in one object.

    One Discord client is all there is; callers name the roles they actually use.
    """


def truncate_thread_name(name: str) -> str:
    name = name.strip() or "Untitled"
    if len(name) <= THREAD_NAME_LIMIT:
        return name
    return name[: THREAD_NAME_LIMIT - 1] + "…"


@contextlib.contextmanager
def _translated(what: str) -> Generator[None]:
    """Discord's refusals as this project's errors, named by what the bot was trying to do.

    Forbidden is a subclass of HTTPException, so catching the general one first would file a missing
    permission as a temporary refusal and retry it for two hours. Discord not being reached at all
    is a gateway error too, worded as what it is rather than as a refusal.
    """
    try:
        yield
    except discord.Forbidden as exc:
        raise DiscordPermissionError(
            f"Discord will not let the bot {what}: {in_one_line(exc)}"
        ) from exc
    except discord.HTTPException as exc:
        raise DiscordGatewayError(f"Discord refused to {what}: {in_one_line(exc)}") from exc
    except UNREACHABLE as exc:
        raise DiscordUnreachableError(
            f"could not reach Discord to {what}: {type(exc).__name__} {in_one_line(exc)}"
        ) from exc


class DiscordThreadGateway:
    """ThreadGateway on top of a live discord.py client."""

    def __init__(self, client: discord.Client) -> None:
        self._client = client
        # Member lookups that outlived the wait for them, held until discord.py is done with them:
        # the event loop keeps only a weak reference to a task. See `member`.
        self._lookups: set[asyncio.Task[discord.Member]] = set()

    @counts(ThreadOperation.OPEN)
    async def create(
        self, *, channel_id: int, name: str, panel: Panel, notify: Notify = None
    ) -> ThreadHandle:
        channel = await self._channel(channel_id)
        name = truncate_thread_name(name)
        content, view = as_message(panel)

        if isinstance(channel, discord.ForumChannel):
            with _translated("create a thread"):
                # Branched for the reason `_post` gives; a forum's opening post is a message.
                created = (
                    await channel.create_thread(
                        name=name,
                        auto_archive_duration=ARCHIVE_AFTER_MINUTES,
                        content=content,
                        **_may_notify(notify),
                    )
                    if view is None
                    else await channel.create_thread(
                        name=name,
                        auto_archive_duration=ARCHIVE_AFTER_MINUTES,
                        view=view,
                        **_may_notify(notify),
                    )
                )
            return ThreadHandle(thread_id=created.thread.id, message_id=created.message.id)

        if isinstance(channel, discord.TextChannel):
            with _translated("create a thread"):
                thread = await channel.create_thread(
                    name=name,
                    type=discord.ChannelType.public_thread,
                    auto_archive_duration=ARCHIVE_AFTER_MINUTES,
                )

            # Opening the thread and writing in it are two calls. Losing the id here would
            # strand the thread and have the retry open another, so it travels with the failure.
            try:
                with _translated("post the first message"):
                    # `TextChannel.create_thread` takes neither the content nor an allow-list:
                    # it opens an empty thread and the first message is a separate call.
                    message = await _post(thread, content, view, notify)
            except DiscordPermissionError as error:
                # Still permanent, or the worker retries a refusal that waiting never mends; the
                # error's own class is all it reads, never `__cause__`. Issue #269.
                raise ThreadStartedWithoutPermissionError(
                    str(error), thread_id=thread.id
                ) from error
            except SignedOutError as error:
                raise ThreadStartedSignedOutError(str(error), thread_id=thread.id) from error
            except DiscordGatewayError as error:
                raise ThreadStartedEmptyError(str(error), thread_id=thread.id) from error
            return ThreadHandle(thread_id=thread.id, message_id=message.id)

        raise ChannelNotFoundError(
            f"Channel {channel_id} is a {type(channel).__name__}, which cannot hold threads"
        )

    @counts(ThreadOperation.UPDATE)
    async def update(
        self,
        *,
        thread_id: int,
        message_id: int | None,
        name: str,
        panel: Panel,
        notify: Notify = None,
    ) -> ThreadHandle:
        thread = await self._thread(thread_id)
        name = truncate_thread_name(name)

        with _translated("update the thread"):
            await self._wake(thread)
            # Renames are rate limited hard, so only spend one when the title actually moved.
            if thread.name != name:
                await thread.edit(name=name)
            resolved_message_id = await self._edit_or_post(thread, message_id, panel, notify)

        return ThreadHandle(thread_id=thread.id, message_id=resolved_message_id)

    @counts(ThreadOperation.POST)
    async def post(self, *, thread_id: int, panel: Panel, notify: Notify = None) -> int:
        content, view = as_message(panel)
        thread = await self._thread(thread_id)
        with _translated("post to the thread"):
            await self._wake(thread)
            message = await _post(thread, content, view, notify)
        return message.id

    @counts(ThreadOperation.POST_IN_CHANNEL)
    async def post_in_channel(self, *, channel_id: int, panel: Panel, notify: Notify = None) -> int:
        """Post wherever a command was run: a channel, or a thread in one. Issue #229.

        Somewhere that has gone is `ChannelNotFoundError`, which is permanent, where `post` answers
        a missing thread with an error its callers rebuild on: a reminder has no thread of its own
        to rebuild, so a channel deleted since it was asked for is the end of it. So is anywhere
        that cannot take a message at all, which a command run in a channel never names but an id
        written down for later can come to.

        A thread is woken first, for the reason `_wake` gives. Shutting it again is the caller's,
        because only the item's row knows whether it was meant to be shut.
        """
        content, view = as_message(panel)
        channel = await self._channel(channel_id)
        if not isinstance(channel, POSTABLE):
            raise ChannelNotFoundError(
                f"Channel {channel_id} is a {type(channel).__name__}, which cannot take a message"
            )
        with _translated("post in the channel"):
            if isinstance(channel, discord.Thread):
                await self._wake(channel)
            message = await _post(channel, content, view, notify)
        return message.id

    @counts(ThreadOperation.REVISE)
    async def revise(self, *, thread_id: int, message_id: int, panel: Panel) -> bool:
        """Rewrite one message in place, answering whether it was still there to rewrite.

        False where somebody has deleted it in Discord. No replacement is posted, unlike the
        metadata block's `update`: the block is the thread's own header and a thread without one is
        broken, while a mirrored comment is a record of something said - and a message a person
        removed from their thread is not one to put back under them. The caller logs it and stops.

        Nobody is notified, and nothing here could change that. Discord sends no notification for an
        edit whatever the content says, which is why an allow-list is not even a parameter: offering
        one would imply this can ping somebody newly named by the edit, and it cannot.

        Waking first for the same reason every write path does it: Discord refuses every edit to an
        archived thread, and a thread goes quiet while the item it belongs to is still open. The
        caller shuts it again afterwards.
        """
        content, view = as_message(panel)
        thread = await self._thread(thread_id)
        with _translated("rewrite the message"):
            await self._wake(thread)
            try:
                message = await thread.fetch_message(message_id)
            except discord.NotFound:
                logger.info(
                    "message %s in thread %s is gone, so there was nothing to rewrite",
                    message_id,
                    thread_id,
                )
                return False
            # Nulling `embed` and `attachments` is what discord.py requires to attach a view to a
            # message that had none, and a link preview left in would refuse the edit - the same
            # dance `_edit_or_post` does for the block.
            await message.edit(content=content, embed=None, attachments=[], view=view)
        return True

    @counts(ThreadOperation.SHUT)
    async def set_shut(self, *, thread_id: int, shut: bool) -> None:
        """Shut a thread, or give it back, doing nothing to one Discord says is that way already.

        Discord says, and not the cache: another process may have shut a thread this one still
        has down as open, since the cache hears of it only from the gateway. Trusted, that would
        leave a reopened item's thread locked for good, with the row saying it is not (#215).
        """
        thread = await self._thread(thread_id)
        if thread.locked == shut and thread.archived == shut:
            thread = await self._as_discord_has_it(thread)
        if thread.locked == shut and thread.archived == shut:
            return

        with _translated("close the thread" if shut else "reopen the thread"):
            if shut and thread.archived:
                # Discord archived it by itself after a quiet week, and it refuses every edit to
                # an archived thread that does not unarchive it - so the one-edit shut below was
                # refused, every time it was asked. Locked on the way out of the archive and
                # archived again after, so it is never open in between and nobody can reply into
                # it. Issue #198: a draft card is usually archived on the board once it has gone
                # quiet, which is exactly when its thread has.
                await thread.edit(archived=False, locked=True)
            # Both halves in one PATCH, so no attempt can leave a thread archived and
            # unlocked: anybody may reopen an unlocked thread and the first reply would, while
            # the row went on saying shut. Manage Threads is needed for this and for the reopen.
            await thread.edit(archived=shut, locked=shut)

    @counts(ThreadOperation.LOOK_UP)
    async def channel_of(self, *, thread_id: int) -> int | None:
        """Which channel a thread is actually in, or None if it is not there any more.

        Gone is an ordinary answer and the caller drops the pointer; a refusal or an outage still
        raises, because read as gone either would open a second thread beside a working one.
        """
        try:
            thread = await self._thread(thread_id)
        except ThreadNotFoundError:
            return None
        return thread.parent_id

    @counts(ThreadOperation.LOOK_UP)
    async def is_archived(self, *, thread_id: int) -> bool:
        """Whether Discord has archived a thread, answering no for one that is not there.

        Gone is not archived: the write that follows rebuilds it, and a new thread starts awake. A
        refusal or an outage still raises, the way `channel_of` does. With a gateway connection an
        active thread is in the cache, so asking about one costs no call.
        """
        try:
            thread = await self._thread(thread_id)
        except ThreadNotFoundError:
            return False
        return thread.archived

    @counts(ThreadOperation.ARCHIVE)
    async def archive(self, *, thread_id: int) -> None:
        """Archive a thread and leave its lock as it is. Issue #185.

        Not `set_shut`, which locks as it archives: right for an item that has finished, and wrong
        for one that has only gone quiet, whose thread has to take a reply from anybody.
        """
        thread = await self._thread(thread_id)
        if thread.archived:
            return
        with _translated("archive the thread"):
            logger.info(
                "thread %s was archived before it was written to, archiving it again", thread.id
            )
            await thread.edit(archived=True)

    async def is_in(self, guild_id: int) -> bool:
        """Asked when Discord has refused something as though a permission were missing.

        discord.py empties the guild from its cache the moment the bot is removed, and a channel it
        can no longer see refuses exactly like one it is not allowed to touch. A guild not yet
        cached, during a start or a reconnect, answers False too, and waiting suits both.
        """
        self._require_a_connection()
        return self._client.get_guild(guild_id) is not None

    @counts(ThreadOperation.FIND_MEMBER)
    async def member(self, *, guild_id: int, user_id: int) -> discord.Member | None:
        """A member of a server as Discord has them now, or None if they are not in it.

        Fetched, never read from the cache. With the members intent off, discord.py keeps no
        current record of anybody's roles - it caches little beyond the bot itself and whoever is
        in a voice channel, and no member update arrives to keep even those current - and a role
        taken away a minute ago is exactly what this is asked about. Found reviewing #201.

        Not in the server is an answer and nothing else is. A server the bot cannot see, a
        refusal, an outage or no answer in time all raise, so the caller can tell "no longer a
        member" from "could not ask" - and refuse on either. That includes a server Discord has
        listed and not yet filled in: after a fresh identify every server is a stub with no roles
        and no owner until its own event arrives, while the client still reports itself ready, and
        a member fetched against one holds nothing, which would read as a lost role.

        The WAIT is limited, never discord.py's request. A request cancelled at any point while a
        global rate limit is being slept out, by itself or by another request, makes the client
        open discord.py's gate at once (#290), so the requests behind it go out before the limit
        is over and meet it again. A lookup that runs out of time is left to finish on its own
        instead, and its answer goes unread.
        """
        self._require_a_connection()
        guild = self._client.get_guild(guild_id)
        if guild is None or guild.unavailable:
            raise DiscordGatewayError(
                f"the bot cannot see server {guild_id}, so nobody in it can be asked about"
            )
        lookup = asyncio.create_task(guild.fetch_member(user_id))
        self._lookups.add(lookup)
        lookup.add_done_callback(self._settled)
        done, _ = await asyncio.wait({lookup}, timeout=MEMBER_LOOKUP_SECONDS)
        try:
            if not done:
                raise TimeoutError
            return lookup.result()
        except discord.NotFound:
            return None
        except (discord.HTTPException, *UNREACHABLE) as exc:
            # Forbidden lands here as well, deliberately: a member the bot is not allowed to look
            # up is one it cannot vouch for, which is not the same as one who has left.
            raise DiscordGatewayError(
                f"Discord would not say whether {user_id} is in server {guild_id}: "
                f"{type(exc).__name__} {in_one_line(exc)}"
            ) from exc

    def _settled(self, lookup: asyncio.Task[discord.Member]) -> None:
        """Let go of a finished lookup, and read how it ended.

        Read even where nobody is waiting for it any more, so a late failure is not reported as an
        exception nobody retrieved.
        """
        self._lookups.discard(lookup)
        with contextlib.suppress(asyncio.CancelledError):
            lookup.exception()

    async def delete(self, *, thread_id: int) -> None:
        """Remove a thread the sync path opened and then could not use.

        A failure here is not worth raising: nobody is going to write to that thread, and the
        sync that won has already done the useful work.
        """
        try:
            with counted(ThreadOperation.DELETE, where=thread_id):
                thread = await self._thread(thread_id)
                with _translated("delete the thread"):
                    await thread.delete()
        except DiscordGatewayError as error:
            logger.warning("could not remove the stranded thread %s: %s", thread_id, error)

    async def _wake(self, thread: discord.Thread) -> None:
        """Discord archives a thread on its own once it goes quiet and then refuses every edit.

        Without this the first event after a quiet spell fails and so does every event after it.
        """
        if thread.archived:
            logger.info("thread %s was archived, reopening it to write", thread.id)
            await thread.edit(archived=False)

    async def _edit_or_post(
        self, thread: discord.Thread, message_id: int | None, panel: Panel, notify: Notify = None
    ) -> int:
        content, view = as_message(panel)
        if message_id is not None:
            try:
                message = await thread.fetch_message(message_id)
            except discord.NotFound:
                logger.info("metadata message %s is gone, posting a replacement", message_id)
            else:
                # An edit notifies nobody whatever it says, so the allow-list changes nothing.
                # Nulling `embed` and `attachments` is what discord.py requires to attach a view
                # to a message without one, and a link preview left in would refuse the edit.
                await message.edit(
                    content=content, embed=None, attachments=[], view=view, **_may_notify(notify)
                )
                return message.id

        # A new message does notify, unlike the edit above, which is why `update` takes an
        # allow-list at all.
        replacement = await _post(thread, content, view, notify)
        return replacement.id

    def _require_a_connection(self) -> None:
        """Nothing is looked up on a client that is not connected.

        On a client that has never connected, or one that has dropped, resolving a channel or a
        thread raises `AttributeError: '_MissingSentinel' object has no attribute 'is_set'` out of
        discord.py's internals, which is not a `discord.HTTPException` and so goes past the
        translation below to be retried for two hours. `is_ready` is safe to ask at any point in a
        client's life: it checks the sentinel before the event. A gateway error rather than a
        permanent one, because a bot that has dropped usually comes back.
        """
        if not self._client.is_ready():
            raise DiscordGatewayError(
                "the Discord gateway is not connected, so nothing can be read or written yet"
            )

    async def _resolve(
        self,
        snowflake: int,
        *,
        noun: str,
        missing: type[ChannelNotFoundError] | type[ThreadNotFoundError],
        cached: bool = True,
    ) -> discord.abc.GuildChannel | discord.Thread | discord.abc.PrivateChannel:
        """Whatever Discord has under an id, keeping a refusal, an outage and absence apart.

        Callers rebuild on a missing thread and give up on a refusal, so reporting a refusal as
        missing would have a temporary loss of access delete the item's record of its thread and
        orphan everything already mirrored into it. discord.py drops a thread from the guild cache
        the moment it archives, so the fetch is the only route to the archived thread `_wake` exists
        to reopen, and a 503 lands in it: raw, it passes through `delete`, which suppresses this
        project's gateway error, and reaches the command replies, which match on this project's
        errors. One body for channels and threads, so that rule is kept in one place. Issue #269.
        """
        self._require_a_connection()
        found = self._client.get_channel(snowflake) if cached else None
        if found is not None:
            return found
        try:
            return await self._client.fetch_channel(snowflake)
        except discord.NotFound as exc:
            raise missing(f"{noun.capitalize()} {snowflake} is not there") from exc
        except discord.Forbidden as exc:
            raise DiscordPermissionError(
                f"Discord will not let the bot see {noun} {snowflake}"
            ) from exc
        except discord.HTTPException as exc:
            raise DiscordGatewayError(
                f"Discord refused to look up {noun} {snowflake}: {in_one_line(exc)}"
            ) from exc
        except UNREACHABLE as exc:
            raise DiscordUnreachableError(
                f"could not reach Discord to look up {noun} {snowflake}: "
                f"{type(exc).__name__} {in_one_line(exc)}"
            ) from exc

    async def _channel(
        self, channel_id: int
    ) -> discord.abc.GuildChannel | discord.Thread | discord.abc.PrivateChannel:
        # Whatever Discord has under the id, which each caller narrows to what it can use.
        return await self._resolve(channel_id, noun="channel", missing=ChannelNotFoundError)

    async def _as_discord_has_it(self, thread: discord.Thread) -> discord.Thread:
        """The same thread asked about again, unless it was only just fetched."""
        if self._client.get_channel(thread.id) is None:
            return thread
        return await self._thread(thread.id, cached=False)

    async def _thread(self, thread_id: int, *, cached: bool = True) -> discord.Thread:
        """The thread behind an id; anything else Discord has under it reads as no thread."""
        channel = await self._resolve(
            thread_id, noun="thread", missing=ThreadNotFoundError, cached=cached
        )
        if not isinstance(channel, discord.Thread):
            raise ThreadNotFoundError(f"{thread_id} is not a thread")
        return channel
