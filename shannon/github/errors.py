from __future__ import annotations

from shannon.domain.errors import ShannonError


class GitHubError(ShannonError):
    """Anything that went wrong talking to GitHub."""


class GitHubNotFoundError(GitHubError):
    """The repository or pull request does not exist, or the token cannot see it."""


class NoStatusFieldError(GitHubNotFoundError):
    """The board opened, and has no Status field this bot can read. Issue #246.

    A `GitHubNotFoundError` so everything that already treats a board it cannot read as one goes
    on doing so, and its own type so the service in front of the picker can say what is wrong
    and remember it, rather than ask GitHub again on every keystroke.
    """


class GitHubAuthError(GitHubError):
    """The token is missing, expired, or lacks the scope for this call."""


# The longest GitHub's own primary rate limit window runs, which resets hourly. A `retry-after`
# past that is a header nobody meant, and sitting one out would hold the work back for the rest of
# the day on the strength of a number nothing here can check.
RATE_LIMIT_CEILING = 3600


class GitHubRateLimitError(GitHubError):
    """GitHub answered, and asked for a wait before it will answer again.

    `retry_after` is that wait in whole seconds, or None where GitHub gave none that could be read.
    """

    def __init__(self, message: str, *, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after

    @property
    def wait(self) -> int:
        """How long to leave GitHub alone, in seconds: what it asked for, within reason, or 0."""
        return min(self.retry_after or 0, RATE_LIMIT_CEILING)


class GitHubRefusedError(GitHubError):
    """GitHub understood the request perfectly well and would not do it.

    Never worth retrying, unlike a GitHub that could not be reached: a reviewer who is not a
    collaborator, the author themselves, somebody already asked. The message is GitHub's own.
    """


class GitHubUnavailableError(GitHubError):
    """GitHub returned a server error or the request never completed.

    Also the catch-all for an answer this bot has no better name for: a 400, a 410, a redirect it
    will not follow. `status` is the HTTP status where GitHub answered, and None where no usable
    answer came back at all. A caller that must tell GitHub being down from GitHub turning one
    request down reads it (#324): only a 5xx, or None, is the first.
    """

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status
