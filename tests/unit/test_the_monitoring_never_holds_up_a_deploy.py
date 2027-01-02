"""`scripts/deploy.sh` and the optional Prometheus (#218).

Compose pulls every missing image before it starts anything. With the monitoring turned on, one
image that could not be pulled would keep the bot down, and the rollback after it as well. So the
bot is brought up without the monitoring, and the monitoring by itself afterwards.

These run the real script against `tests/support/deploy_stack.py`. Skipped on Windows, where bash
means something different on every machine; CI runs them on Linux and macOS.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from tests.support.deploy_stack import Box, build_box

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="runs deploy.sh under bash, which Windows does not reliably have",
)

NOT_STARTED = "Prometheus did not start"


@pytest.fixture
def box(tmp_path: Path) -> Box:
    return build_box(tmp_path)


@pytest.mark.parametrize("named", ["monitoring", '"monitoring"', "other,monitoring # a note"])
def test_it_is_started_when_env_asks_for_it(box: Box, named: str) -> None:
    new = box.with_monitoring()
    box.running(box.commits.old, database="0001", healthy=[new])
    box.profiles(named)

    result = box.run(new)

    assert result.returncode == 0, result.stdout + result.stderr
    assert box.monitoring_runs()
    assert NOT_STARTED not in result.stdout


def test_one_that_runs_already_is_made_again(box: Box) -> None:
    """Its rules are in a directory of the clone. Going back to a commit without them deletes that,
    and the container keeps hold of the deleted one."""
    new = box.with_monitoring()
    box.running(box.commits.old, database="0001", healthy=[new])
    box.profiles("monitoring")
    box.monitoring_already_runs()

    result = box.run(new)

    assert result.returncode == 0, result.stdout + result.stderr
    assert box.monitoring_runs()


@pytest.mark.parametrize("named", [None, "", "other", "monitoring-later"])
def test_it_is_left_alone_when_env_does_not(box: Box, named: str | None) -> None:
    new = box.with_monitoring()
    box.running(box.commits.old, database="0001", healthy=[new])
    if named is not None:
        box.profiles(named)

    result = box.run(new)

    assert result.returncode == 0, result.stdout + result.stderr
    assert not box.monitoring_runs()
    assert "monitoring" not in result.stdout


def test_an_image_that_cannot_be_pulled_does_not_keep_the_bot_down(box: Box) -> None:
    new = box.with_monitoring()
    box.running(box.commits.old, database="0001", healthy=[new])
    box.profiles("monitoring")
    box.monitoring_cannot_be_pulled()

    result = box.run(new)

    assert result.returncode == 0, result.stdout + result.stderr
    assert box.up() == new
    assert f"Deployed {new}" in result.stdout
    assert NOT_STARTED in result.stdout + result.stderr


def test_nor_does_it_stop_a_bad_build_being_rolled_back(box: Box) -> None:
    new = box.with_monitoring()
    box.running(box.commits.old, database="0001", healthy=[box.commits.old])
    box.profiles("monitoring")
    box.monitoring_cannot_be_pulled()

    result = box.run(new)

    assert result.returncode != 0
    assert box.up() == box.commits.old


def test_a_build_from_before_there_was_any_is_deployed_without_it(box: Box) -> None:
    box.running(box.commits.old, database="0001", healthy=[box.commits.plain])
    box.profiles("monitoring")

    result = box.run(box.commits.plain)

    assert result.returncode == 0, result.stdout + result.stderr
    assert not box.monitoring_runs()
    assert NOT_STARTED not in result.stdout
