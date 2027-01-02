"""Counting and timing what is asked of Discord. Issue #218.

The requests through aiohttp's own trace, which discord.py offers a place for. It is told of every
attempt: the ones discord.py makes again by itself, the answers to slash commands, which go another
way through the library, and a request that never came back.

An address of Discord's can hold the token that answers a slash command. Only what kind of request
it was leaves `operation_of`.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

import aiohttp

from shannon import metrics
from shannon.metrics import DiscordOperation, Outcome


def counts_requests() -> aiohttp.TraceConfig:
    """What to hand a discord.py client as its `http_trace`. One each: a client keeps its own."""
    trace = aiohttp.TraceConfig()
    trace.on_request_start.append(_started)
    trace.on_request_end.append(_answered)
    trace.on_request_exception.append(_failed)
    return trace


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


async def _answered(
    session: aiohttp.ClientSession,
    request: SimpleNamespace,
    answer: aiohttp.TraceRequestEndParams,
) -> None:
    operation, status = operation_of(str(answer.url)), answer.response.status
    _count(operation, outcome_of(status), request)


async def _failed(
    session: aiohttp.ClientSession,
    request: SimpleNamespace,
    failure: aiohttp.TraceRequestExceptionParams,
) -> None:
    _count(operation_of(str(failure.url)), without_an_answer(failure.exception), request)


def _count(operation: DiscordOperation, outcome: Outcome, request: SimpleNamespace) -> None:
    metrics.recorder.discord_request(operation, outcome, seconds=time.monotonic() - request.since)
