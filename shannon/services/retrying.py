"""Which cause a failure is counted under, when work is put off or a command fails. Issue #218."""

from __future__ import annotations

from shannon.discord_bot.errors import DiscordGatewayError, DiscordPermissionError
from shannon.github.errors import (
    GitHubAuthError,
    GitHubError,
    GitHubRateLimitError,
    GitHubUnavailableError,
)
from shannon.metrics import Cause

# The narrow ones first: the first that fits is the answer.
_CAUSES: tuple[tuple[type[Exception], Cause], ...] = (
    (GitHubRateLimitError, Cause.GITHUB_RATE_LIMIT),
    (GitHubAuthError, Cause.GITHUB_AUTH),
    (GitHubUnavailableError, Cause.GITHUB_UNAVAILABLE),
    (GitHubError, Cause.GITHUB_OTHER),
    (DiscordPermissionError, Cause.DISCORD_PERMISSION),
    (DiscordGatewayError, Cause.DISCORD),
    # A delivery stopped for taking too long, so GitHub or Discord being slow rather than failing.
    (TimeoutError, Cause.TIMEOUT),
)


def cause_of(error: BaseException) -> Cause:
    # That error is also the catch-all for an answer without a name of its own, such as the 410 of a
    # repository whose issues are turned off. GitHub was up to give it, so it is not an outage.
    if isinstance(error, GitHubUnavailableError) and error.status and error.status < 500:
        return Cause.GITHUB_OTHER
    return next((cause for kind, cause in _CAUSES if isinstance(error, kind)), Cause.OTHER)
