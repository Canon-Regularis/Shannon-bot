"""`scripts/deploy.sh` runs the worker processes `.env` asks for, and no others (#215).

They are extra: the main process works the queue as well. So a deploy brings them up on the build it
deploys, looks at them, and says so when one is not healthy, but never rolls back for it. What has
to hold is that none is left on a build that was replaced, whichever way the deploy went. That is
hardest when going back to a build from before there were any, whose stack file does not name them
and whose image cannot run one.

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

NOT_HEALTHY = "worker processes did not become healthy"


@pytest.fixture
def box(tmp_path: Path) -> Box:
    return build_box(tmp_path)


def _failed_log(box: Box, commit: str) -> str:
    return (box.state / "logs" / f"shannon-failed-{commit}.log").read_text()


class TestGoingForward:
    def test_it_starts_as_many_as_env_asks_for(self, box: Box) -> None:
        new = box.with_a_worker_service()
        box.running(box.commits.old, database="0001", healthy=[new])
        box.ask_for_workers("2")

        result = box.run(new)

        assert result.returncode == 0, result.stdout + result.stderr
        assert box.workers() == [new, new]
        assert "2 of 2 healthy" in result.stdout
        assert NOT_HEALTHY not in result.stdout

    @pytest.mark.parametrize("asked", [None, "0", ""])
    def test_none_are_started_or_looked_for_unless_asked_for(
        self, box: Box, asked: str | None
    ) -> None:
        new = box.with_a_worker_service()
        box.running(box.commits.old, database="0001", healthy=[new])
        if asked is not None:
            box.ask_for_workers(asked)

        result = box.run(new)

        assert result.returncode == 0, result.stdout + result.stderr
        assert box.workers() == []
        assert "Checking the worker processes" not in result.stdout

    def test_the_ones_running_move_to_the_new_build(self, box: Box) -> None:
        old = box.with_a_worker_service(on=box.commits.old)
        new = box.with_a_worker_service()
        box.running(old, database="0001", healthy=[old, new])
        box.workers_running(old, 2)
        box.ask_for_workers("2")

        result = box.run(new)

        assert result.returncode == 0, result.stdout + result.stderr
        assert box.workers() == [new, new]
        assert not [call for call in box.calls() if call.startswith("stop ")]

    def test_one_that_is_not_healthy_is_said_and_rolls_nothing_back(self, box: Box) -> None:
        """The main process is healthy and works the queue, so the deploy is a good one."""
        new = box.with_a_worker_service()
        box.running(box.commits.old, database="0001", healthy=[new])
        box.ask_for_workers("2")
        box.workers_fail(new)

        result = box.run(new)

        assert result.returncode == 0, result.stdout + result.stderr
        assert box.up() == new
        assert f"2 of the 2 {NOT_HEALTHY}" in result.stdout
        # Last, where the person watching still sees it.
        assert result.stdout.index(f"Deployed {new}") < result.stdout.index(NOT_HEALTHY)
        assert not box.stopped()

    def test_some_are_not_enough(self, box: Box) -> None:
        new = box.with_a_worker_service()
        box.running(box.commits.old, database="0001", healthy=[new])
        box.ask_for_workers("3")
        box.workers_fail(new, count=1)

        result = box.run(new)

        assert result.returncode == 0, result.stdout + result.stderr
        assert f"1 of the 3 {NOT_HEALTHY}" in result.stdout

    def test_a_deploy_that_waits_on_discord_says_it_too(self, box: Box) -> None:
        new = box.with_a_worker_service()
        box.running(box.commits.old, database="0001", healthy=[box.commits.old, new])
        box.discord_down()
        box.ask_for_workers("1")
        box.workers_fail(new)

        result = box.run(new, "--without-discord", env={"SHANNON_VERIFY_TIMEOUT_SECONDS": "40"})

        assert result.returncode == 3, result.stdout + result.stderr
        assert f"1 of the 1 {NOT_HEALTHY}" in result.stdout

    def test_one_stopped_while_it_looks_at_them_can_be_finished(self, box: Box) -> None:
        new = box.with_a_worker_service()
        box.running(box.commits.old, database="0001", healthy=[new])
        box.ask_for_workers("1")
        box.kill_at("before", "ps -q worker")

        assert box.run(new).returncode == 2
        assert box.stopped()
        result = box.run("--resume", script=box.saved_copy())

        assert result.returncode == 0, result.stdout + result.stderr
        assert box.workers() == [new]


class TestGoingBack:
    def test_to_a_build_that_has_workers(self, box: Box) -> None:
        """Its own workers come back with it."""
        old = box.with_a_worker_service(on=box.commits.old)
        new = box.with_a_worker_service()
        box.running(old, database="0001", healthy=[old])
        box.workers_running(old, 2)
        box.ask_for_workers("2")

        result = box.run(new)

        assert result.returncode == 1, result.stdout + result.stderr
        assert f"Rolled back to sha-{old}" in result.stdout
        assert box.workers() == [old, old]
        assert "worker  | a log line" in _failed_log(box, new)
        assert NOT_HEALTHY not in result.stdout

    def test_to_a_build_that_has_workers_which_then_fail(self, box: Box) -> None:
        old = box.with_a_worker_service(on=box.commits.old)
        new = box.with_a_worker_service()
        box.running(old, database="0001", healthy=[old])
        box.ask_for_workers("2")
        box.workers_fail(old)

        result = box.run(new)

        assert result.returncode == 1, result.stdout + result.stderr
        assert f"2 of the 2 {NOT_HEALTHY}" in result.stdout

    def test_a_rollback_to_a_build_from_before_workers_runs_none(self, box: Box) -> None:
        """The stack file is still the new one, which would start them on an image that has no
        such command."""
        old, new = box.commits.old, box.with_a_worker_service()
        box.running(old, database="0001", healthy=[old])
        box.ask_for_workers("2")

        result = box.run(new)

        assert result.returncode == 1, result.stdout + result.stderr
        assert box.up() == old
        assert box.workers() == []
        assert f"{old} has no worker processes" in result.stdout
        assert NOT_HEALTHY not in result.stdout

    def test_an_abort_to_a_build_from_before_workers_runs_none(self, box: Box) -> None:
        """Here the stack file is the old one again, and compose leaves alone what it does not
        name."""
        old, new = box.commits.old, box.with_a_worker_service()
        box.running(old, database="0001", healthy=[old, new])
        box.ask_for_workers("2")
        box.kill_at("before", "ps -q worker")
        assert box.run(new).returncode == 2
        assert box.workers() == [new, new]

        result = box.run("--abort", script=box.saved_copy())

        assert result.returncode == 1, result.stdout + result.stderr
        assert box.up() == old
        assert box.workers() == []

    def test_an_abort_to_a_build_that_has_workers_looks_at_them(self, box: Box) -> None:
        old = box.with_a_worker_service(on=box.commits.old)
        new = box.with_a_worker_service()
        box.running(old, database="0001", healthy=[old, new])
        box.ask_for_workers("2")
        box.kill_at("before", "ps -q worker")
        assert box.run(new).returncode == 2
        box.workers_fail(old)

        result = box.run("--abort", script=box.saved_copy())

        assert result.returncode == 1, result.stdout + result.stderr
        assert box.workers() == [old, old]
        assert f"2 of the 2 {NOT_HEALTHY}" in result.stdout

    def test_an_older_deploy_script_is_not_handed_the_run(self, box: Box) -> None:
        """A build from before workers brings a deploy.sh that would leave them running."""
        new = box.with_a_worker_service()
        old = box.a_script_that_knows_no_workers()
        box.running(new, database="0001", healthy=[old, new])
        box.workers_running(new, 2)
        box.ask_for_workers("2")

        result = box.run(old)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "Handing over" not in result.stdout
        assert box.up() == old
        assert box.workers() == []

    def test_one_docker_will_not_stop_is_said_and_the_build_comes_up(self, box: Box) -> None:
        new, old = box.with_a_worker_service(), box.commits.old
        box.running(new, database="0001", healthy=[old, new])
        box.workers_running(new, 1)
        box.workers_stay()

        result = box.run(old)

        assert result.returncode == 0, result.stdout + result.stderr
        assert box.up() == old
        assert "could not remove them all" in result.stdout


class TestTheFirstDeployThatKnowsThem:
    def test_it_takes_the_run_over_from_the_older_script(self, box: Box) -> None:
        """That one writes its record at version 1, and hands it to this one to read."""
        old = box.a_script_that_knows_no_workers()
        new = box.with_a_worker_service()
        box.running(old, database="0001", healthy=[old, new])
        box.ask_for_workers("1")

        result = box.run(new)

        assert result.returncode == 0, result.stdout + result.stderr
        assert f"Handing over to {new}'s deploy.sh" in result.stdout
        assert box.workers() == [new]


class TestANumberComposeWouldNotTake:
    @pytest.mark.parametrize("asked", ["two", "-1", "1.5", "100"])
    def test_it_is_refused_before_anything_changes(self, box: Box, asked: str) -> None:
        box.ask_for_workers(asked)

        result = box.run(box.commits.plain)

        assert result.returncode == 1, result.stdout + result.stderr
        assert f"SHANNON_WORKERS in .env is '{asked}'" in result.stderr
        assert box.calls() == []
        assert not box.stopped()

    @pytest.mark.parametrize("asked", ["'2'", '"2"', "2  # two is enough", " 2 "])
    def test_what_compose_reads_as_a_number_is_one(self, box: Box, asked: str) -> None:
        box.ask_for_workers(asked)

        result = box.run(box.commits.plain)

        assert "SHANNON_WORKERS" not in result.stderr

    def test_a_stopped_deploy_says_how_to_carry_on(self, box: Box) -> None:
        new = box.with_a_worker_service()
        box.running(box.commits.old, database="0001", healthy=[new])
        box.kill_at("before", "pull")
        box.run(new)
        box.ask_for_workers("two")

        result = box.run("--resume", script=box.saved_copy())

        assert result.returncode == 1, result.stdout + result.stderr
        assert f"{box.saved_copy()} --resume" in result.stderr
        assert box.stopped()
