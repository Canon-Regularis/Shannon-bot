"""The numbers one process keeps, and what may stand in them. Issue #218."""

from __future__ import annotations

import logging
import re
import time
from enum import StrEnum
from types import SimpleNamespace

import prometheus_client
import pytest

from shannon import metrics
from shannon.metrics import (
    Cause,
    Connection,
    Credential,
    DiscordOperation,
    Limit,
    Operation,
    Outcome,
    Recorder,
    Result,
    ThreadOperation,
    Wait,
    Work,
)
from tests.support.numbers import Numbers

LEFT = "shannon_github_rate_limit_remaining"
OF = "shannon_github_rate_limit_limit"
BLOCKED = "shannon_github_blocked_until_timestamp_seconds"


class Time:
    def __init__(self, now: float) -> None:
        self.now = now

    def time(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Time:
    clock = Time(1_000.0)
    monkeypatch.setattr(metrics, "time", clock)
    return clock


def everything(recorder: Recorder) -> None:
    """One of each number, with every value each of its labels can take."""
    for operation in Operation:
        for credential in Credential:
            for outcome in Outcome:
                recorder.github_request(operation, credential, outcome, seconds=0.2)
    for credential in Credential:
        recorder.github_budget(
            credential, remaining=1, limit=60, resets_at=int(time.time()) + 60, over_in=60
        )
        for kind in Limit:
            recorder.github_limited(credential, kind, wait=60)
    for work in Work:
        for cause in Cause:
            recorder.retry(work, cause)
    for asked in DiscordOperation:
        for outcome in Outcome:
            recorder.discord_request(asked, outcome, seconds=0.2)
    for wait in Wait:
        recorder.discord_waited(wait, seconds=2)
    for done in ThreadOperation:
        for result in Result:
            recorder.thread_operation(done, result)
    recorder.discord_connected(True)
    for event in Connection:
        recorder.discord_connection(event)
    for cause in Cause:
        recorder.command_failed(cause)


class TestThePage:
    def test_every_number_says_what_it_is(self, numbers: Numbers) -> None:
        everything(numbers.recorder)

        described = re.findall(r"^# HELP (shannon_\S+) (.+)$", numbers.text, re.M)

        assert {name for name, _ in described} == {
            "shannon_github_requests_total",
            "shannon_github_request_duration_seconds",
            "shannon_github_rate_limits_total",
            BLOCKED,
            LEFT,
            OF,
            "shannon_retries_total",
            "shannon_discord_requests_total",
            "shannon_discord_request_duration_seconds",
            "shannon_discord_rate_limit_wait_seconds",
            "shannon_discord_thread_operations_total",
            "shannon_discord_connected",
            "shannon_discord_connection_events_total",
            "shannon_command_failures_total",
        }

    def test_every_value_of_a_label_is_one_this_project_wrote_down(self, numbers: Numbers) -> None:
        """A label with any other value in it could hold a name or an id."""
        allowed: dict[str, tuple[type[StrEnum], ...]] = {
            "operation": (Operation, DiscordOperation, ThreadOperation),
            "credential": (Credential,),
            "outcome": (Outcome,),
            "kind": (Limit, Wait),
            "work": (Work,),
            "cause": (Cause,),
            "result": (Result,),
            "event": (Connection,),
        }
        everything(numbers.recorder)

        for name, lines in numbers.samples.items():
            if name.startswith("shannon_"):
                for labels in lines:
                    for label, value in labels:
                        known = {one for kind in allowed.get(label, ()) for one in kind}
                        assert label == "le" or value in known, (name, label, value)

    def test_it_holds_no_more_lines_than_a_small_server_can_keep(self, numbers: Numbers) -> None:
        """Every combination at once, which never happens. It is the most there can ever be."""
        everything(numbers.recorder)

        assert sum(len(lines) for lines in numbers.samples.values()) < 1_500

    def test_two_recorders_share_nothing(self) -> None:
        one, other = Numbers(Recorder()), Numbers(Recorder())

        one.recorder.retry(Work.BOARD, Cause.OTHER)

        assert one.counted("shannon_retries_total") == {("other", "board"): 1}
        assert other.counted("shannon_retries_total") == {}


class TestTheConnectionToDiscord:
    UP = "shannon_discord_connected"
    EVENTS = "shannon_discord_connection_events_total"

    def test_a_process_without_one_says_nothing_about_it(self, numbers: Numbers) -> None:
        """A worker's 0 would read as a connection that is down."""
        assert self.UP not in numbers.text
        assert self.EVENTS not in numbers.text

    def test_one_that_is_not_up_yet_is_0_and_has_lost_nothing(self, numbers: Numbers) -> None:
        numbers.recorder.discord_connected(False)

        assert numbers.of(self.UP) == 0
        assert numbers.of(self.EVENTS, event="lost") == 0

    def test_it_can_go_up_and_down(self, numbers: Numbers) -> None:
        for up in (False, True, False, True):
            numbers.recorder.discord_connected(up)

        assert numbers.of(self.UP) == 1
        assert numbers.recorder.failed == set()


class TestWhatIsLeftOfABudget:
    def note(self, numbers: Numbers, left: int, *, of: int = 5_000, resets_at: int = 4_600) -> None:
        numbers.recorder.github_budget(
            Credential.INSTALLATION,
            remaining=left,
            limit=of,
            resets_at=resets_at,
            over_in=resets_at - 1_000,
        )

    def left(self, numbers: Numbers) -> tuple[float | None, float | None]:
        return (
            numbers.of(LEFT, credential="installation"),
            numbers.of(OF, credential="installation"),
        )

    def test_it_is_what_github_said(self, numbers: Numbers, clock: Time) -> None:
        self.note(numbers, 4_321)

        assert self.left(numbers) == (4_321, 5_000)

    def test_nothing_is_said_of_one_nobody_has_asked_about(self, numbers: Numbers) -> None:
        """Not 0, which would say that it is spent."""
        assert self.left(numbers) == (None, None)

    def test_the_tightest_one_is_given(self, numbers: Numbers, clock: Time) -> None:
        """By the share that is left. Budgets differ in size, and 50 of 60 is nearly all of it."""
        self.note(numbers, 50, of=60, resets_at=4_601)
        self.note(numbers, 100, of=5_000, resets_at=4_602)
        self.note(numbers, 4_900, of=5_000, resets_at=4_603)

        assert self.left(numbers) == (100, 5_000)

    def test_an_answer_that_comes_late_does_not_put_any_back(
        self, numbers: Numbers, clock: Time
    ) -> None:
        self.note(numbers, 10)
        self.note(numbers, 30)

        assert self.left(numbers) == (10, 5_000)

    def test_it_is_gone_once_its_hour_is_over(self, numbers: Numbers, clock: Time) -> None:
        """The bot asks nothing while it waits, so no answer comes to say that it is full again."""
        self.note(numbers, 0)
        clock.now = 4_599
        assert self.left(numbers) == (0, 5_000)

        clock.now = 4_600
        assert self.left(numbers) == (None, None)

    def test_the_next_hour_counts_from_the_start(self, numbers: Numbers, clock: Time) -> None:
        self.note(numbers, 0)
        clock.now = 4_600
        self.note(numbers, 4_999, resets_at=8_200)

        assert self.left(numbers) == (4_999, 5_000)

    def test_a_budget_of_nothing_is_not_kept(self, numbers: Numbers, clock: Time) -> None:
        self.note(numbers, 0, of=0)

        assert self.left(numbers) == (None, None)


class TestALimit:
    def test_each_is_there_at_0_before_the_first(self, numbers: Numbers) -> None:
        """One that first appears at 1 has not gone up, as far as an alert can see."""
        limits = numbers.samples["shannon_github_rate_limits_total"]

        assert len(limits) == len(Credential) * len(Limit)
        assert set(limits.values()) == {0}
        assert set(numbers.samples[BLOCKED].values()) == {0}

    def test_the_latest_wait_is_the_one_that_stands(self, numbers: Numbers, clock: Time) -> None:
        """A short one on one installation does not end a long one on another."""
        numbers.recorder.github_limited(Credential.INSTALLATION, Limit.PRIMARY, wait=3_000)
        numbers.recorder.github_limited(Credential.INSTALLATION, Limit.SECONDARY, wait=60)
        numbers.recorder.github_limited(Credential.USER, Limit.SECONDARY, wait=60)

        assert numbers.counted(BLOCKED) == {("installation",): 4_000, ("user",): 1_060}


class TestAnErrorInTheNumbers:
    @pytest.fixture
    def broken(self, numbers: Numbers, monkeypatch: pytest.MonkeyPatch) -> Recorder:
        def fails(*_: object, **__: object) -> None:
            raise RuntimeError("the library is broken")

        monkeypatch.setattr(prometheus_client.Counter, "labels", fails)
        # What is left of a budget is kept without the library, and needs only the time.
        monkeypatch.setattr("shannon.metrics.time", SimpleNamespace(time=fails))
        return numbers.recorder

    def test_it_never_reaches_the_work(self, broken: Recorder) -> None:
        broken.retry(Work.DELIVERY, Cause.OTHER)
        broken.github_limited(Credential.APP, Limit.PRIMARY, wait=1)
        broken.github_request(Operation.APP, Credential.APP, Outcome.OK, seconds=1)
        broken.github_budget(Credential.APP, remaining=1, limit=60, resets_at=1, over_in=60)

        assert broken.failed == {"retry", "github_limited", "github_request", "github_budget"}

    def test_it_is_said_once_for_each_kind(
        self, broken: Recorder, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.ERROR, logger="shannon.metrics"):
            for _ in range(3):
                broken.retry(Work.DELIVERY, Cause.OTHER)
                broken.github_limited(Credential.APP, Limit.PRIMARY, wait=1)

        assert [record.getMessage().split(";")[0] for record in caplog.records] == [
            "could not keep the numbers of retry",
            "could not keep the numbers of github_limited",
        ]
        assert all(record.exc_info for record in caplog.records)
