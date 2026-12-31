"""How long the worker holds on, and that the shipped defaults say what they claim.

These read WorkerSettings and touch nothing else, so they belong beside the module rather than
in the file that drives a real queue.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from pydantic import ValidationError

from shannon.config import Settings
from shannon.services.delivery.worker import WorkerSettings


async def test_backoff_doubles_up_to_the_cap() -> None:
    settings = WorkerSettings(first_backoff=timedelta(seconds=5), max_backoff=timedelta(minutes=1))

    waits = [settings.backoff_for(attempts).total_seconds() for attempts in range(6)]

    assert waits == [5, 10, 20, 40, 60, 60]


def test_the_retry_budget_is_the_two_hours_it_claims_to_be() -> None:
    """Six comments quote this figure. It used to be 36 minutes."""
    held = WorkerSettings().total_backoff()

    assert timedelta(hours=2) <= held <= timedelta(hours=2, minutes=30)


class TestTheRetryBudgetThatShips:
    """The dataclass default is not what runs; Settings is, and the two had drifted apart."""

    def test_the_configured_budget_is_the_two_hours_claimed(self) -> None:
        held = WorkerSettings.from_settings(Settings()).total_backoff()

        assert timedelta(hours=2) <= held <= timedelta(hours=2, minutes=30)

    def test_the_dataclass_default_agrees_with_it(self) -> None:
        assert WorkerSettings().max_attempts == Settings().worker_max_attempts
        assert WorkerSettings().batch_size == Settings().worker_batch_size

    def test_a_worker_takes_one_delivery_at_a_time(self) -> None:
        """With more, one worker takes a whole burst and the others find an empty queue (#215)."""
        assert Settings().worker_batch_size == 1

    def test_a_process_works_on_one_delivery_at_a_time_and_on_four_at_most(self) -> None:
        """Each can hold three connections of the hundred a stock Postgres has."""
        assert Settings().worker_concurrency == 1
        assert Settings(worker_concurrency=4).worker_concurrency == 4
        for refused in (0, 5):
            with pytest.raises(ValidationError, match="worker_concurrency"):
                Settings(worker_concurrency=refused)
