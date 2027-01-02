# Recovering Shannon

This is the runbook for when the bot is broken, gone or compromised. It is written for a second
operator: somebody who knows Linux, Docker and running a Discord server, and did not write the code.

Find your scenario in [section 5](#5-scenarios) and follow its steps in order. Every step is marked
**[auto]** if a script or the bot does it, or **[manual]** if you do. Sections 1 to 4 are the
background those steps rely on. Read them once, before you need them.

Issue #213 asked for this runbook. Backups are issue #211, and checking that they restore is #212.
**Neither exists yet**, so this runbook says what each scenario costs today, without a backup, and
what it will cost once #211 lands. The places #211 fills in are marked **(#211)**.

## Contents

1. [Targets](#1-targets)
2. [What recovery needs](#2-what-recovery-needs)
3. [How to reach things](#3-how-to-reach-things)
4. [What each table holds and how to get it back](#4-what-each-table-holds-and-how-to-get-it-back)
5. [Scenarios](#5-scenarios)
6. [Restoring a dump](#6-restoring-a-dump)
7. [Rebuilding without a dump](#7-rebuilding-without-a-dump)
8. [Replaying missed deliveries](#8-replaying-missed-deliveries)
9. [After any recovery](#9-after-any-recovery)
10. [Known traps](#10-known-traps)

## 1. Targets

| Target | Value | Meaning |
| --- | --- | --- |
| **RPO** (recovery point objective) | **24 hours** | A recovery may lose at most the last 24 hours of what only the database knows. |
| **RTO** (recovery time objective) | **4 hours** | From deciding to recover to `/health` answering healthy, at most 4 hours. |

Why these numbers suit Shannon:

- **One server and one maintainer.** Four hours is a working morning for one person, including
  rebuilding a host from nothing. Anything shorter needs somebody on call, and this project has
  nobody on call.
- **Most of what the bot shows comes back from GitHub.** Open pull requests, issues and board
  cards get their threads back with `/refresh`, and GitHub stays the record of the work itself.
  What a day of loss really costs is what only the database knows: who linked which GitHub
  account, `/status` choices, mutes, team links, reminders and channel choices. Losing one day of
  those is a nuisance. Losing all of them is a rebuild in every server.
- **A daily dump is cheap.** The database is small, and one encrypted dump a day off the server
  meets a 24-hour RPO without a standby database.

**Today, without #211, there is no RPO.** The database exists only in the `shannon-pgdata` volume
on the server, and the secrets only in `/opt/shannon/.env` on the same server. If that disk is lost,
everything in the "not rebuildable" rows of [section 4](#4-what-each-table-holds-and-how-to-get-it-back)
is lost with it, and every Discord server has to set the bot up again
([section 7](#7-rebuilding-without-a-dump)). The RTO target still holds for getting the bot
running again. It does not cover the people in each server redoing their setup.

## 2. What recovery needs

None of this is in the repository. Each item must come from the operator's own records, kept
somewhere that is **not** the server. Check this list now, while nothing is broken.

| Item | Where it comes from | Lost means |
| --- | --- | --- |
| **`/opt/shannon/.env`** | Written by hand from `.env.example` when the server was set up. It holds every secret below, and every setting the server changed from its default. It is never in git. | **Keep a copy of the whole file**, not only the secrets. It also holds choices no provider can give back: the role names (`SHANNON_ROLE_*`), `SHANNON_REQUIRE_PROVED_LINKS`, `SHANNON_GITHUB_ACCESS_GRANTS_TIERS`, `SHANNON_CAPTURE_DISCORD_MESSAGES`, `SHANNON_POLL_BOARDS`, and `POSTGRES_DB` if it is not `shannon`. Written from `.env.example` instead, the defaults apply, and a server with its own role names refuses every gated command. If the containers still exist, every value can be read back from them ([scenario C](#c-something-was-deleted-by-accident)). |
| GitHub App client id (`SHANNON_GITHUB_APP_CLIENT_ID`) | GitHub App settings → *General* → *Client ID*. Not secret. | Copy it again. |
| GitHub App private key (`.pem`, in `.env` as `SHANNON_GITHUB_APP_PRIVATE_KEY`) | GitHub App settings → *Private keys* → *Generate a private key*. | Generate a new one. Nothing stored depends on the old one. |
| GitHub App client secret (`SHANNON_GITHUB_APP_CLIENT_SECRET`) | GitHub App settings → *Client secrets*. | Generate a new one. `/link`, `/register` and `/unregister` refuse without it. |
| GitHub App webhook secret (`SHANNON_GITHUB_APP_WEBHOOK_SECRET`) | Made locally (`openssl rand -hex 32`) and pasted into the App's *Webhook secret* field. | Make a new one and set it in both places. |
| Discord bot token (`SHANNON_DISCORD_TOKEN`) | Discord Developer Portal → the application → *Bot* → *Reset Token*. | Reset it. Nothing stored depends on it. |
| Discord client id and secret (`SHANNON_DISCORD_CLIENT_ID`, `SHANNON_DISCORD_CLIENT_SECRET`) | Developer Portal → the same application → *OAuth2*. | Reset the secret. Every one-time link refuses without it. |
| Board OAuth App id and secret (`SHANNON_GITHUB_BOARD_CLIENT_ID`, `SHANNON_GITHUB_BOARD_CLIENT_SECRET`) | Only if boards are used. A separate classic OAuth App: GitHub → *Settings* → *Developer settings* → *OAuth Apps*. | Generate a new secret. |
| **Board credential key** (`SHANNON_BOARD_CREDENTIAL_KEY`) | Made locally ([INSTALLATION.md](../INSTALLATION.md) section 3). It is the only encryption key in the schema. | **Cannot be issued again.** Every stored board authorisation becomes unreadable, and each person who linked a board must run `/board authorise` again. |
| Postgres user and password (`POSTGRES_USER`, `POSTGRES_PASSWORD`) | Made locally. Letters and digits only. | If the volume survives, you need the values the database has **now**: the user it was created with, and the password last set. Postgres keeps those, not what `.env` says. After rotating the password ([scenario E](#e-a-credential-leaked)), update your off-server copy. |
| `SHANNON_HOSTNAME`, `ACME_EMAIL`, `SHANNON_PUBLIC_BASE_URL` | Not secret. The domain the bot answers on. | Write them again. |
| Root SSH access to the server | Your hosting provider. | Recover it through the provider's console. |
| The DNS record for the domain | Your DNS provider. | You cannot move the bot to a new server without it. |
| GHCR login | Not needed to pull: the image package `ghcr.io/canon-regularis/shannon-bot` is public (checked for #213). [INSTALLATION.md](../INSTALLATION.md) still has a `docker login ghcr.io` step, which does no harm. | Nothing. But if deploys stop with `no image` and a login is saved on the server, that login may have expired: run `docker logout ghcr.io` as root, or log in again. |
| Owner access to the GitHub App, the board OAuth App and the Discord application | The accounts that created them. | Without it you cannot rotate their secrets or change their URLs. |
| `SHANNON_HEALTH_URL` repository secret | GitHub repository → *Settings* → *Secrets and variables* → *Actions*. Read by the hourly deploy check. | Set it again. Change it if the hostname changes. |

Also worth knowing before a rebuild:

- **The stack directory must be named `shannon`.** Compose names the volumes after the directory, so
  a clone in any other directory starts an empty Postgres beside the real one. `deploy.sh` refuses
  to run anywhere else. The path can be changed with `SHANNON_STACK_DIR`, the name cannot.
- **Commit images are amd64 only.** `deploy.sh` deploys `sha-<commit>` images, and those are built
  only for `linux/amd64`. A replacement server must be amd64. `linux/arm64` images exist only for
  `v*` release tags.
- **Certificates live in the `caddy-data` volume.** A new server has none, so Caddy asks Let's
  Encrypt for a new one on its first start. Let's Encrypt limits how many identical certificates
  it issues per week ([rate limits](https://letsencrypt.org/docs/rate-limits/)), so do not
  delete the `caddy-data` or `caddy-config` volumes again and again while rebuilding.
- **Run one copy only.** Two running copies both connect to Discord and both answer it. On two
  servers each also has a database of its own, and comments then post twice. Stop the old stack
  before starting a new one, even if the old server is only partly alive.

## 3. How to reach things

Everything below runs on the server, as root, in `/opt/shannon`.

```sh
ssh root@<host>
cd /opt/shannon
```

**Never `source .env` in a shell.** Values such as `SHANNON_ROLE_PROJECT_MANAGER=Project Manager`
run `Manager` as a command. To read one value:

```sh
sed -n 's/^POSTGRES_USER=//p' .env
```

**The database** publishes no port. Open `psql` inside its container, where the user and database
names are already set:

```sh
docker compose -f compose.prod.yaml exec db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
```

Every SQL block in this runbook is meant for this prompt: paste it there. To run SQL without the
prompt, pipe it in. SQL with quotes in it cannot go inside the `sh -c '...'` quotes.

```sh
echo "SELECT status, count(*) FROM webhook_events GROUP BY status;" | docker compose -f compose.prod.yaml exec -T db sh -c 'psql -tA -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
```

**Health**, from anywhere:

```sh
curl -s https://<host>/health
```

It answers `healthy`, `database`, `worker`, `bot`, `poller`, `flusher`, `reminders`, `role` and
`version`. `role` is `main` here: the proxy only reaches the main process.
`healthy` is `database AND worker AND bot`, and it answers 503 when that is false. `version` is
the commit running. `/health` proves that the database answers a query and that the tasks are
running. It does **not** prove that the data is right or that the queue is moving
([README](../README.md#what-health-checks)).

**Logs:**

```sh
docker compose -f compose.prod.yaml logs --tail=200 app
docker compose -f compose.prod.yaml logs --tail=200 worker   # the worker processes, if there are any
```

Each line is one JSON object (#216). Put `SHANNON_LOG_FORMAT=text` in `.env` and run
`docker compose -f compose.prod.yaml up -d` for lines that are easier to read. That makes new
containers, and the log so far goes with the old ones. So do not do it while you look into something.

**Follow one delivery.** Take its id from **Recent Deliveries** on the GitHub App's **Advanced**
page, where it is the `X-GitHub-Delivery` header. Every line about it has that id, from the webhook
to what became of it, whichever process wrote it. `sort` puts the lines of both processes in order
of time. The second `grep` leaves out the web server's own line for the request:

```sh
docker compose -f compose.prod.yaml logs --no-log-prefix app worker \
  | grep <delivery id> | grep -v uvicorn.access | sort -s -k2,2
```

With `jq` on the server, this shows the time, the process and the message:

```sh
docker compose -f compose.prod.yaml logs --no-log-prefix app worker \
  | sort -s -k2,2 | jq -Rr 'fromjson? | select(.delivery_id == "<delivery id>" and .component != "uvicorn.access") | "\(.timestamp) \(.worker // "webhook") \(.message)"'
```

| The last line says | What happened |
| --- | --- |
| `outcome=ignored` | Shannon does nothing with this kind of event |
| `outcome=duplicate` | GitHub sent it before. Look for an earlier line |
| `rejecting ...` | It was turned away, and the line says why |
| `abandoning a delivery ...` | The connection closed before all of it had arrived. Press **Redeliver** on GitHub |
| `no connection to record delivery ...` | The database had no connection to spare, and the delivery was not kept. Press **Redeliver** on GitHub |
| `Exception in ASGI application` | The database was away, or Shannon has a bug: the traceback in the line says which. The delivery was not kept. Press **Redeliver** on GitHub |
| `outcome=accepted` | It is waiting for a worker, or for another delivery about the same item |
| `started delivery ...` | A worker is on it now, or was killed while it was |
| `handled delivery ...: processed` | Done. `ignored` in its place means there was nothing to do |
| `... retrying in ...` | It failed and is tried again. The line says why |
| `handed delivery ... back to the queue ...` | The worker stopped or could not record the result. It is done again, and this was not counted as an attempt |
| `handed a delivery back: ...` | It is back in the queue, and the process is about to stop: Discord no longer takes the bot's token |
| `... was not held any more ...` | The result was recorded after all, or another worker has it. Look at the line before |
| `... was no longer held by this worker ...` | It took longer than the lease, so another worker may do it again |
| `giving up on delivery ...`, `... cannot be handled ...` | It failed for good. The line says why |

**The numbers** each process keeps ([what they are](../README.md#metrics)). Caddy does not serve
them, so ask from inside the container. For a worker, put `--index 1 worker` in place of `app`:

```sh
docker compose -f compose.prod.yaml exec app python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/metrics').read().decode())" | grep ^shannon_
```

**Alerts**, if the optional Prometheus is on. No lines means that none is firing:

```sh
docker compose -f compose.prod.yaml exec prometheus promtool query instant http://localhost:9090 'ALERTS{alertstate="firing"}'
```

| Alert | What it means | What to do |
| --- | --- | --- |
| `GitHubBudgetNearlySpent` | Less than a tenth of an hourly budget has been left for 10 minutes | See [scenario F](#f-github-or-discord-outage) |
| `GitHubBlocked` | GitHub asked for a wait, and it is still running after 5 minutes | See [scenario F](#f-github-or-discord-outage) |
| `GitHubLimitsKeepComing` | GitHub has gone on asking for short waits for half an hour | See [scenario F](#f-github-or-discord-outage) |
| `DiscordPermissionMissing` | Discord refused the bot three times or more in three hours | See [Discord refuses the bot](#discord-refuses-the-bot) |
| `ShannonNumbersMissing` | The main process has not answered for 5 minutes | Look at `/health` and the log. Until it answers, the other alerts see only the worker processes, if there are any |

**Deploy and roll back**, as described in [scripts/README.md](../scripts/README.md):

```sh
./scripts/deploy.sh               # the head of main
./scripts/deploy.sh <commit>      # one commit
./scripts/deploy.sh --rollback    # the build that ran before the last deploy
```

The codes below are those of `deploy.sh` from #325 on. A copy from before #325 in the clone runs on
the terminal until its checkout, and stops with the session there; if the target is from before #325
too, it carries out the whole run that way and knows neither `--resume` nor `--abort`. Exit 0 means
deployed and healthy. Exit 1 means one of four things: it stopped early and its message says why;
its migrate step failed, which puts `.env`, `.deploy-previous-tag` and the clone back
([scenario D](#d-a-deploy-failed)); the new build failed and it rolled back; or `--abort` undid a
stopped deploy. Exit 2 means it failed and could not roll back, or it was stopped before it
finished, or `--abort` could not go back
([the deploy was interrupted](#the-deploy-was-interrupted)). Exit 3 means the new build is running
and waiting on Discord, and no build was connected when the deploy started: it was started with
`--without-discord` while Discord was down, or nothing healthy was running
([scenario D](#exit-3-deployed-and-waiting-on-discord)). It runs detached, logging to
`/var/log/shannon-deploy-<time>-<pid>.log`, so a dropped SSH session or Ctrl-C stops only the
watching. Ctrl-C on a terminal exits 130 with `The deploy carries on`; a dropped session, or Ctrl-C
through plain `ssh <host> <command>`, shows only ssh's own exit 255 and its disconnect message. A
deploy stopped halfway some other way is finished or undone by one command
([the deploy was interrupted](#the-deploy-was-interrupted)). It rolls back only when `/health`
reported a commit before it started: run while the bot is down, as every rebuild and restore below
does, a failed deploy exits 2 without trying. It needs `git fetch` from GitHub and
`docker manifest inspect` against ghcr.io before it changes anything, so it cannot run while either
is down. It also stops while Discord's API does not answer the box, and while the running build is
not connected to Discord unless given `--without-discord`
([scenario F](#f-github-or-discord-outage)).

**Settings:** a change to `.env` reaches the bot only when its container is recreated:
`docker compose -f compose.prod.yaml up -d`. `docker compose restart` keeps the old values.

**Worker processes** ([README](../README.md#worker-processes)) are the `worker` service: as many as
`SHANNON_WORKERS` in `.env` says, none by default. `up -d` and `deploy.sh` move them along with the
main process. To stop everything that writes to the database, stop both:
`docker compose -f compose.prod.yaml stop app worker`. Then check with `docker ps` that no worker is
left, and stop one that is with `docker stop -t 70 <its name>`. One is left when it was started by
hand, or when the stack files are from a commit before the `worker` service existed. With such files,
some versions of Docker Compose answer `no such service: worker` and stop nothing: run `stop app`
then.

## 4. What each table holds and how to get it back

"Rebuildable" means the bot or a command can get it back from GitHub or Discord without a backup.
"Rolled back" means the database was restored from a dump taken some hours before the incident.
A test fails if a table is added to the schema without a row here.

| Table | What it holds | Rebuildable? | Lost or rolled back, users notice |
| --- | --- | --- | --- |
| `repositories` | Which GitHub repository each Discord server is bound to, and its linked board. | **No.** Run `/register <repo link>` again in each server, signed in on GitHub as a repository admin, then `/board link` if a board was linked. | The server reads as unregistered. Nothing mirrors, and workflow commands fail. Deleting a row also deletes, through foreign keys, everything in `channel_mappings`, `tracked_items`, `item_assignments`, `mirrored_notes`, `logged_conversations` and `logged_messages` for it. |
| `channel_mappings` | Which channel new threads open in, per kind (pull requests, issues, tickets). | **No.** Run `/set_channel` again for each kind. `/register` sets only the pull request channel. | New threads open in the wrong channel, or not at all. Existing threads stay where they are. |
| `tracked_items` | One row per mirrored pull request, issue or board card: its thread, title, state, `/status`, priority, `/track` choices and board column, and a pull request's branch names and place in a merge stack or a chain made by hand. | **Partly.** `/refresh` opens a thread for every **open** item that has none (up to 25 a run), and `/pr <link>` or `/issue <link>` mirrors one item. Closed items are not recreated. | **A second thread for every open item.** Nothing re-attaches an old thread: the old ones stay in the channel and stop updating. `/status` values on open pull requests and issues reset to *Not reviewed*, and `/track` choices are gone. A board card takes its status from its column again. A pull request learns its branches again from its next delivery, and its place in a stack from its own next `opened`, `reopened`, `edited`, `closed`, `synchronize` or `stacked` delivery. A chain made by hand is found again once the branches of its open pull requests are known, without the layers already merged or closed. |
| `item_assignments` | Who is author, assignee and reviewer on each item, plus the record of who has already been pinged. | **Partly.** The people come back with the next delivery, `/refresh` or `/regenerate`. The ping record does not. | **Repeat pings.** A row with no ping record is pinged by the next delivery for that item. See [section 6](#6-restoring-a-dump) step 7. |
| `mirrored_notes` | A claim for each comment, review or line already posted into a thread, with the Discord message it became. | **No.** | An edit on GitHub to an old comment posts it again as a new message. A delivery processed again after a rollback posts its comment again. |
| `webhook_events` | The delivery queue: every GitHub delivery body, its state, attempts and errors. Finished rows are kept 7 days. | **No.** GitHub never redelivers by itself. Missed deliveries can be replayed for 3 days ([section 8](#8-replaying-missed-deliveries)). | Deliveries waiting at the time of loss are gone. After a rollback, deliveries that were waiting at the dump time run again, so their comments and pings may repeat. |
| `user_links` | Which GitHub account each Discord member linked, per server. | **No.** Each member runs `/link` again and signs in. | People show as plain GitHub names instead of mentions, get no pings, and `/assign`, `/request_review` and similar commands refuse them. |
| `muted_members` | Members who ran `/mentions off`. | **No.** Each member runs `/mentions off` again. | People who muted the bot are pinged again. |
| `board_authorizations` | Each member's GitHub authorisation for reading and moving a board, **encrypted** with `SHANNON_BOARD_CREDENTIAL_KEY`. | **No.** The person runs `/board authorise` again. | The board reads as unauthorised. If only this table is lost, the member named as the board's linker running `/board authorise` is enough. |
| `team_links` | Which Discord role stands for which GitHub team. | **No.** The App cannot list teams. Run `/link_team` again. | A review requested from a team pings nobody. |
| `github_installations` | A cache of where the GitHub App is installed. | **Yes, by itself.** The bot asks GitHub when the cache misses. | Nothing. |
| `identity_verifications` | Outstanding one-time sign-in links. Expired ones are deleted after a day. | **No need.** | Links handed out before the loss stop working. The person runs the command again. |
| `verified_identities` | The GitHub account each member last proved, per server. | **No.** Each member signs in again with `/link`. | **Access widens.** A member with no proof is judged by their Discord role alone on the commands that write to GitHub, unless `SHANNON_REQUIRE_PROVED_LINKS` is on, in which case those commands refuse everybody until they `/link` again. |
| `logged_conversations` | Threads whose messages are being published to their GitHub item, and the record of past ones. | **No.** Run `/log_conversation` again in each thread. | Logging silently stops in those threads. |
| `logged_messages` | Discord messages captured and not yet published to GitHub. Deleted once published. | **No.** | Waiting messages are never published. After a rollback, messages already published come back and are published again as a duplicate GitHub comment. |
| `reminders` | Pending `/remind` pings. Deleted once sent. | **No.** | Pending reminders never go off. After a rollback, reminders already sent go off again, marked late, and reminders set after the dump are lost. |

Nothing is encrypted at rest except `board_authorizations`. `webhook_events`, `tracked_items` and
`logged_messages` hold private repository content and Discord messages, so a dump is as sensitive
as the database ([README](../README.md#where-private-repository-content-ends-up)).

## 5. Scenarios

- [A. The server is lost](#a-the-server-is-lost)
- [B. The database is corrupt or a table cannot be read](#b-the-database-is-corrupt-or-a-table-cannot-be-read)
- [C. Something was deleted by accident](#c-something-was-deleted-by-accident)
- [D. A deploy failed](#d-a-deploy-failed)
- [E. A credential leaked](#e-a-credential-leaked)
- [F. GitHub or Discord is down](#f-github-or-discord-outage)

### A. The server is lost

The disk is gone, the provider deleted the server, or it cannot be reached at all.

1. **[manual]** Write down when the bot went down. The exact answer is the oldest failed delivery
   in the GitHub App's *Recent Deliveries* (settings → *Advanced*). The hourly deploy check's issue,
   *Shannon is not answering*, gives it only to within a couple of hours, because GitHub runs
   scheduled checks late, and if that issue was already open it only gets a new comment. You need
   the time for [section 8](#8-replaying-missed-deliveries). GitHub keeps each delivery for 3 days
   from when it was sent, so the oldest missed ones started running out when the bot went down,
   not now.
2. **[manual]** If the old server might come back, make sure it cannot run the bot: power it off
   or detach it from the network in the provider's console. Two copies must never run.
3. **[manual]** Get a new amd64 Linux server with root SSH and follow
   [INSTALLATION.md](../INSTALLATION.md) section 5a up to, **but not including**, starting it:
   install the tools, point the DNS record at the new address, clone into `/opt/shannon`, write
   `.env` from your records ([section 2](#2-what-recovery-needs)). `deploy.sh` also needs
   `flock`: `apt-get install -y util-linux` if it is missing.
   - If the hostname changed, write the new one in `SHANNON_HOSTNAME` and
     `SHANNON_PUBLIC_BASE_URL` now, since your records hold the old one. Then update everything
     outside the server that names it: the GitHub App's webhook URL and callback URL, the board
     OAuth App's callback URL, the Discord application's OAuth2 redirect, and the
     `SHANNON_HEALTH_URL` repository secret. Replays and every sign-in in step 4 need the new
     URLs. If only the address changed, the DNS record is enough.
   - Wait until a public resolver returns the new address: `dig +short <host> @1.1.1.1`. Until it
     does, Caddy cannot get a certificate and the deploy's check fails. Lower the record's TTL in
     advance if you can.
4. **Then one of:**
   - **With a dump (#211):** follow [section 6](#6-restoring-a-dump).
   - **Without a dump (today):** run `./scripts/deploy.sh` **[auto]**, then follow
     [section 7](#7-rebuilding-without-a-dump).
5. **[manual]** Replay missed deliveries ([section 8](#8-replaying-missed-deliveries)) and work
   through [section 9](#9-after-any-recovery).

### B. The database is corrupt or a table cannot be read

Signs:

- `/health` says `database: true` but the bot does nothing, and the logs repeat
  `the delivery worker hit an error, carrying on` or show `LookupError`. `/health` runs only
  `SELECT 1`, so it does not see bad data.
- Postgres itself logs errors about pages, checksums or files.

1. **[manual]** Stop every writer, so nothing makes it worse:
   `docker compose -f compose.prod.yaml stop app worker`
   ([section 3](#3-how-to-reach-things)). Webhooks now get 502 and are lost until replayed
   ([section 8](#8-replaying-missed-deliveries)), so note the time.
2. **[manual]** Take a copy of what is there before touching it, even if it is damaged:

   ```sh
   docker compose -f compose.prod.yaml exec -T db sh -c 'pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"' > /root/shannon-before-repair.dump
   ```

   If `pg_dump` fails, stop the whole stack and copy the volume's files instead:
   `docker compose -f compose.prod.yaml down` (without `-v`), then copy
   `/var/lib/docker/volumes/shannon_shannon-pgdata` somewhere safe. Then start the database alone
   again for step 3: `docker compose -f compose.prod.yaml up -d db`.
3. **[manual]** Look for a value the code does not know. Enum columns are plain text with no check,
   and **one unknown value makes every read of that table fail**, not only that row. That happens
   after a hand edit, or after a dump from a newer build is restored under older code. Run the
   enum checks in [section 9](#9-after-any-recovery). If one returns rows, either deploy the newer
   build that wrote them, or fix those rows by hand.
4. **Then one of:**
   - **Step 3 found and fixed the cause:** go to step 5. Nothing else is wrong.
   - **Postgres itself reports corruption, and a dump exists (#211):** load the dump into a fresh
     volume, not over the damaged one. `docker compose -f compose.prod.yaml down`, then
     `docker volume rm shannon_shannon-pgdata`, then [section 6](#6-restoring-a-dump).
   - **Postgres itself reports corruption, and there is no dump:** remove the volume and rebuild.
     `docker compose -f compose.prod.yaml down`, `docker volume rm shannon_shannon-pgdata`, then
     `./scripts/deploy.sh` **[auto]** and [section 7](#7-rebuilding-without-a-dump). Keep the copy
     from step 2: anything readable in it can still be read back by hand.
5. **[manual]** Start the bot again (`docker compose -f compose.prod.yaml up -d` or `deploy.sh`),
   replay missed deliveries and work through [section 9](#9-after-any-recovery).

**Schema downgrades.** Every migration can be downgraded, except two that deliberately do nothing
on the way down: `0021`, because undoing it would ping everybody, and `0028`, because nothing
records which rows it moved from one status to another. A downgrade must run from the **newer**
image, because only it has the newer migration files:
`SHANNON_IMAGE_TAG=sha-<newer commit> docker compose -f compose.prod.yaml run --rm migrate alembic downgrade <revision>`.
A downgrade can drop a column and its data, so take the copy in step 2 first.

### C. Something was deleted by accident

**Rows deleted in the database.** With a dump (#211), restore it ([section 6](#6-restoring-a-dump)).
Otherwise use the "Rebuildable?" column in [section 4](#4-what-each-table-holds-and-how-to-get-it-back)
for each table affected.

**A Discord thread was deleted.**

- A pull request or issue: nothing to do **[auto]**. The next event for it opens a replacement
  thread. To bring it back now, run `/pr <link>` or `/issue <link>`.
- A board card: the replacement opens the next time the card changes on the board. If it was
  deleted while the bot was down, edit or move the card on GitHub to make that happen **[manual]**.

**A channel the bot posts in was deleted.** New threads for that kind fail at once and are not
retried, because the channel is gone.

1. **[manual]** Run `/set_channel <kind> <new channel>` in that server.
2. **[manual]** Run `/refresh` to open threads for open items in the new channel.
3. **[manual]** Deliveries that failed in between are listed by the queue checks in
   [section 9](#9-after-any-recovery). Replay them with *Redeliver* ([section 8](#8-replaying-missed-deliveries)).

**`/opt/shannon` was deleted.** The database and certificates are in Docker volumes, not in the
directory, so they survive. What is gone is `.env`, the clone, and `.deploy-previous-tag`.

1. **[manual]** Do not run `docker compose down -v`, and do not delete volumes.
2. **[manual]** If the containers still exist (`docker ps -a` lists `shannon-app-1`), read the old
   settings back from them before anything else. The app container holds every line `.env` had,
   the board key and the Postgres credentials included:

   ```sh
   docker inspect shannon-app-1 --format '{{range .Config.Env}}{{println .}}{{end}}'
   ```

   Keep the `SHANNON_*` and `POSTGRES_*` lines, `ACME_EMAIL` and `COMPOSE_PROFILES`. Drop the ones
   the image or compose set rather than `.env`: `SHANNON_BUILD`, `SHANNON_DATABASE_URL`,
   `SHANNON_API_HOST`, `SHANNON_API_PORT`, and the system lines (`PATH`, `LANG`, `GPG_KEY`,
   `PYTHON*`).
3. **[manual]** Clone again into a directory named `shannon`:
   `git clone https://github.com/Canon-Regularis/Shannon-bot.git /opt/shannon`.
4. **[manual]** Write `.env` from step 2, or from your records. `POSTGRES_USER` and
   `POSTGRES_PASSWORD` must be the values the database has now (step 2 has them), or the bot cannot
   open the existing database.
5. **[auto]** `./scripts/deploy.sh --force`. `--force` makes it pin `SHANNON_IMAGE_TAG` in the new
   `.env` even when the running build is already the head of main. Without that pin, the next
   `docker compose up -d` runs the moving `edge` tag. If the old containers still answer `/health`,
   a failed deploy rolls back to them as usual. Only `--rollback` is unavailable, until a deploy
   writes `.deploy-previous-tag` again.

**The bot was removed from a Discord server.** Invite it again with the link in
[INSTALLATION.md](../INSTALLATION.md) section 6. The server's settings are still in the database,
because they are keyed by the server and nothing deletes them on removal.

### D. A deploy failed

`deploy.sh` decides a deploy failed when `/health` does not report the new commit, healthy, within 3
minutes. It then rolls back by itself **[auto]**, if `/health` reported a commit before it started
and that commit has the migration the database is at. Otherwise it leaves the new build running and
exits 2. It refuses to start while Discord's API does not answer the box, and while the running
build is not connected to Discord unless given `--without-discord`
([scenario F](#f-github-or-discord-outage)). With that flag, a new build that then waits on Discord
the same way is kept, and the script exits 3, as it does when nothing healthy was running at the
start. A dropped SSH session or Ctrl-C does not stop it (unless the clone is on a commit from before
#325: such a copy runs on the terminal until its checkout, and for the whole run if the target is
from before #325 too; see *Started by an older copy* in
[the deploy was interrupted](#the-deploy-was-interrupted)), and a run stopped
some other way is finished or undone by one command
([the deploy was interrupted](#the-deploy-was-interrupted)).

**Before going back across commits,** read the [CHANGELOG](../CHANGELOG.md) entries between the
two commits. Some changes are one-way. The known one: once Discord has seen a message in the newer
format, older code cannot edit it (*What the bot looks like* in the CHANGELOG). If an entry says a
change is one-way, go forward instead.

What to do depends on how it ended:

| How it ended | Go to |
| --- | --- |
| Exit 1, `.deploy.lock: Is a directory`, or `unknown option: --resume` or `--abort` | A copy of `deploy.sh` from before #325, the clone's, refused: a deploy is running, or a stopped one waits. Use `/opt/shannon/.deploy-run/deploy.sh` ([the deploy was interrupted](#the-deploy-was-interrupted)). |
| Exit 1, `The older copy of this script that started the run has already moved the clone` | Only the clone has moved: run the `git checkout` it gives, fix what the message says, then deploy again. |
| Exit 1, `Nothing has been changed`, or another stop before *Migrating* | Nothing to undo. Fix what the message says. A stop after the checkout (a failed pull, deliveries still leased) has checked the clone back out where it was, unless a copy from before #325 carried out the whole run, as when the clone and the target are both older commits: then put the stack files back (*To put the stack files back*, in [scenario D](#d-a-deploy-failed)). |
| Exit 1, `Discord's API does not answer from this box` | Discord's API, or the box's route to it, is down ([scenario F](#f-github-or-discord-outage)). Deploy once it answers. No flag gets past this, because no build could log in. If the message says `Nothing has been changed`, there is nothing to undo; if it says an older copy has already moved the clone, run the `git checkout` it gives. |
| Exit 1, `... but is not connected to Discord`, `Nothing has been changed` | Nothing to undo: Discord is down ([scenario F](#f-github-or-discord-outage)). Deploy once it is back, or pass `--without-discord`. |
| Exit 1, `... is not connected to Discord`, `The older copy of this script that started the run did not check this` | The copy of `deploy.sh` that started the run is from before #323 and asked nothing about Discord, so the target's copy asked after the checkout, and refused. Only the clone has moved. To deploy anyway, run the `./scripts/deploy.sh <commit> --without-discord` the message gives, now: the copy now in the clone takes the flag, and the older one does not. That deploy starts from the clone as it is now, so if it then stops before *Migrating* or its migrate step fails, the clone stays at the new commit: run the `git checkout` the first message gave. Otherwise run the `git checkout` the message gives before any other `docker compose` command, and deploy once Discord is back. |
| Exit 1, `... is already running, and only waiting on Discord` | Nothing to undo. The commit asked for is the one running, and it connects by itself once Discord is back ([scenario F](#f-github-or-discord-outage)). A deploy of the same image would not restart it; `docker compose -f compose.prod.yaml up -d --force-recreate app` does. |
| Exit 1, `... revision ..., which ... does not have` | [The database is ahead of the code](#the-database-is-ahead-of-the-code). Nothing has been changed, and the clone has not moved, unless the message says the clone has already moved: then run the `git checkout` it gives first. |
| Exit 1, `alembic upgrade head failed`, and the output above it says `Can't locate revision identified by` | Nothing checked the revision first: the check could not read the database or the running build, or neither the copy of `deploy.sh` that started the run nor the target's has the check (both from before #322). The migrate step found out instead, after the checkout, and the script has put `.env`, the clone and `.deploy-previous-tag` back. A copy from before #325 that carried out the whole run, as when the clone and the target are both older commits, put back only `.env`: put the stack files back first (below), and `.deploy-previous-tag` now names the build still running. Go to [the database is ahead of the code](#the-database-is-ahead-of-the-code). |
| Exit 1, `alembic upgrade head failed`, any other error | [A migration failed during the deploy](#a-migration-failed-during-the-deploy). |
| Exit 1, `Rolled back to ... answering healthy` | [Exit 1, rolled back and healthy](#exit-1-rolled-back-and-healthy). |
| Exit 1, `Rolled back to ...`, `not connected to Discord, as it was not when this deploy started` | [Exit 1, rolled back and healthy](#exit-1-rolled-back-and-healthy), for the stack files. The new build failed and the old one is back, but the old one was not connected at the start either. If [Discord's status page](https://discordstatus.com) shows it down, the old build connects by itself once it is back ([scenario F](#f-github-or-discord-outage)). If Discord is up, the old build cannot connect either: fix forward, or deploy a known-good commit by name with `--without-discord`. |
| Exit 1, `Rolled back to ...`, `not connected to Discord either` | [Exit 1, rolled back and healthy](#exit-1-rolled-back-and-healthy). The old build waits on Discord too, and connects by itself once Discord is back ([scenario F](#f-github-or-discord-outage)). If the message says Discord went down during this deploy, the new build may not be at fault: deploy it again once the old one answers healthy. |
| Exit 1, `a deploy was stopped before it finished`; exit 2, `stopped before it finished`, `NOT GOING BACK` or `GOING BACK FAILED`; exit 130, `The deploy carries on`; or ssh's own exit 255, with no message after the deploy's last line | [The deploy was interrupted](#the-deploy-was-interrupted). |
| Exit 2, `was stopped, and left no record` | Nothing to undo: it was stopped before it began changing anything, or just after it finished. If `/health` does not report the commit, run it again. |
| Exit 2, `was stopped before it kept a record, or just after it finished. The older copy of this script that started it had already checked the clone out` | If `/health` reports the commit the message names, it had finished: nothing to do. Otherwise only the clone has moved. Run the `git checkout` it gives before anything else, then deploy again: a deploy counts the clone as it finds it as where it started. |
| Exit 2, `deliveries are still leased`, `Nothing has been replaced` | A resume found the queue busy again before the swap. The old build still runs. Run the `--resume` it gives again in a few minutes, or the `--abort`. |
| Exit 2, `alembic upgrade head failed part way` | [A migration failed during the deploy](#a-migration-failed-during-the-deploy). |
| Exit 2 | [Exit 2, could not roll back](#exit-2-could-not-roll-back). |
| Exit 3 | [Exit 3, deployed and waiting on Discord](#exit-3-deployed-and-waiting-on-discord). |

**What a deploy that got as far as *Migrating* leaves behind.** Read these before changing
anything, and use them in the steps below.

- **The clone stays checked out at the commit it tried to deploy,** unless its migrate step
  failed, which checks it back out where it was (not when a copy from before #325 carried out the
  whole run). So `git -C /opt/shannon rev-parse HEAD` is that
  commit, and the `compose.prod.yaml` and `Caddyfile` in `/opt/shannon` are its files. If the new
  build failed its health check, its logs are in `/var/log/shannon-failed-<that commit>.log`.
  Everything the script said is in `/var/log/shannon-deploy-latest.log`, unless a copy from
  before #325 carried out the whole run: that one writes no log, and the newest is an earlier
  run's. Check its time and its `target` line before using it.
- **`.env` names the build that should run now.** `sed -n 's/^SHANNON_IMAGE_TAG=sha-//p' .env`
  prints its commit: the old build after a rollback, or the running build after a failed migrate
  step. After `NOT ROLLING BACK` it is the commit that failed: there was no old build, the old
  build is not in the clone, or the old build cannot start on this database. If it prints nothing, `.env` is on a moving tag such as `edge`, which happens on the first
  `deploy.sh` run on a box. Take the running commit from the `version` field of
  `curl -s https://<host>/health` instead.
- **`.deploy-previous-tag` names the build that was running when the deploy started,** so
  `--rollback` cannot go back any further. After a failed migrate step it is as it was before.
- **To put the stack files back** once you are done:
  `git -C /opt/shannon checkout --detach <the commit .env names>`, then
  `docker compose -f compose.prod.yaml up -d --force-recreate caddy`, because the deploy may
  already have recreated Caddy from the other commit's `Caddyfile`. Never run the checkout with an
  empty commit: git then stays where it is and says nothing. Not after `NOT ROLLING BACK`, when
  `.env` names the commit that failed. If `SHANNON_WORKERS` is above 0, do this before any `up -d`
  by hand: the newer stack files would start workers on an old image that may not have them.

#### Exit 1, rolled back and healthy

The old build is running.

1. **[manual]** Read the log for why the new build failed.
2. **[manual]** Put the stack files back, as above.
3. The schema needs nothing. The script rolls back only when the old build has the database's
   revision, and its message names that revision.

#### Exit 2, could not roll back

Six causes are known:

- **Nothing was running when the deploy started:** a rebuild, a restore, or a bot that was already
  down. The script prints `NOT ROLLING BACK`, leaves the new build as it is, and saves the logs.
  Read the log and `docker compose -f compose.prod.yaml logs app`, fix the cause (often `.env` or
  DNS), and run `deploy.sh` again. If the cause is a broken `Caddyfile`, fix it in a new commit, or
  deploy a known-good commit by name: there is nothing to put back.
- **The deploy applied a migration the old build does not have.** The script prints
  `NOT ROLLING BACK: the database is at revision <revision>, which <old commit> does not have`. It
  leaves the new build running, with `.env` and the clone on it, because the old image could not
  start: its migrate step would stop with `Can't locate revision`, and compose would leave no app
  running at all.
- **The old build is not in the clone,** so whether it can start on this database cannot be
  checked. The script prints `NOT ROLLING BACK: <old commit> is not in the clone` and leaves the
  new build running, with `.env` and the clone on it. This happens when the old build's commit is
  on no branch any more, for example a deployed branch that was since deleted.
- **Discord's API went down during the deploy,** after the check at the start, or the box lost its
  route to it. A build started then cannot log in: it stops and restarts in a loop, and so does the
  old one the rollback starts. `docker compose -f compose.prod.yaml logs app` shows the login
  failing. Change nothing: once the API answers, the build `.env` names logs in by itself
  ([scenario F](#f-github-or-discord-outage)). Then deploy the commit that failed again, by name,
  as below.
- **Discord's gateway was down, and the deploy was carried out by a `deploy.sh` from before
  #323:** the target is from before #323, and the clone was on a commit from before #325, whose
  copy hands the run to the target's (it warns
  `deploy.sh is from before Discord outages were told apart`). A copy from #325 on carries such a
  target out itself. The target's copy counts Discord in its check, so it failed the new build,
  rolled back to the old one, which waits on Discord the same way, and printed
  `ROLLBACK ALSO FAILED`. `/health` shows only `bot` false, and the logs show no error. Change
  nothing: the build `.env` names connects by itself once Discord is back
  ([scenario F](#f-github-or-discord-outage)). Then deploy the commit that failed again, by name, as
  below.
- **The new commit's `Caddyfile` is broken.** The deploy recreated Caddy from it, and the rollback
  keeps it, so the old build fails the public check too. Signs: `app` is running and its logs are
  clean, but `caddy` keeps restarting or `/health` does not answer from outside. Put the stack
  files back, as above: that recreates Caddy from the old `Caddyfile`.

1. **[manual]** Look at what is running: `docker compose -f compose.prod.yaml ps -a` and
   `curl -s https://<host>/health`. The commit that failed is `git -C /opt/shannon rev-parse HEAD`.
   The old commit is the one `.env` names, or, after `NOT ROLLING BACK`, the one its message names
   (none when nothing was running).
2. **[manual]** After `NOT ROLLING BACK: the database is at revision ...` or
   `NOT ROLLING BACK: ... is not in the clone`, the build that failed keeps running. Either:
   - **Forward:** fix it in a new commit and deploy that. If the cause was outside the build and
     has passed, the running build turns healthy by itself and nothing more is needed.
   - **Back:** follow [the database is ahead of the code](#the-database-is-ahead-of-the-code), with
     the old commit as the target. If the old commit is not in the clone, fetch it first
     (`git -C /opt/shannon fetch origin <old commit>`) and run `./scripts/deploy.sh <old commit>`:
     it stops before changing anything if the database is past that commit. If the running build
     answers with only `bot` false, add `--without-discord`, or the script refuses. If the clone
     is on a commit from before #325 and the old commit is from before #323, that deploy has no
     exit 3 (it warns `deploy.sh is from before Discord outages were told apart`): while Discord
     is down it fails, rolls back to the build running now and exits 2, so wait for Discord.
3. **[manual]** After `ROLLBACK ALSO FAILED` with Discord down (the two Discord causes above), the
   clone is on the commit that failed and `.env` on the old build. Until Discord is back, put the
   stack files back, as above, before any other `docker compose` command. Once the old build
   answers healthy, deploy the commit that failed again, by name:
   `./scripts/deploy.sh <the commit that failed>`. With no argument the script deploys the head of
   `main`, which may have moved since.

#### Exit 3, deployed and waiting on Discord

The new build is running, with `.env` and the clone on it. It has reached its database and run its
worker steadily, but has no connection to Discord's gateway. No build was connected when the
deploy started: either it was started with `--without-discord` while Discord was down, or nothing
healthy was running, as in a rebuild. Nothing was rolled back, because nothing says the new build
is at fault. A build that stops itself
at login, as one with a bad token does, does not answer steadily, so it is rolled back instead,
or, with nothing running before, left in place with exit 2.
Missing privileged intents are not caught: Discord refuses them only once its gateway answers, so
such a build is kept, and starts stopping and restarting when Discord is back. Step 3 covers it.

1. **[manual]** Check [Discord's status page](https://discordstatus.com). If Discord is down,
   change nothing: the build connects by itself once Discord is back, and `/health` then shows
   `"healthy": true`. [Scenario F](#f-github-or-discord-outage) says what else to do meanwhile.
2. **[manual]** If Discord is up, check the box can reach it:
   `curl -sI https://discord.com/api/v10/gateway` should answer `HTTP/2 200`. If it cannot, the
   network is the problem, not the build.
3. **[manual]** If both are fine and the build still has no connection after a few minutes, or
   keeps restarting (`docker compose -f compose.prod.yaml ps`), the build is at fault after all.
   Go back with `./scripts/deploy.sh --rollback --without-discord`: without the flag the script
   refuses while the running build is not connected. If no build answered when the deploy
   started, as in a rebuild, there is none to go back to: fix it in a new commit, or deploy a
   known-good commit by name, with `--without-discord`.

#### The database is ahead of the code

A build can start only on a database whose revision it has a migration file for: every image runs
`alembic upgrade head` before `app` starts, and that stops with `Can't locate revision` otherwise.
Going back across a migration hits this: `./scripts/deploy.sh --rollback`,
`./scripts/deploy.sh <an older commit>`, or a deploy of main after a commit that added a migration
was reverted. `deploy.sh` checks before it changes anything, and stops with
`the database is at revision <revision>, which <commit> does not have` and
`Nothing has been changed`. The clone, `.env` and `.deploy-previous-tag` stay as they were, and the
running build keeps running. The check runs in the copy of `deploy.sh` that starts the run,
before the checkout. A copy from before #322 has none, and hands the run to the target's copy after
the checkout. So a run started while the clone is on a commit from before #322, such as the first
deploy after the box updates, is checked only after the checkout, and only if the target has the
check. The message then says the clone has already
moved, and gives the `git checkout` that puts it back. If neither copy has the check, nothing
stops the run before the migrate step (the routing table above). With the database stopped it
checks against the running build's newest revision instead. Only when neither can be read does the check carry on, and then the
migrate step stops with `Can't locate revision` after the checkout (the routing table above). Its
own rollback checks the same way (exit 2, above).

To stay on the running build, do nothing more, and fix forward. To go back anyway:

1. **[manual]** Note both commits. When the run was itself going back (`--rollback`, an older
   commit, a stop at the revision check), the target is in the `target` line near the top of the
   script's output, or of `/var/log/shannon-deploy-latest.log` (if its time and `target` are this
   run's: a copy from before #325 writes none). After
   `NOT ROLLING BACK`, the target is the old commit that message names, which is also the
   `running` line; the `target` line is the build that failed. The running one is the
   one `.env` names, or the `version` from `/health` if `.env` names no commit.
2. **[manual]** Stop the bot, so the newer code is not running while its schema is taken away:
   `docker compose -f compose.prod.yaml stop app worker`
   ([section 3](#3-how-to-reach-things)). Note the time; webhooks get 502 from here until step 7, and
   need replaying ([section 8](#8-replaying-missed-deliveries)).
3. **[manual]** Take the copy in [scenario B](#b-the-database-is-corrupt-or-a-table-cannot-be-read)
   step 2.
4. **[manual]** Find the newest revision the target has: the four digits after
   `migrations/versions/` in the output of
   `git ls-tree --name-only <the target> migrations/versions/ | sort | tail -1`.
5. **[manual]** Downgrade the schema to it with the **running** build's image,
   `sha-<the running commit>`, because only it has the newer migration files (*Schema downgrades*,
   under scenario B).
6. **[manual]** Look for values the target's code does not know. The newer build may have written
   some, and a downgrade does not remove them. Run the enum checks in
   [section 9](#9-after-any-recovery), but compare against the target's values in
   `git show <the target>:shannon/domain/enums.py`. Fix or delete the rows that turn up, or the
   old build fails every read of that table while `/health` says healthy.
7. **[auto]** `./scripts/deploy.sh <the target>`. Its check now passes, and it checks the clone
   out at that commit itself. Nothing is running, so if the old build fails its check the script
   will not roll back (exit 2, first cause above). Then work through
   [section 9](#9-after-any-recovery).

#### A migration failed during the deploy

`deploy.sh` stops before replacing anything and puts `.env`, `.deploy-previous-tag` and the clone
back as they were. The old container keeps running. A copy from before #325 that carried out the
whole run put back only `.env`: put the stack files back (*To put the stack files back*, above), and
`.deploy-previous-tag` names the build still running. If it exits 2 with
`alembic upgrade head failed part way`, the migration got as far as a revision the old build does
not have: the old build serves on, but would stop with `Can't locate revision` if it restarted. Fix
forward soon, or go back as in
[the database is ahead of the code](#the-database-is-ahead-of-the-code). Then read the error above
the message:

- **A login or connection error** (`password authentication failed`, `Connect call failed`, or
  compose's `dependency failed to start` with no alembic output): the migration is not at fault.
  Usually `POSTGRES_PASSWORD` was changed in `.env` but not in the database
  ([known traps](#10-known-traps)). Fix that, then run the same deploy again.
- **Anything else:** fix the migration in a new commit and deploy that.

#### The deploy was interrupted

`deploy.sh` runs in the background, in a session of its own, and writes everything it says to
`/var/log/shannon-deploy-<time>-<pid>.log` (`/var/log/shannon-deploy-latest.log` is the newest). The
terminal only follows that log. A dropped SSH session or Ctrl-C stops the following, and the deploy
itself goes on to its end. On a terminal (on the box, or through `ssh -t`), Ctrl-C exits 130 with
`The deploy carries on` and the `tail` line that follows it again. A dropped session, or anything
through plain `ssh <host> <command>` as `scripts/README.md` runs it, shows only ssh's own exit 255
and its disconnect message. Either way, `tail -n +1 -f /var/log/shannon-deploy-latest.log` follows
it again. A deploy started meanwhile refuses with `another deploy is already running`, and says how
to follow the running one; or, while the running one deploys a commit from before #325, whose copy
is then the clone's, with `.deploy.lock: Is a directory`.

A deploy stopped before it finished, by `kill <pid>`, a crash or the box going down, leaves
`/opt/shannon/.deploy-run/`, its record. If anyone saw its end, it said
`The deploy of <commit> stopped before it finished, at: <step>` and exited 2. Every deploy now
refuses with `a deploy was stopped before it finished`, which names the commits and the step and
gives both of these. Neither reads `/health` or asks Discord again: they use the record.

- **[auto]** `/opt/shannon/.deploy-run/deploy.sh --resume` finishes it from that step, its own
  rollback included, and exits as an uninterrupted deploy would (the table above). After a stopped
  `--abort` (the message says `going back: abort`, or `while going back (abort)`), it finishes the
  abort and exits as `--abort` does, 1, or 2 with `GOING BACK FAILED`: deploy again afterwards.
- **[auto]** `/opt/shannon/.deploy-run/deploy.sh --abort` undoes it: the build that was running,
  `.deploy-previous-tag` and the clone, as they were before it. `.env` goes back to the tag it had
  if the deploy stopped before its swap step; from the swap step on it is pinned to
  `sha-<old commit>`, the same build by commit, as a rollback does. It exits 1. It exits 2,
  `NOT GOING BACK`, having changed nothing, when it cannot: from the migrate step on, the database
  is at a revision the old commit does not have or the old commit is not in the clone; from the swap
  on, nothing was running before. Then use `--resume`. If the old build comes back waiting only on
  Discord, it exits 1 all the same and says it is not connected to Discord: it connects by itself
  once Discord is back ([scenario F](#f-github-or-discord-outage)). It exits 2, `GOING BACK FAILED`,
  when it put everything back but the old build did not come back: `.env` is already pinned to it,
  and the clone and `.deploy-previous-tag` are as they were, so follow the `logs` commands it
  prints.

Notes:

- **Use the copy in `.deploy-run/`, not `scripts/deploy.sh`.** The clone may be on an older commit
  whose copy knows neither option (`unknown option: --resume`). While a deploy runs or a stopped one
  waits, every copy from before #325 stops before changing anything, on purpose: it would act as if
  nothing were stopped. It says `/opt/shannon/.deploy.lock: Is a directory` once the run has kept
  its record, or before that its own `another deploy is already running in /opt/shannon`.
- **To stop a deploy:** `kill <pid>`, with the pid it printed (also the first word of
  `/opt/shannon/.deploy-run/lock`, or of `/opt/shannon/.deploy.lock` before the run has kept its
  record). It stops once the command it is waiting on, such as a
  `docker compose up`, has ended: until then `--resume` and `--abort` refuse with
  `another deploy is already running`. After `kill -9` that command runs on alone and holds the
  lock, and they refuse with `a command it started is still finishing`. `kill -INT` does nothing.
- **`no longer matches the box`, or `cannot be read`:** something deployed since the stop, or the
  record was edited. Check what is running (`curl -s https://<host>/health` and `.env`), then
  forget the record with the command the message gives, and deploy as usual.
- **Started by an older copy:** the first deploy after #325 reaches the box, or any deploy while the
  clone is on an older commit, runs on the terminal as before until its checkout. If the target
  commit is from #325 on, it then hands over and detaches. Through plain `ssh <host> <command>` a
  dropped session seldom stops it before that, so check in this order. If
  `/opt/shannon/.deploy-run/` exists, or `/var/log/shannon-deploy-latest.log` is from this deploy,
  it detached and carries on: follow it with `tail -n +1 -f /var/log/shannon-deploy-latest.log`, and
  if it stopped, finish or undo it as above. Otherwise, if `/health` reports the target, it
  finished: nothing to do. Otherwise it stopped before the hand-over, having moved at most the
  clone: if `git -C /opt/shannon rev-parse HEAD` is the target, put the clone back with
  `git -C /opt/shannon checkout --detach $(git -C /opt/shannon rev-parse 'HEAD@{1}')`. Then run the
  same command again. If the target is older too, nothing detaches and no record is kept: the whole
  run is the old one. Run it from `tmux`, or deploy a commit from #325 on first. If such a run is
  stopped, see
  [a run an older copy carried out was interrupted](#a-run-an-older-copy-carried-out-was-interrupted).
- **logind:** with `KillUserProcesses=yes` in `/etc/systemd/logind.conf`, the end of an SSH session
  kills everything it started, a detached deploy included. Debian and Ubuntu default to `no`, and
  never kill root's: leave it so.

##### A run an older copy carried out was interrupted

When the clone and the target were both on commits from before #325, the run was on the terminal
and kept no record: `/opt/shannon/.deploy-run/` does not exist, and a dropped session stopped it
where it was. Finish or undo it by hand. Do not use `--rollback`: `.deploy-previous-tag` may already
name the new build.

1. **[manual]** Make sure it stopped: `flock -n /opt/shannon/.deploy.lock true` fails while it still
   holds the lock.
2. **[manual]** Find the two commits. The new one is the commit asked for. For a `--rollback` run
   with no output, it is what `.deploy-previous-tag` names, unless `ls -l` shows this run wrote
   that file: then it is `git -C /opt/shannon rev-parse HEAD`, since the run rewrites that file, at
   its pin, to the build it started from. If `git -C /opt/shannon rev-parse HEAD` is not the new
   one, it stopped before its checkout and nothing changed: run it again. The old one is the
   `running` line of its output; else the `version` from `/health`, if that is not the new commit;
   else what `.deploy-previous-tag` names, if `ls -l` shows this run wrote it. If none gives a
   commit, nothing was running before.
3. **[manual]** Watch `curl -s https://<host>/health` and
   `docker compose -f compose.prod.yaml ps -a` for 3 minutes, and note the database's revision:
   `SELECT version_num FROM alembic_version;`.
4. **[manual]** Take the first case that matches. `sed -i` below means
   `sed -i 's/^SHANNON_IMAGE_TAG=.*/SHANNON_IMAGE_TAG=sha-<commit>/' .env`.
   - **`/health` shows the new commit, healthy:** the swap finished. Pin `.env` to the new commit
     with `sed -i`, run `docker compose -f compose.prod.yaml up -d --force-recreate caddy`, then
     check that `curl -s -o /dev/null -w '%{http_code}\n' https://<host>/oauth/github/callback`
     does not answer `404`, Caddy's catch-all.
   - **`/var/log/shannon-failed-<new commit>.log` is from this run:** the new build failed its
     check, and the run stopped during its rollback. Do not deploy the new commit again. If
     nothing was running before, or the old commit does not have the database's revision, change
     nothing: go to [exit 2, could not roll back](#exit-2-could-not-roll-back). Otherwise pin
     `.env` to the old commit with `sed -i`, run `docker compose -f compose.prod.yaml up -d`, and
     watch `/health` for 2 minutes, then go to
     [exit 1, rolled back and healthy](#exit-1-rolled-back-and-healthy), or to exit 2 if it never
     turns healthy.
   - **`/health` shows the old commit:** the swap never happened. Pin `.env` to the old commit with
     `sed -i`. If the database's revision is newer than the old commit's newest
     (`git ls-tree --name-only <old commit> migrations/versions/ | sort | tail -1`), the migration
     ran: deploy the new commit again. Otherwise deploy it again, or put the stack files back with
     `git -C /opt/shannon checkout --detach <old commit>`.
   - **`app` is up and `caddy` is missing or not running:** it stopped while recreating Caddy. Run
     the `--force-recreate caddy` above, then take these cases again from step 3.
   - **Anything else:** if the old commit has the database's revision, go back by name:
     `./scripts/deploy.sh <old commit>`. If it does not, leave the new build running and go to
     [the database is ahead of the code](#the-database-is-ahead-of-the-code). With no old build,
     read `docker compose -f compose.prod.yaml logs app`, fix the cause, and deploy again.

### E. A credential leaked

General rule for each: issue the new value, put it in `.env`, recreate the containers with
`docker compose -f compose.prod.yaml up -d`, then delete or revoke the old value. Expect a few seconds
with no bot while they restart: webhooks in that window are lost until replayed
([section 8](#8-replaying-missed-deliveries)).

| Credential | What a holder can do | Rotate | What rotating breaks |
| --- | --- | --- | --- |
| GitHub App private key | Act as the App on every repository it is installed on, with its permissions (issues and pull requests read and write, checks read). The most dangerous one. | GitHub App settings → generate a new private key, update `.env`, recreate, then delete the old key. An App can hold several keys at once, so there is no gap ([GitHub docs](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/managing-private-keys-for-github-apps)). | Nothing. Tokens are made from it in memory only. |
| GitHub App webhook secret | Send forged deliveries that the bot accepts and posts into Discord. | Make a new secret. To avoid a gap: put the new one in `SHANNON_GITHUB_WEBHOOK_SECRET` (the bot accepts either secret), recreate, change the App's secret, then move it to `SHANNON_GITHUB_APP_WEBHOOK_SECRET`, empty the other and recreate again. | Deliveries signed with the old secret after GitHub changes get 401, until replayed. |
| GitHub App client secret | Combined with a sign-in code from a user, complete a sign-in as the App. | Generate a new one in the App settings, update `.env`, recreate, delete the old one. | One-time links already handed out stop working. |
| Discord bot token | Log in as the bot in every server it is in. | Developer Portal → *Bot* → *Reset Token*, update `.env`, recreate. | Nothing stored. |
| Discord client secret | Combined with a code, complete a Discord sign-in for the bot's application. | Developer Portal → *OAuth2* → reset the secret, update `.env`, recreate. | One-time links already handed out stop working. |
| Board OAuth App client secret | Combined with a code, complete a board authorisation. | GitHub → *Developer settings* → *OAuth Apps* → generate a new secret, update `.env`, recreate. | Nothing stored. |
| Board credential key **and** a copy of the database | Decrypt every stored board token and read or move cards as each person who authorised. | Put a new key **in front** of the list in `SHANNON_BOARD_CREDENTIAL_KEY` and **remove the leaked one**, recreate. Then revoke the stolen tokens: board OAuth App settings → *Revoke all user tokens* ([GitHub docs](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/token-expiration-and-revocation)). | Every board authorisation. Nothing re-encrypts stored rows, so a row is readable only while its key is in the list. Everybody who linked or authorised a board runs `/board authorise` again. |
| Board credential key alone | Nothing without the table. | Same as above if in doubt. For a routine rotation, put the new key in front and **keep** the old one: rows written under it stay readable, and each moves to the new key when its owner next authorises. | Nothing, as long as the old key stays in the list. |
| Postgres password | Nothing from outside: the database publishes no port. From the server or the compose network, everything. | In `psql`: `ALTER ROLE <user> PASSWORD '<new>';`, then change `POSTGRES_PASSWORD` in `.env` to the same value, then `docker compose -f compose.prod.yaml up -d`. Letters and digits only. | Nothing, if both are changed together. |
| GHCR pull token | Pull the bot's images. | Make a new token, `docker login ghcr.io` again as root, delete the old token on GitHub. | Nothing. |
| Root access to the server | Everything above. | Treat as [scenario A](#a-the-server-is-lost) on a new server, and rotate every credential in this table, because all of them were in `.env`. | Everything a host rebuild breaks. |

After a webhook secret leak, look for forged deliveries. The bot records no sender, so compare
`github_delivery_id` in `webhook_events` against the App's *Recent Deliveries* list on GitHub. A
row GitHub did not send is forged. Do it within 3 days: GitHub lists only the last 3 days of
deliveries, so an older row cannot be checked.

### F. GitHub or Discord outage

**Discord is down.** The bot keeps taking webhooks **[auto]**. Deliveries that need Discord are
retried with growing waits, for about **2 hours** in all, then marked failed. `/health` reports
unhealthy (`bot: false`) for the whole outage, and the hourly check opens an issue.

1. **[manual]** Do not deploy. `deploy.sh` refuses anyway, and says `Nothing has been changed`:
   while the running build is not connected, and while Discord's API does not answer the box. For a
   fix that cannot wait, `--without-discord` gets past the first, never the second, since no build
   could log in. The deploy then exits 3 and keeps the new build, which connects by itself once
   Discord is back. The exception is a target from before #323 deployed while the clone is on a
   commit from before #325: that copy warns, hands the run to the target's own, which counts
   Discord, rolls back and exits 2 ([scenario D](#exit-2-could-not-roll-back)). A
   deploy of the commit already running is refused: it is only waiting. A deploy that Discord's
   gateway drops in the middle of is rolled back, and its message says Discord went down
   ([scenario D](#d-a-deploy-failed)). One that Discord's API drops in the middle of cannot start
   either build, and exits 2 ([scenario D](#exit-2-could-not-roll-back)).
2. **[manual]** If the outage will run past 2 hours, give deliveries longer before you lose them.
   Raise `SHANNON_WORKER_MAX_ATTEMPTS` (default 16; each extra attempt adds 15 minutes) in `.env`,
   then `docker compose -f compose.prod.yaml up -d`. Do this **only while Discord's API still
   answers** (the outage is the gateway only). A restarted bot logs in and registers its commands
   through the API first. If the API is down, that fails, the process stops, and it restarts in a
   loop until the API is back. Then leave it running and replay failed deliveries afterwards.
3. **[manual]** Afterwards: deliveries that failed anyway can be replayed for 3 days
   ([section 8](#8-replaying-missed-deliveries)). Put `SHANNON_WORKER_MAX_ATTEMPTS` back.
   **Reminders that came due in an outage longer than about 2 hours are lost.** The sender tries a
   reminder every 5 minutes, 24 times, then drops it, and `SHANNON_WORKER_MAX_ATTEMPTS` does not
   change that. Tell the people in each server.

#### Discord refuses the bot

A permission was taken away in one channel or a whole server, or the bot was removed from the
server.

- **A permission is missing:** a refused delivery is not tried again. A draft card is, each time the
  bot reads its board, so one card can raise the count alone.
- **The bot is not in the server:** a delivery is tried again for about 2 hours **[auto]**.

1. **[manual]** Find where. Each line names the channel or the thread, and what was being done:

   ```sh
   docker compose -f compose.prod.yaml logs --no-log-prefix app worker | grep "missing a permission in Discord"
   ```

2. **[manual]** Find the server. In `psql` ([section 3](#3-how-to-reach-things)), this gives
   the repository and the address in Discord of a channel or thread the bot keeps for it:

   ```sql
   SELECT r.repo_name, 'https://discord.com/channels/' || r.discord_guild_id || '/' || c.id AS place
   FROM repositories r
   JOIN (SELECT repository_id, discord_channel_id AS id FROM channel_mappings
         UNION SELECT repository_id, discord_thread_id FROM tracked_items) c
     ON c.repository_id = r.id
   WHERE c.id = <that id>;
   ```

   No row means a reminder (`post_in_channel` in the line), which goes off wherever `/remind` was
   run, or a thread the bot no longer uses. Write `<#that id>` in a message in each server: only the
   right one shows a name for it.

3. **[manual]** Give the bot's role the permissions in
   [INSTALLATION.md](../INSTALLATION.md#6-invite-the-bot-to-your-server), and look for a channel
   setting that takes one away again. If the bot was removed by mistake, invite it again within
   about 2 hours, and the waiting deliveries go through by themselves. If it was removed on purpose,
   there is nothing to repair.
4. **[manual]** Run `/refresh` in that server. It brings the threads of open pull requests and
   issues up to date. For a finished one, run `/regenerate` in its thread.
5. **[manual]** Replay the comments that were refused, for up to 3 days. GitHub shows their
   deliveries as successful, so take the ids from the queue checks in
   [section 9](#9-after-any-recovery), and press *Redeliver* on those
   ([section 8](#8-replaying-missed-deliveries)).
6. **[manual]** Look at the draft cards. One that was archived, restored or deleted meanwhile keeps
   its thread as it was, so lock or open that thread by hand. One that was only moved or edited
   puts its thread right by itself. If `SHANNON_BOARD_MAY_SET_STATUS` is on, look at the cards of
   pull requests and issues too: one that was moved meanwhile has to be moved again on the board.

The alert ends by itself three hours after the refusals do.

#### GitHub limits the bot, or is down

**GitHub is limiting the bot.** Deliveries, boards and transcripts that need GitHub are put off
until the wait is over, then carry on **[auto]**. None is lost in a wait of up to an hour, which is
the longest GitHub asks for when a budget is spent. A comment or a review waits 30 minutes at most,
and is then posted with less detail. A slash command is not put off: it says when to try again.

1. **[manual]** See who is limited and until when. `primary` is the hourly budget, and `secondary`
   is asking too fast. The second command turns the time from the first into a date:

   ```sh
   docker compose -f compose.prod.yaml exec app python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/metrics').read().decode())" | grep -E '^shannon_github_(rate|blocked)'
   date -d "@$(printf '%.0f' <number>)"
   ```

2. **[manual]** Find what was being asked for:

   ```sh
   docker compose -f compose.prod.yaml logs --no-log-prefix app worker | grep "rate limit was reached"
   ```

   A line written during a delivery has its `delivery_id`. Follow it as in
   [section 3](#3-how-to-reach-things). Lines about boards, transcripts and slash commands have
   none.
3. **[manual]** Do not restart the bot to get past it. The limit is GitHub's, and a restart asks for
   more.
4. **[manual]** As `user`, it is the budget of one person who linked a board, and their other tools
   spend it too. Ask them. As `installation`, look for the repository that is busy in the log, and
   wait.

**GitHub is down.** Webhooks stop arriving, because GitHub sends them.

- Deliveries already queued that need to read GitHub retry for about 2 hours **[auto]**, longer
  where a rate limit asks for longer waits. Slash commands that write to GitHub fail. The access
  check falls back to the Discord role alone.
- The board poller logs that it cannot read the board and carries on **[auto]**.
- Captured conversations wait **[auto]**. A transcript GitHub cannot take while it is down or rate
  limiting is retried every 5 minutes, for as long as a delivery is (at least 30 minutes): about
  **2 hours** from its oldest waiting message, or from when the bot last started if that is later.
  **After that it is dropped:** its waiting messages are deleted, and the thread says so. If the
  outage will run longer, raise `SHANNON_WORKER_MAX_ATTEMPTS` as for a Discord outage (step 2
  above). That gives deliveries and transcripts longer together.
- **You cannot deploy or roll back with `deploy.sh`**, because it fetches from GitHub and checks
  ghcr.io first. To switch to an image already on the server, edit `SHANNON_IMAGE_TAG` in `.env`
  by hand and run `docker compose -f compose.prod.yaml up -d`. `docker images` lists what is on the
  server. **Only switch to an image at or after the database's revision.** An older image's
  `migrate` fails and the bot is left down: `deploy.sh` checks for this, and a hand edit does not
  ([the database is ahead of the code](#the-database-is-ahead-of-the-code)). Compare them
  without GitHub: the database's revision comes from the first command in
  [section 6](#6-restoring-a-dump) step 5, and an image tagged `sha-<commit>` has the revision
  `git ls-tree --name-only <commit> migrations/versions/ | sort | tail -1` shows, with no
  `git fetch`. That works for any commit already in the local clone.
- Afterwards: replay any deliveries GitHub lists as failed ([section 8](#8-replaying-missed-deliveries)),
  and run `/refresh` in each server to redraw open items.

## 6. Restoring a dump

For a restore on the same server or a new one. The dump is a `pg_dump -Fc` file. Where it is kept,
how it is fetched and how it is decrypted is **(#211)**.

**Order matters.** Keep the bot stopped and start only the database, so nothing writes while the
dump loads: with the whole stack up, the bot would take deliveries and send pings and reminders
against the old data. Load into an **empty** database: `pg_restore --clean` drops only what is in
the dump, so a table a newer migration created would stay behind and stop the next upgrade.

1. **[manual]** Stop the bot and its workers if they are running:
   `docker compose -f compose.prod.yaml stop app worker` ([section 3](#3-how-to-reach-things)). A
   worker left running blocks step 4, and would work through the old data.
2. **[manual]** Start only the database, and wait for it:

   ```sh
   docker compose -f compose.prod.yaml up -d db
   docker compose -f compose.prod.yaml exec db sh -c 'pg_isready -U "$POSTGRES_USER"'
   ```

3. **[manual]** Fetch and decrypt the dump to `/root/shannon.dump` **(#211)**.
4. **[manual]** Empty the database, then load the dump. On a new server the database is already
   empty, and emptying it again does no harm. `--no-owner` lets the dump load under a different
   `POSTGRES_USER` than the one it was taken with. `--single-transaction` makes a failed load
   change nothing.

   ```sh
   docker compose -f compose.prod.yaml exec db sh -c 'dropdb -U "$POSTGRES_USER" "$POSTGRES_DB" && createdb -U "$POSTGRES_USER" "$POSTGRES_DB"'
   docker compose -f compose.prod.yaml exec -T db sh -c 'pg_restore --clean --if-exists --no-owner --single-transaction --exit-on-error -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < /root/shannon.dump
   ```

5. **[manual]** Check the dump's schema revision against the build you will deploy:

   ```sh
   docker compose -f compose.prod.yaml exec db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "SELECT version_num FROM alembic_version"'
   git fetch && git ls-tree --name-only origin/main migrations/versions/ | sort | tail -1
   ```

   The second command prints `migrations/versions/` and a file name whose four digits are the
   newest revision in that build. It must be **the same or newer** than the dump's. If it is
   older, the build cannot start on this database, and step 8's `deploy.sh` stops with
   `the database is at revision ..., which ... does not have`, changing nothing. Deploy a newer
   commit; do not downgrade a dump you have just restored.
6. **[manual]** Find out how old the dump is, which is how much was lost:

   ```sql
   SELECT max(processed_at) FROM webhook_events;
   SELECT max(updated_at) FROM tracked_items;
   ```

7. **[manual]** Before the bot connects, decide about repeats. A restored database owes pings and
   reminders that may already have gone out after the dump was taken.

   ```sql
   -- Pings still owed. Each is sent on the next delivery for its item.
   SELECT count(*) FROM item_assignments WHERE notified_at IS NULL AND fulfilled_at IS NULL;
   -- Reminders that go off as soon as the bot starts.
   SELECT id, discord_channel_id, discord_user_id, due_at FROM reminders WHERE due_at <= now() ORDER BY due_at;
   ```

   **Default, for a dump more than an hour old:** mark owed pings as sent, the same way migration
   0021 stopped a backlog being pinged. A few people may miss a genuine ping. Otherwise everybody
   on every open item may be pinged again.

   ```sql
   UPDATE item_assignments SET notified_at = now() WHERE notified_at IS NULL AND fulfilled_at IS NULL;
   ```

   Leave reminders alone: a reminder that goes off twice is visible and harmless, one deleted by
   mistake is lost.
8. **[auto]** `./scripts/deploy.sh`. It runs the migrations up to head and starts the bot.
9. **[manual]** Replay every delivery from the dump time onwards, the successful ones too
   ([section 8](#8-replaying-missed-deliveries), *After a restore*). Then run `/refresh` in each
   server until its reply says nothing is left, and work through
   [section 9](#9-after-any-recovery).

## 7. Rebuilding without a dump

This is today's only path after the database is lost. The bot runs again in minutes. The setup in
each Discord server takes longer, because every decision a server made lived in the database.

1. **[auto]** `./scripts/deploy.sh` on the empty database. `migrate` builds the schema.
2. **[manual]** In each Discord server, as an Admin or Project Manager, as in
   [INSTALLATION.md](../INSTALLATION.md) section 7:
   1. `/register <repo link>`, signing in on GitHub as a repository admin.
   2. `/set_channel` for each kind of item.
   3. `/board link`, if the server used a board.
   4. `/link_team` for each team that was linked.
   5. `/refresh`, again and again until its reply says nothing is left. Each run opens at most 25
      threads.
3. **[manual]** Tell the people in each server to run `/link` again, and `/mentions off` if they
   had muted the bot. Their reminders and `/status` choices are gone.
4. **[manual]** Every open item now has a new thread, and its old thread is still in the channel,
   no longer updating. Archive or delete the old threads by hand if they confuse people. Nothing
   finds them for you.

## 8. Replaying missed deliveries

GitHub does **not** resend a delivery that failed: not on a timeout, not on a 502 while the server
was down, not on a 503. Every delivery from the outage must be replayed, and GitHub lists only the
**last 3 days** ([GitHub docs](https://docs.github.com/en/webhooks/testing-and-troubleshooting-webhooks/redelivering-webhooks)).

- **By hand:** GitHub App settings → *Advanced* → *Recent Deliveries*. Open each failed delivery
  from the outage, oldest first, and press *Redeliver*.
- **Many at once:** GitHub's REST API lists the App's deliveries and redelivers one by id
  ([GitHub docs](https://docs.github.com/en/webhooks/using-webhooks/handling-failed-webhook-deliveries)).
  It needs a JSON web token signed with the App's private key.

A redelivery is safe to send more than once:

- It keeps its delivery id. If the bot already has that id as failed, it runs it again. If it has
  it as done, waiting or running, it does nothing.
- An old delivery for an item already updated by a newer one does not undo the newer state.

**After a restore,** replaying failed deliveries is not enough. Deliveries between the dump time
and the incident succeeded on GitHub's side, so GitHub lists them as successful, but the restored
database has never seen them. Redeliver those too, oldest first, from the dump time
([section 6](#6-restoring-a-dump) step 6) onwards. This is why a daily dump needs the restore done
within GitHub's 3 days. Expect comments among them that were already posted to post again: the
dump has no record that they were. Leave comment events out if duplicates matter more to you than
gaps.

What a replay does **not** bring back: comments on an item whose thread did not exist yet are
dropped for good ([README, known limitations](../README.md#known-limitations)). `/refresh` and
`/regenerate` redraw an item's block, but they do not post missed comments.

## 9. After any recovery

Work through all of it. Every item either passes, or tells you what to replay or redo.

**The service:**

- [ ] `curl -s https://<host>/health` answers `"healthy": true`, all of `poller`, `flusher` and
      `reminders` are `true`, and `version` is the commit you meant to run.
- [ ] The logs show `connected to Discord as` and `registered N slash commands`, and no
      `reporting unhealthy`, `Discord has not connected` or `giving up on delivery`.
- [ ] Only one copy runs: the old server is off, and `docker compose -f compose.prod.yaml ps` shows
      one `app`.

**The schema.** Each query should return what its comment says.

```sql
-- Exactly one row: the newest revision in the build that is running.
SELECT version_num FROM alembic_version;

-- Enum values the code does not know. Every query must return no rows. One bad value makes
-- every read of its table fail.
SELECT DISTINCT status FROM webhook_events
  WHERE status NOT IN ('PENDING', 'PROCESSING', 'PROCESSED', 'IGNORED', 'FAILED');
SELECT id FROM tracked_items
  WHERE github_object_type NOT IN ('PR', 'ISSUE', 'TICKET')
     OR status NOT IN ('NOT_REVIEWED', 'IN_REVIEW', 'BACKLOG', 'DONE')
     OR priority NOT IN ('HIGH', 'MEDIUM', 'LOW', 'UNSET');
SELECT id FROM item_assignments
  WHERE role_type NOT IN ('AUTHOR', 'ASSIGNEE', 'REVIEWER', 'REVIEWER_TEAM');
SELECT id FROM channel_mappings WHERE object_type NOT IN ('PR', 'ISSUE', 'TICKET');
SELECT id FROM identity_verifications
  WHERE purpose NOT IN ('LINK', 'REGISTER', 'UNREGISTER', 'BOARD');
```

**The queue.**

```sql
-- How much is in each state. PENDING and PROCESSING should fall to zero within minutes.
SELECT status, count(*) FROM webhook_events GROUP BY status;

-- Stuck for good. Must be 0.
SELECT count(*) FROM webhook_events WHERE status = 'PROCESSING' AND locked_until IS NULL;

-- Waiting with nothing to run. Must be 0.
SELECT count(*) FROM webhook_events WHERE status IN ('PENDING', 'PROCESSING') AND payload IS NULL;

-- Failed deliveries, newest first. Replay these from GitHub (section 8). Only those under
-- 3 days old can be replayed: GitHub lists no older ones.
SELECT github_delivery_id, event_type, attempts, processed_at, left(last_error, 120)
  FROM webhook_events WHERE status = 'FAILED' ORDER BY processed_at DESC;
```

**Everything else that holds work waiting to be done.** Compare these with what you expect, and
with the same queries on the dump if you restored one.

```sql
-- Pings still owed (see section 6 step 7).
SELECT count(*) FROM item_assignments WHERE notified_at IS NULL AND fulfilled_at IS NULL;
-- Reminders, and the next to go off.
SELECT count(*), min(due_at) FROM reminders;
-- Captured messages waiting to be published.
SELECT count(*) FROM logged_messages;
-- Threads still being logged.
SELECT count(*) FROM logged_conversations WHERE stopped_at IS NULL;
-- Two items pointing at one thread. Must return no rows.
SELECT discord_thread_id, count(*) FROM tracked_items
  WHERE discord_thread_id IS NOT NULL GROUP BY 1 HAVING count(*) > 1;
-- Open items with no thread. /refresh or the next event gives each one a new thread.
SELECT r.repo_name, t.github_object_type, t.github_object_number
  FROM tracked_items t JOIN repositories r ON r.id = t.repository_id
  WHERE t.discord_thread_id IS NULL AND t.github_state = 'open';
```

**The rows that only the database knew.** Count them, so you can tell people what to redo.

```sql
SELECT 'repositories' AS what, count(*) FROM repositories
UNION ALL SELECT 'channel_mappings', count(*) FROM channel_mappings
UNION ALL SELECT 'user_links', count(*) FROM user_links
UNION ALL SELECT 'verified_identities', count(*) FROM verified_identities
UNION ALL SELECT 'team_links', count(*) FROM team_links
UNION ALL SELECT 'muted_members', count(*) FROM muted_members
UNION ALL SELECT 'board_authorizations', count(*) FROM board_authorizations
UNION ALL SELECT 'reminders', count(*) FROM reminders;
```

**What came in while it was down:**

- [ ] Every delivery GitHub lists as failed for the outage has been redelivered, and after a
      restore every delivery from the dump time onwards
      ([section 8](#8-replaying-missed-deliveries)).
- [ ] `/refresh` in each server says nothing is left to mirror.
- [ ] Items closed or merged during the outage: run `/regenerate` in their threads, since
      `/refresh` redraws only open items.
- [ ] Boards read: the logs show no `could not read board` line for a linked board, and no
      `could not read the project board`. The first names the board number, its owner and the
      repository. Find the server bound to that repository with
      `SELECT discord_guild_id FROM repositories WHERE repo_name = '<owner/name>';`, run
      `/board show` there to see whose authorisation the board is read with, and have that person
      run `/board authorise`, or `/board link` again.

## 10. Known traps

The surprises above in one place, so they are not learned during an incident.

- **`deploy.sh` will not go back past a migration the old build does not have.** Its own
  rollback prints `NOT ROLLING BACK` and leaves the new build running, and `--rollback` or an older
  commit stops before changing anything. Going back needs a schema downgrade first
  ([the database is ahead of the code](#the-database-is-ahead-of-the-code)). Switching
  `SHANNON_IMAGE_TAG` by hand to an image older than the database has no such check, and leaves
  the bot down.
- **A deploy stopped halfway blocks every deploy after it** until
  `/opt/shannon/.deploy-run/deploy.sh --resume` or `--abort` finishes or undoes it. Use that copy,
  not the clone's ([scenario D](#the-deploy-was-interrupted)). A dropped SSH session does not stop a
  deploy: it runs detached, unless the clone is on a commit from before #325. Such a copy runs on
  the terminal until its checkout, and for the whole run if the target is from before #325 too.
- **A failed deploy on a bot that was down does not roll back.** It exits 2 and leaves the new
  build in place.
- **A deploy that Discord drops in the middle of rolls back a healthy build.** The script cannot
  tell a gateway outage that starts within its few minutes from a build that cannot connect, so it
  rolls back, and says Discord went down when the old build waits on it too. If Discord's API goes
  down, neither build can log in, and it exits 2.
- **GitHub never resends a failed delivery,** and it keeps only 3 days of them for *Redeliver*.
- **Captured conversations are dropped after about 2 hours of GitHub being down,** the same window
  as deliveries. A transcript GitHub answers and turns down is dropped after 6 refusals, about 25
  minutes.
- **Reminders that come due in a Discord outage longer than about 2 hours are dropped.**
- **Dropping an old board key makes every authorisation it wrote unreadable.** Nothing re-encrypts
  stored rows. Keep old keys unless they leaked.
- **Loading a dump with the bot running, or into a database that is not empty,** goes wrong: the
  bot acts on the old data meanwhile, and tables from a newer migration stay behind.
- **A dump from a newer build under an older image** cannot start: `migrate` cannot find the newer
  revision.
- **One unknown enum value makes a whole table unreadable,** not only the row it is in.
- **`/health` does not check the data or the queue.** Healthy with a stuck queue is possible.
- **Restoring an old dump re-sends pings and reminders,** and opens a second thread for items first
  mirrored after the dump. Deliveries GitHub counted as successful after the dump must be
  redelivered by hand.
- **Changing `POSTGRES_PASSWORD` in `.env` alone locks the bot out** of an existing database. Change
  the role's password in `psql` too.
- **A directory not named `shannon`** starts an empty Postgres beside the real one.
