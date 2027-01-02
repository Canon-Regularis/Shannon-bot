"""What an answer from GitHub amounts to: how it ended, what it says is left, and how long to wait.

Read by everything that sends GitHub a request, so an error raised for an answer and the number
counted for it come from one rule.
"""

from __future__ import annotations

import contextlib
import time
from email.utils import parsedate_to_datetime

import httpx

from shannon.domain.json import is_json_object
from shannon.domain.text import in_one_line
from shannon.metrics import Limit, Outcome

# How long to wait out a secondary rate limit that names itself only in its message. Issue #271.
# GitHub's documentation on REST rate limits says that with neither `retry-after` nor a spent
# counter to go on, an integration should wait at least one minute before trying again.
SECONDARY_LIMIT_WAIT_SECONDS = 60

# The words a secondary limit's message carries, matched in lower case. The second is what GitHub
# called the same limit before it was renamed, and still answers with on some endpoints.
_SECONDARY_LIMIT_WORDS = ("secondary rate limit", "abuse detection")


def outcome_of(response: httpx.Response) -> Outcome:
    """How a request ended, for one that was answered."""
    status = response.status_code
    if response.is_success:
        return Outcome.OK
    if status == 429 or is_rate_limited(response):
        return Outcome.RATE_LIMITED
    if status >= 500:
        return Outcome.SERVER_ERROR
    return _OUTCOMES.get(status, Outcome.REDIRECTED if response.is_redirect else Outcome.OTHER)


_OUTCOMES = {
    304: Outcome.NOT_MODIFIED,
    401: Outcome.UNAUTHORIZED,
    403: Outcome.FORBIDDEN,
    404: Outcome.NOT_FOUND,
    422: Outcome.REFUSED,
}


def limit_of(response: httpx.Response) -> Limit:
    """Which of the two limits a rate-limited answer is about."""
    spent = response.headers.get("x-ratelimit-remaining") == "0"
    return Limit.PRIMARY if spent else Limit.SECONDARY


def is_rate_limited(response: httpx.Response) -> bool:
    """Whether a 403 is GitHub asking for a wait rather than refusing outright.

    Two limits, answering differently. The primary one is the hourly budget and says so in the
    counter. The secondary one is about how fast requests arrive, spends no budget, and marks
    itself by asking for a wait or, failing that, only in its message, with the counter beside it
    often nowhere near zero. So reading the counter alone misses the limit this bot actually trips,
    which is the poller moving cards: filed as a refusal it loses the wait, and carrying on at the
    ordinary interval is how GitHub's documentation says an integration gets banned. A 429 is
    already a rate limit whatever else it carries, and the caller handles it.
    """
    if response.status_code != 403:
        return False
    if response.headers.get("x-ratelimit-remaining") == "0":
        return True
    return "retry-after" in response.headers or _names_a_secondary_limit(response)


def retry_after(response: httpx.Response) -> int | None:
    """Seconds to wait before trying again.

    The two headers are different kinds of number. `retry-after` is already a delay;
    `x-ratelimit-reset` is the epoch second the window reopens, so it is turned into a delay
    against GitHub's own `date` header, which is the clock it was measured on.

    A secondary limit that says so only in its message waits `SECONDARY_LIMIT_WAIT_SECONDS`, and
    never the reset. Issue #271: that header counts down the PRIMARY hourly window, so taking it
    here would stop the poller for up to an hour over a limit GitHub says clears in one minute.
    """
    delay = response.headers.get("retry-after")
    if delay and delay.isdigit():
        return int(delay)
    if _waits_out_a_secondary_limit(response):
        return SECONDARY_LIMIT_WAIT_SECONDS

    reset = response.headers.get("x-ratelimit-reset")
    if reset and reset.isdigit():
        return max(0, int(reset) - served_at(response))
    return None


def _waits_out_a_secondary_limit(response: httpx.Response) -> bool:
    """Whether this is the one rate limit with neither header to measure its wait by.

    A 403 or a 429, since GitHub answers a secondary limit with either. One with a `retry-after`
    or a spent counter keeps the wait it was given.
    """
    return (
        response.status_code in {403, 429}
        and response.headers.get("x-ratelimit-remaining") != "0"
        and "retry-after" not in response.headers
        and _names_a_secondary_limit(response)
    )


def _names_a_secondary_limit(response: httpx.Response) -> bool:
    said = words_of(response)
    return said is not None and any(words in said.lower() for words in _SECONDARY_LIMIT_WORDS)


def words_of(response: httpx.Response) -> str | None:
    """The `message` GitHub puts on an answer it is not happy with, where it put one as text.

    Tolerant of any body at all, because it is read from answers that are already failures: a
    proxy's HTML page or an object with no message is no words rather than a second failure.
    """
    try:
        payload = response.json()
    except ValueError:
        return None

    said = payload.get("message") if is_json_object(payload) else None
    return in_one_line(said) or None if isinstance(said, str) else None


def served_at(response: httpx.Response) -> int:
    served = response.headers.get("date")
    if served:
        with contextlib.suppress(TypeError, ValueError):
            return int(parsedate_to_datetime(served).timestamp())
    return int(time.time())
