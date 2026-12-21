"""`scripts/deploy.sh` never goes back to a build that cannot start on the database (#322).

Every image runs `alembic upgrade head` before app starts. Against a database at a revision the
image has no file for, that stops with "Can't locate revision", and compose leaves app created but
never started. So rolling back across a migration did not put the old build back: it left no
build running at all. The script now asks first.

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
