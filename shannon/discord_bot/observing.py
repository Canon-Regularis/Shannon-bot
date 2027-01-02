"""Counting and timing what is asked of Discord. Issue #218.

The requests through aiohttp's own trace, which discord.py offers a place for. It is told of every
attempt: the ones discord.py makes again by itself, the answers to slash commands, which go another
way through the library, and a request that never came back.

An address of Discord's can hold the token that answers a slash command. Only what kind of request
it was leaves `operation_of`.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import math
import time
from collections.abc import Callable, Coroutine, Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import urlsplit

import aiohttp
import discord
from discord.http import HTTPClient, Route

from shannon import metrics
from shannon.discord_bot.errors import (
    ChannelNotFoundError,
    DiscordGatewayError,
    DiscordPermissionError,
    DiscordUnreachableError,
    SignedOutError,
    ThreadNotFoundError,
)
from shannon.metrics import Cause, DiscordOperation, Outcome, Result, ThreadOperation, Wait

logger = logging.getLogger(__name__)

# The shortest wait that is counted. Requests of one kind in one channel go one at a time until
# discord.py knows their limit, which is a moment each when all is well.
WORTH_COUNTING_SECONDS = 1.0
# From here a wait gets a line of its own in the log, since discord.py writes none about it. A
# delivery is stopped after sixty seconds, and this is what one of those may have been doing.
WORTH_A_LINE_SECONDS = 10.0


@dataclass(slots=True)
class _Call:
    """One call into discord.py, which may send several requests or none."""

    since: float
    sent: bool = False
    # Whether the latest answer ends it, and is not one that discord.py tries again.
    final: bool = False
    # When that answer had been read to its end.
    answered: float | None = None


_call: ContextVar[_Call | None] = ContextVar("_call", default=None)


def counts_requests() -> aiohttp.TraceConfig:
    """What to hand a discord.py client as its `http_trace`. One each: a client keeps its own."""
    trace = aiohttp.TraceConfig()
    trace.on_request_start.append(_started)
    trace.on_request_end.append(_answered)
    trace.on_request_exception.append(_failed)
    trace.on_response_chunk_received.append(_read)
    return trace


def times_the_waits(http: HTTPClient) -> None:
    """Notice when discord.py waits by itself, without a 429 that says so.

    It does that in two places, and writes about neither above DEBUG. The request that used up a
    limit has its answer, and is kept until the limit is over. Others queue before they are sent,
    behind a limit that another one met or behind one that is only slow, which cannot be told apart
    from here. Wraps the method on this one client, as `reopen_the_global_gate_when_cancelled` does.
    """
    request = http.request

    @functools.wraps(request)
    async def timed(route: Route, **kwargs: object) -> object:
        call = _Call(time.monotonic())
        token = _call.set(call)
        try:
            return await request(route, **kwargs)  # type: ignore[arg-type]
        finally:
            _call.reset(token)
            if not call.sent:
                # The longest of them: whoever asked did not wait for the end of it.
                _waited(Wait.QUEUED, call.since, operation_of(route.url), _GIVEN_UP)
            elif call.answered is not None:
                _waited(Wait.HELD_BACK, call.answered, operation_of(route.url), _HELD_BACK)

    http.request = timed  # type: ignore[method-assign]


def operation_of(url: str) -> DiscordOperation:
    """What kind of request an address is for."""
    address = urlsplit(url)
    if address.scheme in {"ws", "wss"}:
        return DiscordOperation.GATEWAY
    parts = [part for part in address.path.split("/") if part]
    if parts[:1] == ["api"]:
        # And the version after it.
        parts = parts[2:]
    match parts:
        case ["channels", _, "messages", *_]:
            return DiscordOperation.MESSAGE
        case ["channels", *_]:
            return DiscordOperation.CHANNEL
        case ["guilds", _, "members", *_]:
            return DiscordOperation.MEMBER
        case ["guilds", *_]:
            return DiscordOperation.SERVER
        case ["applications", *_]:
            return DiscordOperation.COMMANDS
        case ["interactions" | "webhooks", *_]:
            return DiscordOperation.REPLY
        case ["gateway", *_]:
            return DiscordOperation.GATEWAY
        case ["users" | "oauth2", *_]:
            return DiscordOperation.SIGN_IN
        case _:
            return DiscordOperation.OTHER


def outcome_of(status: int) -> Outcome:
    """How a request ended that Discord answered."""
    if status >= 500:
        return Outcome.SERVER_ERROR
    if status >= 400:
        return _OUTCOMES.get(status, Outcome.REFUSED)
    return Outcome.REDIRECTED if status >= 300 else Outcome.OK


_OUTCOMES = {
    401: Outcome.UNAUTHORIZED,
    403: Outcome.FORBIDDEN,
    404: Outcome.NOT_FOUND,
    429: Outcome.RATE_LIMITED,
}


def without_an_answer(error: BaseException) -> Outcome:
    """How one ended that Discord never answered."""
    if isinstance(error, asyncio.CancelledError):
        return Outcome.CANCELLED
    if isinstance(error, TimeoutError):
        return Outcome.TIMEOUT
    return (
        Outcome.UNREACHABLE if isinstance(error, aiohttp.ClientError | OSError) else Outcome.OTHER
    )


async def _started(
    session: aiohttp.ClientSession,
    request: SimpleNamespace,
    asked: aiohttp.TraceRequestStartParams,
) -> None:
    request.since = time.monotonic()
    call = _call.get()
    if call is None:
        return
    call.final, call.answered = False, None
    if not call.sent:
        call.sent = True
        _waited(Wait.QUEUED, call.since, operation_of(str(asked.url)), _QUEUED)


async def _answered(
    session: aiohttp.ClientSession,
    request: SimpleNamespace,
    answer: aiohttp.TraceRequestEndParams,
) -> None:
    operation, status = operation_of(str(answer.url)), answer.response.status
    _count(operation, outcome_of(status), request)
    if status == 429:
        _limited(operation, answer.response.headers)
    elif status < 500 and (call := _call.get()) is not None:
        # discord.py sleeps after the others as well, but to try them again.
        call.final = True


async def _read(
    session: aiohttp.ClientSession,
    request: SimpleNamespace,
    answer: aiohttp.TraceResponseChunkReceivedParams,
) -> None:
    """The whole answer is there. `_answered` is told when it begins, and the rest can be slow."""
    if (call := _call.get()) is not None and call.final:
        call.answered = time.monotonic()


async def _failed(
    session: aiohttp.ClientSession,
    request: SimpleNamespace,
    failure: aiohttp.TraceRequestExceptionParams,
) -> None:
    _count(operation_of(str(failure.url)), without_an_answer(failure.exception), request)


def _count(operation: DiscordOperation, outcome: Outcome, request: SimpleNamespace) -> None:
    metrics.recorder.discord_request(operation, outcome, seconds=time.monotonic() - request.since)


_QUEUED = (
    "a request to Discord waited %.0fs for its turn (%s), behind a rate limit or a slower request"
)
_GIVEN_UP = (
    "a request to Discord was given up after it waited %.0fs for its turn (%s), behind a rate "
    "limit or a slower request"
)
_HELD_BACK = "Discord's rate limit held a request back for %.0fs after its answer (%s)"


def _waited(kind: Wait, since: float, operation: DiscordOperation, line: str) -> None:
    seconds = time.monotonic() - since
    if seconds < WORTH_COUNTING_SECONDS:
        return
    metrics.recorder.discord_waited(kind, seconds=seconds)
    if seconds >= WORTH_A_LINE_SECONDS:
        logger.warning(line, seconds, operation)


def _limited(operation: DiscordOperation, headers: Mapping[str, str]) -> None:
    """A request answered with a 429. discord.py logs each, except one from Cloudflare."""
    wait = _seconds(headers.get("Retry-After", ""))
    # Everything Discord itself answers has passed through its proxy, which signs it here. It is
    # how discord.py tells the two apart as well.
    if "Via" not in headers:
        metrics.recorder.discord_waited(Wait.CLOUDFLARE, seconds=wait)
        logger.warning(
            "a request was turned away in front of Discord (%s), which is what too many refused "
            "requests lead to",
            operation,
        )
        return
    scope = headers.get("X-RateLimit-Scope", "")
    metrics.recorder.discord_waited(_SCOPES.get(scope, Wait.ROUTE), seconds=wait)


_SCOPES = {"global": Wait.GLOBAL, "shared": Wait.SHARED}


def _seconds(said: str) -> float:
    """A number of seconds out of a header, or 0 for anything else there."""
    try:
        seconds = float(said)
    except ValueError:
        return 0.0
    return max(seconds, 0.0) if math.isfinite(seconds) else 0.0


@contextmanager
def counted(operation: ThreadOperation, *, where: object) -> Generator[None]:
    """Count one thing done to a thread or a channel, and pass on whatever comes out of it."""
    try:
        yield
    except BaseException as error:
        result = result_of(error)
        metrics.recorder.thread_operation(operation, result)
        if result is Result.MISSING_PERMISSION:
            # Some callers say something else about it, or nothing. This is what leads from an
            # alert to the place where the permission is missing.
            logger.warning(
                "missing a permission in Discord, or not in that server any more "
                "(%s, in channel or thread %s): %s",
                operation,
                where,
                error,
            )
        raise
    metrics.recorder.thread_operation(operation, Result.OK)


def counts[F: Callable[..., Coroutine[Any, Any, object]]](
    operation: ThreadOperation,
) -> Callable[[F], F]:
    """`counted` around a whole method, which names its thread or its channel by keyword."""

    def around(method: F) -> F:
        @functools.wraps(method)
        async def noted(*args: object, **kwargs: object) -> object:
            where = kwargs.get("thread_id", kwargs.get("channel_id"))
            with counted(operation, where=where):
                return await method(*args, **kwargs)

        return cast("F", noted)

    return around


def result_of(error: BaseException) -> Result:
    """What an error says became of it."""
    if isinstance(error, asyncio.CancelledError):
        return Result.CANCELLED
    for kind, result in _RESULTS:
        if isinstance(error, kind):
            return result
    if not isinstance(error, DiscordGatewayError):
        return Result.OTHER
    # The general error is raised for a refusal, for a connection that is down, and around another
    # of these for a thread left empty. What it was raised from tells them apart.
    reason = error.__cause__
    if isinstance(reason, DiscordGatewayError):
        return result_of(reason)
    return Result.REFUSED if isinstance(reason, discord.HTTPException) else Result.UNREACHABLE


_RESULTS: tuple[tuple[type[DiscordGatewayError], Result], ...] = (
    (DiscordPermissionError, Result.MISSING_PERMISSION),
    (SignedOutError, Result.SIGNED_OUT),
    (ChannelNotFoundError, Result.GONE),
    (ThreadNotFoundError, Result.GONE),
    (DiscordUnreachableError, Result.UNREACHABLE),
)


def cause_of_discords_own(error: BaseException) -> Cause | None:
    """Why a command failed on an error of discord.py's that nothing here translated, if it did.

    Answering a command raises these: the three seconds for it were over, or the connection was
    gone. Read here, because nothing in `commands/` but a callback names discord.py (#207).
    """
    if isinstance(error, discord.Forbidden):
        return Cause.DISCORD_PERMISSION
    # aiohttp is only used to talk to Discord.
    if isinstance(error, discord.HTTPException | aiohttp.ClientError):
        return Cause.DISCORD
    # An option somebody filled in with what it does not take, such as a member who has left.
    return Cause.REFUSED if isinstance(error, discord.app_commands.TransformerError) else None
