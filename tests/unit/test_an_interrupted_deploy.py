"""A deploy stopped anywhere is finished or undone by one command (#325).

`scripts/deploy.sh` used to run on the ssh terminal, with no record of how far it had got. A
dropped session, Ctrl-C or a `kill` stopped it wherever it was: after the checkout, after `.env`
was pinned, between migrating and swapping, halfway through its own rollback. Running it again
could not be trusted either, since it read the build to go back to from `/health`, which by then
could be the new one.

Now it runs detached, keeps a record in `.deploy-run/`, and a stopped run is finished by
`.deploy-run/deploy.sh --resume` or undone by `--abort`. These stop it at every step on the fake
box in `tests/support/deploy_stack.py` and check that the next command ends where an
uninterrupted run would have: deployed, or put back exactly as it was. Skipped on Windows, where
bash means something different on every machine; CI runs them on Linux and macOS.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from tests.support.deploy_stack import (
    DEPLOY_SCRIPT_BEFORE_323,
    DEPLOY_SCRIPT_BEFORE_325,
    Box,
    build_box,
)

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="runs deploy.sh under bash, which Windows does not reliably have",
)

# What .deploy-previous-tag says before each run: an earlier deploy's, which --abort puts back.
EARLIER = "sha-" + "1" * 40


@pytest.fixture
def box(tmp_path: Path) -> Box:
    box = build_box(tmp_path)
    old = box.commits.old
    box.running(old, database="0001", healthy=[old, box.commits.plain, box.commits.migrating])
    (box.stack / ".deploy-previous-tag").write_text(f"{EARLIER}\n")
    return box


def _cleared(box: Box) -> bool:
    """Nothing of a stopped run is left, and every copy of the script can take the lock."""
    return not box.stopped() and box.lock_is_a_file()


def _deployed(box: Box, commit: str) -> bool:
    return (
        box.up() == commit
        and box.tag() == f"sha-{commit}"
        and box.head() == commit
        and _cleared(box)
    )


def _as_before(box: Box) -> bool:
    """The box as it was before the run: the old build up, and every file it had."""
    old = box.commits.old
    return (
        box.up() == old
        and box.tag() == f"sha-{old}"
        and box.head() == old
        and box.previous_tag() == EARLIER
        and _cleared(box)
    )


def _hinted(box: Box, output: str) -> bool:
    """The run said it stopped halfway, and gave both commands. Not the start's banner, which
    names the saved copy too."""
    return (
        "stopped before it finished, at:" in output
        and f"Finish it:  {box.saved_copy()} --resume" in output
        and f"Undo it:    {box.saved_copy()} --abort" in output
    )


def _stop(
    box: Box, new: str, when: str, call: str, *, nth: int = 1, how: str = "KILL"
) -> subprocess.CompletedProcess[str]:
    box.kill_at(when, call, nth=nth, how=how)
    result = box.run(new)
    assert box.killed_at(), result.stdout + result.stderr
    assert result.returncode == 2, result.stdout + result.stderr
    assert _hinted(box, result.stdout), result.stdout
    assert box.stopped()
    box.wait_for_the_run_to_end()
    return result


def _record(box: Box) -> list[str]:
    return (box.stack / ".deploy-run" / "state").read_text().splitlines()


def _rewrite(box: Box, key: str, value: str) -> None:
    state = box.stack / ".deploy-run" / "state"
    lines = [f"{key}={value}" if line.startswith(f"{key}=") else line for line in _record(box)]
    state.write_text("\n".join(lines) + "\n")


# Every step a deploy takes that changes something, and a call to stop it at. No call lies
# between recording `pin` and recording `migrate`, so a stop at `pin` is made by editing the record
# (test_a_stop_at_the_pin).
STEPS = [
    pytest.param("before", "pull app migrate", 1, id="after-the-checkout"),
    pytest.param("before", "webhook_events", 1, id="waiting-for-deliveries"),
    pytest.param("before", "run --rm migrate", 1, id="migrating"),
    pytest.param("after", "run --rm migrate", 1, id="migrated"),
    pytest.param("after", "up -d", 1, id="swapped"),
    pytest.param("before", "force-recreate caddy", 1, id="before-caddy"),
    pytest.param("after", "/health", 2, id="verifying"),
    pytest.param("before", "oauth/github/callback", 1, id="checking-the-proxy"),
]


class TestStoppedAtEachStep:
    @pytest.mark.parametrize(("when", "call", "nth"), STEPS)
    def test_resume_finishes_it(self, box: Box, when: str, call: str, nth: int) -> None:
        new = box.commits.plain
        _stop(box, new, when, call, nth=nth)

        result = box.run("--resume")

        assert result.returncode == 0, result.stdout + result.stderr
        assert f"Deployed {new}" in result.stdout
        assert _deployed(box, new)
        assert box.previous_tag() == f"sha-{box.commits.old}"

    @pytest.mark.parametrize(("when", "call", "nth"), STEPS)
    def test_abort_puts_it_back(self, box: Box, when: str, call: str, nth: int) -> None:
        _stop(box, box.commits.plain, when, call, nth=nth)

        result = box.run("--abort")

        assert result.returncode == 1, result.stdout + result.stderr
        assert _as_before(box)

    @pytest.mark.parametrize("command", ["--resume", "--abort"])
    def test_a_stop_at_the_pin(self, box: Box, command: str) -> None:
        """Pinned, not yet migrating: --resume pins again and goes on, --abort unpins."""
        new = box.commits.plain
        _stop(box, new, "before", "run --rm migrate")
        _rewrite(box, "step", "pin")

        result = box.run(command)

        if command == "--resume":
            assert result.returncode == 0, result.stdout + result.stderr
            assert _deployed(box, new)
            assert box.previous_tag() == f"sha-{box.commits.old}"
        else:
            assert result.returncode == 1, result.stdout + result.stderr
            assert _as_before(box)

    @pytest.mark.parametrize(
        ("when", "call"),
        [("before", "pull app migrate"), ("before", "run --rm migrate"), ("after", "up -d")],
    )
    def test_a_kill_of_the_deploy_alone_is_finished_too(
        self, box: Box, when: str, call: str
    ) -> None:
        """`kill <pid>`: the command it was waiting on runs to its end, and then it stops, and
        says so once."""
        new = box.commits.plain
        stopped = _stop(box, new, when, call, how="TERM")
        assert stopped.stdout.count("stopped before it finished, at:") == 1, stopped.stdout

        result = box.run("--resume")

        assert result.returncode == 0, result.stdout + result.stderr
        assert _deployed(box, new)


class TestAcrossAMigration:
    def test_abort_refuses_once_the_old_build_cannot_start(self, box: Box) -> None:
        """The database is past the old commit: going back would leave no bot at all."""
        old, new = box.commits.old, box.commits.migrating
        _stop(box, new, "after", "run --rm migrate")

        refused = box.run("--abort")

        assert refused.returncode == 2, refused.stdout + refused.stderr
        assert f"the database is at revision 0002, which {old} does not have" in refused.stdout
        assert box.stopped()
        assert box.up() == old

        result = box.run("--resume")

        assert result.returncode == 0, result.stdout + result.stderr
        assert _deployed(box, new)

    def test_a_resume_stopped_as_it_migrates_again_still_refuses(self, box: Box) -> None:
        """A resume stopped as it migrates again is still past the migration for --abort."""
        new = box.commits.migrating
        _stop(box, new, "after", "run --rm migrate")
        box.kill_at("before", "run --rm migrate")
        again = box.run("--resume")
        assert again.returncode == 2, again.stdout + again.stderr
        assert box.killed_at().startswith("before "), box.killed_at()
        assert "at: migrate." in again.stdout
        box.wait_for_the_run_to_end()

        result = box.run("--abort")

        assert result.returncode == 2, result.stdout + result.stderr
        assert "NOT GOING BACK" in result.stdout

    def test_the_step_never_goes_back(self, box: Box) -> None:
        """A resume from verify starts the build again, and is still at verify."""
        _stop(box, box.commits.plain, "after", "/health", nth=2)
        box.kill_at("before", "up -d")

        stopped = box.run("--resume")

        assert stopped.returncode == 2, stopped.stdout + stopped.stderr
        assert "at: verify." in stopped.stdout
        box.wait_for_the_run_to_end()
        assert "step=verify" in _record(box)

    def test_a_resume_after_a_failed_migrate_was_half_put_back(self, box: Box) -> None:
        """Stopped while a failed migrate was putting the clone and tags back: --resume checks
        the target out and pins it again before it migrates."""
        old, new = box.commits.old, box.commits.plain
        _stop(box, new, "before", "run --rm migrate")
        box.checkout(old)
        box.pin(f"sha-{old}")
        (box.stack / ".deploy-previous-tag").write_text(f"{EARLIER}\n")

        result = box.run("--resume")

        assert result.returncode == 0, result.stdout + result.stderr
        assert _deployed(box, new)
        assert box.previous_tag() == f"sha-{old}"

    def test_abort_reads_the_database_with_the_stack_file_moved_away(self, box: Box) -> None:
        """compose.prod.yaml moved out of the clone, as a stopped run asks of an edit to it: the
        database is still read, not taken to be past the old commit."""
        _stop(box, box.commits.migrating, "before", "run --rm migrate")
        (box.stack / "compose.prod.yaml").rename(box.stack.parent / "compose.prod.yaml.mine")

        result = box.run("--abort")

        assert result.returncode == 1, result.stdout + result.stderr
        assert _as_before(box)

    def test_a_resume_waits_for_the_queue_again_before_the_swap(self, box: Box) -> None:
        """The queue seen quiet before the stop may be busy again by the time of --resume."""
        new = box.commits.plain
        _stop(box, new, "after", "run --rm migrate")
        box.leased(3)

        refused = box.run("--resume")

        assert refused.returncode == 2, refused.stdout + refused.stderr
        assert "3 deliveries are still leased" in refused.stdout
        assert box.up() == box.commits.old
        assert box.stopped()

        box.leased(0)
        result = box.run("--resume")

        assert result.returncode == 0, result.stdout + result.stderr
        assert _deployed(box, new)

    def test_abort_after_a_plain_migrate_puts_it_back(self, box: Box) -> None:
        _stop(box, box.commits.plain, "after", "run --rm migrate")

        result = box.run("--abort")

        assert result.returncode == 1, result.stdout + result.stderr
        assert _as_before(box)


class TestStoppedWhileGoingBack:
    @pytest.fixture
    def failing(self, box: Box) -> Box:
        """A target that never answers healthy, so the deploy rolls itself back."""
        old = box.commits.old
        (box.state / "healthy").write_text(old)
        return box

    def test_resume_finishes_the_rollback(self, failing: Box) -> None:
        old, new = failing.commits.old, failing.commits.plain
        _stop(failing, new, "before", f"up -d  [SHANNON_IMAGE_TAG=sha-{old}]")

        result = failing.run("--resume")

        assert result.returncode == 1, result.stdout + result.stderr
        assert f"Rolled back to sha-{old} and it is answering healthy." in result.stdout
        assert "NOT ROLLING BACK" not in result.stdout
        assert "FAILED to verify" not in result.stdout
        assert failing.up() == old
        assert failing.tag() == f"sha-{old}"
        assert _cleared(failing)

    def test_abort_puts_it_back(self, failing: Box) -> None:
        old, new = failing.commits.old, failing.commits.plain
        _stop(failing, new, "before", f"up -d  [SHANNON_IMAGE_TAG=sha-{old}]")

        result = failing.run("--abort")

        assert result.returncode == 1, result.stdout + result.stderr
        assert _as_before(failing)

    def test_an_abort_stopped_halfway_is_finished_by_another(self, box: Box) -> None:
        old = box.commits.old
        _stop(box, box.commits.plain, "after", "up -d")
        box.kill_at("before", f"up -d  [SHANNON_IMAGE_TAG=sha-{old}]")
        stopped = box.run("--abort")
        assert stopped.returncode == 2, stopped.stdout + stopped.stderr
        box.wait_for_the_run_to_end()

        result = box.run("--abort")

        assert result.returncode == 1, result.stdout + result.stderr
        assert _as_before(box)

    def test_an_abort_from_before_the_swap_run_again_starts_nothing(self, box: Box) -> None:
        """An abort that was stopped before the swap is still one from before it: nothing to
        start, nothing to verify, .env back on the tag it had."""
        _stop(box, box.commits.plain, "before", "run --rm migrate")
        _rewrite(box, "back", "abort")
        calls = len(box.calls())

        result = box.run("--abort")

        assert result.returncode == 1, result.stdout + result.stderr
        assert "Undone. It had not replaced anything that was running" in result.stdout
        assert not [call for call in box.calls()[calls:] if " up " in f" {call} "]
        assert _as_before(box)

    def test_a_resume_stopped_halfway_is_finished_by_another(self, box: Box) -> None:
        new = box.commits.plain
        _stop(box, new, "after", "up -d")
        box.kill_at("after", "/health")
        stopped = box.run("--resume")
        assert stopped.returncode == 2, stopped.stdout + stopped.stderr
        box.wait_for_the_run_to_end()

        result = box.run("--resume")

        assert result.returncode == 0, result.stdout + result.stderr
        assert _deployed(box, new)


class TestWithNothingRunningBefore:
    def test_abort_refuses_and_resume_finishes(self, box: Box) -> None:
        new = box.commits.plain
        box.stop_app()
        _stop(box, new, "after", "up -d")

        refused = box.run("--abort")

        assert refused.returncode == 2, refused.stdout + refused.stderr
        assert "nothing was running before this deploy" in refused.stdout
        assert box.stopped()

        result = box.run("--resume")

        assert result.returncode == 0, result.stdout + result.stderr
        assert _deployed(box, new)


class TestWhatTheBoxWasLeftWith:
    def test_a_half_done_checkout_is_finished(self, box: Box) -> None:
        """A checkout killed halfway: index.lock, and a file already at the new version."""
        old, new = box.commits.old, box.commits.plain
        _stop(box, new, "before", "pull app migrate")
        box.checkout(old)
        compose = box.stack / "compose.prod.yaml"
        compose.write_text("services: {}\n# changed\n")
        (box.stack / ".git" / "index.lock").touch()

        result = box.run("--resume")

        assert result.returncode == 0, result.stdout + result.stderr
        assert _deployed(box, new)
        assert not (box.stack / ".git" / "index.lock").exists()

    def test_a_half_done_checkout_is_undone(self, box: Box) -> None:
        old, new = box.commits.old, box.commits.plain
        _stop(box, new, "before", "pull app migrate")
        box.checkout(old)
        compose = box.stack / "compose.prod.yaml"
        compose.write_text("services: {}\n# changed\n")
        (box.stack / ".git" / "index.lock").touch()

        result = box.run("--abort")

        assert result.returncode == 1, result.stdout + result.stderr
        assert _as_before(box)
        assert compose.read_text() == "services: {}\n"

    @pytest.mark.parametrize("call", ["pull app migrate", "run --rm migrate"])
    def test_a_half_done_put_back_is_checked_out_again(self, box: Box, call: str) -> None:
        """A checkout back to the old commit stopped partway: a file already back, HEAD not yet,
        since git moves it last. A failed pull's put-back, or a failed migrate's."""
        new = box.commits.plain
        _stop(box, new, "before", call)
        compose = box.stack / "compose.prod.yaml"
        compose.write_text("services: {}\n")

        result = box.run("--resume")

        assert result.returncode == 0, result.stdout + result.stderr
        assert _deployed(box, new)
        assert compose.read_text() == "services: {}\n# changed\n"

    def test_a_rename_half_undone_is_put_back(self, box: Box) -> None:
        """A checkout stopped after git removed a renamed file's old path and before it moved
        HEAD: the old path is put back too, though a diff lists the rename by its new name."""
        old = box.commits.old
        first = "migrations/versions/0001_first.py"
        renamed = box.a_rename(first, "migrations/versions/0001_one.py")
        box.running(old, database="0001", healthy=[old, renamed])
        _stop(box, renamed, "before", "pull app migrate")
        box.checkout(old)
        (box.stack / first).unlink()

        result = box.run("--abort")

        assert result.returncode == 1, result.stdout + result.stderr
        assert (box.stack / first).exists()
        assert _as_before(box)

    def test_a_half_done_checkout_that_only_added_a_file_is_undone(self, box: Box) -> None:
        """A checkout stopped after it wrote a file only the target has, and before anything else:
        untracked, so a diff does not see it, and --abort removes it all the same."""
        _stop(box, box.commits.migrating, "before", "pull app migrate")
        box.checkout(box.commits.old)
        second = box.stack / "migrations" / "versions" / "0002_second.py"
        second.write_text('revision = "0002"\n')

        result = box.run("--abort")

        assert result.returncode == 1, result.stdout + result.stderr
        assert not second.exists()
        assert _as_before(box)

    def test_an_edit_made_while_it_was_stopped_is_not_overwritten(self, box: Box) -> None:
        """A file that is neither commit's is a person's: --abort stops rather than lose it, and
        goes back once it is moved away."""
        _stop(box, box.commits.plain, "before", "pull app migrate")
        compose = box.stack / "compose.prod.yaml"
        compose.write_text("services: {}\n# typed on the box\n")

        refused = box.run("--abort")

        assert refused.returncode == 2, refused.stdout + refused.stderr
        assert "compose.prod.yaml has changes neither" in refused.stdout
        assert compose.read_text() == "services: {}\n# typed on the box\n"
        assert box.stopped()

        compose.rename(box.stack.parent / "compose.prod.yaml.mine")
        result = box.run("--abort")

        assert result.returncode == 1, result.stdout + result.stderr
        assert _as_before(box)
        assert compose.read_text() == "services: {}\n"

    def test_a_record_left_by_a_finished_run_is_cleared(self, box: Box) -> None:
        new = box.commits.plain
        _stop(box, new, "before", "pull app migrate")
        state = box.stack / ".deploy-run" / "state"
        state.write_text(state.read_text() + "done=0\n")

        result = box.run(new)

        assert result.returncode == 0, result.stdout + result.stderr
        assert _deployed(box, new)

    def test_a_lock_left_pointing_at_nothing_is_repaired(self, box: Box) -> None:
        new = box.commits.plain
        _stop(box, new, "before", "pull app migrate")
        (box.stack / ".deploy-run" / "state").unlink()
        box.checkout(box.commits.old)

        result = box.run(new)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "removing what a deploy left in" in result.stdout
        assert _deployed(box, new)

    def test_a_lock_left_pointing_at_nothing_is_repaired_by_any_command(self, box: Box) -> None:
        """Even one that then has nothing to do, so older copies can take the lock again."""
        _stop(box, box.commits.plain, "before", "pull app migrate")
        (box.stack / ".deploy-run" / "state").unlink()

        result = box.run("--resume")

        assert result.returncode == 1, result.stdout + result.stderr
        assert "there is no stopped deploy" in result.stderr
        assert _cleared(box)

    def test_an_unreadable_record_is_refused(self, box: Box) -> None:
        _stop(box, box.commits.plain, "before", "run --rm migrate")
        state = box.stack / ".deploy-run" / "state"
        state.write_text(state.read_text().replace("version=1", "version=2"))
        calls = box.calls()

        result = box.run("--resume")

        assert result.returncode == 1, result.stdout + result.stderr
        assert "cannot be read" in result.stderr
        assert box.calls() == calls
        assert box.stopped()

    def test_a_record_the_box_has_moved_past_is_refused(self, box: Box) -> None:
        _stop(box, box.commits.plain, "before", "run --rm migrate")
        box.pin(f"sha-{box.commits.migrating}")
        calls = box.calls()

        result = box.run("--resume")

        assert result.returncode == 1, result.stdout + result.stderr
        assert "no longer matches the box" in result.stderr
        assert box.calls() == calls


class TestTheCopyThatCarriesItOut:
    def test_the_clones_copy_hands_resume_to_the_saved_one(self, box: Box) -> None:
        """The saved copy owns the run, whichever commit the clone's copy is from."""
        new = box.commits.plain
        _stop(box, new, "after", "up -d")
        saved = box.saved_copy()
        first, rest = saved.read_text().split("\n", 1)
        saved.write_text(f"{first}\necho 'the saved copy ran'\n{rest}")

        result = box.run("--resume")

        assert result.returncode == 0, result.stdout + result.stderr
        assert "the saved copy ran" in result.stdout
        assert _deployed(box, new)

    def test_a_failure_after_the_record_exists_is_not_a_clean_stop(self, box: Box) -> None:
        """Exit 1 says nothing was changed. A run that fails after its record exists says 2."""
        _stop(box, box.commits.plain, "before", "pull app migrate")
        state = box.stack / ".deploy-run" / "state"
        lines = [
            "clone_before=" + "0" * 40 if line.startswith("clone_before=") else line
            for line in state.read_text().splitlines()
        ]
        state.write_text("\n".join(lines) + "\n")

        result = box.run("--abort")

        assert result.returncode == 2, result.stdout + result.stderr
        assert "could not check the clone back out" in result.stdout
        assert _hinted(box, result.stdout), result.stdout
        assert box.stopped()


class TestRefusals:
    def test_a_new_deploy_waits_for_the_stopped_one(self, box: Box) -> None:
        _stop(box, box.commits.plain, "before", "run --rm migrate")
        calls = box.calls()

        result = box.run(box.commits.migrating)

        assert result.returncode == 1, result.stdout + result.stderr
        assert "a deploy was stopped before it finished" in result.stderr
        assert f"{box.saved_copy()} --resume" in result.stderr
        assert f"{box.saved_copy()} --abort" in result.stderr
        assert box.calls() == calls

    def test_there_is_nothing_to_resume(self, box: Box) -> None:
        result = box.run("--resume")

        assert result.returncode == 1, result.stdout + result.stderr
        assert "there is no stopped deploy" in result.stderr
        assert box.calls() == []

    def test_resume_takes_nothing_else(self, box: Box) -> None:
        result = box.run("--resume", box.commits.plain)

        assert result.returncode == 1, result.stdout + result.stderr
        assert "takes no other option" in result.stderr

    def test_a_wrong_option_is_said_on_the_terminal_and_logs_nothing(self, box: Box) -> None:
        result = box.run("--bogus")

        assert result.returncode == 1, result.stdout + result.stderr
        assert "unknown option: --bogus" in result.stderr
        assert not (box.state / "logs").exists()

    def test_a_failed_migrate_puts_everything_back(self, box: Box) -> None:
        """Its verdict, so nothing is left for --resume to run into again."""
        migrating, plain = box.commits.migrating, box.commits.plain
        box.running(migrating, database="0002", healthy=[migrating, plain])
        (box.stack / ".deploy-previous-tag").write_text(f"{EARLIER}\n")
        box.stop_app()
        box.unreadable_database()

        result = box.run(plain)

        assert result.returncode == 1, result.stdout + result.stderr
        assert "alembic upgrade head failed" in result.stderr + result.stdout
        assert _cleared(box)
        assert box.head() == migrating
        assert box.tag() == f"sha-{migrating}"
        assert box.previous_tag() == EARLIER


class TestWhatTheCheckoutWouldTreadOn:
    """Refused before anything changes, as git would refuse the checkout itself."""

    def test_an_edit_at_a_renamed_files_old_path(self, box: Box) -> None:
        first = box.stack / "migrations" / "versions" / "0001_first.py"
        renamed = box.a_rename(
            "migrations/versions/0001_first.py", "migrations/versions/0001_one.py"
        )
        first.write_text('revision = "0001"\n# typed on the box\n')

        result = box.run(renamed)

        assert result.returncode == 1, result.stdout + result.stderr
        assert "local changes to files this deploy rewrites" in result.stdout
        assert first.read_text() == 'revision = "0001"\n# typed on the box\n'
        assert box.head() == box.commits.old
        assert _cleared(box)

    def test_an_untracked_file_where_the_target_adds_one(self, box: Box) -> None:
        second = box.stack / "migrations" / "versions" / "0002_second.py"
        second.write_text("# put here by hand\n")

        result = box.run(box.commits.migrating)

        assert result.returncode == 1, result.stdout + result.stderr
        assert "      migrations/versions/0002_second.py" in result.stdout
        assert second.read_text() == "# put here by hand\n"
        assert box.head() == box.commits.old
        assert _cleared(box)


class TestOlderCopies:
    def test_an_older_targets_copy_cannot_act_around_a_stopped_run(self, box: Box) -> None:
        """It knows nothing of the record, and stops at its lock before changing anything."""
        target = box.an_older_script(DEPLOY_SCRIPT_BEFORE_325, on=box.commits.plain)
        (box.state / "healthy").write_text(f"{box.commits.old}\n{target}")
        _stop(box, target, "before", "run --rm migrate")
        assert box.head() == target
        calls = box.calls()

        refused = box.run("--rollback")

        assert refused.returncode == 1, refused.stdout + refused.stderr
        assert "Is a directory" in refused.stderr
        assert box.calls() == calls
        assert box.tag() == f"sha-{target}"

        unknown = box.run("--resume")

        assert unknown.returncode == 1, unknown.stdout + unknown.stderr
        assert "unknown option: --resume" in unknown.stderr

        result = box.run("--resume", script=box.saved_copy())

        assert result.returncode == 0, result.stdout + result.stderr
        assert _deployed(box, target)

    @pytest.mark.parametrize(
        "starter",
        [
            pytest.param(DEPLOY_SCRIPT_BEFORE_323, id="before-323"),
            pytest.param(DEPLOY_SCRIPT_BEFORE_325, id="before-325"),
        ],
    )
    def test_a_run_an_older_copy_started_can_be_resumed(self, box: Box, starter: Path) -> None:
        older, new = box.an_older_script(starter), box.commits.plain
        box.running(older, database="0001", healthy=[older, new])
        box.kill_at("after", "run --rm migrate")

        stopped = box.run(new)

        assert stopped.returncode == 2, stopped.stdout + stopped.stderr
        assert "an older copy of deploy.sh started this deploy" in box.log()
        box.wait_for_the_run_to_end()

        result = box.run("--resume")

        assert result.returncode == 0, result.stdout + result.stderr
        assert _deployed(box, new)

    def test_a_run_an_older_copy_started_can_be_undone(self, box: Box) -> None:
        older, new = box.an_older_script(DEPLOY_SCRIPT_BEFORE_325), box.commits.plain
        box.running(older, database="0001", healthy=[older, new])
        box.kill_at("after", "up -d")
        stopped = box.run(new)
        assert stopped.returncode == 2, stopped.stdout + stopped.stderr
        assert "at: swap." in stopped.stdout
        box.wait_for_the_run_to_end()

        result = box.run("--abort")

        assert result.returncode == 1, result.stdout + result.stderr
        assert "Went back to" in result.stdout
        assert box.up() == older
        assert box.head() == older
        assert _cleared(box)

    def test_a_run_an_older_copy_started_stopped_before_its_record_says_the_clone_moved(
        self, box: Box
    ) -> None:
        older, new = box.an_older_script(DEPLOY_SCRIPT_BEFORE_325), box.commits.plain
        box.running(older, database="0001", healthy=[older, new])
        box.kill_at("before", "manifest inspect", how="TERM")

        stopped = box.run(new)

        assert stopped.returncode == 2, stopped.stdout + stopped.stderr
        assert "had already checked the clone out at" in stopped.stdout
        assert f"checkout --detach {older}" in stopped.stdout
        assert not box.stopped()

    def test_a_run_an_older_copy_started_and_refused_before_its_record_says_the_clone_moved(
        self, box: Box
    ) -> None:
        """The older copy found the image; ghcr.io failing the second time stops the run before
        its record, with the clone already moved, so the refusal says what to put back."""
        older, new = box.an_older_script(DEPLOY_SCRIPT_BEFORE_325), box.commits.plain
        box.running(older, database="0001", healthy=[older, new])
        box.registry_answers(1)

        result = box.run(new)

        assert result.returncode == 1, result.stdout + result.stderr
        assert "no image" in result.stdout
        assert "Nothing has been changed" not in result.stdout
        assert f"has already moved the clone\n    to {new}" in result.stdout
        assert f"checkout --detach {older}" in result.stdout
        assert box.up() == older
        assert not box.stopped()

    def test_a_run_an_older_copy_started_starts_where_the_clone_was(self, box: Box) -> None:
        """Not at the commit .env names: after a rolled-back deploy the clone stays where that
        deploy left it, and the older copy's check of a person's edits covered only its own
        move. Such an edit, which no move touches, is left alone."""
        older, new = (
            box.an_older_script(DEPLOY_SCRIPT_BEFORE_325, on=box.commits.plain),
            box.commits.plain,
        )
        box.checkout(older)
        compose = box.stack / "compose.prod.yaml"
        compose.write_text("services: {}\n# changed\n# typed on the box\n")

        result = box.run(new)

        assert result.returncode == 0, result.stdout + result.stderr
        assert box.up() == new
        assert compose.read_text() == "services: {}\n# changed\n# typed on the box\n"
        assert _cleared(box)


class TestHandingOver:
    def test_a_target_with_a_newer_copy_is_deployed_by_it(self, box: Box) -> None:
        target = box.a_newer_script()
        (box.state / "healthy").write_text(f"{box.commits.old}\n{target}")

        result = box.run(target)

        assert result.returncode == 0, result.stdout + result.stderr
        assert f"Handing over to {target}'s deploy.sh" in result.stdout
        assert result.stdout.count("Handing over") == 1
        assert _deployed(box, target)

    def test_a_run_handed_over_is_resumed_by_the_newer_copy(self, box: Box) -> None:
        target = box.a_newer_script()
        (box.state / "healthy").write_text(f"{box.commits.old}\n{target}")
        _stop(box, target, "before", "pull app migrate")
        assert box.saved_copy().read_bytes().endswith(b"# a newer copy\n")

        result = box.run("--resume")

        assert result.returncode == 0, result.stdout + result.stderr
        assert "Handing over" not in result.stdout
        assert _deployed(box, target)

    def test_a_target_with_the_same_copy_is_not_handed_over(self, box: Box) -> None:
        result = box.run(box.commits.plain)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "Handing over" not in result.stdout


class TestDetached:
    def test_its_log_says_how_to_stop_it(self, box: Box) -> None:
        result = box.run(box.commits.plain)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "the deploy runs as pid " in box.log()

    def test_a_dropped_session_does_not_stop_it(self, box: Box) -> None:
        new = box.commits.plain
        box.hold_at("run --rm migrate")
        following = box.start(new)
        box.wait_until_held()

        assert following.stdout is not None
        assert following.stderr is not None
        following.stdout.close()
        following.stderr.close()
        box.let_go()
        following.wait(timeout=60)
        box.wait_for_the_run_to_end()

        assert _deployed(box, new)
        assert f"Deployed {new}" in box.log()

    # By name: Windows, which collects this file and skips it, has no SIGHUP.
    @pytest.mark.parametrize(("sent", "code"), [("SIGHUP", 129), ("SIGINT", 130), ("SIGTERM", 143)])
    def test_stopping_the_watching_leaves_it_running(self, box: Box, sent: str, code: int) -> None:
        new = box.commits.plain
        box.hold_at("run --rm migrate")
        following = box.start(new)
        box.wait_until_held()

        if sys.platform != "win32":
            os.killpg(following.pid, getattr(signal, sent))
        _, said = following.communicate(timeout=30)

        assert following.returncode == code
        assert "The deploy carries on" in said
        box.let_go()
        box.wait_for_the_run_to_end()
        assert _deployed(box, new)


@pytest.mark.skipif(
    not sys.platform.startswith("linux") or shutil.which("flock") is None,
    reason="needs util-linux flock",
)
def test_a_command_a_stopped_run_left_going_keeps_the_lock(box: Box) -> None:
    """`kill -9 <pid>` stops bash at once, not the compose it waits on, which still holds the
    lock."""
    (box.bin / "flock").unlink()
    new = box.commits.plain
    box.hold_at("run --rm migrate")
    box.kill_at("before", "run --rm migrate", how="KILL9")
    stopped = box.run(new)
    assert stopped.returncode == 2, stopped.stdout + stopped.stderr

    busy = box.run("--resume")

    assert busy.returncode == 1, busy.stdout + busy.stderr
    assert "a command it started is still finishing" in busy.stderr
    box.let_go()
    box.wait_for_the_run_to_end()

    result = box.run("--resume")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _deployed(box, new)


@pytest.mark.skipif(
    not sys.platform.startswith("linux") or shutil.which("flock") is None,
    reason="needs util-linux flock",
)
def test_kill_stops_it_once_the_command_it_waits_on_has_ended(box: Box) -> None:
    """`kill <pid>`: the deploy keeps the lock until that command ends, then stops, exit 2."""
    (box.bin / "flock").unlink()
    new = box.commits.plain
    box.hold_at("run --rm migrate")
    box.kill_at("before", "run --rm migrate", how="TERM")
    running = box.start(new)
    box.wait_until_held()

    busy = box.run("--resume")

    assert busy.returncode == 1, busy.stdout + busy.stderr
    assert "another deploy is already running" in busy.stderr
    box.let_go()
    stdout, stderr = running.communicate(timeout=120)
    assert running.returncode == 2, stdout + stderr
    assert stdout.count("stopped before it finished, at: migrate") == 1, stdout
    box.wait_for_the_run_to_end()

    result = box.run("--resume")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _deployed(box, new)


def test_a_deploy_that_finishes_leaves_nothing_behind(box: Box) -> None:
    new = box.commits.plain

    result = box.run(new)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _deployed(box, new)
    assert f"Deployed {new}" in box.log()
    assert (
        subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=box.stack,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        == ""
    )
