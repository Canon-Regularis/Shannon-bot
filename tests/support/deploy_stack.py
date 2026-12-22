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
if "/health" not in url:
    print("400", end="")
    sys.exit(0)
running = (state / "running").read_text().strip() if (state / "running").exists() else ""
if not running:
    print("000", end="")
    sys.exit(7)
healthy = running in (state / "healthy").read_text().split()
Path(args[args.index("-o") + 1]).write_text(json.dumps({"version": running, "healthy": healthy}))
print("200" if healthy else "503", end="")
"""

# Just enough of jq for `.version // "unknown"` and `.healthy // false`.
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
            # Two seconds, not one: verify() works out its deadline and then reads the clock again,
            # and with one second a tick in between would skip the only look at /health.
            "SHANNON_VERIFY_TIMEOUT_SECONDS": "2",
            "SHANNON_ROLLBACK_TIMEOUT_SECONDS": "2",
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

    def stop_app(self) -> None:
        """Stop app and nothing else: `/health` stops answering, db keeps running."""
        (self.state / "running").write_text("")

    def unpin(self) -> None:
        """Take `SHANNON_IMAGE_TAG` out of `.env`, as on a box deploy.sh has never run on."""
        lines = (self.stack / ".env").read_text().splitlines()
        kept = [line for line in lines if not line.startswith("SHANNON_IMAGE_TAG=")]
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
    )

    _stand_in(bin_dir, "docker", _DOCKER)
    _stand_in(bin_dir, "curl", _CURL)
    _stand_in(bin_dir, "jq", _JQ)
    _stand_in(bin_dir, "id", _ID)
    _stand_in(bin_dir, "flock", _NOTHING)
    _stand_in(bin_dir, "sleep", _NOTHING)

    box = Box(stack=stack, state=state, bin=bin_dir, commits=Commits(old, migrating, plain))
    box.running(old, database="0001", healthy=[old])
    return box


__all__ = ["Box", "Commits", "build_box"]
