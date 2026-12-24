"""`scripts/deploy.sh` never goes back to a build that cannot start on the database (#322).

Every image runs `alembic upgrade head` before app starts. Against a database at a revision the
image has no file for, that stops with "Can't locate revision", and compose leaves app created but
never started. So rolling back across a migration did not put the old build back: it left no
build running at all. The script now asks first, whether its own rollback is the one going back or
a person ran `--rollback` or named an older commit.

These run the real script against `tests/support/deploy_stack.py`, a fake box whose `docker` and
`curl` model the database's revision and what migrate does with it. Skipped on Windows, where
bash means something different on every machine; CI runs them on Linux and macOS.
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


@pytest.fixture
def box(tmp_path: Path) -> Box:
    return build_box(tmp_path)


class TestADeployThatFailsItsCheck:
    def test_one_that_applied_a_migration_is_left_running(self, box: Box) -> None:
        """Rolling back would have stranded the bot, so the build that failed stays up."""
        old, new = box.commits.old, box.commits.migrating
        box.running(old, database="0001", healthy=[old])

        result = box.run(new)

        assert result.returncode == 2, result.stdout + result.stderr
        assert "NOT ROLLING BACK" in result.stdout
        assert "revision 0002" in result.stdout
        assert box.database() == "0002"
        assert box.up() == new
        assert box.tag() == f"sha-{new}"
        assert box.head() == new
        assert not [call for call in box.calls() if f"sha-{old}" in call]

    def test_one_that_applied_no_migration_is_rolled_back(self, box: Box) -> None:
        old, new = box.commits.old, box.commits.plain
        box.running(old, database="0001", healthy=[old])

        result = box.run(new)

        assert result.returncode == 1, result.stdout + result.stderr
        assert f"Rolled back to sha-{old}" in result.stdout
        assert f"revision 0001, which {old} has" in result.stdout
        assert box.up() == old
        assert box.tag() == f"sha-{old}"

    def test_one_whose_old_build_is_not_in_the_clone_is_left_running(self, box: Box) -> None:
        """Whether a commit the clone lacks can start cannot be checked, so it is not tried."""
        old, new = box.commits.old, box.commits.plain
        box.running(old, database="0001", healthy=[old])
        stranger = "f" * 40
        (box.state / "running").write_text(stranger)

        result = box.run(new)

        assert result.returncode == 2, result.stdout + result.stderr
        assert f"NOT ROLLING BACK: {stranger} is not in the clone" in result.stdout
        assert box.up() == new
        assert box.tag() == f"sha-{new}"


def test_a_deploy_that_passes_its_check_is_done(box: Box) -> None:
    """The stand-ins model a good deploy too, so the failures above are the script's doing."""
    old, new = box.commits.old, box.commits.migrating
    box.running(old, database="0001", healthy=[old, new])

    result = box.run(new)

    assert result.returncode == 0, result.stdout + result.stderr
    assert f"Deployed {new}" in result.stdout
    assert box.up() == new
    assert box.database() == "0002"


class TestGoingBackByHandAcrossAMigration:
    """The database is at 0002, which only the newer build has."""

    @pytest.fixture
    def newer(self, box: Box) -> Box:
        old, new = box.commits.old, box.commits.migrating
        box.running(new, database="0002", healthy=[old, new])
        (box.stack / ".deploy-previous-tag").write_text(f"sha-{old}\n")
        return box

    @pytest.mark.parametrize("how", ["name", "rollback"])
    def test_changes_nothing(self, newer: Box, how: str) -> None:
        old, new = newer.commits.old, newer.commits.migrating
        args = [old] if how == "name" else ["--rollback"]

        result = newer.run(*args)

        assert result.returncode == 1, result.stdout + result.stderr
        assert f"the database is at revision 0002, which {old} does not have" in result.stdout
        assert "Nothing has been changed." in result.stdout
        assert newer.head() == new
        assert newer.tag() == f"sha-{new}"
        assert newer.up() == new
        assert (newer.stack / ".deploy-previous-tag").read_text() == f"sha-{old}\n"
        # Only the one question: what revision the database is at.
        assert [call.split()[3] for call in newer.calls()] == ["exec"]

    def test_changes_nothing_while_the_database_cannot_be_read(self, newer: Box) -> None:
        """The running build stands in for the database: it runs on it, so it is at least there."""
        old, new = newer.commits.old, newer.commits.migrating
        newer.unreadable_database()

        result = newer.run(old)

        assert result.returncode == 1, result.stdout + result.stderr
        assert (
            f"the database cannot be read, and the running build is at revision 0002, which {old}"
            " does not have" in result.stdout
        )
        assert newer.head() == new
        assert newer.tag() == f"sha-{new}"

    @pytest.mark.parametrize(
        ("pinned", "answering"),
        [(True, False), (False, True), (False, False)],
        ids=["from-env", "from-health", "from-reflog"],
    )
    def test_says_what_to_put_back_when_an_older_copy_already_moved_the_clone(
        self, newer: Box, pinned: bool, answering: bool
    ) -> None:
        """A run started while the clone is on a commit from before the check.

        That copy checks out the target without asking and hands over, so the check runs in the
        target's copy with the clone already moved. It must not claim nothing has changed, and it
        names the commit to go back to from `.env`, else `/health`, else where the clone was.
        """
        old, new = newer.commits.old, newer.commits.migrating
        if not pinned:
            newer.unpin()
        if not answering:
            newer.stop_app()
        if pinned or answering:
            # The clone was elsewhere, so the reflog names a third commit, and only the source
            # under test names the running one.
            newer.checkout(newer.commits.plain)
        newer.checkout(old)

        result = newer.run(old, env={"SHANNON_DEPLOY_REEXEC": "1"})

        assert result.returncode == 1, result.stdout + result.stderr
        assert f"the database is at revision 0002, which {old} does not have" in result.stdout
        assert "Nothing has been changed." not in result.stdout
        assert f"already\n    moved the clone to {old}" in result.stdout
        assert f"git -C {newer.stack} checkout --detach {new}\x1b" in result.stdout
        assert newer.tag() == (f"sha-{new}" if pinned else "")
        assert newer.up() == (new if answering else "")
        assert newer.database() == "0002"
