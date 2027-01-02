"""The numbers this process keeps about its own work, and the page they are read from. Issue #218.

Every metric and every value a label can take is written here and nowhere else. A label is always a
member of an enum below. An owner, a repository, a login, an id, an address or the text of an error
never goes into one: each new value is a series kept for as long as the process runs, and the page
has no lock on it. Which delivery a number is about is the log's to say (`shannon/logs.py`).

Nothing that records may fail. It is called from inside the delivery worker and around every
request, and an error there would be taken for one in the work itself.

Each process keeps its own numbers and starts them at 0. Whatever reads them adds the processes up.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable
from enum import StrEnum
from functools import wraps
from typing import Concatenate

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    ProcessCollector,
    disable_created_metrics,
    generate_latest,
)
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.metrics_core import Metric
from prometheus_client.registry import Collector

logger = logging.getLogger(__name__)

CONTENT_TYPE = CONTENT_TYPE_LATEST

# The library adds a second series to each counter and histogram, holding when it was made. Nothing
# here reads it, and the start of the process is a number of its own.
disable_created_metrics()  # type: ignore[no-untyped-call]


class Operation(StrEnum):
    """What a request to GitHub is for. A category: the endpoint itself is the log's to name."""

    REPOSITORY = "repository"
    PEOPLE = "people"
    COMMITS = "commits"
    ITEM_READ = "item_read"
    ITEM_WRITE = "item_write"
    LABELS = "labels"
    BOARD_READ = "board_read"
    BOARD_WRITE = "board_write"
    # Asked as the App about itself: where it is installed, and what it is called.
    APP = "app"
    # An installation token asked for, which is a request of its own before the one it is for.
    TOKEN = "token"
    SIGN_IN = "sign_in"


class Credential(StrEnum):
    """Who a request to GitHub is made as, which is also whose hourly budget it spends.

    A refusal as the App or an installation is for whoever runs this to fix. One as a user is a
    single person who took back what they had allowed.
    """

    INSTALLATION = "installation"
    APP = "app"
    USER = "user"
    ANONYMOUS = "anonymous"
    OAUTH_CLIENT = "oauth_client"


class Outcome(StrEnum):
    """How a request to GitHub ended.

    `NOT_FOUND` is not a failure by itself. A 404 is the ordinary answer to several questions, such
    as whether somebody is a collaborator.
    """

    OK = "ok"
    NOT_MODIFIED = "not_modified"
    REDIRECTED = "redirected"
    NOT_FOUND = "not_found"
    RATE_LIMITED = "rate_limited"
    UNAUTHORIZED = "unauthorized"
    FORBIDDEN = "forbidden"
    REFUSED = "refused"
    SERVER_ERROR = "server_error"
    TIMEOUT = "timeout"
    UNREACHABLE = "unreachable"
    # Stopped from this side before an answer came: a delivery out of time, or a shutdown.
    CANCELLED = "cancelled"
    OTHER = "other"


class Limit(StrEnum):
    """Which of GitHub's two limits an answer is about: the hourly budget, or asking too fast."""

    PRIMARY = "primary"
    SECONDARY = "secondary"


class Work(StrEnum):
    """What is being tried again."""

    DELIVERY = "delivery"
    BOARD = "board"
    # Every board at once: the limit belongs to the installation that moves the cards.
    ALL_BOARDS = "all_boards"
    TRANSCRIPT = "transcript"


class Cause(StrEnum):
    """Why it is being tried again."""

    GITHUB_RATE_LIMIT = "github_rate_limit"
    GITHUB_AUTH = "github_auth"
    GITHUB_UNAVAILABLE = "github_unavailable"
    GITHUB_OTHER = "github_other"
    DISCORD = "discord"
    TIMEOUT = "timeout"
    OTHER = "other"


# In seconds. GitHub is given ten for each part of a request, and a delivery is stopped after sixty.
_DURATIONS = (0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 20.0, 60.0)


def _never_raises[**P](
    record: Callable[Concatenate[Recorder, P], None],
) -> Callable[Concatenate[Recorder, P], None]:
    """Keep an error in the numbers out of the work they are about.

    A delivery whose outcome could not be counted would be handed back and done again, for ever.
    Said once for each kind of number, since what fails once fails every time.
    """

    @wraps(record)
    def guarded(numbers: Recorder, /, *args: P.args, **kwargs: P.kwargs) -> None:
        try:
            record(numbers, *args, **kwargs)
        except Exception:
            if record.__name__ not in numbers.failed:
                numbers.failed.add(record.__name__)
                logger.exception(
                    "could not keep the numbers of %s; not said again", record.__name__
                )

    return guarded


class _Budgets(Collector):
    """What is left of each hourly budget GitHub counts, worked out when the page is read.

    Only the tightest budget of each credential is given, so a full one cannot hide a spent one.
    Each is left out once its hour is over. The bot asks nothing while it waits for that, so the
    last answer would otherwise stand for ever and read as a limit still spent.

    Which account a budget belongs to is not kept. Two that start again in the same second count as
    one, and the lower of them is the one that matters.
    """

    def __init__(self) -> None:
        self._held: dict[tuple[Credential, int], tuple[int, int, float]] = {}

    def note(
        self, credential: Credential, *, remaining: int, limit: int, resets_at: int, over_in: float
    ) -> None:
        now = time.time()
        self._drop_what_is_over(now)
        held = self._held.get((credential, resets_at))
        # The lowest seen in the hour. GitHub's answers can arrive in another order than they were
        # written in, and its own counter can step back up.
        if held is None or remaining * held[1] <= held[0] * limit:
            self._held[credential, resets_at] = (remaining, limit, now + over_in)

    def collect(self) -> Iterable[Metric]:
        self._drop_what_is_over(time.time())
        remaining = GaugeMetricFamily(
            "shannon_github_rate_limit_remaining",
            "Requests left this hour in the tightest GitHub budget. Absent when none is known.",
            labels=["credential"],
        )
        limit = GaugeMetricFamily(
            "shannon_github_rate_limit_limit",
            "Requests an hour in the same GitHub budget.",
            labels=["credential"],
        )
        for credential in Credential:
            budgets = [held for (whose, _), held in self._held.items() if whose is credential]
            if budgets:
                left, of, _ = min(budgets, key=lambda budget: budget[0] / budget[1])
                remaining.add_metric([credential], left)
                limit.add_metric([credential], of)
        return [remaining, limit]

    def _drop_what_is_over(self, now: float) -> None:
        self._held = {key: held for key, held in self._held.items() if held[2] > now}


class Recorder:
    """Every number of one process."""

    def __init__(self) -> None:
        # A registry of its own rather than the library's shared one, so a test starts from 0.
        self.registry = CollectorRegistry()
        self.failed: set[str] = set()
        # Memory, processor time and the start of the process. Linux only, and nothing elsewhere.
        ProcessCollector(registry=self.registry)

        self._github_requests = Counter(
            "shannon_github_requests_total",
            "Requests sent to GitHub, by what they were for, who as, and how they ended.",
            ["operation", "credential", "outcome"],
            registry=self.registry,
        )
        self._github_durations = Histogram(
            "shannon_github_request_duration_seconds",
            "How long GitHub took to answer, or how long it was waited for.",
            ["operation"],
            buckets=_DURATIONS,
            registry=self.registry,
        )
        self._github_limits = Counter(
            "shannon_github_rate_limits_total",
            "Answers in which GitHub asked for a wait, by which of its two limits it was.",
            ["credential", "kind"],
            registry=self.registry,
        )
        self._github_blocked_until = Gauge(
            "shannon_github_blocked_until_timestamp_seconds",
            "When the latest wait GitHub asked for is over, or 0 if it has asked for none.",
            ["credential"],
            registry=self.registry,
        )
        # There from the start, at 0. A series that first appears at 1 has not gone up as far as an
        # alert can see, so the first limit after every restart would be missed.
        for credential in Credential:
            self._github_blocked_until.labels(credential)
            for kind in Limit:
                self._github_limits.labels(credential, kind)
        self._blocked_until: dict[Credential, float] = {}
        self._github_budgets = _Budgets()
        self.registry.register(self._github_budgets)

        self._retries = Counter(
            "shannon_retries_total",
            "Work put off to be tried again, by what it is and what stopped it.",
            ["work", "cause"],
            registry=self.registry,
        )

    def page(self) -> bytes:
        """Every number, as Prometheus reads them."""
        return generate_latest(self.registry)

    @_never_raises
    def github_request(
        self, operation: Operation, credential: Credential, outcome: Outcome, *, seconds: float
    ) -> None:
        self._github_requests.labels(operation, credential, outcome).inc()
        self._github_durations.labels(operation).observe(seconds)

    @_never_raises
    def github_budget(
        self, credential: Credential, *, remaining: int, limit: int, resets_at: int, over_in: float
    ) -> None:
        """What one answer says is left. `resets_at` is GitHub's clock, `over_in` seconds from now.

        Both, because the first is the same number in every answer about one hour, and the second
        does not depend on this server's clock being right.
        """
        if limit > 0:
            self._github_budgets.note(
                credential,
                remaining=remaining,
                limit=limit,
                resets_at=resets_at,
                over_in=over_in,
            )

    @_never_raises
    def github_limited(self, credential: Credential, kind: Limit, *, wait: float) -> None:
        self._github_limits.labels(credential, kind).inc()
        # The latest of them: a short limit on one installation does not end a long one on another.
        until = max(self._blocked_until.get(credential, 0.0), time.time() + wait)
        self._blocked_until[credential] = until
        self._github_blocked_until.labels(credential).set(until)

    @_never_raises
    def retry(self, work: Work, cause: Cause) -> None:
        self._retries.labels(work, cause).inc()


# This process's own. Read through the module (`metrics.recorder`), so a test can put a fresh one
# in its place.
recorder = Recorder()
