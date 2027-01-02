# Deploying

Deploying has two pieces:

| Piece | What it does |
| --- | --- |
| `deploy.sh` | Runs the whole deploy runbook as one command. A person decides when to run it. |
| `.github/workflows/deployed.yml` | Runs every hour. It asks `/health` which commit is answering and compares it to the head of `main`. When they differ, it opens an issue. |

A person starts the deploy. The script does the steps, and the workflow notices when a deploy is
missing.

### Why the trigger stays manual

This project has already decided against a pull loop or a push-to-deploy job. Either one restarts
the live bot after every green merge, with nobody watching. A restart has a cost here. A delivery
is one queued event for the bot to post to Discord. The worker holds a lease on the delivery it is
working on: a lock that marks it `PROCESSING`. A worker killed in the middle of one leaves it
leased until `worker_lease_seconds` (900) runs out. That delivery, and any later ones about the
same item, are not posted for up to fifteen minutes, and nothing says so.

Deploying is not hard. The risk is that nobody notices a deploy that did not happen. `/health`
reports the commit, so the workflow can check it, and the trigger stays with a person.

### No credentials in GitHub

Nothing here holds a credential to the server. GitHub stores no SSH key, no password and no
registry token. The workflow reads one public, unauthenticated endpoint and writes an issue.

## One-time setup

### On the server, as root

These commands turn `/opt/shannon` into a git clone of this repository, then run the first
deploy.

```bash
apt-get update && apt-get install -y git jq curl

cd /opt/shannon
git init -q
git remote add origin https://github.com/Canon-Regularis/Shannon-bot.git
git fetch origin

# Refuses if a file on the box differs from the repo, and names it. Diff anything it lists and
# decide before going on; --force after that discards the box's copy.
git checkout --detach origin/main

./scripts/deploy.sh
```

`/opt/shannon` becomes a clone in place. Nothing moves and nothing stops:

- `.env` is gitignored, so the checkout leaves it alone.
- The named volumes are keyed on the compose project name. Compose takes that name from the
  directory name.

**Leave the directory called `shannon`.** If you rename it, compose starts an empty Postgres beside
the real one. `deploy.sh` refuses to run rather than let that happen.

**Do not add `chmod +x scripts/deploy.sh` to the steps.** git carries the executable bit, so
`deploy.sh` arrives executable. The steps used to include that `chmod` while the script was
committed non-executable. The `chmod` was then a change to a tracked file, and it stayed in the
clone for as long as the box existed. git does not overwrite a changed file, so the first deploy
that changed `deploy.sh` stopped at the checkout with only git's own error message.

The clone also fixes a gap in the old manual process. `compose.prod.yaml` and `Caddyfile` are
versioned with the code, but `pull && up -d` never updated them. They stayed as copied onto the
box on the day it was set up.

The first run writes `SHANNON_IMAGE_TAG=sha-<commit>` into `.env`. This pins the box to one
build that never changes, instead of the moving `edge` tag. After that, a bare
`docker compose up -d`, or a reboot, brings back the same build, not whatever `edge` moved to
overnight.

### On GitHub, once

Add one repository secret:

| Secret | Value |
| --- | --- |
| `SHANNON_HEALTH_URL` | `https://<hostname>/health` |

It is a secret, not a variable, so that it is masked in this public repository's run logs. That
protects very little: the hostname is in a certificate transparency log, and the endpoint has no
authentication by design. It does keep the address of the box out of public logs and public issue
bodies, which is worth one setup step.

`.github/workflows/deployed.yml` creates the `deployment` label its issues carry, so there is
nothing else to set up. What its runs mean:

| Run | Meaning |
| --- | --- |
| Red | The bot is not serving: `/health` did not answer, or answered 503. |
| Green | `/health` answered 200 and healthy. |

The colour does not say whether the box runs the head of `main`. The issue says that.

"Drift" means the box runs an older commit than the head of `main`. Drift used to turn the run red
as well. It no longer does: a person decides when to deploy, so the box is normally behind `main`
until they do. Red then meant two different things, and you had to read which before you could
act.

**The issue is now the only signal for drift.** Watch the repository or the `deployment` label; an
unwatched issue is no signal at all. Actions failure email (Settings → Notifications) still covers
the two states that stay red.

## Deploying

Run it from your laptop. It is one command, and ssh asks for one password:

```bash
ssh root@<host> /opt/shannon/scripts/deploy.sh              # head of main
ssh root@<host> /opt/shannon/scripts/deploy.sh <commit>     # a named commit
ssh root@<host> /opt/shannon/scripts/deploy.sh --rollback   # the previous build
```

It runs in the background, in a session of its own, and writes everything it says to
`/var/log/shannon-deploy-<time>-<pid>.log`. What the terminal shows is that log, followed, so a
dropped ssh session or Ctrl-C stops only the watching, and ssh exits 255: the deploy carries on,
unless the clone is on a commit from before #325. Such a copy runs on the terminal as before until
its checkout, and for the whole run if the target is from before #325 too ("Started by an older
copy" in [docs/recovery.md](../docs/recovery.md#the-deploy-was-interrupted)). Follow it again with
`tail -n +1 -f /var/log/shannon-deploy-latest.log` (see
[A deploy that was stopped](#a-deploy-that-was-stopped)).

| Option | What it does |
| --- | --- |
| `--force` | Redeploys a commit that is already running and healthy. If deliveries are still leased after the two-minute wait (step 6), it carries on instead of refusing. |
| `--no-wait` | Skips the wait in step 6 altogether. |
| `--without-discord` | Deploys even though the running build is not connected to Discord's gateway (step 1). It does not get past Discord's API not answering. |
| `--resume` | Finishes a deploy that was stopped before it finished, from the step it had reached. Run as `/opt/shannon/.deploy-run/deploy.sh --resume`. |
| `--abort` | Undoes a deploy that was stopped before it finished. Run as `/opt/shannon/.deploy-run/deploy.sh --abort`. |

A delivery is one GitHub webhook event, stored as a row in `webhook_events`. While the worker
handles a delivery it holds a lease on it: the row is marked `PROCESSING` and no other worker
takes it until the lease runs out.

The script does these steps in order:

1. Reads `.env`, and stops if `SHANNON_WORKERS` is not a number from 0 to 99. It reads `/health`
   and records the commit that is running and whether it is healthy. Then it asks
   Discord's API for the gateway address (`https://discord.com/api/v10/gateway`, no token): if that
   does not answer, it stops, having changed nothing, because a build started now could not log in,
   nor could the old one a rollback starts. If the running build reaches its database and runs its
   worker but is not connected to Discord, it stops too, unless `--without-discord`: while the
   gateway is down, no build can pass the check in step 9. Where `.env` has no bot token, it asks
   neither. The answer goes into the run's record, and nothing later asks again. When the copy
   that started the run is from before this check, the copy it hands the run to after the
   checkout (step 4) asks instead, and a refusal then says the clone has already moved.
2. Resolves the target commit. It stops if that commit is already running and healthy, or
   already running and only waiting on Discord, unless `--force`. It also stops, having changed nothing, if the database is at a revision the target
   has no migration file for: going back across a migration needs a schema downgrade first. When
   the clone is on a commit from before this check, such as on the first deploy after the box
   updates, the box's older copy of the script has already moved the clone by then, and the
   message gives the `git checkout` that puts it back.
3. Asks the registry whether the image `sha-<commit>` exists. **This check prevents the most
   common failure.** No image means one of three things: CI has not finished, CI was red and
   published nothing, or the GHCR token has expired. Before this check, all three looked like "the
   deploy did not work". None of them is a reason to touch a running bot. When the script stops
   here, it has changed nothing, unless an older copy started the run: that copy has already
   checked the clone out, and the message gives the `git checkout` that puts it back.
4. Starts the run's record in `/opt/shannon/.deploy-run/`, then checks out the target commit, so
   `compose.prod.yaml` and the `Caddyfile` come from that commit. It runs from a copy of itself
   throughout, so the checkout never edits the file it is reading. If the target's own copy of
   the script reads the same record and is not this same copy, newer or older, it hands the rest
   of the run to that copy. A copy from before #325 knows nothing of the record, and one from before
   `SHANNON_WORKERS` would leave the workers running on the build it replaces. For those, this copy
   carries out the rest itself.
5. Pulls the image, which the [worker processes](../README.md#worker-processes) run too. If the
   pull fails, it checks the clone back out where it was, and nothing has changed.
6. Waits up to two minutes until `webhook_events` has nothing in `PROCESSING` with a live lease.
   This way the restart strands no deliveries. If the queue does not go quiet, it puts the clone
   back and refuses to go on, unless `--force`. A `--resume` of a run stopped after this step and
   before the swap waits again, since the queue may have filled meanwhile, with the flags the run
   was started with. If it does not go quiet, the resume stops with exit 2 and the record kept; the
   old build still runs, so run the `--resume` again later, or `--abort`.
7. Pins the tag in `.env`, then runs `alembic upgrade head` as its own step, not as a dependency
   of `up`. If the migration fails, the script says so in one line, puts `.env`,
   `.deploy-previous-tag` and the clone back, and the old container keeps serving.
8. Runs `up -d`, then recreates the `caddy` container on every deploy. A checkout replaces the
   Caddyfile, and Docker still holds the old one, so recreating is what makes the target commit's
   Caddyfile live. A Caddyfile edited by hand on the box also goes live at this point. `up -d` also
   starts as many workers as `SHANNON_WORKERS` in `.env` says. If the target is from before that
   setting, the script stops and removes the workers instead.
9. Polls `/health` through the public URL for three minutes. It calls the deploy done only when
   the version matches the target commit **and** `healthy` is true. It uses the public URL so
   that Caddy and the certificate are checked too. It then requests `/oauth/github/callback`. If
   that answers 404 (Caddy's catch-all), the deploy still counts as done, with a warning that every
   one-time link is broken. It does not roll back. If the new build answers on the target commit
   with only `bot` false for the last 30 seconds in a row, and no build was connected at the start
   (it was started with `--without-discord`, or nothing healthy was running), it keeps the new
   build and exits 3. If the running build was connected at the start, a new build that never
   connects is taken to be at fault. Last, it waits up to two minutes for every worker to be
   healthy. If one is not, it says so and how to see why. It does not roll back, because the main
   process works the queue as well, and the exit code stays the same. The optional
   [Prometheus](../README.md#metrics) is started after all of this, if `.env` turns it on. If that
   fails, the script says so, and the exit code stays the same.
10. On failure, it saves the app logs to `/var/log/shannon-failed-<commit>.log`, with the workers'
    logs below them, and prints the last forty lines of the app's. Each is the container's
    name and then one JSON object, unless `.env` says `SHANNON_LOG_FORMAT=text`. If the previous
    build has the database's revision, it puts the previous image back and checks that it is
    healthy. Its workers come back with it, or none if it is from before them. If the old build then
    waits only on Discord, it says so. If the previous build lacks the revision, it prints
    `NOT ROLLING BACK` and leaves the new build running, because the old image could not start.

## A deploy that was stopped

Once it runs detached, only `kill <pid>`, a crash or the box going down stop a deploy halfway; its
log says the pid near the top (`the deploy runs as pid`), and so does the first word of
`/opt/shannon/.deploy-run/lock`, or of `/opt/shannon/.deploy.lock` before the run has kept its
record. It stops once the command it was waiting on, such as a `docker compose up`, has ended. The
record stays in `/opt/shannon/.deploy-run/`, and every deploy refuses until it is finished or
undone:

```bash
ssh root@<host> /opt/shannon/.deploy-run/deploy.sh --resume   # finish it
ssh root@<host> /opt/shannon/.deploy-run/deploy.sh --abort    # undo it
```

`--resume` carries on from the step it had reached, its own rollback included, and exits as an
uninterrupted deploy would; after a stopped `--abort` it finishes the abort, and exits as `--abort`
does. `--abort` puts back the build that was running, `.deploy-previous-tag` and the clone, and
exits 1. `.env` goes back to the tag it had if the deploy stopped before its swap step, and is
pinned to `sha-<old commit>` from the swap step on, as a rollback does. It refuses, exit 2, when the
old build could not start again: from the migrate step on, the database is at a revision the old
commit does not have or the old commit is not in the clone; from the swap on, nothing was running
before. It exits 2 too if the old build does not come back, and 1 if it comes back waiting only on
Discord. Both use what the record says, never `/health`, which may already show the new build.

Use the copy in `.deploy-run/`: the clone may be on an older commit, whose copy knows neither
option. While a deploy runs or a stopped one waits, every copy from before this stops before
changing anything: with `.deploy.lock: Is a directory` once the run has kept its record, or before
that with its own `another deploy is already running in /opt/shannon`. That is what keeps an older
copy from acting as if nothing were stopped.
[docs/recovery.md](../docs/recovery.md#the-deploy-was-interrupted) has the details.

## What it cannot do

**It cannot roll the database back.** A rollback restores the image and nothing else. The
migration stays applied. The script does not run `alembic downgrade`, because a downgrade can drop
a column and the data in it.

**It will not roll back past a migration the old build does not have.** Every image runs
`alembic upgrade head` before `app` starts, and an old image has no file for a newer revision, so
its migrate step would stop with `Can't locate revision identified by`. Compose would then leave
the app container created but not running, with no build up at all. So when the failed deploy
applied such a migration, the script prints `NOT ROLLING BACK`, leaves the new build running and
exits 2. A rollback it does make is to a build that has the database's revision, and its message
names that revision. To go back across a migration anyway, see
[docs/recovery.md](../docs/recovery.md#the-database-is-ahead-of-the-code).

**It cannot watch a second box.** The workflow checks one `SHANNON_HEALTH_URL`. It does not
monitor a second deployment, so nobody is told when that one falls behind `main`.

**It cannot roll back when nothing ran before.** A first install, or a deploy started while the bot
was already down, has no known-good commit to return to. The script stops, leaves the stack as it
is so the logs you read are the live ones, and says so.

**It cannot deploy without a person.** This is on purpose: a person always starts the deploy.
