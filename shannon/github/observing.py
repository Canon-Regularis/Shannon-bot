"""Counting and timing what is sent to GitHub, one request at a time. Issue #218.

Around each place a request goes out, rather than inside httpx. A hook there is not told about a
request that never came back, and the same client is used to ask Discord things as well.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

import httpx

from shannon import metrics
from shannon.github.answers import limit_of, outcome_of, retry_after, served_at
from shannon.github.errors import RATE_LIMIT_CEILING, GitHubUnavailableError
from shannon.metrics import Credential, Operation, Outcome

logger = logging.getLogger(__name__)


async def observed(
    operation: Operation,
    credential: Credential,
    answer: Awaitable[httpx.Response],
    *,
    outcome: Callable[[httpx.Response], Outcome] = outcome_of,
) -> httpx.Response:
    """Wait for one answer and hand it on unchanged, error and all, having counted it.

    Only the request itself: a token minted for it is a request of its own, counted as one.
    """
    started = time.monotonic()
    try:
        response = await answer
    except BaseException as error:
        _count(operation, credential, without_an_answer(error), started)
        raise
    ended = outcome(response)
    _count(operation, credential, ended, started)
    _note_the_budget(credential, response)
    if ended is Outcome.RATE_LIMITED:
        wait = min(retry_after(response) or 0, RATE_LIMIT_CEILING)
        kind = limit_of(response)
        metrics.recorder.github_limited(credential, kind, wait=wait)
        # Some callers carry on without the answer and say nothing. This is what leads from an
        # alert to the delivery it happened in, whose id is on the line by itself.
        logger.warning(
            "GitHub's %s rate limit was reached (%s, as %s): it asks for %ss",
            kind,
            operation,
            credential,
            wait,
        )
    return response


def _count(operation: Operation, credential: Credential, outcome: Outcome, started: float) -> None:
    metrics.recorder.github_request(
        operation, credential, outcome, seconds=time.monotonic() - started
    )


def without_an_answer(error: BaseException) -> Outcome:
    """How a request ended that never got one."""
    if isinstance(error, asyncio.CancelledError):
        return Outcome.CANCELLED
    # The second is a read cut off by `reads_cut_off_after`, which says it in this project's words.
    if isinstance(error, httpx.TimeoutException | GitHubUnavailableError):
        return Outcome.TIMEOUT
    return Outcome.UNREACHABLE if isinstance(error, httpx.HTTPError) else Outcome.OTHER


def _note_the_budget(credential: Credential, response: httpx.Response) -> None:
    """Keep what an answer says is left. Every one from the API does, a 304 included."""
    said = [response.headers.get(f"x-ratelimit-{name}", "") for name in _COUNTED]
    if all(value.isdecimal() for value in said):
        remaining, limit, resets_at = (int(value) for value in said)
        metrics.recorder.github_budget(
            credential,
            remaining=remaining,
            limit=limit,
            resets_at=resets_at,
            over_in=resets_at - served_at(response),
        )


_COUNTED = ("remaining", "limit", "reset")
