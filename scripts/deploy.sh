#!/usr/bin/env bash
# The deploy, as one command that either finishes or puts back what was there.
#
# Run it on the server, or from a laptop as:
#
#     ssh root@<host> /opt/shannon/scripts/deploy.sh             # deploy the head of main
#     ssh root@<host> /opt/shannon/scripts/deploy.sh <commit>    # deploy a named commit
#     ssh root@<host> /opt/shannon/scripts/deploy.sh --rollback  # back to the previous image
#
# Options: --force (deploy even what is already running and healthy, or with deliveries still
# leased), --no-wait (do not wait for leased deliveries), --without-discord (deploy even though
# the running build is not connected to Discord's gateway; its API must still answer).
#
# The deploy runs in the background, in a session of its own, and writes everything it says to
# /var/log/shannon-deploy-<time>-<pid>.log; what you watch is that log, followed. Ctrl-C or a
# dropped ssh session stops only the watching, and the deploy carries on. To stop the deploy
# itself, `kill <pid>`, with the pid it prints when it starts.
#
# A deploy that was stopped before it finished, by that or by the box going down, leaves
# /opt/shannon/.deploy-run/, and every deploy refuses until it is finished or undone:
#
#     /opt/shannon/.deploy-run/deploy.sh --resume   # finish it, its own rollback included
#     /opt/shannon/.deploy-run/deploy.sh --abort    # put back the build, .env and the clone
#
# Use that copy rather than scripts/deploy.sh: the clone may be on an older commit, whose copy
# knows neither option.
#
# Exit codes: 0 deployed and healthy. 1 stopped before changing anything, or rolled back; an
# --abort that put the old build back is a rollback. 2 needs a person: no rollback was possible,
# it failed too, --abort could not go back, or the deploy was stopped before it finished. 3
# deployed, but the new build waits on Discord, and no build was connected when the deploy started
# (Discord was down and --without-discord was given, or nothing healthy was running), so nothing
# was rolled back.
#
# Nothing here is new work. It is the runbook in scripts/README.md, in the order it gives it,
# with the three checks a person does by eye done by the machine instead: that an image for this
# commit exists at all, that nothing is mid-delivery when the container is replaced, and that what
# came up is the commit that was asked for and is answering healthy.
#
# It is deliberately NOT triggered by a push. A green push restarting a live bot with nobody
# watching costs whatever delivery is in hand and up to fifteen minutes of mirroring its item that
# silently does not happen, and the person who merged is the only one who knows whether now is a
# good moment to spend that. What is automated here is the procedure, not the decision.
#
# Two things it changes about the deployment, both on purpose:
#
#   - The image is pinned. SHANNON_IMAGE_TAG is written into .env as sha-<commit> rather than left
#     on the moving edge tag. That is what makes a rollback a thing you can name, what makes a
#     `docker compose up -d` typed by hand afterwards bring back the same build rather than
#     whatever edge moved to overnight, and what guarantees compose re-runs migrate: a changed tag
#     string is a changed container config, and an unchanged one is not.
#   - /opt/shannon is a git clone rather than a handful of files copied there once, so
#     compose.prod.yaml and the Caddyfile arrive from the same commit as the image. They are
#     versioned with the code and the old process never updated them. Arriving in the clone is
#     not the same as reaching the process that reads them, which is why caddy is recreated
#     below rather than left to compose.

set -euo pipefail

# Kept before anything moves: the loop below consumes the arguments, and the cd into the stack
# directory breaks a relative $0. The detached run is started from both.
case "$0" in
/*) SELF="$0" ;;
*) SELF="$PWD/$0" ;;
esac
ARGS=("$@")

# The version of .deploy-run/state this copy writes; it reads every version up to it. A run is
# handed over to the target commit's own copy only if that copy is at least at this version
# (hand_over_if_newer, below), which it finds by this line's exact shape: keep it at column 0, a
# number and nothing else. Raise it when an older copy can no longer be trusted with a run, even if
# the record itself is the same:
#
#   1  a stopped run is finished or undone (#325)
#   2  worker processes (#215). A copy at 1 does not know of them, so going back to a build without
#      any it would leave them running, on the build that was just replaced.
DEPLOY_STATE_PROTOCOL=2

STACK_DIR="${SHANNON_STACK_DIR:-/opt/shannon}"
COMPOSE_FILE="compose.prod.yaml"
ENV_FILE=".env"
IMAGE="ghcr.io/canon-regularis/shannon-bot"
REMOTE="${SHANNON_GIT_REMOTE:-origin}"

# What a deploy keeps on the box while it runs, so that one stopped halfway can be finished or
# undone. The directory exists only while a run is unfinished; what is in it is described where
# it is written (state_create).
RUN_DIR="$STACK_DIR/.deploy-run"
STATE="$RUN_DIR/state"
LOCK_FILE="$STACK_DIR/.deploy.lock"
LOG_DIR="${SHANNON_DEPLOY_LOG_DIR:-/var/log}"

# How long to wait for deliveries in flight to finish before replacing the container. Anything
# still leased when the worker dies sits untouched until worker_lease_seconds lapses, so this is
# the cheapest two minutes this script spends.
QUIET_WAIT_SECONDS="${SHANNON_QUIET_WAIT_SECONDS:-120}"
# How long to wait for the new container to report the commit we asked for, healthy. A cold start
# migrates, opens a gateway connection to Discord and sits out the image healthcheck start period.
VERIFY_TIMEOUT_SECONDS="${SHANNON_VERIFY_TIMEOUT_SECONDS:-180}"
# A rollback is a known-good image against a warm database, so it gets less rope.
ROLLBACK_TIMEOUT_SECONDS="${SHANNON_ROLLBACK_TIMEOUT_SECONDS:-120}"
# How long to wait for the worker processes, once the main process is healthy. They start beside
# it, and their own health check needs about twenty seconds to say so.
WORKERS_TIMEOUT_SECONDS="${SHANNON_WORKERS_TIMEOUT_SECONDS:-120}"
# How many reads in a row, five seconds apart, a build must answer with only Discord missing
# before that is taken as waiting on Discord rather than as a fault (verify, below).
STEADY_READS=6
# Discord's "Get Gateway", which needs no token: the cheapest proof the box can reach the API a
# new process logs in through.
DISCORD_API_URL="https://discord.com/api/v10/gateway"

# `|| true` because a full /var/log, where the detached run writes, must not end a deploy halfway
# through replacing a container: set -e would, at the first line it could not print.
say()  { printf "\n\033[1m==> %s\033[0m\n" "$*" || true; }
info() { printf "    %s\n" "$*" || true; }
# A message, for a heredoc, on the same terms.
tell() { cat || true; }
die()  { printf "\n\033[1;31m!!! %s\033[0m\n" "$*" >&2 || true; exit 1; }

compose() { docker compose -f "$COMPOSE_FILE" "$@"; }

is_sha() { [[ $1 =~ ^[0-9a-f]{40}$ ]]; }

# ---------------------------------------------------------------------------------------------
# The record of a run: .deploy-run/state.
#
# One key=value line each, always written whole to a new file that is then renamed over the old
# one, so a run stopped mid-write leaves the previous record rather than half of one. Read with
# sed and never sourced, for the reason .env is never sourced (below).
#
#   version            DEPLOY_STATE_PROTOCOL
#   run, started       an id for the run, and when it started
#   command            the arguments it was started with, for messages
#   started_by         operator, or older-copy: a copy of this script from before #325 did the
#                      checkout and handed the rest over
#   target             the commit being deployed
#   old                what /health reported when it started: a commit, or the word it gave
#   old_tag            SHANNON_IMAGE_TAG in .env when it started
#   old_previous       .deploy-previous-tag when it started, empty if there was none
#   clone_before       the commit the clone was at before the checkout
#   discord_at_start   connected, down or unknown, asked once (below) and never again
#   force, no_wait     the options, 0 or 1
#   step               the last step it began: checkout, pin, migrate, swap, verify
#   back               empty, rollback (its own, after the new build failed) or abort
#   verified           what verify said of the new build, once back=rollback
#   pid, log           the process carrying it out, and where it writes
#   done               the exit code, once it has one

STATE_KEYS="run started command started_by target old old_tag old_previous clone_before
  discord_at_start force no_wait step back verified pid log done"
for key in $STATE_KEYS; do
  printf -v "ST_$key" "%s" ""
done
# Whether this process carries out the run whose state is on disk, and has not yet reached its
# verdict. While it is 1, any way out of this script other than a verdict is a stop halfway, and
# the EXIT trap says so (on_exit).
OWN=0

# One value from the state file, or nothing. Never fails, so an assignment from it cannot end the
# script under set -e.
sget() {
  { sed -n "s/^$1=//p" "$STATE" 2>/dev/null || true; } | tail -n 1
}

# Every field into ST_<key>, each checked against what this script ever writes. A state this copy
# cannot read, from a newer copy or a person's editor, is refused rather than guessed at.
load_state() {
  local key
  [[ $(sget version) =~ ^[12]$ ]] || return 1
  for key in $STATE_KEYS; do
    printf -v "ST_$key" "%s" "$(sget "$key")"
  done
  [[ $ST_run =~ ^[0-9A-Za-z.-]+$ ]] &&
    [[ $ST_started_by =~ ^(operator|older-copy)$ ]] &&
    is_sha "$ST_target" && is_sha "$ST_clone_before" &&
    [[ $ST_old =~ ^[0-9A-Za-z._-]*$ ]] &&
    [[ $ST_old_tag =~ ^[0-9A-Za-z._-]+$ ]] &&
    [[ $ST_old_previous =~ ^[0-9A-Za-z._-]*$ ]] &&
    [[ $ST_discord_at_start =~ ^(connected|down|unknown)$ ]] &&
    [[ $ST_force =~ ^[01]$ ]] && [[ $ST_no_wait =~ ^[01]$ ]] &&
    [[ $ST_step =~ ^(checkout|pin|migrate|swap|verify)$ ]] &&
    [[ $ST_back =~ ^(rollback|abort)?$ ]] &&
    [[ $ST_verified =~ ^[013]?$ ]] &&
    [[ $ST_done =~ ^[0-9]*$ ]]
}

state_write() {
  local tmp
  tmp="$(mktemp "$RUN_DIR/state.XXXXXX")"
  printf "%s\n" \
    "version=$DEPLOY_STATE_PROTOCOL" "run=$ST_run" "started=$ST_started" \
    "command=$ST_command" "started_by=$ST_started_by" "target=$ST_target" "old=$ST_old" \
    "old_tag=$ST_old_tag" "old_previous=$ST_old_previous" "clone_before=$ST_clone_before" \
    "discord_at_start=$ST_discord_at_start" "force=$ST_force" "no_wait=$ST_no_wait" \
    "step=$ST_step" "back=$ST_back" "verified=$ST_verified" "pid=$ST_pid" "log=$ST_log" \
    "done=$ST_done" >"$tmp"
  mv -f "$tmp" "$STATE"
}

step_number() {
  case "$1" in
  checkout) echo 1 ;;
  pin) echo 2 ;;
  migrate) echo 3 ;;
  swap) echo 4 ;;
  verify) echo 5 ;;
  *) echo 0 ;;
  esac
}
at_least() { [ "$(step_number "$ST_step")" -ge "$(step_number "$1")" ]; }

# The step only ever moves forward. A resume from `migrate` that runs the pin again must not record
# `pin`: an --abort after a stop there would then skip the check of the database's revision, on a
# database that may already have moved.
advance() {
  if ! at_least "$1"; then
    ST_step="$1"
    state_write
  fi
}

# The lock, and how a stopped run keeps every older copy of this script out.
#
# Every copy of this script ever released takes its lock as `exec 9>"$STACK_DIR/.deploy.lock"`
# under set -e, before it changes anything. While a run is unfinished, .deploy.lock is a symlink
# to .deploy-run, a directory, so every one of those copies stops there with "Is a directory".
# They know nothing of a stopped run and would otherwise act around it: a --rollback from the
# clone, after a run deploying an older commit was stopped past the pin, finds the old build
# answering, says "Nothing to do" and exits 0, with .env still naming the build the next restart
# brings up. The lock file itself lives on as .deploy-run/lock, the same inode, so a lock held
# across the swap is held throughout.
lock_path() {
  if [ -L "$LOCK_FILE" ]; then
    printf "%s" "$RUN_DIR/lock"
  else
    printf "%s" "$LOCK_FILE"
  fi
}

# Whether fd 9, locked, is an open of the file the lock path names now. Asked of flock, not by
# comparing /dev/fd/9 with the path: macOS's /dev/fd does not stat as the file it has open, so
# there the two never match. A second open of the file fd 9 holds is refused the lock; an open of
# another file nobody holds is not. A refused second open can also be of another file another run
# holds, so it takes fd 9's place, unlocked, and the flock after the loop decides: the lock if it
# is the same file, "another deploy is running" if not.
reopened_on_the_lock_file() {
  { exec 8>>"$(lock_path)"; } 2>/dev/null || return 1
  if flock -n 8; then
    exec 8>&-
    return 1
  fi
  exec 9>&8 8>&-
}

# Only while .deploy.lock is still the file: once it is the symlink, the file is already here.
link_lock() {
  if [ -L "$LOCK_FILE" ] || [ "$LOCK_FILE" -ef "$RUN_DIR/lock" ]; then
    return 0
  fi
  ln -f "$LOCK_FILE" "$RUN_DIR/lock"
}

swap_lock() {
  [ ! -L "$LOCK_FILE" ] || return 0
  rm -f "$LOCK_FILE.new"
  ln -s .deploy-run "$LOCK_FILE.new"
  mv -T "$LOCK_FILE.new" "$LOCK_FILE"
}

# Everything .deploy-run held, gone, and the lock file back where every copy looks for it. The
# file goes back before the directory goes, so the path is never missing.
forget_run() {
  if [ -L "$LOCK_FILE" ]; then
    if [ -f "$RUN_DIR/lock" ]; then
      mv -T "$RUN_DIR/lock" "$LOCK_FILE"
    else
      rm -f "$LOCK_FILE"
    fi
  fi
  rm -rf "$RUN_DIR"
}

# The run has its verdict. Recorded first, so that a stop between here and the end leaves a state
# the next start recognises as finished and only clears away.
release_run() {
  [ "$OWN" -eq 1 ] || return 0
  # From here a `kill <pid>` ends the run with its verdict: once it is on disk, on_exit no longer
  # owns anything to give a hint for, and exit 143 would read as a run stopped with no record. A
  # kill before the write lands still reaches on_exit, which says what it does.
  # shellcheck disable=SC2064 # the verdict now, not at the signal
  trap "exit $1" TERM HUP
  ST_done="$1"
  state_write
  # The run is over once its verdict is on disk. A clear-up that then fails, as an rm -rf can when
  # a deploy starting this moment opens its lock in the directory, is not a stop halfway: what it
  # leaves is cleared at the next start.
  OWN=0
  forget_run || true
}

finish() {
  release_run "$1"
  tell_missing_workers
  exit "$1"
}

# Out without a verdict, leaving the state as it is: a refusal that the next command can act on.
keep_state_and_exit() {
  OWN=0
  exit "$1"
}

stopped_hint() {
  printf "\n\033[1;31m!!! The deploy of %s stopped before it finished, at: %s%s.\033[0m\n" \
    "$ST_target" "$ST_step" "${ST_back:+ (going back: $ST_back)}" || true
  printf "    Finish it:  %s --resume\n    Undo it:    %s --abort\n" \
    "$RUN_DIR/deploy.sh" "$RUN_DIR/deploy.sh" || true
}

# A die or a set -e failure after the run has begun changing things is not "stopped before
# changing anything", which is what exit 1 would say. So it is a 2, with what to do next. A signal
# that ends the run lands here too.
# shellcheck disable=SC2329 # run by the EXIT trap
on_exit() {
  if [ -n "${SHANNON_DEPLOY_COPY:-}" ]; then
    rm -f "$SHANNON_DEPLOY_COPY"
  fi
  if [ "$OWN" -eq 1 ]; then
    # Stopped as release_run wrote the verdict, after the write landed: the run is over, and it
    # ends with that verdict rather than a hint whose commands would find nothing stopped.
    local verdict
    verdict="$(sget "done")"
    if [ -n "$verdict" ]; then
      OWN=0
      forget_run || true
      printf "\n\033[1;31m!!! Stopped just after it finished, with exit %s: %s says how it ended.\033[0m\n" \
        "$verdict" "$HEALTH_URL" || true
      exit "$verdict"
    fi
    stopped_hint
    exit 2
  fi
}

# ---------------------------------------------------------------------------------------------
# Arguments

TARGET_REF="${REMOTE}/main"
DO_ROLLBACK=0
FORCE=0
SKIP_QUIET=0
WITHOUT_DISCORD=0
MODE=new

while [ $# -gt 0 ]; do
  case "$1" in
    --rollback) DO_ROLLBACK=1 ;;
    --force)    FORCE=1 ;;
    --no-wait)  SKIP_QUIET=1 ;;
    --without-discord) WITHOUT_DISCORD=1 ;;
    --resume)   MODE=resume ;;
    --abort)    MODE=abort ;;
    # The header block at the top of this file, found rather than counted. It read `2,28p` until
    # a commit added two lines to that block, at which point --help quietly began stopping
    # mid-sentence: the text moved and the number did not. Reading until the comments stop cannot
    # go wrong the same way again.
    -h|--help)  awk 'NR == 1 { next } /^#/ { sub(/^# ?/, ""); print; next } { exit }' "$0"; exit 0 ;;
    -*)         die "unknown option: $1" ;;
    *)          TARGET_REF="$1" ;;
  esac
  shift
done

# --resume and --abort carry on with what the stopped run was given, so they take nothing else.
if [ "$MODE" != new ] && [ "${#ARGS[@]}" -ne 1 ]; then
  die "--$MODE takes no other option and no commit: it carries on with the ones the stopped
    deploy was given."
fi

# ---------------------------------------------------------------------------------------------
# Preflight. Everything that can be known before anything is touched.

[ "$(id -u)" -eq 0 ] || die "run as root: the stack, its volumes and .env all belong to root"

cd "$STACK_DIR" 2>/dev/null || die "$STACK_DIR does not exist"
# Not for --resume or --abort: the checkout they make puts it back, and a person may have moved an
# edit of it out of the clone, as a stopped run's message asks.
[ "$MODE" != new ] || [ -f "$COMPOSE_FILE" ] || die "no $COMPOSE_FILE in $STACK_DIR"
[ -f "$ENV_FILE" ]     || die "no $ENV_FILE in $STACK_DIR; it holds the secrets and is never in git"
[ -d .git ]            || die "$STACK_DIR is not a git clone. See INSTALLATION.md, or scripts/README.md for a box set up before."

for tool in git curl jq docker flock setsid tail; do
  case "$tool" in
    flock | setsid) package=util-linux ;;
    tail) package=coreutils ;;
    *) package="$tool" ;;
  esac
  command -v "$tool" >/dev/null 2>&1 || die "$tool is not installed (apt-get install -y $package)"
done

# --resume and --abort are carried out by the copy the stopped run saved, whichever copy they were
# typed into: the clone's own may be another commit's, older or newer than the one that owns the
# run. Not in the detached run itself, which already is that copy.
if [ "$MODE" != new ] && [ -z "${SHANNON_DEPLOY_LOG:-}" ] && [ -f "$RUN_DIR/deploy.sh" ] &&
  ! [ "$SELF" -ef "$RUN_DIR/deploy.sh" ]; then
  exec bash "$RUN_DIR/deploy.sh" "${ARGS[@]}"
fi

# Exactly as git stores it, for comparing with the target commit's copy (hand_over_if_newer).
SELF_BLOB="$(git hash-object --no-filters -- "$SELF")"

# Two deploys at once would race each other writing .env and replacing the same container. One ssh
# session that seemed to hang and a second opened beside it is all that takes.
#
# A run this script detached (SHANNON_DEPLOY_LOG, below), or one a copy of it handed over to,
# already holds the lock, on the fd 9 it inherited. Opening the file again would be a second open
# file description, which flock refuses even to the process holding the first. Opened for
# appending, so that a refused second deploy does not wipe the pid the running one wrote there.
# Asked twice, a second apart: a run finishing this moment moves the lock file back over the
# symlink, and between the two tests here that looks the same as a lock file gone missing.
if [ -L "$LOCK_FILE" ] && [ ! -e "$RUN_DIR/lock" ] && sleep 1 &&
  [ -L "$LOCK_FILE" ] && [ ! -e "$RUN_DIR/lock" ]; then
  die "$LOCK_FILE points at $RUN_DIR, which has no lock file in it, so no deploy can tell whether
    another is running. If 'ps -ef | grep -e deploy.sh -e shannon-deploy' shows none, remove it:
        rm $LOCK_FILE"
fi
if { [ -n "${SHANNON_DEPLOY_LOG:-}" ] || [ -n "${SHANNON_DEPLOY_REEXEC:-}" ]; } &&
  { : >&9; } 2>/dev/null; then
  :
else
  # Which file is the lock and the open of it are two steps, and a run finishing in between moves
  # .deploy-run/lock back over the symlink and removes the directory: what was opened is then a
  # new file in a directory about to go, and a lock on it keeps nobody out. So the lock taken is
  # checked to be the lock file still, and taken again if it is not.
  tries=0
  while :; do
    if { exec 9>>"$(lock_path)"; } 2>/dev/null; then
      if ! flock -n 9 || reopened_on_the_lock_file; then
        break
      fi
      exec 9>&-
    fi
    tries=$((tries + 1))
    [ "$tries" -lt 5 ] ||
      die "could not take the lock: $(lock_path) could not be opened, or kept moving"
  done
fi
if ! flock -n 9; then
  other_pid="" other_log=""
  { read -r other_pid other_log <"$(lock_path)"; } 2>/dev/null || true
  if [[ $other_pid =~ ^[0-9]+$ ]] && kill -0 "$other_pid" 2>/dev/null; then
    die "another deploy is already running in $STACK_DIR, as pid $other_pid. Follow it:
        tail -n +1 -f --pid=$other_pid $other_log
    To stop it: kill $other_pid"
  fi
  if [[ $other_pid =~ ^[0-9]+$ ]]; then
    # A deploy killed outright (kill -9) is gone, and the command it was waiting on is not: a
    # compose up, a migrate, a git checkout. That command inherited the lock and keeps it until it
    # ends, which is what stops a --resume from racing it.
    die "another deploy is already running in $STACK_DIR: the deploy itself, pid $other_pid, has
    ended, but a command it started is still finishing ('ps -s $other_pid' lists it). Try again
    once it has."
  fi
  die "another deploy is already running in $STACK_DIR"
fi
# Taken afresh: what the last run wrote in the lock file is stale, and a deploy refused before this
# one writes its own would name that run's pid as running.
if [ -z "${SHANNON_DEPLOY_LOG:-}" ] && [ -z "${SHANNON_DEPLOY_REEXEC:-}" ]; then
  : >"$(lock_path)" 2>/dev/null || true
fi

# The compose project name comes from this directory's name, and the database lives in a volume
# named after it. Renaming the directory silently starts an empty Postgres.
[ "$(basename "$PWD")" = "shannon" ] ||
  die "the stack directory must be named 'shannon', or the volume names change and the database looks empty"

HOSTNAME_VALUE="$(sed -n "s/^SHANNON_HOSTNAME=//p" "$ENV_FILE" | tail -n 1)"
[ -n "$HOSTNAME_VALUE" ] || die "SHANNON_HOSTNAME is not set in $ENV_FILE"
HEALTH_URL="${SHANNON_HEALTH_URL:-https://${HOSTNAME_VALUE}/health}"

CURRENT_TAG="$(sed -n "s/^SHANNON_IMAGE_TAG=//p" "$ENV_FILE" | tail -n 1)"
[ -n "$CURRENT_TAG" ] || CURRENT_TAG="edge"

# The two settings psql needs, read the same way every other value here is read. Sourcing .env
# would have been shorter and is wrong: it holds `SHANNON_ROLE_PROJECT_MANAGER=Project Manager`
# and a dozen lines like it, so `. ./.env` under `set -e` runs `Manager` as a command and kills
# the deploy before it starts. Nothing in this file needs .env as an environment; compose reads
# it directly.
PG_USER="$(sed -n "s/^POSTGRES_USER=//p" "$ENV_FILE" | tail -n 1)"
PG_DB="$(sed -n "s/^POSTGRES_DB=//p" "$ENV_FILE" | tail -n 1)"
[ -n "$PG_USER" ] || PG_USER="shannon"
[ -n "$PG_DB" ] || PG_DB="shannon"

# How many worker processes compose is to run. Checked here because compose puts it straight into
# compose.prod.yaml: with a word there, it refuses every command on the stack, the ones that read
# the database and put the old build back included.
WORKERS="$(sed -n "s/^SHANNON_WORKERS=//p" "$ENV_FILE" | tail -n 1 |
  sed "s/[[:space:]]#.*//; s/[[:space:]\"']//g")"
[ -n "$WORKERS" ] || WORKERS=0
[[ $WORKERS =~ ^(0|[1-9][0-9]?)$ ]] ||
  die "SHANNON_WORKERS in $ENV_FILE is '$WORKERS'. It has to be a number from 0 to 99: how many
    worker processes run beside the main one. Correct it, then run this again$(
      [ "$MODE" = new ] || printf ":\n        %s --%s" "$RUN_DIR/deploy.sh" "$MODE"
    )"

# ---------------------------------------------------------------------------------------------
# A run that was stopped before it finished.
#
# First what is left over from runs that never got that far, or got all the way: cleared away
# under the lock, so nothing else is writing them. A state with its verdict was stopped while
# clearing up after itself. One still at `checkout` with the lock file back in place had its
# removal interrupted, as the forget command a refusal gives can be; nothing had been checked out
# for it to undo. A symlink with no state was stopped before its record was written.
if [ -f "$STATE" ] && [ -n "$(sget "done")" ]; then
  info "removing what a finished deploy left in $RUN_DIR"
  forget_run
elif [ -d "$RUN_DIR" ] && [ ! -L "$LOCK_FILE" ] &&
  { [ ! -f "$STATE" ] || [ "$(sget step)" = checkout ]; }; then
  rm -rf "$RUN_DIR"
elif [ -L "$LOCK_FILE" ] && [ ! -f "$STATE" ]; then
  info "removing what a deploy left in $RUN_DIR"
  forget_run
fi

FORGET="mv -T $RUN_DIR/lock $LOCK_FILE && rm -rf $RUN_DIR"

if [ -f "$STATE" ]; then
  if ! load_state; then
    die "$STATE cannot be read: it was written by a newer copy of this script, or edited. A deploy
    was stopped before it finished. Check what is running ($HEALTH_URL) and what .env says, then
    forget the stopped deploy:
        $FORGET
    Nothing has been changed."
  fi
  if [ "$MODE" = new ]; then
    die "a deploy was stopped before it finished, and has to be finished or undone first.
      deploying   $ST_target
      before it   ${ST_old:-nothing} (.env had $ST_old_tag)
      stopped at  $ST_step${ST_back:+, while going back ($ST_back)}
      started     $ST_started, as: deploy.sh $ST_command
      its log     $ST_log
    Finish it:  $RUN_DIR/deploy.sh --resume
    Undo it:    $RUN_DIR/deploy.sh --abort
    Nothing has been changed."
  fi
  # .env names a build the stopped run never wrote: something deployed since, by hand or by a
  # copy of this script from before the record existed. Finishing or undoing the run would write
  # over that.
  if [ "$CURRENT_TAG" != "$ST_old_tag" ] && [ "$CURRENT_TAG" != "sha-$ST_target" ] &&
    [ "$CURRENT_TAG" != "sha-$ST_old" ]; then
    die "the stopped deploy of $ST_target no longer matches the box: .env names $CURRENT_TAG,
    which is neither the build it started from ($ST_old_tag) nor the one it was deploying.
    Something has deployed since it stopped. Check what is running ($HEALTH_URL), then forget
    the stopped deploy:
        $FORGET
    Nothing has been changed."
  fi
elif [ "$MODE" != new ]; then
  die "there is no stopped deploy in $STACK_DIR to $MODE. Nothing has been changed."
fi

# ---------------------------------------------------------------------------------------------
# Detach.
#
# Everything from here on runs in a session of its own, with no terminal, writing to a log that
# this process follows. A dropped ssh session closes the terminal and its pipes, and a deploy
# printing to them used to die at its next line, wherever it was: after the checkout, after the
# pin, in the middle of replacing the container. Now only the following dies. Everything above,
# which changes nothing, still answers on the terminal directly.
if [ -z "${SHANNON_DEPLOY_LOG:-}" ]; then
  mkdir -p "$LOG_DIR" || die "cannot create $LOG_DIR"
  RUN_LOG="$LOG_DIR/shannon-deploy-$(date -u +%Y%m%d-%H%M%S)-$$.log"
  # The umask in a subshell only: the run inherits this process's, and under 077 its checkout
  # would leave compose.prod.yaml and the Caddyfile unreadable to the containers.
  (umask 077 && : >"$RUN_LOG") || die "cannot write $RUN_LOG"
  ln -sfn "${RUN_LOG##*/}" "$LOG_DIR/shannon-deploy-latest.log" 2>/dev/null || true
  find "$LOG_DIR" -maxdepth 1 -type f -name "shannon-deploy-2*.log" -mtime +90 -delete \
    2>/dev/null || true

  # A copy, run with bash rather than executed, so that git rewriting the clone's file and a
  # noexec /tmp are both beside the point. The run removes it when it ends.
  copy="$(mktemp "${TMPDIR:-/tmp}/shannon-deploy.XXXXXX")"
  cat -- "$SELF" >"$copy"
  # shellcheck disable=SC2094 # the run is told where its output goes; it does not read it
  SHANNON_DEPLOY_LOG="$RUN_LOG" SHANNON_DEPLOY_COPY="$copy" GIT_TERMINAL_PROMPT=0 \
    setsid -w bash "$copy" ${ARGS[@]+"${ARGS[@]}"} </dev/null >>"$RUN_LOG" 2>&1 &
  run_pid=$!
  # The lock is the run's now. Nothing this process starts may hold it.
  exec 9>&-

  printf "\n\033[1m==> Deploying as pid %s, logging to %s\033[0m\n" "$run_pid" "$RUN_LOG"
  printf "    Ctrl-C or a dropped session stops this view of it only, and it carries on.\n"
  printf "    To stop the deploy: kill %s, then %s --resume or --abort.\n" \
    "$run_pid" "$RUN_DIR/deploy.sh"

  tail_pid=""
  # shellcheck disable=SC2329 # run by the traps below
  stop_following() {
    trap - INT HUP TERM
    [ -z "$tail_pid" ] || kill "$tail_pid" 2>/dev/null || true
    printf "\n    Stopped following. The deploy carries on, as pid %s.\n    Follow it again:  tail -n +1 -f --pid=%s %s\n    Stop it:          kill %s\n" \
      "$run_pid" "$run_pid" "$RUN_LOG" "$run_pid" >&2 2>/dev/null || true
    exit "$1"
  }
  trap 'stop_following 130' INT
  trap 'stop_following 129' HUP
  trap 'stop_following 143' TERM
  # Reaping the run (the wait) is what lets tail see it gone: a zombie still answers kill -0.
  tail -n +1 -s 0.2 -f --pid="$run_pid" -- "$RUN_LOG" &
  tail_pid=$!
  code=0
  wait "$run_pid" || code=$?
  trap - INT HUP TERM
  wait "$tail_pid" || true
  case "$code" in
  0 | 1 | 2 | 3) exit "$code" ;;
  esac
  # Killed outright, with no chance to say where it stopped.
  if [ -f "$STATE" ] && load_state; then
    if [ -n "$ST_done" ]; then
      exit "$ST_done"
    fi
    stopped_hint
  elif [ -n "${SHANNON_DEPLOY_REEXEC:-}" ]; then
    # The older copy that started it had moved the clone before handing over, which is a change
    # even with no record of it.
    printf "\n\033[1;31m!!! The deploy (pid %s) was stopped before it kept a record, or just after it finished. The older copy of this script that started it had already checked the clone out at %s. If %s reports that commit, it had finished, and there is nothing to do. Otherwise .env and the running build are as they were: put the stack files back first, then run it again, since a deploy counts the clone as it finds it as where it started.\033[0m\n        git -C %s checkout --detach %s\n" \
      "$run_pid" "$(git rev-parse HEAD)" "$HEALTH_URL" "$STACK_DIR" \
      "$(git rev-parse -q --verify 'HEAD@{1}^{commit}' 2>/dev/null ||
        printf "%s" "<the commit before it in 'git -C $STACK_DIR reflog'>")"
  else
    printf "\n\033[1;31m!!! The deploy (pid %s) was stopped, and left no record: before it began changing anything, or just after it had finished. If %s does not report the commit it was deploying, run it again.\033[0m\n" \
      "$run_pid" "$HEALTH_URL"
  fi
  exit 2
fi

# ---------------------------------------------------------------------------------------------
# The run itself, detached.

# Where anyone who finds the lock taken can read who has it and how to follow it.
printf "%s %s\n" "$$" "$SHANNON_DEPLOY_LOG" >"$(lock_path)" 2>/dev/null || true
trap on_exit EXIT
info "the deploy runs as pid $$; to stop it: kill $$"
# `kill <pid>` as a plain exit, once the command it is waiting on has ended, so that on_exit's 2
# is what the run exits with. Killed by the signal itself, bash would exit 143 whatever on_exit
# said, and the foreground would print the same hint a second time. INT needs nothing: started in
# the background, the run ignores it.
trap 'exit 143' TERM
trap 'exit 129' HUP
FAILED_LOG=""

# ---------------------------------------------------------------------------------------------
# Which builds can start on this database.
#
# Every image runs `alembic upgrade head` in its migrate step before app starts, and alembic stops
# with "Can't locate revision" when the database is at a revision the image has no file for. So a
# build can start on this database only if its commit carries the migration the database is at.
# Asked of the commit through git rather than of the image, because the clone has every commit
# this box has run and reading a tree costs nothing.

# The database's alembic revision, or nothing if it cannot be read (no database yet, or db down).
# Anything that does not look like a revision is treated as unreadable rather than matched.
db_revision() {
  local rev
  rev="$(compose exec -T db psql -qtAX -U "$PG_USER" -d "$PG_DB" \
    -c "SELECT version_num FROM alembic_version;" 2>/dev/null | tr -d "[:space:]")" || return 0
  if [[ $rev =~ ^[0-9A-Za-z_]+$ ]]; then
    printf "%s" "$rev"
  fi
}

# Whether the clone has commit $1 at all. Asked separately, because "not in the clone" and "does
# not carry the migration" need different words and, in a rollback, a different answer.
has_commit() {
  git cat-file -e "${1}^{commit}" 2>/dev/null
}

# Whether commit $1 carries the migration for revision $2. A revision's file is named after it
# (0039_....py holds revision "0039"). The listing is read whole rather than piped into `grep -q`,
# which under pipefail can fail a match: grep exits at the first hit and git dies of SIGPIPE.
has_revision() {
  local files
  files="$(git ls-tree --name-only "$1" migrations/versions/ 2>/dev/null)" || return 1
  printf "%s\n" "$files" | grep "^migrations/versions/${2}_" >/dev/null
}

# The newest revision commit $1 carries, or nothing. Never fails, so that an assignment from it
# cannot end the script under set -e.
newest_revision() {
  { git ls-tree --name-only "$1" migrations/versions/ 2>/dev/null || true; } |
    sed -n "s#^migrations/versions/\([0-9A-Za-z]*\)_.*\.py\$#\1#p" | sort | tail -n 1
}

# ---------------------------------------------------------------------------------------------
# Worker processes.

# Whether commit $1 runs any. Asked of its compose.prod.yaml: a commit whose file has the service
# also has the code. Going back to one without it, .env still asks for workers.
has_workers() {
  local file
  file="$(git cat-file blob "$1:$COMPOSE_FILE" 2>/dev/null)" || return 1
  printf "%s\n" "$file" | grep "^  worker:" >/dev/null
}

# Bring the stack up as commit $1, with the workers .env asks for if that commit has any.
#
# For one that has none, they are taken away by hand. Compose touches only the services its file
# names, so an older file leaves them running, on the build being replaced. And a rollback keeps
# the newer file, which would start them on an old image that has no such command, to fail and
# restart for ever.
#
# Without the optional Prometheus, whatever .env says. Compose pulls every missing image before it
# starts anything, so one that could not be pulled would keep the bot down. See start_monitoring.
start_build() {
  local ids
  if has_workers "$1"; then
    COMPOSE_PROFILES="" compose up -d
    return
  fi
  ids="$(docker ps -aq --filter "label=com.docker.compose.project=shannon" \
    --filter "label=com.docker.compose.service=worker" || true)"
  if [ -n "$ids" ]; then
    info "$1 has no worker processes, so the ones running are stopped and removed"
    # Their stop_grace_period came with them, so this waits for what they have in hand.
    # shellcheck disable=SC2086 # one id a line, each its own argument
    { docker stop $ids && docker rm $ids; } >/dev/null ||
      info "could not remove them all; see 'docker ps'"
  fi
  COMPOSE_PROFILES="" SHANNON_WORKERS=0 compose up -d
}

# Bring up the optional Prometheus (#218), if .env turns it on and this commit has one. Once the bot
# is up, and never a reason to call a deploy failed: nothing the bot does needs it.
#
# Recreated each time, as caddy is. Going back to a commit from before it deletes monitoring/, and a
# container left running would hold on to the deleted directory and never see another change.
start_monitoring() {
  local profiles
  profiles="$(sed -n "s/^COMPOSE_PROFILES=//p" "$ENV_FILE" | tail -n 1 |
    sed "s/[[:space:]]#.*//; s/[[:space:]\"']//g")"
  case ",$profiles," in
    *,monitoring,*) ;;
    *) return 0 ;;
  esac
  grep "^  prometheus:" "$COMPOSE_FILE" >/dev/null || return 0
  say "Starting the monitoring"
  compose up -d --no-deps --force-recreate prometheus ||
    info "Prometheus did not start, so no alert is being checked. The bot is not affected. Try:
        docker compose -f $COMPOSE_FILE up -d --no-deps --force-recreate prometheus"
}

# Wait for every worker of commit $1 to be up, on that commit's image and healthy. Leaves how many
# are not in WORKERS_MISSING. Never a reason to roll back: the main process works the queue as well,
# so a deploy whose workers fail is as good as the one before there were any.
WORKERS_MISSING=0
check_workers() {
  local ids up deadline
  if [ "$WORKERS" -eq 0 ] || ! has_workers "$1"; then
    return 0
  fi
  say "Checking the worker processes"
  deadline=$(($(date +%s) + WORKERS_TIMEOUT_SECONDS))
  while :; do
    ids="$(compose ps -q worker 2>/dev/null || true)"
    up=0
    if [ -n "$ids" ]; then
      # shellcheck disable=SC2086 # one id a line, each its own argument
      up="$(docker inspect -f '{{.Config.Image}} {{if .State.Health}}{{.State.Health.Status}}{{end}}' \
        $ids 2>/dev/null | grep -cFx "$IMAGE:sha-$1 healthy" || true)"
    fi
    info "$up of $WORKERS healthy"
    if [ "$up" -ge "$WORKERS" ]; then
      WORKERS_MISSING=0
      return 0
    fi
    WORKERS_MISSING=$((WORKERS - up))
    [ "$(date +%s)" -lt "$deadline" ] || return 0
    sleep 5
  done
}

# Said last, once the run has its verdict, so that it is what the terminal is left showing.
tell_missing_workers() {
  [ "$WORKERS_MISSING" -gt 0 ] || return 0
  tell <<EOF

    $WORKERS_MISSING of the $WORKERS worker processes did not become healthy. Nothing was rolled back
    for it: the main process works the queue as well. Docker keeps restarting one that stops. To see
    why:
      docker compose -f $COMPOSE_FILE logs --tail=50 worker
    To run none, set SHANNON_WORKERS=0 in $ENV_FILE, then:
      docker compose -f $COMPOSE_FILE up -d
EOF
}

# ---------------------------------------------------------------------------------------------
# What /health says right now.
#
# Read with -w rather than -f because an unhealthy app answers 503, and the body of that 503 still
# carries the commit. "The new build is up and broken" and "the new build never came up" are
# different problems with different fixes, and this is the only thing that tells them apart.

read_health() {
  local body code
  body="$(mktemp)"
  # `|| true` on the assignment rather than `|| echo 000` inside it, which is what this was and
  # which reported `http 000000` for a box that could not be reached: curl prints the 000 itself
  # through -w before it exits non-zero, so the echo appended a second one. The escape is still
  # needed in some form, because under `set -e` an assignment takes the exit status of its
  # substitution, and a refused connection would end the deploy here instead of being reported
  # as unreachable and retried.
  code="$(curl -sS -o "$body" -w "%{http_code}" --max-time 10 "$HEALTH_URL" 2>/dev/null)" || true
  # Nothing at all on stdout means curl never ran, which -w has no way to report.
  [ -n "$code" ] || code=000
  HEALTH_CODE="$code"
  if [ "$code" = "200" ] || [ "$code" = "503" ]; then
    HEALTH_VERSION="$(jq -r ".version // \"unknown\"" <"$body" 2>/dev/null || echo unknown)"
    HEALTH_OK="$(jq -r ".healthy // false" <"$body" 2>/dev/null || echo false)"
    HEALTH_DATABASE="$(jq -r ".database // false" <"$body" 2>/dev/null || echo false)"
    HEALTH_WORKER="$(jq -r ".worker // false" <"$body" 2>/dev/null || echo false)"
    HEALTH_BOT="$(jq -r ".bot // false" <"$body" 2>/dev/null || echo false)"
    HEALTH_BODY="$(cat "$body")"
  else
    HEALTH_VERSION="unreachable"
    HEALTH_OK="false"
    HEALTH_DATABASE="false"
    HEALTH_WORKER="false"
    HEALTH_BOT="false"
    HEALTH_BODY=""
  fi
  rm -f "$body"
}

# Whether the last read says the process works and only Discord is missing: it reaches its
# database and runs its worker, but has no gateway connection. A process that logged in and then
# lost the gateway reconnects for ever and answers like this for as long as Discord is down. A
# build at fault mostly does not: a bad token or missing intents end the bot's task, and the
# process stops itself (#183). Mostly, because between starting and stopping it answers like this
# too, which is why verify asks for it several reads in a row.
discord_only() {
  [ "$HEALTH_DATABASE" = "true" ] && [ "$HEALTH_WORKER" = "true" ] && [ "$HEALTH_BOT" = "false" ]
}

# The commit the newest entry in HEAD's reflog moved the clone from, if that entry is a checkout of
# the target made in the last ten minutes, by bash's own clock.
moved_here_from() {
  local entry now
  entry="$(git reflog -1 --date=unix --format='%gd %gs' 2>/dev/null || true)"
  [[ $entry =~ ^HEAD@\{([0-9]+)\}\ checkout:\ moving\ from\ .+\ to\ ([0-9a-f]{40})$ ]] || return 1
  [ "${BASH_REMATCH[2]}" = "$TARGET_COMMIT" ] || return 1
  printf -v now "%(%s)T" -1
  [ $((now - BASH_REMATCH[1])) -lt 600 ] || return 1
  git rev-parse -q --verify 'HEAD@{1}^{commit}'
}

# The commit to check the clone back out at, when a copy of this script from before a check has
# already moved it: the commit .env names; while .env is still on a moving tag such as edge, the
# one /health reported; with /health down too, the one the clone was on before that copy's
# checkout, which git's reflog keeps as HEAD@{1}.
put_back_commit() {
  local here previous
  here="$(git rev-parse HEAD)"
  previous="$(git rev-parse --verify -q 'HEAD@{1}^{commit}' 2>/dev/null || true)"
  if [[ $CURRENT_TAG =~ ^sha-[0-9a-f]{40}$ ]]; then
    printf "%s" "${CURRENT_TAG#sha-}"
  elif [[ $RUNNING_BEFORE =~ ^[0-9a-f]{40}$ ]]; then
    printf "%s" "$RUNNING_BEFORE"
  elif [ -n "$previous" ] && [ "$previous" != "$here" ]; then
    printf "%s" "$previous"
  else
    printf "%s" "<the commit before $here in 'git -C $STACK_DIR reflog'>"
  fi
}

# ---------------------------------------------------------------------------------------------
# Writing the box's files. Each is written whole to a new file in .deploy-run, which exists for as
# long as anything here writes, and renamed over the old one: a run stopped mid-write leaves the
# old file, never half of one, and its leftovers go with the directory.

write_tag() {
  local tag="$1" tmp
  tmp="$(mktemp "$RUN_DIR/env.XXXXXX")"
  chmod --reference="$ENV_FILE" "$tmp" 2>/dev/null || chmod 600 "$tmp"
  { grep -v "^SHANNON_IMAGE_TAG=" "$ENV_FILE" || true; } >"$tmp"
  printf "SHANNON_IMAGE_TAG=%s\n" "$tag" >>"$tmp"
  mv "$tmp" "$ENV_FILE"
}

write_previous_tag() {
  local tmp
  if [ -z "$1" ]; then
    rm -f .deploy-previous-tag
    return 0
  fi
  tmp="$(mktemp "$RUN_DIR/previous.XXXXXX")"
  chmod 644 "$tmp"
  printf "%s\n" "$1" >"$tmp"
  mv "$tmp" .deploy-previous-tag
}

# Whether `path` in the work tree is absent, or exactly as one of the run's two commits has it.
from_either_commit() {
  local have
  [ -e "$1" ] || [ -L "$1" ] || return 0
  have="$(git hash-object -- "$1" 2>/dev/null)" || return 1
  [ "$have" = "$(git rev-parse -q --verify "$ST_clone_before:$1" 2>/dev/null || true)" ] ||
    [ "$have" = "$(git rev-parse -q --verify "$ST_target:$1" 2>/dev/null || true)" ]
}

# Puts the clone at commit $1, whatever state a stopped run left it in. A checkout killed halfway
# leaves .git/index.lock and some files at the new commit's version, and git then refuses, in its
# own words, over files it wrote itself. Those are only the files the run's checkout changes, which
# the dirty-file check proved clean before it began, so they are checked out one by one, each
# first checked to be as one of the two commits has it (from_either_commit, above). Never
# `checkout -f`: that would also wipe edits a person made elsewhere in the clone, which a deploy
# deliberately leaves alone. index.lock is removed safely because this process holds the deploy
# lock: the git that left it inherited that lock, and would still hold it if it were running.
move_clone() {
  local to="$1" path paths=()
  rm -f .git/index.lock
  # Without rename detection, which would list a renamed file by its new name only and leave its
  # old path unrepaired.
  mapfile -t paths < <(git diff --no-renames --name-only "$ST_clone_before" "$ST_target" \
    2>/dev/null || true)
  if git checkout --quiet --detach "$to" 2>/dev/null; then
    # A diff never sees an untracked file, which is what a half-done checkout leaves of a file
    # only the other commit has, so those are asked about apart.
    if [ "${#paths[@]}" -eq 0 ] ||
      { git diff --quiet "$to" -- "${paths[@]}" 2>/dev/null &&
        [ -z "$(git ls-files --others -- "${paths[@]}" 2>/dev/null)" ]; }; then
      return 0
    fi
  fi
  # Only files git itself left halfway: each one as one of the two commits has it, or gone. A
  # file that is neither is a person's, made since the deploy began, and is not this script's to
  # overwrite.
  for path in ${paths[@]+"${paths[@]}"}; do
    if ! from_either_commit "$path"; then
      printf "    %s has changes neither %s nor %s has: move them out of the clone first\n" \
        "$path" "$ST_clone_before" "$ST_target" >&2 || true
      return 1
    fi
  done
  for path in ${paths[@]+"${paths[@]}"}; do
    if git cat-file -e "$to:$path" 2>/dev/null; then
      git checkout --quiet "$to" -- "$path" || return 1
    else
      git rm --quiet --cached --ignore-unmatch -- "$path" >/dev/null || return 1
      rm -f -- "$path"
    fi
  done
  git checkout --quiet --detach "$to"
}

install_copy() {
  local tmp
  tmp="$(mktemp "$RUN_DIR/deploy.sh.XXXXXX")"
  "$@" >"$tmp"
  chmod 700 "$tmp"
  mv -f "$tmp" "$RUN_DIR/deploy.sh"
}

# ---------------------------------------------------------------------------------------------
# Starting a run's record, and taking one up again.

# What is in .deploy-run, in the order it is written: the copy of this script that owns the run,
# a hard link to the lock file, then the lock swapped for the symlink, and last the state. A stop
# before the state leaves a symlink with no record, which every start clears.
state_create() {
  local before
  before="$(git rev-parse HEAD)"
  ST_started_by=operator
  if [ -n "${SHANNON_DEPLOY_REEXEC:-}" ]; then
    # An older copy did the checkout and handed the rest over. Where the clone was before that is
    # what HEAD's reflog says the checkout moved it from, if its newest entry is that checkout,
    # made in the last ten minutes. Otherwise the older copy found the clone at the target already
    # and moved nothing. Not the commit .env names, which can differ from where the clone was:
    # the older copy's check of the files a person changed covered the move it made, and no other.
    ST_started_by=older-copy
    before="$(moved_here_from || git rev-parse HEAD)"
  fi
  [[ $CURRENT_TAG =~ ^[0-9A-Za-z._-]+$ ]] ||
    die "SHANNON_IMAGE_TAG in $ENV_FILE is '$CURRENT_TAG', which is not an image tag.
    $NOTHING_CHANGED"
  ST_old_previous="$(tr -d "[:space:]" <.deploy-previous-tag 2>/dev/null || true)"
  [[ $ST_old_previous =~ ^[0-9A-Za-z._-]*$ ]] ||
    die ".deploy-previous-tag holds '$ST_old_previous', which is not an image tag.
    $NOTHING_CHANGED"

  ST_run="$(date -u +%Y%m%dT%H%M%SZ)-$$"
  ST_started="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  ST_command="$(printf "%s" "${ARGS[*]-}" | tr "\n" " ")"
  ST_target="$TARGET_COMMIT"
  ST_old="$RUNNING_BEFORE"
  [[ $ST_old =~ ^[0-9A-Za-z._-]*$ ]] || ST_old=unknown
  ST_old_tag="$CURRENT_TAG"
  ST_clone_before="$before"
  ST_discord_at_start="$DISCORD_AT_START"
  ST_force="$FORCE"
  ST_no_wait="$SKIP_QUIET"
  ST_step=checkout
  ST_pid="$$"
  ST_log="$SHANNON_DEPLOY_LOG"

  mkdir -p "$RUN_DIR"
  printf "*\n" >"$RUN_DIR/.gitignore"
  install_copy cat -- "$SELF"
  # The lock first: a run stopped before its record is written then leaves a lock with no record,
  # which every start clears and the terminal reports as no record at all. The other way round, a
  # record still at its checkout with the lock not swapped would be one the next start throws
  # away, after the terminal had named it to --resume or --abort.
  link_lock
  swap_lock
  state_write
  OWN=1
}

# A --resume or an --abort takes the run up again, with what it recorded and nothing asked anew:
# not /health for the build that was running, which may now be the new one, and not Discord.
adopt_run() {
  TARGET_COMMIT="$ST_target"
  TARGET_TAG="sha-$ST_target"
  RUNNING_BEFORE="$ST_old"
  CURRENT_TAG="$ST_old_tag"
  DISCORD_AT_START="$ST_discord_at_start"
  FORCE="$ST_force"
  SKIP_QUIET="$ST_no_wait"
  VERIFIED="${ST_verified:-0}"
  if is_sha "$RUNNING_BEFORE"; then
    ROLLBACK_TAG="sha-$RUNNING_BEFORE"
  else
    ROLLBACK_TAG="$CURRENT_TAG"
  fi
  FAILED_LOG="$LOG_DIR/shannon-failed-${TARGET_COMMIT}.log"

  link_lock
  swap_lock
  ST_pid="$$"
  ST_log="$SHANNON_DEPLOY_LOG"
  state_write
  OWN=1
}

# ---------------------------------------------------------------------------------------------
# Putting things back.

# Before the pin nothing but the clone has changed, so a stop here puts the clone back and is,
# again, a deploy that changed nothing.
undo_before_pin() {
  move_clone "$ST_clone_before" ||
    die "could not check the clone back out at $ST_clone_before"
  printf "\n\033[1;31m!!! %s\033[0m\n" "$1" >&2 || true
  finish 1
}

# The migration runs as its own step rather than as a dependency of `up`, so a migration that
# fails is a migration that failed, said in one line, with the old container still serving.
# Everything the run wrote is put back. What cannot be put back is a migration that got part way:
# alembic runs each revision in its own transaction, so a target with two new ones can leave the
# database at the first. The old build then still serves, but cannot start again.
migrate_failed() {
  local rev=""
  if is_sha "$RUNNING_BEFORE" && has_commit "$RUNNING_BEFORE"; then
    rev="$(db_revision)"
  fi
  move_clone "$ST_clone_before" ||
    die "could not check the clone back out at $ST_clone_before"
  write_previous_tag "$ST_old_previous"
  write_tag "$ST_old_tag"
  if [ -n "$rev" ] && ! has_revision "$RUNNING_BEFORE" "$rev"; then
    tell <<EOF

    alembic upgrade head failed part way: the database is now at revision $rev, which
    $RUNNING_BEFORE does not have. The old container is still running, and .env, the clone and
    .deploy-previous-tag have been put back, but if the old build restarts, its migrate step
    stops with "Can't locate revision". Read the output above, then fix forward: a commit that
    migrates cleanly, deployed with this script. Or go back by hand with a schema downgrade:
    docs/recovery.md, "The database is ahead of the code".
EOF
    finish 2
  fi
  printf "\n\033[1;31m!!! %s\033[0m\n" "alembic upgrade head failed. The old container is untouched and still running
    $RUNNING_BEFORE. The .env tag, the clone and .deploy-previous-tag have been put back. Read the
    output above; nothing else changed." >&2 || true
  finish 1
}

# Why --abort cannot go back, if it cannot. Not asked again of an abort, or of the script's own
# rollback, that was stopped: both asked before they began, and nothing since has moved the
# database.
abort_blocked() {
  local rev
  [ -z "$ST_back" ] || return 1
  if at_least swap && ! is_sha "$RUNNING_BEFORE"; then
    printf "%s" "nothing was running before this deploy, so there is no build to go back to"
    return 0
  fi
  if is_sha "$RUNNING_BEFORE" && at_least migrate; then
    if ! has_commit "$RUNNING_BEFORE"; then
      printf "%s" "$RUNNING_BEFORE is not in the clone, so whether it can start on this database cannot be checked"
      return 0
    fi
    # The migration may have run, and when the database cannot be read, it is taken to have. Read
    # through the stack's compose.prod.yaml, which a person may have moved out of the clone, as a
    # stopped run's message asks: the checkout below would put it back, so it is put back first.
    [ -f "$COMPOSE_FILE" ] || git checkout --quiet HEAD -- "$COMPOSE_FILE" 2>/dev/null || true
    rev="$(db_revision)"
    [ -n "$rev" ] || rev="$(newest_revision "$TARGET_COMMIT")"
    if [ -n "$rev" ] && ! has_revision "$RUNNING_BEFORE" "$rev"; then
      printf "%s" "the database is at revision $rev, which $RUNNING_BEFORE does not have: its migrate step would stop with \"Can't locate revision\", and compose would leave no app running at all"
      return 0
    fi
  fi
  return 1
}

do_abort() {
  local why post=0 back=0
  if why="$(abort_blocked)"; then
    printf "\n\033[1;31m!!! NOT GOING BACK: %s.\033[0m\n" "$why" >&2 || true
    tell <<EOF

    --abort has changed nothing, and the deploy of $TARGET_COMMIT is still stopped, at: $ST_step.
    Finish it instead:
        $RUN_DIR/deploy.sh --resume
EOF
    keep_state_and_exit 2
  fi
  # By the step alone: an abort from before the swap that was stopped and is run again is still
  # one from before the swap, with nothing to start and nothing to verify.
  if at_least swap; then
    post=1
  fi
  ST_back=abort
  state_write

  say "Undoing the deploy of $TARGET_COMMIT"
  move_clone "$ST_clone_before" ||
    die "could not check the clone back out at $ST_clone_before"
  write_previous_tag "$ST_old_previous"
  if [ "$post" -eq 0 ]; then
    write_tag "$ST_old_tag"
    tell <<EOF

    Undone. It had not replaced anything that was running: .env is back on $ST_old_tag, and
    .deploy-previous-tag and the clone are as they were before it started.
EOF
    finish 1
  fi

  # Pinned to the commit rather than to the tag .env had, which may be a moving one: the same
  # rule as the rollback's.
  write_tag "$ROLLBACK_TAG"
  SHANNON_IMAGE_TAG="$ROLLBACK_TAG" start_build "$RUNNING_BEFORE" || true
  compose up -d --force-recreate caddy ||
    info "could not recreate caddy; the proxy may still run $TARGET_COMMIT's Caddyfile"
  verify "$RUNNING_BEFORE" "$ROLLBACK_TIMEOUT_SECONDS" || back=$?
  [ "$back" -eq 1 ] || check_workers "$RUNNING_BEFORE"
  if [ "$back" -eq 0 ]; then
    tell <<EOF

    Went back to $ROLLBACK_TAG, and it is answering healthy. .deploy-previous-tag and the clone
    are as they were before the deploy, and .env is pinned to $ROLLBACK_TAG.
EOF
    finish 1
  fi
  if [ "$back" -eq 3 ]; then
    tell <<EOF

    Went back to $ROLLBACK_TAG. It reaches its database and runs its worker, but it is not
    connected to Discord. If https://discordstatus.com shows Discord down, it connects by itself
    once Discord is back.
EOF
    finish 1
  fi
  tell <<EOF

    GOING BACK FAILED. The bot is down.

    On the box, in $STACK_DIR:
      docker compose -f $COMPOSE_FILE ps
      docker compose -f $COMPOSE_FILE logs --tail=200 app
      docker compose -f $COMPOSE_FILE logs --tail=50 db

    .env is pinned to $ROLLBACK_TAG. Fix what the logs say, then:
      docker compose -f $COMPOSE_FILE up -d
EOF
  finish 2
}

# ---------------------------------------------------------------------------------------------
# Handing over.
#
# The run is carried out by the target commit's own copy if that is at this copy's version or a
# later one (DEPLOY_STATE_PROTOCOL), and by this one otherwise. A copy from before #325 knows
# nothing of stopped runs, and one from before #215 nothing of worker processes, so this one deploys
# such a target itself, with that commit's compose.prod.yaml and Caddyfile, which the checkout has
# just put in place; every older image reports what verify reads.
#
# Compared by blob, which is also what keeps a copy from handing over to itself for ever: the
# copy handed to reads the same target, finds its own bytes, and carries on.
hand_over_if_newer() {
  local blob text protocol
  blob="$(git rev-parse -q --verify "$TARGET_COMMIT:scripts/deploy.sh" 2>/dev/null || true)"
  if [ -z "$blob" ] || [ "$blob" = "$SELF_BLOB" ]; then
    return 0
  fi
  # Read whole, for the reason has_revision reads its listing whole.
  text="$(git cat-file blob "$blob" 2>/dev/null || true)"
  protocol="$(printf "%s\n" "$text" |
    sed -n "s/^DEPLOY_STATE_PROTOCOL=\([0-9][0-9]*\)\$/\1/p" | sed -n 1p)"
  if [ "${protocol:-0}" -lt "$DEPLOY_STATE_PROTOCOL" ]; then
    info "$TARGET_COMMIT's deploy.sh is older and knows less than this one, so this copy carries"
    info "out the rest itself, with that commit's $COMPOSE_FILE and Caddyfile"
    return 0
  fi
  say "Handing over to $TARGET_COMMIT's deploy.sh"
  install_copy git cat-file blob "$blob"
  unset SHANNON_DEPLOY_REEXEC SHANNON_DEPLOY_DISCORD_AT_START
  exec bash "$RUN_DIR/deploy.sh" --resume
}

# ---------------------------------------------------------------------------------------------
# Verify against the public URL, the same path GitHub and everyone else uses, so it proves the
# certificate and that Caddy is up, as well as the app.
#
# Not that Caddy is forwarding correctly, which is a different claim and is checked separately
# after this succeeds. `/health` was forwarded by every config this proxy has ever run, so it
# cannot tell a working routing table from one missing everything else.

# Returns 0 for the commit answering healthy. Returns 3 when, at the deadline, it has answered
# with only Discord missing (discord_only above) for the last STEADY_READS reads in a row: in a
# row, because a build that stops itself at login answers that way for a moment on every restart.
# Anything else is 1. What a 3 means is the caller's to decide.
verify() {
  local want="$1" timeout="$2" deadline steady=0
  deadline=$(($(date +%s) + timeout))
  while [ "$(date +%s)" -lt "$deadline" ]; do
    read_health
    if [ "$HEALTH_VERSION" = "$want" ] && [ "$HEALTH_OK" = "true" ]; then
      return 0
    fi
    if [ "$HEALTH_VERSION" = "$want" ] && discord_only; then
      steady=$((steady + 1))
    else
      steady=0
    fi
    printf "    http %s  healthy=%-5s version=%s\n" "$HEALTH_CODE" "$HEALTH_OK" "$HEALTH_VERSION" ||
      true
    sleep 5
  done
  if [ "$steady" -ge "$STEADY_READS" ]; then
    return 3
  fi
  return 1
}

# Whether the proxy forwards a route that is not `/health`.
#
# `verify` above proves the app is up and that ONE path reaches it. That is not the same claim: an
# allowlist that forwards `/health` and nothing else passes it forever, which is exactly what
# happened to `/oauth/*`. Every layer reported success — the pull, the compose up, even a manual
# `caddy reload` — over a config that was never live, and this was the check that could have said
# so and did not.
#
# A 404 is the tell, because it is what the Caddyfile's catch-all answers. Anything else means the
# request reached the app, including the 400 this path gives when it is opened with no parameters
# and the 500 a deployment with no OAuth configured gives. Which of those it is, is the app's
# business rather than this script's.
proxy_reaches() {
  local code
  code="$(curl -sS -o /dev/null -w "%{http_code}" --max-time 10 "https://${HOSTNAME_VALUE}$1" \
    2>/dev/null || echo 000)"
  [ "$code" != "404" ] && [ "$code" != "000" ]
}

# ---------------------------------------------------------------------------------------------
# The steps, from wherever the run is: from the start, or from where a stopped run got to.

leased_now() {
  compose exec -T db psql -qtAX -U "$PG_USER" -d "$PG_DB" \
    -c "SELECT count(*) FROM webhook_events WHERE status = 'PROCESSING' AND locked_until > now();" \
    2>/dev/null | tr -d "[:space:]"
}

# Wait for the queue to go quiet.
#
# A worker killed in the middle of a delivery leaves whatever it has leased sitting in PROCESSING
# until worker_lease_seconds (900) lapses: that delivery, every later one about the same item, and
# up to fifteen minutes of mirroring that silently does not happen. Waiting up to two minutes for
# the work in hand to drain is how that bill is avoided, and there is no other way to avoid it. Fails, with the count in STILL_LEASED, if it does not drain and --force was not
# given.
STILL_LEASED=""
wait_for_quiet() {
  local n deadline
  [ "$SKIP_QUIET" -eq 0 ] || return 0
  say "Waiting for deliveries in flight"
  deadline=$(($(date +%s) + QUIET_WAIT_SECONDS))
  while :; do
    n="$(leased_now || echo "?")"
    if [ "$n" = "0" ]; then
      info "queue is quiet"
      return 0
    fi
    if [ -z "$n" ] || [ "$n" = "?" ]; then
      info "cannot read the queue; carrying on"
      return 0
    fi
    if [ "$(date +%s)" -ge "$deadline" ]; then
      if [ "$FORCE" -eq 1 ]; then
        info "$n still leased; --force given, carrying on"
        return 0
      fi
      STILL_LEASED="$n"
      return 1
    fi
    info "$n leased, waiting"
    sleep 5
  done
}

carry_on() {
  local resumed_before_swap=0
  # A run picked up again after its wait for the queue and before its swap: the queue it saw quiet
  # may be busy again by now, however long ago that was.
  if at_least pin && ! at_least swap; then
    resumed_before_swap=1
  fi
  if ! at_least pin; then
    # The stack files move to the target commit before anything runs, so compose.prod.yaml, the
    # Caddyfile and this script are all that commit's.
    #
    # Even when HEAD is already there: a put-back checkout that was stopped partway (a failed
    # pull's, below) has moved some files back and HEAD not yet, since git moves HEAD last.
    # move_clone sets the files right, and does nothing when they already are.
    if [ "$(git rev-parse HEAD)" != "$TARGET_COMMIT" ]; then
      say "Checking out $TARGET_COMMIT"
    fi
    move_clone "$TARGET_COMMIT" ||
      undo_before_pin "the checkout of $TARGET_COMMIT failed. Nothing has been changed."
    hand_over_if_newer

    # Pull before stopping anything. A pull that fails has cost nothing. The workers run the same
    # image, and are not named here because an older compose.prod.yaml has no such service.
    say "Pulling ${IMAGE}:${TARGET_TAG}"
    SHANNON_IMAGE_TAG="$TARGET_TAG" compose pull app migrate ||
      undo_before_pin "pull failed. Nothing has been changed."

    wait_for_quiet ||
      undo_before_pin "$STILL_LEASED deliveries are still leased after ${QUIET_WAIT_SECONDS}s.
    Replacing the container now strands them for up to fifteen minutes. Wait and run this again,
    or pass --force to accept that. Nothing has been changed."
  fi

  # Pin the tag, migrate, then swap. Until the swap, a resume does the pin again: every write in it
  # is of a recorded value, and a run stopped while a failed migration was being put back
  # (migrate_failed) has already moved the clone and both tags back to where they were.
  if ! at_least swap; then
    advance pin
    move_clone "$TARGET_COMMIT" || die "could not check $TARGET_COMMIT out again"
    # Not over the tag --rollback goes back to with the build being deployed itself, as a --force
    # redeploy of the running commit would: that would leave --rollback nowhere else to go.
    if [ "$ROLLBACK_TAG" != "$TARGET_TAG" ]; then
      write_previous_tag "$ROLLBACK_TAG"
    fi
    write_tag "$TARGET_TAG"
    advance migrate
    say "Migrating"
    compose run --rm migrate || migrate_failed
  fi

  if [ "$resumed_before_swap" -eq 1 ] && ! wait_for_quiet; then
    tell <<EOF

    $STILL_LEASED deliveries are still leased after ${QUIET_WAIT_SECONDS}s, and replacing the
    container now strands them for up to fifteen minutes. Nothing has been replaced: the old build
    still runs. Run this again in a few minutes:
        $RUN_DIR/deploy.sh --resume
    or undo the deploy:
        $RUN_DIR/deploy.sh --abort
EOF
    keep_state_and_exit 2
  fi
  advance swap
  write_tag "$TARGET_TAG"
  say "Starting $TARGET_COMMIT"
  start_build "$TARGET_COMMIT" ||
    info "compose up reported an error; the verification below decides"

  # Caddy is recreated by hand, every time, because nothing else will do it.
  #
  # The Caddyfile is versioned and arrives with the checkout above, and `compose up -d` leaves the
  # container alone: the image is the same and the mount is the same, and a bind-mounted file's
  # CONTENTS changing is not a change to a container's config. That is the same rule that makes
  # the app restart — a moved tag string IS a config change — working the other way round.
  #
  # Worse than stale, and this is the part that cost days: Docker binds a single file by inode,
  # and `git checkout` replaces the file rather than editing it. So after a pull the container is
  # still reading the old, now-unlinked inode. `caddy reload` does not help and reports success
  # anyway, because it re-reads a path inside the container that no longer tracks the host.
  # Recreating is what re-resolves the mount.
  #
  # Unconditional rather than only when the file changed. Comparing would mean asking the
  # container what it can see, which is the thing in question, and this costs a few seconds in the
  # middle of a deploy that is already restarting the app. The certificates are in a named volume,
  # so nothing is re-requested from Let's Encrypt.
  compose up -d --force-recreate caddy ||
    info "could not recreate caddy; a proxy rule shipped in this commit may not be live"

  advance verify
  say "Verifying"
  VERIFIED=0
  verify "$TARGET_COMMIT" "$VERIFY_TIMEOUT_SECONDS" || VERIFIED=$?
  # Waiting on Discord counts as deployed unless the running build was connected at the start. If
  # it was, a new one that never connects is taken to be at fault: a gateway outage starting
  # within these few minutes is rarer than a build that cannot connect, and a rollback leaves a
  # build running either way. If no build was seen connected, nothing says the new one is at fault.
  if [ "$VERIFIED" -eq 0 ] ||
    { [ "$VERIFIED" -eq 3 ] && [ "$DISCORD_AT_START" != "connected" ]; }; then
    deployed
  fi
  failed_to_verify
}

deployed() {
  local before back proxy=0
  # Both asked before the run is released, because they take time: a stop during them leaves the
  # run at verify, for --resume to verify again, rather than gone with no word of how it ended.
  # The deploy is done whatever it says.
  if proxy_reaches /oauth/github/callback; then
    proxy=1
  fi
  check_workers "$TARGET_COMMIT"
  start_monitoring
  release_run "$VERIFIED"
  if [ "$proxy" -eq 1 ]; then
    say "Deployed $TARGET_COMMIT"
  else
    say "Deployed $TARGET_COMMIT, but the proxy is not forwarding everything"
    info "https://${HOSTNAME_VALUE}/oauth/github/callback answered 404, which is Caddy's"
    info "catch-all rather than this bot. Every one-time link - /link, /register, /unregister"
    info "and /board - goes through /oauth/*, so all of them are broken until it is fixed. Check"
    info "the Caddyfile has a handle block for it and recreate the container:"
    info "    docker compose -f $COMPOSE_FILE up -d --force-recreate caddy"
  fi
  info "$HEALTH_BODY"
  if [ "$VERIFIED" -eq 3 ]; then
    # Not rolled back: the old build was waiting on Discord just the same, and a rollback swaps a
    # working build for another one for nothing.
    if [ "$DISCORD_AT_START" = "down" ]; then
      before="as the build before it was not when this deploy started"
    else
      before="and no build was seen connected when this deploy started, so nothing says it is at
    fault"
    fi
    if [[ $RUNNING_BEFORE =~ ^[0-9a-f]{40}$ ]]; then
      back="Go back with './scripts/deploy.sh --rollback --without-discord': without the flag
    the script refuses while the running build is not connected."
    else
      back="No build answered before it, so there is none to go back to: fix it in a new
    commit, or deploy a known-good one by name, with --without-discord."
    fi
    tell <<EOF

    $TARGET_COMMIT is running, but it is not connected to Discord yet, $before. It has reached
    its database and run its worker steadily, without stopping, so it is waiting on Discord.
    Nothing was rolled back.

    It connects by itself once Discord's gateway is back: check https://discordstatus.com. If
    Discord is fine and it still does not connect, it is at fault. $back
EOF
    tell_missing_workers
    exit 3
  fi
  tell_missing_workers
  exit 0
}

# It did not come up. Put the previous image back.
failed_to_verify() {
  say "FAILED to verify $TARGET_COMMIT"
  if [ "$VERIFIED" -eq 3 ]; then
    info "it reaches its database and runs its worker, but never connected to Discord, though the"
    info "running build was connected when this deploy started; taken to be the build's fault"
  fi
  compose logs --no-color --tail=200 app >"$FAILED_LOG" 2>&1 || true
  info "app logs saved to $FAILED_LOG; last lines:"
  compose logs --no-color --tail=40 app 2>&1 | sed "s/^/    /" || true
  if [ "$WORKERS" -gt 0 ] && has_workers "$TARGET_COMMIT"; then
    compose logs --no-color --tail=200 worker >>"$FAILED_LOG" 2>&1 || true
    info "the worker processes' logs are in that file too, below the app's"
  fi

  # Rolling back needs somewhere to roll back TO. A first install, or a deploy attempted while the
  # bot was already down, has no known-good commit: /health reported no version, so the only tag
  # available is whatever .env happened to say, and putting that back would be a guess dressed up
  # as a recovery. Say so instead and stop, with the logs already saved.
  if ! printf "%s" "$RUNNING_BEFORE" | grep -Eq "^[0-9a-f]{40}$"; then
    tell <<EOF

    NOT ROLLING BACK: nothing was running before this, so there is no build to go back to.
    /health reported '$RUNNING_BEFORE' when this started.

    .env is pinned to $TARGET_TAG and the stack has been left as it is, so the logs above are
    the live ones. Read $FAILED_LOG, fix it, and run this again.
EOF
    finish 2
  fi

  # The old build can only come back if it can start on this database. If the deploy applied a
  # migration the old commit has no file for, the old image's migrate step stops with "Can't
  # locate revision", compose leaves app created and never started, and the bot is down with
  # nothing running at all: worse than the build that just failed its check, which is at least
  # up. So that rollback is not attempted. migrate succeeded a moment ago, so if the database
  # cannot be read its revision is the target's newest.
  ROLLBACK_REVISION="$(db_revision)"
  [ -n "$ROLLBACK_REVISION" ] || ROLLBACK_REVISION="$(newest_revision "$TARGET_COMMIT")"
  if ! has_commit "$RUNNING_BEFORE"; then
    tell <<EOF

    NOT ROLLING BACK: $RUNNING_BEFORE is not in the clone, so whether it can start on this
    database cannot be checked, and a build that cannot start would leave no app running at all.

    $TARGET_COMMIT has been left running, and .env and the clone stay on it. Read $FAILED_LOG.
    Fetch the old commit and run './scripts/deploy.sh $RUNNING_BEFORE', or fix forward.
EOF
    finish 2
  fi
  if [ -n "$ROLLBACK_REVISION" ] && ! has_revision "$RUNNING_BEFORE" "$ROLLBACK_REVISION"; then
    tell <<EOF

    NOT ROLLING BACK: the database is at revision $ROLLBACK_REVISION, which $RUNNING_BEFORE
    does not have. Its migrate step would stop with "Can't locate revision", and compose would
    leave no app running at all.

    $TARGET_COMMIT has been left running, and .env and the clone stay on it, so the logs above
    are the live ones. Read $FAILED_LOG. Then either fix it in a new commit and deploy that, or
    go back by hand with a schema downgrade: docs/recovery.md, "The database is ahead of the
    code".
EOF
    finish 2
  fi

  # Recorded before anything is rolled back: a --resume from here finishes the rollback, and does
  # not ask the questions above again. Once .env is back on the old tag, a "no" from them would
  # say ".env and the clone stay on it", which would no longer be true.
  ST_back=rollback
  ST_verified="$VERIFIED"
  state_write
  do_rollback
}

do_rollback() {
  local rolled_back=0
  if [ -z "${ROLLBACK_REVISION:-}" ]; then
    ROLLBACK_REVISION="$(db_revision)"
    [ -n "$ROLLBACK_REVISION" ] || ROLLBACK_REVISION="$(newest_revision "$TARGET_COMMIT")"
  fi
  say "Rolling back to $ROLLBACK_TAG"
  write_tag "$ROLLBACK_TAG"
  SHANNON_IMAGE_TAG="$ROLLBACK_TAG" start_build "$RUNNING_BEFORE" || true

  verify "$RUNNING_BEFORE" "$ROLLBACK_TIMEOUT_SECONDS" || rolled_back=$?
  [ "$rolled_back" -eq 1 ] || check_workers "$RUNNING_BEFORE"
  if [ "$rolled_back" -eq 3 ]; then
    if [ "$VERIFIED" -eq 3 ]; then
      # Both waited on Discord, steadily, after the old one had been connected at the start.
      tell <<EOF

    Rolled back to $ROLLBACK_TAG, which is not connected to Discord either: Discord or the
    network went down during this deploy, so $TARGET_COMMIT may not be at fault. Both connect by
    themselves once Discord is back: check https://discordstatus.com. When $ROLLBACK_TAG answers
    healthy, deploy $TARGET_COMMIT again.

    The database is at revision ${ROLLBACK_REVISION:-unknown}, which $RUNNING_BEFORE has.
EOF
    elif [ "$DISCORD_AT_START" != "connected" ]; then
      # It was not seen connected at the start either, so this says nothing new about Discord: the
      # old build may be the one that cannot connect.
      tell <<EOF

    Rolled back to $ROLLBACK_TAG. It reaches its database and runs its worker, but it is not
    connected to Discord, as it was not when this deploy started. If
    https://discordstatus.com shows Discord down, it connects by itself once Discord is back. If
    Discord is up, $ROLLBACK_TAG cannot connect either: fix forward, or deploy a known-good commit
    by name, with --without-discord.

    The database is at revision ${ROLLBACK_REVISION:-unknown}, which $RUNNING_BEFORE has. Read
    $FAILED_LOG for why $TARGET_COMMIT failed.
EOF
    else
      tell <<EOF

    Rolled back to $ROLLBACK_TAG. It reaches its database and runs its worker, but it is not
    connected to Discord either, so Discord or the network is down as well. It connects by itself
    once Discord is back: check https://discordstatus.com.

    The database is at revision ${ROLLBACK_REVISION:-unknown}, which $RUNNING_BEFORE has. Read
    $FAILED_LOG for why $TARGET_COMMIT failed.
EOF
    fi
    finish 1
  fi
  if [ "$rolled_back" -eq 0 ]; then
    tell <<EOF

    Rolled back to $ROLLBACK_TAG and it is answering healthy.

    The database is at revision ${ROLLBACK_REVISION:-unknown}, which $RUNNING_BEFORE has, so the
    old build runs on a schema it knows. Nothing was downgraded. Read $FAILED_LOG for why
    $TARGET_COMMIT failed.
EOF
    finish 1
  fi

  tell <<EOF

    ROLLBACK ALSO FAILED. The bot is down.

    On the box, in $STACK_DIR:
      docker compose -f $COMPOSE_FILE ps
      docker compose -f $COMPOSE_FILE logs --tail=200 app
      docker compose -f $COMPOSE_FILE logs --tail=50 db

    .env is pinned to $ROLLBACK_TAG. Fix what the logs say, then:
      docker compose -f $COMPOSE_FILE up -d
EOF
  finish 2
}

# ---------------------------------------------------------------------------------------------
# A stopped run, finished or undone.

if [ "$MODE" != new ]; then
  adopt_run
  if [ "$MODE" = abort ] || [ "$ST_back" = abort ]; then
    do_abort
  fi
  if [ "$ST_back" = rollback ]; then
    say "Finishing the rollback the deploy of $TARGET_COMMIT had begun"
    do_rollback
  fi
  say "Carrying on with the deploy of $TARGET_COMMIT, from: $ST_step"
  carry_on
fi

# ---------------------------------------------------------------------------------------------
# A new run. Everything up to its record is read-only.

if [ -n "${SHANNON_DEPLOY_REEXEC:-}" ]; then
  info "an older copy of deploy.sh started this deploy and checked out the commit; what it said"
  info "went to its terminal only"
fi

say "Reading $HEALTH_URL"
read_health
RUNNING_BEFORE="$HEALTH_VERSION"
info "http $HEALTH_CODE  healthy=$HEALTH_OK  version=$RUNNING_BEFORE  tag in .env=$CURRENT_TAG"

# Discord, asked before anything changes, by the copy that starts the run. Its answer is one of
# connected (the running build has its gateway), down (it reaches its database and runs its
# worker, but has no gateway) or unknown (nothing answered, or more than Discord is wrong). It
# goes into the run's record, so a --resume never asks again, and an older copy that re-runs this
# one after its checkout hands it over in SHANNON_DEPLOY_DISCORD_AT_START: an environment
# variable, since an older copy rejects options it does not know. Asking again there could catch
# the running build between two gateway sessions and change the answer halfway through a run.
#
# A re-run copy without that answer was started by a copy from before #323, which asked nothing,
# so it asks itself, with the clone already moved but nothing else changed.
case "${SHANNON_DEPLOY_REEXEC:+${SHANNON_DEPLOY_DISCORD_AT_START:-}}" in
connected | down | unknown)
  DISCORD_AT_START="$SHANNON_DEPLOY_DISCORD_AT_START"
  ;;
*)
  DISCORD_AT_START=unknown
  if [ "$HEALTH_BOT" = "true" ]; then
    DISCORD_AT_START=connected
  elif discord_only; then
    DISCORD_AT_START=down
  fi

  UNCHANGED="Nothing has been changed."
  ANYWAY="or pass --without-discord to deploy anyway."
  if [ -n "${SHANNON_DEPLOY_REEXEC:-}" ]; then
    # The older copy takes no --without-discord, so the flag works only from the copy now in the
    # clone, before the clone is put back.
    here="$(git rev-parse HEAD)"
    UNCHANGED="The older copy of this script that started the run did not check this, and has
      already moved the clone to $here; .env and the running build have not changed. Until you
      deploy, put the stack files back:
          git -C $STACK_DIR checkout --detach $(put_back_commit)"
    ANYWAY="or, to deploy anyway, run './scripts/deploy.sh $here --without-discord' now, before
      putting anything back: the copy now in the clone takes the flag, the older one does not."
  fi

  # First whether a build started now could log in at all. discord.py retries the gateway for
  # ever, but not its login: a new process that cannot reach Discord's API stops at once and
  # restarts in a loop, and so would the old image a rollback starts, which leaves no bot at all.
  # No flag overrides this, since no build could start. Skipped where .env has no bot token: such
  # a deployment never logs in.
  if grep -Eq "^SHANNON_DISCORD_TOKEN=[^[:space:]]" "$ENV_FILE"; then
    DISCORD_API_CODE="$(curl -sS -o /dev/null -w "%{http_code}" --max-time 10 "$DISCORD_API_URL" \
      2>/dev/null)" || true
    if [ "$DISCORD_API_CODE" != "200" ]; then
      die "Discord's API does not answer from this box: $DISCORD_API_URL gave
      http ${DISCORD_API_CODE:-000}. A build started now could not log in: it would stop and
      restart in a loop, and so would the old one a rollback starts. Check
      https://discordstatus.com and the box's network, and deploy once it answers.
      $UNCHANGED"
    fi
  fi

  # Then whether the running build is connected. While Discord's gateway is down no build can
  # pass the check below, so a deploy started now is one nobody can confirm. With
  # --without-discord it goes ahead, and a new build that then waits on Discord the same way is
  # kept (exit 3).
  if [ "$DISCORD_AT_START" = "down" ]; then
    if [ "$WITHOUT_DISCORD" -eq 1 ]; then
      info "Discord is not connected; --without-discord given, carrying on"
    else
      die "the running build reaches its database and runs its worker, but is not connected to
      Discord. A deploy now could not be confirmed: the new build would wait on Discord too.
      Check https://discordstatus.com and deploy once Discord is back, $ANYWAY
      $UNCHANGED"
    fi
  fi
  ;;
esac

# What a refusal from here to the run's record says of the box. Nothing, for a run started here.
# A run an older copy of this script handed over after its own checkout has moved the clone, and
# nothing puts it back until a record exists, so the refusal says what to put back. Checks that
# copy passed can still fail here: a fetch or the registry can fail the second time.
NOTHING_CHANGED="Nothing has been changed."
if [ -n "${SHANNON_DEPLOY_REEXEC:-}" ]; then
  NOTHING_CHANGED="The older copy of this script that started the run has already moved the clone
    to $(git rev-parse HEAD); .env and the running build have not changed. Until you deploy, put
    the stack files back:
        git -C $STACK_DIR checkout --detach $(put_back_commit)"
fi

# Where to go back to, worked out from what is ACTUALLY running rather than from what .env says.
# The two differ in the case that matters most: on a box still on the moving edge tag, .env says
# `edge` and edge has already moved to the build about to be deployed, so restoring the .env value
# would roll back to the thing being rolled back from. What /health reports is a commit, and
# sha-<commit> names exactly one build for ever.
if printf "%s" "$RUNNING_BEFORE" | grep -Eq "^[0-9a-f]{40}$"; then
  ROLLBACK_TAG="sha-${RUNNING_BEFORE}"
else
  # Nothing is running, or it is a hand-built image reporting `unknown`. There is no known-good
  # build to name, so the .env value is the only answer available and it may be a moving tag.
  ROLLBACK_TAG="$CURRENT_TAG"
  info "no commit from /health; rollback would restore the tag '$CURRENT_TAG', which may move"
fi

# ---------------------------------------------------------------------------------------------
# Work out the commit to deploy.

say "Fetching $REMOTE"
git fetch --quiet --prune "$REMOTE" ||
  die "git fetch failed; the box cannot reach GitHub. $NOTHING_CHANGED"

if [ "$DO_ROLLBACK" -eq 1 ]; then
  PREVIOUS_TAG="$(cat .deploy-previous-tag 2>/dev/null || true)"
  [ -n "$PREVIOUS_TAG" ] ||
    die "no .deploy-previous-tag from an earlier deploy; name the commit to go back to instead.
    $NOTHING_CHANGED"
  case "$PREVIOUS_TAG" in
    sha-*) TARGET_COMMIT="${PREVIOUS_TAG#sha-}" ;;
    *) die "the previous tag is '$PREVIOUS_TAG', which moves and does not name a build.
    Pick the commit you want from 'git log' and pass it instead. $NOTHING_CHANGED" ;;
  esac
  info "rolling back to $PREVIOUS_TAG"
else
  TARGET_COMMIT="$(git rev-parse --verify "${TARGET_REF}^{commit}" 2>/dev/null || true)"
  [ -n "$TARGET_COMMIT" ] || die "cannot resolve '$TARGET_REF' to a commit. $NOTHING_CHANGED"
fi
TARGET_TAG="sha-${TARGET_COMMIT}"
FAILED_LOG="$LOG_DIR/shannon-failed-${TARGET_COMMIT}.log"

info "target  $TARGET_COMMIT"
info "running $RUNNING_BEFORE"

if [ "$RUNNING_BEFORE" = "$TARGET_COMMIT" ] && [ "$HEALTH_OK" = "true" ] && [ "$FORCE" -eq 0 ]; then
  say "Already running $TARGET_COMMIT and healthy. Nothing to do."
  exit 0
fi
# The same while Discord is down: deploying it again changes nothing, and would write it over the
# tag --rollback goes back to.
if [ "$RUNNING_BEFORE" = "$TARGET_COMMIT" ] && [ "$DISCORD_AT_START" = "down" ] &&
  [ "$FORCE" -eq 0 ]; then
  die "$TARGET_COMMIT is already running, and only waiting on Discord: it connects by itself
    once Discord is back. A deploy of the same image would not even restart it; to restart it
    anyway, run 'docker compose -f $COMPOSE_FILE up -d --force-recreate app'.
    $NOTHING_CHANGED"
fi

# Whether the target can start on this database at all. It cannot when the database is past it:
# going back across a migration, by --rollback or by naming an older commit, or deploying main
# after a commit that added a migration was reverted. Its migrate step would stop with "Can't
# locate revision". Asked here, before the registry and the checkout, because this is the last
# point at which the answer costs nothing: the clone has not moved and .env is untouched.
#
# When the database cannot be read (db stopped), the running build stands in for it: it runs on
# this database, so the database is at least at that build's newest revision. migrate would start
# db and find out anyway, but only after the checkout.
say "Checking the database's revision"
has_commit "$TARGET_COMMIT" ||
  die "the clone does not have $TARGET_COMMIT, so it cannot be deployed. $NOTHING_CHANGED"
git cat-file -e "$TARGET_COMMIT:$COMPOSE_FILE" 2>/dev/null ||
  die "$TARGET_COMMIT has no $COMPOSE_FILE, so it cannot be deployed. $NOTHING_CHANGED"
DB_REVISION="$(db_revision)"
REVISION_FROM="the database is at"
if [ -z "$DB_REVISION" ] && [[ $RUNNING_BEFORE =~ ^[0-9a-f]{40}$ ]] &&
  has_commit "$RUNNING_BEFORE"; then
  DB_REVISION="$(newest_revision "$RUNNING_BEFORE")"
  REVISION_FROM="the database cannot be read, and the running build is at"
fi
if [ -z "$DB_REVISION" ]; then
  info "cannot read the database's revision; carrying on"
elif has_revision "$TARGET_COMMIT" "$DB_REVISION"; then
  info "$REVISION_FROM $DB_REVISION, which the target has"
elif [ -z "${SHANNON_DEPLOY_REEXEC:-}" ]; then
  die "$REVISION_FROM revision $DB_REVISION, which $TARGET_COMMIT does not have.
    Its migrate step would stop with \"Can't locate revision\". Going back across a migration
    needs a schema downgrade first: docs/recovery.md, \"The database is ahead of the code\".
    Nothing has been changed."
else
  # This copy was handed the run after the checkout, by a copy of this script from before this
  # check existed: any run started while the clone is on such a commit, the first deploy after the
  # box updates among them. That copy checked out the target without asking, so the clone has
  # moved, while .env and the running build have not. Saying "nothing has been changed" here would
  # be false, so this says what to put back.
  back="$(put_back_commit)"
  die "$REVISION_FROM revision $DB_REVISION, which $TARGET_COMMIT does not have.
    Its migrate step would stop with \"Can't locate revision\". Going back across a migration
    needs a schema downgrade first: docs/recovery.md, \"The database is ahead of the code\".

    The copy of deploy.sh that started this run is older than this check, so it has already
    moved the clone to $TARGET_COMMIT. .env and the running build have not changed. Put the
    stack files back:
        git -C $STACK_DIR checkout --detach $back"
fi

# The check that turns the most common failure into a sentence instead of a mystery. No image for
# this commit means CI has not finished, or CI was red and never published. Neither is a reason to
# touch a running bot.
say "Checking the registry for $TARGET_TAG"
if ! docker manifest inspect "${IMAGE}:${TARGET_TAG}" >/dev/null 2>&1; then
  die "no image ${IMAGE}:${TARGET_TAG}.
    Either CI has not published this commit yet, CI failed and never published it, or the GHCR
    token in root's docker config has expired: 'docker login ghcr.io' rules the last one out.
    $NOTHING_CHANGED"
fi

if [ "$(git rev-parse HEAD)" != "$TARGET_COMMIT" ]; then
  # Which of the dirty files this checkout would actually tread on. git already refuses over
  # these, in its own words — "Your local changes would be overwritten by checkout" — which
  # names the file and not one thing about why a deploy box has a modified file at all.
  #
  # The one that has happened: the setup runbook said `chmod +x scripts/deploy.sh` while git
  # carried this file at 100644, so the exec bit was an uncommitted modification for as long as
  # the box existed. It cost nothing for months, because git only refuses over a dirty path the
  # target actually changes and no deploy had ever changed this script. The first one that did
  # stopped here, halfway through a deploy, with git's sentence and nothing to act on.
  #
  # Intersected with what the checkout rewrites rather than run over the whole tree, so this is
  # git's own rule with a better sentence on it. A dirty file the target does not touch has
  # never blocked a deploy, and a deploy is not the moment to start policing it.
  #
  # Every path the checkout writes or removes, each by its own name: with rename detection, a
  # renamed file is listed by its new name only, and an edit at its old one would be missed. And
  # the untracked files among them, which a diff never lists and the checkout would overwrite.
  dirty="$(git diff --no-renames --name-only HEAD)"
  blocking="$(printf "%s\n%s\n" "$dirty" "$(git ls-files --others --exclude-standard)" |
    grep -Fxf <(git diff --no-renames --name-only HEAD "$TARGET_COMMIT") || true)"
  if [ -n "$blocking" ]; then
    die "the clone in $STACK_DIR has local changes to files this deploy rewrites:

$(printf "%s\n" "$blocking" | sed "s/^/      /")

    The checkout would overwrite them, so git refuses and so does this.

    Read them before deciding:
        git -C $STACK_DIR diff
    A mode line and no hunks is the exec bit, which is safe to discard. Anything else is
    something a person typed on this box, and the box is the only place it exists. A file
    'git -C $STACK_DIR status' lists as untracked was put there by a person too: move it away.

    Discard the box's copy and run this again:
        git -C $STACK_DIR checkout -- .

    $NOTHING_CHANGED"
  fi

  # Everything else the box has changed, which this checkout leaves alone and which git would
  # therefore never mention. Said out loud anyway, because the file it matters for is the
  # Caddyfile: it is bind-mounted, caddy is force-recreated a few steps below, and an edit made
  # to it during an incident goes live at that moment without appearing in any deploy's output.
  # One line here is cheaper than working out a year later where a rule nobody wrote came from.
  if [ -n "$dirty" ]; then
    info "changed in the clone, though not in this deploy's way:" \
      "$(printf "%s" "$dirty" | tr "\n" " ")"
  fi
fi

# From here on the run changes things, so from here on it keeps a record of how far it got.
state_create
carry_on
