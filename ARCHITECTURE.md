# How Shannon is built

This is a map of the code for somebody about to change it. It says what the parts are, how a GitHub
event becomes a Discord thread, why it is built this way, and what is still to do.

- [README.md](README.md) says what the bot does, every setting, every table and every route.
- [CONTRIBUTING.md](CONTRIBUTING.md) says how to set up, make a change, check it and propose it.
- [requirements.md](requirements.md) is the product brief: what the bot was asked to do, and where
  the build departed from it.

The refactors planned in #239 and #266 to #273 will move code around. When they do, this file
changes with them.

## The whole thing in one picture

```mermaid
flowchart LR
    github([GitHub])
    discord([Discord])
    caddy[Caddy]
    db[(PostgreSQL)]

    subgraph process [The main process]
        api["api/<br/>webhook, health and sign-in routes"]
        worker[delivery worker]
        loops["board poller, transcript flusher,<br/>reminder sender"]
        commands["commands/<br/>slash commands"]
        services["services/<br/>sync, notes, boards, reminders, transcripts"]
        bot["discord_bot/<br/>gateway and rendering"]
    end

    github -- webhook --> caddy --> api
    api -- "write it down, answer" --> db
    db -- "lease a delivery" --> worker --> services
    discord -- "slash command" --> bot --> commands --> services
    loops --> services
    services <--> db
    services -- REST --> github
    services --> bot -- "threads and messages" --> discord
```

Everything can run in one process: the Discord bot, the FastAPI app and every background loop. That
is the main process, and there is exactly one. Beside it there may be worker processes, which only
work through the queue ([More than one process](#more-than-one-process)). On a server, Caddy sits in
front of the main process. Caddy is the only part that faces the internet, and it gets the HTTPS
certificate. PostgreSQL holds both the data and the queue of deliveries. A delivery is one webhook
that GitHub sent, stored as a row.

There are two ways in:

- **GitHub sends a webhook.** The route writes it down and answers straight away. Later the worker
  leases a delivery (claims it for a set time, so nothing else takes it) and does the slow part.
- **A person runs a slash command.** The command calls the same services the worker does.

## Layers

### Where the code lives

Listed from the bottom layer up. A package only imports packages listed before it.

```text
shannon/
  config.py     settings, read from SHANNON_* variables. Imports nothing from the project
  logs.py       how a log line looks, which delivery it is about, and what is taken out of it. Plain
                values in, nothing but the standard library
  metrics.py    every number a process keeps and every value a label can take. Imports nothing from
                the project, and is the only module that imports prometheus-client
  domain/       enums, snapshots, errors, time and board rules. Imports nothing but the standard library
  db/           SQLAlchemy models, the engine and session, and stores/: the queries, mostly one
                store per table
  github/       the HTTP transport, the REST client and the project boards over it, App sign-in and
                installation tokens, link parsing. Never imports db/
    webhooks/   signature check, a parser per event, and the router that picks a handler
  discord_bot/  the bot client, the client with no live connection, the thread gateway, the
                permission gate, turning a message into Discord components, and capturing messages
                for a logged conversation
  services/     what the bot does, one module per job:
    sync/       one item into its thread: policies, staleness, notifications, announcement lines
    delivery/   the queue and the workers that drain it
    reminders/  writing a reminder down, and sending it when it falls due
    transcripts/  logging a Discord conversation and publishing it to GitHub
    locating.py   which thread an item is in, and which item a thread is
    stopping.py   how the worker, the poller, the flusher and the sender are asked to stop
    ...         boards, linking, verification (sign-in links), registration, reviews, notes and more
  api/          the FastAPI app and its routes: webhooks, health, metrics, OAuth sign-in
  commands/     the slash commands, which drive services the way the routes do
  runtime/      starting and stopping the process, and what /health reports
  container.py  the wiring: builds every long-lived object and hands each its parts
  main.py       builds the bot and the app, and hands them to uvicorn
  worker.py     the same for a process that only works through the queue
```

`api/` and `commands/` sit side by side and never import each other. `commands/` is not inside
`discord_bot/`. A command drives services for a person, so it is a way in, like a route. It is not
an adapter.

### The import rule

CI checks the layer order with `lint-imports`, against the contracts under `[tool.importlinter]` in
[pyproject.toml](pyproject.toml) (#203). They hold the order above, keep `api/` and `commands/`
apart, keep `github/` off the database, and keep FastAPI, discord.py and SQLAlchemy in their
layers. Four tests hold what a contract cannot say. These things hold it:

- `domain/` imports nothing but the standard library and itself. This lets the unit tests run with
  no database and no network. A test checks it
  ([test_domain_imports_nothing_else.py](tests/unit/domain/test_domain_imports_nothing_else.py)).
- A test checks that `config.py` imports nothing from the project
  ([test_config_is_only_configuration.py](tests/unit/test_config_is_only_configuration.py)).
- `github/` imports only `config.py`, `metrics.py`, `domain/` and itself from this project, and
  never the database. It reads what GitHub says, and a service writes it down: the
  account-to-installation map is kept by
  [services/installations.py](shannon/services/installations.py). A test checks it
  ([test_github_imports_no_database.py](tests/unit/github/test_github_imports_no_database.py)).
- `services/` imports nothing above it: not `api/`, `commands/`, `runtime/`, `container.py`,
  `main.py` or `worker.py`, and not discord.py, FastAPI, Starlette or uvicorn. Its one `httpx`
  import is the sign-in flow's. From SQLAlchemy it takes only the session and its errors, so the
  queries stay in the stores; the one exception is the advisory lock in
  [one_at_a_time.py](shannon/services/sync/one_at_a_time.py), which has no table behind it.
  `db/` and `discord_bot/` never import services. Inside services, `sync/` never imports the
  workflow, which drives it. A test checks all four
  ([test_services_import_nothing_above_them.py](tests/unit/services/test_services_import_nothing_above_them.py)).
- Libraries stay in their layer:
  - FastAPI is only used by `api/`, `runtime/`, `main.py` and `worker.py`.
  - discord.py is only imported by `discord_bot/` and `commands/`.
  - Inside `commands/`, only the functions discord.py calls name it: a command's callback and an
    autocomplete. The callback wraps its interaction once in a `DiscordInvocation`
    ([discord_bot/invocation.py](shannon/discord_bot/invocation.py)), and the guards, the replies
    and every helper take that. A test checks it
    ([test_only_callbacks_name_discord.py](tests/unit/commands/test_only_callbacks_name_discord.py))
    (#207).
  - No command imports SQLAlchemy.
  - prometheus-client is only imported by `metrics.py`.
- When a lower layer needs something from a higher one, the higher one hands it in. For example,
  the bot is given its error translator (`reply_for` in
  [commands/_replies.py](shannon/commands/_replies.py)) instead of importing it.

### Wiring, protocols and stand-ins

[container.py](shannon/container.py) builds the long-lived objects: the GitHub clients, the
database engine and session factory, the services, the worker, the loops and the commands. Two
things are built elsewhere:

- [main.py](shannon/main.py) builds the Discord bot and its thread gateway first, and hands the
  gateway to the container. The container needs a live Discord client.
  [worker.py](shannon/worker.py) does the same with a client that never connects.
- At startup, the lifespan builds its own health probe.

Services, stores and commands never build their own collaborators. They are handed them. When two
paths need the same service with different parts, the container builds it twice instead of adding
a flag. For example, `/refresh` gets a sync service built with no notifier, so it cannot ping
anybody.

Anything that talks to Discord or GitHub sits behind a `typing.Protocol` (an interface: the list of
methods a caller may use). The two big ones are declared next to the real adapter:

- `ThreadGateway` ([discord_bot/threads.py](shannon/discord_bot/threads.py))
- `GitHubClient` ([github/client.py](shannon/github/client.py))

Each is built from narrow roles. A caller names only the roles it uses. So a caller that only posts
to a thread cannot also rename one. A service that needs something smaller often declares its own
small protocol in its own module.

The GitHub side is split where it already had a seam (#210).
[github/transport.py](shannon/github/transport.py) is how a request goes out and how its answer is
filed: credentials, pages, redirects, rate limits and status codes. The typed calls in
[github/client.py](shannon/github/client.py) and the boards in
[github/projects.py](shannon/github/projects.py) share one transport, and no service is handed it.
`projects.py` stays one module: it is one board client and the parsing only that client does.
`client.py` stays one module too (#210): with the transport gone, it is one adapter whose methods
are each a path, a mapping and a policy for 404, and the role protocols sit beside it on purpose.

Tests replace the real classes with stand-ins: hand-written fake classes in
[tests/fakes/](tests/fakes/), not mocks. `IMPLEMENTATIONS` in
[test_stand_ins_match_what_they_replace.py](tests/unit/test_stand_ins_match_what_they_replace.py)
lists stand-ins and real classes next to the protocols they implement. The test checks that each
one listed still matches. Add a row when you add a stand-in. There are two exceptions:

- The real GitHub client (`HttpGitHubClient` in [github/client.py](shannon/github/client.py)), the
  sign-in flow ([services/verification.py](shannon/services/verification.py)) and the installation
  tokens call GitHub and Discord with a plain `httpx` client. Tests replace it with
  `httpx.MockTransport`.
- `DiscordThreadGateway` itself is tested against mocks of discord.py objects
  ([tests/unit/discord_bot/test_threads.py](tests/unit/discord_bot/test_threads.py)).

## One webhook, from GitHub to a thread

The README has the short version in
[How a delivery becomes a thread](README.md#how-a-delivery-becomes-a-thread). This section says
where each step lives in the code.

1. **Check it.** `POST /webhooks/github` ([api/routes/webhooks.py](shannon/api/routes/webhooks.py))
   reads the body (25 MB at most) and checks its HMAC signature
   ([github/webhooks/signature.py](shannon/github/webhooks/signature.py)). A bad signature gets
   401. With no secret set, the route refuses everything with 500.
2. **Skip what does not matter.** The router ([github/webhooks/router.py](shannon/github/webhooks/router.py))
   decides whether the bot acts on this event and action. If not, the route answers `ignored` and
   stores nothing. The list is `SUPPORTED_EVENTS` in [events.py](shannon/github/webhooks/events.py).
3. **Write it down.** The delivery and its body go into `webhook_events`
   ([services/delivery/queue.py](shannon/services/delivery/queue.py)). A delivery id seen before
   answers `duplicate`. The exception is a delivery that had failed: the queue takes it again, so
   GitHub's Redeliver button works. A full connection pool answers 503, not 500.
4. **Lease it.** To lease a delivery is to claim it for a while, so no other worker takes it. The
   worker ([services/delivery/worker.py](shannon/services/delivery/worker.py)) leases one
   delivery at a time by default, oldest first, and gives each 60 seconds at most. It leaves
   alone a delivery about an item that another worker holds a delivery about, so one item's
   deliveries keep their order however many workers there are. What a delivery is about is its
   `subject`, stored with it ([subjects.py](shannon/github/webhooks/subjects.py)). One worker
   chooses at a time, under an advisory lock that lasts as long as the choosing. After a failure
   the worker waits and tries again. The wait grows from 5 seconds up to 15 minutes, for 16
   attempts in all: about two hours. Where GitHub's rate limit asks for a longer wait, the worker
   waits that long, up to an hour. The worker drops a `PermanentError` at once.
5. **Parse it.** A parser in [github/webhooks/](shannon/github/webhooks/) turns the payload into a
   frozen snapshot from [domain/models.py](shannon/domain/models.py). The REST client makes the
   same snapshots, so a webhook and a command can share one sync service.
6. **Sync the item.** `ItemSyncService.sync` ([services/sync/items.py](shannon/services/sync/items.py))
   is the one path any item takes into Discord.
   - It holds a per-item lock in PostgreSQL ([one_at_a_time.py](shannon/services/sync/one_at_a_time.py)),
     so two writers of one item cannot interleave.
   - One transaction finds the repository and channel, updates the item and works out the message
     ([recording.py](shannon/services/sync/recording.py)). Who the message names, and who of them
     it may ring, is decided in [notifications.py](shannon/services/sync/notifications.py). The
     service puts the steps in order, speaks to Discord, and settles the thread's lock and archive.
   - The item's high-water mark is `github_updated_at`, the newest GitHub update time already
     stored. It stops an old delivery undoing a newer one
     ([staleness.py](shannon/services/sync/staleness.py)).
   - Discord is only called after the transaction commits.
   - What differs between pull requests, issues and board cards lives in a policy
     ([policies.py](shannon/services/sync/policies.py)), not in `if` statements.
7. **Post once.** Anything that must not appear twice is claimed in the database before it is
   posted. If the post fails, the claim is released. The claims live in two tables:
   - pings in `item_assignments` ([notifications.py](shannon/services/sync/notifications.py));
   - comments, reviews and announcement lines in `mirrored_notes`
     ([services/notes.py](shannon/services/notes.py),
     [announcements.py](shannon/services/sync/announcements.py)).
8. **Draw it.** A renderer in [formatting.py](shannon/discord_bot/formatting.py) returns a `Panel`
   ([panels.py](shannon/discord_bot/panels.py)), which carries no `discord.ui` object.
   - `formatting.py` holds all the renderers and stays one module by decision (#210): they share
     one private vocabulary and one set of escaping rules.
   - The `<t:…>` time helpers live in [timestamps.py](shannon/discord_bot/timestamps.py).
   - [layout.py](shannon/discord_bot/layout.py) is the only module that builds Discord
     components. It turns the panel into them.
   - Text from GitHub is made safe first ([safe_text.py](shannon/discord_bot/safe_text.py),
     [rich_text.py](shannon/discord_bot/rich_text.py)), so it cannot ping anybody or hide a link.
     That escaping leans on `discord.utils`.

A failure anywhere sends the whole delivery back to be tried again. So every step must be safe to
repeat.

The announcement lines run one after another, after the sync, in the order
[container.py](shannon/container.py) wires them. The order matters for one of them. The merge
stack line ([stacks.py](shannon/services/sync/stacks.py), #289) runs last:

- it reads GitHub, so an outage there cannot cost a line that rings somebody;
- on `closed`, the closing header comes before what the close did to the stack.

It does five things in order: a new base said in the pull request's own thread, a merge told to the
pull request whose branch it went into, GitHub's stacks, the chains made by hand, and the redraws
owed. The first two take no lock and read nothing from GitHub. The stacks and the chains share one
wait for their locks, and the stacks' are let go of before the chains' is taken.

**GitHub's stacks** come from GitHub, never from working out who targets whom. It sends no event when
a pull request leaves or moves in a stack, so that line reads the whole
stack on `opened`, `reopened`, `edited`, `closed`, `synchronize` and `stacked`, and compares it
with the rows:

- It holds the stack's own advisory lock from the read to the write, so two reconciles cannot each
  write down what their own answer showed. A row read under the lock that sits in a stack the lock
  does not cover widens it and starts again; the last round plans only the rows its locks cover.
  Only time spent waiting for a lock comes out of the wait, and no wait runs into the delivery's
  deadline: Postgres ends it first, and the delivery goes back. It also holds the delivered pull
  request's own key, so two of its deliveries never place it at once. A delivery whose payload and
  row name no stack still reads its row again under that key, since an older delivery of its own may
  be placing it. Every write is made only over the revision its plan read, which covers a row in no
  stack yet, under only its own pull request's key: should anything else have written it, the
  reconcile that lost writes nothing and is tried again.
- It posts first and writes after. Each line is keyed on the place revision it was planned from,
  which only a write of that layer's own place in a GitHub stack raises (a redraw owed does not, nor
  does a chain), and on what it says,
  so a retry says only what was not said, and a retry against a changed stack says the new line. A
  sibling thread that is gone or refused is skipped; any other Discord failure fails the delivery
  before anything is written. A block note is keyed on its stack and cause, a blocked note also on
  the close that caused it, so a second close is said and a retry is not. A close is said only from
  a list read on its own delivery that holds the closing layer, shows it closed and is of the stack
  its payload names: the open layers listed after it. The rows are never read for it, since layers
  leave and move with no event and a stored position cannot say which layer is above.
- An open row missing from the list keeps its place, since only its own delivery can say whether it
  left or merged, and is marked unlisted so the other layers' blocks leave it out. A merged or
  closed layer keeps its place as history. A landing is said only from a list that holds no open
  layer: a stack gone, or closed with nothing listed, says nothing, since it may have dissolved and
  the rows cannot show which layers left with no event before they merged. A delivery that a newer
  delivery of the same pull request that reads the stack has overtaken never tells its layer it
  left; a newer label, review request or draft switch does not count. Only a layer's own current
  delivery places it in a stack or moves it to another: the stack its payload names, at the place
  GitHub's list gives, or at the payload's place when that list does not hold it yet; a new position
  in the same stack waits for a list. Another layer's delivery only repositions a layer within the
  stack its row holds, or takes it out of the other blocks, and leaves alone a layer in no stack or
  in a stack it did not read. A layer not placed in a list's stack (in no stack yet, or in another)
  is told no note from that list. With no list to read, a payload that puts the layer in a stack it
  was not in (joined, or moved from another) is written, and every other row of both stacks owes a
  redraw; a new position in the same stack waits for the next list. Each write notes the thread its
  plan read the layer in; a layer found in another thread (a deleted one opened again, a thread
  moved) makes the other blocks of its stack owe a redraw.
- Blocks whose place changed are redrawn afterwards through `/regenerate`'s silent sync, inside a
  time limit of their own that is checked before each redraw, never by cancelling one mid-wait, and
  never past the delivery's deadline. Each redraw's read from GitHub is cut off whole: its HTTP
  calls and any wait behind another token mint, never a query or write in Postgres, so no cancel
  lands in a query. Its wait for the item is set in Postgres to end by the time limit, worked out
  once its connection is out of the pool, and is not started with no time left. What follows the
  wait (the row written, the edit in Discord) is left to a margin kept before the deadline. A redraw
  this delivery does not reach stays owed for the next one, and any sync that renders the block pays
  it. Whichever stack or chain a row is in, or none, the next lifecycle delivery of any pull request
  in the repository pays it. So a read GitHub does not answer ends the redraws: an outage costs each
  delivery one read's timeout, not five.
  A redraw that fails for good (a permission refused, the channel gone) counts as done, so one
  broken thread cannot hold a place in every delivery; that block catches up on its own next sync. A
  thread somebody deleted is opened again by the redraw, as `/regenerate` opens one.

**Chains made by hand** come from the rows ([chains.py](shannon/domain/chains.py)). GitHub knows of
none, and everything a chain is made of is a fact each pull request's own delivery wrote on its own
row: its branches and its state.

- Every chain of the repository is worked out again, whole, on each lifecycle delivery, and the rows
  that differ are written. So a link learned by a label or a `/refresh` is picked up by the next one.
- One thing the rows cannot say (#347). A layer that is no longer on the branch of the open one
  below it was moved by somebody, and leaves, or by GitHub, because that one merged and its own
  `closed` is still to come, and stays. So `in_doubt` names the lower one and GitHub is asked about
  it, once per delivery. Merged there, it is planned as merged, and its row is left to its own
  delivery. Not merged, gone or refused, the rows stand. With GitHub down, limiting or slower than
  `CHAIN_READ_SECONDS`, the delivery fails before any chain is written or told, since either guess
  can say something false. The lock below is let go of for the read, and the rows are read again
  after it. A landing in its own order leaves nobody in doubt and reads nothing. A merge whose
  `closed` is lost is asked about again on each delivery, until a `/regenerate` in its thread writes
  its row.
- One advisory lock per repository covers it, and it is always taken, with no look beforehand at
  whether there is anything to do. A pass already holding it may have read the rows before this
  delivery's sync committed, and nobody would read this one's row again.
- What everything stands on is worked out before any layer is attached. Attached as they are found,
  an open pull request waiting at a fork would take the place of a merged layer that another one
  stands on, and the layer above would be told nothing open is below it.
- A merged layer can make a new link, onto the open pull request whose branch it went into. A line
  that waited at a fork may have merged its bottom layer by the time the place is free, and the
  layers on it have to hear what becomes of the one below.
- The bottom note also asks whose branch the lowest layer went into. While an open pull request has
  it, one in a GitHub stack included, nothing is said and nothing is claimed. The same goes where
  the last pull request from it closed without merging. The default branch
  does not count, nor does one that work outside the chain had landed on before that pull request,
  such as `develop`.
- A chain write leaves alone the counter a GitHub stack's lines are keyed on. A line posted and not
  yet written would otherwise get a new key on its retry, and be said twice.
- A row whose payload named a GitHub stack is left out from that sync on (`pr_names_stack`). Its
  layers target each other's branches too, and would read as a chain until each was placed.

## One slash command

Take `/pr <link>` ([commands/sync_link.py](shannon/commands/sync_link.py)):

1. Discord calls the command's callback with a `discord.Interaction`. The callback wraps it in a
   `DiscordInvocation`, an `Invocation` that offers only what the commands read: who ran it,
   where, and the way to answer. Everything below takes the `Invocation`, so a test hands the
   same code a stand-in (#207).
   - Not a protocol the interaction satisfies by itself. pyright cannot match one: the
     interaction's `response` is a discord.py descriptor, and pyright compares the descriptor
     rather than what reading it returns. The wrapper reads it, and hands on what it read.
2. A shared guard ([commands/_guards.py](shannon/commands/_guards.py)) checks that the command was
   run in a server. Then it asks the permission gate
   ([discord_bot/permissions.py](shannon/discord_bot/permissions.py)) whether the member holds the
   tier the command needs.
   - A tier is one of Admin, Project Manager, Reviewer and Developer. A setting matches each tier
     to Discord roles.
   - [commands/_permissions.py](shannon/commands/_permissions.py) lists the tier each command
     needs.
   - If the member lacks the role and `SHANNON_GITHUB_ACCESS_GRANTS_TIERS` is on, the gate asks
     GitHub instead ([services/tier_grants.py](shannon/services/tier_grants.py)). For `/pr`,
     write access to the server's repository stands in for the Developer role. GitHub is asked
     only about an account the member proved with `/link`. If GitHub cannot be reached, the
     member is refused (#94).
   - The guard defers the reply before it asks GitHub, because Discord drops a command that gets
     no answer within three seconds (#94).
   - Commands that change things on GitHub, such as `/label`, then ask GitHub a second question:
     can the member's proved account write to the repository
     ([services/access.py](shannon/services/access.py))? A member who has not proved an account
     is let through on the role, unless `SHANNON_REQUIRE_PROVED_LINKS` is on. If GitHub cannot
     be reached, the role decides (#158).
   - `/pr` changes nothing on GitHub, so it skips the second question.
3. The command calls a service. Here, `ManualSync`
   ([services/sync/manual.py](shannon/services/sync/manual.py)) reads the item from GitHub's REST
   API. Then it calls the same `ItemSyncService.sync` as the worker.
4. If the service raises a `ShannonError` (the bot's own error type), `reply_for`
   ([commands/_replies.py](shannon/commands/_replies.py)) turns the error into the reply the
   member sees.

## What else runs in the process

Beside the HTTP API, the main process runs up to five long-lived tasks. Without a Discord token
there is no gateway and no reminder sender, and with `SHANNON_POLL_BOARDS` off there is no poller.

| Task | What it does | How often | If it dies |
| --- | --- | --- | --- |
| Discord gateway | The bot's connection to Discord. discord.py reconnects a dropped one by itself | Always | The process stops itself, and Docker restarts it |
| Delivery worker | Works the webhook queue, one delivery at a time, or up to four with `SHANNON_WORKER_CONCURRENCY` ([side_by_side.py](shannon/services/delivery/side_by_side.py)). Once an hour it also prunes (deletes) old deliveries and spent sign-in links | Every 2 s when idle | The process stops itself, and Docker restarts it |
| Board poller ([services/projects.py](shannon/services/projects.py), [services/card_fates.py](shannon/services/card_fates.py)) | Reads every linked project board and syncs card moves, on the one copy that holds the lead (#214). Follows a mirrored draft card that is archived, restored or deleted. A board whose GitHub or Discord call fails is logged, and the boards after it are still read | Every 2 s. A board too big for one page is read every 60 s. A board whose own read hits GitHub's rate limit is held until the limit is over. The others keep 2 s. A rate limit on moving a card is the App's, so it holds every board | Logged, shown in `/health`, not restarted |
| Transcript flusher ([services/transcripts/flush.py](shannon/services/transcripts/flush.py)) | Publishes logged Discord conversations to GitHub as one comment per batch | Checks every 5 s | Logged, shown in `/health`, not restarted |
| Reminder sender ([services/reminders/send.py](shannon/services/reminders/send.py)) | Sends `/remind` reminders when they fall due | Checks every 5 s | Logged, shown in `/health`, not restarted |

The board poller is two modules because it had one seam, following a card off the board, which is
[card_fates.py](shannon/services/card_fates.py) (#198). The rest of
[services/projects.py](shannon/services/projects.py) stays one module by decision (#210): it is
one pass over one board, and every half of that pass acts on the same read of it.

Only the gateway and the worker stop the process when they die
([runtime/supervision.py](shannon/runtime/supervision.py)). Docker restarts a container when it
exits, not when its health check fails, so exiting is the only way to get a restart. A task dies
when it ends. A task that hangs, or fails the same way on every turn, has not ended, so it stops
nothing and `/health` still counts it as running.

The other three are reported by [`/health`](README.md#http-surface) but do not fail it. Without
them, webhooks still arrive and threads are still written. Nothing they hold is lost:

- What the flusher has not published waits in its table.
- What the sender has not sent waits in its table.
- A card move the poller missed is found the next time a poller reads the board.

### More than one process

A worker process (`python -m shannon.worker`, [worker.py](shannon/worker.py)) is an extra pair of
hands for the queue (#215). It shares the main process's database and image.

| | Main process | Worker process |
| --- | --- | --- |
| How many | Exactly one | Any number, or none |
| Works the queue | Yes | Yes |
| Discord | Keeps the live connection | Signs in and sends requests, and never connects |
| Slash commands, webhooks, sign-in pages | Yes | No. It answers `/health` and `/metrics` and nothing else |
| Boards, transcripts, reminders | Yes | No |
| Starts without a Discord token | Yes | No |

What runs on a server ([compose.prod.yaml](compose.prod.yaml)):

| Service | How many | What it is |
| --- | --- | --- |
| `caddy` | One | The only one reachable from outside. It sends the public routes to `app` |
| `app` | Exactly one | The main process. It holds the one connection to Discord |
| `worker` | `SHANNON_WORKERS`, none by default | Worker processes. Only `prometheus` connects to them |
| `db` | One | PostgreSQL. It holds the queue, so the processes share nothing else |
| `migrate` | Once for each start | `alembic upgrade head`, before `app` and the workers start |
| `prometheus` | None by default, one if `.env` asks | It reads `/metrics` from `app` and each worker, and checks the alert rules. The bot does not need it |

If two main processes ever run at once by mistake, the boards still have one poller, because the
pollers elect one through the database (#214). Both would still act on every slash
command, so do not rely on it.

How it is made safe:

- **The queue keeps an item's deliveries in order** between all of them, in one process or in many.
- **A worker never tells Discord its slash commands**
  ([rest_client.py](shannon/discord_bot/rest_client.py)). It has none, and saying so would delete
  the ones the main process registered.
- **It has no list of the bot's servers**, because Discord sends that over the live connection. So
  it asks Discord whether the bot is in a server when that decides if a refusal is final.
- **It takes no delivery until it is signed in**, however long that takes. When its token is reset
  it hands back the delivery it has, without counting an attempt, and stops itself. The main
  process works on meanwhile.
- **It is a command and not a setting.** An image from before #215 would ignore a setting it does
  not know, and start as a second main process.

What it does not do:

- Order is kept for each item, not between items. When two pull requests of one stack merge at
  almost the same moment, a line that names the other one can be missing.
- Pull requests of one repository take turns while the lines about their stack are written. A
  repository that is busy on its own gains less from more workers.
- GitHub's and Discord's rate limits stay what they are.

### Starting and stopping

Startup, in [runtime/lifespan.py](shannon/runtime/lifespan.py):

1. Check that the database is reachable and has been migrated. If not, stop.
2. Load which threads are being logged, before any message can arrive. If that fails, stop.
3. Start the gateway (if there is a Discord token), then the worker, the flusher, the poller (if
   enabled) and the reminder sender (if there is a Discord token).

Steps 1 and 2 are each cancelled after 15 seconds. That is not a strict limit: closing the
connection after the cancel can take longer. Until startup is over the process serves nothing and
acts on no stop signal.

The worker waits for the gateway before its first delivery, because a delivery tried before Discord
connects only burns an attempt. It waits 5 minutes at most, then works the queue anyway. The
reminder sender waits for the gateway too, with no limit. The four loops share one stop signal,
`StopSignal` in [services/stopping.py](shannon/services/stopping.py), so a stop ends a wait for the
gateway, or a wait between passes, at once.

A worker process ([runtime/worker_lifespan.py](shannon/runtime/worker_lifespan.py)) checks the
database, signs in to Discord and starts its worker, which waits for the sign-in with no limit. It
shuts down through the same steps with one loop instead of four, so it needs less time.

Shutdown starts with a SIGTERM, from Docker or from the process itself. The steps run one after
another:

| Step | Longest wait |
| --- | --- |
| 1. uvicorn closes the port and waits for the requests still open. It cancels the rest | 10 s (`HTTP_GRACE_SECONDS`) |
| 2. Ask all four loops (worker, poller, flusher, reminder sender) to stop, then wait for each in turn. The worker finishes the delivery in hand and hands back any it has not started. With several at once, each finishes its own in the same 5 seconds. The flusher finishes the conversation in hand and starts no other | 5 s for each loop (`SHANNON_WORKER_SHUTDOWN_GRACE_SECONDS`), so 20 s |
| 3. Cancel the loops still running, all together. A worker cut off here still hands back its batch, the delivery in hand included | 12 s in all (`CANCEL_GRACE_SECONDS`) |
| 4. Close the Discord client, then end the bot's task, then close the HTTP clients and the database pool | 5 s for each of the three (`CLOSE_SECONDS`) |

That is 57 seconds at worst. The compose files allow 70 (`stop_grace_period`), and a test keeps
that number above the sum. A test also runs a shutdown in which everything is stuck, and checks
that steps 2 to 4 take exactly their share. Closing the health probe's engine comes last and is not
in the sum, because that engine keeps no connection open.

A step that fails, or is out of time, is logged and the next one still runs. One out of time is
cancelled and left. It is not waited for again, so an HTTP client or a pool that will not close in
its 5 seconds is left open.

What has no limit:

- **Code that blocks the event loop.** Every limit above is kept by that loop. On a `docker stop`,
  Docker kills the process after 70 seconds. When the process stops itself, nothing does.
- **The exit, when Python is process 1 of the container.** After the shutdown, uvicorn puts back
  the default action for SIGTERM and raises the signal again. Linux ignores that for process 1, so
  Python goes on to wait for every task the shutdown left behind, for as long as they take. The
  port is closed, the container still reads as "running", and nothing restarts it.

Both compose files set `init: true` for the second one. The init is then process 1, and the second
SIGTERM ends Python at once. An image started by hand needs `docker run --init`. With an init:

- Every clean stop exits with code 143, not 0. `restart: unless-stopped` restarts on either.
- Nothing runs after the shutdown. What has not finished by then is cut off, so a worker still
  handing back its batch after step 3 has until the end of step 4, and then those rows wait out
  their lease.

## Data

- **Stores** in [db/stores/](shannon/db/stores/) hold the database queries, grouped by table. A
  store never commits. The service opens the transaction, builds the stores it needs on that
  session, and commits.
- **Snapshots** in [domain/models.py](shannon/domain/models.py) are frozen dataclasses. The webhook
  handler first turns a webhook's payload into a snapshot. The sync then works on the snapshot. A
  few announcement lines need a field the snapshot does not keep, such as which label moved. They
  read that field from the payload, which travels beside the snapshot.
- **Migrations** in [migrations/versions/](migrations/versions/) are numbered by hand (`0001` and
  on). They run as their own step before the app starts (the `migrate` service in
  [docker-compose.yml](docker-compose.yml)), so two copies of the app never race to apply them. A
  test checks that they build exactly what the models describe.
- **Enums are stored as text** (`VARCHAR`), not as PostgreSQL enums, so adding a value needs no
  `ALTER TYPE`. The database does not check the values; the code does.
- **One server, one repository.** Every table that holds a server's choices is keyed by the Discord
  server. A repository can be registered to one server only, so a webhook always leads to exactly
  one server.

The tables themselves are in the README's [Data model](README.md#data-model).

## Errors

Services and adapters raise errors for their callers to handle. These errors all come from
`ShannonError` in [domain/errors.py](shannon/domain/errors.py). A few setup checks, such as
settings validation and the Discord startup check, raise a plain `ValueError` or `RuntimeError`
instead.

For a `ShannonError`, one rule decides what happens next:

- A `PermanentError`, such as a missing Discord permission, is recorded and dropped on the first
  try. It will not fix itself.
- Anything else is retried with the worker's backoff. This group includes a busy item, a thread not
  built yet, Discord being down, and every GitHub error.

Adapters turn their library's errors into these types, so services do not catch a discord.py or
httpx error. The one exception is the sign-in flow in
[services/verification.py](shannon/services/verification.py). It calls httpx itself and turns its
errors into a `VerificationError`.

In a command, `reply_for` turns the error into a message:

- Amber means "try again shortly".
- Red means "refused".
- An error it does not know gets "Something went wrong here", and the error is logged.

## Why it is built this way

Each reason below comes from the source it names. Where no source gives a reason, this section says
so.

**One process for the bot, the API and the loops.** The bot keeps a websocket open to Discord for
its whole life, and the worker is a loop that outlives every request. Both need a long-running
container anyway, so serverless was considered and rejected
([CHANGELOG](CHANGELOG.md#somewhere-for-it-to-run)). The cost: only one copy of the main process may
run at a time ([README](README.md#running-it-on-a-server)). Worker processes can run beside it.

**PostgreSQL as the queue.** GitHub gives a webhook 10 seconds and never sends a failed one again.
One `issues.opened` can take eight Discord calls. When the handler made them inside the request,
GitHub timed out and the event was lost. So the route only writes the delivery down, body
included, and the worker does the rest ([api/routes/webhooks.py](shannon/api/routes/webhooks.py),
CHANGELOG). Workers choose one at a time, so a second one takes different rows, and none about an
item the first one has. No source says why PostgreSQL was chosen
over a separate broker; it is the database the bot already has.

**Every step safe to repeat.** The queue delivers each event at least once, and GitHub does not
promise any order. So:

- writes are upserts (insert, or update the row if it exists);
- the thread pointer is a compare-and-swap (it changes only if it still holds the value read);
- posts are claimed before they are sent;
- a high-water mark (the newest event already applied) stops an old event undoing a newer one

([README](README.md#how-a-delivery-becomes-a-thread)).

**Discord only after the commit.** A transaction held open across a network call would let a slow
Discord block the database. A rollback would also throw away work Discord had already done
([services/sync/items.py](shannon/services/sync/items.py)).

**Protocols, stand-ins and one wiring point.** A stand-in is a fake that replaces Discord or GitHub
in tests. The services can run in tests with only those two replaced. The test checks each stand-in
listed in `IMPLEMENTATIONS` against its protocol, because a stand-in that drifts quietly removes a
path from what the tests can reach
([the test](tests/unit/test_stand_ins_match_what_they_replace.py)).

**A GitHub App, not a personal token.** Anybody with the Admin role in any server the bot joins
can run `/register`. A personal token would expose every private repository its owner can read. An
installation token sees one account ([config.py](shannon/config.py)).

**Boards are polled, as the person who linked them.** GitHub sends project webhooks only for boards
owned by an organisation, so the bot has to read a personal board. It reads it with the token of the
member who linked it. A card moved from Discord is moved with the token of whoever moved it. So
GitHub shows the right person, and one leaked token does not expose every board. The tokens come
from a separate OAuth App, because GitHub has no App permission for a personal board
([requirements.md](requirements.md#what-polling-costs-and-why-it-costs-that),
[who a board is read as](requirements.md#who-a-board-is-read-as)). The cost: requests every
2 seconds, and only one poller may run, because two pollers can undo each other's moves. Several
copies elect one through a lock in PostgreSQL
([db/poll_lead.py](shannon/db/poll_lead.py), #214).

**Sign-in goes through Discord before GitHub.** A link that went straight to GitHub was finished by
whoever clicked it. Every one-time link now asks Discord who holds the browser first, and a cookie
binds the link to that browser ([services/verification.py](shannon/services/verification.py),
[api/routes/oauth.py](shannon/api/routes/oauth.py)).

**Discord roles gate commands, and admins pass every gate.** Refusing a server administrator would
protect nothing: they can give themselves any role in two clicks
([requirements.md](requirements.md#permissions)). GitHub access can stand in for a role where the
deployment turns that on (`SHANNON_GITHUB_ACCESS_GRANTS_TIERS`, off by default; when on, it applies
to every server the bot is in; #94).

**GitHub first, then Discord.** A status or priority change updates GitHub first, then Discord, as
the spec asks ([requirements.md](requirements.md#required-behaviour)). The spec allows labels or
Project fields; no source says why labels were chosen. `/status` and `/priority` replaced eight
`/set_*` commands, which were eight entries to scroll past in the command picker. There are two
commands, not one, because a priority is not a status (#158).
[services/workflow.py](shannon/services/workflow.py) carries out that order and stays one module
by decision (#210). A status change is one sequence: every refusal before the first write, the
labels on GitHub, then the row, the thread and, for a move into or out of Done, its lock under the
item's hold. The board's card moves last, because the board mirrors the labels rather than
recording them. `/priority` and `/label` are shorter runs of it. Cutting the board steps out would
spread one ordering across modules.

**One bot, several servers.** The bot is invited to servers rather than built into one. So its
commands are registered globally, and every table that holds a server's choices is keyed by server
([README](README.md#one-bot-several-servers)).

**Only the board token is encrypted.** Everything else the bot keeps describes somebody; that token
acts as them. Encrypting the rest would break the indexes the bot queries it on, and would need key
management and a backfill. This is a deliberate choice, not an oversight
([requirements.md](requirements.md#what-anonymity-can-and-cannot-mean-here)).

**Caddy in front, no middleware.** GitHub sends private repository content in webhook bodies, so the
endpoint needs TLS. Caddy provides it. Caddy also closes `/docs`, `/redoc`, `/openapi.json` and
`/metrics`, which the app serves with nothing in front ([Caddyfile](Caddyfile)). The delivery id on
the log's lines is the one thing middleware was tried for, and it does not work there: uvicorn
writes the traceback of a crash, and the access line of that request, after any middleware has
ended. The webhook route sets the id itself (#216).

**A log line names its delivery by itself.** The webhook route and the delivery worker each say once
what they are working on, in a context variable, and every line written until they are done carries
it ([logs.py](shannon/logs.py)). No function passes an id along. Secrets, tokens and the values in a
database error are taken out where the line is written, so the libraries' lines are covered too.
Engines are built with `hide_parameters`, so an error does not hold those values to begin with
(#216).

**A number says how much, and the log says which.** A label is always a member of an enum in
[metrics.py](shannon/metrics.py), never a repository, a name, an id or the text of an error. Each
new value is a series kept until the process ends, and the page has no login. So an alert names a
kind of trouble, and the log line written at the same moment names the delivery. Recording cannot
fail: an error there would hand a finished delivery back to be done again. Each request is counted
where it is sent ([observing.py](shannon/github/observing.py)), because an httpx hook is not told
about one that never came back. Requests to Discord are counted in aiohttp's own trace, which
discord.py offers a place for and which is told ([observing.py](shannon/discord_bot/observing.py)).
discord.py also waits by itself when a limit is reached and says so nowhere, so the time a call
spends without a request under way is measured around it (#218).

**Monitoring is optional and never holds up the bot.** Prometheus takes memory a small server may
not have, so `.env` turns it on. Docker Compose pulls every missing image before it starts anything,
so a deploy starts the bot first and the monitoring by itself afterwards
([deploy.sh](scripts/deploy.sh)) (#218).

**A published image, deployed by hand.** CI builds and tests the image, and the server only pulls
it. Building on the server would ship something nobody tested and use a small server's memory
([compose.prod.yaml](compose.prod.yaml)).

**Locked dependencies.** A build without `uv.lock` ships whatever PyPI serves that day, not the set
CI tested ([Dockerfile](Dockerfile)).

**Two strict type checkers and 100% branch coverage.** Editors run Pyright, and CI runs Pyright and
mypy, so an error in the editor is an error in CI. Neither checker skips any file, and a test
keeps it that way
([test_the_checker_exemption_lists.py](tests/unit/test_the_checker_exemption_lists.py)). The
coverage number is a floor, not a target: statement and branch coverage are both 100% today, so
anything under it is a regression ([pyproject.toml](pyproject.toml)).

**`/health` reports work, not just that the port is open.** With a dead worker or a dropped gateway,
the endpoint still accepts deliveries, and no work for Discord gets done
([README](README.md#http-surface)).

## What comes next

This is the state in November 2026. The
[open issues](https://github.com/Canon-Regularis/Shannon-bot/issues) are always the latest word.

### Open for anybody

These are known and not done. Where the docs suggest a fix, it is given here. None has an issue
yet, so open one and agree the approach there before you write code.

- **A review handled before the request it answers** pings the reviewer for a review already given.
  Fix: let a review record that it happened even when the request row is not there yet.
- **A comment on an item that was never tracked** is dropped for good. Fix: reuse the hook that
  rebuilds a deleted thread. The cost: a GitHub call for every such comment.
- **A status label moved on GitHub** does not change the stored status. First decide whether GitHub
  or Discord wins, then write code.
- **`mirrored_notes` and `item_assignments` are never pruned.** Pruning is safe and easy to add once
  their size matters. It does not matter yet (CHANGELOG).
- **`/priority` cannot clear a priority** back to none. The docs suggest no fix yet.
- **A board owned by an organisation** would let the bot use `projects_v2_item` webhooks and drop
  the poller. That is the board owner's choice, not only a code change: those events are still in
  preview, and a new App permission pauses deliveries until an admin accepts it
  ([requirements.md](requirements.md#what-anonymity-can-and-cannot-mean-here)).

All fifteen known limitations are in the README's [Known limitations](README.md#known-limitations).

### Planned by the maintainer

Each of these is somebody's plan. Ask on the issue before you start one.

| Issue | What it is |
| --- | --- |
| #239 | A full refactor across every package: less repetition, clearer modules |
| #266 to #273 | The same, one issue per package: `api`, `commands`, `db`, `discord_bot`, `domain`, `github`, `runtime`, `services` |
| #180 | Rebuilding the account linking system (a draft) |
| #241 | Making all the documentation simple and consistent |
| #242 | A short `INSTALLATION.md` |
| #260 | A bug when assigning people to issues and pull requests |
| #228 | Components that do not show on some phones |

### Drafts waiting for a rewrite

Issues #211 to #226 carry the `awaiting re-write` label. The label means: ignore them for now. They
were written with an LLM and nobody has agreed them yet. They are listed so you know what may come
later. Do not start one until it has been rewritten and agreed.

- **Running it:** off-site backups (#211) and restore checks (#212).
- **Seeing what it does:** metrics for the queue (#217); service levels, and alerts that reach
  somebody (#219).
- **Supply chain:** pin Actions to commits (#220) and image digests (#221); check provenance at
  deploy (#222); scan images (#223).
- **Data and privacy:** write down the expand-and-contract migration rule (#224); let one person opt
  out of a logged conversation (#225); how long transcripts are kept, and erasing them (#226).

### Decided against

- **Encrypting every table.** See "Only the board token is encrypted" above.
- **Hiding a commit announced in two threads.** A pull request does not announce commits its base
  branch already has: one compare answers that for the whole push. A commit that came from any other
  branch is new to the pull request, so its line is true.
- **Checking each commit hash with GitHub.** It would take a call per hash. The bot recognises
  hashes by their shape.

### Picking one up

Start from the issue, as [CONTRIBUTING.md](CONTRIBUTING.md#before-you-start) says, and agree the
scope there before you write code.
[Where a change has to reach](CONTRIBUTING.md#where-a-change-has-to-reach) lists the other places a
change has to touch.
