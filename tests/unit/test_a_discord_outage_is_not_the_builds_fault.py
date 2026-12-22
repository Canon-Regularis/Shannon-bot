"""`scripts/deploy.sh` and Discord being down (#323).

`/health` counts the gateway: `healthy` is `database and worker and bot`. So while Discord was
down, a new build failed the deploy's check, the rollback failed the same check, and the script
reported "ROLLBACK ALSO FAILED" over two builds with nothing wrong with either. Now:

- A deploy does not start while Discord's API does not answer the box, since no new process could
  log in, nor while the running build has no gateway, unless `--without-discord` is given.
- With it, a new build that then waits on Discord the same way, steadily, is kept (exit 3).
- If Discord was fine at the start and the new build never connects, it is taken to be at fault
  and rolled back, and a rollback whose old build also waits on Discord says so.

These run the real script against `tests/support/deploy_stack.py`, as #322's do. Skipped on
Windows, where bash means something different on every machine; CI runs them on Linux and macOS.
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
    """The old build is up; the plain commit, which adds no migration, works too."""
    box = build_box(tmp_path)
    box.running(box.commits.old, database="0001", healthy=[box.commits.old, box.commits.plain])
    return box


# What the copy that starts the run hands to the copy it re-runs after the checkout. A copy from
# before #323 hands over no answer about Discord.
_HANDED_OVER_UP = {"SHANNON_DEPLOY_REEXEC": "1", "SHANNON_DEPLOY_DISCORD_AT_START": "connected"}
_HANDED_OVER_BY_AN_OLDER_COPY = {"SHANNON_DEPLOY_REEXEC": "1"}


def _said(output: str) -> str:
    """`output` with its line wrapping undone, for phrases a message wraps."""
    return " ".join(output.split())


def _rolled_back_to(box: Box, commit: str) -> bool:
    return any(f"SHANNON_IMAGE_TAG=sha-{commit}" in call for call in box.calls())


class TestDiscordsApi:
    def test_not_answering_stops_every_deploy_before_it_changes_anything(self, box: Box) -> None:
        """No new process could log in, the rollback's included. No flag gets past it."""
        old, new = box.commits.old, box.commits.plain
        box.discord_api_down()

        result = box.run(new, "--without-discord")

        assert result.returncode == 1, result.stdout + result.stderr
        assert "Discord's API does not answer from this box" in _said(result.stderr)
        assert "Nothing has been changed." in _said(result.stderr)
        assert box.head() == old
        assert box.tag() == f"sha-{old}"
        assert box.calls() == []

    def test_is_not_asked_where_there_is_no_bot(self, box: Box) -> None:
        new = box.commits.plain
        box.without_a_bot()
        box.discord_api_down()

        result = box.run(new)

        assert result.returncode == 0, result.stdout + result.stderr
        assert box.up() == new

    def test_is_not_asked_again_after_the_checkout(self, box: Box) -> None:
        """The copy that started the run asked; refusing now would be with the clone moved."""
        new = box.commits.plain
        box.discord_api_down()
        box.checkout(new)

        result = box.run(new, env=_HANDED_OVER_UP)

        assert result.returncode == 0, result.stdout + result.stderr
        assert box.up() == new

    def test_is_asked_after_the_checkout_by_an_older_copy_that_did_not(self, box: Box) -> None:
        """A copy from before #323 re-runs this one without an answer: only the clone moved."""
        old, new = box.commits.old, box.commits.plain
        box.discord_api_down()
        box.checkout(new)

        result = box.run(new, env=_HANDED_OVER_BY_AN_OLDER_COPY)

        assert result.returncode == 1, result.stdout + result.stderr
        assert "Discord's API does not answer from this box" in _said(result.stderr)
        assert "The older copy of this script that started the run did not" in _said(result.stderr)
        assert f"checkout --detach {old}" in _said(result.stderr)
        assert box.tag() == f"sha-{old}"
        assert box.calls() == []


class TestWhileTheGatewayIsDown:
    """The running build reaches its database and runs its worker, but has no gateway."""

    @pytest.fixture
    def down(self, box: Box) -> Box:
        (box.stack / ".deploy-previous-tag").write_text(f"sha-{box.commits.plain}\n")
        box.discord_down()
        return box

    @pytest.mark.parametrize("how", ["name", "rollback"])
    def test_refuses_before_changing_anything(self, down: Box, how: str) -> None:
        old, new = down.commits.old, down.commits.plain
        args = [new] if how == "name" else ["--rollback"]

        result = down.run(*args)

        assert result.returncode == 1, result.stdout + result.stderr
        assert "but is not connected to Discord" in _said(result.stderr)
        assert "pass --without-discord" in _said(result.stderr)
        assert "Nothing has been changed." in _said(result.stderr)
        assert down.head() == old
        assert down.tag() == f"sha-{old}"
        assert (down.stack / ".deploy-previous-tag").read_text() == f"sha-{new}\n"
        assert down.calls() == []

    def test_without_discord_deploys_and_keeps_the_new_build(self, down: Box) -> None:
        """It waits on Discord as the old one did, so a rollback would change nothing."""
        old, new = down.commits.old, down.commits.plain

        result = down.run(new, "--without-discord")

        assert result.returncode == 3, result.stdout + result.stderr
        # Asked once, by the copy that started the run; the re-run copy takes its answer.
        assert result.stdout.count("Discord is not connected") == 1
        assert "--without-discord given, carrying on" in _said(result.stdout)
        assert f"{new} is running, but it is not connected to Discord yet" in _said(result.stdout)
        assert "Nothing was rolled back." in _said(result.stdout)
        assert "'./scripts/deploy.sh --rollback --without-discord'" in _said(result.stdout)
        assert down.up() == new
        assert down.tag() == f"sha-{new}"
        assert not _rolled_back_to(down, old)

    def test_an_older_copy_that_started_the_run_is_refused_after_the_checkout(
        self, down: Box
    ) -> None:
        """It could not have been given --without-discord: its parser rejects the option."""
        old, new = down.commits.old, down.commits.plain
        down.checkout(new)

        result = down.run(new, env=_HANDED_OVER_BY_AN_OLDER_COPY)

        assert result.returncode == 1, result.stdout + result.stderr
        assert f"run './scripts/deploy.sh {new} --without-discord' now" in _said(result.stderr)
        assert "The older copy of this script that started the run did not" in _said(result.stderr)
        assert f"checkout --detach {old}" in _said(result.stderr)
        assert down.tag() == f"sha-{old}"
        assert down.calls() == []

    def test_warns_of_a_target_whose_own_copy_counts_discord(self, down: Box) -> None:
        """Not refused: going back to an older commit is also the way out of a broken build."""
        old = down.commits.old
        target = down.an_older_script()
        # It works, so only Discord fails it.
        down.running(old, database="0001", healthy=[old, down.commits.plain, target])

        result = down.run(target, "--without-discord")

        assert "deploy.sh is from before Discord outages were told apart" in _said(result.stdout)
        assert "fail it, roll back to the build running now, and exit 2" in _said(result.stdout)
        # What the warning says that copy does: it fails the new build and rolls back.
        assert result.returncode == 2, result.stdout + result.stderr
        assert "ROLLBACK ALSO FAILED" in _said(result.stdout)
        assert _rolled_back_to(down, old)
        assert down.up() == old
        assert down.tag() == f"sha-{old}"

    def test_does_not_redeploy_the_build_already_waiting_on_discord(self, down: Box) -> None:
        """Redeploying it changes nothing, and would make --rollback point at it."""
        old = down.commits.old

        result = down.run(old, "--without-discord")

        assert result.returncode == 1, result.stdout + result.stderr
        assert f"{old} is already running, and only waiting on Discord" in _said(result.stderr)
        assert "Nothing has been changed." in _said(result.stderr)
        assert (down.stack / ".deploy-previous-tag").read_text() == f"sha-{down.commits.plain}\n"
        assert down.calls() == []

    def test_a_forced_redeploy_keeps_the_tag_rollback_goes_back_to(self, down: Box) -> None:
        old, previous = down.commits.old, down.commits.plain

        result = down.run(old, "--without-discord", "--force")

        assert result.returncode == 3, result.stdout + result.stderr
        assert (down.stack / ".deploy-previous-tag").read_text() == f"sha-{previous}\n"

    def test_does_not_warn_of_a_target_that_knows_discord_outages(self, down: Box) -> None:
        result = down.run(down.commits.plain, "--without-discord")

        assert result.returncode == 3, result.stdout + result.stderr
        assert "from before Discord outages were told apart" not in _said(result.stdout)

    def test_a_crash_looping_build_is_not_taken_for_one_waiting(self, down: Box) -> None:
        """Between its start and its stop it answers like a build waiting on Discord."""
        old, new = down.commits.old, down.commits.plain
        down.crash_looping(new)

        result = down.run(new, "--without-discord")

        assert result.returncode == 1, result.stdout + result.stderr
        assert _rolled_back_to(down, old)
        assert down.up() == old
        # The old build was not connected at the start either, so it may be the one at fault.
        assert "as it was not when this deploy started" in _said(result.stdout)
        assert "If Discord is up, sha-" in _said(result.stdout)
        assert "Discord or the network is down as well" not in _said(result.stdout)


class TestWhenNoBuildWasConnectedAtTheStart:
    def test_a_build_waiting_on_discord_is_kept_not_blamed(self, box: Box) -> None:
        """A rebuild during a gateway outage: nothing says the new build is at fault."""
        new = box.commits.plain
        box.stop_app()
        box.discord_down()

        result = box.run(new)

        assert result.returncode == 3, result.stdout + result.stderr
        assert "no build was seen connected when this deploy started" in _said(result.stdout)
        assert "No build answered before it, so there is none" in _said(result.stdout)
        assert "taken to be the build's fault" not in _said(result.stdout)
        assert "NOT ROLLING BACK" not in _said(result.stdout)
        assert box.up() == new

    def test_a_build_that_answered_can_still_be_gone_back_to(self, box: Box) -> None:
        """It named its commit, though more than Discord was wrong with it."""
        new = box.commits.plain
        box.discord_down()
        box.database_away_from_the_running_build()

        result = box.run(new)

        assert result.returncode == 3, result.stdout + result.stderr
        assert "no build was seen connected when this deploy started" in _said(result.stdout)
        assert "'./scripts/deploy.sh --rollback --without-discord'" in _said(result.stdout)
        assert box.up() == new

    def test_a_rollback_to_it_does_not_blame_discord(self, box: Box) -> None:
        """Seen with bot false at the start, it may be the build that cannot connect."""
        old, new = box.commits.old, box.commits.plain
        box.running(old, database="0001", healthy=[old])
        box.discord_down()
        box.database_away_from_the_running_build()

        result = box.run(new)

        assert result.returncode == 1, result.stdout + result.stderr
        assert _rolled_back_to(box, old)
        assert "as it was not when this deploy started" in _said(result.stdout)
        assert "Discord or the network is down as well" not in _said(result.stdout)


class TestWhenDiscordIsFineAtTheStart:
    def test_a_build_that_never_connects_is_rolled_back(self, box: Box) -> None:
        """Waiting on Discord is the build's fault when the old one was connected."""
        old, new = box.commits.old, box.commits.plain
        box.never_connects(new)

        result = box.run(new)

        assert result.returncode == 1, result.stdout + result.stderr
        assert "never connected to Discord, though the" in _said(result.stdout)
        assert f"Rolled back to sha-{old} and it is answering healthy." in _said(result.stdout)
        assert box.up() == old

    def test_discord_dropping_mid_deploy_rolls_back_and_says_so(self, box: Box) -> None:
        """Both builds then wait on Discord; the new one may not be at fault."""
        old, new = box.commits.old, box.commits.plain
        box.discord_drops_during_deploy()

        result = box.run(new)

        assert result.returncode == 1, result.stdout + result.stderr
        assert "network went down during this deploy" in _said(result.stdout)
        assert f"so {new} may not be at fault" in _said(result.stdout)
        assert "ROLLBACK ALSO FAILED" not in _said(result.stdout)
        assert box.up() == old
        assert box.tag() == f"sha-{old}"

    def test_the_starting_copys_answer_holds_after_the_checkout(self, box: Box) -> None:
        """Asked again, the running build could be caught between two gateway sessions."""
        old, new = box.commits.old, box.commits.plain
        box.never_connects(new)
        box.checkout(new)
        box.discord_down()  # what a second read during a gateway reconnect would see
        box.discord_comes_back_on_deploy()

        result = box.run(new, env=_HANDED_OVER_UP)

        assert result.returncode == 1, result.stdout + result.stderr
        assert "never connected to Discord, though the" in _said(result.stdout)
        assert box.up() == old

    def test_a_rollback_that_waits_on_discord_says_so(self, box: Box) -> None:
        """The new build is at fault for its own reasons; the old one then waits on Discord."""
        old, new = box.commits.old, box.commits.plain
        box.running(old, database="0001", healthy=[old])
        box.discord_drops_during_deploy()

        result = box.run(new)

        assert result.returncode == 1, result.stdout + result.stderr
        assert f"Rolled back to sha-{old}. It reaches its database" in _said(result.stdout)
        assert "Discord or the network is down as well" in _said(result.stdout)
        assert "ROLLBACK ALSO FAILED" not in _said(result.stdout)
        assert box.up() == old
