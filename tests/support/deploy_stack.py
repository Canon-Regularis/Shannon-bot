"""A fake box for running the real `scripts/deploy.sh` against.

The script needs root, Docker, a registry, Postgres and a public `/health`, and none of those can
be had in a unit test. What it decides from them can: every one is reached through a command on
`PATH`, so stand-ins for `docker`, `curl`, `jq`, `id`, `flock` and `sleep` give it a box whose
state the test sets and then reads back. Everything else is real: bash, git, the script itself,
and a clone of a small repository with an `origin` to fetch from.

The stand-ins model only what a deploy decides on:

- **The database's revision.** `psql` answers it, and the migrate step moves it.
- **Migrate.** Every image runs `alembic upgrade head` before app starts, so a build can start only
  if its commit carries the migration file the database is at. Otherwise its migrate step stops
  with "Can't locate revision", as alembic does, and compose leaves app created but not running.
- **Which build is up,** and whether it answers healthy. The test names the commits that do.

Every call to `docker` is written to a log, one line each, so a test can say what was never run.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

DEPLOY_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "deploy.sh"
# scripts/deploy.sh as #322 left it (b13c4ed), before #323 told a Discord outage apart from a
# failed build: what a box gets when it deploys a commit from before then.
DEPLOY_SCRIPT_BEFORE_323 = Path(__file__).resolve().with_name("deploy_before_323.sh")

# One stand-in for `docker`, covering the calls deploy.sh makes: manifest inspect, and compose
# exec (psql), pull, run migrate, up, logs.
_DOCKER = """
import json, os, subprocess, sys
from pathlib import Path

state = Path(os.environ["STUB_STATE"])
args = sys.argv[1:]
with (state / "calls.log").open("a") as log:
    tag = os.environ.get("SHANNON_IMAGE_TAG", "")
    log.write(" ".join(args) + (f"  [SHANNON_IMAGE_TAG={tag}]" if tag else "") + "\\n")


def read(name, default=""):
    path = state / name
    return path.read_text().strip() if path.exists() else default


def image_commit():
    tag = os.environ.get("SHANNON_IMAGE_TAG")
    if not tag:
        for line in Path(".env").read_text().splitlines():
            if line.startswith("SHANNON_IMAGE_TAG="):
                tag = line.split("=", 1)[1]
    return tag.removeprefix("sha-")


def revisions(commit):
    listing = subprocess.run(
        ["git", "ls-tree", "--name-only", commit, "migrations/versions/"],
        capture_output=True, text=True, check=True,
    ).stdout.split()
    return sorted(Path(name).name.split("_", 1)[0] for name in listing)


def migrate(commit):
    known = revisions(commit)
    current = read("db_rev")
    if current and current not in known:
        print(f"FAILED: Can't locate revision identified by '{current}'", file=sys.stderr)
        return False
    (state / "db_rev").write_text(known[-1])
    return True


if args[:2] == ["manifest", "inspect"]:
    sys.exit(0)
if args[0] != "compose":
    sys.exit(0)
rest = args[3:]  # after `compose -f compose.prod.yaml`
verb = rest[0]
if verb == "exec":
    # `compose exec` needs the service running; `run` and `up` start db as a dependency.
    if (state / "db_down").exists():
        print('service "db" is not running', file=sys.stderr)
        sys.exit(1)
    sql = rest[rest.index("-c") + 1]
    if "alembic_version" in sql:
        print(read("db_rev"))
    else:
        print("0")
    sys.exit(0)
if verb in ("run", "up") and "caddy" not in rest:
    (state / "db_down").unlink(missing_ok=True)
if verb == "run":
    sys.exit(0 if migrate(image_commit()) else 1)
if verb == "up":
    if "caddy" in rest:
        sys.exit(0)
    commit = image_commit()
    if (state / "discord_drops").exists():
        (state / "discord_drops").rename(state / "discord_down")
    (state / "database_away").unlink(missing_ok=True)
    if (state / "discord_returns").exists():
        (state / "discord_returns").unlink()
        (state / "discord_down").unlink(missing_ok=True)
    if migrate(commit):
        (state / "running").write_text(commit)
        sys.exit(0)
    (state / "running").write_text("")
    print("service migrate didn't complete successfully: exit 1", file=sys.stderr)
    sys.exit(1)
if verb == "logs":
    print("app  | a log line")
sys.exit(0)
"""

# `/health` from the state the `docker` stand-in keeps, and 400 for the proxy check.
_CURL = """
import json, os, sys
from pathlib import Path

state = Path(os.environ["STUB_STATE"])
args = sys.argv[1:]
url = args[-1]


def listed(name, commit):
    path = state / name
    return path.exists() and commit in path.read_text().split()


if "discord.com" in url:
    if (state / "discord_api_down").exists():
        print("000", end="")
        sys.exit(6)
    print("200", end="")
    sys.exit(0)
if "/health" not in url:
    print("400", end="")
    sys.exit(0)
running = (state / "running").read_text().strip() if (state / "running").exists() else ""
# A build that stops itself at login and restarts: up for one read, gone the next.
if running and listed("crash_looping", running):
    down = state / "down_next"
    up = not down.exists()
    if up:
        down.touch()
    else:
        down.unlink()
        running = ""
if not running:
    print("000", end="")
    sys.exit(7)
# A commit not marked healthy is a build at fault: its worker is down. Discord being down is
# separate, and takes the gateway from every build alike.
works = running in (state / "healthy").read_text().split()
# A build that never connects though Discord is up is at fault in its own gateway code.
bot = not (state / "discord_down").exists() and not listed("never_connects", running)
# A database that does not answer the build that is up, until a deploy brings a build up.
database = not (state / "database_away").exists()
healthy = database and works and bot
body = {"version": running, "healthy": healthy, "database": database, "worker": works, "bot": bot}
Path(args[args.index("-o") + 1]).write_text(json.dumps(body))
print("200" if healthy else "503", end="")
"""

# Just enough of jq for `.<key> // <default>`, which is every expression deploy.sh uses.
_JQ = """
import json, sys

expression = sys.argv[-1]
key, _, default = expression.partition("//")
value = json.load(sys.stdin).get(key.strip().lstrip("."))
if value is None:
    print(json.loads(default.strip()) if default.strip() != "false" else "false")
elif isinstance(value, bool):
    print("true" if value else "false")
else:
    print(value)
"""

_ID = """
import sys
print(0 if "-u" in sys.argv else "uid=0(root)")
"""

# `date +%s`, the only way deploy.sh reads the clock, from a counter that moves one second each
# time it is read. Together with the `sleep` that returns at once, every wait the script makes is
# a fixed number of steps.
_CLOCK = """
import os
from pathlib import Path

clock = Path(os.environ["STUB_STATE"]) / "clock"
now = int(clock.read_text()) + 1 if clock.exists() else 1_000_000
clock.write_text(str(now))
print(now)
"""

_NOTHING = """
import sys
sys.exit(0)
"""


def _git(where: Path, *args: str) -> str:
    """One git command in `where`, unsigned and with a fixed identity, whatever the user has set."""
    return subprocess.run(
        [
            "git",
            "-c",
            "user.name=deploy test",
            "-c",
            "user.email=deploy-test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=where,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@dataclass(frozen=True, slots=True)
class Commits:
    """The three commits of the fake repository."""

    old: str
    """A: the first migration, `0001`."""
    migrating: str
    """B: A plus a second migration, `0002`."""
    plain: str
    """C: A plus a change that is not a migration."""


@dataclass(frozen=True, slots=True)
class Box:
    """A deploy box: the clone at `stack`, the stand-ins' state at `state`."""

    stack: Path
    state: Path
    bin: Path
    commits: Commits

    def run(
        self, *args: str, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        """`scripts/deploy.sh` with these arguments, as root would run it on the box.

        `env` adds to the environment the script runs with.
        """
        environment = {
            key: value for key, value in os.environ.items() if not key.startswith("SHANNON_")
        }
        environment |= {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "STUB_STATE": str(self.state),
            "SHANNON_STACK_DIR": str(self.stack),
            # Seconds on the stand-in clock, which moves one each time it is read: a wait is a
            # fixed number of looks at /health, however slow the machine running this is.
            "SHANNON_VERIFY_TIMEOUT_SECONDS": "12",
            "SHANNON_ROLLBACK_TIMEOUT_SECONDS": "12",
            # The script copies itself to mktemp before it re-runs, and never removes the copy.
            "TMPDIR": str(self.state),
            "SHANNON_QUIET_WAIT_SECONDS": "1",
            **(env or {}),
        }
        return subprocess.run(
            ["bash", str(self.stack / "scripts" / "deploy.sh"), *args],
            cwd=self.stack,
            env=environment,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    def running(self, commit: str, *, database: str, healthy: list[str]) -> None:
        """Make `commit` the build that is up, on a database at revision `database`.

        `healthy` names the commits that answer healthy once they are up.
        """
        _git(self.stack, "checkout", "--quiet", "--detach", commit)
        self.pin(f"sha-{commit}")
        (self.state / "running").write_text(commit)
        (self.state / "db_rev").write_text(database)
        (self.state / "healthy").write_text("\n".join(healthy))

    def pin(self, tag: str) -> None:
        """Write `SHANNON_IMAGE_TAG` into `.env`, as deploy.sh does."""
        lines = [
            line
            for line in (self.stack / ".env").read_text().splitlines()
            if not line.startswith("SHANNON_IMAGE_TAG=")
        ]
        (self.stack / ".env").write_text("\n".join([*lines, f"SHANNON_IMAGE_TAG={tag}"]) + "\n")

    def discord_down(self) -> None:
        """Take Discord's gateway away: every build that is up reports `bot: false`."""
        (self.state / "discord_down").touch()

    def discord_api_down(self) -> None:
        """Discord's API stops answering this box, so no new process can log in."""
        (self.state / "discord_api_down").touch()

    def database_away_from_the_running_build(self) -> None:
        """The build that is up answers `database: false` until a deploy brings one up."""
        (self.state / "database_away").touch()

    def never_connects(self, commit: str) -> None:
        """`commit` reaches its database and runs its worker, but never connects to Discord."""
        (self.state / "never_connects").write_text(commit)

    def crash_looping(self, commit: str) -> None:
        """`commit` stops itself at login and restarts, answering only every other read."""
        (self.state / "crash_looping").write_text(commit)

    def discord_drops_during_deploy(self) -> None:
        """Discord goes down as the new build comes up, after the deploy has started."""
        (self.state / "discord_drops").touch()

    def discord_comes_back_on_deploy(self) -> None:
        """Discord's gateway, down so far, is back by the time the new build comes up."""
        (self.state / "discord_returns").touch()

    def an_older_script(self) -> str:
        """A commit in the clone only: A, with the deploy.sh from before #323."""
        tree = self.stack.parent / "older"
        _git(self.stack, "worktree", "add", "--quiet", "--detach", str(tree), self.commits.old)
        (tree / "scripts" / "deploy.sh").write_bytes(DEPLOY_SCRIPT_BEFORE_323.read_bytes())
        _git(tree, "commit", "--quiet", "-am", "an older deploy.sh")
        commit = _git(tree, "rev-parse", "HEAD")
        _git(self.stack, "worktree", "remove", "--force", str(tree))
        return commit

    def stop_app(self) -> None:
        """Stop app and nothing else: `/health` stops answering, db keeps running."""
        (self.state / "running").write_text("")

    def unpin(self) -> None:
        """Take `SHANNON_IMAGE_TAG` out of `.env`, as on a box deploy.sh has never run on."""
        lines = (self.stack / ".env").read_text().splitlines()
        kept = [line for line in lines if not line.startswith("SHANNON_IMAGE_TAG=")]
        (self.stack / ".env").write_text("\n".join(kept) + "\n")

    def without_a_bot(self) -> None:
        """Take `SHANNON_DISCORD_TOKEN` out of `.env`: a deployment that never logs in."""
        lines = (self.stack / ".env").read_text().splitlines()
        kept = [line for line in lines if not line.startswith("SHANNON_DISCORD_TOKEN=")]
        (self.stack / ".env").write_text("\n".join(kept) + "\n")

    def tag(self) -> str:
        """The `SHANNON_IMAGE_TAG` in `.env`."""
        for line in (self.stack / ".env").read_text().splitlines():
            if line.startswith("SHANNON_IMAGE_TAG="):
                return line.split("=", 1)[1]
        return ""

    def up(self) -> str:
        """The commit whose build is up, or "" when no app is running."""
        return (self.state / "running").read_text().strip()

    def unreadable_database(self) -> None:
        """Stop db: `psql` fails until something that starts db, migrate or `up`, runs."""
        (self.state / "db_down").touch()

    def checkout(self, commit: str) -> None:
        """Move the clone to `commit` and nothing else, as an older deploy.sh does unasked."""
        _git(self.stack, "checkout", "--quiet", "--detach", commit)

    def database(self) -> str:
        """The database's revision."""
        return (self.state / "db_rev").read_text().strip()

    def head(self) -> str:
        """The commit the clone is checked out at."""
        return _git(self.stack, "rev-parse", "HEAD")

    def calls(self) -> list[str]:
        """Every `docker` call so far, one line each."""
        log = self.state / "calls.log"
        return log.read_text().splitlines() if log.exists() else []


def _stand_in(bin_dir: Path, name: str, body: str) -> None:
    script = bin_dir / name
    script.write_text(f"#!{sys.executable}\n{body}")
    script.chmod(0o755)


def build_box(root: Path) -> Box:
    """A box in `root`: `origin.git`, its clone `shannon` at commit A, and the stand-ins."""
    origin = root / "origin.git"
    work = root / "work"
    stack = root / "shannon"
    state = root / "state"
    bin_dir = root / "bin"
    for directory in (work, state, bin_dir):
        directory.mkdir()
    subprocess.run(["git", "init", "--quiet", "--bare", str(origin)], check=True)

    _git(work, "init", "--quiet", "--initial-branch=main")
    (work / "scripts").mkdir()
    (work / "scripts" / "deploy.sh").write_bytes(DEPLOY_SCRIPT.read_bytes())
    (work / "scripts" / "deploy.sh").chmod(0o755)
    (work / "compose.prod.yaml").write_text("services: {}\n")
    (work / ".gitignore").write_text(".env\n.deploy*\n")
    (work / "migrations" / "versions").mkdir(parents=True)
    (work / "migrations" / "versions" / "0001_first.py").write_text('revision = "0001"\n')
    _git(work, "add", "-A")
    _git(work, "commit", "--quiet", "-m", "A")
    old = _git(work, "rev-parse", "HEAD")

    (work / "migrations" / "versions" / "0002_second.py").write_text('revision = "0002"\n')
    _git(work, "add", "-A")
    _git(work, "commit", "--quiet", "-m", "B")
    migrating = _git(work, "rev-parse", "HEAD")

    _git(work, "checkout", "--quiet", "--detach", old)
    (work / "compose.prod.yaml").write_text("services: {}\n# changed\n")
    _git(work, "commit", "--quiet", "-am", "C")
    plain = _git(work, "rev-parse", "HEAD")

    _git(work, "push", "--quiet", str(origin), f"{migrating}:refs/heads/main")
    _git(work, "push", "--quiet", str(origin), f"{plain}:refs/heads/plain")
    subprocess.run(["git", "clone", "--quiet", str(origin), str(stack)], check=True)
    (stack / ".env").write_text(
        "SHANNON_HOSTNAME=bot.invalid\nPOSTGRES_USER=shannon\nPOSTGRES_DB=shannon\n"
        "SHANNON_DISCORD_TOKEN=not-a-real-token\n"
    )

    _stand_in(bin_dir, "docker", _DOCKER)
    _stand_in(bin_dir, "curl", _CURL)
    _stand_in(bin_dir, "jq", _JQ)
    _stand_in(bin_dir, "id", _ID)
    _stand_in(bin_dir, "flock", _NOTHING)
    _stand_in(bin_dir, "sleep", _NOTHING)
    _stand_in(bin_dir, "date", _CLOCK)

    box = Box(stack=stack, state=state, bin=bin_dir, commits=Commits(old, migrating, plain))
    box.running(old, database="0001", healthy=[old])
    return box


__all__ = ["Box", "Commits", "build_box"]
