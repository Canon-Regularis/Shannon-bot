"""A fake box for running the real `scripts/deploy.sh` against.

The script needs root, Docker, a registry, Postgres and a public `/health`, and none of those can
be had in a unit test. What it decides from them can: every one is reached through a command on
`PATH`, so stand-ins for `docker`, `curl`, `jq`, `id`, `flock` and `sleep` give it a box whose
state the test sets and then reads back. Everything else is real: bash, git, the script itself,
and a clone of a small repository with an `origin` to fetch from.

The script runs detached, in a session of its own, and the command a test runs only follows its
log. So `setsid`, where the machine has none (macOS), gets a stand-in too, and the `docker` and
`curl` stand-ins can stop that session at a chosen call, as a power cut or a `kill` would, or
hold it there until the test lets it go.

The stand-ins model only what a deploy decides on:

- **The database's revision.** `psql` answers it, and the migrate step moves it.
- **Migrate.** Every image runs `alembic upgrade head` before app starts, so a build can start only
  if its commit carries the migration file the database is at. Otherwise its migrate step stops
  with "Can't locate revision", as alembic does, and compose leaves app created but not running.
- **Which build is up,** and whether it answers healthy. The test names the commits that do.
- **The worker processes.** `up` runs as many as `SHANNON_WORKERS` says, if the stack file has the
  service. With a file that does not, it leaves the ones running alone, as compose does.

Every call to `docker` is written to a log, one line each, so a test can say what was never run.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

DEPLOY_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "deploy.sh"
# scripts/deploy.sh as #322 left it (b13c4ed), before #323 told a Discord outage apart from a
# failed build: what a box gets when it deploys a commit from before then.
DEPLOY_SCRIPT_BEFORE_323 = Path(__file__).resolve().with_name("deploy_before_323.sh")
# scripts/deploy.sh as #323 left it (739e1a6), before a stopped deploy could be finished or undone:
# it keeps no record, and knows nothing of one.
DEPLOY_SCRIPT_BEFORE_325 = Path(__file__).resolve().with_name("deploy_before_325.sh")

# Shared by the `docker` and `curl` stand-ins: stop or hold the deploy at a chosen call. Only inside
# the detached run's own session, which is where every call a deploy makes comes from, so a test
# can never stop pytest's. The run leads that session, so its group is the run and every command
# it has going, the subshells of `$(...)` included.
#
# `kill` holds "<before|after> <nth> <KILL|TERM|KILL9> <text in the call>". KILL stops the whole
# session at once, as the box losing power would. TERM is `kill <pid>`, to the deploy's bash alone:
# the command it was waiting on carries on to its end, as a real one would, and bash stops then.
# KILL9 is `kill -9 <pid>`: bash stops at once, and the command runs on without it. "after" lets
# the call finish its work first.
_HOOKS = """
import atexit, os, signal, time


def _at(when, line):
    if "SHANNON_DEPLOY_LOG" not in os.environ or os.getpgrp() != os.getsid(0):
        return
    key = state / "kill"
    if key.exists():
        stage, nth, how, pattern = key.read_text().rstrip("\\n").split(" ", 3)
        if stage == when and pattern in line:
            if int(nth) > 1:
                key.write_text(f"{stage} {int(nth) - 1} {how} {pattern}\\n")
            else:
                key.unlink()
                (state / "killed_at").write_text(f"{when} {line}\\n")
                if how == "KILL":
                    os.killpg(os.getpgrp(), signal.SIGKILL)
                os.kill(os.getsid(0), signal.SIGKILL if how == "KILL9" else signal.SIGTERM)
    hold = state / "hold"
    if when == "before" and hold.exists() and hold.read_text().strip() in line:
        hold.unlink()
        (state / "held").touch()
        while not (state / "release").exists():
            time.sleep(0.01)


_at("before", line)
atexit.register(_at, "after", line)
"""

# One stand-in for `docker`, covering the calls deploy.sh makes: manifest inspect, compose exec
# (psql), pull, run migrate, up, ps, logs, and ps, inspect, stop and rm for the worker processes.
_DOCKER = (
    """
import json, os, subprocess, sys
from pathlib import Path

state = Path(os.environ["STUB_STATE"])
args = sys.argv[1:]
tag = os.environ.get("SHANNON_IMAGE_TAG", "")
line = " ".join(args) + (f"  [SHANNON_IMAGE_TAG={tag}]" if tag else "")
with (state / "calls.log").open("a") as log:
    log.write(line + "\\n")
"""
    + _HOOKS
    + """


def read(name, default=""):
    path = state / name
    return path.read_text().strip() if path.exists() else default


def setting(name, default=""):
    # As compose reads one: the environment first, then .env. One set there to nothing is set.
    if name in os.environ:
        return os.environ[name]
    for line in Path(".env").read_text().splitlines():
        if line.startswith(name + "="):
            return line.split("=", 1)[1]
    return default


def image_commit():
    return setting("SHANNON_IMAGE_TAG").removeprefix("sha-")


def workers():
    # The commit each running worker is on, one a line.
    return read("workers").split()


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
    asked = int(read("registry_asked", "0")) + 1
    (state / "registry_asked").write_text(str(asked))
    sys.exit(1 if asked > int(read("registry_answers", "1000000")) else 0)
if args[0] == "ps":
    print("\\n".join(f"worker-{n}" for n, _ in enumerate(workers())))
    sys.exit(0)
if args[0] == "inspect":
    for n, commit in enumerate(workers()):
        failing, _, count = read("workers_fail").partition(" ")
        health = "unhealthy" if commit == failing and n < int(count) else "healthy"
        print(f"ghcr.io/canon-regularis/shannon-bot:sha-{commit} {health}")
    sys.exit(0)
if args[0] in ("stop", "rm"):
    if (state / "workers_stay").exists():
        print("cannot stop container", file=sys.stderr)
        sys.exit(1)
    if args[0] == "rm":
        (state / "workers").write_text("")
    sys.exit(0)
if args[0] != "compose":
    sys.exit(0)
if not Path(args[2]).exists():
    # As compose does: it reads the file before anything else.
    print(f"open {args[2]}: no such file or directory", file=sys.stderr)
    sys.exit(14)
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
        print(read("leased", "0"))
    sys.exit(0)
if verb in ("run", "up") and "caddy" not in rest:
    (state / "db_down").unlink(missing_ok=True)
if verb == "run":
    sys.exit(0 if migrate(image_commit()) else 1)
if verb == "up":
    if "caddy" in rest:
        sys.exit(0)
    named = "prometheus" in rest
    if named or "monitoring" in setting("COMPOSE_PROFILES").split(","):
        # Every missing image is pulled before anything is started, so one failure stops it all.
        if (state / "monitoring_unpullable").exists():
            print("failed to resolve reference prom/prometheus", file=sys.stderr)
            sys.exit(18)
        # One that runs already is left as it is, its deleted directory and all, unless told not to.
        if not (state / "monitoring").exists() or "--force-recreate" in rest:
            (state / "monitoring").write_text("new")
    if named:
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
        if "  worker:" in Path(args[2]).read_text().splitlines():
            count = int(setting("SHANNON_WORKERS", "0"))
            (state / "workers").write_text("\\n".join([commit] * count))
        sys.exit(0)
    (state / "running").write_text("")
    print("service migrate didn't complete successfully: exit 1", file=sys.stderr)
    sys.exit(1)
if verb == "ps":
    print("\\n".join(f"worker-{n}" for n, _ in enumerate(workers())))
if verb == "logs":
    print(f"{rest[-1]}  | a log line")
sys.exit(0)
"""
)

# `/health` from the state the `docker` stand-in keeps, and 400 for the proxy check.
_CURL = (
    """
import json, os, sys
from pathlib import Path

state = Path(os.environ["STUB_STATE"])
args = sys.argv[1:]
url = args[-1]
line = " ".join(args)
"""
    + _HOOKS
    + """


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
)

# The stand-ins below are called many times a run, so they are sh rather than Python: a Python
# start for each made every deploy test seconds slower.

# Just enough of jq for `.<key> // <default>`, which is every expression deploy.sh uses, over the
# flat JSON the curl stand-in writes.
_JQ = """
for expression; do :; done
key=$(printf "%s" "${expression%%//*}" | tr -d " .")
default=$(printf "%s" "${expression#*//}" | tr -d ' "')
value=$(sed -n "s/.*\\"$key\\": \\"\\{0,1\\}\\([^\\",}]*\\).*/\\1/p")
printf "%s\\n" "${value:-$default}"
"""

_ID = """
if [ "$1" = "-u" ]; then echo 0; else echo "uid=0(root)"; fi
"""

# `date +%s`, the only way deploy.sh reads the clock, from a counter that moves one second each
# time it is read. Together with the `sleep` that returns at once, every wait the script makes is
# a fixed number of steps. Any other format is a name or a timestamp, which the real `date` gives.
_CLOCK = """
if [ "$*" != "+%s" ]; then exec @DATE@ "$@"; fi
clock="$STUB_STATE/clock"
if [ -f "$clock" ]; then now=$(($(cat "$clock") + 1)); else now=1000000; fi
echo "$now" >"$clock"
echo "$now"
"""

_NOTHING = """
exit 0
"""

# util-linux flock in the one form the scripts use, `flock -n FD`, for every machine, as macOS has
# none: the lock, or exit 1 at once. It is taken on the open file the caller passed down, so the
# caller still holds it once this exits. A real lock, not a yes, because deploy.sh asks it whether
# two opens are of one file.
_FLOCK = """
import fcntl, sys
if len(sys.argv) != 3 or sys.argv[1] != "-n" or not sys.argv[2].isdigit():
    sys.exit(f"flock stand-in: only 'flock -n FD', not {sys.argv[1:]}")
try:
    fcntl.flock(int(sys.argv[2]), fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit(1)
"""

# util-linux's setsid, for a machine without one (macOS): a new session, with a fork only when the
# caller leads its process group, which a command a script runs in the background never does.
_SETSID = """
import os, sys

args = sys.argv[1:]
wait = False
while args and args[0].startswith("-"):
    wait = wait or args[0] in ("-w", "--wait")
    args = args[1:]
if os.getpgrp() == os.getpid():
    child = os.fork()
    if child:
        if not wait:
            sys.exit(0)
        _, status = os.waitpid(child, 0)
        sys.exit(os.waitstatus_to_exitcode(status) % 256)
os.setsid()
os.execvp(args[0], args)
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
        self, *args: str, env: Mapping[str, str] | None = None, script: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        """`scripts/deploy.sh` with these arguments, as root would run it on the box.

        `env` adds to the environment the script runs with. `script` runs another copy, such as
        the one a stopped run saved in `.deploy-run`.
        """
        return subprocess.run(
            self._command(script, args),
            cwd=self.stack,
            env=self._environment(env),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    def start(self, *args: str) -> subprocess.Popen[str]:
        """`scripts/deploy.sh` with these arguments, left running, its output on pipes."""
        return subprocess.Popen(
            self._command(None, args),
            cwd=self.stack,
            env=self._environment(None),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )

    def _command(self, script: Path | None, args: tuple[str, ...]) -> list[str]:
        return ["bash", str(script or self.stack / "scripts" / "deploy.sh"), *args]

    def _environment(self, env: Mapping[str, str] | None) -> dict[str, str]:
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
            "SHANNON_WORKERS_TIMEOUT_SECONDS": "3",
            # The script copies itself to mktemp before it re-runs, and never removes the copy.
            "TMPDIR": str(self.state),
            "SHANNON_QUIET_WAIT_SECONDS": "1",
            # /var/log is not the test's to write.
            "SHANNON_DEPLOY_LOG_DIR": str(self.state / "logs"),
            **(env or {}),
        }
        return environment

    def kill_at(self, when: str, call: str, *, nth: int = 1, how: str = "KILL") -> None:
        """Stop the deploy `when` ("before" or "after") its `nth` call containing `call`.

        `how` is KILL, the whole session at once, as a power cut; TERM, the deploy's bash alone,
        as `kill <pid>`, which stops once the call it was waiting on finishes; or KILL9, as
        `kill -9 <pid>`, which stops bash at once and leaves the call running.
        """
        (self.state / "kill").write_text(f"{when} {nth} {how} {call}\n")

    def killed_at(self) -> str:
        """The call the deploy was stopped at, or "" if it was not."""
        path = self.state / "killed_at"
        return path.read_text().strip() if path.exists() else ""

    def hold_at(self, call: str) -> None:
        """Hold the deploy at its first call containing `call`, until `let_go`."""
        (self.state / "hold").write_text(call)

    def wait_until_held(self, timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        while not (self.state / "held").exists():
            if time.monotonic() > deadline:
                raise AssertionError("the deploy never reached the call it was to be held at")
            time.sleep(0.01)

    def let_go(self) -> None:
        (self.state / "release").touch()

    def run_pid(self) -> int:
        """The pid the deploy last ran as, from the lock file it writes it into."""
        lock = self.stack / ".deploy.lock"
        if lock.is_symlink():
            lock = self.stack / ".deploy-run" / "lock"
        return int(lock.read_text().split()[0])

    def wait_for_the_run_to_end(self, timeout: float = 30.0) -> None:
        """Until nothing of the last run is left, the commands it was waiting on included.

        Its session's id is its pid, and `killpg(pid, 0)` answers while anything in it lives,
        zombies included: an orphan nothing reaps, as under a container's bare init, would keep
        it answering for ever. So on Linux, where /proc says which are zombies, only the live
        ones count.
        """
        if sys.platform != "win32":  # where these tests are skipped, and there is no killpg
            pid, deadline = self.run_pid(), time.monotonic() + timeout
            while True:
                if not _group_lives(pid):
                    return
                if time.monotonic() > deadline:
                    raise AssertionError(f"the deploy, pid {pid}, is still going")
                time.sleep(0.01)

    def log(self) -> str:
        """The last deploy's log."""
        return (self.state / "logs" / "shannon-deploy-latest.log").read_text()

    def stopped(self) -> bool:
        """Whether a stopped deploy waits to be finished or undone."""
        return (self.stack / ".deploy-run").exists()

    def lock_is_a_file(self) -> bool:
        lock = self.stack / ".deploy.lock"
        return lock.is_file() and not lock.is_symlink()

    def saved_copy(self) -> Path:
        """The copy of deploy.sh a stopped deploy keeps, which --resume and --abort run."""
        return self.stack / ".deploy-run" / "deploy.sh"

    def previous_tag(self) -> str:
        path = self.stack / ".deploy-previous-tag"
        return path.read_text().strip() if path.exists() else ""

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

    def an_older_script(
        self, source: Path = DEPLOY_SCRIPT_BEFORE_323, *, on: str | None = None
    ) -> str:
        """A commit in the clone only: `on` (A by default), with an older deploy.sh."""
        return self._with_script(source.read_bytes(), on or self.commits.old, "an older deploy.sh")

    def a_newer_script(self, *, on: str | None = None) -> str:
        """A commit in the clone only: `on` (C by default), with a deploy.sh that is not this one.

        It is this one and a comment, so it reads the same state, and a run hands over to it.
        """
        newer = DEPLOY_SCRIPT.read_bytes() + b"# a newer copy\n"
        return self._with_script(newer, on or self.commits.plain, "a newer deploy.sh")

    def a_rename(self, path: str, to: str, *, on: str | None = None) -> str:
        """A commit in the clone only: `on` (A by default), with `path` renamed to `to`."""
        tree = self.stack.parent / "renamed"
        _git(
            self.stack, "worktree", "add", "--quiet", "--detach", str(tree), on or self.commits.old
        )
        _git(tree, "mv", path, to)
        _git(tree, "commit", "--quiet", "-m", f"rename {path}")
        commit = _git(tree, "rev-parse", "HEAD")
        _git(self.stack, "worktree", "remove", "--force", str(tree))
        return commit

    def a_script_that_knows_no_workers(self, *, on: str | None = None) -> str:
        """A commit in the clone only: `on` (A by default), with a deploy.sh from before #215.

        It is this one at the version it had then, which is all a run asks of it before it is
        handed over, and what it writes into a record.
        """
        script = DEPLOY_SCRIPT.read_bytes()
        older = script.replace(b"\nDEPLOY_STATE_PROTOCOL=2\n", b"\nDEPLOY_STATE_PROTOCOL=1\n")
        assert older != script
        return self._with_script(older, on or self.commits.old, "a deploy.sh from before workers")

    def with_a_worker_service(self, *, on: str | None = None) -> str:
        """A commit in the clone only: `on` (C by default), whose stack file can run workers."""
        return self._with_file(
            "compose.prod.yaml", b"services:\n  worker:\n", on or self.commits.plain, "workers"
        )

    def _with_script(self, script: bytes, on: str, message: str) -> str:
        return self._with_file("scripts/deploy.sh", script, on, message)

    def _with_file(self, path: str, content: bytes, on: str, message: str) -> str:
        tree = self.stack.parent / "scripted"
        _git(self.stack, "worktree", "add", "--quiet", "--detach", str(tree), on)
        (tree / path).write_bytes(content)
        _git(tree, "commit", "--quiet", "-am", message)
        commit = _git(tree, "rev-parse", "HEAD")
        _git(self.stack, "worktree", "remove", "--force", str(tree))
        return commit

    def ask_for_workers(self, count: str) -> None:
        """Write `SHANNON_WORKERS` into `.env`, as the person who runs the box does."""
        with (self.stack / ".env").open("a") as env:
            env.write(f"SHANNON_WORKERS={count}\n")

    def with_monitoring(self, *, on: str | None = None) -> str:
        """A commit in the clone only: `on` (C by default), whose stack file has a Prometheus
        beside the workers, as the real one does."""
        return self._with_file(
            "compose.prod.yaml",
            b"services:\n  worker:\n  prometheus:\n",
            on or self.commits.plain,
            "monitoring",
        )

    def profiles(self, named: str) -> None:
        """Write `COMPOSE_PROFILES` into `.env`, as the person who runs the box does."""
        with (self.stack / ".env").open("a") as env:
            env.write(f"COMPOSE_PROFILES={named}\n")

    def monitoring_cannot_be_pulled(self) -> None:
        (self.state / "monitoring_unpullable").touch()

    def monitoring_already_runs(self) -> None:
        (self.state / "monitoring").write_text("old")

    def monitoring_runs(self, *, made: str = "new") -> bool:
        """Whether one is up, which this deploy made (`new`) or only left running (`old`)."""
        up = self.state / "monitoring"
        return up.exists() and up.read_text() == made

    def workers_running(self, commit: str, count: int) -> None:
        """Make `count` workers of `commit`'s build the ones that are up."""
        (self.state / "workers").write_text("\n".join([commit] * count))

    def workers(self) -> list[str]:
        """The commit each running worker is on."""
        path = self.state / "workers"
        return path.read_text().split() if path.exists() else []

    def workers_fail(self, commit: str, *, count: int = 99) -> None:
        """`commit`'s workers, or this many of them, come up and never answer healthy."""
        (self.state / "workers_fail").write_text(f"{commit} {count}")

    def workers_stay(self) -> None:
        """Docker refuses to stop a worker."""
        (self.state / "workers_stay").touch()

    def leased(self, count: int) -> None:
        """How many deliveries the queue has leased and not finished, until told otherwise."""
        (self.state / "leased").write_text(str(count))

    def registry_answers(self, times: int) -> None:
        """Answer `manifest inspect` this many times in all since the box was built, then fail
        it, as ghcr.io going down."""
        (self.state / "registry_answers").write_text(str(times))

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


def _group_lives(pgid: int) -> bool:
    """Whether anything in process group `pgid` is alive, rather than a zombie."""
    proc = Path("/proc")
    if not (proc / "self" / "stat").exists():
        if sys.platform != "win32":
            try:
                os.killpg(pgid, 0)
            except (ProcessLookupError, PermissionError):
                return False
        return True
    for stat in proc.glob("[0-9]*/stat"):
        try:
            # The fields after the ")" that closes the command's name: state, ppid, pgrp.
            fields = stat.read_text().rsplit(")", 1)[1].split()
        except (OSError, IndexError):
            continue
        if int(fields[2]) == pgid and fields[0] != "Z":
            return True
    return False


def _stand_in(bin_dir: Path, name: str, body: str, *, shell: bool = False) -> None:
    script = bin_dir / name
    script.write_text(f"#!{'/bin/sh' if shell else sys.executable}\n{body}")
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
    _stand_in(bin_dir, "jq", _JQ, shell=True)
    _stand_in(bin_dir, "id", _ID, shell=True)
    _stand_in(bin_dir, "flock", _FLOCK)
    _stand_in(bin_dir, "sleep", _NOTHING, shell=True)
    real_date = shutil.which("date")
    assert real_date is not None
    _stand_in(bin_dir, "date", _CLOCK.replace("@DATE@", real_date), shell=True)
    if shutil.which("setsid") is None:
        _stand_in(bin_dir, "setsid", _SETSID)

    box = Box(stack=stack, state=state, bin=bin_dir, commits=Commits(old, migrating, plain))
    box.running(old, database="0001", healthy=[old])
    return box


__all__ = [
    "DEPLOY_SCRIPT_BEFORE_323",
    "DEPLOY_SCRIPT_BEFORE_325",
    "Box",
    "Commits",
    "build_box",
]
