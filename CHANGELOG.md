# Changelog

What has been built into Shannon Bot, and why. Most entries name the GitHub issue they close.

- The first sections are the stages of the plan, MVP 1 to MVP 5. Between stages there are
  checkpoints, where the work went back over what already existed instead of adding anything new.
- After that, each `##` section is either one change or one review pass (the "hunt", "look" and
  "pass" sections), which lists its separate findings under `###` headings.
- The newest entry is at the end of the file.
- New entries follow the shape in [CONTRIBUTING.md](CONTRIBUTING.md#a-changelog-entry). Older
  entries keep the shape they were written in.

Format loosely follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## MVP 1: pull request sync

Issues #2 to #26.

### Added

- **Project scaffolding** (no issue, required before anything else can install)
  - `pyproject.toml` with the runtime and dev dependency sets, pytest and ruff config.
  - `docker-compose.yml` running Postgres 17 for local development and the integration test tier.
  - `.env.example` listing every setting with placeholder values.
  - `shannon/config.py`, settings read from `SHANNON_`-prefixed environment variables.
  - `shannon/domain/`, the pure layer: status and priority enums, snapshot dataclasses,
    and the error hierarchy. Nothing in here imports the rest of the project, which is what
    lets the unit tests run with no database and no network.

- **PostgreSQL schema and initial migration** (closes #2)
  - Six tables: `repositories`, `channel_mappings`, `tracked_items`, `item_assignments`,
    `webhook_events`, `user_links`.
  - Alembic revision `0001` creates all of them. Verified against a live database by diffing
    the applied schema back against the ORM metadata.
  - Duplicate PR threads are blocked by a unique constraint on
    (`repository_id`, `github_object_type`, `github_object_id`) rather than by application code.
  - One repository per guild comes from a unique `discord_guild_id`. `github_repo_id` is unique
    too, so an inbound webhook resolves to exactly one guild. The side effect is that a
    repository cannot be registered in two servers at once.
  - Enums are stored as `VARCHAR` rather than native PostgreSQL enums, so later MVPs can add
    status and priority values without an `ALTER TYPE` migration. Written here at the time as
    "`VARCHAR` plus a `CHECK` constraint", which was never true of what the migration produced:
    `create_constraint` has defaulted to False since SQLAlchemy 1.4, so no CHECK is emitted and
    the column takes any string that fits. `varchar_enum` says so and the README says so; this
    line did not, and a later stage removed an enum value on the strength of it being true.
  - `user_links` is not in the original requirements table list. It was added because reviewer
    pinging needs a GitHub login to Discord account mapping and no other table holds one.

- **GitHub webhook endpoint** (closes #3)
  - `POST /webhooks/github`, reading `X-GitHub-Event`, `X-GitHub-Delivery` and
    `X-Hub-Signature-256`.
  - `EventRouter` maps an event type to the handler that owns it, so the HTTP route knows
    nothing about pull requests.
  - Unsupported events and unsupported actions return 200 with `status: ignored`. A non-2xx
    would have GitHub record a failure for something the bot was never going to act on.
  - GitHub's one-off `ping` event is acknowledged.
  - Missing headers, non-JSON bodies and non-object bodies return 400 with a specific message.

- **Webhook signature verification** (closes #4)
  - HMAC-SHA256 over the raw request body, compared in constant time.
  - Missing, malformed and mismatched signatures all return 401, and the body is never parsed
    or dispatched.
  - An unset `SHANNON_GITHUB_WEBHOOK_SECRET` rejects every delivery rather than waving them
    through.

- **Webhook idempotency** (closes #5)
  - Each delivery ID is claimed in `webhook_events` before the handler runs. A repeat delivery
    returns `status: duplicate` and never reaches the handler, so no second thread and no second
    tracked item.
  - The claim is a single `INSERT ... ON CONFLICT DO NOTHING RETURNING`, so two deliveries
    racing on the same ID cannot both win. Verified with eight concurrent claims against a real
    database.
  - A handler that raises releases its claim, so the delivery is not remembered as done. This
    was built expecting GitHub to send it again, which it does not. See the checkpoint below.
  - Duplicates are logged.

- **Pull request URL parser** (closes #7)
  - Pulls owner, repository and number out of a GitHub pull request link.
  - Accepts what people actually paste: no scheme, `www.`, a trailing slash, `/files`,
    `#discussion_r1`, a query string, and Discord's `<...>` embed suppression.
  - Rejects an issue link by name rather than as generic junk, because pasting one into `/pr`
    is a normal mistake.
  - Rejects other hosts, other schemes, missing numbers, and owner names GitHub would not allow.

- **GitHub API client** (closes #16)
  - `GitHubClient` is a Protocol. Commands and services depend on that, so nothing outside
    `shannon/github/` knows GitHub is reached over HTTP.
  - Fetches repositories and pull requests.
  - Failures come back as typed errors rather than raw HTTP: not found, auth, rate limit, and
    unavailable. A spent rate limit arrives from GitHub as a 403 and is told apart from a real
    permission problem by the `x-ratelimit-remaining` header.
  - A pull request response embeds its own repository under `base.repo`, which saves a second
    call. The client falls back to fetching the repository when it is missing.
  - REST payloads and webhook payloads are turned into the same snapshot type by one mapping
    module, so downstream code never branches on where the data came from.

- **`/register <github_repo_link>`** (closes #6)
  - Validates the link, fetches the repository from GitHub, and binds it to the guild.
  - The channel the command was run in becomes the home for pull request threads.
  - Rejects a guild that already has a repository, and a repository already bound elsewhere.
  - A rejected registration leaves no rows behind.

- **Discord permission checks** (closes #17)
  - Role names are read from configuration, so a server can call its reviewers whatever it
    likes without a code change.
  - `/register` needs admin or project manager. `/pr` needs developer, reviewer or project
    manager.
  - A guild Administrator passes every check, which also means the bot is usable in a server
    that never set the role names up.
  - Refused commands answer with the roles that would have worked.

- **Pull request webhook payload parser** (closes #9)
  - Turns a `pull_request` body into the same snapshot the REST client produces.
  - `review_requested` carries the person just added at the top level of the event, and their
    appearance in `requested_reviewers` is not guaranteed. That reviewer is folded in.
  - Out-of-scope actions and unusable bodies return nothing, which callers read as "no work"
    rather than as a failure. GitHub sends plenty of events this bot has no opinion about.

- **Discord metadata formatter** (closes #12)
  - Renders the metadata block that lives at the top of a thread.
  - Linked accounts render as Discord mentions, unlinked ones as plain GitHub usernames.
  - Empty authors, assignees, reviewers and tags read as `None` rather than as blanks.
  - Timestamps use Discord's own markup so each reader sees their own timezone.
  - Output is truncated to fit Discord's 2000 character limit.

- **Discord thread creation** (closes #11)
  - `ThreadGateway` is a Protocol, which is what lets the sync path be tested without a gateway
    connection.
  - Text channels and forum channels are both supported, because a server may keep pull
    requests in either.
  - Thread IDs and metadata message IDs are stored on the tracked item.

- **Discord thread update** (closes #13)
  - Edits the existing metadata message rather than posting a new one.
  - Renames the thread only when the title actually changed, because Discord rate limits
    renames hard.
  - A metadata message someone deleted is replaced and the new ID adopted.
  - No update path can create a second thread.

- **Pull request sync service** (closes #10)
  - One service, called by both the webhook pipeline and `/pr`, so a manually synced pull
    request and an automatically synced one cannot drift apart.
  - New pull requests get one tracked item at status `NOT_REVIEWED` and priority `UNSET`.
  - Existing ones are updated in place and keep their thread.
  - Author, assignees and reviewers are stored, and reassignment removes whoever is no longer
    on the pull request.
  - GitHub logins are stored lowercased. They are case insensitive on GitHub's side, and
    without normalising them the unique constraint would accept both `Octocat` and `octocat`.
  - Discord is called outside the database transaction. Holding a transaction open across a
    network call would let a slow gateway block the database, and a rollback would throw away
    work Discord had already done.

- **`/pr <pr_link>`** (closes #8)
  - Syncs a pull request by hand instead of waiting for a webhook.
  - Rejects links to repositories other than the registered one, and issue links, before
    calling GitHub at all.
  - Reports GitHub and Discord failures as messages rather than raising at the user.

- **Reviewer pinging** (closes #14)
  - Each reviewer is pinged once. `item_assignments.notified_at` is the record of who has
    already been told.
  - A reviewer who is removed and requested again gets pinged again, which is what re-requesting
    a review is asking for.
  - The stamp is written only after the message is out, so a Discord failure leaves the ping
    owed rather than silently swallowed.
  - Unlinked reviewers are still named in plain text, so the thread records who GitHub asked
    for even when nobody has run `/link` for them.
  - **`/link <github_username> [member]`** was added to populate the mapping. Not in the
    original requirements; reviewer pinging needs somewhere to read a Discord ID from. Anyone
    can link themselves, and speaking for someone else needs admin or project manager.

- **Closed and reopened pull requests** (closes #15)
  - A `State:` line in the metadata reading Open, Closed or Merged. GitHub reports only open or
    closed and carries merging as a separate flag, so the three-way answer is derived in one
    place.
  - Closing updates the existing thread and leaves it unlocked. Locking and `/SET_DONE` are
    MVP 3.
  - Closing does not touch the workflow status.

### Tests

- **Webhook parsing** (closes #18). All seven supported actions, plus a verbatim GitHub payload
  recorded to `tests/fixtures/payloads/` so the parser is checked against the real shape and not
  only against the test builder. Missing people, missing labels, nulls where lists belong,
  unparseable timestamps and deleted author accounts are all covered.
- **Pull request sync** (closes #19). Creation, update, repeated delivery, assignment churn,
  reviewer addition, label changes and closing. These run against a real PostgreSQL rather than
  fakes, because "a duplicate webhook does not duplicate state" is a claim about the database
  and a fake would only be testing the fake.
- **Webhook to thread creation** (closes #20) and **webhook to thread update** (closes #21).
  Full stack through the real HTTP endpoint: real signature check, real delivery guard, real
  router, real sync service, real database, with only Discord and GitHub faked.
- **`/register`** (closes #22) and **`/pr`** (closes #23). Command callbacks driven with a fake
  interaction, covering the permission gate, every error path, and the deferral that keeps
  Discord from dropping a slow interaction.

### Documentation

- **Local development guide** (closes #24). Setup, every setting, the Discord application, the
  GitHub webhook, the commands, which events are handled, how to run the tests, running in
  Docker, and troubleshooting. This changelog is the documentation; there is no `docs/`
  directory.
- The runnable entrypoint landed here too, since documenting how to run something requires it
  to be runnable: `shannon/container.py` wires the application in one place and
  `shannon/main.py` serves the webhook endpoint and the bot from a single process.
- **Container image and compose stack** (no issue, requested directly).
  - Two stage `Dockerfile`. The package is installed into a virtualenv and only that virtualenv
    is carried into the runtime layer, so pip's cache and the build inputs are not shipped.
    Runs as a non-root user.
  - The health check is a plain TCP connect, because the service deliberately exposes no health
    route and adding one would be MVP 1 scope it does not have.
  - `docker compose up -d --build` brings up PostgreSQL, applies the migrations and starts the
    bot. `migrate` runs to completion before `app` starts, so the schema is never applied by two
    replicas racing each other at boot.
  - Compose overrides the database URL to `db:5432`. The 5433 host mapping exists only for
    reaching PostgreSQL from outside the compose network.
  - `.dockerignore` keeps the build context to what the image needs, and keeps `.env` out of it.

### Security

- **Credentials are `SecretStr`** rather than plain strings. Printing, logging or serialising the
  settings object now shows asterisks. Before this, `repr(settings)` returned the Discord bot
  token, the GitHub token, the webhook secret and the database password in full, so a single
  careless `logger.debug` of the configuration, or any traceback that happened to render the
  object, would have put all four into the logs. Covered by `tests/unit/test_config_secrecy.py`,
  which asserts the masking through `repr`, `str`, `model_dump`, JSON and an actual log call.
- **Removed the `test_database_url` setting.** It was never read by the application, the test
  harness takes `SHANNON_TEST_DATABASE_URL` straight from the environment, and it put a database
  password into every settings repr.
- **Database credentials in `docker-compose.yml` are variables** with throwaway local defaults,
  so a real password can be set in `.env` without editing a tracked file.
- **`.gitignore` covers every `.env` variant**, not just `.env` and `.env.local`. A bare `.env`
  rule would have missed `.env.production`. Key material (`*.pem`, `*.key`, `*.p12`, `*.pfx`,
  `secrets/`) is ignored too, in both git and the Docker build context. Anything copied into an
  image stays in that layer even if a later step deletes it.
- Audited: no credential-shaped string appears in any tracked file or anywhere in the git
  history, and `.env.example` holds placeholders only, which a test now enforces.

### Changed

- **MVP 1 cleanup** (closes #25)
  - Removed six package `__init__.py` re-export facades. Every module imported from the
    concrete module, so they were indirection with no consumers.
  - Removed `create_all` and `drop_all` from `db/session.py`, `RepositoryStore.get_by_full_name`,
    `ItemAssignmentStore.link_discord_user`, and `PermissionDeniedError`. None were called.
  - Removed the `GuildMember`, `NamedRole` and `Permissions` protocols from `permissions.py`.
    The gate reads members with `getattr` so that an object that is not a guild member resolves
    to no permissions rather than raising, which left those protocols as decoration.
  - Fixed a `ReviewerNotifier` annotation in `pr_sync.py` that referenced a name the module
    never imported. Postponed annotation evaluation was hiding it.
  - Pulled the repeated integration test setup into `tests/integration/conftest.py` and
    `tests/support/db.py`.
  - Swapped the integration tier off `NullPool`, which was paying a fresh connection handshake
    for every session a service opened. The suite went from roughly 95 seconds to 59.

### Verified

- **MVP 1 acceptance** (closes #26). Every item on the issue #26 checklist walked, along with
  the deliberate departures from the issue text and the known limits.
- 301 tests pass with a database, 201 pass and 100 skip without one, so a fresh clone gets a
  green run with no Docker.
- The migration was applied to an empty database, rolled back to base, and applied again. The
  applied schema was diffed back against the ORM metadata and matched exactly.
- `ruff check` and `ruff format --check` clean.

### Continuous integration

- **`uv.lock`**, so CI installs the same versions every run instead of whatever resolved that
  day. Installs use `uv sync --locked`, which fails on a lock that no longer matches
  `pyproject.toml`.
- **`.github/workflows/ci.yml`**, four jobs in parallel behind one required check:
  - Lint and format, with findings reported as inline annotations on the diff.
  - Tests on Python 3.12, 3.13 and 3.14 against a PostgreSQL service container, plus a second
    run with no database to prove the integration tier skips rather than fails on a fresh
    clone.
  - Image build with a layer cache, then a real smoke test: apply migrations from the image,
    start it, wait for the health check, post a correctly signed webhook and expect 200, post
    an unsigned one and expect 401.
  - Dependency audit against known vulnerabilities, and a secret scan over the full history.
  - Pull request runs cancel their own superseded runs; runs on main do not, because they gate
    releases. Runs on main also stopped running in full for a tree that has already been
    through this workflow and passed, which is the stage at the end of this file.
- **`.github/workflows/release.yml`** publishes the image to GHCR with signed build provenance
  and an SBOM. Pushes to main publish `edge` for amd64; version tags publish semver tags for
  amd64 and arm64, since arm64 goes through emulation and is only worth paying for on a real
  release.
- **`.github/dependabot.yml`** for Python, actions and base image updates, with routine bumps
  grouped into one pull request.
- **Migration tests** (`tests/integration/test_migrations.py`) covering the failure this
  project is most exposed to: an ORM change landing without a matching revision. Applies
  migrations to a throwaway database, diffs the result against the models, rolls back, and
  reapplies. Also asserts there is exactly one head, since two make `upgrade head` ambiguous.

### Fixed

- `migrations/env.py` called `fileConfig` without `disable_existing_loggers=False`, so running
  Alembic in the same process as the application silenced every application logger. Only
  visible once something ran migrations in-process, which the new migration tests do.
- `alembic.ini` used the deprecated `version_path_separator` key, now `path_separator`.

---

## MVP 2: GitHub issue sync

Issues #27 to #53. No migration: `tracked_items.github_object_type`,
`channel_mappings.object_type` and `tracked_items.priority` already carried `ISSUE` and priority
values, so MVP 1's schema absorbed MVP 2 unchanged. That is the payback for choosing `VARCHAR`
over native PostgreSQL enums.

### Changed

- **One sync service for both kinds of item** (closes #32, #52)
  - `ItemSyncService` holds the orchestration that is the same for pull requests and issues:
    find the repository, find the channel, create or update the tracked item, store the people,
    resolve mentions, write the thread, ping whoever is owed a ping.
  - A `SyncPolicy` holds the handful of decisions that differ. `PullRequestPolicy` and
    `IssuePolicy` differ in seven places: which roles are stored, how status moves, where
    priority comes from, whether the thread locks, who gets pinged, how the metadata is
    rendered, and the object type. MVP 4's project tickets become a third policy rather than a
    third copy of the orchestration.
  - All 351 MVP 1 tests passed against the generalised service without being changed, which is
    the evidence the refactor was faithful.
  - The two webhook handler modules were near-identical and collapsed into
    `build_item_handler(service, parse)`; `pr_sync.py` and `issue_sync.py` were deleted.
  - `ReviewerNotifier` became `ActorNotifier` with the role and the wording injected. Pinging a
    reviewer and pinging an assignee were the same mechanism with different words.
  - `pull_request_thread_name` and `issue_thread_name` had identical bodies and are now one
    `thread_name`.

### Added

- **Issue priority from labels** (closes #37). `priority: high`, `HIGH_PRIORITY`, a bare
  `HIGH`, and synonyms like `urgent` and `minor` all resolve. Several priority labels at once
  resolve to the highest, so a mislabelled item is escalated rather than buried. No priority
  label means `UNSET`.
- **Issue URL parser** (closes #28). The mirror of the pull request parser, sharing its path
  splitting. A pull request link pasted into `/issue` is rejected by name, and the reverse
  still holds.
- **Issue fetching** (closes #30). `get_issue` on the GitHub client. It rejects a number that
  turns out to be a pull request: GitHub serves pull requests from the issues endpoint, marked
  only by a `pull_request` key, and without the check `/issue` pointed at a pull request would
  track it a second time under the wrong type.
- **Issue webhook parsing** (closes #31, #27). `issues` events are routed and parsed into the
  same snapshot shape the REST client produces. Six actions are handled: opened, edited,
  closed, reopened, labeled, assigned.
- **Issue metadata formatter** (closes #36). The same block as pull requests minus the
  reviewers line, because GitHub issues have no reviewers and an always-empty field is noise.
- **Issue threads** (closes #33, #34, #35, #38). Issues are stored in `tracked_items` under
  `github_object_type = ISSUE`, so an issue and a pull request sharing a number stay separate
  rows. Author and assignees are stored; reviewers never are. Threads are created in the
  issue channel, updated in place, and renamed only when the title actually changed.
- **Assignee pinging** (closes #39). Each assignee is pinged once, on the same
  `notified_at` mechanism as reviewers. Reassignment pings the new person and not the old one.
- **Close and reopen** (closes #40). Closing sets status to `DONE` and locks the thread;
  reopening unlocks it and sets status back to `NOT_REVIEWED`. Reopening only resets a status of
  `DONE` rather than forcing `NOT_REVIEWED` on every sync, so MVP 3's status commands will not
  be overwritten by the next webhook.
- **Comment mirroring** (closes #41). `issue_comment.created` is posted into the thread of
  whatever it was left on, with the commenter, a quoted and truncated body, the timestamp and
  the link. Comments on pull requests are mirrored too, not only issues.
- **Review mirroring** (no issue; `requirements.md` lists the event). A submitted
  `pull_request_review` is posted into the pull request's thread, saying whether it approved,
  requested changes or left a review, with the body quoted the same way a comment's is. An
  approval with no body still posts, because the verdict is the point. Reviews do not move the
  workflow status; approving is not `/SET_READY_FOR_MERGE`, which arrives in MVP 3.
  - GitHub reports the verdict lowercased on webhooks and uppercased on the REST API, so it is
    normalised on the way in and nothing downstream has to know.
  - Finding the thread is identical work for a comment and a review, so `ItemNoteMirror` does
    it once and only the rendering is injected. `CommentMirror` was folded into it.
- **`/issue <issue_link>`** (closes #29, #42). Same permissions as `/pr`: developer, reviewer or
  project manager. The manual sync service is now shared, parameterised by the link parser and
  the fetch, so `/pr` and `/issue` cannot drift apart.
- **`/set_channel <type> <channel>`** (no issue). Issues need a channel of their own and
  `/register` only ever mapped pull requests. Needs admin or project manager. Only text and
  forum channels are accepted, because nothing else can hold a thread.
- **Issues fall back to the pull request channel** when nothing has been mapped for them, so a
  guild that ran `/register` and nothing else still sees its issues. `/set_channel` moves them
  out when a server wants them separate. The fallback lives in
  `ChannelMappingStore.resolve`, kept distinct from `get`, which still answers only what was
  actually configured, because `/set_channel` needs the literal answer.
- **Assignee, label and reviewer removals are mirrored** (`unassigned`, `unlabeled`,
  `review_request_removed`), alongside the additions they undo. Handling only one half left a
  thread claiming someone was still assigned until some later event happened to correct it.

### Security

- **Mass mentions are suppressed** on everything the bot sends. GitHub comment bodies are
  mirrored into Discord, so a comment containing `@everyone` would otherwise ping the whole
  server. Only the user mentions the bot builds itself resolve.

### Fixed

- **Locking no longer archives the thread.** Archiving hides a thread and makes every later
  edit fail, and a closed issue still receives label and assignment events that have to reach
  its metadata. Caught by a test asserting a second close still updates.
- **A removed reviewer is no longer put straight back.** `review_request_removed` names the
  person removed in the same `requested_reviewer` field a request uses, and the fold that makes
  `review_requested` work would have undone the removal. The fold now only runs for
  `review_requested`.

### Tests

- 520 passing, up from 351. Without a database, 355 pass and 165 skip, so a fresh clone still
  goes green with no Docker.
- Issue URL parsing (#43), webhook parsing (#44) against a recorded GitHub payload, sync
  service (#45), webhook to thread creation (#46) and update (#47), close and reopen (#48),
  comment mirroring (#49), and the `/issue` command (#50).
- Comment matching is covered for pull requests specifically, because that is the case the
  number lookup exists for.

### Departures from the issue text

Three, each deliberate.

- **`/set_channel` exists at all.** No issue asks for it. Issues need somewhere to post and
  `/register` only ever mapped pull requests, so without it the requirements' own table of
  per-type channels could not be filled in.
- **More webhook actions than the issues list.** Issue #27 names six issue actions and issue #9
  named seven pull request actions, none of them removals. Handling only the additions left a
  thread claiming someone was still assigned, or still carrying a label that had been taken
  off, until some later event happened to correct it. `unassigned`, `unlabeled` and
  `review_request_removed` are handled for that reason.
- **Comments are mirrored for pull requests as well as issues.** Issue #41 speaks only of
  tracked issues, but GitHub sends one event type for both and the lookup is identical, so
  restricting it would have meant deliberately dropping pull request comments.

### Known limits

- **Issues land in the pull request channel until `/set_channel issue` is run.** That is the
  fallback working rather than a failure, but a server that wants them separate has to say so.
- **Review edits and dismissals are not mirrored**, matching how comment edits are treated: the
  thread records what was said when it was said.
- **Inline review comments are not mirrored.** `pull_request_review_comment` is a separate
  event and appears nowhere in the requirements. A review that only carries inline notes posts
  as "left a review" with no body.
- **Comment edits and deletions are not mirrored**, so a comment in Discord records what was
  said when it was said.

### Verified

- **MVP 2 acceptance** (closes #53). `/issue` works, issue webhooks create and update threads,
  duplicate deliveries do not duplicate anything, assignee pinging works where links exist,
  priority is read from labels, closing locks and reopening unlocks, comments sync, PostgreSQL
  state is correct, and MVP 1 pull request sync still works.
- `alembic upgrade head` is a no-op and `alembic heads` still reports `0001`, confirming MVP 2
  added no revision. The migration-versus-models test still passes.
- `ruff check` and `ruff format --check` clean.
- No MVP 3 or MVP 4 functionality: no status or priority commands, no GitHub Projects sync.

---

## Checkpoint after MVP 2

Pull requests and issues both sync now, so this was a good moment to stop adding features and
go back over everything already built. Five things turned out to be broken. One of them was
bad enough to undo work in front of people.

### Fixed

- **A webhook arriving late could undo what a newer one had already done.** GitHub does not
  promise to deliver events in order, and a redelivery someone triggers by hand can turn up
  long after the event that replaced it. Acting on one of those put an old title back. Worse, a
  late `closed` shut an issue that had just been reopened, relocked its thread and set the
  status back to `DONE` in front of whoever had reopened it. Anything describing an item as it was before what we
  already have is now ignored.

  Three things deliberately do not count as late. An item with no thread yet, because skipping
  it would mean it never gets one. A missing timestamp on either side, because that proves
  nothing either way. And two events sharing a timestamp, because a burst of changes inside one
  second all carry the same one and all of them are real.

- **A comment could have landed on the wrong item.** Comments and reviews are matched by number
  rather than id, and nothing checked whether the match was an issue or a pull request.
  Numbers are unique per repository on GitHub, so it would have taken odd data to actually go
  wrong, but the payload says which kind it is and there was no reason not to use it.

- **A bad Discord token failed quietly.** The connection died with nothing in the log while the
  webhook endpoint carried on answering normally, so everything looked healthy and nothing
  reached Discord. It now says why it stopped.

- **An `assert` was doing real work in `ManualSync`.** Assertions disappear when Python runs
  with `-O`, and this one was the only thing stopping a missing item number getting through. It
  raises properly now.

- **Events we ignore were being written to the database.** Repositories emit pushes, stars and
  forks all day, and every one of them added a row to the delivery log. There is nothing to
  protect against a repeat of something we would drop anyway, so only events that can actually
  do something get recorded.

### Changed

- **A sync now says what it did.** `sync` used to return nothing to mean three separate
  things, and the `/pr` and `/issue` commands had to guess which. An unregistered repository
  and a late delivery would have produced the same, wrong, message. They have names now.
- The database step hands back either work to do or the answer itself, so the object passed
  between the two halves no longer carries fields that mean nothing in half the cases.
- Dropped a return value nobody read and an argument that was always passed, on the assignment
  store.
- The rule about late deliveries lives on its own now, with quick tests of its own covering
  timezone offsets and missing offsets. Reaching those through the database tests would have
  been slow and roundabout.

### Second look

Another pass over the whole repository, this time over the parts the first one had not read
closely.

- **A timestamp without an offset would have rendered wrong.** `datetime.timestamp()` reads a
  naive value as local time, so a Discord timestamp would have been out by whatever offset the
  host happened to run in, and silently different between machines. GitHub sends offsets, so
  nothing was visibly broken, but the parser now settles the question at the boundary and
  everything downstream gets an aware value. `domain/time.py` holds the one rule, shared with
  the late-delivery check that needed the same thing.
- **A merged pull request said it was not closed.** Merging closes a pull request on GitHub,
  and `closed` answered on the displayed state, which reads `merged`. Nothing asked the
  question yet, so nothing was wrong in practice, but it was waiting for whoever asked first.
- Pull requests and issues now share one snapshot type for the ten fields they have in common,
  rather than declaring them twice. Same for the code that reads those fields out of a GitHub
  payload, which was two near-identical blocks that could have drifted into validating
  slightly differently.
- The message formatters were three pairs of nearly the same function: the two metadata
  blocks, the two ping messages, and comments against reviews. Each pair is now one function
  with the wording passed in, so the two kinds of thread cannot drift apart by accident.

### Third look

This pass went at the database layer and the services around it, which the first two had read
past. Both findings were crashes reachable by ordinary use.

- **`/link` crashed when someone took over a GitHub name another account already held.**
  A guild can only have one row per GitHub name and one per Discord account, and those two
  halves can sit on two different rows. Editing one of them in place collided with the other,
  and the error came straight back out of the command. Two people linking themselves and then
  one claiming the other's name was enough to trigger it. The pairing is now written fresh
  after clearing whatever held either half.
- **Several webhooks arriving at once for a brand new item crashed all but one of them.**
  GitHub fires `opened` and `labeled` together for anything opened with labels, and they carry
  different delivery ids, so the duplicate guard passes both. Both then found no tracked item
  and both tried to insert one. A burst of six left five failing on the unique constraint,
  which in production means a run of 500s and those events gone for good. The insert carries
  its own conflict handling now, the same way the delivery log already did.
- **Two people running `/register` at the same moment** hit the same shape of problem, and the
  loser now hears the same thing it would have heard a second later rather than an unhandled
  error.
- Dropped `TrackedItemStore.create`, which nothing called once the race-safe version replaced
  it.

### Fourth look

Three read-throughs had stopped turning anything up, so this one changed method. Property
tests generate inputs rather than relying on the ones someone thought to write down, and
`tests/unit/test_properties.py` states what should hold for every input rather than for a
handful.

- **`/pr [` crashed the command.** An unbalanced square bracket looks like a malformed IPv6
  host, so the URL parser raised `ValueError` instead of answering. The command only expects
  its own error type, so the interaction failed with nothing useful shown. Hypothesis found it
  on its first run, from a single character. Any link the parser cannot read now comes back the
  same way.
- The four webhook parsers are now checked against arbitrary generated JSON, several hundred
  shapes each. They already held up, checked rather than assumed: these read
  untrusted input off the network, and one that raises takes the request down with it.
- Properties now cover the things that are easy to believe and hard to check by reading. Label
  order never changes the priority. Adding labels never lowers it. A snapshot is never stale
  against itself, and of two different instants exactly one is stale against the other. Every
  rendered block fits inside Discord's limit, and a thread name is never empty whatever the
  title.

### Fifth look

Reading had run dry and the generated inputs had been tried, so this one looked at what the
database is actually asked to do. Both findings were invisible at the scale anything had been
tested at, and both get worse as a repository fills up.

- **Every fetch of a tracked item quietly loaded its assignments.** The relationship was set to
  load eagerly, and nothing ever read it: assignments are always fetched through the store, one
  role at a time. It was two wasted round trips on the hottest path in the project, on every
  webhook. Reaching for the relationship now raises instead, so anyone who wants it in future
  finds out rather than paying for it silently. A repeat sync went from ten statements to
  eight.
- **Finding an item by number scanned the whole repository.** Comments and reviews look items
  up that way, because GitHub reports a pull request's issue id in those payloads. The unique
  constraint leads with the repository, so the planner was matching on that and then filtering
  every row for the number. Fine with a handful of items, linear in the repository once there
  are thousands. Migration `0002` adds the index, and the plan now matches on both columns with
  nothing left to filter.
- Both are pinned by tests that read the query log and the query plan, rather than trusting
  that they stay fixed.

MVP 2 needed no migration at all. This is the first one since the original schema, and it adds
an index rather than changing anything that is stored.

### Sixth look

The five looks before this one went after bugs in the code. This one found something else: an
assumption the code had been built on that is simply not true.

**GitHub does not redeliver failed webhooks.** Their documentation says so outright, and a
delivery counts as failed if the endpoint takes more than ten seconds. Four places in this
project said otherwise, two of them code comments justifying their logic with it.

That mattered because the handler did all of its work inside those ten seconds. A single
`issues.opened` makes up to eight Discord calls, and `thread.edit(name=...)` is rate limited to
two renames per ten minutes, where discord.py sleeps on the 429 rather than failing. So a busy
moment, a Discord hiccup, or one rename too many meant GitHub timed out, recorded a failure and
never tried again. Only a hash of the body was stored, so it could not be replayed from this
side either. The event was gone.

- **The endpoint no longer does the work.** It checks the signature, writes the delivery down
  and answers, which takes a couple of milliseconds and touches nothing that can be slow. A 200
  now means the delivery is safely recorded, not that the thread appeared. Where it did appear
  is in the worker's log and in the row's own status.
- **`webhook_events` became a queue rather than a log.** Migration `0003` adds the body, the
  attempt count, when it is next eligible, its lease and the last error. Everything is nullable
  or defaulted, so it applies to a live table with nothing to backfill.
- **A background worker does the work.** It runs beside the bot in the same process, takes a
  batch and handles it one delivery at a time in arrival order, so two events for the same item
  keep theirs. A failure waits and comes back, doubling each time up to fifteen minutes, and
  gives up after ten attempts with the reason recorded. That rides out roughly two hours of
  Discord being unreachable. Each delivery has its own timeout, so a handler that hangs on a
  rate limit cannot wedge everything behind it.
- **A worker that dies does not strand its work.** Deliveries are leased rather than simply
  marked, so anything a killed process was holding comes back once the lease runs out. Leasing
  uses `SELECT ... FOR UPDATE SKIP LOCKED`, which means a second worker takes different rows
  rather than the same ones. Only one runs today; this keeps a second one from being a problem
  later.
- **Bodies are pruned after seven days.** They hold issue titles, comment text and author names
  from private repositories, so they do not sit there indefinitely. Anything still waiting is
  left alone however old it is.

Ordering across deliveries was already handled, by the staleness guard from the first look.
That was written for a rare reordering and is now load bearing.

### Also in this pass

Three things that had been noticed before and left, plus two found on the way through.

- **Two people running `/set_channel` at once** would have both found nothing mapped and both
  inserted, and the second would have hit the unique constraint. Same shape as the two races
  already fixed, and the last one of them.
- **A message trimmed to Discord's limit could be cut mid-markdown**, leaving `**` hanging open
  and everything after it rendering as one long bold run. Trimming now stops at a line boundary,
  since each line is built balanced on its own.
- **A label with a backtick in its name broke the code span it was rendered into**, and the rest
  of the line came out as prose. GitHub allows those. The fence is now longer than any run of
  backticks inside the name, which is markdown's own answer to this.
- Every deadline in the delivery table is now set and read against the database clock. Two of
  them were being written from the application's, which would have a worker on a host whose
  clock had drifted hold a lease for longer or shorter than it believed.
- The property tests no longer fail on timing. Hypothesis fails an example that runs longer
  than its deadline, and the first call into a module pays for importing it, so a green suite
  could go red on the same code. What those tests assert is what holds, not how fast.

### Seventh look

This one went looking in the places the previous six had no reason to visit: what Discord does
on its own when nobody is watching, and what happens to an item after somebody deletes
something by hand. Seven defects, six of which end with an item going permanently quiet in
Discord while everything on the GitHub side looks fine.

- **A thread nobody talked in for a day stopped receiving updates for good.** Discord archives
  a quiet thread by itself after its auto-archive window, and then refuses every edit to it. The
  bot never set that window, so it got the one day default, and a pull request nobody discusses
  for a day is completely ordinary. The first event after the archive failed, the worker retried
  it for two hours and gave up, and so did every event after that. Threads are now opened with
  the longest window Discord offers, one week, and every write reopens the thread first if it
  needs to. Locking does the reopening in the same call rather than paying for a second one.
- **Deleting a thread killed its item.** The stored thread id was never cleared, so once someone
  tidied a channel every later event for that pull request failed on a thread that no longer
  existed, and `/pr` on it answered the same way for ever. The only way back was editing the
  database by hand. A thread that has gone is now forgotten and rebuilt, and the replacement
  carries the item's current state.
- **Opening a thread and writing in it are two calls, and the second one can fail on its own.**
  Creating a thread and posting in it need two separate Discord permissions, so a bot can be
  allowed the first and refused the second. The thread id was thrown away when the message
  failed, which left the thread orphaned and had the retry open another one beside it, ten times
  over. The id is now recorded before the failure surfaces, so the retry writes into the thread
  that already exists.
- **Two syncs could give one item two threads.** The Discord call happens outside any
  transaction, so the worker and somebody running `/pr` on the same pull request could both find
  no thread and both open one. The row kept whichever finished last and the other was stranded:
  still in the channel, never updated again, and unreachable by anything. The claim is now a
  conditional update, so exactly one wins, and the one that lost is deleted rather than left
  sitting there.
- **A comment could be dropped because it arrived a moment too early.** A comment on a pull
  request opened seconds ago can be handled while that pull request's own thread is still being
  created. That was answered as "nothing to do", which is terminal, so the comment was never
  seen again even though the thread appeared five seconds later. It now waits and is retried,
  which is what the queue is for. A comment on something genuinely untracked is still ignored,
  because that one is not coming later.
- **Missing permissions were retried for two hours.** `discord.Forbidden` is a subclass of the
  general HTTP error, so catching the general one first filed "the bot is not allowed to do
  this" as "Discord is briefly unhappy". No amount of waiting grants a permission, so these are
  now recorded and dropped on the first attempt, with the reason in the row.
- **Renaming a repository on GitHub broke `/pr` and `/issue` permanently.** Webhooks find a
  repository by its numeric id, which survives a rename, so the mirror kept working. Both
  commands compare the pasted link against the stored name, so both started answering that the
  link was for the wrong repository, with no way for an admin to correct it. Every payload
  carries the current name, so a rename is now picked up the first time anything happens in the
  repository afterwards.
- **`/register` accepted a channel that cannot hold threads.** Run inside a thread, the command
  reported that thread as its channel and stored it. `/set_channel` had checked for this since it
  was written; `/register` had not, and the failure surfaced hours later in the worker where
  there was nobody left to tell. Both commands now share one definition of what can hold a
  thread.

### Also in this pass

- The item sync service had grown a second job. Which Discord thread an item owns is now its own
  piece, `services/item_threads.py`, because the awkward parts of it, the racing, the rebuilding
  and the half-finished creation, are all about thread identity rather than about what the item
  says. The sync flow reads as one sequence again.
- Migration `0004` drops the index on `tracked_items.discord_thread_id`. Nothing has ever
  queried by thread id: every use reads the column off a row already found some other way. It
  was write cost on the busiest table in exchange for no plan anywhere, and it implied a lookup
  that no store offers. If a later command resolves an item from the thread it was run in, the
  index comes back alongside the query that needs it.
- The fake thread gateway used in tests now behaves the way the real one does about archiving
  and deletion. It had a comment saying Discord rejects writes to an archived thread, which was
  right, but no test ever set that flag and the real gateway did not handle it. A fake that is
  more forgiving than the thing it stands in for hides exactly this kind of defect.

### Eighth look

The seventh look ran eight reviewers over the repository and only two of them finished; the
rest were cut off. This is the other six, and they went at the parts nobody had looked at yet:
what two things doing the same work at the same time do to each other, what a half-finished
delivery leaves behind, and what GitHub does that the code was never told about.

Three of these are damage the seventh look's own fixes did. Rebuilding a deleted thread was the
right idea, and it opened its own holes.

- **A permission refusal read as a deleted thread, and deleting a thread is now something the
  bot acts on.** `discord.Forbidden` and `discord.NotFound` were caught together and both
  reported as "gone". Since a thread that is gone gets rebuilt, an admin briefly denying the bot
  View Channel would have it forget the item's thread and open a fresh one, orphaning everything
  already mirrored into the original. The two are now told apart everywhere: gone means rebuild,
  refused means stop and say so. A channel that is gone or cannot hold threads is permanent as
  well, since both need somebody to run `/set_channel`.
- **An issue whose thread was deleted was still lost for good.** The rebuild lives in the write
  path, but an open issue unlocks its thread before writing, and that unlock ran on the dead id
  and raised first. Pull requests never unlock, so it worked for them and never ran for issues,
  which is why the tests missed it. The unlock now steps aside for a thread that is not there;
  the replacement is unlocked anyway.
- **A comment on a deleted thread was retried for two hours and then dropped.** The note mirror
  and the item sync sit either side of the same boundary and only one of them knew a dead thread
  can be rebuilt. A note that finds its thread gone now lets go of the id and asks to be tried
  again, and the item's next event rebuilds. Letting go is conditional on the id still being the
  one that failed, so a rebuild that has already happened is not undone.
- **The rebuild could give one item two live threads.** Clearing the thread pointer was
  unconditional, so it could wipe a claim another sync had just made, and then both callers
  claimed successfully. Attaching a thread is now a swap from the exact id the caller read, which
  covers first creation and rebuilding as one case and removed a whole step in the process.
- **The delivery timeout could cancel between creating a thread and recording it.** Sixty
  seconds is generous but discord.py sleeps through rate limits, and a dozen pull requests opened
  at once will reach it. The cancellation landed wherever the handler happened to be, and if that
  was inside the create call the thread existed in Discord with nothing pointing at it, so the
  retry opened another. Creating and recording now run as one unit that a timeout cannot split.
- **Redeploying parked a whole batch for five minutes.** Shutdown cancelled the worker outright,
  and the deliveries it had leased but not started stayed locked until their lease ran out, while
  the new process polled an empty queue. The worker is now asked to stop, finishes the delivery
  in hand, and hands the rest straight back without counting an attempt against them.
- **Two syncs of one item could ping the same reviewer twice**, and so could a delivery that
  failed after the ping went out. Who has been told was read first and written afterwards, which
  is the same read-then-write shape fixed three times elsewhere. The ping is claimed before the
  message is sent now, and handed back if the message does not go.
- **Re-requesting a review told nobody, which is the one moment the feature exists for.** GitHub
  drops a reviewer from `requested_reviewers` the moment they submit their review, and sends no
  `pull_request` event saying so. The ping fires when the assignment row is created, so the stale
  row survived and the re-request read as "already asked". The author's push does not help
  either: that arrives as `synchronize`, which is deliberately not handled. A submitted review
  now closes the request that asked for it, so a later re-request is a fresh one. The old test
  passed only because it injected an event GitHub never sends.
- **The retry budget was documented as two hours and was really thirty-six minutes.** Six
  comments quoted the figure and none of them matched the arithmetic: growth stops at the
  fifteen minute cap long before ten attempts add up to two hours. Attempts are now sixteen,
  which is what two hours costs, and the figure is computed from the settings rather than
  written down again, with a test holding the two together.

### Also in this pass

- **The shipped image was built from unpinned dependency ranges.** `uv.lock` is committed and
  CI installs from it, but the Dockerfile ran a plain `pip install .`, so the image got whatever
  PyPI served that minute. Three different dependency sets existed at once: tested, audited, and
  shipped. That also made the build provenance attestation describe something nobody could
  reproduce. The image is now built from the lock with hashes.
- **A version tag published a signed release image without running a single test.** CI did not
  trigger on tags and the release workflow did not depend on CI, so the two raced on `main` and
  on a tag nothing ran at all. Release is now a workflow CI calls once its checks have passed,
  which also keeps the tag ref pointing where the image tagging expects.
- `/pr` and `/issue` were the same fifty-seven lines twice, and every command carried its own
  error ladder covering a different subset. One error caught in only one of them was a silent
  failure in the others: the reply came after the interaction had been deferred, so the person
  who ran it watched a spinner. They now share one body, error replies come from one table, and
  the command tree has a handler so anything unexpected still gets answered rather than leaving
  somebody waiting. Both keep their own parameter names, `pr_link` and `issue_link`, because
  those are what somebody types and the requirements name them.

### The test matrix had never passed

`pyproject.toml` says `requires-python = ">=3.12"` and CI runs the suite on 3.12, 3.13 and 3.14.
Two of those three legs had been failing since the day they were added, and nobody had run them
anywhere the result was visible.

`PullRequestSnapshot.display_state` called `super().display_state`. Every snapshot is a
`slots=True` dataclass, and that decorator cannot add slots to a class in place: it builds a new
one and throws the original away. The bare `super()` reads its class from a cell captured at
compile time, which still points at the class that was discarded, so calling it raises
`TypeError: super(type, obj): obj must be an instance or subtype of type`. Python 3.14 fixed
that; 3.12 and 3.13 did not. Twenty-two tests failed on both, including every rendering test,
because rendering reads `display_state`.

Naming the class in the `super()` call resolves it when the method runs rather than when it was
compiled, so it finds the class that exists. The whole suite now passes on 3.12 and 3.13 as well
as 3.14, which is what the declared floor was always claiming.

Found by running `uv sync --python 3.12` rather than by reading, and the
suite against it, which is exactly what the CI job does and what nobody had watched it do.


### Ninth look

Four of the five things here were introduced by the seventh and eighth looks. New code is where
the bugs are, and code written to fix bugs is not exempt.

- **A reviewer could be told nobody was going to tell them.** The eighth look made the notifier
  claim a ping before sending it, and hand the claim back if the message did not go. Handing it
  back was guarded by `except Exception`, which does not catch cancellation, and cancellation is
  the likeliest way that post fails: the worker gives each delivery sixty seconds and cancels the
  handler where it stands, and where it stands is inside a Discord call that discord.py is
  sleeping through because of a rate limit. The claim survived, the retry found nothing to
  claim, and the ping was never sent by anyone. It now catches everything, and the hand-back is
  shielded so the same cancellation cannot interrupt that too.
- **The worker started leasing before the bot had connected.** Both tasks are created in the same
  breath at startup, but logging in and connecting to the gateway takes seconds, and until it
  finishes there is no session to make a Discord call on. Every delivery leased in that window
  failed against a client that was not ready and spent an attempt on a problem that fixes itself
  a second later. The worker now waits for the bot before its first batch. The endpoint does not
  wait for anything, which is the point of writing deliveries down.
- **The command error backstop could only ever say "something went wrong".** discord.py hands its
  handler whatever the command raised wrapped in a `CommandInvokeError`, and the reply table
  matched on the wrapper, which is not an error it knows. Every error reaching the backstop got
  the catch-all instead of the message written for it. It looks through the wrapper now.
- **The backstop could also raise.** An interaction that has expired, or been answered already,
  makes the reply fail, and a failing error handler is worse than none: discord.py logs a second
  traceback and the person who ran the command is still waiting. It no longer raises.
- **`GitHubRateLimitError.retry_after` carried a moment in time labelled as a number of
  seconds.** `retry-after` is a delay, but `x-ratelimit-reset` is the epoch second the window
  reopens, and both were being returned unchanged. Nothing reads the field yet, so nothing has
  gone wrong; whoever reads it first would have waited about fifty-six years. It is a delay now,
  worked out against GitHub's own `date` header rather than this machine's clock.
- **`/pr` and `/issue` still identified the repository by name.** The eighth look taught the
  webhook path to follow a rename, which fixed the mirror but not the commands: both compare the
  pasted link against the stored name, and that name is only corrected when a webhook happens to
  arrive. Between the rename and the next event, the correct link was still refused. They settle
  it on the numeric id now, which is what GitHub keeps across a rename, and only on the path that
  was about to refuse anyway, so a matching link costs no extra call.
- A dead branch in the status handling: 5xx and everything else unrecognised raised the same
  error with the same message, written twice.

### Tenth look

This one was run empirically: reviewers that built harnesses and ran them rather than reading.
Several of the findings are damage from the seventh, eighth and ninth looks, including one where
a fix was made and the setting that ships was left behind.

- **The retry budget was never raised where it counts.** The ninth look changed
  `WorkerSettings.max_attempts` to 16, which is what two hours costs, and added a test to hold
  the two together. `Settings.worker_max_attempts` stayed at 10, and that is the value the
  running worker uses, so the shipped budget was still thirty-six minutes. The test passed
  because it measured the dataclass default rather than the path production takes. Both are 16
  now, and the test measures the configured one.
- **A rebuild could destroy the thread it had just made and report success.** Attaching a thread
  swaps from the id the sync started with, and treats any other outcome as "somebody else got
  there first". But the pointer can also be empty, because the note mirror lets go of a thread it
  finds deleted. The rebuild then deleted its own healthy replacement, left the item with nothing
  at all, and still answered SYNCED, so the delivery was finished and the event lost. An empty
  slot is now taken rather than treated as a loss, and an item that has gone entirely is reported
  rather than dressed up as success.
- **A late delivery put an old repository name back.** The eighth look taught the sync to follow
  a rename, and it did that before checking whether the delivery was stale. Every payload carries
  the name as it was when GitHub sent it, so a delivery that arrived late reverted the rename and
  broke `/pr` again until the next event. The rename is now followed only for a delivery that is
  actually current.
- **The staleness watermark could move backwards.** An item with no thread is deliberately never
  treated as stale, because skipping there would leave it without one; that means an old snapshot
  can be applied, and it was overwriting the stored timestamp with its own. The next genuinely
  late delivery then passed the guard too. It is a high-water mark now.
- **Anyone who could comment on the repository could ping any Discord user.** Mirrored text is
  quoted, and the code said that stopped GitHub markdown restyling the thread. It does not:
  markdown renders inside a blockquote, and `<@1234>` resolves to a real ping, because Discord is
  told to honour user mentions and cannot tell the ones the bot built from the ones it is
  quoting. Titles and comment bodies are now neutralised before they go in, which also means the
  700-character preview can be cut anywhere without leaving a `**` open.
- **A signature header with a non-ASCII byte answered 500 instead of 401.** `compare_digest`
  only accepts ASCII and raises otherwise, and that header comes off the network from anybody.
- **The endpoint read a body of any size into memory before it could check anything.** The
  signature covers the whole body, so it has to be buffered first; the cap therefore has to come
  before the read. GitHub will not send more than 25MB.
- **`_remember` was the one write to the thread pointer without a compare-and-swap**, so a sync
  a step behind could point an item back at a thread that had already been abandoned.

### The tests that were not testing anything

One reviewer found these by breaking the code and seeing what still passed.

- `test_truncation_keeps_whole_lines` compared the truncated block with itself, so it passed
  whatever truncation did. It now checks the shape every surviving line must have, and a second
  test checks that the lines kept are the first ones rather than an arbitrary subset.
- Nothing exercised the worker's pruning, so the seven-day retention of private-repository
  payloads was only tested at the store. The loop that has to call it is covered now.

### A test that left a transaction open and hung the run somewhere else

Found by the run itself rather than by a lens. The two tests added last look for the poll decision
end by cancelling the worker task and moving on, and a task cancelled and abandoned unwinds
whenever the loop gets round to it. Until it does, its session sits in an open transaction holding
rows, so the TRUNCATE the next test's fixture runs waits on a lock nothing is going to release and
the whole suite stops, in a file neither test is in.

It passed twice before it did not, which is what a leak of this kind looks like: the window is the
gap between the cancellation and the collection, and it widens with load. Diagnosed by asking
PostgreSQL rather than the traceback, which named only the TRUNCATE: one backend idle in
transaction on a `webhook_events` update, one waiting on a lock. The tests now await what they
cancel.

### Known and not fixed

- Two syncs of one item can still interleave their Discord calls. The database half is ordered
  by the staleness guard, and the worker handles deliveries one at a time, but `/pr` and `/issue`
  can run beside the worker, and the Discord phase happens outside any transaction by design.
  A reviewer reproduced a superseded snapshot locking a thread after a newer one had unlocked it,
  by injecting realistic latency into every Discord call. Closing it properly means holding a
  per-item lock across the Discord phase, which is a design change rather than a patch.
- A comment that arrives before its item has been tracked at all is still dropped rather than
  retried. The case where the item exists without a thread was fixed; this one is ambiguous,
  because most notes on untracked items are on things this bot will never track, and retrying
  them all would spend the full budget on every one.

### Eleventh look

Six reviewers, no verification stage, because the two passes before this lost every verifier to
a session limit while the finders came back fine. Three of them independently found the same
defect, which was introduced by the ninth look.

- **A Discord login that failed parked the worker for the life of the process.** The ninth look
  had the worker wait for the gateway before its first batch, which was right, but
  `wait_until_ready` waits on an event that is only ever set by a connection that succeeds. A
  bad token left it waiting forever: the endpoint went on accepting deliveries, the queue grew,
  pruning never ran, and nothing said why. It now waits for the connection or for the bot to
  stop trying, whichever comes first, and stops loudly in the second case. The deliveries stay
  pending for a process that can actually reach Discord, rather than being burned through.
- **A comment was posted again on every retry of its delivery.** The eighth look added a step
  after the note was mirrored, to close a fulfilled review request. A retry re-runs the whole
  handler, so anything failing after the post put the same comment in the thread a second time.
  The recoverable database work now happens first and the Discord post last, which is the order
  the rest of the project already uses. Closing a review request twice costs nothing.
- **`/pr` and `/issue` accepted numbers that are not numbers.** `str.isdigit` is true for a
  great deal more than 0-9. An Arabic-Indic digit converted silently, so a link ending in one
  synced a different pull request than the one somebody pasted; a superscript or a circled digit
  passed the check and then raised on conversion, escaping as an unhandled error. This is the
  same shape as the `/pr [` crash from the fourth look, in the same function.
- **A refusal could be too long to send.** Several replies quote back what was typed, and a
  slash command argument can be longer than a Discord message may be, so an over-long argument
  made the refusal itself fail and the person saw nothing at all. Replies are trimmed centrally
  now rather than at each call site.
- **A failing prune ran every couple of seconds instead of once an hour**, because the timer was
  only moved forward when it succeeded.
- **The lease was half of what a batch can take.** Ten deliveries each allowed sixty seconds is
  ten minutes; the lease was five. A second replica could take deliveries this one was in the
  middle of. It covers the batch now.
- **A hard cancellation left the rest of the batch locked.** The cooperative stop hands back
  what it has not started, but a cancellation that lands mid-delivery skipped that entirely.

- **The ping claim had a gap of its own.** The ninth look moved the claim before the message
  and handed it back on failure, but a cancellation could land between the claim committing and
  the guard that hands it back, which is exactly where cancellation is delivered. The claim is
  shielded now. The hand-back itself is asynchronous under cancellation, by design: the await
  returns at once and the release lands a moment later, well inside the five seconds before the
  delivery is retried. A test that asserted it synchronously was flaking about one run in five,
  and was asserting an ordering the code never promised.

### The locking window, mitigated rather than closed

Two syncs of one item can still interleave their Discord calls: `/pr` runs beside the worker and
the Discord phase is outside any transaction by design. The step where that actually hurt is
locking, because it is last and it is decided from a snapshot that may already be superseded, and
because a reopened issue left in a locked thread does not right itself the way a stale metadata
block does. That step now re-reads the item first and stands down if a newer sync has been
through. The metadata window remains and is self-healing. A per-item lock held across the Discord
phase would close both, at the cost of pinning a pool connection for every sync and making `/pr`
wait on the worker; that is a design decision rather than a patch.

### Found and not acted on

- Pull request priority is never read from GitHub labels, so every PR thread reads
  `Priority: UNSET` while an issue with the same labels reads `HIGH`. The parser exists and the
  issue path already calls it. This is a behaviour change to a documented field rather than a
  defect in isolation, so it wants a decision first.
- A review requested from a GitHub team pings nobody: `requested_teams` is never parsed, and
  there is no GitHub-team to Discord-role mapping in the schema at all. That is a feature.
- The permissions table in requirements.md does not grant the Reviewer tier `/pr` and `/issue`,
  and the code does. Widening, not narrowing, but the two should be made to agree.

### Twelfth look

Six lenses aimed at operating this rather than reading it; three came back before the session
limit. Two of their findings were the unfinished half of the eleventh look's own fix: that pass
turned a worker that hung silently into one that died silently, which is better, and still not
something anybody would notice.

- **The process reported healthy with its worker dead.** A rotated Discord token kills the worker
  task; one ERROR line goes past and the container carries on. The healthcheck was a TCP connect
  to the API port, which proves only that uvicorn is listening, so `restart: unless-stopped`
  never fired, GitHub saw 200 for every delivery, and the queue grew with nobody looking at it.
  There is a `GET /health` now reporting whether the worker is alive and the database reachable,
  and the container healthcheck asks it rather than the socket.
- **Startup never touched the database.** Building an engine connects to nothing, so a wrong
  password or a database that had never been migrated still reached "startup complete" and passed
  a health check, with every delivery accepted and then failing behind it. Startup now proves the
  database is there and migrated before the port opens, and says which setting to look at when
  it is not.
- **GitHub's Redeliver button did nothing.** It sends the same delivery id, so a delivery this bot
  had already given up on came back as a duplicate and was answered without anything happening.
  That button is the obvious thing to press once whatever broke has been fixed, and the only
  alternative was hand-written SQL against the queue. A redelivery of a FAILED delivery now puts
  it back. A repeat of one already processed is still a duplicate.
- **Nothing enforced the lease invariant.** Two comments state that the lease has to cover
  batch size times the delivery timeout, and nothing checked it, so raising the batch size for
  throughput would quietly let a batch outlive its own lease and hand rows still in flight to
  another replica. Settings refuses that combination now, at startup, naming all three.
- **The likeliest explanation for "the bot has stopped posting" was logged below the level that
  ships.** A webhook installed across an organisation, or a repository whose registration has
  gone, files every delivery as IGNORED with no reason recorded and said so only at DEBUG while
  the default is INFO. One of the three branches said nothing at all. All three are at INFO now
  and name the repository and the event.
- **docker compose overrode the database URL the operator set.** `environment:` wins over
  `env_file:`, so the first line of .env.example had no effect under compose, and the whole
  stack agreed with itself. The literal is a default now.

### Decisions taken rather than found

Two long-standing disagreements between requirements.md and the code, settled by the owner.

- **Pull request priority now comes from GitHub labels**, exactly as an issue's does. A pull
  request labelled `high priority` used to render `Priority: UNSET` on the line directly above
  the label that set it, while an issue with the same label read `HIGH`. The rule lives on the
  shared snapshot now rather than on one of the two subclasses.
- **Reviewers no longer have /pr and /issue**, which is what the permissions table says. Somebody
  who is a reviewer and also a developer or project manager keeps them: holding any listed role
  is what grants a command, rather than holding only listed ones. That was already how the gate
  worked, and there are now tests saying so.

### Thirteenth look

The three lenses the twelfth look lost to a session limit, resumed. Two of the four defects were
in code written earlier the same day, and one of them was a fix that caused the thing it claimed
to prevent.

- **The shield on the ping claim guaranteed the lost ping it was added to stop.** `asyncio.shield`
  protects the coroutine, not the caller's await: cancelling meant the await raised at once while
  the claim carried on and committed, so the variable holding who had been claimed was never
  bound, the guard that hands the claim back was never entered, and the ping was owed to nobody
  for ever. Unshielded, the same cancellation aborts the transaction before it commits and
  nothing was claimed, which is the outcome worth having. The reasoning that put it there was
  wrong in a way worth naming: there is no await between the claim returning and the guard, so
  there was never a gap to close.
- **/health called a process healthy with its gateway dead.** It watched the worker and not the
  bot. The worker waits for Discord once, before its first batch, so a gateway that dies after
  connecting, a rotated token or a revoked intent, leaves the worker leasing happily while every
  Discord call fails. That is precisely the case the endpoint was added for a day earlier, and it
  reported 200 through all of it. It reports the bot now, and says which half failed.
- **/health opened a database connection on every request.** The route is public and
  unauthenticated, so a flood of requests could exhaust the pool the worker runs on, which is the
  very thing the endpoint exists to notice. The probe is reused for five seconds; the container
  asks every fifteen.
- **Shutdown skipped every cleanup step once the worker had died.** Stopping a task adopted its
  exception, and stopping the worker is the first thing shutdown does, so a worker that ended in
  the designed way, a bad token, took the Discord client, the HTTP client and the database pool
  down with it unclosed. Each step is now guarded on its own, and stopping a task watches it
  rather than awaiting its result.

### The queue's indexes, measured rather than assumed

Both of these were found by filling a database with 200,000 deliveries and reading the plans.

- **The lease had no index it could use.** The one meant to serve it led on `status`, and the
  rest of the predicate is `next_attempt_at IS NULL OR next_attempt_at <= now()`, which no index
  can answer as a condition. While the queue is nearly empty `status` alone is selective enough
  and nothing looks wrong. Once a few hundred deliveries are backing off the planner decides the
  primary key is cheaper and walks the whole table: 24,637 buffers and 126 ms to return nothing,
  every two seconds, getting worse as the retention window fills. Migration `0005` replaces it
  with a partial index over the live rows, which is what the predicate can actually prove.
  Measured on the same 200,000 rows: **13 buffers**.
- **Pruning read every row to find the few past the retention window**, and paid the same full
  scan in the hours it deletes nothing, which with a seven-day window is most of them. It is
  indexed now: **3 buffers, 0.2 ms**, from 22,902 and 73 ms. The delete was also asking the
  database to hand back every deleted primary key, for a session holding none of them.

`shannon/main.py` had no test coverage at all before this, which is part of why three of these
lived there. It has some now.

### Fourteenth look

Aimed rather than broad this time, on the grounds that thirteen passes have worked the original
code over and the risk has moved to what the review itself keeps changing. The fan-out hit a
session limit and returned nothing, so this is one finding, found by reading.

- **The `/issue` service path had never been exercised.** `FakeGitHubClient` implemented two of
  the three methods the `GitHubClient` Protocol declares, and the missing one was `get_issue`.
  A Protocol is structural and unchecked at runtime, so nothing ever complained: the fake simply
  could not drive the issue path, so no test was written that would have needed it, and
  `get_issue`, `build_issue_sync` and `manual_issue_sync` appeared nowhere in ten thousand lines
  of tests. `/pr` was covered throughout. Its twin had nothing.

  The path turns out to work. This was a
  test gap and not a defect, and the fix is the tests that were missing, plus the method on the
  fake that made them impossible to write. `HttpGitHubClient.get_issue` went from an entirely
  unexecuted body to 96% covered, including the case that matters most, GitHub answering the
  issues endpoint for a pull request, which must not be tracked as an issue.

  It stayed hidden because a fake more capable than nothing and less capable than the
  real thing does not fail, it silently narrows what anyone can test. The eighth look found the
  same shape in the thread gateway fake, where a comment described behaviour the fake did not
  have. This is the second time.

### Fifteenth look

Three things carried forward from earlier passes and never acted on, because each was recorded
as "found and not fixed" rather than resolved. All three are defects rather than the feature
requests they were filed alongside.

- **/set_channel said threads had moved when nothing moves.** It answered "Moved from
  <#old>", and Discord cannot move a thread between channels: every item already tracked keeps
  the thread it has, and only new ones appear anywhere different. An admin running the command
  to tidy a server would go looking for threads that never went anywhere. It now says what
  actually happens, which is the part they need: "Issues for owner/repo will now appear in
  <#new>. Threads already open stay in <#old>."
- **The worker's log lines named nothing an operator could act on.** All three of them, the
  retry, the give-up and the permanent failure, carried a GitHub delivery id and an exception
  message. Told that delivery `4f2a...` cannot be handled because Discord will not let the bot
  create a thread, there is no way to know which repository or which channel to go and fix
  without finding the row and decoding its payload, and the row is gone once it ages out. Every
  one of them now names the event, the repository and the item number.
- **A policy handed the wrong kind of snapshot filed it silently.** Nothing but the wiring pairs
  `PullRequestPolicy` with a pull request, and a mismatched pairing would store the item under
  the wrong type and read fields the snapshot may not carry. It fails once and loudly now,
  rather than being retried for two hours: it is a wiring mistake and no payload can cause it.
  MVP 4 adds a third object type, which is when this becomes easy to get wrong.

### Sixteenth look

A different method, because the hunting was giving less each time: take the coverage report,
list every line of production code the suite never executes, and read each one to decide whether
it is wrong or merely untested. Unlike a search, that list is finite and it ends.

The answer, mostly, was untested:
after fifteen passes the uncovered lines are almost all error and edge branches, and reading them
found no new defect in any of them. What it did find is that the branches guarding the subtlest
behaviour in the project had nothing watching them.

- **The two branches that settle a rebuild racing a cleared thread pointer had never run.** They
  are the narrowest race here: a rebuild swaps from the dead thread id it started with, and the
  note mirror can let go of that same id while the rebuild is in flight. Both branches turn out
  to be correct. Neither was exercised, so either could have been broken by any later edit
  without a single test noticing. They are covered now, by a gateway that clears the slot at the
  moment the replacement is being opened, and one that deletes the item outright.
- **The worker's hand-back on an outright cancellation is best effort, and now says so.** Awaiting
  anything from inside a cancelled task returns at once, so it starts the hand-back and does not
  see it finish. It usually lands, because shutdown waits for the task and the loop is still
  running; if the loop stops first the rows wait out their lease, which is where they would have
  been anyway. The comment claimed more than that. The cooperative stop is the path that does it
  properly and the one taken almost every time.
- Also covered: the review ledger's two early returns, for a review by a deleted account and one
  on a repository nobody registered.

### Seventeenth look

Two passes of hunting had turned up nothing new, so this one spent its time on the other half of
the job: making what is already here easier to work on.

- **The test suite emitted a thousand warnings a run, and they were all the same one.** discord.py
  2.7 passes `re.sub`'s count positionally, which Python 3.13 deprecated; it is their code and
  there is nothing to do but wait for a release. Left alone it was a thousand lines per run,
  which is more than enough to bury a warning that does matter. That one message is filtered by
  name, with the reason written down. Everything else is untouched, and a deprecation warning
  from our own code still fails the suite outright, which was already the case and is worth
  keeping.
- **The lifespan had no tests, and it is where the last three defects in this project lived.**
  Startup ordering, the database check that has to fail before the port opens, the readiness
  gate, and the shutdown sequence were all covered only by reading. `shannon/main.py` went from
  53% to 92%; what is left is the process entry points. The tests that matter most are the two
  that pin the defects: a gateway that never connects is reported unhealthy rather than fine,
  and a worker that has already died does not stop the Discord client, the engine and the HTTP
  client from being closed.

  Writing them turned up one thing: a database that refuses the connection
  surfaces as `OSError`, not as anything SQLAlchemy wraps. The lifespan catches broadly and
  reports, which is right, but it is the sort of assumption that is easy to get wrong when
  narrowing an except clause later.

Nothing in this pass fixes a defect, because none was found. That is the result.

### Eighteenth look

Every defect here is a race, and every one of them was found by asking the same question of a
different piece of code: what happens when two of these run at once. The answer had been worked
out carefully for some paths and never asked of others.

- **`/health` reported a healthy process as down whenever two checks landed together.** The probe
  is cached so a public endpoint cannot open a connection per request, but the cache was stamped
  fresh on the way *in*, before the connection was awaited. Every caller arriving during that
  window was handed the cached value before anything had set it, which on the first probe is its
  initial `False`. Two probes at once is not an exotic case: it is what an orchestrator running a
  liveness and a readiness check does, and the answer it gets back is the one that decides whether
  to restart the process. So the endpoint added to catch a wedged process was itself the thing
  most likely to kill a working one. The stamp now happens once there is an answer, a lock means
  one probe runs at a time rather than the whole burst opening a connection each, and the probe
  has a deadline so a database that accepts the socket and then goes quiet cannot park every
  health check behind it. The existing tests all awaited the probe one call at a time against a
  fake that connected instantly, so there was never an await point for a second caller to arrive
  in. The fake can be slow now.
- **Two syncs of one item both adding the same person collided on the unique constraint.** The
  assignment store read the existing rows and then inserted the difference. That is safe only if
  nothing else is syncing the same item, and three things regularly are: `/pr` runs on the bot's
  task while the worker is mid-delivery, GitHub sends several events at once for one item, and a
  second replica leases in parallel by design. The loser of the race took the whole sync down.
  It survived a file named `test_concurrent_sync.py` because every test in it used an
  item that did not exist yet, and a new item is serialised by the upsert in `get_or_create`, so
  the loser blocks until the winner commits and then sees the winner's rows. Nothing serialises
  an item that already exists, which is the case `/pr` is for. The insert settles its own
  conflict now, doing nothing rather than overwriting, because the row the other caller wrote is
  the row this one was about to write and it may already hold a claimed `notified_at`.
- **A double-submitted `/link` came back as a raw database error.** Both halves of a link are
  unique within a guild and either can be held by a different row, so the store clears both out
  and writes the pairing fresh; two of those overlapping have both find nothing to clear and both
  insert. The loser now retries instead of raising, which lands cleanly because the rollback left
  the other attempt standing. Last writer wins, which is what replacing whatever either side had
  already meant.
- **A failure closing the HTTP client left the database pool open.** `Container.aclose` closed
  the client and then disposed the engine, so anything thrown by the first skipped the second.
  This is the same shape as the shutdown bug fixed two passes ago, in the code that shutdown
  calls. The engine goes in a `finally`.

### The fake that keeps being narrower than the real thing

Three times now a stand-in has offered less than the thing it replaces, and not once did it fail
a test. It quietly removed a path from what the suite could reach, which is worse than failing,
because the suite went on reporting green over the hole: a thread gateway whose docstring
described behaviour it did not have, a GitHub client with no `get_issue` so nothing could drive
`/issue` at all, and a lifespan container standing in for seventeen attributes with three. The
third was written one pass after the entry warning about the second.

Protocols are structural and there is no type checker in this project, so nothing was ever going
to catch this by itself. Now something does. `tests/unit/test_stand_ins_match_what_they_replace.py`
walks every protocol's members by reflection and checks each implementation offers all of them
with the same argument names, covering the real implementations as well as the fakes, since
neither was being checked. It was run against both historical bugs before being kept: the missing
`get_issue` and a renamed parameter are both caught. The lifespan container is gone, replaced by
the real one with only its worker swapped.

### Nineteenth look

Same lens as the last pass, pointed at the paths it had not reached yet.

- **An older sync could push the staleness high-water mark backwards.** `github_updated_at` is
  what tells a late delivery from a current one, and it was raised with a comparison done in
  Python against a value read at the top of the transaction. That read is not the row at the
  bottom of it: two syncs of one item overlap by design, both read the mark before either
  commits, and whichever commits last writes what it worked out from a read that is by then out
  of date. If it is the one carrying the older timestamp, the mark drops. The next genuinely late
  delivery then reads as current, and the lock step decides from this same field whether it has
  been superseded, which is the step whose mistakes do not right themselves. The comparison is
  `GREATEST` in the update now, so it is made against the row as it stands at write time, and it
  has moved to `TrackedItemStore.raise_updated_at` where the rest of the item's SQL lives and
  where it can be tested on its own.

  The first test written for this was worthless: six gathered syncs with
  descending timestamps, which passes on the broken code. Once the first one commits the
  staleness guard turns the other five away before they ever reach the write, so the interleaving
  that breaks it never happens. The test that replaced it holds two transactions open and commits
  them in the order that does the damage.

- **The webhook body size limit did nothing unless the sender volunteered its size.** The cap was
  applied to `Content-Length` and then the body was read whole with `await request.body()`.
  Nothing obliges a client to send that header, so a chunked request without one passed a check
  on a header that was not there and was read to the end whatever its size. The endpoint has to
  be reachable from the internet for GitHub to use it, and no secret is needed to do this, because
  the signature covers the body and cannot be checked until the body is in hand. Measured before
  fixing: 40MB went into memory and came back 401. The bytes are counted as they arrive now. The
  declared size is still checked first, since it costs nothing and turns away an oversized
  delivery that is honest about itself without reading any of it.

Also looked at and found sound: the thread claim's compare-and-swap and its two-step recovery
when the slot is emptied mid-flight, the permission gate's role matching and additive resolution,
and the lease duration against the worst case batch. One thing noted and not acted on: `/pr` for a
repository deleted and recreated under the same name reports "no channel mapped", which is
misleading, but the path needs a repository to be destroyed and rebuilt with its name intact.

### Twentieth look

Both defects here were found by running the thing rather than reading it, which is the first time
that has been true in this project.

- **Every clean shutdown logged the line that means the process is dead.** Booting the real
  application end to end, rather than the lifespan with fakes in it, put "the delivery worker
  stopped without an error" in the output of a shutdown where nothing had gone wrong. The done
  callback exists to catch a background task dying on its own, and it could not tell that from a
  task being told to finish, because a clean shutdown ends both of them exactly the way a failure
  does: the worker's loop returns when it is stopped, and the Discord client's start returns once
  it is closed. So the one message meaning this process is now useless was printed most often at
  the moment it meant nothing, which is the fastest way there is to teach everyone to skip it.
  The lifespan now says whether it asked, and the callback stays quiet when it did. An error is
  still reported either way, because being on the way out is a reason to expect the exit, not a
  reason to stop reading the error.
- **A label name could carry a working mention into the thread.** Every other piece of
  GitHub-authored text that reaches a Discord message goes through `as_plain_text`, which puts a
  zero-width space inside `<@1234>` because that is, as the module already says, the one mention
  form that can still ping somebody. Label names went out wrapped in a markdown code span
  instead. A code span is a rendering, and `allowed_mentions` is not reading renderings: it is
  the delivery gate, it is told to honour user mentions, and it reads the content it is handed.
  Labels are named by anyone with triage rights, so this is a smaller door than a comment body,
  but it was the only untrusted field in the module relying on the wrong layer. The defusing is
  its own function now and both callers use it, and a label with a backtick in it still renders
  the way it did.

Checked by running it and found sound: the migration chain applies from nothing to head, reverses
to base leaving only `alembic_version`, and applying it a second time produces a byte-identical
schema. `@everyone`, `@here` and role mentions cannot ping from any field, because
`allowed_mentions` refuses them outright. Titles and comment bodies were already defused. An
author's login cannot carry a mention at all, since GitHub logins are letters, digits and
hyphens. A title does reach the thread name undefused, and that is fine: thread names are not
scanned for mentions.

Also learned, the hard way, twice: two pytest sessions pointed at one database corrupt each
other, because the session fixture rebuilds the schema with `drop_all` before `create_all`. Test
failures that appear only while something else is running are that, and not the code.

### Twenty-first look

Carrying on with running things rather than reading them. Most of this pass is verification that
found nothing, which is worth writing down as plainly as the one defect.

- **A link could steer the bot's API call to a path nobody built.** `.` and `..` both match the
  repository name pattern, and neither is a name GitHub will ever create. The name goes straight
  into the path of a request made with the bot's token, and the HTTP client collapses dot
  segments before sending, so what leaves is not what the caller wrote: `/pr` on
  `github.com/owner/../pull/7` builds `/repos/owner/../pulls/7` and sends `/repos/pulls/7`, and
  `/register` on `github.com/owner/..` sends a bare `/repos`. Nothing private is reachable, because
  the owner pattern has no dots in it so there is only ever one level to climb, and both parsers
  already refuse anything that is not github.com. It is still a request the code did not make.
  Both names are refused now, next to the checks that were already being done on the rest of the
  link. A repository with dots in its name is untouched, since only the two that mean something
  to a path are refused.

Run against the code and found sound:

- **The webhook parsers do not break on a malformed payload.** Every field of every real payload
  was deleted, nulled, emptied, and replaced with each of a dict, a list, a list of nulls, a bool,
  a float, a 64-bit integer, a negative number, an empty string, a hundred-thousand character
  string, and a run of unicode direction marks. 3,376 mutations, and every one came back with a
  snapshot or with None. This matters more than it sounds: a parser that raises is not a crash,
  it is sixteen retries across two hours and then an event lost for good.
- **Nothing gets a live mention past the defusing.** 16,000 generated inputs through
  `as_plain_text` and `defuse_mentions`, including text drawn only from the characters that could
  plausibly build or break a mention, and not one live `<@id>` came out the other side.
- **The worker's settings mean what the comments say.** The shipped values and the dataclass
  defaults agree field for field, a delivery is held 2:06:15 before being given up on, which is
  the "roughly two hours" quoted in three places, and a worst-case batch of ten deliveries each
  running to its one minute timeout takes ten minutes against a fifteen minute lease.
- The adversarial link corpus is otherwise refused as it should be: a userinfo host
  (`github.com@evil.com`), a lookalike host, a non-http scheme, an issue link handed to `/pr`, a
  zero or negative number, and an Arabic-Indic numeral.

### Twenty-second look

Both of these came out of a review pass that was killed part way through. One finder had finished
before it died, nothing had verified its findings, and both turned out to be real once checked.

- **Markdown glued to a link went out unescaped.** `as_plain_text` exists so GitHub-authored text
  cannot restyle the thread it is quoted into, and `escape_markdown` takes an `ignore_links`
  argument that defaults to true: it skips whatever its URL pattern matches, and that pattern
  runs to the next space. So a comment ending `https://example.com/``` ` kept its fence, opened a
  code block nothing closed, and swallowed the rest of the message including the link back to
  GitHub. A title ending `https://a.com/**` left an odd number of bold markers, and bold runs
  past a newline, so every field label below it traded its emphasis with the value beside it and
  the block could be made to read however the title's author liked. Anyone who can open an issue
  on the repository can write either. The escaping no longer makes an exception for links.

  It is paid for: a URL with an underscore in it now comes out escaped and
  stops being clickable inside a quoted body. That is the right way round. A quoted comment is a
  preview and a pointer rather than a copy, the real link sits at the bottom of the note where
  nothing escapes it, and the metadata block has a link field of its own.

- **A renamed repository could not be reached at all.** GitHub answers 301 for a repository or
  owner that has been renamed, and for an issue moved to another repository; both are documented
  and ordinary. httpx does not follow redirects unless told to, and the status handling has cases
  for 401, 403, 404 and 429 with everything else falling through to "GitHub could not be
  reached". So `/register` on the old link failed permanently with a message about an outage that
  was not happening. `/pr` was worse: after a rename the stored name is stale, so the guard that
  exists precisely to settle a renamed repository by its id saw the stale name match, skipped
  itself, and asked GitHub for the old name, which meant `/pr` and `/issue` stayed broken for
  that guild until a webhook happened to arrive and correct the name. That guard also caught only
  a 404, so it could not have helped even when it did run. Redirects are followed now.

  Checked before turning it on, because the client carries a token: httpx drops the Authorization
  header when a redirect crosses to another origin and keeps it when it does not, which is the
  behaviour this needs.

Neither finding had been verified when the pass died, so both were reproduced here before being
acted on, and each fix has a test that fails without it. The redirect fix needed two tests rather
than one: every other test in that file injects its own HTTP client, so the behaviour test would
have passed with or without the change, and only a test that inspects the client the class builds
for itself actually pins the decision.

### Twenty-third look

- **The `/link` fix from the last pass was wrong, and its own test caught it.** Retrying once when
  the insert lost a race is enough for two callers and nothing more: with three, the two retries
  collide with each other rather than with the original winner, and the second collision has no
  retry left. It failed about one run in four, and only showed up on a machine busy enough to
  spread the scheduling out. Retrying was the wrong shape for it. Both halves of a link are
  unique within a guild, a row can conflict on either, and `ON CONFLICT` settles one constraint,
  so no single statement can do this: it needs the clearing and the writing to be one indivisible
  step. That is a per-guild advisory lock, taken for the length of the transaction, which linking
  in another server never waits on. The retry is gone, because with the lock it could not fire.
  The test now uses eight callers rather than three and fails every run without the lock instead
  of one in four.
- **A worker still waiting for Discord never noticed it had been told to stop.** The stop was a
  flag, and the loop that reads it had not started: the wait for the gateway had nothing to
  interrupt it, so the only thing that ended it was the shutdown grace running out and the task
  being cancelled. Every restart before Discord answered sat out the full five seconds and was
  then killed. A gateway that is slow, refused, or misconfigured is exactly when a restart is
  most likely, so this was at its worst in the case it was most likely to meet. The stop is
  published as something waitable as well as a flag, and the wait now finishes on either. A
  gateway that failed outright is still reported rather than being read as an ordinary stop,
  which is checked by its own test because the two are one line apart.

### Deliberately failing Discord part way through

`tests/integration/test_flaky_discord.py` fails a fixed fraction of every gateway call rather than
one arranged call, so failures land at different points inside deliveries that have already done
part of their work. At every rate tried the invariants hold: one item keeps one thread with none
abandoned beside it, the item points at a thread that exists, nobody is pinged twice, and nothing
is left half-finished in the queue.

Two things came out of writing it. At a fifty per cent failure rate a reviewer really is left owed
a ping, because the delivery ran out its sixteen attempts and was given up on, which is the end of
that road by design rather than a defect; that claim lives in its own test where the gateway
recovers. And the test was checked by breaking what it guards: with the ping claim no longer
stamping `notified_at`, it reports seven pings where it expects one.

### Mirroring a note twice

The delivery queue is at-least-once on purpose, and only some of it was written that way.

A delivery whose status write fails after the handler has already succeeded stays leased, comes
back when the lease runs out, and is handled again from the top. Every handler but one survives
that: syncing an item upserts its row, swaps the thread pointer from the id it read rather than
writing over whatever is there now, and claims a ping before sending it. Mirroring a comment or
a review had none of it. It posted, kept no record of having posted, and so posted again.

Reproduced against a live database before anything was changed, by failing the status write once
and letting the lease expire: the same comment appeared in the thread twice.

`mirrored_notes` is the record, added by migration `0006`. It is claimed before the post and
handed back if the post does not land, which is the shape `item_assignments.notified_at` already
uses for pings and for the same reason: recording it afterwards leaves the identical gap one step
further along. Handing it back matters as much as taking it. Without that, a note that failed to
send would be marked as sent, every retry would read it as done, and the note would be lost
silently, which is worse than the duplicate this prevents. Both hand-back paths have tests, the
ordinary failure and the one where the thread turns out to have been deleted.

The key carries the kind, `comment:123` or `review:123`, because GitHub numbers the two
separately and they do collide. Keyed on the number alone, whichever arrived second would be
taken for one already posted and dropped. That has a test too, with a comment and a review
deliberately given the same number.

Nothing is backfilled. Every note already in a thread has been through the queue, so an empty
table costs one claim each and nothing is at risk of being posted twice.

Two of the four tests fail without the fix. The other two cover the hand-back, which cannot fail
before there is a claim to hand back.

### A review request that came back from the dead

GitHub drops a reviewer from `requested_reviewers` the moment they submit, and sends no
`pull_request` event saying so, so the ledger followed the review and closed the request by
deleting the assignment row. A later re-request then inserted a fresh row with a null
`notified_at`, and the reviewer was asked again. That is the one moment the feature exists for.

Deleting it was too much for a queue that retries. A `pull_request` delivery whose Discord step
failed is retried with the payload it was captured with, and that payload still lists the
reviewer. Retried after the review, it found no row, inserted one, and posted `Review requested
from monalisa.` directly underneath `**monalisa** approved this pull request`. The row then
existed again with `notified_at` set, which is precisely the state the ledger exists to prevent,
so the next genuine re-request found it already there and told nobody for the life of the pull
request. Reproduced end to end before anything was changed, and the second half is the worse
half: the odd ping is noise, the swallowed re-request is the feature not working.

The row is kept and stamped with the time of the review instead, in GitHub's clock rather than
ours, because what it gets compared against is a timestamp out of a GitHub payload. A request
older than the stamp is a delivery catching up and is left alone. One newer is somebody clicking
re-request, and clears both stamps so the ping can happen again. The ping claim also skips a
fulfilled request outright, which is what stops a reviewer being asked to look at something they
have already approved when the original ping never made it out.

**This rests on GitHub advancing `pull_request.updated_at` when a review is requested.** It does,
because requesting one changes the pull request, but it is an assumption rather than something
this codebase can prove, so it is written down here and in the test that depends on it. One
existing test had to change with it: it sent a re-request carrying a timestamp from before the
review it was supposedly answering, which cannot happen in a real sequence. If the assumption
ever turns out to be wrong, that test is where it will show, and the answer is to find another
way to tell a re-request from a straggler rather than to loosen the comparison.

### Losing a thread stopped meaning losing the item

An item with no thread is deliberately never treated as stale, because skipping there would mean
it never gets one. That bypass was doing more than it was meant to. It said "build the thread
whatever the age of this delivery", and the code behind it also read "and believe everything else
this delivery says", so a payload captured before the item was last changed put back the old
title, the old state, the old status and priority, and swapped the people for whoever was on the
item at the time. That deletes assignees added since and pings ones removed since, in a thread
that has only just been rebuilt.

Reproduced both ways round before changing anything, which is what showed how narrow the trigger
looks and how ordinary it actually is. With the thread intact the old delivery is refused. With
the thread pointer cleared, the same delivery reverted the title and pinged a reviewer who was no
longer on the pull request.

The two questions are separate now. `is_superseded` asks only whether this payload predates what
is stored; `is_stale` is that plus having a thread to leave alone. A superseded delivery for an
item that has lost its thread still builds the thread and touches nothing else. Its metadata block
goes up out of date and the next delivery corrects it, which is a window rather than damage. The
people are what mattered: a ping cannot be taken back, and a reviewer deleted from the row is a
reviewer nobody is ever told about again.

The thread pointer is cleared in more than one way, so this is not a corner: the note mirror lets
go of a thread somebody deleted, and an item whose first thread creation failed never had one
while its row was already committed.

### Threads that reached Discord and nothing else

Two ways a thread could end up in a channel with no row pointing at it. Nothing anywhere
reconciles those: `discord_thread_id` is only ever read off a row found some other way, and the
index on it was dropped in migration `0004`, so an id that never reached a row cannot be reached
by anything at all. The retry finds no thread, opens a second one, and the first sits there taking
no comment, review or ping for the rest of its life.

- **Shutdown walked away from a thread it was in the middle of opening.** Creating and claiming
  are shielded together precisely so a deadline cannot land between them, and the shield was not
  enough on its own. It keeps the inner work running, but the caller's await raises at once, so
  the worker task ended, shutdown read that as the worker having stopped, and the engine was
  disposed and the loop closed with the claim unfinished. The shield was doing its half; nothing
  was doing the other half, which is waiting. The cancellation is caught now and the work waited
  for, bounded so a gateway that has stopped answering cannot hold the process open, and then
  passed on exactly as before. Worth being accurate about the shield: it is not what caused this,
  it is what made it fixable, because the work survives as something that can still be waited for.
- **A claim that could not be written left the thread behind.** Which half failed is what makes
  this recoverable: Discord answered or there would be no thread to worry about, so the database
  is the part that is down and the call that undoes the thread is the one still working. It is
  taken back now, which leaves the retry starting from where it thinks it is. Safe to do because
  nothing is claimed at the point it can fire, since the swap either commits and returns or
  matches nothing and commits nothing, and the one path that does raise after tidying up is
  allowed through untouched.

Both are narrower than they first look and neither is exotic. The first needs a shutdown while
Discord is slow, which is what a rate limit does, because discord.py sleeps through those rather
than failing. The second needs the database gone for the moment between two calls, which
`pool_pre_ping` already absorbs when it is only a stale pooled connection.

The test that pins the first one had to be made to cancel at the right instant. The first version
slept and cancelled during the database work instead, well before the thread existed, and proved
nothing while passing.

### The queries, and a shield that said too much

The schema and query lens was the one review pass that never ran, so it was done here by hand
against a populated database rather than by reading. It found nothing, recorded here as plainly
as a defect would be.

Every id that comes from Discord or GitHub is `bigint`; only the internal keys and the pull
request number are 32-bit, which is what they should be. On 200,000 tracked items, 200,000
assignments, 200,000 mirrored notes, 100,000 links and 200,000 deliveries, every query the
services actually run goes through an index: the item lookup by number, the assignment lookup by
item and role, the ping claim, the link resolution, and the queue lease, which still uses the
partial index from `0005` and touched 22 buffers to take ten rows.

One thing found and fixed, in code written earlier the same day:

- **A failure while shutting down was reported by asyncio instead of by us.** Opening a thread ran
  under `asyncio.shield`, and a shielded future whose caller has been cancelled has its exception
  reported by asyncio in its own words, which says less than we can and arrives during shutdown,
  where the log is the only thing anybody has. Running the work as a plain task and waiting on it
  protects it exactly as well, and leaves the failure ours to report. Checked both ways: with the
  shield, the loop's exception handler reports `RuntimeError exception in shielded future` and
  nothing else; without it, the log says which item, that it was shutting down, and what went
  wrong, and the loop reports nothing at all.

  How it went: the first attempt kept the shield and retrieved
  the inner exception, on the assumption that retrieving it was what stopped asyncio complaining.
  It was not, and the comment written to explain it was wrong; the message is keyed on the shield
  being cancelled, not on whether anybody read the result. Running it proved that, and the fix
  changed accordingly.

Known and not acted on: `mirrored_notes` and `item_assignments` grow without ever being pruned,
unlike `webhook_events`. A note row is about sixty bytes and cannot be needed once its delivery
has aged out of the seven day retention window, so pruning it is safe and easy whenever the size
starts to matter. It does not yet.

### What the coverage report had to say

The suite had never been measured, only counted. Running it under coverage put 98% of production
statements on a line that some test executes, which is a better number than expected and not the
point: the useful part was the 43 that nothing reaches, read one at a time to ask whether each was
unreachable by design or untested by accident.

Most were the first. Guard clauses that return early on an empty list, the `raise` that passes a
cancellation along, `setup_hook` and `on_ready`, which need a live gateway. Four were not.

- **A branch in `EventRouter.dispatch` that could not fire and would have done nothing if it had.**
  It answered `ignored` for GitHub's `ping`, which reads as though the ping is handled there. It is
  not: `ping` is absent from `SUPPORTED_EVENTS`, so `will_act_on` refuses it before the route ever
  records a delivery, `register` refuses to take a handler for it, and the very next line in
  `dispatch` returns the same `ignored` for anything unsupported. Three separate reasons it never
  runs, and no behaviour behind it. Proved before removing it, by making the branch raise and
  running the whole suite: 952 passed. Gone, along with the constant it was the only reader of.
  The two endpoint tests that post a ping and expect `ignored` still pass and are where that
  behaviour belongs.
- **The two guards below it, which can fire, and had no tests.** They look like the same
  duplication and are not, because the route and the worker ask at different times. The route
  checks before a delivery is written down; the worker dispatches it minutes or a deploy later.
  Take an action off the supported list, or stop registering a handler, and the deliveries already
  in the queue arrive at exactly these two lines. Raising there would spend sixteen attempts and
  two hours of backoff on work this version of the bot is never going to do. Two tests now, named
  for the deploy rather than for the branch.
- **The race in `/register` had a comment but no test.** Two people running it at the same moment
  both get past the checks for an existing guild and an existing repository, because neither has
  committed, and the database settles it on the unique index. The loser has to hear a refusal
  rather than a driver error with an index name in it. Eight concurrent callers, following the
  shape the `/link` test already uses: exactly one is told it registered, one row and one channel
  mapping exist, and nobody sees anything they cannot act on. Checked it reaches the branch by
  making the branch raise, which failed three of the eight.
- **A fallback in the repository parser, and a comment that oversold it.** It reconstructs the
  owner by splitting `full_name` when the owner block has no usable login, and the comment said
  "some payloads carry only full_name", which is not something any payload read here does. The
  fallback is worth keeping, because guessing the owner is recoverable and dropping the delivery
  is not, but that is the reason and it now says so.

Left alone and worth naming, so the next pass does not go looking: `/pr` and `/issue` each carry
two refusals for states the commands cannot produce, one for a link with no number and one for a
repository with no channel mapped, when the link parsers guarantee the number and `/register`
writes the mapping in the same transaction as the row. They stay because the thing they guard
against is a `SyncsItems` implementation that behaves differently, which is a protocol anything
can satisfy.

### Chasing the rest of the coverage, and what it turned up instead

Thirty statements were left unexecuted after the last pass. Most of the work here was writing the
tests that reach them, which is worth listing briefly and is not the interesting part.

Covered: the GitHub client's unusable pull request body, its non-object JSON body, the client it
builds for itself rather than the one tests inject, and the local clock it falls back to when a
proxy strips GitHub's `date` header. `/set_channel` before `/register`, which had no test at all,
along with what `replaced` says when a type moves channel and when it has never had one. A denial
message for a server that has blanked every role name, which has to stop rather than trail off
after a colon. A comment with no usable id, which cannot be claimed and so cannot be posted once.
A note whose parser refused it, where the step that closes a review request must not run either.
`get_settings`, which wiring calls and nothing else did. Both stores being asked to release an
empty set, asserted as sending no statement rather than as not raising. `run` using the configured
host and port, which were documented settings that nothing read. `setup_hook`, where an installed
command either reaches the tree or silently stops existing in Discord.

Two are worth more than the line they cover.

- **Locking after being overtaken mid-flight.** Only the database half of a sync is ordered. A
  close that was already stale when it started never gets past the database, and there was a test
  for that. A close that is current when it reads and is overtaken while it is talking to Discord
  is a different thing, and locking is where it shows: it is the last step and it is decided from
  a snapshot several calls old, so the reopened issue ends in a thread nobody can post in. Stale
  metadata is corrected by the next delivery; a locked thread is not. Driven by a gateway that
  runs the reopen from inside the Discord call, which is where the window actually is, and checked
  by deleting the guard and watching only this test fail.
- **A shutdown that gives up waiting, and one that fails while it waits.** Both are logged and
  neither had ever been executed, and during shutdown the log is all anybody gets.

The coverage numbers moved from 43 missed to 9. The nine left are a defensive raise for an upsert
that returns nothing, `on_ready`, `if __name__ == "__main__"`, and the three refusals in `/pr` and
`/issue` for states the commands cannot produce.

### Two tests that stopped testing anything under load

The report is what found this, not by what it covered but by what it stopped covering. A run on a
busy machine showed `worker.py` missing the two lines a test named
`test_the_rest_of_the_batch_is_handed_back` exists to reach, while that test passed.

It waited for the worker to lease its batch with `await asyncio.sleep(0.2)`. Leasing is a database
round trip, and on a loaded machine it outlasts any sleep short enough to be worth writing, so the
cancellation landed before the first delivery was handed over. Every assertion in the test is
satisfied by that too: nothing was tried, so nothing used an attempt and nothing was left locked.
It has waited on a condition since, which is what the file's own `_until` helper was written for
and says so in its docstring, three tests above the one that ignored it.

The two reviewer ping tests had the same shape, cancelling on a fixed deadline meant to land
inside the Discord post. Proved by making the thread creation take half a second: the cancellation
lands before the ping is attempted, and both tests carry on passing. They now cancel when the
gateway says the post has begun.

Worth being straight about what that does and does not settle. It fixes a defect those tests
demonstrably had. It is not established that it is the cause of the intermittent failure of
`test_the_owed_ping_goes_out_on_the_retry` seen twice earlier, which fifteen consecutive runs
would not reproduce. The remaining candidate is a real one: the ping claim commits inside a
transaction whose `__aexit__` is a suspension point, so a cancellation delivered after the COMMIT
is sent and before the block returns leaves `logins` unbound, the hand-back unrun and the ping
owed to nobody. That is a window measured in the time a commit takes to acknowledge, and it stays
on the list rather than being called fixed.

### The last six statements, and what branch coverage said afterwards

Five of the six were reachable after all, and the sixth was a flaky test rather than a gap.

The three refusals in `/pr` and `/issue` were written off last time as unreachable, which was
right about the wiring and wrong about the conclusion. `ManualSync` takes its link parser, its
fetch and its `SyncsItems` as constructor arguments, so all three can be driven at the boundary
they exist for: a parser that drops the number, a sync reporting nothing to sync into, and a sync
reporting success with no thread. The last one matters most, because `thread_id` becomes a channel
link in the reply and `None` there is a message pointing at nothing.

`get_or_create` raising when the row it just conflicted with is no longer there is simulated at the
read, because the two statements are inside one method call and nothing can be interleaved between
them from outside. What is under test is what the caller is handed: a `None` flowing on becomes an
AttributeError several frames later with nothing in it naming the item. `on_ready` runs on every
reconnect, when `user` is still None. `python -m shannon.main` goes through the guard at the bottom
of the file, which the console script in pyproject does not, run by path rather than by module name
because the module is already imported and `run_module` warns about that.

The sixth was `registration.py`, which had been covered the round before and was not this time.
Same code, same suite: eight concurrent callers reach the losing path only when the scheduler
interleaves their checks before the first commit, which it does on most runs. Coverage that moves
on its own is the symptom. It is arranged now rather than raced, with one session holding an
uncommitted row so every check comes back empty and the insert stops on the unique index, and with
PostgreSQL itself asked whether a backend is waiting on a lock rather than a sleep guessing at it.
The burst test stays, because one winner and one row across eight callers is a different claim.

Statement coverage reached 100% there, which is a weaker statement than it sounds: every line ran
at least once, not every branch went both ways. Measured properly, four branches out of 446 had
only ever gone one way, and two of them were worth acting on.

- **An optional parameter nothing had ever left out.** `get_by_number` took
  `object_type: ObjectType | None = None` and narrowed the query when it was given. Both callers
  in the services and all four in the tests pass it, so the None path existed for nobody, and the
  only thing the option bought was a way to be handed a pull request when an issue was wanted. It
  is required now and the branch went with it.
- **Both guards in `responses.py`, which had no test of its own.** `reply` picks between Discord's
  two send paths and `defer` does nothing to an interaction already answered. No command reaches
  either, since each defers once and replies once; they are there so a command doing otherwise
  fails visibly rather than by leaving somebody at a spinner.
- **The reload after the rename check.** The GitHub call deliberately sits between two
  transactions, because the sync path refuses to hold one across the network, and that leaves a
  window in which the repository can be unregistered. Reproduced by deleting the row from inside
  the fake's `get_repository`, which is exactly where the window is.

One partial branch is left and is meant to stay. The line-dropping loop in `fit` cannot exit
normally: the function is only entered above two thousand characters, the per-line costs sum to
exactly the length of the message, and the budget is 1998, so it always breaks. Checked by
arithmetic rather than asserted. Restructuring working code so a tool can see that is the wrong
way round, and the number carries the caveat instead.

## MVP 3: status and priority

The first time this bot writes to GitHub. Everything before it read GitHub and wrote Discord, and
the whole design rests on that being one directional, so adding a write needed more care than the
eight commands it delivers would suggest.

### Added

- **Eight commands** (closes the status and priority half of the requirements)
  - `/set_backlog`, `/set_not_reviewed`, `/set_in_review`, `/set_ready_for_merge`, `/set_done`,
    `/set_high_priority`, `/set_med_priority`, `/set_low_priority`.
  - None takes an argument. They act on the thread they are run in, which is the item the person
    running one is already looking at; asking for a link as well would be asking somebody to name
    the thing on their screen. `TrackedItemStore.get_by_number` gained a sibling, `get_by_thread`.
  - Eight separate commands rather than one with a choice, because that is what the requirements
    list and because Discord shows them in the picker as eight things a reviewer can do. They are
    built from two tables in `commands/workflow.py`; the only thing that differs between them is
    the label they set and the sentence they answer with.
  - Reviewers and Project Managers, per the permissions table. Developers are deliberately
    absent: status is the record of what a reviewer decided about somebody's work, and the author
    of that work moving it to ready for merge is the review step going missing.

- **A write path to GitHub** (`add_label`, `remove_label` on the client)
  - Label names are URL encoded, which matters because `priority: high` is a real label style and
    unencoded it changes which path is hit.
  - A 404 on removal is treated as done rather than as failure. Removals are computed from a
    snapshot read a moment earlier, so a label somebody else took off in between leaves the item
    where the caller wanted it, and failing would have them retrying towards a state they are
    already in.

- **`github/labels.py`**, which decides what to take off and what to put on
  - The hard half is removal. Priority has been read from whatever spelling a repository already
    uses since MVP 2, so an item can be carrying `urgent` or `HIGH_PRIORITY`, and a change that
    only writes the new label leaves the old one saying something else. Whatever `parse_priority`
    reads is what comes off.
  - Status is matched only on the exact written spellings, unlike priority. A repository is free
    to have a label called `done` or `review` meaning its own thing, and reading those as
    workflow states would move items through a process nobody asked for.

### The direction that does not exist

Mirroring reads GitHub and writes Discord. Nothing on that path writes back, and it must not: a
label this bot wrote would arrive as a `labeled` delivery, sync, and be written again.

That asymmetry has consequences worth stating rather than discovering. Closing an issue sets the
stored status to DONE and locks the thread, and leaves GitHub unlabelled until somebody runs
`/set_done`. Reopening one clears the stored status and leaves the DONE label behind until
somebody runs another command. Neither is reconcilable without the mirror writing back, so
neither is treated as a defect; the manual route out of both exists and is one command.

The remove-then-add pair generates two deliveries, and GitHub does not guarantee their order.
Processed backwards, the older payload's labels win and the priority reads as it was. The
high water mark cannot break that tie, because both carry the same timestamp. This is the
existing property of mirroring rather than anything new, and it corrects itself on the next
delivery for the item; it is recorded because generating pairs makes it more likely to be met.

### What an adversarial review of it found

Six independent lenses over the new code, each finding handed to a verifier told to refute it.
Eleven survived, ten did not. Three were defects that would have shipped.

- **A closed issue silently reverted any status it was given.** `/set_backlog` on one wrote the
  label to GitHub, stored the status, reported success, and then its own re-render called
  `IssuePolicy.status_for`, which returns DONE for any closed snapshot, and put it straight back.
  GitHub said BACKLOG, the database and the thread said DONE, and nothing reconciled them because
  status is never derived from labels. Three of the six lenses found it separately. Refused now,
  symmetrically with the open issue case that was already there: an issue's status is not this
  service's alone to decide, so both directions of disagreement are refused rather than written.
- **A `/set_done` whose lock failed could never be repaired.** Locking is a separate Discord
  permission, so a server can let the bot open and edit threads and not let it close one. The
  status was already stored as DONE by then, so the retry hit the READY_FOR_MERGE gate and was
  refused for being exactly what the first run had made it. Nothing else locks a pull request's
  thread, since `PullRequestPolicy.locked` returns None. Already being DONE passes the gate now,
  and a repeat is what gets the lock a second go.
- **It locked the thread the command was run in, not the one it wrote to.** A thread deleted
  mid-command has the sync open a replacement, and the lock went to the dead id.

Reverting all three at once fails exactly the three tests written for them and nothing else.

Three comments were wrong, which matters here because they are load-bearing. `labels.py` claimed
to strip `P1`, which `parse_priority` does not read at all, and which had just been corrected in
`priority.py` and missed in the second place. `items.py` said a locked thread rejects edits,
which a test three files away disproves; the ordering it justifies is still right, for a
different reason. The 404 reply said "at that link" for eight commands that take no link.

## MVP 4: project boards

The requirements name three webhook events for this, and none of them can fire. Establishing that
before writing anything was most of the work, and it changed the shape of the rest.

### The events are dead, and the replacements do not reach us

Projects (classic) was sunset on GitHub.com on 23 August 2024, its REST API on 1 April 2025, and
it was removed from Enterprise Server in 3.17; the last release that had it went end of life on
1 July 2026. So `project_card.created` and `project_card.moved` cannot arrive. `project_card.updated`
was never a valid action even while classic existed: the five were `converted`, `created`,
`deleted`, `edited` and `moved`.

All three are still documented, with an availability line and full action lists, which is a
leftover in the published schema rather than a promise. A bot subscribed to them receives nothing,
for ever, with no error, and that is exactly what would have been built.

The replacements are `projects_v2`, `projects_v2_item` and `projects_v2_status_update`, and they
are organisation scope only. A repository webhook receives none of them. A project owned by a user
account emits none of them at all, and `Canon-Regularis` is a user account, so there is no event to
subscribe to and no configuration that creates one.

### So the board is polled

GitHub shipped a REST API for Projects v2 in September 2025, and unlike the webhooks it covers
user-owned projects. `ProjectPoller` reads the board on a timer beside the delivery worker. The
cost is latency, bounded by the interval; the saving is that there is no second webhook to
install.

The board answers with every card every time, so the work is deciding which of them moved, and
most of what is tested here is what does not happen: an unchanged board is not mirrored again, one
card per thread however often it is read, and nothing at all when no board is configured.

### Added

- **A third object type.** `TicketSnapshot` satisfies `TrackedSnapshot` with nothing added, which
  is the open/closed property this codebase claimed months ago finally cashing out. `TicketPolicy`
  renders the three-line block the requirements give a ticket: name, link, status, and none of the
  eight other rows, because a draft card has none of them and empty fields read as data missing
  rather than data absent.
- **`domain/board.py`**, mapping a column name to a status. Deliberately more forgiving than the
  label matcher and for the opposite reason: a label namespace is shared with whatever else a
  repository labels things, so `done` there may mean anything, while a Status column is a small set
  somebody chose to describe this workflow. GitHub's own default template, `Todo` / `In Progress` /
  `Done`, is understood, so the board most people point this at first needs no configuration.
- **Cards that wrap an issue or a pull request** move the thread that item already has, through
  `ItemWorkflow.set_status`, which is the path a person takes with `/set_in_review`. Never a second
  thread. Decided by comparing statuses rather than timestamps, because a card and an issue keep
  two different clocks and a card edited for any other reason must not re-assert a status.
- **`/set_channel` offers tickets**, and they have no fallback channel unlike issues. An issue with
  nowhere to go is a mistake; draft cards appearing uninvited in the pull request channel would be
  a surprise.
- **Thread naming moved onto `SyncPolicy`.** It was a module function producing `#7 Title`, and a
  ticket has no number, so it would have read `#0 Title`.

No migration. `github_object_type` is a varchar rather than a native enum precisely so a later
object type costs nothing, and `test_migrations` diffing the applied schema against the models
passes untouched.

### Verified rather than assumed

The token available could not read projects, so the response shapes came from GitHub's published
OpenAPI description rather than from prose or from a live call. All eight user-project routes exist
as built and `content_type` is exactly `Issue | PullRequest | DraftIssue`.

It caught a real defect. The items endpoint has no `page` parameter: pagination is by a cursor in
the Link header. Asking for page two by number is not an error, it is silently the first page
again, so a board of more than a hundred cards would have been read fifty times over and every card
mirrored fifty times. Paging follows the Link header now, bounded, because the cursor is opaque and
a header pointing at itself is indistinguishable from a real next page.

One trap survives being documented only by example: for a single-select field, `value.name` is an
object rather than a string, unlike every other name in that API. Read as a string it returns None
and every card looks statusless, with no error anywhere. Both shapes are accepted.

### What an adversarial review of it found

Four lenses, each finding handed to a verifier told to refute it. Nine survived, five did not.

- **A draft could be recorded and then never shown, indefinitely.** The sync path commits the row,
  timestamp included, before it calls Discord. A thread creation that failed left a row that looked
  current with nothing to show for it, and a filter comparing only timestamps skipped it on every
  later poll. Nothing else rescues a draft: an issue gets another webhook, a draft has only this.
  The filter reads the thread as well as the timestamp now.
- **Every workflow command raised `KeyError` in a ticket thread.** The thread lookup does not filter
  by kind and the workflow registers only pull requests and issues, so `/set_in_review` in a ticket
  thread hit a bare dict lookup, reaching the user as "Something went wrong here" and the log as a
  traceback. It refuses in words now, and says the true thing: a draft has no labels, move its card.
- **One bad card took the rest of the poll with it.** The wrapped half isolated each card and the
  draft half did not, and drafts run first, so a single card Discord refused skipped every later
  draft and the entire wrapped half, none of which had anything wrong with them.
- **A `content_type` that was not a string ended the poll.** A dict lookup on an unhashable key
  raises rather than answering None.
- `_VERDICTS` was defined twice in `formatting.py`, which predates all of this.

Reverting the three behavioural fixes fails exactly the three tests written for them.

### Still open

Nothing here has run against a real board. The parser is checked against GitHub's schema and every
field is guarded, but a shape that differs would show as an unread card rather than an error, which
is the failure mode worth knowing about before the first live poll.

## MVP 5: re-planning and refactorisation

Two halves, and the second one is a list rather than a change: a survey of where the built thing
and the written thing have drifted apart, which is a set of decisions rather than defects.

### The board stopped overruling commands

The worst thing this pass found, and it was a week old rather than a year. `_move_tracked`
compared a card's column against the item's stored status and acted whenever the two differed.
That answers the wrong question. A reviewer running `/set_ready_for_merge` on a pull request whose
card still sat in `In Progress` had the decision reverted by the next poll, silently, inside the
interval, because from where the poller stood a standing disagreement and a fresh move look
identical.

It compares against the column it last saw now, which is what migration `0009` is for. Three
decisions inside that, none of them forced:

- **First sight fills a blank and never overwrites a decision.** With no remembered column, the
  board applies its status only if the item is still NOT_REVIEWED, which is nobody's opinion. If
  somebody has already set one, the column is recorded and left alone. That is what stops a board
  added after the fact from undoing work that predates it.
- **A refused move is still recorded.** A closed issue refuses anything but DONE, but the card did
  move; remembering only the moves that worked would repeat the same complaint every poll for the
  life of the process.
- **Columns compare trimmed and case-folded**, so renaming `Done` to `done` is not a move.

### Refactorisation

- **The layering rule was broken, by MVP 4.** `github/projects.py` imported `BoardItem` from
  `services/projects.py`, and `github/` sits below `services/`. That is the one architectural
  invariant this codebase has. `BoardItem` lives in the adapter now and the service imports
  downward; the whole package was checked for other upward imports and has none.
- **`GitHubClient` did not declare two methods the wiring depends on.** The container hands that
  object to the board reader, which calls `get_json` and `get_pages`. A stand-in satisfying the
  protocol built a container that died on the first poll instead of failing at the seam, which is
  exactly what the conformance table exists to prevent, and it caught the gap the moment the
  protocol grew.
- **Two timestamp parsers in one package.** `mapping.parse_timestamp` already existed; MVP 4 wrote
  a second one doing the same thing.
- **A GitHub outage was logged as a board disagreement.** Every GitHub and Discord failure is a
  ShannonError, so catching that alone reported an outage as forty cards with unsuitable columns.
- **A bad `fields` response was cached for ever.** One wrong answer left every card on the board
  with no column until the process restarted, and nothing distinguishes that from a board whose
  Status field was genuinely renamed. Failures are not remembered now.

### The drift, as a list of decisions

Recorded rather than acted on, because each is a choice about what the product is.

Three of those were acted on rather than recorded, and the section below says what happened to
them. Issue blocks still omit the `Reviewers:` line the output format lists for every item, which
was left alone deliberately: GitHub issues have no reviewers and a row that always reads `None` is
noise rather than information, so `requirements.md` records the difference instead.

Where the specification is stale: `item_assignments.discord_user_id` was dropped in `0008` as a
copy of `user_links`; `webhook_events` became a leased queue and grew five columns; `tracked_items`
grew four; `item_assignments` grew the two claim stamps that stop a double ping; `mirrored_notes`
and `user_links` are whole tables the list never mentions, each added because a specific bug
demanded it; and `Priority.UNSET` is a fourth value because an item with no priority label has to
be something.

Genuinely either way: a guild administrator passes every command gate, where the spec grants Admin
only `/register`. Roles are never pinged, because `allowed_mentions` sets `roles=False` so that
GitHub-authored text cannot reach `@everyone`, and turning bot-authored role pings on means a
narrower rule rather than removing that one. The metadata block carries a `State:` line the output
format does not list. And a status label somebody sets by hand on GitHub is never read back, so the
duplex claim in the Goal holds for board columns and for commands but not for a label typed
directly.


### The three that were acted on

- **A review asked of a GitHub team reached nobody.** Only `requested_reviewers` was read, so a
  pull request whose only reviewer was a team stored nothing and said nothing. Teams are read now
  and shown in the reviewers line, and they are deliberately not given assignment rows. A team
  cannot be mentioned, because `/link` binds a GitHub login to a Discord account and a team has
  none, so a ping could only ever be its name in plain text. Against that, a team row is
  indistinguishable from a person's, and `fulfilled_at` is set by the login of whoever submitted
  the review, which is never a team, so the stamp that stops a retried delivery pinging somebody
  about work they already reviewed would be inert. A review of this found the worse half: with
  the row never fulfilled, a re-request of that team pings nobody at all, because `replace` sees
  an unchanged set, `reopen_if_newer` has no stamp to clear and `claim_notifications` skips a row
  already notified. Closing a team request properly needs a membership lookup no payload carries.
- **`ActorRole.PROJECT_MANAGER` is gone.** It is a Discord permission tier, and no fact about a
  pull request or an issue produces one, so nothing ever wrote it and nothing could have. No
  migration: `role_type` is a plain varchar with no constraint, which is what `varchar_enum`
  exists to explain, and no row can hold a value nothing ever wrote. An earlier draft of this
  section said there was a CHECK constraint. There is not.
- **The specification now matches the schema**, table by table, with the reason beside each
  column the original list did not have.

### And two the same review found in the fix before it

- **The board move was recorded before it was attempted.** Written to justify the refusal case,
  where a closed issue will never accept BACKLOG and re-complaining every poll is pointless, and
  wrongly applied to every failure. A rate limit or a 500 is not a refusal, and marking the move
  as seen meant no later poll looked at that card again, because nothing else ever rederives a
  status from a board. The column is written on the terminal paths and not on the retryable one.
- **Null meant two things.** Never seen and seen-with-no-column both stored null, so clearing a
  card's Status put it back to never seen, re-armed the first-look guard and dropped the next
  real move. The empty string means seen with no column.

### One test that was measuring the weather

`test_finding_an_item_by_number_uses_an_index` ran EXPLAIN against a table holding one row. On one
row a sequential scan really is cheaper and PostgreSQL is right to choose it, so the assertion held
only while the table had no statistics and flipped whenever autovacuum reached it first. It fills
the table and analyses it now, which is the size the test was always about.

That makes three tests this stage that passed for reasons unconnected to what they claimed, and a
fourth that waited on a fixed sleep for two poll cycles and stopped testing anything under load.
The pattern is worth naming: a green suite says the code does what the tests do, not what they say.

### Teams, and the two defects that came with them

A review can be asked of a GitHub team, and until now that request reached nobody. Only
`requested_reviewers` was read; `requested_teams` was not. Fixing it needed two halves at once,
because a team recorded without somewhere to look up who it is on Discord's side is a row nothing
can ever close.

So `team_links` maps a team to a Discord role, `/link_team` writes it, and `ActorRole.REVIEWER_TEAM`
keeps teams apart from people. Apart because the two are told in different words off different
tables, and closed by different rules. Role mentions had to be allowed for any of it to deliver,
which is safe for a reason worth stating: every scrap of GitHub-authored text goes through
`defuse_mentions`, which breaks `<@&123>` as well as `<@123>`, so the only live mentions in any
message are the ones this bot built. `everyone` stays off, because nothing it builds is addressed
to everyone.

A review of the result found two things, both mine, both an hour old.

- **A team was re-pinged once per review round.** Closing every team's request when anybody
  submitted a review left rows stamped that GitHub had never dismissed, and `reopen_if_newer`
  cannot tell that stamp from a genuine re-request. The next ordinary event with a later timestamp,
  a label or an edit, cleared both stamps and pinged the role again for a request nobody had
  answered or re-made. Reproduced before fixing: one ping became three.

  The reasoning behind that code was wrong in both directions. The double ping it was written to
  prevent cannot happen, because `replace` leaves an existing row alone and a row that has been
  pinged keeps its `notified_at`. And the comment claiming the cost was "a team goes untold about a
  re-request" had it backwards: it was told again, repeatedly. A team's request is closed by GitHub
  dropping it from `requested_teams`, which deletes the row, and that is the whole mechanism needed.

- **A team could be impersonated.** Putting teams into the assignments mapping meant team slugs
  were passed to the user link store, which maps GitHub logins to accounts. `/link` has no gate and
  asks GitHub nothing when somebody claims a name for themselves, so any member could `/link
  security` and then appear as, and be pinged as, the `security` team on every pull request in the
  server. Slugs and logins are separate namespaces on GitHub and collisions are ordinary; this one
  is claimable on purpose. Both halves needed closing, since a team colliding with somebody
  genuinely on the item would still have rendered as them.

### What a green suite did not say

Six tests this stage passed for reasons unconnected to their names. One asserted teams were dropped
and so pinned the gap in place. One reached its branch by a path that never touched the code it was
named for. Two waited on a fixed sleep and stopped testing anything under load. One read the query
planner's mood on a table holding one row. One cancelled a loop where the clause it tested could
not fire.

Every one of them was green, and the suite was at a hundred per cent of statements and branches
throughout. What actually found things was reading downstream of a change, a coverage number
refusing to move after it should have, and reviewers told to refute rather than confirm.


### Linking is a project manager's job now

`/link` gated the case where somebody linked an account on another member's behalf and left the
self-claim ungated, on the reasoning that your own account is yours to claim. Nothing checked that
it was. GitHub is never asked whether the login belongs to the person typing it, so anybody in the
server could run `/link torvalds` on themselves and from then on receive every mention meant for
that login: the reviewer ping, the assignee ping, and the mention in every metadata block.

It is the same route by which somebody could have become a review team before teams were given a
table of their own, and it is closed the same way, which is that a person who speaks for the server
does the pointing. The `member` argument still defaults to the caller, so a project manager linking
themselves types no more than before. What changed is who may call it at all.

Real verification would mean asking GitHub whether the account is theirs, which means OAuth and a
consent screen, and that is a different piece of work from a slash command.

### Running it with no Discord, and what fell out

Nothing here came from the test suite. The app was assembled through `build_app`, given its real
lifespan, a real database and a real signed delivery, and run with no Discord token, which is the
documented no-bot mode. A pull request arrived, the worker picked it up, and every attempt failed
with `AttributeError: '_MissingSentinel' object has no attribute 'is_set'`.

That is discord.py's internals talking. It is not an `HTTPException`, so it went straight past the
translation that turns Discord's errors into this project's, and the worker retried an unreadable
internal error sixteen times and wrote it into `last_error` for somebody to puzzle over. Every
operation on a thread resolves a channel first, so the guard goes there: a client that has never
connected refuses with a gateway error, which is retryable, because a bot that has dropped usually
comes back and the delivery should be waiting when it does.

### Six ways one card could stop the board, and one request that told nobody

A round of adversarial review, with each finding handed to a second reader told to refute it. Five
of the six survived that and one was narrowed; the sixth was found by reading the same code again
afterwards. Together they are two shapes, and both are worth naming because neither shows up as a
failure anybody would notice.

**A poll that stops half way stops for good.** `run_forever` catches everything and waits out the
interval, which is right, but it means a card that raises where nobody wrote a branch ends
`run_once` in the middle and takes the cards behind it and the whole wrapped half with it. Nothing
is recorded, so the next poll reads the same board and stops at the same card. The board mirror is
off for the life of the process and the only sign of it is one traceback a minute.

- A draft card's Title is free text with no cap on GitHub's side, unlike an issue's, which GitHub
  holds to 256 characters. Anything past 512 does not fit `tracked_items.title` and raises out of
  the flush as a `DBAPIError`, which is not a `ShannonError` and so missed the per-card handling.
  Board text is now cut to what the row holds before it is written.
- The same for a Status column past 128 characters. The board's Status field is matched by name and
  never by type, so what arrives can be free text somebody pasted in. Cut at the same place, before
  the comparison rather than at the write, so what is compared next poll is what was stored.
- Both halves of the poll now handle a card that fails in a way nobody wrote a branch for: logged
  whole, with the traceback, and the board carries on to the next card.

**Progress written down for a step that failed.** Nothing raises and nothing is logged as an error.
A run gets half way, records the half it did, and the next poll reads that half as the whole.

- A card dragged to Done whose thread Discord then refused to lock. The status is stored in the
  middle of `set_status` and the lock is last, so the retry the poller deliberately left open was
  already dead: the next poll saw the status matching and wrote the move off as seen. A finished
  pull request kept an open thread for ever, and nothing else locks one. The column, not the
  status, is the record of a move having been carried through, so a card whose column says
  otherwise now goes round again.
- A draft whose thread edit was refused. The row is committed before the Discord call, on purpose,
  and a webhook delivery that fails after it is retried by the worker. A card has no worker: it
  comes back only when GitHub's timestamp beats the stored one, and the failed sync had just made
  those equal. The mark is now put back when the mirror does not happen.
- A card the sync refused was counted as mirrored, because only a raise counted as failure. A
  repository with no channel mapped for tickets has every poll report the whole board mirrored,
  for ever, directly under the warning saying the opposite.

**A team asked for a review twice is told once.** GitHub drops a team from `requested_teams` the
moment any member submits a review, and sends no `pull_request` event saying so. The row survives
with its ping stamped, so the next ask arrives with the list exactly as it was, `replace` leaves the
row alone, and nobody is told. There is no escape either: `synchronize` is not a handled action, so
a round of review, fixes and re-request produces no delivery that would have deleted the row.

The fix is the field GitHub sends for exactly this. A `review_requested` event names the party at
the top level, and GitHub only sends one for a party that was not already requested, so being named
there means the last request is over and this is a new one. Acted on once: the payload has to be
newer than the item was before it, or a replayed delivery pings everybody a second time. Both sides
of that comparison are GitHub's clock, never ours. A person has the same hole whenever the review
event never reaches us, and it closes the same way.

### A second hunt, and the four lenses the first one never finished

The first sweep lost seven of its thirteen readers to a session limit, including the ones for
races, hostile input, data integrity and vacuous tests. This ran those again, plus a reader whose
only job was to attack the fixes above, and each finding went to a second reader told to refute it.
Eight survived. Four of them are named below; the rest were already closed by the work above, and
one of those was found twice, independently, which is the first time anything here has been.

**A request has an age, and nothing recorded it.** Two of the eight were the same missing fact.
A review request row carried when we pinged and when a review closed it, both on our clock, and
nothing said when the request itself was made. So:

- A `pull_request_review` delivery runs the ledger before its Discord post and again on every
  retry, and it has sixteen attempts across two hours to be retried in. A re-request made inside
  that window was closed a second time by the next attempt, with the review's own timestamp. The
  stamp then read as an answered request, and the next label or edit reopened it and pinged for an
  ask nobody had made.
- Telling a re-request from the same delivery arriving twice was done by comparing the payload
  against the tracked item's high-water mark, which is a question about the item and not about the
  row. GitHub sends one delivery per party asked and gives them the same second, so one review
  request naming two people raised the mark on the first and the second read it as a replay: the
  party named second was never pinged.

`item_assignments.requested_at` is the fact both were guessing at, on GitHub's clock so that both
sides of every comparison are on the same one. Set when the row is written and moved forward when
the request is made again; a review will not close a request younger than itself, and a re-request
older than the row is a replay. The item-level proxy is gone.

**A finished pull request could never be discussed again.** `/set_done` locks the thread, and
nothing anywhere unlocked one: `PullRequestPolicy.locked` returns None on every sync, so the only
lock a pull request ever gets is that one and no webhook was ever going to lift it. Moving it back
out of DONE is allowed, and `/set_in_review` wrote the label, moved the stored status, reported
success, and left the thread shut. It gives the thread back now, and only when DONE is on one side
of the move or the other, so an ordinary status change still costs no call to Discord.

**A sync decided it was current before anything was locked.** The staleness check
reads the item's mark and acts on it several statements later, under read committed, which gives no
snapshot stability inside a transaction. Two syncs of one item overlap by design, whether `/pr`
beside the worker, several events for one item at once, or a second replica, so both read the mark
before either
commits, both answer "not superseded", and neither takes the stale exit. The one carrying the older
payload then writes its whole snapshot over the newer one, down to deleting a reviewer's row with
its `notified_at` and putting back somebody the newer payload had removed, who is then pinged again.

The read holds the row now, so the second one in sees what the first wrote and decides against
that instead. A new item has no row to lock yet, which is what `get_or_create`'s own conflict
handling was already for.

Worth recording how nearly this went the other way. The same three lines were written once before
and taken straight back out: the run carrying them was three times slower than the run without and
two tests failed in a fixture, so it read as an exclusive lock on the busiest row of the sync path
starving the suite. That was wrong. The failures were `asyncpg.connect` giving up after sixty
seconds, which is connection pressure and not lock contention, and the pressure was several test
runs and eighteen review agents sharing one PostgreSQL. Measured again on a quiet machine the
locked suite is 8:13 against 11:02 for the unlocked one, which is to say the difference was never
there at all. The lesson is the cheaper one: a measurement taken on a busy machine is not a
measurement, and a fix should not be abandoned on the strength of one.

**Two more from the same session, found by hand.** A board read hands the same card back more than
once whenever a cursor pages through a list somebody is editing, and the draft half mirrored every
copy, because the stored state is read once for the whole board and never written to. And a spent
GitHub rate limit was polled straight through: the client already works out when the window
reopens, and nothing read it, so the poller went back every interval for the whole window, worse
than wasted, since GitHub lengthens a secondary limit for requests made during one.

### What the tests were not saying

Two tests were found passing for reasons unconnected to their names, both by mutating the code
they were named for and watching them stay green.

`test_a_review_with_no_author_is_left_alone` ran against a repository nobody had registered, so it
returned two guards before the one it was named for and went on passing with that guard deleted.
It asserted nothing at all, as did the two beside it, so any of them could have closed a request
and stayed green. All three have a real open request in front of them now and say what happened to
it.

`test_github_is_written_before_discord` failed every GitHub call, including the read that comes
first, at which point nothing has been attempted and the order it is named for is never
exercised. It passed with the label write moved after the re-render. The refusal is on the write
now, and it checks that Discord was left alone.

A third was accurate and is not a defect: nothing pins the sync path's team-slug filter, because
the renderer names teams plainly and never looks one up in the account map, so deleting the filter
changes no behaviour today. It is defence in depth and its comment now says so rather than
claiming to be the thing standing in the way.

### Ruled out

Recorded because they were checked properly and are worth not checking again. Every migration
round-trips: applied to head, taken down to base and back up, `alembic check` finds nothing and the
schema is byte-identical to a fresh one. The four webhook parsers were given 7368 mutated bodies,
every field of every real payload replaced with each of twenty-three hostile values and separately
deleted, and raised nothing. The endpoint's own limits hold over real sockets, as does redirect
following, Link-header pagination and the rate-limit classification. `.env.example` was missing
four settings, one of them the number that turns the board mirror on, so a guard now compares it
against the settings object.

## A third hunt, over ground the first two never touched

Six lenses again, none of them repeats: the delivery queue and the worker's lifecycle, process
startup and shutdown, the pure domain layer attacked with invariants rather than examples, what
actually reaches a Discord message, at-least-once end to end, and whether what is documented is
what happens. Ten findings survived a reader told to refute them, and none was refuted. Nine are
fixed below. The tenth is recorded at the end.

### The documented install did not work

`docker compose up` could not bring the stack up after the README's own first step. Compose reads
`./.env` for interpolation, the README says to begin with `cp .env.example .env`, and that file
carries the host's `localhost:5433` database URL. So `${SHANNON_DATABASE_URL:-...@db:5432/...}`
never reached its default and handed both containers their own loopback, where nothing is
listening: `migrate` died on connection refused and `app` waited on it for ever. The one setting
whose value inside the network is not the value outside it is now written out rather than
interpolated, and `docker compose config` was read back both with and without a `.env` to prove it.

### The image reported healthy at the moment the service reported it was not

The Dockerfile's HEALTHCHECK was a bare TCP connect, under a comment claiming the service exposes
no health route. It does, it answers 503 when the database is unreachable or the worker has died,
and that is the whole reason it exists. A socket that opens proves only that uvicorn is listening,
and uvicorn goes on listening with a dead worker behind it and a queue that only grows. CI's image
job polls container health, so this was the check that actually decided. It calls `/health` now,
through urllib rather than curl, which the slim base image does not carry.

### Three ways the process could stop doing its job and say nothing

- **The worker waited for Discord for ever.** discord.py reconnects by design, so an outage,
  blocked egress or a handshake that never completes leaves `start()` running and the connection
  never made. The worker sat in the pre-loop wait for the life of the process: nothing leased,
  nothing pruned. It goes ahead without Discord after five minutes now, and every delivery then
  fails with a retryable gateway error that says why. A queue draining slowly with a visible reason
  beats one that never moves.
- **`/health` called that healthy.** Both it and the gateway check answered on the bot's task not
  having finished, which is true of a client retrying for ever. It asks the client whether it has
  actually arrived.
- **The startup database check had no deadline.** asyncpg's sixty seconds bound the handshake, not
  the query, so a server that accepts the connection and then goes quiet left the lifespan blocked
  before `yield`. Uvicorn opens no listening socket until startup returns and reads a signal only
  afterwards, so the process served nothing, answered no health check, and could not be told to
  stop. Fifteen seconds now, then it fails with something an operator can act on.

### A batch nobody handed back

Everything a handler can raise is dealt with inside `_handle`. What escapes it is the write that
records the outcome. That the delivery itself comes round again when that write fails is the
documented contract, `mirrored_notes` exists to make it safe, and a test pins it, so that half is
left exactly as it was. What was not intended is the rest of the batch going with it: up to nine
deliveries nothing had touched sat marked PROCESSING under a live lease, invisible to this worker
and to any other, until it lapsed a quarter of an hour later.

They are handed back now, from the failing delivery onward, and the error still comes out of
`run_once` so that deciding whether to carry on stays with `run_forever`. Because `release` only
moves rows still marked PROCESSING, a write that did commit is left alone and one that did not
comes back for another go. Worth recording that the first attempt at this swallowed the error as
well, and the test that already pinned the contract is what caught it.

### The priority commands never converged on a repository that spells its labels in lowercase

`status_change` compares case-folded and `priority_change` did not, in the same module. GitHub's own
stock labels are lowercase, and it matches a label name without regard to case, so an item carrying
`high` had that label read as stale purely for its case: it came off, `HIGH` went on, and the add
re-attached the very label just removed. The item still read `high`, the next run of the command did
the same two writes again, and every one of them answered "is now HIGH priority" for an item that
had been HIGH all along. Beside it, the re-render appended the label being added even when the item
already carried it, so a pull request holding `HIGH` and `urgent` rendered its tag twice, and which
of the two happened depended on the order GitHub returned the labels in.

### And the README described a schema it no longer had

Seven tables where there are eight, `team_links` missing although the same README documents the
command that needs it, and a revision range stopping at `0007` with eleven on disk. Three of the
README's claims are restatements of things the tree already decides, so three tests now compare
them against the tree: every table on the metadata, every setting on the object, and the revision
range against the files. The changelog's own claim that enums carry a `CHECK` constraint is
corrected too. They never have: `create_constraint` has defaulted to False since SQLAlchemy 1.4,
`varchar_enum` says so, the README says so, and a later stage had already removed an enum value on
the strength of the opposite being true.

### Left alone, on purpose

`fit` drops from the first line that will not fit rather than skipping it and keeping the shorter
lines below, so a very long field costs the fields under it. That is what "trim on a line boundary"
means, a test pins the prefix, and the alternative leaves a hole in the middle of a block whose
trailing marker says it was cut at the end. Recorded rather than changed, because it is a judgement
somebody already made and wrote down.

## A fourth look: the race closed, and a mutation campaign

The six readers planned for this round all died to a rate limit before they read anything, so this
was done by hand and by machine instead.

### The overlapping-sync race is fixed

The three lines that close it were written two sessions ago, measured, and taken straight back out
because the run carrying them was three times slower than the run without and two tests failed in
a fixture. That reading was wrong. The failures were `asyncpg.connect` giving up after sixty
seconds, which is connection pressure rather than lock contention, and the pressure was several
test runs and eighteen review agents sharing one PostgreSQL. Measured again with the machine to
itself, the locked suite is 8:13 against 11:02 for the unlocked one.

So the read that decides whether a delivery is stale now holds the row for the rest of its
transaction. Two syncs of one item overlap by design, and without it both read the mark before
either commits, both answer "not superseded", and the one carrying the older payload writes its
whole snapshot over the newer one: title, state and priority, and the reviewers, whose rows
`replace` deletes and reinserts with `notified_at` cleared, so somebody the newer payload had
removed goes back on the item and is pinged for it again.

### Seven guards nothing was checking

A generated mutation campaign over ten modules: every comparison and boolean operator flipped one
at a time, eighty-five mutants, each run against the tests that name its module. Sixty-one died.
Of the twenty-four that lived, seven were real gaps and are now closed.

- **`LabelChange.nothing_to_do`** is `not remove and not add`, and turning that `and` into an `or`
  changed nothing any test could see. Every assertion about the property said it was true and none
  said it was false. What the wrong version costs: an item already stored at BACKLOG, wearing a
  stray second status label, asked for BACKLOG again returns early and never strips the stray one.
  The test that looks like it covers this does not, because its stored status differs from the one
  being set, so the guard's second half is false and the early return never fires either way.
- **Six guards in `mapping.py`**, all the same shape. `if not isinstance(x, str) or not x` turned
  into an `and` accepts a field that is present and empty, or present and the wrong type, and no
  test noticed for the login, the team slug, the repository name, a label name, or either of the
  two link fallbacks. There was no test file for that module at all: the parsers were covered
  against payloads missing a key or shaped wrongly at the top, never against a key that is there
  and useless. What the wrong version costs is not an exception but an `Actor` whose login is the
  empty string reaching the assignment store and the renderer, and a blank tag in a thread.

### And seventeen that were not

Recorded because a mutation report is only worth reading if it says which survivors do not matter.
Three are boundary flips on timestamp comparisons, `<` against `<=`, which differ only when two
times are equal to the microsecond. Two are inside a logging branch that runs while the process is
shutting down. The other twelve were an artefact of the campaign itself: it ran each module against
the tests that name it, and `get_by_number` is reached by the note path rather than by the sync
files, so a dozen WHERE clauses looked unpinned when they were not. Re-run against the whole
integration tier, they die. The lesson is about the method rather than the code: a surviving mutant
is a question, not an answer, and the first thing to ask is whether the tests that should have
killed it were even running.

## A fifth look, to a product standard

Six lenses again: authorisation boundaries, what happens to everything already mirrored when the
setup changes underneath it, the issue path, behaviour at volume, the protocol seams, and what a
person actually sees when it goes wrong. The readers ran out of quota partway, so two findings got
a full adversarial verification and the rest are recorded below as leads rather than as facts.

### A comment on a deleted thread was the comment that got lost

Somebody deletes an item's thread in Discord. The next comment or review arrives, cannot post,
lets go of the dead pointer and asks to be tried again. Nothing rebuilds the thread: only a sync
can, because only a sync has the channel and the metadata, and a comment is not an item event. So
the retry found the pointer still null, raised the same thing again, and sixteen attempts and two
hours later the note was dropped. Every comment and review left in the meantime went the same way,
until some unrelated `pull_request` or `issues` action happened to arrive and rebuild the thread as
a side effect. On a quiet item that is never.

The note mirror now asks for the rebuild it was already assuming would happen, and its own retry
posts the note into the new thread. That is the only call to GitHub anywhere on the note path and
it fires when a thread has actually gone rather than on every comment, which is worth stating
because it is a dependency the path did not have before. It is optional at the wiring rather than
baked in, so a mirror with nothing passed behaves exactly as it did.

### A delivery from the past renamed the repository back

An item whose thread has gone is deliberately not turned away as stale, because the thread has to
be rebuilt however old the delivery is. That one path reached `_write` with a superseded payload,
and the rename was being followed above the guard that refuses to believe the rest of it: a
repository renamed or transferred on GitHub had its stored name and URL rolled back to whatever it
was called before. Nothing rewrites that row afterwards, so it stayed wrong until the next current
delivery, which for a quiet repository may never come.

The fix moves the rename below the guard. Worth recording why it was missed: an earlier round fixed
exactly this defect on the ordinary stale path by returning early in `_resolve`, and wrote in this
file that the rename "is now followed only for a delivery that is actually current". That was true
of the case it tested and not of the rebuild bypass, and the test that pins it never reaches
`_write` at all, so the second half stayed broken with a passing test and a changelog entry both
saying otherwise.

### What a user is told when GitHub says no

Three different answers were arriving as "GitHub could not be reached", which was wrong for two of
them and useless for all three. GitHub had answered.

A spent rate limit now says when to come back, using the reset moment the client works out from
GitHub's own headers and which nothing had ever read. A refused token now says the bot's access was
refused and an admin needs to look at it, because nobody running a command can fix that one, and it
no longer echoes an API path at somebody sitting in Discord. Only a genuine outage still says the
service could not be reached.

Two of the three tests that pinned the old wording were testing something else and had hard-coded
it in passing. The third used the rate limit as its example of falling through to the general case,
so it was pinning the defect; it now uses the error that really does mean unreachable.

### The leads, chased

The readers that would have verified these ran out of quota, so they were recorded as leads and
then checked by hand. Three were real and are fixed, one is real and is not, and three were
decisions somebody had already made and written down.

**A board nobody had finished setting up wrote one warning per card per poll.** Tickets have no
channel fallback, so a board configured before `/set_channel` mirrors nothing, and every card was
asked and refused separately: a session, two queries and an identical warning each, once a minute,
for as long as nobody noticed. Nothing about any one card decides that, so the first refusal now
ends the pass and says once what is wrong and what to do about it.

**The poller asked the database once per card.** The draft half of a poll already reads the whole
board's state in one query; the wrapped half asked per card, opening a session each time, for every
card whether or not it had moved. A board is read whole every time, so the number of questions
should follow the number of boards and not the number of cards. It reads once now, the way the
half beside it always did.

**A closed issue can be reopened by a delivery from the same second.** Reproduced: an issue closed
and locked, then the retry of an event stamped the same second lands and takes it back to
NOT_REVIEWED with the thread unlocked, and nothing corrects it until the next event. This one is
recorded rather than fixed, because the obvious fix is wrong. `is_superseded` counts equal
timestamps as current on purpose, and the reason holds: GitHub stamps to the second, two changes
often share one, and treating equal as stale would drop the second of a pair arriving in order,
which is usually the one carrying the newer state. Telling those two apart needs an ordering the
timestamps do not carry, and the queue does have one in its own row ids. That is a schema and a
signature change rather than a comparison, and it wants deciding rather than bolting on.

**Three were already decided.** `tracked_items.discord_thread_id` carries no index, and the store
says why: one row per thread and a handful of commands a day is not an index worth maintaining on
the sync path. The poller reads whichever repository registered first, and `only_one` says why:
one per guild is a constraint, and the process serves one guild. Neither is a defect. The third is
a genuine limitation rather than a bug: there is no way to unregister a guild, so a server that
wants to move to a different repository has no supported route, and the board is addressed by an
owner taken from the repository name, so a transfer to another account silently repoints it. Both
are product decisions and are recorded here as such rather than changed.

## A sixth look, before it runs on a real server

The last few rounds read the code. This one asked a different question: what breaks the first time
somebody actually starts it against Discord and GitHub, which is a question no test with a fake can
answer, because a fake accepts whatever it is handed. Six lenses covered the Discord seam, the
GitHub seam, the protocol boundaries, running more than one copy, recovery, and configuration at
its extremes. Everything below either failed for real or was reproduced against a live database.

### The invite link was missing a permission, and the failure looked like nothing

The metadata block at the top of a thread is one message, written when the thread opens and
rewritten on every event after. Rewriting it means reading it first, and Discord counts reading a
message the bot wrote itself as reading history. `Read Message History` was not in the permission
list in the README.

The failure mode is the bad kind. A refusal becomes `DiscordPermissionError`, which is permanent,
so the delivery is given up on the first attempt rather than retried. The thread appears once,
correctly, and then never changes again, and nothing in Discord says why. Documented now, along
with what goes wrong when it is missing.

### Slash commands take up to an hour to appear, and the log said they were done

Commands are registered globally rather than per guild, which is right: a global registration
survives being added to a second server and needs no guild id at startup. Discord serves global
commands from a cache that can take an hour to catch up, so on a fresh application the commands do
not exist for anyone yet. The log said it had synced them, which reads as ready.

The log now says what actually happened and the README sets the expectation. No behaviour changed;
the wrong expectation was the whole defect.

### Nothing anywhere checked what Discord will accept

Discord validates every command name and description at sync time, and a violation does not fail
gracefully: the sync raises, `setup_hook` raises, and the process ends without connecting. Every
test of a command drives its callback directly, and the fake gateway syncs nothing, so a rename to
an invalid name would have passed the whole suite and then refused to boot.

`tests/unit/test_the_commands_discord_will_accept.py` builds the commands the container really
installs and holds them to Discord's rules: the name pattern, the description limits, the parameter
ceiling, and no two commands answering to one name. All fourteen pass today. It is the first test
here that checks something Discord enforces rather than something this code does.

### A privileged intent that nothing used, and what it quietly turned on

`build_intents` asked for `members`, and the comment beside it and the README both said pinging a
GitHub user needed it. Neither was true. A mention is a user-id mention string built from a
`user_links` row and resolved by Discord on receipt, and the one thing that reads a member is the
permission gate, which reads `interaction.user`: discord.py builds that from the interaction
payload, and its roles resolve against the guild role cache that arrives under the ordinary
`guilds` intent. Verified against the installed library rather than from memory.

Asking anyway cost three things. It is a Developer Portal toggle that stops the process starting at
all when it is missed, which is a first-run failure over a capability nothing used. It needs
Discord's approval past a hundred servers. And discord.py reads it as a request to chunk, so the
entire member list of every server is pulled over the gateway before READY fires and then held in
memory, while READY is exactly what the delivery worker waits for before it will write anything.
Removed, with tests pinning that it and the chunking stay off.

### A label write that GitHub answered 200 to and never wrote

Renaming a repository on GitHub, or transferring an issue, makes every request to the old path a
301. Checked against the live API rather than assumed: `/repos/facebook/jest/issues/1/labels`,
which is the exact endpoint the label writes use, answers 301 pointing at
`https://api.github.com/repositories/15062869/issues/1/labels`.

Following redirects was turned on for reads in an earlier round, where an unfollowed one reached
the user as "GitHub could not be reached". On a write it is worse than not following at all:
httpx re-issues a redirected POST as a bodyless GET, so putting a label on the renamed repository
fetched the label list, was answered 200, and wrote nothing.

Nothing downstream could tell that from success. `/set_in_review` replied that it worked, the
status went into the row and was rendered into the thread, and no later delivery re-derives status
from labels, so nothing ever noticed or repaired it. The removal beside it is a DELETE, which is
not downgraded and does land, so the item is left with its old status label stripped and no new
one. From the board poller the same call is recorded as carried through, so no later poll retries
it either.

Nothing corrects the stored repository name until an item webhook arrives, and no `repository`
event is registered at all, so the stale name is ordinary rather than rare. Writes now follow
redirects themselves, keeping the method, and refuse to follow one off the API host rather than
hand the token to wherever it points. A chain that never resolves still comes back as "GitHub
returned 301", which is loud and retryable.

Worth recording how it hid: the helper that builds a client for the GitHub tests did not turn
redirect following on, so no test could see the transport do the thing that caused this. The helper
now builds the client the way the real one is built.

### Two replicas, one brand-new item, and a review request deleted

The row lock added last round is the whole staleness mechanism: it is what makes the second sync of
one item re-read the row and answer "superseded". A brand-new item has no row to lock, and the
comment beside the lock claimed `get_or_create` covered that case. It does not. It stops a
duplicate key error and then hands back the other transaction's row, unlocked, with staleness never
decided.

A pull request opened with a reviewer already on it is two deliveries milliseconds apart. With two
replicas the queue hands one to each, as designed, and both used to answer "not superseded". The
one carrying the opened event then wrote its whole payload over the other's, and `replace` deletes
the rows of anyone the payload does not list, so the reviewer's row went with it and took
`notified_at` and `requested_at` with it. Run end to end with two worker processes and a real
database: on one replica the reviewer is pinged once; on two, nobody is pinged at all, both
deliveries are recorded processed with no error, and later an ordinary label event re-inserts the
reviewer with `notified_at` empty and pings them for a request nobody made.

The question is now asked in `_write` as well, at the only point a new item can be asked about at
all. It works because the insert is what serialises the two: on a conflict it waits on the unique
index until the other sync commits, so by the time it returns, that sync's timestamp is on the row.
`get_or_create` holds the row it reads back, since every caller of it writes. The rename follow
moved below the item for the same reason: until the row is there, whether to believe the payload is
not known yet.

The same hole in the other direction left a merged pull request stored as open, with the newer
timestamp on it, which nothing later corrects.

### The rebuild the note path could ask for only once

Last round gave the note path a way out of a deleted thread: ask the item's own sync to build a new
one. The ask was made from the branch that clears the dead pointer, and that branch cannot be
reached twice. Every attempt after the first stopped one step earlier, at the item with no thread,
where nothing asked for anything.

So one rebuild that failed for any reason ended the item's mirror. A 502 from GitHub, a spent rate
limit, or the worker's delivery deadline landing inside the rebuild is enough. That note burns its
sixteen attempts, every later comment and review on the item goes the same way, and the item has no
thread until an unrelated item event arrives, which for a closed issue or a merged pull request is
never. The docstring on the ask said the opposite in as many words: "a rebuild that cannot happen
now may well work on the attempt after". The line above it made sure it could not.

The ask moved to `mirror`, where both ways of having nowhere to post arrive, so it repeats for as
long as the delivery does. Verified against the database: with a rebuild that fails once and works
after, the old order asked once, posted nothing, and left the pointer empty across four attempts.

### A Discord outage arrived as somebody else's exception

The two lookups in the thread gateway caught a missing thread and a refused one and let everything
else through as a raw discord.py exception. That includes a 503, and a 500 or 502 that outlived
discord.py's own five retries.

Not a cold path. discord.py drops a thread from the guild cache the moment it archives, so the
fetch is the only route to exactly the archived thread the write path exists to reopen. Two things
went wrong when it fired. `delete` documents itself as best effort and suppresses this project's
gateway error, so a raw one walked straight through it and took down a sync whose useful work was
already done, costing a delivery a retry it did not need. And the command replies match on this
project's errors, so a Discord outage was answered with "something went wrong here, it has been
logged", which is the same unhelpful answer an earlier round fixed for GitHub.

Both lookups translate it now. The order of the arms is the whole distinction, since a refusal is
itself an HTTP exception, and a test says so.

## A seventh look, at the first hour on a real server

Same question as the sixth, pushed further out: not what the code does, but what an operator
running this for the first time actually meets. Six lenses again, over the first ten minutes on an
empty database, real GitHub payloads rather than the hand-built fixtures, Discord's own limits,
the process after a week, what GitHub-authored text does to a message, and being killed and
restarted mid-flight. Each finding below was reproduced, then handed to somebody told to refute
it; three did not survive that and are not here.

### Markdown after a link went to Discord unescaped

`as_plain_text` is the only thing standing between anything anybody writes on GitHub and Discord's
renderer. It escapes one character at a time, except for one alternative in the pattern that
matches a whole span: the `[text](url)` link form. That one is greedy, so on a line carrying a
link it runs from the first bracket to the last closing parenthesis on the line and puts a single
backslash in front of all of it. Every marker in between ships live.

A pull request titled `Fix [regression](https://github.com/o/r/issues/3) in **/*.py (again)` is a
link to an issue, a glob and a parenthetical, and it put an odd number of bold markers into a
metadata block built entirely out of matched pairs. Bold runs past a newline in Discord, so every
label below the title paired with the value of the field underneath it, and whoever wrote the
title chose where that started. The same hole let a code fence through, which opens a block that
runs to the end of the message and swallows the link back to GitHub with it.

The earlier round that turned `ignore_links` off closed the other half of this and the test that
pins it uses a bare URL, so it never touched the link form. Breaking the bracket away from the
parenthesis stops the alternative matching at all, which leaves every marker to be escaped one at
a time like the rest. Six titles of that shape are pinned now, against the escaping itself rather
than against the rendered block, where the block's own markers hide the leak.

### A forum that demands a tag was mapped happily and then refused every thread

A forum channel can be set to require a tag on every post. Nothing here picks one, because which
tag a pull request belongs under is the server's business, so Discord refuses every thread the bot
tries to open in such a channel. `/register` and `/set_channel` both accepted one: the guard asked
whether the channel was a kind that can hold threads, and a forum is.

The refusal then arrives as a 400, which the queue reads as worth retrying, so the first pull
request burned sixteen attempts over two hours and was dropped with one log line. Nobody is told
at any point, and every item after it does the same. Both commands now ask a single question that
covers both cases and answers in a sentence naming the checkbox to turn off.

The claim that Announcement channels fail the same way did not survive: an announcement channel
really is a `discord.TextChannel`, really does pass the guard, and really is offered by the
channel picker, but nobody established that Discord refuses the thread type rather than coercing
it, so it stays unrecorded rather than guessed at.

### A team ping that notified nobody

Discord notifies a role's members only when the role is mentionable or the sender holds Mention
@everyone, @here, and All Roles. Roles are created without that flag, and the permission is not in
the list the README asks for, so on an ordinary server the mention `/link_team` promises rendered
in the thread as a blue pill and reached not one person.

This is the one moment the team feature exists for, and it looks exactly like it worked. It does
not get a second chance either: the ping is claimed before it is sent and stamped as spent whether
or not anybody read it, so every review request that goes past before somebody notices is silent.
User links are unaffected, since a user mention needs no permission, which is why the two look
identical in testing.

`/link_team` now says so in its answer, and the README says so beside the setup steps. A warning
rather than a refusal: the link is worth having either way, and it is one checkbox to fix.

### Shutdown needed fifteen seconds and the container gave it ten

Two shutdown budgets were each written against Docker's ten second default, in different files,
neither aware of the other. The worker grace waits five seconds for the delivery in hand; the
cancellation then unwinds into the thread binding, which waits up to ten more for a thread Discord
has been asked for and not yet answered about. They run one after the other, and neither the
Dockerfile nor the compose file set a stop timeout.

Killed part way through, the worker never hands back the rest of its leased batch, so up to nine
other deliveries sit locked until their fifteen minute lease lapses. The replacement process starts
clean, polls a queue that looks empty, and those pull requests get no thread for a quarter of an
hour with nothing in either log saying why. That is the exact regression an earlier round fixed by
adding the hand-back, made unreachable in the case it was written for. Docker Desktop is worse than
the documented default and stops a container after about a second and a half.

The compose file now allows thirty seconds and says where the number comes from. A test reads both
waits out of the code and the allowance out of the deployment, so raising either budget without
raising the allowance fails rather than quietly going back to being killed.

### A dead worker left a live process that nothing would restart

The delivery worker dying takes the whole point of the process with it, and the only thing that
happened was one line in the log. Uvicorn kept serving, the endpoint kept answering 200 to
deliveries nothing would ever work, and the container sat there.

`/health` reported this correctly and the image's health check read it correctly, and that changed
nothing, because a container restart policy watches the exit code and never the health state. An
unhealthy container that has not exited is a container that waits for a human. An earlier round
recorded this as fixed on the strength of the health check now asking `/health`, which was never
what decided it.

A task the process cannot do its job without now asks the process to stop, by sending it the same
signal an orchestrator would, so the ordinary shutdown still runs and the delivery in hand still
finishes. The worker and the gateway are wired that way; the poller is not, because everything the
webhooks bring still works without it. Half of what ends these tasks is fixed by a restart, a
rotated token first among them. Nothing was being lost while it sat there, which is the one thing
the original report had too high: the endpoint's 200 is the right answer, and those rows are
pending, not failed, so they are worked within milliseconds of the next start.

### A blank database URL failed before anything written to be helpful about it

`build_engine` runs ahead of uvicorn, so a URL that will not parse fails there rather than at the
startup check written to say what is wrong with a database. SQLAlchemy's own words for it name
nothing an operator can go and change, and blank is the shape it usually takes: an empty
`SHANNON_DATABASE_URL=` in a copied `.env` reads as a value that was set, and pydantic takes it.
It now names the setting and shows the shape of a working one.

## An eighth look, at what a person actually does with it

Six lenses over the trust boundary, the eight workflow commands run in every order somebody
really would, the setup being changed after things are already mirrored, the board poller against
a board that is not the one in the tests, the migrations against a database with rows in it, and
a command and the delivery worker touching one item at once. Three findings did not survive being
handed to somebody told to refute them and are not here.

Two more came out of reading the reply table rather than from a lens.

### A missing permission read as a refusal, with a Discord error code attached

The reply table splits GitHub's errors carefully: a spent rate limit says when to come back, a
refused token says an admin has to look, and only a real outage says GitHub could not be reached.
It did nothing of the kind for Discord's. A channel that has gone and a permission nobody granted
are both a gateway error, so both fell through to "Discord refused the update", followed by
whatever discord.py had said.

What that looked like in a thread was `Discord refused the update. Discord will not let the bot
lock the thread: 403 Forbidden (error code: 50013): Missing Permissions`, which names no
permission and no fix, and `Discord refused the update. Channel 12345 is not there`, which names a
snowflake and no action when the fix is one command. A missing permission is the likeliest thing
to go wrong on a server nobody has run this on before. Both have their own row now, above the
general one, and a test moves the general row up and watches them break, because the ordering is
the whole thing.

### A command that did most of its work reported total failure

Locking is deliberately the last step of a status change, because everything before it is worth
keeping when it is refused: the labels are on GitHub, the status is in the row, the thread already
says so. It raised anyway, so the person who ran `/set_done` was told the command had failed and
would reasonably go and check whether the item was done. The two readings are one Discord
permission apart.

The refusal is carried back now instead of raised, and the answer says both halves: the item is
where it was put, the thread could not be locked, that is usually Manage Threads, and running it
again gives the lock another go. The last part already worked and nothing had ever said so. Only
the lock is survivable this way; anything failing before it still fails the whole command, since
then nothing did happen.

That change had a consequence worth recording, because it was caught by a test rather than by
thinking. The board poller depends on `set_status` raising: a raise is what stops it writing the
card's new column down, and not writing the column down is the only thing that brings the card
round again. Swallowing the refusal silently reintroduced a defect this file already records as
fixed, a card dragged to Done keeping an open thread for ever. The poller now reads the refusal
off the outcome and leaves the column alone, which is the same decision made in the open.

### A refused unlock could never be tried again

The other direction of the same step, and worse. A pull request moved out of DONE has to have its
thread given back, and nothing but this path ever does it: `PullRequestPolicy.locked` returns None
on every sync, so no webhook, no `/pr`, no board move touches a pull request's lock. If Discord
refused that one call, the row already said the new status, so the branch that touches the lock
was never reached again, and the repeat that exists to retry a failed lock was gated on the status
being DONE. One 503 left a reopened pull request shut against the discussion it had just been
reopened for, permanently, while every later command answered that it was already where it was
being put.

The repeat now puts the lock where the status says it belongs in both directions. A closed issue
cannot reach it asking to be unlocked, because the guard above refuses any status but DONE for
one, so the only thread this ever opens is one this path shut. The reply distinguishes the two
directions as well: a thread that would not lock is untidy, and a thread that would not unlock is
one nobody can reply in.

### Two commands at once left an open item with a shut thread

Whether to give the thread back was decided from the status read at the top of the command, three
GitHub round trips before the write. Two commands overlapping across that window both decided from
a row neither of them still had: a pull request at READY_FOR_MERGE, one reviewer marking it done
and another putting it back into review, or the board poller doing the second. The one that was
not finishing the item read a status that was not DONE yet, so it never asked for the thread back,
while the other locked it last. The item was left reading IN_REVIEW with its thread shut, both
callers were told they had succeeded, and nothing lifted it.

The status is now read and written under the row's own lock, and the answer that comes back is
what the lock decision is made from. The test that pins it holds the second command at the read
between its own look at the row and its write, using the fake GitHub rather than a sleep: written
against a timer it caught the defect two runs in three, which is worse than not having it.

### A board that could not be read wrote itself over everything

A board's Status field is matched by name, so renaming it is enough to make every card come back
carrying no column at all. That is indistinguishable here from a board where nobody has picked a
status yet, and the poller wrote down what it was told: the empty string over every remembered
column, on every card, in one pass. The poll after the field came back then read the whole board
as having moved into a column and drove all of it through the status commands, stripping whatever
label a person had set by hand while the board was unreadable.

Two things kept it going. The field ids are looked up once per board and kept, and an answer
carrying Title without Status was kept like any other, so a renamed field was read that way for
the life of the process rather than for one poll. That answer is no longer remembered. And the
poller now refuses the one write that does the damage: a card that had a column and now reads as
having none keeps the one it had. Nothing is lost in the case that guard is wrong about, since a
card with no column carries no status to move to and is passed over either way, and the memory
that is kept is a column the card has left, which the next real move still differs from.

### The schema check could not see the thing the models said it checked

`ix_webhook_events_live` is what keeps the delivery lease off a full table scan, and its predicate
is why it stays small however long deliveries are kept. The comment beside it said the string had
to match the migration byte for byte or the schema diff in `test_migrations` would fail. It would
not: alembic's PostgreSQL comparison ignores an index's WHERE clause, so widening the predicate,
narrowing it or deleting it outright all left that test answering with no differences.

Nothing was actually wrong with the schema, which is why nothing showed. The predicate is now read
back out of `pg_indexes` and compared against the statuses `live()` names, so the claim the models
make is one something enforces.

### `/set_channel` answered from a row nothing was placed by

`/register` maps pull requests and nothing else, so until somebody runs `/set_channel issues`,
issue threads open in the pull request channel through the fallback the issue policy declares.
That is the shipped default and the state most servers are in. The first `/set_channel issues`
then answered from the issue row, which does not exist, so it said nothing at all about the issue
threads sitting in the pull request channel.

Discord cannot move a thread between channels, so every item already tracked keeps the one it has,
and telling the admin where that is exists precisely so they do not go looking for threads that
never went anywhere. The service is handed the fallbacks now, read off the sync policies rather
than restated, and answers from where the threads actually went.

## A ninth look, by changing the code to see what nobody notices

A different method from the eight before it. Six lenses were sent out after logic errors
specifically, and five of them died on a session limit before reporting; the one that finished
found nothing, having gone through the label parsing, every dict keyed by an enum, the orderings,
four hundred combinations of the status commands and a hundred and eighty of the board poller.

So the work here is mutation testing. One operator at a time is changed in place, the tests are
run, and whatever passes anyway is a decision nothing pins. Replaced by character span rather than
by re-emitting the module, because `ast.unparse` strips every comment, and a run killed part way
through would leave the file looking like a machine wrote it. One run was killed, and what it left
was a single `0` turned into a `1`, visible in a one-line diff.

### The module that decides what Discord accepts was pinned by nothing

Nine of the eighteen logic changes possible in `safe_text` went unnoticed by the whole unit tier.
Inverting the comment preview cut, so that short comments are truncated and long ones are not:
unnoticed. Moving Discord's message limit from 2000 to 2001: unnoticed. Turning the boundary at
exactly 2000 from inclusive to exclusive: unnoticed.

The reason is worth writing down because it is a shape rather than an accident. What covers that
module is the block formatters and the property tests, and those assert that the rendered length
is at most `MESSAGE_LIMIT`, comparing the output against the very constant that decides it. Raise
the constant and the assertion rises with it. Those tests could not have failed.

`tests/unit/discord_bot/test_safe_text.py` checks the constants against the numbers Discord
documents, written out separately, and both functions one character either side of every limit
they enforce. Killing the last three took a message whose lines land exactly on the budget, which
lines of equal length can never do: that is why three different one-character changes to the same
arithmetic all survived every other test in the file. Seventeen of the eighteen die now. The
survivor is the seven hundred character comment preview, a product choice with nothing external to
measure it against, so what is pinned is its relationship to the message limit rather than its
value.

### Three renderers of one title disagreed about whitespace

A title of nothing but spaces is truthy, so a check asking whether there is a title answered yes,
and the metadata block rendered a label with nothing after it. The other two renderers of the same
string already knew better: `thread_name` strips, and `TicketPolicy.thread_name` calls an untitled
card an untitled card. A draft titled with spaces opened a thread named "Untitled ticket" whose
first line named it nothing at all, and a field rendered blank reads as the bot having broken
rather than as an item nobody named.

The mapping layer refuses a title that is missing or empty outright, which is why this is the one
shape of it that gets through. All three agree now, and five kinds of whitespace are pinned.

### Two parsers could drop a note without saying so

`parse_comment_event` and `parse_review_event` both end by logging a warning when the note cannot
be read. Inverting the condition that decides whether to log went unnoticed by the whole unit tier
in both files: every refusal would have been silent and every success would have carried the
warning. A note refused there reaches nobody and leaves no row, so that line is the only thing
between "the comment never appeared" and knowing why. Both are pinned now, in both directions.

### What came back already sound

`labels.py`, `urls.py`, `permissions.py` and the four other webhook parsers have no unpinned
decision left in them at all. `mapping.py` has one, and it cannot matter: `split("/", 1)[0]` and
`split("/", 2)[0]` are the same expression.

Also recorded, because it cost time twice: a mutation result is only as good as the tests it was
run against. Four apparent survivors in `policies.py` and `formatting.py`, and one in the event
router, all die against the whole suite and were nothing but a narrow test selection. Half the
survivors in the fourth look's campaign were the same thing. The router one is worth a note of its
own: `EventRouter.handles` has no production caller, since the route asks `will_act_on`, and it
exists for the two tests that check every supported event has a handler. That is a method serving
a test rather than dead code, and it stays.

One methodological cost worth recording too. The mutation runs and the reading agents overlapped,
and one agent read a constant mid-mutation, reported 2001 where the file says 2000, and had to
check it against git and a live import before trusting either. Changing the tree under somebody
reading it wastes both of them.

## A tenth look, at logic that reads from the wrong side

The five lenses that ran out of quota last round, run again: the conditions in the service layer,
the arithmetic the delivery machinery does, every comparison between two moments, the set and dict
work in the stores, and whether the thread can be made to say something untrue. Everything below
was reproduced before it was touched, and one of the reports was refuted and is not here.

### A closed issue could be given an open thread

The rebuild path exists so that an item whose thread somebody deleted gets another one however
old the delivery that finds it. It refuses that delivery about everything else: the title stays as
stored, the state stays as stored, the status stays as stored, and the people stay as stored,
because a payload from before the close is wrong about all of them and a ping cannot be taken
back. The lock was the one thing still read off the payload.

So a closed issue whose thread was deleted, rebuilt from a delivery captured while it was open,
came back with an open thread on an item the row records as closed and DONE. Nothing else shuts
it: an issue's lock is set by exactly one line, reached once per delivery, and a closed issue has
no reason to send another. The requirements say a closed issue's thread is locked.

The lock is now decided where the payload and the row are both in hand, and asked about the item
as it is stored rather than as the payload describes it. The staleness guard that would have
blocked it is skipped for that answer alone, which is sound for the reason the guard exists: it
protects a decision made from a payload that may have been superseded, and a decision made from
the row has nothing to be superseded by. The block beside it had the same fault, recorded below.

### A rebuilt thread reported the payload it had just refused to believe

The same branch, and the same mistake twice over. Having decided not to believe a stale delivery
about the title, the state, the status or the people, it rendered the block from that delivery
anyway. A merged pull request whose thread somebody deleted came back saying `State: Open`, and a
closed issue came back with `State: Open` sitting directly above `Status: DONE`, contradicting
itself and contradicting the row it was built from in the same transaction. The thread was renamed
from the stale title to match.

The stale block is accepted elsewhere on the grounds that the next delivery corrects it, and that
is the premise that fails here. A merged pull request and a closed issue send no further events,
so this was not a window but the last thing the thread ever said.

The block and the thread name are now rendered from the item as stored, for the fields the row
holds, and beside each other so the two cannot describe different states. The people are left
alone: they live in their own table rather than on the row, and the empty mention map that branch
leaves behind is what stops a rebuild pinging whoever was on the item at the time.

### A draft whose first message was refused was never offered again

Opening a thread and writing the first message in it are two Discord calls and two permissions, so
a server that grants Create Public Threads and not Send Messages in Threads refuses the second
every time. The thread is real by then, and the sync attaches it to the row on purpose so that a
retry writes into it rather than opening another beside it.

Putting the card's timestamp back was skipped whenever nothing had been stored before, on the
grounds that a card with no timestamp or no thread is offered again anyway. That describes the row
as it was before the sync, not as the sync had just left it: the row holds both the card's
timestamp and a thread id, so neither escape applied. The card compared its own timestamp with
itself for ever, Discord kept an empty thread named after it with no block inside, and a draft has
no worker to retry it. One warning, then silence.

It now goes back to never seen, which is where a card that failed on its very first mirror
belongs, and the next poll writes the block into the thread that is already there.

### `/set_priority` could not repair what it had half done

The label goes on GitHub first and the row and the thread follow, so a run that fails in between
leaves the three disagreeing. The status half of the same service guards on both the labels and
the stored status before deciding a repeat has nothing to do. The priority half asked GitHub
alone, so the command that exists to put that right answered "already HIGH priority" and wrote
nothing, and nothing else ever rederives a priority: it stayed wrong until an unrelated event for
the item arrived, which for a merged pull request is never.

It asks both now. A repeat with nothing out of step still does nothing at all, which the
requirements are explicit about and which has a test of its own.

Recorded rather than fixed, because it needs that requirement changed rather than read
differently: when GitHub and the row agree and only the thread is stale, no repeat of any of these
commands rewrites the block. `/set_done` is the exception, because its repeat retries the lock.
The requirements say a duplicated command takes no action; making a repeat re-render would be an
action, and it is worth deciding on purpose rather than as a side effect of this.

### A full read reported as cut short

`get_pages` bounds itself at fifty pages, and warned about it from the loop's `else`, which runs
whenever the range is exhausted rather than only when a page was left behind. A list that ends on
exactly the fiftieth page was read whole and logged as truncated. Reproduced against the real
client: forty-nine pages, no warning; fifty pages, read whole, warned; fifty-one, read short and
warned. It now warns only when there was a next page it did not follow. A warning that fires when
nothing is wrong teaches whoever reads the log to skip the line, and the one time it means a board
is being cut off looks exactly like the times it does not.

### A login matched in a case the column never holds

`ItemAssignmentStore.release_notifications` matched on the login as given, while the three other
methods there that take logins all fold first and the column only ever holds folded values. It
works today because its one caller hands back exactly what the claim returned, which came out of
that column. Any other caller would have matched no row, and matching no row there means a ping
stamped as sent that nobody received and nothing revisits. Folded now, with a test that passes the
login in the case GitHub uses.

### A race test that only raced when the machine was quiet

Found by the coverage floor rather than by reading. Three tests in the concurrency file arranged
an overlap by holding a row, starting the other half as a task and sleeping two tenths of a
second. Run on their own they exercised the branch they were written for. Run in a full suite on a
loaded machine, the task had not reached the database at all by the time the sleep ended: the
holder committed first, the sync found the row where it looks for it, and the test passed having
gone down the other path entirely.

They passed either way, which is the worst way for a race test to be wrong, and the only reason it
surfaced is that one of those branches has nothing else covering it. They now ask PostgreSQL
whether anything is waiting on a lock rather than guessing how long that takes, and say so out
loud when nothing ever blocks. The same fault was fixed in the workflow race test earlier this
round, where it showed up as a mutation surviving two runs in three.

### What came back sound

The delivery arithmetic: sixteen attempts really are sixteen tries, the fifteen backoffs
`total_backoff` sums are exactly the fifteen the loop applies, and the give-up boundary is at the
sixteenth. The mention lookups: `/link` and `/link_team` fold on the way in and the renderers fold
on the way out, on both sides. The note keys are prefixed by kind, so a review and a comment
sharing a number cannot be taken for one another. The manual sync compares a link against the
stored name case-insensitively. The board poller normalises both sides of every column comparison.

A refuted one worth recording: the rebuilt block naming people as plain logins instead of mentions
is not a defect but a defence. Thread creation sends that block as a real message under allowed
mentions that permit users, so filling the mention map in would ping the stale set of people the
rest of that path exists to avoid pinging.

## An eleventh look, mutating the service layer

The ninth look mutated the pure modules, where a test run costs a second. This one does the rest,
where a run needs PostgreSQL and costs a minute, so each module was given a test selection first
and the selection was only used once it was shown to cover the module. That discipline is the
whole reason the results below are worth anything: twice already in this project a batch of
apparent survivors turned out to be nothing but a narrow selection.

Six modules, a hundred and twenty-six one-token changes. Two defects worth a test, five decisions
that nothing pinned, and a list of survivors that are survivors for good reasons.

### The guard that let the wrong delivery through

`items.py` gave up one survivor and it was the useful kind. The create-race guard reads
`if superseded and item.discord_thread_id is not None`, and it could be changed to `or` without a
single test noticing, because every case the suite covered had both facts agreeing: an ordinary
creation has neither, and the loser of a race for a brand-new item has both.

The case nothing exercised is the one where exactly one holds. Whichever sync reaches the insert
second is not necessarily the one carrying the older payload: GitHub sends several events for a
new item together and the queue hands them out in parallel, so losing the race says nothing about
knowing less. Under `or` that delivery is discarded whole, and nothing revisits it, because the
row it would have corrected already carries a timestamp newer than the one that wrote it. Now
tested, from the side the suite had never approached.

### The line that decides whether a backlog drains

Four separate one-character changes to
`if handled < self._settings.batch_size and not self._stopping` went unnoticed, which is every
way there is to write that line wrong. It carries three decisions and nothing pinned any of them:
that a full batch goes straight back round, that a short one waits, and that a stop is not made to
wait first.

Each of the three matters somewhere different. Sleeping after a full batch caps the queue at one
batch per interval however far behind it is, which is exactly the moment it must not: a repository
that was busy while the bot was down comes back as a burst. Going straight round after a short one
is a hot loop against the database for as long as the queue is empty, which is nearly always.
Sleeping when a stop has already arrived spends a whole interval before looking at the flag again,
which at the shipped two seconds is invisible and at anything longer is a container killed part
way through the shutdown it was given time for.

Three tests, one for each. Two of them are the same test with the comparison the other way round,
which is the point: the full-batch case cannot tell `<` from `>`, because at exactly the batch
size both are false.

### The line that says the queue is running without Discord

An earlier round gave the wait for the gateway an end, so a client that never connects no longer
parks the queue for the life of the process. What it does instead is go ahead without Discord, and
the one line that says so was not pinned: dropping the negation in front of it left the decision
identical and the log silent. Every delivery then fails with a gateway error that names Discord
rather than the choice that was made about it, and nothing anywhere connects the two. Pinned now,
in both directions.

### What survives, and why each one is left alone

Twenty-one survivors are recorded here rather than chased, because a mutant is a question and
these have answers.

Eleven are constants with no external truth to measure against: five worker settings, the comment
preview length, the exponent clamp. A test asserting `retention == 7 days` restates the line above
it. The one that would have been worth pinning says so itself: `error_limit` is documented as a
readability limit against a `Text` column rather than a schema one, so overshooting it breaks
nothing.

Four are boundaries between two moments that both come from the database clock, in the lease and
the prune. Making them equal would mean freezing that clock, and `<=` is the right side of each:
a delivery due now is due.

Two are `split("/", 1)` against `split("/", 2)` on a name with exactly one slash, which is the
same expression. Two more are the second half of an `or` whose first half already covers every
reachable case, one of them needing a `repositories` row deleted between two statements of the
same read, which nothing can do because the foreign key cascades and there is no unregister.
The last is cancelling a future that is already done, which is a no-op either way.

### A note on the method

The coverage floor cannot find any of this. Branch coverage asks whether an `if` went both ways.
It never asks whether each half of an `and` mattered, and both of this session's real mutation
findings were compound conditions where every test happened to exercise the halves together.

Two of the mutants took the machine down while being checked. Changing `<` to `>` on the poll
decision turns an idle worker into a hot loop against PostgreSQL, and the run has to be killed
rather than waited out. The harness replaces one operator by character span rather than rewriting
the module, so what a kill leaves behind is a one-line diff with every comment intact, which is
the only reason that was cheap rather than expensive.

## A twelfth look, before real people use it

Six lenses over ground the eleven before them had not touched: the whole journey a person takes,
driven end to end and read as a person rather than as a programmer; more than one server; what the
log says to somebody at three in the morning; what runs out first; whether every service is wired
to the thing it should be; and the documentation against what the code does. Five reports were
refuted, two of them after their mechanism had been reproduced, which is the right outcome for a
mechanism that is real and a consequence that is not.

### A repository name is not an identity, and every write used one as if it were

The most serious thing found in twelve rounds. GitHub frees an `owner/name` the moment a
repository is renamed, transferred or deleted, and anybody can take it. The stored name goes stale
by design: nothing corrects it until an item webhook arrives, and a repository renamed away sends
none, so a row can name a path that belongs to a stranger for as long as the server lives.

Every write the workflow commands make was addressed by that string, and nothing compared what
came back against the row it came from. Reproduced against a live database: the status label is
written onto the recycled repository's item of the same number; the re-render then resolves the
fetched snapshot by its own repository id and opens a thread in whichever server registered it;
`/set_done` locks that thread rather than the one the command was run in. The reviewer is told it
worked, their own thread never changes, and every repeat afterwards answers that the item is
already where they put it.

`/pr` and `/issue` had the same hole through a different door. The confirmation they already carry
settles a genuine rename by asking GitHub for the id, and it is only reached when the name
disagrees, so a name that still matches walked straight past it.

Both now compare the fetched snapshot's repository id against the registered one, which costs no
API call because the snapshot already carries it, and both say what actually happened rather than
refusing blankly.

### A permission is not a bad moment

The board poller deliberately does not write a card's column down when its move could not be
carried through, because the column is the record of a move having landed and not writing it is
what brings the card round again. That is right for a Discord blip. It is wrong for a missing
permission, which no amount of coming round again will grant.

With the bot invited without Manage Threads, every card ever dragged to Done joined a set that was
retried on every poll and never left it: a GitHub read and a Discord call each, once a minute,
growing with the team's throughput, against the same rate limit the board read and every command
draw on. The workflow now reports whether a refusal is the kind that can be waited out, which is a
distinction the error hierarchy already makes and only this caller needed, and the poller writes
the move off and says once what to grant.

### The board read handed the same card back twice

A board is paged by cursor and a cursor is not a snapshot: GitHub documents that a list edited
while it is being paged can hand the same row back on two pages, which is exactly what a board
somebody is dragging cards around on is. The draft half of the poll guarded against it and spent
six lines saying why. The wrapped half, in the same function, did not, although the reason given
is a property of the read rather than of drafts.

Both halves judge a card against state read once for the whole board and never written to, so a
second copy is judged against the state before the first was acted on. Measured: one card listed
twice cost two GitHub reads of the item instead of one, on every poll that saw it, and the pass
reported two moves where one had happened. The dedupe now happens to the read, where its reason
lives, and the draft half no longer needs its own.

### The health check was the one thing an outage silenced

`/health` probes the database behind a five second deadline, added by an earlier round so that a
database that has stopped answering cannot park every health check behind it. The deadline does
not hold. The engine pre-pings on checkout, which is right for work that must not be handed a
connection that died in the pool; when the deadline cancels that pre-ping, SQLAlchemy treats the
connection as failed and terminates it, and terminating an asyncpg connection opens a second
socket to send the cancel and waits on that one with nothing bounding it.

Measured against a frozen database: the first health check after the outage began returned nothing
for eleven minutes, and every later one queued behind it, while the rest of the application
answered in milliseconds. The probe now asks through an engine of its own with no pool and no
pre-ping, so every probe opens its own connection and the deadline is the only thing deciding how
long it waits. The engine everything else uses still pre-pings, because its needs are the
opposite.

### The one failure with nothing to say

`str(TimeoutError())` is the empty string, because asyncio raises it with no arguments, and that
is the one database failure whose reason was interpolated into a message as nothing at all. A
refused connection, a wrong password, a missing database and a DNS failure all fill their own; an
unanswered connection, which is a dropped packet or a security group nobody opened, read in the
log as a colon with nothing after it. At startup the traceback underneath makes up for it. At
runtime nothing does: the health probe's line is the only place an outage is explained, and it
said nothing.

### The token the README understates

The configuration table calls `SHANNON_GITHUB_TOKEN` the "REST token for `/register`, `/pr` and
`/issue`", which are three reads, and the board note asks only for project read access. Every one
of the eight `/set_*` commands and every board-driven move writes a label through that same
client. A token granted exactly the access the README asks for leaves all of them failing, and the
reply blames the read that had just succeeded. The row now says it needs write access and which
commands need it.

### Considered and left alone

Two first-run messages are true in a way that reads oddly and are recorded here rather than
changed.

`/set_channel issues` on a server registered a minute ago says "Threads already open stay in
<#the-channel-you-just-registered-in>". Nothing is open. The clause is a statement about where
open threads stay, vacuously true of none, and it fires whenever any previous mapping existed
rather than because of the fallback: `/set_channel pull requests` on the same fresh server says it
too. Its wording was chosen deliberately over "Moved from" in an earlier round and is pinned by a
test.

`/set_channel project tickets` answers "will now appear in <#X>" on a deployment whose board
number is still zero, where nothing will ever appear. The setting's own comment in `.env.example`
says so, and a test exists to keep it named there, so this is a discoverability problem that was
already found and fixed once. What is left is that the reply itself does not know, and telling it
would mean handing the command a setting it does not otherwise need.

## A link that could never work, recorded as though it had

`/link` is the first command every person on a server runs, and until now it recorded whatever
they typed. The pattern it checked against accepted names GitHub cannot issue, and of course
accepted any correctly shaped name that is simply not an account.

What made it worth fixing is the shape of the failure rather than its likelihood. Somebody who
has not linked is named in plain text in the thread, deliberately and by design. So a login with
a typo in it produces exactly what an unlinked person produces: plain text in the ping, plain text
in the reviewer line of the block, and nothing at all in the log. There is no way for the person,
the server admin or the owner to tell the two apart, and the person simply never hears from the
bot again.

Proven before it was touched, through the real command:

    'mona--lisa'                     -> Linked GitHub user mona--lisa to <@555>.
    'monalisa-'                      -> Linked GitHub user monalisa- to <@555>.
    'definitely-not-a-real-account'  -> Linked GitHub user definitely-not-a-real-account to <@555>.

and then, with `monalisaa` linked and a review requested from the real `monalisa`:

    Review requested from monalisa.
    **Reviewers:** monalisa

The login is now checked against GitHub. `GET /users/{login}` is public, so it answers with no
token set and answers correctly for somebody who can only be seen through a private repository,
and it is one call on a command each person runs once. Only "not there" becomes an answer:
anything else GitHub says is a reason the question could not be put, and refusing sends the person
back in a minute rather than binding a name nothing will ever match.

Its own protocol at the consumer rather than the whole client, so binding a name to an account
cannot reach anything that reads a pull request or writes a label.

The pattern was tightened to GitHub's real rule at the same time, single hyphens and never leading
or trailing, so the shapes GitHub cannot issue are refused without a call that could only say no.

Two things this does not cover, both recorded rather than fixed. `/link_team` has no equivalent: a
team slug is only checkable through an endpoint that is not public and needs organisation scope
the token may not have. And verifying at link time says nothing about a login that changes hands
afterwards, which is a separate defect on the same table.

## A link that could never work, recorded as though it had

`/link` is the first command every person on a server runs, and until now it recorded whatever
they typed. The pattern it checked against accepted names GitHub cannot issue, and of course
accepted any correctly shaped name that is simply not an account.

What made it worth fixing is the shape of the failure rather than its likelihood. Somebody who
has not linked is named in plain text in the thread, deliberately and by design. So a login with
a typo in it produces exactly what an unlinked person produces: plain text in the ping, plain text
in the reviewer line of the block, and nothing at all in the log. There is no way for the person,
the server admin or the owner to tell the two apart, and the person simply never hears from the
bot again.

Proven before it was touched, through the real command:

    'mona--lisa'                     -> Linked GitHub user mona--lisa to <@555>.
    'monalisa-'                      -> Linked GitHub user monalisa- to <@555>.
    'definitely-not-a-real-account'  -> Linked GitHub user definitely-not-a-real-account to <@555>.

and then, with `monalisaa` linked and a review requested from the real `monalisa`:

    Review requested from monalisa.
    **Reviewers:** monalisa

The login is now checked against GitHub. `GET /users/{login}` is public, so it answers with no
token set and answers correctly for somebody who can only be seen through a private repository,
and it is one call on a command each person runs once. Only "not there" becomes an answer:
anything else GitHub says is a reason the question could not be put, and refusing sends the person
back in a minute rather than binding a name nothing will ever match.

Its own protocol at the consumer rather than the whole client, so binding a name to an account
cannot reach anything that reads a pull request or writes a label.

The pattern was tightened to GitHub's real rule at the same time, single hyphens and never leading
or trailing, so the shapes GitHub cannot issue are refused without a call that could only say no.

Two things this does not cover, both recorded rather than fixed. `/link_team` has no equivalent: a
team slug is only checkable through an endpoint that is not public and needs organisation scope
the token may not have. And verifying at link time says nothing about a login that changes hands
afterwards, which is a separate defect on the same table.


## A thirteenth look, at what happens to it over time

Six lenses on ground the twelve before them had not touched: people interfering with the threads
by hand, identities that change while the row keeps the old one, GitHub sending things in an order
nobody planned for, the database under real contention, pairs of facts that must agree, and
everything that can be deleted out from under it. Four reports were refuted. Two verifiers ran out
of quota, so two contention reports are unadjudicated and are not here.

One theme runs through half of what it found, and it is the same mistake in four places: a name is
being used as an identity.

### A login is not an identity, and every mention was built from one

GitHub frees an account name the moment it is renamed or deleted, redirects the old one so nothing
appears to break, and lets anybody register it. Both tables that turn a person into a Discord
mention were keyed on that name alone, and nothing ever revisited a row.

So a contributor renames their account, nobody re-runs `/link` because nothing anywhere says the
link has gone stale, and months later somebody else takes the freed name. From then on every
mention built for that name resolved to the first person's Discord account: the review ping
notified them for a review they were never asked for, the reviewers line of the metadata block
carried their mention, and a stranger's mirrored comments were headed by it. Meanwhile the person
who renamed was no longer resolved at all.

The stable identity was in hand the whole time and thrown away. Every payload carries the account's
numeric id and `mapping.actor` has always parsed it into `Actor.github_user_id`, which nothing
outside its own unit test ever read. Migration 0012 stores it on both tables and the resolution
asks it.

A row whose id disagrees with the person being asked about is left out entirely, so they are named
in plain text, which is what somebody who has never linked gets, and the wrong person is never
mentioned. Those two outcomes are indistinguishable in the thread, so the store says which it was
in the log, names both accounts, and says that person should run `/link` again.

Null is read as no evidence rather than as an answer, on both sides. A link made before this
carries no id and nothing can invent one, because GitHub can say what a login is called now and
not what it was called when somebody bound it; those rows keep matching on the name exactly as
before, and stop being a guess the first time anybody re-runs `/link`. A deleted account arrives
with no id in the payload, and falls back the same way.

`item_assignments` needed its own copy rather than a read through `user_links`, because the two
answer different questions: the assignment row records who GitHub said was asked whether or not
anybody has ever linked them, and the ping resolves from that row long after the payload that made
it has gone. That is also why the ping was the worst of the three: it is the mention that actually
notifies somebody.

Teams are not covered. GitHub numbers teams in a different space and `mapping.team` carries a slug
and nothing else, which its own docstring already says, so the same column cannot hold both. An org
would have to delete a team and recreate one with the same slug for the equivalent to happen.

### A rename read as one person leaving and another arriving

The same root, one table further on. `replace` makes the stored people match the payload and
matched on the login alone, so a reviewer renaming their account lost the row that recorded they
had been asked: it was deleted and a fresh one inserted with `notified_at` empty, and the next
ordinary event on the item announced a review request nobody had re-made. Where the new name was
already linked, that told the same person twice for one request, which is the one thing
`notified_at` exists to stop.

Renames are followed by id now, and the row takes the new name rather than being replaced. A
different account is still a different person, whatever it is called, and still loses its row.

### A login `/link` had never heard of

Recorded under the twelfth look, where it was found, and it belongs to this theme: the same table,
the same assumption, from the other end. Verifying at link time says nothing about a login that
changes hands afterwards, and following the id afterwards says nothing about one that was never
right. Both were needed.

### A draft's thread, deleted, was never rebuilt

An issue or a pull request is told again by its next webhook, and the write path turns Discord's
refusal into a replacement. A draft card on a project board has no webhook. Its only visitor is
the poller, which decides whether to look at a card by comparing timestamps against a row that
still holds a thread id, so it passed over a card whose thread had gone without a single Discord
call and without a line in the log. A card parked in Done that nobody edits again was mirrored
nowhere, permanently, and nothing anywhere said so.

The poller cannot detect it, because it has no signal. Discord has one, on the gateway, and this
was not listening. It now handles a thread being deleted and lets go of the pointer, which puts
all three kinds of item on the same footing: the next thing to come past opens a replacement. It
needs no new intent, since the one that carries it is not privileged and is already on.

Three things that guard it. It fires for every thread in the server, most of which are nothing to
do with this, and a lookup that finds nothing is the whole cost of those. A delete reported for a
thread the item has already replaced must not strand the replacement, which the existing pointer
guard already refuses. And an event handler that raises gets a traceback logged per deleted thread
for something nobody can act on, so it does not.

### A card dragged back where it came from

The guard added two looks ago against a board going blank keeps the column a card has left, and
said it cost nothing because the next real move differs from it. That is untrue of the one move
that returns to the same column: the card reads as never having moved, and that move is dropped
and never revisited, because nothing else advances the column.

The board is read whole, so one blank card and a blank board are distinguishable after all, and
this was judging them one card at a time. A card with no column is now refused only when nothing
else on the board has one either.

### A finished pull request came back with an open thread

`PullRequestPolicy.locked` answers None for every snapshot, deliberately, so no delivery touches a
pull request's lock and the one `/set_done` takes is the only one it ever gets. That left nothing
to shut a replacement: somebody deletes the thread of a finished pull request, the next event of
any kind rebuilds it, and the new one is open to replies above a block reading DONE. Running
`/set_done` again does restore the lock and answers "is already DONE", which gives nobody a reason
to run it.

A thread this opens now comes back in the state the item is in, and only a thread that was opened,
so an ordinary delivery for a finished pull request still costs no Discord call, which is what
answering None was protecting.

### Known and not fixed

A reviewer can be pinged to review what they have already reviewed. The ledger closes a request by
stamping the row and records the review nowhere else, so a review handled while the request's row
does not yet exist leaves nothing behind. Reaching it needs the `pull_request` delivery carrying
the request to commit nothing at all on an attempt, its own transaction failing on a lost
connection, a deadlock, or the delivery deadline landing while another transaction holds the item's
row lock, with the review handled during that backoff. A Discord failure does not do it, because
the assignment row commits before any Discord call.

The cost is exactly that one ping: `notified_at` stops any repeat and a genuine later re-request is
still delivered. Fixing it means remembering the review independently of the item, which is another
table, because the review is dropped before the item exists and nothing else records it. That is
disproportionate to a window that needs a database failure to open, and it sits on top of an
already recorded decision that a note arriving before its item is dropped rather than retried.

## A fourteenth look, at the thirteenth

Six lenses were pointed at this and three of them never ran, because the account hit its limit
partway through. Contention, idempotency under retry, and the handovers between subsystems are
not covered here and are still worth a pass. The three that did run were the recent changes
themselves, the new gateway listener, and failures that make no sound.

Everything they found was in the previous look's own work. Three defects, three fixes from
yesterday, and one of them had made a thing that was merely missing into a thing that was wrong.

### A wire that was never connected

The thirteenth look added a listener so a draft card whose thread somebody deleted lets go of its
pointer. It added the handler on the bot, the method on the container, tests for both, and a
changelog section describing the behaviour. It never joined them: `tell_when_a_thread_goes` had
no caller anywhere outside the tests, so `build_app` produced a bot that dropped every deletion
on the floor. The feature was inert in the only process that matters.

Both halves were covered and the line between them was not, which is the shape of gap unit tests
are worst at. It survived a full suite, a coverage gate at 100% with branches on, and a changelog
entry written as though it worked.

What makes this one worth more than its one-line fix is that `tests/unit/test_build_app.py`
already exists to catch exactly this, and says so in its own docstring: it is there because
`build_app` is the only place the real bot, the real gateway and the real container are put
together, and each of those steps can break without another test noticing. It checked the
routes, the queue, the router and the settings. Every one of those is load-bearing on the first
request and would have been caught anyway. The listener was the only assembly step in the file
with no other way of showing itself, and it was the one nobody thought to add.

It is now driven end to end: the real bot is caught on its way out of the constructor, a real
deletion payload goes into the real handler, and the container's method has to be the thing that
receives it. Only that last step is stood in for, because what it does with the id has its own
tests and needs a database.

### The wrong half of a gateway event

The listener was also on the wrong event, which nothing would have shown until it was wired up.

discord.py dispatches `thread_delete` only while the deleted thread is still in its cache, and
drops one from that cache the moment it archives. This bot opens threads with a seven day
auto-archive, so a thread nobody writes in is out of the cache within a week. The case the
listener exists for is a card parked in Done that nobody edits again, which is to say a thread
that is guaranteed to be archived by the time anybody deletes it. The event covered busy threads
and missed every quiet one, and quiet was the entire point.

The project already knew this. The same fact about the cache is written down twice, in the
changelog and in `ItemThreads._thread`, both about a different problem. It was not carried across
to the new code.

`on_raw_thread_delete` fires whether or not the thread was cached and carries the id, which is
all this needs. The two are one word apart and both look right when a test calls them by hand, so
the absence of the cached one is now pinned by a test of its own.

### A lock invented for a card that never had one

The thirteenth look also made a replacement thread come back in the state its item is in, so a
finished pull request stops being rebuilt as an open thread under a block reading DONE. The
condition it used was that the policy answers None to whether the thread should be locked, which
is true of a pull request and true of a draft card, for opposite reasons.

A pull request answers None because `/set_done` is the only thing that locks one and the row is
the only record of it. A card answers None because a board column is not a closed state and a
card comes back out of Done, which `TicketPolicy.locked` says in as many words. So the fix read
one policy's silence as the other's meaning.

The common way in is not a deleted thread. It is turning the feature on: somebody maps a channel
for tickets against a board that has been in use for months, the first poll mirrors everything at
once, and every card already sitting in Done gets a thread that is shut before anybody has seen
it. Drag one back to In Progress and it stays shut, because nothing in this bot ever unlocks a
ticket thread. The unlock is reached only by a policy answering False and this one never does,
the branch that shuts a new thread runs only for a thread being opened, and the commands that
lock and unlock refuse a ticket thread outright. That is live work in a thread nobody in Discord
can reply to, and no way back short of a moderator doing it by hand.

The policies now say which of the two they mean, as a flag with the reason next to it, and the
sync asks rather than inferring it from a None that two policies return for different reasons.

### Two people swapping names

Not from the hunt. Found by reading back the rename fix from the day before and not believing it,
then proving it against a database.

Following a rename meant giving the stored row the new name where it sat. Two people on one item
can swap names in a single payload, because GitHub frees a name the moment it is left: one
renames, the other takes what they left, and both changes arrive together on the next event. The
row taking the name then collided with the row still holding it, and the unique constraint
refused it. That raises out of the delivery rather than being handled anywhere, so the item stops
mirroring at all until sixteen attempts have run out over two hours.

A rename now drops the old row and writes a new one carrying the stamps forward, so every old
name is gone before any new one is written. That cannot collide whatever order the rows are in,
which is a smaller thing to be sure of than an ordering argument would have been. The row's own
age is not carried across, because nothing reads it.

### What three for three says

Every fix from the thirteenth look that touched more than one file was broken, and none of it was
found by thinking harder about the code. The wire was found by an agent reading the shipped
process rather than the diff, the archived thread by one reading the library rather than this
project, the ticket lock by one asking what else answers None, and the rename collision by a
probe written because the code smelled wrong.

The failures share a shape. Each fix was correct about the case it was written for and was
applied through a condition wider than that case: a policy's None, a cached event, a method
nobody called. The tests written alongside each one exercised the case it was written for, so
they all passed.

## A fifteenth look, at the fourteenth

Three of these lenses had been scheduled twice and killed twice by an account limit, so contention,
idempotency under retry, and the handovers between subsystems had never been checked at all. The
fourth was pointed at the four fixes made hours earlier, on the reasoning that a correction from
somebody working fast is worth no more than what it corrected.

Seven stood up. Five of them are in one file, and four of those are the rename fix from the day
before, which turns out to have been worse than the crash it replaced.

### A fix that traded a loud failure for two silent ones

Following a rename by dropping the row and writing a replacement was chosen because it cannot
break the unique constraint whatever order the rows are in, and that much is true. It was the
wrong trade twice over.

**It made a wrong identity permanent and quiet.** The rows to delete were the ones the payload no
longer names, plus the old names of rows matched by id. A row whose login the payload still names
was kept, even where that login now belongs to somebody else. The replacement then collided with
it and the insert settled its conflict by doing nothing, which is what that clause is for and is
the wrong answer here.

The way in is one step past the case the fix was written for: two reviewers on a pull request, one
of them leaves or renames, and the other takes the login they freed. Both facts arrive on the next
event, because GitHub frees a name the moment it is left. What survived was one row carrying the
departed account's id under the current reviewer's name, and a log line saying the rename had been
followed, which is the opposite of what happened. Nothing repairs it, because no later payload
rewrites the account on a login that already exists. Re-request the review and the ping goes to the
person who left, while the person GitHub actually asked is never told. Before the fix, the same
payload raised out of the delivery: loud, retried, eventually dropped, and it never pinged the
wrong person.

**It made a rename a read of the whole row followed by a write of it.** The old code changed one
column, so anything another transaction committed in the meantime survived. Carrying the stamps
forward in Python reverted them. Nothing serialises those two, deliberately: the notifier stamps
its rows and commits in its own transaction, after the sync transaction has closed, holding no
item lock.

The window is not an instant either. Under READ COMMITTED the rename reads the row before the
claim commits, its delete then waits on the row the claim is holding, and it resumes with the
value it read. So the window is the notifier's whole claim, and the delete arrives at exactly the
wrong moment by construction rather than by luck. Lose `notified_at` and the reviewer is told
twice for one request, which is the one thing that column exists to stop. Lose `fulfilled_at` and
somebody is asked to review what they have just approved, which the changelog files under known
and not fixed as needing a database failure to reach. One rename delivery overlapping one ping
reaches it with none.

Both are gone. Renames go back to one column at a time, and the order problem they were avoiding
is solved by ordering rather than by rewriting: a rename goes only when nothing holds the name it
wants, deletions run first, and each rename frees its old name for the next. Two accounts trading
names outright have no first move, so one of them is parked on a name GitHub cannot issue and
renamed off it again before the call returns.

Matching was rebuilt underneath it, because that was the actual defect. The account id is asked
first for everybody who has one, before a single name is looked at; a name match is what happens
when the id cannot answer, and it cannot take a row the id has already spoken for. A row carrying
a different account under the name being asked about is somebody else's and is dropped. And a row
that predates the id column learns it from the payload naming it, which is the only thing that
can teach it, so it stops being a guess from the next event onwards.

### A ping handed back under a name that had moved

The same root, one method along. The hand-back that returns a claimed ping when the message did
not go out matched on the login, and the login is not stable across the gap it covers. That gap is
the whole Discord post: sixty seconds of delivery deadline, and discord.py sleeps through a rate
limit rather than failing, so a second delivery carrying a rename has room to commit in the middle
of it. The hand-back then matched no row, and matching no row here leaves the row saying somebody
was told while nobody was, for good, with nothing to notice it. Where two people on one item had
traded names it was worse than nothing: it cleared the stamp of whoever now held the released
name, so one was told twice and the other never.

The claim already reads the account beside each name and was throwing it away one line later. It
is carried through now, and the hand-back matches on it, falling back to the name only for
somebody the claim had no id for.

### Known and not fixed

Two findings about the lock on a rebuilt thread, both real, neither fixed, because the fix is a
design change rather than a patch and the attempt at a shortcut broke something already decided.

A thread this bot opens for a finished pull request is shut on the attempt that opens it and
never asked about again. Three ordinary things can fail after the thread is claimed onto the row
and before the lock lands: the lock itself refused, the reviewer ping refused, a thread that opens
but cannot be written to. Any of them and the retry finds the thread already there, asks for
nothing, and records the delivery handled. The replacement is left open to replies above a block
reading DONE, which is the state that fix exists to prevent. Separately, a superseded delivery that
rebuilt a thread arms the staleness guard against its own retry, so whatever it still owed is
dropped and the delivery reports itself handled.

The obvious repair is to stop gating it on the thread being new and ask on every delivery. That
was tried and is wrong: the suite already pins that a lock Discord will never grant must not be
asked for once a minute for ever, which an earlier look decided and wrote down. Asking again needs
to be able to tell a lock that was never taken from one that is permanently refused, and neither
is recorded anywhere. Doing it properly means the row remembering the state of its thread's lock,
which is a column, a migration, and a change to what `/set_done` and the board poller write. That
is worth doing deliberately rather than at the end of a long night, on the evidence of what the
last four hurried fixes cost.

## A sixteenth look, at a retry that disarms itself

Five lenses went out and one came back. The account ran out of quota partway through and took the
other four with it, along with both verifiers for the one that finished, so what follows was
checked by hand rather than by an adversary. Tests that prove nothing, clocks, the comment mirror
and upgrading a database that already has rows in it are all still unexamined.

The lens that did run asked what every side effect does when it happens twice. It found two, both
in the board poller, and they are the same mistake wearing different clothes: the retry is armed
by one piece of state, and the failure it is meant to cover changes another piece that makes the
retry never fire.

### A card's first move, dropped and written off

Moving a card is three steps. The label goes to GitHub, the status goes to the row, and the thread
is rewritten last. The status has to be written before the render because the render reads it back
off the row.

When the render fails the poller deliberately does not record the column, and that is the whole of
the retry: the card comes round again next poll because the column it is in is not the column
recorded against it. That works for a card that has been seen before.

It cannot work for a card's first move. The failed attempt has already put the new status on the
row, and a null column means never seen, so the next poll meets a card whose status agrees with
what the board wants and whose column has never been written down. Both of the guards that exist
to protect a first look read exactly that pair, and either one writes the column off and returns.
Nothing calls the move again. GitHub carries the new label, the row carries the new status, and
the block at the top of the thread carries the old one for good, because nothing else rederives a
status from a board.

No rearrangement of those guards can tell the two apart, because there is nothing to tell apart:
a card being seen for the first time and a card whose move half happened look identical in the
row. So the row stops looking like that. A render that fails now puts the status back where it
was, and only where the row still says what it wrote, since another command or another poll may
have moved it since and theirs is the newer answer. The label on GitHub is left where it was put:
setting it is idempotent, the next attempt sets it again, and somebody reading GitHub in between
sees where the card was dragged rather than a value that flickers back on its own.

### A card whose thread is gone, asked about for ever

The other one needs the thread deleted while the bot is not connected, so the gateway listener
never hears it and the row keeps pointing at a thread that is not there. Everything else recovers
from that, because the write path turns Discord saying a thread is gone into a replacement.

Except the one branch that does not write. A card dragged between two columns standing for the
same status, which is what renaming a Status field does, or having both Doing and In Progress,
reaches the branch with nothing to apply. That branch skips the render, which is the only thing
that would have rebuilt the thread, and goes straight to the lock, which is the one step that
needs the thread to already exist. So the failure is noticed in the one place that cannot repair
it.

It is then read as a bad moment worth another go. The column is what ends a retry and is
withheld, so it never ends: a GitHub read, a thread fetch and two warning lines for that card,
once a minute, for as long as the board exists, with nothing anywhere able to clear it. That is
the same unbounded retry the permanent-refusal branch a few lines below was written to prevent,
reached through a refusal classified as temporary that is in fact permanent.

A thread that is gone is now a different answer from a lock that was refused, and it is answered
by rebuilding the thread and locking that one instead.

### Not checked

The four lenses that never ran are worth running: tests that would pass with the code broken,
everything decided by comparing two timestamps, the comment mirror end to end, and an upgrade of a
database that already has months of rows in it.

The mutation pass over the rewritten assignment store was started and killed partway through, so
the newest code in that file has had no mutation coverage. Its logic is pinned by tests written
against reproduced failures, which is stronger evidence than a mutation score, but the two answer
different questions.

What the lens that did run checked and found sound, so it is not asked again: the note mirror
under a fault injected at each of its four Discord calls, the review ledger's replay guards,
`reopen_request` and `reopen_if_newer`, the reviewer ping's claim and hand-back, `get_or_create`
against two syncs of a new item, the thread pointer's conditional swap, the delivery lease and its
attempt counting, `/register`, `/set_channel` and `/link`, and the draft half of the poller.

## A seventeenth look, at the last place a name was still an identity

Found by reading rather than by a lens, on the reasoning that the fifteenth look moved two methods
off matching people by name and nobody had checked whether it had found all of them. It had not.

### A review submitted under a new name closed nothing

`mark_fulfilled` is what records that the review a row asked for has been given, and it found the
row by login. The two sides of that comparison are further apart in time than they look. The row
carries the name the reviewer had when GitHub asked them. The review carries the name they have
now. Nothing between the two updates the row, because a rename reaches this bot on the next
`pull_request` event and submitting a review does not send one, so the two disagree until somebody
touches the pull request again.

The reviewer renames, then reviews. No row matches, the stamp is not written, and the request
stays open with the ping still owed. The next ordinary event on the item then asks them to review
what they have already reviewed, which is the one thing that stamp exists to stop. Proved through
the real ledger and the real notifier:

    it asked them to review what they had already reviewed
    ['Review requested from monalisa.'] != []

It is matched by account now, where the row knows one, falling back to the name for a row written
before that column existed and for a deleted account, which arrives with no id at all.

The two neighbouring methods that also take logins, `reopen_request` and `reopen_if_newer`, are
fine and were left alone. They run in the same transaction as `replace` and after it, so the rows
have already been given the payload's names by the time either of them compares one. Only
`mark_fulfilled` is reached down a path with no `replace` in front of it, which is what exposed it.

### A move interrupted by the process stopping

The sixteenth look made a failed render put the status back, so the board poller's retry is not
disarmed by the row its own failure advanced. It caught the wrong set of failures.

Being asked to stop is not an error and does not arrive as one. The poller is cancelled where it
stands on shutdown, and a card part way through a move at that moment is the one case that cannot
recover by itself: the row keeps a status nothing in Discord shows, and the first poll after the
restart reads exactly that as a card it has never looked at and writes it off. Catching only
`Exception` let every one of those through.

It now catches the stop as well and shields the putting back, so the cancellation cannot interrupt
that too. This is the same bargain the reviewer ping already makes with its hand-back, for the same
reason, and the comment there says so.

### Two deliveries GitHub stamped with the same second

Found by the one lens of the seventeenth hunt that survived its quota, and confirmed against a
live database through the real sync, notifier, policy and parser.

A pull request opened with a reviewer already in the box is two events milliseconds apart, and
`pull_request.updated_at` has one-second resolution, so both carry the same value. The staleness
guard reads equal as current deliberately, because several real changes share a second and all of
them happened. Neither delivery is turned away, so whichever runs last is believed in full,
including its list of who is on the item.

The worker runs them newest first often enough to matter. One transient Discord error on the first
does it: the retry goes behind the delivery after it, because the lease skips a row whose next
attempt is in the future. Two POSTs handled out of order do it too. The plain sequence with
nothing failing is fine, which is why this had never shown up.

Then the payload from before the request deletes the row the request made. The reviewers line
reverting to None is a mistake the next delivery puts right. `notified_at` going with the row is
not: the next ordinary event on the item, a label or an edit or the merge, puts her back with
nothing saying she has already been told, and asks her again for a review nobody asked for twice.
On the merge it asks her to review a pull request that has already merged.

The root cause was already recorded two looks earlier and deferred, on the grounds that the real
repair is an ordering the timestamps do not carry and that the damage is metadata the next
delivery corrects. The first half of that is still true. The second half was wrong, and this is
the half that cannot be taken back.

So a row that says it was asked for at or after the payload being applied is not a row that
payload gets to remove, and only where somebody has already been pinged from it. A row nobody has
been told about can be deleted and re-added freely: the same next delivery puts it back and pings
once, which is the right number. What this costs is a reviewer genuinely removed in the same
second they were asked for, who stays on the item until the next event says otherwise. That is a
metadata mistake set against a duplicate notification, and which of those to prefer is already
written down here.

Six tests had to be given real timestamps to keep passing, and all six were wrong in the same way:
they had somebody added and removed by two events sharing the fixture's single default stamp,
which is a shape GitHub does not send, since changing the reviewer set is what moves that
timestamp. The new guard reads that shape as the defect it is.

The other nine timestamp comparisons in the project were swept in the same pass and none could be
made to bite: the lease and prune boundaries, `now()` as transaction start time, naive datetimes
getting in anywhere, the two-clock comparisons, and the review ledger's own boundaries. That is
recorded so the ground is not walked again.

## The thread lock, remembered on the row

The two defects the sixteenth look wrote down and did not fix. Both are about the same thing: the
lock on a thread this bot opened was decided from something that lived for one delivery attempt.

### A lock asked for once and never again

`opened_shut` was gated on the thread having been created by this attempt. Three ordinary things
can fail after the thread is claimed onto the row and before the lock lands: the lock itself
refused, the reviewer ping refused, a thread that opens but cannot be written to. Any of them and
the retry found a thread already there, asked for nothing, and recorded the delivery handled. A
finished pull request kept a thread anybody could post in above a block reading DONE, and nothing
revisited it, because nothing else locks a pull request.

Asking Discord on every delivery instead was tried first and is wrong: a lock a permission will
never grant would be asked for again on every event, which is the unbounded retry an earlier look
wrote a guard against on the board poller. The suite already pinned that, and said so.

So the row remembers. `discord_thread_locked` is what this bot last made the lock on the thread it
currently points at, cleared whenever the pointer moves, because a replacement starts open however
the one it replaced ended. Null is read as "not shut", so an existing row for a finished item is
locked once on its next delivery and then left alone.

A permission that will never be granted is stepped over rather than raised, but only where the row
is what asked. A payload that asked still fails, which is what it did before: that delivery is
answering a state change somebody made, and dropping it silently would leave a closed issue looking
open with nothing recorded anywhere.

### A stale delivery that dropped the lock it owed

The rebuild path runs only for an item with no thread, and attaching the thread is committed before
the Discord work that follows. So the attempt that rebuilds a deleted thread also arms the
staleness guard against its own retry: one 503 on the lock after that and every retry was turned
away as superseded, reported as handled, and the lock dropped. A closed issue sends no further
event, so nothing else was ever coming for it.

A delivery turned away now settles the lock and nothing else.

The first attempt at this let the delivery through the guard instead, which was much too much and
is worth recording as the mistake it was. Everything past that guard reaches the write, and the
write rewrites the live thread's block from a payload that is out of date: the reviewers, the
assignees, the tags and every mention revert, and for a finished item nothing comes along to put
them back. Being late about a lock is worth fixing. Being late about everything else is what the
guard is for.

### Who owns the lock

`/set_status` and the commands beside it own the lock on a pull request. They decide the status it
follows from, they report a refusal to the person who ran them rather than failing everything
before it, and they lock the thread the render actually wrote to. The sync taking a second one on
that path would take the refusal away from them and fail a command for something it was built to
survive, which is a decision already recorded here.

So the sync is told to leave it, by the callers that take it, and those callers write down what
they made it. Only those: `/set_priority` goes through the same render and touches no lock, so
telling the sync to leave it there would mean nobody shut a thread it had just rebuilt.

### What the review caught

This change went to three reviewers before it was handed over, and they were right to be there.
Two defects in it were found that the tests, the coverage gate and the author had all missed.

`claim_thread` cleared the new column on every ordinary delivery, not only when the pointer moved.
The write path swaps a thread for itself after every update, to put the metadata message id back
when Discord has moved it, and that swap matched the same condition. So the column was wiped
constantly: the sync asked Discord to shut a thread it had already shut on every other delivery,
and the guard above stood open for every finished item. The whole change rested on a column that
never held its value.

And `/set_priority` was left rebuilding a finished pull request's thread and leaving it open,
because the instruction to leave the lock alone was put in the shared render rather than on the two
callers that take it.

Both are the same kind of mistake and it is worth naming: a condition written from what a function
is called for rather than from everywhere it is called.

## Upgrading a database that already has rows in it

Never checked before, and different from checking the migrations, which an earlier look did. Every
test builds the schema fresh with `Base.metadata.create_all`, so every row a test sees was written
by the code that owns it, with every column filled in. A server upgrading has the opposite: rows
written before half these columns existed, all of them null, and nothing had ever run against one.

So one was built. A database at revision 0001, filled with what a server that has been up for
months looks like: a repository, two channel mappings, a finished pull request, a live one, a
closed issue, four people on them under the names they had then, two links, and a processed
delivery. Then `alembic upgrade head`, twelve revisions, and a look at what the rows became.

The schema half is sound. All twelve apply with data present, nothing is lost, and downgrade and
upgrade round-trip. Only one column added to an existing table is NOT NULL and it carries a server
default. No index or constraint added later fails against real rows. No upgrade both adds and
drops, so no step quietly moves data between columns without saying so.

The behaviour half is where the questions were, and three of them answered well.

A mention still resolves when neither side knows the account, which is every row after an upgrade:
the link has no `github_user_id` because it predates the column and neither does the assignment,
so both fall back to the name and the ping goes out as `<@555>` exactly as before. It also resolves
in the state that actually persists for weeks afterwards, where the assignment row has learned its
account from a payload and the link has not, because nobody re-runs `/link` for fun. Null is read
as no evidence on each side independently, which is what makes both work.

`discord_thread_locked` heals itself on the first delivery and costs nothing to do it. The finished
pull request's row went from null to true without a single Discord call: the metadata write wakes
the thread, the lock call finds it already shut and returns without editing, and the row is written
down. That is the whole intent of the column, run against the one database state that cannot be
tested any other way.

And a row carrying a value its enum no longer has takes the whole table with it rather than itself.
The decision to store enums as VARCHAR with no CHECK is deliberate and recorded where it is made;
what was not recorded is that SQLAlchemy raises on the way out for the entire query, so one such
row makes every read of that table fail. Nothing in the application can write one, and adding an
enum value is safe in both directions, but taking one away needs the rows carrying it moved first.
That is now written where the decision is.

### What the first poll after an upgrade does to a board

The one thing worth knowing before deploying this.

A card's stored column is null until a poll records it, and null means never seen. The poller has
two guards that refuse to act on the first look at a card, so the board cannot overwrite a status
somebody set in Discord: from a null column the two are indistinguishable, and only one of them was
deliberate.

After an upgrade every card is a first look, including every card the board has been driving for
months. So the first poll walks the board, writes down where each card is, and acts on none of it.
Where the board and the item already agree, which is most of them, nothing is lost. Where they
disagree, the board's answer is discarded, once, and no later poll revisits it because the column
now matches. Proved end to end: a card in Done wrapping a pull request the row calls IN_REVIEW came
out of the first poll still IN_REVIEW, with `leaving ... at IN_REVIEW: the board says 'Done' but
this is the first look at its card` in the log and the column recorded.

It is not being changed, because the alternative is worse: letting the board win on first sight
would overwrite exactly the deliberate decisions the guard exists to protect, across a whole board
at once, and the migration cannot know what each card's column was without asking GitHub. It is
one-time, bounded, said once per card in the log, and undone by dragging the card. Worth reading
the log after the first poll following an upgrade, and worth knowing that a board and a set of
statuses that disagree at that moment stay disagreeing.

## The comment mirror, and a test that could not fail

Two of the three areas nobody had ever looked at. The third, upgrading a database with rows in it,
is above.

### A comment lost, and the delivery reported as done

The note mirror claims a comment before posting it, because the queue is at-least-once and
recording afterwards put the same comment in a thread twice. Its own comment says what that rests
on: the claim has to go back when the post fails, or the retry reads it as already posted and the
note is lost for good.

The hand-back is a second transaction on its own connection, and it swallowed every failure. So a
Discord post refused in the ordinary way, with a connection that cannot be checked out at the same
moment, leaves the claim standing on a comment that was never posted. Every retry then takes the
already-claimed branch, answers PROCESSED, and the queue clears the error with it. Nothing revisits
it: `mirrored_notes` rows go only when this method removes one or when the item itself goes, and
nothing re-reads comments from GitHub. Reproduced end to end against a real database with one
refused post and one refused connection: no message in the thread, the claim standing after every
retry, the delivery PROCESSED with no error recorded.

The docstring justified swallowing it with "the note stays unposted either way", which is the part
that was wrong. It does not stay unposted; it becomes permanently recorded as posted.

It needs two failures at once, so it is rare enough to live with and was far too quiet to leave
unsaid. It now says so: an error naming the note, the item, and the row to remove to have it
posted again. Closing it properly means a retry being able to tell its own claim from another
delivery's, which is the delivery id on the row, a migration, and that id threaded through a
handler that is not given one today. That is written down rather than done.

### A test that could not fail

The lens looking for tests that pass whether or not the code is right found one written an hour
earlier, in this same round of work.

`test_a_thread_already_shut_costs_no_call` asserts that a stale delivery for an item whose lock is
already recorded asks Discord for nothing. It asserted on the fake's `locks`, which records where a
lock ENDED UP and only when it moved. The thread in that test is already shut, so setting it again
changes nothing and records nothing, and the assertion passes whether the call was made or not. A
test whose whole subject is "this costs no Discord call" could not see a Discord call.

The fake now keeps the two questions apart: `locks` for where a lock ended up, `lock_calls` for
every time Discord was asked, whether or not the answer changed anything and whether or not it was
refused. The test asks the second one, and now fails when the guard it is watching is removed,
which is what it never did.

Worth keeping the shape of this one. The test was green, the suite was green, branch coverage was
at 100%, and the line it was written to protect was covered by it. None of that says a test can
fail. The only thing that does is making the code wrong on purpose and watching, which is what
found it.

### What was checked and found sound

The comment mirror was read whole a second time by hand alongside the lens. An edited or deleted
comment is deliberately not mirrored, and it is written down where the handled actions are listed:
the thread records what was said when it was said. A comment and a review that happen to share a
number cannot collide, because the kind is in the note key. The claim is taken before the post and
given back on every failure path including cancellation, which is shielded. A comment on a pull
request is recognised by the key GitHub marks it with rather than by its number, so it cannot be
looked up as an issue. A note whose thread has gone lets the pointer go and asks for a rebuild on
the way out, where the ask repeats, rather than from the one branch that cannot be reached twice.

### Every "no lock call" assertion was written against the wrong log

The lens's second point, which the fix above answered only for the one test it named. The fake
records where a lock ENDED UP, and only when it moved, and every assertion in the project meaning
"this cost no Discord call" was written against that. A call that changes nothing records nothing,
so none of them could see one.

Two of those assertions were actually wrong. The rest describe scenarios that make no lock call at
all, so they say what they mean by accident and are left alone.

`test_closing_twice_locks_once` claimed the second close costs no call. It costs one: an issue's
lock is decided from its payload, so both closes ask, and the gateway compares before it edits, so
only the first moves anything. That is the cost worth having, because the payload is the newest
word on whether the thread belongs shut and skipping the ask on a row that says it already is
would not notice somebody unlocking it by hand. The test now counts both, and its docstring says
which question each log answers.

And nothing at all pinned `claim_thread`'s guard, which is the single line the whole column rests
on: the write path swaps a thread for itself after every update, and clearing the lock on that
swap wiped the column on every ordinary delivery. Three reviewers caught it by eye before handover
and the suite stayed green through it, including green through reverting it afterwards.

Writing the test that catches it took three goes, and each failure is worth keeping.

The first used a closed issue, where the payload asks for the lock on every delivery and writes
the column back down each time, so the mistake cannot be seen in the row at all. The second used a
pull request but looked one delivery too early: the row is read before the write that wipes it, so
the first delivery after the wipe still has the old answer in hand and asks for nothing. The third
runs two more deliveries, which is where a wiped column shows up as a Discord call nobody needed,
and then on every other one after that.

All three were green against correct code. Only the third is green against correct code and red
against the mutation, which is the only property that makes a test worth having, and the only one
that running it against the code as written cannot tell you.

## A nineteenth look: teams, two replicas, the endpoint, and hostile strings

Four lenses on ground no hunt had named. Two found something, two came back with the code already
defended and the reasoning already written down, which is worth recording as much as the findings.

### A team asked again on a delivery that arrived out of order

A team's re-request is the only fact in this system carried by exactly one delivery. GitHub puts
the team it has just asked at the top level of a single `review_requested` payload; every later
payload carries the same unchanged list, so `replace` leaves the row alone and nothing in it says
the ask happened twice.

A person has a second route. Their row is stamped when they review, and any later payload measured
against that stamp reopens it. A team's row is never stamped, deliberately: stamping it made the
row look answered and reopened it once per review round for an ask nobody had made, which an
earlier look found and removed. So for a team the single delivery is the whole of it.

Nothing orders webhook deliveries, and the worker leases by row id and skips a row whose next
attempt is in the future, so an event overtaking another is ordinary rather than exotic. When the
one carrying the ask is the one overtaken, the staleness guard turns it away before anything reads
it, and the role is never told for the life of the pull request. Every later event finds the row
exactly as it was. The person re-requested in the same breath is told, which is what this looks
like from Discord: one of the two parties asked, silently, with no way back.

A delivery turned away now hands back the ping the payload asked for, and nothing else. That one
write is safe from an out-of-date delivery for the same reason it is safe from a replayed one: it
is not decided from the payload's view of the world. It compares the moment the payload was made
against the moment the row already holds, both on GitHub's clock, and does nothing unless the
first is later. Sending the ping is left to whoever claims it next, because a superseded delivery
posting to Discord is a different thing from one correcting a row, and the ping is owed either way.

### Two replicas, and a move undone by the one that failed

Nothing in the deployment stops a second replica, and the compose file anticipates them. Every
replica with a project number set runs the poller, on the same interval, against the same board,
with no leader election, so the two ask for the same status for the same card.

One replica labels the pull request DONE on GitHub, writes the status, and is refused by Discord on
the render. The other, polling inside that gap, finds the label and the row already saying DONE,
takes the branch with nothing to write, locks the thread and records the column, which is the first
one's entire retry marker. Then the first one's compensation lands, and its guard cannot tell the
other's identical value from its own write, so it puts the row back. What is left is a pull request
that is DONE on GitHub, a thread nobody can reply in, a row reading READY_FOR_MERGE, and a card no
poll looks at again.

It is not fixed, and the attempt is worth recording because it looked right. Stamping the row on
write and refusing to compensate unless the stamp is untouched fails, because the render's own sync
writes the row before the Discord call it dies on, so the stamp has moved in the ordinary
single-process case too. There is nothing on the row that separates "somebody else acted on my
intermediate state" from "the step I am compensating for wrote it".

That is the shape of the problem rather than an accident of this guard: a compensating write is
unsound wherever another actor can observe and act on the state it is compensating for. The
recorded fix is the one already on the books, a per-item lock held across the Discord phase, which
is a design change rather than a patch. Until then the poller belongs in one replica, which is now
said where the setting that enables it is defined.

### Checked and already defended

Both of the other lenses came back refuted, and what they were refuted by is worth having written
down in one place.

A string somebody else chose cannot make this bot notify a server. `AllowedMentions` is built with
`everyone=False`, and every scrap of GitHub-authored text goes through `defuse_mentions` on the way
in, which puts a zero-width space inside the brackets of a role mention as well as a user one. A
label reaching the content with `@everyone` intact is a difference in which neutraliser it gets and
has no consequence, because the gate is what stops the ping and it is off.

The endpoint reads at most 25 MB, counted as it arrives rather than trusted from `Content-Length`,
because the signature covers the whole body and nothing obliges a client to declare its length.

Teams are otherwise sound: they resolve against their own table, so a slug cannot collide with a
login, and the sync keeps slugs out of the map that people are looked up in with a comment at both
ends saying that removing the exclusion changes nothing today, which is exactly why it needs
saying. A linked role that has since been deleted renders as a mention that reaches nobody.

## A twentieth look: the Discord side going away

A deleted thread was covered a while ago. Everything larger than a thread was not: the channel it
lives in, the server itself, the permissions that let the bot act, and the connection it acts
over. Four lenses, four findings, all of them real.

### Deleting a channel starved everything else of a connection

Discord deletes every thread in a channel when the channel goes, and discord.py dispatches one
thread deletion for each of them, scheduling every listener as its own task. So the listener added
two looks ago ran once per thread, all at once, each opening a transaction of its own against a
pool of fifteen that the delivery worker, the board poller and every slash command draw on.

Measured against a live database, a channel holding nine hundred threads: an ordinary query waited
sixteen seconds for a connection, and the wait grows with the channel until it reaches the pool's
own timeout and deliveries begin failing outright. Bounded to two at a time, the same channel
leaves that query waiting one second, and the clearing takes twice as long, which costs nothing:
the item recovers on its own even if the clearing never happens, because the write path turns
Discord saying a thread is gone into a replacement. This exists for the one kind of item that has
no other way of finding out, and taking an hour over a channel nobody is using is no loss to it.

This was a regression from adding the listener. Before it, deleting a channel did nothing at all.

### A move Discord will never accept, tried again every minute

`PermanentError` appeared nowhere in the board poller. A channel deleted, the bot removed from the
server, a permission taken away: each of those makes the render fail with an answer no waiting
changes, and each was caught as a bad moment. The column is what ends a retry and it was
deliberately withheld, so the card came round on every poll, costing a GitHub read and a Discord
call each time, and every card the team moved after it joined the set and never left.

That is the same unbounded retry the refused-lock branch thirty lines below was written to
prevent, reached through the render rather than through the lock. It is written off as seen now
and said once.

Worth recording how nearly this went unproven. The first test written for it moved a card straight
to Done, which a pull request cannot do from IN_REVIEW, so the workflow refused the status before
Discord was ever asked, and that refusal logs at INFO, which the test runner hides. The test passed
while demonstrating nothing at all. What found it was instrumenting every exit of the function and
seeing that none of them was taken.

### The unlock that took the whole delivery with it

Unlocking is the first Discord call a delivery makes, and it suppressed only the thread being gone.
A permission is permanent, so a refusal there was raised, and the worker drops a permanent failure
on its first attempt rather than over two hours. Everything after it was lost: the block was never
rewritten and the row was left ahead of the thread.

So a server that has never granted Manage Threads had every reopened issue stop mirroring
altogether, rather than mirror into a thread that stays shut. Locking makes the same bargain and
can afford it, being last. This one is stepped over and said out loud.

### A health check that could only ever say yes

`/health` asked `is_ready`, which reports whether the client's cache has ever been filled.
discord.py sets it once, when READY arrives, and clears it only in `close`. So it answers the case
of a connection never made, which is what it was written for, and cannot answer the case of a
connection made and then lost, which is the more likely one: discord.py reconnects for ever by
design, so a client whose reconnection keeps failing sat there reporting itself well and delivering
nothing, with an orchestrator reading it and doing nothing about it.

The client keeps the answer itself now, from the connect and disconnect events it already receives,
and a resumed session counts as well as a fresh one: a reconnection that resumes sends no READY, so
watching only for READY would leave a gateway that is up reading as down until something forced a
new session.

### Known and not fixed

**A channel deleted takes the archived threads inside it without saying so.** discord.py builds
those thread deletions from its own cache, and it drops a thread from that cache the moment the
thread archives. So a channel deletion reports the live threads and says nothing about the quiet
ones, which is the exact case the listener exists for: a draft card parked in a column nobody
touches, its thread archived by age. The poller decides from a stored timestamp and a stored
pointer without asking Discord, so that card is mirrored nowhere, permanently, with no log line.
Pull requests and issues are unaffected, since their next webhook rebuilds either way.

The obvious repair does not work and it is worth writing down why. Clearing the pointers of every
item whose channel mapping names the deleted channel is wrong, because a mapping that has been
changed since no longer describes where the older threads are: `/set_channel` moves where new
threads go and leaves the existing ones where they were, so deleting the new channel would clear
pointers for items whose threads are alive in the old one, and open a second thread beside each.
Doing it correctly means the row remembering which channel its thread is in, which is a column and
a migration.

**Being out of a server for five minutes drops every delivery that lands in it.** An admin kicks
the bot and re-invites it. While it is out, discord.py empties the guild cache, so every call falls
through to a fetch and Discord answers with a refusal that this project files as a missing
permission, which is permanent, which the worker drops on the first attempt. The sixteen attempts
over two hours that exist for exactly this kind of temporary unreachability are never used.

The row has already been committed by then, so it is current and the thread is not. Most items
recover, because the next event for them rewrites the block. What does not recover is an item that
gets no further event after the window, which is a just-closed issue or a just-merged pull request:
the thread says open, unlocked, for good.

Filing a 403 as permanent is deliberate and recorded. What is missing is a way to tell "this bot
is not in that server at the moment" from "this bot is not allowed to do that", and the gateway
cannot: it is handed a thread id, and the guild that would answer the question is exactly the one
that has gone from the cache. Telling them apart means the caller passing down what it knows,
which every caller does have.

## Who may move an item

Asked for, after the twenty-first look found that the two answers this project gives to that
question disagreed with each other.

`_permissions.py` said status was a reviewer's or a project manager's, and said why developers
were excluded: the author of a change moving it to ready for merge is the review step going
missing. The board said nothing at all. Dragging a card called the same `set_status` the command
calls, through a poller that has no gate and cannot have the one the command has, because nothing
GitHub sends with a board says who moved a card. So anybody with access to the board could do what
a developer was refused in Discord, and the refusal was the only place the policy was written down.

Both halves are closed now.

In Discord, moving an item is the project manager's alone. Reviewers are no longer on that list:
deciding that a change is good and recording that the project has accepted it are different jobs,
and only the second is what this bot writes down. `CommandRole.REVIEWER` and its setting are kept
rather than removed. The tier is what the denial message offers, and it is where a later command
that is genuinely a reviewer's would go; the settings table says plainly that it grants nothing
today, which is better than a role that quietly does.

From the board, an item's status does not move unless somebody has said it may.
`SHANNON_BOARD_MAY_SET_STATUS` is off, and off the board still does everything else: it mirrors
its cards, opens their threads, follows their titles and records which column each one is in. It
just stops deciding. Turning it on is a deliberate statement that access to the board is meant to
carry the same weight as the Project Manager role, which for a small team it often is.

A card whose move is declined is written down as seen, the same as a move refused for any other
final reason. Otherwise it would come round on every poll for as long as the setting was off,
which is for ever, costing a GitHub read each time. The reason is said once per move rather than
once per poll, and it names the setting.

A draft card is untouched by any of this. Its status is its column, it exists nowhere but the
board, and there is no Discord command that can move one, so there is no second answer for it to
disagree with.

### What the same look checked and found sound

Two of the four lenses finished before the account ran out, and both came back with nothing, which
is worth recording as carefully as a finding.

Every one of the fourteen commands is built with the gate, checks it against the interaction's own
user before deferring and before any service call, and returns immediately on a refusal; driving
all fourteen with a role-less member reached no service method at all. `guild_only` is on every one
of them and each handler checks for a missing guild itself. The permissions table in the README
matched the code exactly, which is how the disagreement above was found: both were right, and the
board was the thing neither of them mentioned.

The gate fails closed on everything that is not a guild member: a direct message, a bare object, a
user-installed-app interaction where discord.py leaves a sentinel in place of the member, and a
guild the client has not cached. Role membership is read from the interaction payload rather than
from the cache, so a role revoked a moment ago is already gone. Nothing found could make it fail
open.

Registration cannot be stolen. A second guild claiming a repository another has registered is
refused by the check and by the unique constraint behind it, the webhook is matched on the id
GitHub sends behind the signature gate rather than on anything a caller types, and `/pr` confirms
the link against the stored numeric id twice so a freed and retaken repository name cannot be used
to reach another guild's item.

## A twenty-second look: the GitHub side going away

A repository being renamed was already handled. Everything else that can happen to the other end
was not: the repository deleted, transferred or made private; the token revoked, expired or
narrowed; the webhook quietly removed; and GitHub refusing for a long time. Four lenses, two
findings, and they turned out to be the same defect approached from opposite sides.

### A token that can still read and may no longer write

Fine-grained tokens expire by default, and a scope can be narrowed from write to read without
anybody meaning to break anything. Reads keep working, so the poller reaches the card and fails
on the label write.

A refused write arrives as `GitHubAuthError`, which is a plain GitHub error rather than a
permanent one, so it went past the branch written two looks ago for exactly this and landed in the
one that means "GitHub or Discord having a bad moment". That branch deliberately withholds the
column, which is the only thing that stops a card being looked at again. A dead scope is not a bad
moment: the card was asked about every minute for as long as the token was wrong, and every card
moved after it joined that set and never left. Each one costs a GitHub read and a Discord call a
minute, so a few dozen of them spend the hour's whole quota on work that cannot be done, and then
nothing needing GitHub works either.

The poller writes such a card off now. The error is not made permanent everywhere, deliberately,
because the two callers want opposite things from it: a token being rotated is minutes long, and a
delivery has sixteen attempts over two hours precisely so it can sit that out, where making it
permanent would drop every delivery in the window instead. The poller has no such budget, so the
poller is where the decision belongs.

A revoked or expired token does not reach any of this, which is worth writing down because it is
the case one expects to matter. It refuses the board read itself, so the pass ends before the
cards are reached and the loop above logs and waits.

### The rate limit this bot can actually reach was the one it could not see

GitHub has two limits and they answer differently. The primary one is the hourly budget and says
so in a counter. The secondary one is about how fast requests arrive, does not spend the budget at
all, and marks itself only by asking for a wait, so the counter beside it is untouched and often
nowhere near zero.

The check read the counter alone. That recognised the limit this bot will almost never reach and
missed the one it trips: a write costs several times what a read does against the secondary
allowance, and a board with a few cards moving does exactly that. Filed as a refusal, the wait
GitHub had asked for was thrown away, the poller's one backoff could not fire, and it carried on at
its ordinary interval, which GitHub's own documentation says is how an integration gets banned.
Everybody running a command was told to go and check a token that was perfectly healthy.

A 403 that carries a wait is a rate limit now, whatever the counter says.

The second half needed no misclassification at all. A rate limit raised while acting on a card was
caught by the per-card handler, which exists so one bad card cannot end the pass, and then again by
the loop above it for the same reason. Both are right about every other failure and wrong about
this one: GitHub is asking the whole process to wait, and the only thing that can wait is the loop
outside both of them. It is let through now, and it is the only failure that is.

### What the same look checked and found sound

A repository deleted, transferred, or retaken under a freed name cannot mirror a stranger's work.
The manual sync settles the repository twice by numeric id, and the workflow reads the item and
compares the id before writing any label, so no label can land in a repository that has taken over
a stored name.

A GitHub outage costs deliveries nothing, because the webhook path makes no GitHub calls at all:
every handler reads what it needs from the payload. The one exception is the note path asking for a
thread to be rebuilt, and that swallows whatever GitHub raises and lets the note be retried on its
own budget. The retry budget across sixteen attempts is a little over two hours, which covers a
full primary rate-limit window with attempts to spare.

The signature gate is in the right order: headers, then the body under its running size limit, then
the check, then the decode, then the queue. Nothing before the check has a side effect, and an
unset secret fails closed rather than waving deliveries through.

Worth recording that the two lenses disagreed about the rate limit. The one looking at tokens saw
it, called it a small blemish and did not report it; the one looking at a degraded GitHub reported
it as the worst thing it found, and was right. Neither was careless. It is the same fact seen from
two distances, and the reason for pointing more than one lens at a thing.

## Supervision and the priority path

Folded in, and both largely sound.

### A board that stopped being read, and nothing saying so

The poller is the one task with nothing wired to stop the process when it dies, which is right:
webhooks keep arriving, threads keep being written, and only board movement stops, so a restart
would throw away whatever the worker had in hand to fix something a restart may not fix.

What was missing is that nothing said so either. It died with a line in the log and every health
check afterwards answered that all was well. `/health` reports it now, and is the only thing there
reported without being counted: an orchestrator reads the verdict and this must not restart a
working process, but a person reading the fields should be able to see that the board has stopped.
A warning is logged when the board is the only thing wrong, and no board configured reads as true,
because nothing to run is not something stopped.

### Two things that looked wrong and were not

A task dying while the process is already shutting down calls the halt that asks for a stop, which
looked like a graceful shutdown escalating itself into a forced one. It is not: the escalation to a
forced exit happens on a second interrupt, and what is raised here is a termination signal, which
the second time is a no-op.

`priority_change` has no entry for UNSET in the table it looks up, so asking for it would raise. No
command can ask for it: the three priority commands name high, medium and low, and that function
has exactly one caller. The parser underneath it was walked through the awkward names as well,
labels like `low-hanging fruit`, `bug: minor` and `priority: very high`, and reads none of them as
a priority.

The one real blemish was a message. The helper that exists so a failure with nothing to say still
says something was used in one place and not in the one that reports a background task dying, so a
task ending on a timeout, which asyncio raises with no arguments at all, logged a colon with
nothing after it. The traceback beside it still named the type, so nothing was lost, but the line
that helper exists for was the line that did not use it.

## Four that were carried as known, and two that still are

Four findings that had been written down and left, taken in one batch. The two still left are now
written where somebody reading the project will find them, which is the README rather than here.

### One sync of an item at a time, Discord included

Recorded twice before this. `/pr` runs beside the worker, several events for one item arrive at
once, and nothing in the deployment stops a second replica. The row's lock settles the database
half and is let go at the commit, which comes before the first Discord call, so two syncs of one
item could be talking to Discord together and whichever finished last decided what the thread
looked like however old its payload was. A superseded close was watched locking a thread the
reopen beside it had just unlocked.

An advisory lock keyed on the item's GitHub id, taken before the row is read and held to the end
of the Discord phase. Before the read, so that the one which waits goes on to read a row the
other has already written, and its staleness guard turns it away if it is the older of the two,
which is the answer that was missing. Waited for rather than skipped, because the one waiting may
be the newer delivery carrying the work that matters and a Discord phase is short.

Two things went wrong building it, both worth keeping.

The lock was session-scoped first, given back by name in a `finally`. That is wrong in the one
place it matters: a cancelled task raises at the next await it reaches, and the release is an
await, so a shutdown part way through a sync would return the connection to the pool still
holding the lock, and that item would wait on it for ever. A transaction-scoped lock ends when
its transaction does, however it ends, and the pool rolls a connection back before letting
anything else have it. The `finally`, the shield and the invalidate went with it.

The other was a test. `test_a_reopen_landing_mid_flight_stops_the_close_locking` ran a second
sync of the same item from inside the first one's Discord call, which is how that window was
reproduced in the first place, and against a lock that is not reentrant it deadlocked with
itself. The whole integration tier stopped at 21%, with one connection holding the lock and idle
in transaction and one waiting for it. The test writes the row directly now, which is what it was
standing in for all along. The lock is a Postgres one, so a second replica waits its turn like
anything else; what it cannot reach is a replica still running the build from before it, which is
every rolling deploy while it lasts, and any writer that moves the row without going through a
sync.

Then the new test, the one that says the lock works, passed with the lock taken out. It gave the
two syncs ten milliseconds to overlap in and the other sync had a whole database round to get
through before it could take it, so they took turns on timing and nothing was being measured. The
first one in holds the door now until the second joins it, and gives up after a second, because
when the lock is doing its job the second one is not coming.

What this gives up is a connection held for the length of the Discord phase, one per item being
synced at that moment, against a pool of fifteen and a handful ever in flight. It was also not
reentrant to begin with, so nothing could take it twice; every call site was read and none did.
That changed in the round below, where `/set_status` had to hold an item and then re-render it
through the ordinary sync, which takes the same lock.

### Which of two deliveries stamped with the same second came first

GitHub stamps `updated_at` to the second and sends several events for one item inside one, so
equal timestamps are ordinary rather than a corner of the thing. Nothing in a payload says which
of two came first, and the guard read equal as not superseded, which is right when there is
nothing else to go on and wrong the moment there is.

The deliveries were already numbered. `webhook_events.id` is assigned as each is written down,
which is the order they reached this bot, and that number now travels with the delivery through
the router to the item handler. The item remembers the one that last wrote it, in
`tracked_items.last_delivery_id`, and equal timestamps are settled by comparing the two. Unknown
on either side answers as it always did, the timestamps deciding alone: a row written before the
number was kept has none, and a sync from a command or the board has none to offer.

The order matters because things reorder. The worker leases in arrival order, so deliveries are
handled in that order until one fails: a delivery that backs off is skipped until its next
attempt and the one behind it goes first. Then the older payload is the last to be believed, and
with equal timestamps nothing turned it away.

### A channel deleted takes the archived threads inside it

The repair called for last time, done. `tracked_items` remembers which channel its thread is in,
because the channel mapping cannot answer that: `/set_channel` moves where new threads go and
leaves the existing ones behind, so a mapping changed since no longer describes where the older
threads are. The column is written when a thread is claimed and cleared with the pointer.

The bot listens for a channel going as well as a thread now, and clears the pointers of every
item whose thread was in it, archived or not, so the next event rebuilds. The two listeners share
a semaphore of two, because a channel deletion arrives as a burst: with nine hundred threads a
delivery waited sixteen and a half seconds for a connection, and one and two tenths with it.

### Being out of a server, told apart from a permission never granted

An admin kicks the bot and re-invites it. While it is out, discord.py empties the guild from its
cache, so every call falls through to a fetch, and Discord answers with a refusal this project
files as a missing permission, which is permanent, which the worker drops on the first attempt.

The caller does know which server it is talking about, and the gateway can be asked whether the
bot is in it. A refusal is read as temporary when the answer is no, so the delivery keeps the
sixteen attempts over two hours that exist for exactly this. A guild not cached yet during a
start or a reconnect answers no as well, which is the useful way round, because waiting is right
for both.

### The two that are still known

In the README, so they are somewhere a person reading the project will find them rather than only
here. A review handled before the request row it answers exists, which pings a reviewer for a
review they have already given and closes itself the next time they review. And a comment on an
item that has never been tracked, which is logged and dropped, and which the hook that rebuilds a
deleted thread could serve if it were worth a call to GitHub on every comment for anything
untracked.

## Reviewing those four, and the doors they left open

The four above were reviewed the way everything else here is, by pointing several readers at them
with instructions to find fault and then making each finding argue for its life. Seven survived,
and a fifth came out of reading the code alongside them. Then the fixes for those were reviewed
the same way, which was worth doing: three of the tests written to prove the fixes could not fail.

### The same absence, on three more paths

Telling a bot that has been removed from a server apart from one that was never given the
permission was fixed in one place. Discord answers both the same way, so the question is asked
wherever a refusal is read, and it was asked in exactly one.

**A comment.** The worst of them, because nothing ever reads a comment back from GitHub. The note
path resolves a thread id, which for a bot no longer in the server falls through to a fetch and
comes back as a permission, which is permanent, which the worker drops on the first attempt. Not
mirrored on that delivery and not on any later one: simply gone. An item is at least rewritten by
its next event. The note path asks now, and keeps the sixteen attempts over two hours it was
always meant to have.

**A lock a late delivery still owes.** A delivery turned away as stale can still owe the lock, and
that step steps over a refusal deliberately, so that one missing permission does not fail the same
delivery sixteen times over. It is only ever reached for an item that is finished, which sends no
further event, and the delivery is reported handled either way, so while the bot was out the
thread was left open above a block reading DONE with nothing coming back for it. It asks now,
which needed the server threading down to it: the row is read with its repository in one go,
because a caller holding the item and not the server has to invent an answer for a row that
cannot exist.

**A card dragged to Done.** Found by reading rather than reported. The board poller writes a move
off as carried through when the lock refusal is permanent, and that is right: nothing else
advances the column, so one missing permission would otherwise put every card the team ever
finishes into a set retried once a minute for ever. Filed that way for an absence, every card
finished during a five minute removal was recorded as moved with its thread open, and no poll ever
looked at one again. The log line even told the admin to grant Manage Threads, which was not the
problem. Whether a refusal is permanent is no longer decided by the exception type alone.

### The lock, moved out and made reentrant

`/set_status` sets a thread lock itself, which is a Discord call the sync path never makes and so
was never covered. An event for the same item can be in its own Discord phase at that moment, and
locking is the step where interleaving shows, because it is last on both sides and each side
decided from what it read before it started. A pull request makes it permanent:
`PullRequestPolicy.locked` answers None on every sync, so the lock `/set_done` takes is the only
one it ever gets.

Holding the item across it needed the lock to be something other than a private method of the sync
service, so it is `ItemLock` now, and it needed to be reentrant, because the command holds the
item and then re-renders through the ordinary sync, which takes the same lock. Without that it is
one caller waiting on itself, which is not a hypothetical: it is exactly what stopped the
integration tier earlier in the week.

Reentrancy is recorded per task rather than globally, so that a caller already holding an item is
let through and nothing else is. The note of it belongs to the module rather than to an instance,
deliberately, because the two objects that nest are two different `ItemLock`s: the workflow's and
the sync service's.

Holding it turned out not to be enough on its own, and the review of the fix is what said so.
The repeat branch is a repeat because the row already says what is being asked for, and that was
read before the wait. So the one caller that now waits for the item went on to act on what it knew
before it waited, which is the answer waiting was supposed to supply: `/set_done` repeated on an
item another writer moves meanwhile shuts the thread against a status the row no longer holds, and
for a pull request nothing lifts it. Waiting had made the window wider rather than narrower. It
looks again inside the hold now, which is what the branch beside it was already doing through the
re-read under the row's own lock.

What the lock does not close is the compensating write two board pollers can undo for each other.
That was written down as the thing the lock would fix, and it is not: the other poller decides
from a batch of rows read before its move loop starts, a service and a step earlier, so it has
already read the row by the time this could hold it out of anything. Closing it means deciding
against the row being acted on rather than against a snapshot. The poller still belongs in one
replica and the note saying so stays.

### Tests that could not fail, twice over

Four of them, found in the fixes above:

The staleness test named for a delivery with no number never built that case, because both of its
syncs went in without one, so the only pair the comparison ever saw was two nothings. Written as
`(arrived or 0) < (applied or 0)` everything stayed green, while every `/pr`, `/issue` and board
poll was placed behind every delivery and quietly stopped re-rendering anything.

Nothing asserted the delivery number ever reached a handler. The row id, the worker reading it off
the lease, the router passing it on: all of it could be deleted and the suite would not notice,
because the tests that watch the number in action hand it to the sync service directly.

The channel test took the channel it deleted off the column under test, so it asked the column to
agree with itself and would have passed with the wrong channel written there. It comes off the
Discord side now, which is where production gets it.

And a claim about replicas that was backwards in two places. The lock is a Postgres one, so a
second replica waits its turn like anything else. What it cannot reach is a replica still running
the build from before it.

Then the tests written to prove those fixes were reviewed, and three of them could not fail
either. Both tests for letting the lock go re-took it from the same task, which `asyncio.wait_for`
runs inline rather than in a task of its own, so the reentrant path answered them without touching
Postgres; and the pool hands back the very connection the block just used, which Postgres grants
an advisory lock to again for nothing. Deleting the line that gives back the note of holding an
item left the whole suite green. They ask `pg_locks` directly now. The reentrancy test nested one
`ItemLock` inside itself, which is not the shape production nests, so moving the note onto the
instance would have kept it green and deadlocked the first `/set_status` of any item.

The third was the opposite failure: a test where two writers of different items must both get
inside, given one second to do it, against a pool the tier hands back with a single connection in
it. On a loaded machine the second writer pays for a fresh handshake and arrives late, and a
working lock reads as a broken one. The pool is warmed first now, and how long the door is held
depends on which answer is the one under test.

### Measured rather than assumed

Two claims the whole scheme rests on, checked rather than reasoned about. Postgres keeps the
one-bigint advisory keys apart from the two-integer ones: taking `(8531, 42)` and the bigint whose
halves are the same numbers gives two rows in `pg_locks` differing only in `objsubid`, so the
guild key `UserLinkStore` uses cannot collide with an item key however the numbers land. And the
fold into a signed 32 bit key stays in range across two hundred thousand random GitHub ids and
every boundary either side of it.

## A third pass, and the half of a type checker that was missing

The fixes above were reviewed again, and the review found nothing new in them that survived being
argued with. What it did find was in the code around them, and one thing about the project as a
whole.

### An error that had to be its own kind

The repeat branch of `/set_status` refuses now when the item moved while it waited, and the first
version of that raised `WorkflowRefusedError`, on the reasoning that both callers already do the
right thing with a refusal. The board poller does not. It catches that one before everything else
and reads it as the board asking for something the item cannot hold, which is final, so it writes
the column down and the card is never polled again. Which is exactly the outcome the refusal was
introduced to avoid, and the comment beside it claimed the opposite in as many words.

So it is `ItemMovedError` now, a sibling rather than a subclass, which lands in the ordinary
`ShannonError` branch: said to whoever ran the command, and the column left unwritten so the next
poll picks the card up. That last part is pinned by a test that injects one and asserts the card
comes round.

### Annotations that named nothing

`from __future__ import annotations` is on everywhere, which is right, and it means an annotation
is a string that nothing ever evaluates. A name that does not exist is therefore not an error
anywhere: nothing raises, ruff has no opinion, and full branch coverage runs the line without
reading it.

Two were found this week. `_rebuild_and_lock` reached for `found.thread_id` on a slotted dataclass
that has never had that field, which raises at runtime and never has, because every route to the
line is closed by an invariant stated in a different file: a repository row is never deleted, a
channel mapping is never deleted, a ticket is refused earlier. And a parameter was annotated
`labels.StatusChange`, a class that was renamed to `LabelChange` at some point and left one
reference behind.

Both are the same shape and neither is visible to anything the project runs. So it runs one more
thing now: a test that resolves every annotation in the package and fails on a name that is not
there. It checks 1132 functions and classes, says nothing whatever about whether the types are
right, and is the cheapest half of a type checker. The other half is a real one, which is worth
having and is a job of its own: mypy against this tree reports about twenty things, most of them
wanting annotations or suppressions rather than fixes.

### What a first run walks into

Three things in the install path, all of which cost an afternoon and none of which are code.

The four line install block starts the database and then migrates it. `docker compose up -d`
returns when the container has started, not when Postgres is answering, and a first start has to
run `initdb` before it listens, so `alembic upgrade head` on the next line raced it and failed
with a connection error naming neither cause nor fix. It says `--wait` now.

The same block wrote `.env` after starting the database. Compose reads the Postgres credentials
from there, and the image creates the role only against an empty data directory, so the volume was
initialised from the defaults and every later change to those two settings was silently ignored.
`.env` comes first now, and the README says what to do if they are changed later, which is to
delete the volume and the data with it.

And the board is only read for a user-owned account. Every call goes to
`/users/{owner}/projectsV2/...` and there is no organisation path anywhere in the code, so an
organisation's board answers 404 on every poll for ever. This entry claimed the opposite when the
poller was written, in as many words: "a personal board and an organisation one work on one code
path". That was never true of the code. It is written down in the README now, where somebody about
to set the project number will find it.

## Somewhere for it to run

- `compose.prod.yaml` and `Caddyfile` describe the server stack: the CI-built image rather than a
  local build, no published port but Caddy's, TLS in front, and `/docs`, `/redoc` and
  `/openapi.json` closed.
- Serverless does not fit and was not chosen. The endpoint would suit it, but the bot holds a
  websocket to Discord for its whole life and the worker is a loop that outlives every request, so
  both need a container anyway.
- Migrations run to completion before the app starts. The startup check proves the database was
  migrated at all, not that it reached the revision the code expects, so that ordering is the only
  thing standing between a skipped migration and a bot that starts, reports healthy, and fails on
  the first delivery.

## Two things a thread never said out loud

- A tag moving now reads by group: priority coloured by its level, the five workflow statuses
  told apart from ordinary labels, and each group worded differently going on and coming off.
  Two of those groups are labels this bot writes itself, which is why saying one sentence about
  all three buried the ones that matter. Closes #62.
- Closing, merging or reopening posts a header. What it says about the thread is read off the
  row rather than worked out from which kinds of item lock, because a refused unlock is stepped
  over on purpose and a line promising a thread is open again would be a lie in the one case
  that happens. Closes #73.
- Both hang off one seam, so a third announcement is a constructor call in the wiring and no
  edit to the handler. Each claims its line before posting, because the queue is at-least-once
  by design; a third key namespace in `mirrored_notes` widens the one hole that has, which is a
  claim that cannot be given back after a post that did not land.

## A tag written on GitHub reaches the person in Discord

- `@someone` in a comment or review body is now a real Discord mention where that login has been
  linked, and `@org/team` is a role mention where that team has. Anybody unlinked is still named
  in plain text. Closes #63.
- The swap runs on the escaped preview and nowhere else, so nothing the escaping defused can come
  back: a zero-width space against a name is the mark of a mention already taken apart, and the
  pattern refuses it. A name the preview cut in half is refused too, because what is left is a
  prefix of somebody's name and rendering it would ping a person the comment never named.
- Ten per comment, because without a limit one comment carried eighty-two live pings when it was
  measured, from anybody who can comment on the repository. Sub-issues needed no code at all: a
  sub-issue is an ordinary issue with its own thread and its own comments, which there is now a
  test saying out loud.

## What the item is actually for

- The block now ends with the description the item was opened with, and says nothing at all when
  it was opened without one. Closes #75.
- The markdown is flattened before the escaping rather than after, because the escaping is what
  made a description unreadable: Discord puts a backslash in front of a line-leading hash and a
  line-leading dash, so an ordinary description arrived as a wall of them with a stray one on a
  line of its own. Headings lose their hashes, list markers become a bullet Discord will not
  escape back, and a pull request template's HTML comments go, which otherwise filled the preview
  with instructions to the author instead of anything the author wrote.
- Two things found by running it rather than reading it. A line-leading `#3` lost its issue
  reference until the heading rule was made to require the space GitHub requires. And the section
  goes in whole or not at all, because the trim drops lines from the end and a block with room for
  the label and not for the text under it ended the message on a label and an ellipsis.

## Knowing which build is answering

- `/health` now reports the commit the running image was built from, stamped in at build time
  from `github.sha`. It exists because of an afternoon spent reading a merged change as a broken
  one: the description added above was on `main` and had never been pulled onto the server, and
  from outside a change that is not deployed and a change that does not work look the same.
  Nothing the bot served said which build it was, so the only way to tell was to get onto the box.
- The one setting left out of `.env.example` on purpose, with a test on each side of that rule.
  `compose.prod.yaml` hands `.env` to the container as real environment variables and those beat
  the image's own, so a copied line would pin the answer to whatever the example said and it
  would go on naming that commit through every deploy afterwards. Checked by running it rather
  than reasoned about.
- The answer is public and so is this repository, so the hash says which fixes the deployment has
  and which it has not. Taken rather than missed: one route behind it does anything and it refuses
  every request without a valid HMAC. `Caddyfile` says so, which is where somebody reversing that
  decision would be looking.

## Revisiting the decision against deploying itself

- The reason written down for doing this by hand was that Watchtower or a pull loop "would also
  mean a green push to main restarting a live bot with no one watching". That is right about
  `edge` and it is an argument about which tag is followed, not about whether anything follows
  one. `deploy/` follows `stable`, which `release.yml` now moves on a `v*` tag and nowhere else,
  so a merge to main publishes an image and deploys nothing, and a deploy is a `git push --tags`
  somebody typed. Following `edge` is still a line in `.env` for anyone who wants it.
- The server pulls. A systemd timer asks ghcr.io for one manifest every five minutes and compares
  its digest with the one the app container is running, so the ordinary run downloads nothing.
  Nothing pushes to the box, which is what makes this worth doing on a public repository with a
  password-only root login: there is no deploy key in Actions to leak, because there is no
  inbound path at all. The credential it reads is the GHCR pull token `docker login` already
  wrote to `/root/.docker/config.json`.
- The cost of a restart was smaller than this project had written down. `stop_grace_period` is
  30s and the worker is asked to stop rather than cancelled, so it finishes the delivery in hand
  and hands the rest of its batch back: `run_once` releases `deliveries[index:]` as soon as
  `_stopping` is set. The fifteen minutes of stalled mirroring is what a SIGKILL costs. A clean
  stop costs the one delivery that was mid-Discord-call and did not finish inside the five second
  shutdown grace.
- What it does cost, and what the timer cannot fix, is the twenty to forty seconds where Caddy
  has nothing to proxy to and answers 502. GitHub does not retry a webhook, so a delivery landing
  in that window is gone until somebody redelivers it by hand. That is true of the manual deploy
  as well, and it is the strongest argument for the `stable` gate: a deploy you chose is a deploy
  whose timing you chose.
- A failed migration was already free. `app` waits on `service_completed_successfully`, so
  `up -d` aborts before the old container is stopped and the previous build goes on serving. The
  window worth fearing is the other one: a migration that succeeds and an app that will not start.
  The script rolls the image back to `sha-<previous commit>`, pins it in `.env` so the next manual
  `up -d` cannot undo the rollback, and holds further deploys. It cannot roll the schema back, and
  says so in the Discord message rather than in a comment nobody reads.
- `/health` earns the `version` field it got last week. The script reads the commit off the image
  in the registry, deploys, and then asks the public endpoint which commit is answering; a deploy
  that reports healthy while serving the old build is a failure like any other.

## A finished item's thread gets out of the way

- Closing an issue, or closing or merging a pull request, now shuts its thread: locked against
  replies and archived out of the channel, which is what Discord's own client calls closing one.
  Pull requests were never shut by any webhook before this, only by `/set_done`, so a merged one
  kept a live thread for ever. Closes #76 and #77.
- This file already said the opposite. "Locking no longer archives the thread" is further up,
  and its reasoning was right: an archived thread rejects every edit, and a closed issue goes on
  receiving labels, assignments and comments that have to reach it. What answers it is that every
  write reopens the thread first and the delivery shuts it again afterwards, which is a step that
  did not exist then. The closing header is the case that proves it is needed: it is posted after
  the sync has shut the thread, so without it the bot reopened the thread it had just announced
  the closing of.
- Lock and archive are one state and go in one edit. Two calls could leave a thread archived and
  unlocked, and anybody may reopen an unlocked thread, so the first reply would put it back in the
  channel while the row went on saying it was shut. One edit is applied or refused whole.
- `Manage Threads` is now refused at `/register` and `/set_channel` rather than warned about, and
  a close Discord refuses says so in the thread. Both, because a gate cannot help a repository
  registered before it existed and the permission can be taken away afterwards.
- A refused close no longer fails the delivery. It used to raise, and a missing permission is
  permanent, so the delivery was dropped on its first attempt and took the closing header down
  with it: the thread said nothing at all rather than saying the wrong thing. Extending that to
  pull requests would have lost every close on a server without the permission.
- One thing found by running it. A pull request's policy has to answer three ways, not two.
  Closed means shut, and open means give the thread back, but open *and* DONE has to mean leave it
  alone, or the next `synchronize` webhook undoes `/set_done`. Answering only the first two also
  meant the sync started unlocking threads during a command that had said it would handle the lock
  itself, which failed the command outright on a refusal it was built to survive.

## The backlog nothing ever mirrored

- `/refresh` opens a thread for every open pull request and issue that has none, and leaves the
  ones that do completely alone. Anything open before the repository was registered, or through a
  gap in delivery, had no thread and never would: the bot learns about an item from a webhook and
  nothing revisits one. Closes #74.
- **It pings nobody, and that is the half that needed designing.** The notifier fires on first
  sight of every item, so a backlog of sixty would have been well over a hundred messages carrying
  a hundred and fifty live mentions, teams included. Worse, the claim on `item_assignments` makes
  every run after the first quiet, so it would have tested clean and only happened once, in
  production. The refresh is given its own sync services built with no notifier rather than told
  not to ping: there is nothing to fire, so no later edit can make one fire. The ping is deferred
  rather than cancelled, and the rows are still written, so the next ordinary webhook for an item
  tells its reviewer then, spread out instead of all at once.
- Two list calls rather than one, and the one that looks free is the trap. GitHub serves pull
  requests from the issues endpoint too, but a pull request row there is the issue shape: no
  requested reviewers, no requested teams. Reading them from it would have opened a thread on
  every pull request saying nobody had been asked to review. Reading both endpoints properly costs
  three GitHub calls for a whole run, against fifty for the same twenty-five items one at a time.
- Twenty-five per run, and the reply says how many are left. The number is about the reply
  arriving rather than the work: a command has fifteen minutes after it defers, and the failure
  when that runs out is the worst one available, because the threads all exist and the answer
  cannot be delivered, which reads from outside as nothing having happened.
- An item with a row and no thread counts as untracked. The row is committed before the Discord
  call that gives it a thread, so a refused create leaves an item recorded and invisible; reading
  the row alone would have called that finished and left it that way for good.

## A thread in the wrong channel now follows the mapping

- `/set_channel` moves the threads already open into the channel it points at, rather than
  leaving them where they were. Registering into the wrong forum used to be permanent: correcting
  the mapping fixed where new items landed and every existing one went on being written to in the
  wrong place for ever, because the sync reuses whatever thread the row points at and never asked
  where that was. Closes #78.
- **This overturns a decision recorded twice in this file.** "/set_channel said threads had moved
  when nothing moves" and the later "Considered and left alone" both settled on telling the admin
  the threads stay put, and a test asserted the word "moved" never appeared in the reply. That was
  right while the alternative was a misleading word. It is the wrong answer to somebody who wants
  the threads to follow, and there was no other way to get them there.
- Discord still cannot move a thread between channels, so a move is a replacement in the right one
  and a line in the old thread linking to it, before it is locked and archived. Before, never
  after: posting reopens an archived thread, so shutting first is undone by the very line meant to
  close it. The comments already mirrored stay readable where they are.
- The swap is one guarded UPDATE from the old thread to the new, which is what makes a failure
  safe. A replacement Discord refused leaves the row pointing at the old thread, still open and
  still being written to, and a later run tries again. Nothing on this path can leave an item
  mirrored nowhere.
- The column this needed already existed. Migration `0014` added it with a docstring describing
  this bug in advance, and it had exactly one reader, for channel deletion. **No migration.**
- Two things the design turned up that the issue does not mention. Issues fall back to the pull
  request channel, so pointing pull requests somewhere new moves where issue threads go too, and
  relocating only the named kind would have reproduced this very bug for the other one while
  fixing it. And a board card has no GitHub endpoint to rebuild it from, so its pointer is let go
  of instead and the poller opens the replacement on its next pass.
- Ten per run. A move costs four Discord calls typically and seven at worst against a refresh's
  two, so it is the same budget rather than a smaller one. Leaning on the fifteen minutes a
  command gets would be worse here than elsewhere: creating threads is what Discord rate-limits
  hardest and discord.py sleeps through a 429 rather than raising, so the one thing that would
  spend the budget gives no warning before it does.

## One message when a thread opens

- Opening an item with somebody on it and two labels put three messages in the thread where one
  was wanted: the block, a line pinging the person the block already mentions, and a line for each
  label the block already lists. Closes #81.
- **The block was a ping and nothing treated it as one.** It carries live mentions, and the first
  time it goes up it is a real message rather than an edit, so it notifies everybody it names. The
  separate line is kept for anybody added later, because every block after the first is an edit
  and an edit notifies nobody.
- The notifier still runs and still claims. It throws the claim away instead of posting it, and
  that is the whole of the fix rather than waste: `notified_at` is stamped inside the claim, so
  simply skipping the notifier would leave the rows owed and the `labeled` delivery arriving in
  the same second would post the very line this avoids. The bug would have moved one delivery
  later and passed every test that sends `opened` on its own.
- Reviewer teams are exempt. The block names a team in plain text and never looks one up, so it
  reaches nobody on their behalf, and a blanket rule would have stopped every team ever being told
  a review was asked of it.
- `tracked_items.shown_labels` records what a POSTED block put in front of a reader, and a tag
  line says nothing about a name that is already in it. Only a posted one: `/set_done` re-renders
  the block seconds before its own `labeled` delivery arrives, and that block is an edit, so the
  status line still posts. It has to, because the command's reply is ephemeral and an edit is
  invisible from the channel, which makes that line the only thing anybody else ever sees.
  Migration `0016`, one nullable column, no backfill.
- A thread opened to REPLACE one gets the block with the people named in plain text. A rebuild
  after somebody deleted the thread and a move after `/set_channel` are both posts, and neither is
  anything happening to the item.
- **`/refresh` was pinging, and replied "Nobody was pinged."** It is built with no notifier, which
  is what made it read as silent, and the mention in a block it posted is not something that
  wiring went near: a run over twenty-five items notified every linked person on all of them. Its
  sync services are now built with mentions off as well. `/set_channel` had the same hole without
  the sentence, and needs nothing: every thread it opens replaces one.
- One case accepted wrong: a label removed while the bot was down, then put back, stays silent.
  It costs one line repeating a field of the block, in a scenario that had already lost a line,
  and it corrects itself at the next announced removal.

## Turning your own pings off

- `/mentions off` stops this bot notifying you in a server and leaves you named on everything you
  are on. Anybody may run it, for themselves; `/mentions` with no argument says which way round
  you are. Closes #80.
- **Named, not removed.** A muted member is still `<@id>` in the metadata block, in the line
  asking them for a review, and in a comment that tags them. Discord renders that as the mention
  it always was, with their nickname, still clickable; the message simply carries a list of who it
  is allowed to notify and they are not on it. Rendering them as plain text would have been a
  tenth of the work and would have taken them out of the thread, which is not what anybody asked
  for.
- The line asking for a review is still posted for somebody who cannot be notified by it. Since
  the block stopped being reposted it is the only visible sign in a thread that somebody was added
  after it was opened, and they asked not to be rung rather than to be left out.
- **Three facts about discord.py that the code is shaped around.** A per-message allow-list will
  not take bare integers: `AllowedMentions.to_dict` reads `.id` off every entry, so an int raises
  inside the payload builder before any request, as an `AttributeError` that walks past the
  gateway's translation and gets retried for two hours. The object is only safe because the client
  sets a default of its own, since alone its `everyone` is a truthy sentinel and its payload
  permits `@everyone`; the merge is what strips that, and a test now says so. And saying nothing
  is not the same as saying nobody: both are falsy, so every check is `is None`, because reading
  one as the other turns "notify nobody" into "notify everybody named".
- The default is to say nothing, which leaves everybody notified. Deliberately the permissive way
  round: a ping that silently never arrives is the failure this project has been burned by twice
  and has no symptom at all, where a ping that should not have gone out arrives at somebody who
  will say so. That default is only defensible because an autouse fixture fails any test whose
  message names an account and says nothing about who it may notify, so a producer that forgets is
  caught. The two ship together and neither is worth much alone.
- `/refresh` gained something for free. It renders people in plain text, so its allow-list comes
  out empty rather than absent, and "Nobody was pinged." now rests on two facts read off one
  switch instead of on the rendering alone.
- **One thing this cannot do, and the reply says so.** A review asked of a GitHub team is a ping of
  the whole Discord role, and Discord offers no way to leave one person out of one. Role ids never
  go near the account allow-list, because putting them there would be a claim the bot cannot
  honour.
- **The first command here with no role behind it.** Every other one decides something about the
  server; this decides whether your own name notifies you, and gating it would mean asking a
  project manager to turn off your own pings. `_permissions.UNGATED` names it and a test reads the
  gate off every command factory, so a second ungated command is a deliberate edit and a gate
  dropped from another by accident is red. That case has no user-facing symptom otherwise: the
  command still builds, still registers and still works, for everybody.
- `muted_members`, migration `0017`. The row is the whole of the fact, so no column saying yes or
  no and no backfill. Not a column on `user_links`, which is where it would otherwise belong: that
  row is cleared and rewritten on every `/link`, and the warning about a login changing hands tells
  people to run `/link` again, so a preference kept there would be wiped by the one action the bot
  asks for by name.

## One way to deploy, and a monitor that means one thing

- The hourly `Deployed` workflow had never once succeeded. It was merged without the repository
  secret it reads, so all fifteen runs failed at the first step with `SHANNON_HEALTH_URL` empty.
  Nothing in the repository could fix that; the secret was added by hand and the rest of this
  entry is what was wrong underneath it.
- **Drift is no longer a failure.** This deploy runs when a person decides, so the box is normally
  behind `main` until they do, and a red run said two things at once: the bot is not serving, or
  somebody has not deployed yet. Neither could be acted on without reading which. Red now means
  `/health` did not answer or answered 503. Whether the head of `main` is live is said in the
  issue, which the workflow already opened and nobody could see for the failure beside it.
- **The drift path could not open that issue at all.** It asks GitHub whether CI published an
  image for the commit, to tell drift somebody forgot from drift nobody can fix. That call needs
  `actions: read`, a `permissions:` block sets every scope it does not name to none, and it sits
  in a command substitution under `set -e` ahead of the step writing its outputs. On a private
  repository the step would die there and the issue would never be written. It is granted now, and
  the call falls back rather than failing: an issue that depends on an API call is an issue nobody
  gets on the day a token loses a scope.
- **A running build was reported as a broken one.** `gh run list --json conclusion` answers with
  an empty string for a run still going, and jq's `//` falls through on null and false but not on
  `""`, so the fallback never fired and the issue said "CI for that commit is ``" and sent the
  reader to go and fix a build that was green and still building. Still running is now its own
  case and says so.
- **The pull timer is gone.** Two deployment mechanisms landed on `main` fifteen seconds apart and
  contradicted each other in as many words: one said the box pulls and nothing pushes to it, the
  other that it cannot deploy without a person and that this is the design rather than an
  omission. Both rewrote `SHANNON_IMAGE_TAG` in the same `.env` by different routes and kept
  different rollback files, so a rollback by one was invisible to the other. `scripts/deploy.sh`
  is the one that stays. **Removing the directory does not stop a timer already installed**: its
  units live outside `/opt/shannon` and a checkout cannot reach them, so a box set up with it has
  to be uninstalled by hand.
- **`.env.example` could not start the stack.** `compose.prod.yaml` names `SHANNON_HOSTNAME` and
  `ACME_EMAIL` with `:?`, so a `.env` copied from the example refused to come up at all. Neither
  is a `Settings` field — one is read by Caddy and the other has no prefix — so the test that
  polices this file did not police them, and `scripts/deploy.sh` had meanwhile been reading
  `SHANNON_HOSTNAME` out of the same file and refusing to deploy without it. A test now reads the
  `:?` names out of the compose file and holds the example to them.
- **One instance now serves several Discord servers.** Nothing in the schema stood in the way:
  every table holding a decision a server made is already keyed by guild, commands register
  globally so a second server works, and a webhook resolves through the repository it came from.
  One thing did. `RepositoryStore.only_one` answered "the registered repository, whichever it is"
  on the reasoning that this process serves one guild, and its single caller is the board poller.
  With two servers registered that read mirrored one board into one server's channels and said
  nothing anywhere about the other, which reads from that other server as a feature that does not
  work. The method is gone; the poller now refuses and stops itself rather than picking.
- Stopping rather than warning, because a warning once a minute for the life of the process is one
  nobody reads, and `/health` would have gone on reporting `poller: true` while it mirrored
  nothing. It ends the task instead: one line as it exits, `poller: false` from then on, and no
  restart when a server unregisters, because a guard that quietly resumes is one nobody finds out
  about. Nothing else stops with it — the poller is the one task this process is useful without,
  and `healthy` does not count it, so no webhook, thread, comment or command is affected.

## An option that was always there

- `/refresh` offers `all` in the picker now, beside `pull requests` and `issues`. It is not a new
  behaviour: leaving the argument out has always meant both kinds, and `RefreshScope.EVERYTHING`
  has existed since the command shipped. Nothing in Discord said so, and a capability only the
  source mentions is one nobody has. Closes #92.
- **`only` became `scope`.** The name was honest with two entries and a contradiction at the
  third, because `only: all` says the opposite of what it does. Renaming an option Discord has
  already registered is safe here for one reason worth writing down, which is that the option is
  optional: a stale registration sends `only`, discord.py looks for `scope`, does not find it and
  takes the default, which is all of them. Required, the same line raises
  `CommandSignatureMismatch` and the interaction dies with a generic error instead. So there is a
  test asserting the option is still optional, because that is the property holding the rename up.
- `all` means all kinds, not all items. Anything that already has a thread is still left alone.
  The only place in Discord that distinction can be drawn is the option's description, so it says
  "kinds of item" rather than anything shorter.
- **The picker was the whole feature and nothing pinned it.** The test helper built its own choice
  with the value as the name, so no test here had ever touched the real list: a scope Discord
  could never offer would have passed, and a third entry could have been added and then not
  offered at all. Worse, deleting the decorator that binds the list to the option raises nothing,
  because the validation only complains about leftover keys, so the constant stays correct while
  the picker quietly becomes a free-text box. The helper now takes its choice off the built
  command, and the displayed names and their order are asserted separately, because the displayed
  name is the whole of what changed.
- The choice rules are checked where the other Discord rules are. `Choice` validates nothing: no
  length on the name, none on the value, no count, no duplicate check. Unlike the parameter
  descriptions beside them these can genuinely fail, because discord.py shortens a description to
  fit before the test sees it and passes a choice through whole. Red on nothing today; a
  twenty-sixth entry or a copied line with an unchanged value turns them red.

## Commits in the thread

- **A push to an open pull request now says what landed on it.** One message per commit: the
  GitHub account that wrote it, the subject line, the rest of the message capped at 250
  characters, and the additions, deletions and files changed. Ten per push, with a footnote
  counting anything left over. Closes #67.
- **`synchronize` is an action this bot acts on.** It was dropped at three layers before: the
  endpoint refused to queue it, the action list did not hold it, and the parser answered None for
  anything unlisted. The dead guard in `PullRequestPolicy.locked` that answered None for an open
  item at DONE, written against a `synchronize` that never arrived, is live code now.
- **This is the largest single increase in queue volume the project has taken.** Every push to
  every open pull request writes a `webhook_events` row carrying the whole payload. GitHub sends
  one per push rather than one per commit, and the pruner clears them after seven days, so it is
  bounded rather than growing. The README paragraph saying pushes stay out of the queue was true
  and is not any more.
- **Merges and other people's commits are skipped, before anything is spent on them.** A pull
  request kept up to date with main would otherwise post everybody's work behind one merge. The
  filter runs on the compare's own rows, so a merge costs exactly one call and announces nothing.
  A commit with no GitHub account at all is kept and named `Unknown`: read strictly, "not
  authored by the pusher" drops those too, and anybody whose git address is not on their profile
  would lose every commit with no way of guessing why.
- **A force push says so once instead of announcing the commits.** Every commit on a rewritten
  branch has a new hash and would read as work nobody had just done. `behind` counts as one as
  well as `diverged`, which is the case that is easy to leave out and the one that matters most:
  `reset --hard HEAD~3 && push --force` leaves nothing ahead and GitHub reports zero commits, so
  without it the thread says nothing at all about three commits being thrown away.
- **Nothing here pings anybody.** Not by filtering, but because none of the three renderers will
  accept a mentions map: `_person` is the only thing that builds a `<@id>` and it needs a mapping
  to look one up in, so a renderer holding none cannot ping however it is wired. A commit message
  carrying `<@1234>` is defused like every other piece of GitHub-authored text.
- **Keyed on the commit's hash rather than on the delivery.** The other two announcers key on the
  delivery because a label move is a fact about one. A commit is a fact about a hash, and one
  delivery carries up to ten. Keyed on the delivery, a run that posts three of five and then
  fails would find the key claimed on its retry and post nothing, losing two commits for good
  with the delivery recorded as handled.
- **The numbers cost a call each and there was no way round it.** Checked against the live API:
  the commit rows inside a `/compare` carry no `stats` block, and a commit has no `changed_files`
  either, so the file count is the length of the list GitHub sends, which stops at 300. The
  compare's own totals cover the whole range against the merge base, and attributing those to one
  commit is wrong in every multi-commit push and right by accident in a single one.
- **The git name is never rendered.** `commit.author.name` is free text out of `git config`, so
  anybody who can push could put a colleague's name against their own commit; `author.login` is
  resolved by GitHub from the address. Verified against this repository's own history, where the
  two are different strings.

## Private repositories, through a GitHub App

- **Private repositories can be registered.** Closes #98. What was actually stopping them is worth
  saying, because nothing in the codebase refused one on purpose: there is no visibility check
  anywhere, and `repositories` had nowhere to record one. GitHub answers `404` for a repository the
  caller cannot see, `_raise_for_status` checks 404 before the 401/403 branch, and the reply table
  rendered that as "GitHub could not find that repository." An access problem was reported as a
  missing object, so people went and checked the spelling of a link that was correct.
- **The fix is not a bigger token.** There was one process-wide `SHANNON_GITHUB_TOKEN`, frozen into
  one HTTP client's default headers, and the README already conceded it "has to see every
  repository". `/register` is open to Admin and Project Manager, and a guild Administrator bypasses
  the role check outright. Widen that token to private repositories and any administrator of any
  server this bot has been invited to can mirror any private code it can read into a channel they
  control. With public repositories that leaked nothing that was not already public.
- **So the token is gone and there is a GitHub App.** A token is minted per installation and can
  only see what that account granted. Installing requires admin on the repository or the
  organisation, which makes the installation the proof of control that a Discord role is not.
- **`/unregister` exists, and a Discord role cannot authorise it.** Registering had been one way
  since it was written, which was survivable while the worst case was a public repository in the
  wrong channel. The caller is sent a one-time link, authorises the App, and GitHub says who they
  are; only `admin` on the repository unbinds it. `/link` cannot serve here and it is worth saying
  why, because it looks like it should: it records a login after checking only that the login
  exists, so any administrator can claim to be the repository owner and pass.
- **The user access token is used once and never written down.** It answers `GET /user` and is
  discarded. One lasts eight hours and carries a six-month refresh token, so keeping either would
  mean holding a credential to somebody's whole GitHub account to answer a question already
  answered.
- **The state is consumed by one statement.** `UPDATE ... WHERE consumed_at IS NULL AND expires_at
  > now() RETURNING ...`, so two clicks on one link race in Postgres and exactly one wins. Reading
  the row and then updating it leaves a window where both clicks see it unspent. Expired, already
  used and never issued all answer the same thing, because telling them apart confirms to somebody
  guessing states that a particular one was real.
- **The expiry is stamped by the database, not the process.** It is expired against `now()`, so a
  row stamped here would be compared against a different clock and a link would live slightly
  longer or shorter than it claims. `issue` takes a lifetime and the interval is added in SQL.
- **Both webhook secrets are accepted while a deployment moves across.** Without it the change is a
  flag day. **Delete the per-repository webhook the moment the App is installed:** until then
  GitHub sends everything twice under different delivery ids, the queue dedupes on that id so it
  cannot see them, and `mirrored_notes` covers comments and reviews but nothing covers the commit,
  label and state lines. Every commit line posts twice.
- **One credential survives, renamed to say what it is.** GitHub publishes no App permission of any
  kind for a **user-owned** Projects v2 board; the Projects permission exists at organisation level
  only, and `HttpProjectBoards` reads `/users/{owner}/projectsV2/...` because a personal account is
  what this runs against. So the board keeps `SHANNON_GITHUB_PROJECT_TOKEN`, read by that one
  reader and nothing else. A leak of it exposes a board rather than source, and it is unset in
  every deployment leaving the project number at zero.
- **The token is attached per request rather than baked into the client.** An `httpx.Auth` hook was
  the obvious way and is the wrong one: it would recover the account by parsing a path this code
  had just built, and `/users/{login}` for the `/link` lookup and `/users/{owner}/projectsV2/...`
  for the board both begin `/users/` and mean different things. `owner` is threaded to the four
  transport helpers instead. Only `get_json` and `get_pages` changed shape, and their one caller
  already had the owner in hand.
- **An unset App behaves exactly as an unset token did.** No `Authorization` header at all rather
  than an empty bearer, which GitHub answers 401 to. Public endpoints answer, private ones report
  as missing, and the container says once and loudly that no App is configured.
- **`cryptography` rather than a JWT library.** This only ever signs and never verifies, so the
  whole value of a JWT library goes unused and it pulls `cryptography` in regardless.
- **Three tables and a column.** `github_installations` maps an account to its installation and is
  a cache with GitHub behind it, so a missed webhook costs a lookup rather than a broken mirror.
  `identity_verifications` and `verified_identities` are the two halves of the round trip.
  `repositories.private` is nullable and reads as "nobody said" rather than as public: nothing can
  invent the answer for a row written before the column existed, and it fills itself in on the next
  delivery rather than needing a backfill that would have to guess.
- **`ReadsJson` was missing from the conformance table all along**, and `get_json` and `get_pages`
  grew a parameter in three places at once. That is exactly the drift that file exists to catch.
- The README now says where private repository content actually ends up: the delivery payload, the
  tracked item's title and labels, the assignees' logins, the Discord thread name, and the log.
  Along with the two gaps in pruning, which are that a stuck delivery is never pruned at any age
  and that pruning only runs while the worker does.

## Redrawing a thread that has gone quiet

- **`/regenerate` reads an item from GitHub again and rewrites its block.** Run inside the item's
  own thread, no argument, the way the `/set_*` commands work. Closes #65.
- **It is for the threads nothing else reaches.** Every other thing that rewrites a block is
  something arriving: a delivery, a manual `/pr`, a `/set_*`, the board poller. An item that has
  gone quiet gets none of them and a closed one never will again, so whatever its block said on
  the day it was last touched is what it says for ever. A pull request closed last month gains
  labels, assignees and a changed title with nothing to carry them across.
- **The tagging bug in the issue has the same root cause.** `/refresh` opens backlog threads with
  mentions off, which is right: every one of those is a first block, a first block is posted, and
  twenty-five of them would notify everybody on all twenty-five about a backlog that had been
  sitting there. But nothing ever revisits those threads. `/refresh` skips anything already
  threaded and lists only open items, `/link` writes a row and touches no thread, and a quiet item
  sends no webhook. So somebody who linked after their thread was opened stayed named in plain
  text, which is exactly what somebody who never linked at all looks like — the failure `/link`
  already warns it cannot tell apart.
- **Naming somebody and ringing them are now two switches rather than one.** `mentions=False`
  turned off the account lookup, the rendering and the Discord allow-list together. A redraw needs
  three of those inverted and the fourth kept: it must name people as live mentions, which is the
  whole fix, and must ring nobody doing it. So `ItemSyncService` gained `notifies`, read in one
  place beside the allow-list it decides.
- **On the ordinary path that changes nothing**, because the block is an edit and an edit notifies
  nobody whatever it says. It is for the one path that posts the block instead: a metadata message
  somebody deleted, which is replaced with a new message carrying whatever the block carries. That
  is the only place an empty allow-list is load-bearing, and it is why the guarantee is made by
  construction rather than left true by luck.
- **A closed, locked thread needed no new code.** A command passes no delivery number, so the
  staleness guard lets it through where it would refuse a late webhook; writing wakes an archived
  thread; the block is edited in place; and the sync puts the lock back. The row's record of the
  lock survives, because it is cleared only when the thread pointer moves to a different thread
  and a redraw swaps a thread for itself.
- **A redraw that writes nothing is refused rather than reported as success.** `ManualSync` has
  this hole and it does not matter there, because `/pr` is asked to mirror an item rather than to
  correct one. Here, being told it worked is what stops somebody looking further at a block they
  already know is wrong.
- **The reply says the two things that are surprises**: a thread that had to be replaced, because
  the link is then not the thread the command was run in, and a lock that could not be put back,
  because waking an archived thread and failing to re-shut it leaves a finished item's thread open
  where it had been closed.
- **`locate` and `FoundItem` stopped being private to the workflow service.** Which item a thread
  is, is the question every command run inside one asks first, and it belongs to no single service.
- Deliberately not done, and said rather than hidden: a redraw re-reads the people on an item,
  which can clear a spent review-request claim. Nothing is posted at the time, so what that costs
  is a ping on the item's next genuine delivery, which for the closed items this exists for never
  comes. Guarding it would mean refusing to correct a stale assignee list, which is the feature.

## Streaming a review into its thread

- **An inline review comment now gets a message of its own in the item's thread.** It names who
  left it, says which file and which line it sits on, quotes the body and links back to it. A
  reply into an existing thread says that it is a reply. Closes #107.
- **That is where a review actually says what it means.** `pull_request_review_comment` was not a
  supported event anywhere in this project, so what reached Discord was the summary box and
  nothing else. A review carrying nothing but notes on the diff arrived as "left a review" with an
  empty body, which is the limit this changelog recorded when reviews were first mirrored.
- **One message per comment rather than one per review.** GitHub delivers the review and each of
  its comments separately with no promised order, so folding them together would mean waiting on a
  delivery that may never come, or reading the comments back out of the API on every review. Kept
  apart, each one resolves its own thread and carries its own key, so any delivery order ends with
  the same set of messages in the thread and nothing has to hold a batch together.
- **A review carrying nothing but inline notes now posts no message of its own.** GitHub wraps
  every note on a diff in a review, so replying once to somebody else's comment submits a
  `commented` review with no body. Beside the comment that actually said something, mirroring that
  is "left a review" with nothing underneath it, once per reply.
- **Deciding that in the mirror rather than in the parser is the whole of it.** The wrapper is the
  only thing that closes the review request it answers, and pressing Comment is the ordinary way
  to answer a review without approving. A parser that refused it would leave `fulfilled_at` null
  on the common path, and the next delivery would ping the reviewer to review what they had just
  reviewed.
- **And it is asked after the thread is found rather than before it.** Asked first, a declined
  review on an item nobody tracks would answer `processed`, and `ignored` is how anybody watching
  sees that a registered repository is sending events for items with no thread. No claim is taken
  for a note that was declined either, so undoing this decision later would post every one of them
  rather than finding them all already recorded as mirrored.
- **Which kind of item a review comment belongs to is fixed on the snapshot, not read off the
  body.** The rebuild that mends a deleted thread branches on that field, and its other arm reads
  the item through the issues endpoint, which GitHub serves for a pull request without complaint.
  A snapshot claiming to be an issue would not fail. It would open a second thread for the same
  pull request in the issues channel.
- **The file path is defused before it is fenced, and cut to 120 characters.** Both have precedent
  here. A code span stops markdown reading a name and does not stop Discord reading a mention, and
  `<@1234>.py` is a legal file name. And the file and line are the FIRST line of the message while
  `fit` drops lines from the END, so an unbounded path leaves `fit` nothing it can keep and takes
  the comment body and the link to GitHub down with it. The cut takes the front, because the end
  of a path is its file name and that is the half anybody reading the line wants.
- **The diff hunk is not rendered.** It is untrusted repository content several lines long, and it
  would be the first thing dropped when a message ran long, taking the link with it. The link goes
  to the hunk, which is where anybody wanting to see the code was headed anyway.
- **This costs one delivery per inline comment.** A review round is now one delivery more than the
  number of notes in it, where before it was one. Much smaller than the increase `synchronize`
  brought with commit lines: a push happens whether or not anybody is reading, and this happens
  only when somebody sits down to review.
- Deliberately not done, and said rather than hidden: a dismissed review still posts nothing, so a
  thread goes on showing an approval that no longer counts, and taking somebody off a review says
  nothing in the thread either. Each needs a key and wording of its own, and a dismissal has to
  name who dismissed it rather than whose review it was, which is not the same person.


## Two type checkers, and the first two thirds of the tree made clean for them

- **mypy and pyright both gate CI now.** Pyright is the engine behind Pylance, so an error in the
  editor is an error in the build and there is no second list to keep in your head. Mypy runs
  beside it because the two genuinely disagree, and each waves through things the other catches.
  Both are strict on `shannon` and relaxed on `tests`, and both are pinned to 3.12, the declared
  floor, so anything that only works on a newer interpreter is caught here rather than by the
  matrix.
- **Two earlier entries in this file are now out of date and are left standing as history.** One
  said there is no type checker in this project, which is what made a fake drifting narrower than
  the real thing undetectable. The other said mypy reported about twenty things; on the tree as it
  stood when this began it reported 168, and pyright at strict reported 806.
- **Most of that 806 was one mistake repeated, not eight hundred.** Pyright's `reportUnknown*`
  rules fire wherever a type is partly unresolved, and an unparameterised generic makes everything
  downstream of it unresolved. Filling in `async_sessionmaker[AsyncSession]` at 343 sites took the
  count from 806 to 446 without changing a line of behaviour, and the rest of the generics took it
  to 358. Worth knowing before reading a strict-mode count as a defect count.
- **The GitHub JSON boundary is the part that needed designing rather than filling in.** Every
  parser took `payload: Any` and then checked each field with `isinstance` on the way past. The
  runtime guards were already right; the type was what disabled checking, because `Any` reads a
  field off a value nothing can see into, so a mistyped key name was invisible.
- **So the boundary is one step wide now.** A body arrives as `object`, `is_json_object` narrows it
  to a mapping with the key type the format guarantees, and everything after that is checked. It is
  a `TypeGuard` rather than an `isinstance` at each site because `isinstance` cannot narrow to
  better than `Mapping[Unknown, Unknown]`: the parameters are erased at runtime and there is
  nothing left to test. That the keys are strings is a fact about JSON rather than an assumption
  about the payload, which is what makes stating it the right trade.
- **Not one `cast` was added, and the `Any` count went from 78 to single figures.** What survives
  is where data genuinely arrives untyped: `json.loads` and `response.json()`. The two helpers that
  are `**`-unpacked into snapshots became TypedDicts, because `dict[str, object]` will not unpack
  into a typed constructor at all and `dict[str, Any]` unpacks into anything, which is the same as
  not checking it.
- **One `Any` was added deliberately, in `discord_bot/slash.py`.** `app_commands.Command` takes the
  object a command is bound to, and discord.py bounds that to `Group | Cog`. Every command here is
  a plain module-level function bound to neither, so there is nothing truthful to put in the slot:
  `Group` claims a binding that does not exist and `object` does not satisfy the bound. Said once
  in an alias rather than seventeen times across the command modules.
- **The gate went on before the tree was clean, which is the point.** Both tools carry a list of
  the files that still fail. A file leaves it when it is fixed and does not go back, and anything
  not on the list is checked from the moment it is written. Waiting until everything passed would
  have meant a long branch during which nothing was enforced at all.
- **A pyright behaviour worth writing down, because it is not in the documentation.** An execution
  environment honours per-rule overrides but silently ignores `typeCheckingMode`, so holding the
  tests to standard while the source is strict means naming the eleven rules strict adds. That list
  was derived by running the tree at both levels and taking the difference rather than read off a
  page.
- Still to do, and said rather than hidden: `discord_bot/threads.py`, the container, and the two
  workflow modules are the bulk of what is left in the source, and the tests have had none of this
  yet beyond the sessionmaker fill-in. The commands still take `discord.Interaction` rather than a
  narrow protocol, which is what stops the fakes satisfying them without a cast.


## Putting somebody on an item, from Discord

- **`/assign` and `/unassign` put a person on the item whose thread you are in, and GitHub agrees.**
  Run with no link, the way the `/set_*` commands are, and take one argument: who. Closes #106.
- **One command, two things, because GitHub keeps them apart and you should not have to.** A pull
  request gets a review request. An issue gets an assignee, since an issue has no reviewers at all.
  The reply says which of the two it did, because calling an assignment a review would teach
  somebody the wrong thing about their own repository.
- **It writes to GitHub and does nothing else, and that absence is the design.** GitHub sends the
  change straight back as a `review_requested` or an `assigned` delivery, and the mirror that has
  always been there rewrites the block's people line and posts the ping, with the claim making sure
  that happens once. A line from the command as well would be the second copy of it, and racing the
  delivery to get in first would buy nothing at all.
- **A 422 is now told apart from GitHub being unreachable.** The review endpoint answers one for
  every ordinary mistake: not a collaborator, the pull request's own author, somebody already
  asked. All of those fell into the catch-all and read as "GitHub could not be reached", which is
  wrong twice over, because every caller then treats it as worth retrying and retrying a refusal
  never changes it. `GitHubRefusedError` carries GitHub's own sentence, which names the reason
  better than anything kept here could.
- **Two of those refusals are made before GitHub is asked**, in a module that talks to nothing. Not
  to save the call: GitHub's words for the author case name the endpoint and the collaborator rule,
  which is true and is not what somebody in a Discord thread needed to be told.
- **The assignee endpoint needed the opposite treatment, because it does not refuse at all.** GitHub
  documents that it drops anyone without push access and answers as though it had done what was
  asked. So the issue path asks first whether the account can be assigned, and a command that
  reported success for nothing having happened is the thing that stops.
- **`user_links` gained the direction it never had.** Every read of it went from a GitHub login to a
  Discord account, because that is what rendering a mention needs. Writing to GitHub starts from the
  other end. No migration: the columns were there and the unique constraint on the guild and the
  Discord account is the index that serves it.
- **It cannot check what the other direction checks, and that is worth knowing.** `resolve_many` has
  the account id off the payload to hold the stored one against, so a login that has changed hands
  is caught. This has no second id to compare with, so it answers with the claim as it was made. A
  stale link asks the wrong person for a review; it cannot put somebody on an item who had no
  business being there, because GitHub still applies its own rules.


## Assignees, and the vocabulary that makes room for them

- **`/assign` now means assignee, and `/request_review` means reviewer.** A pull request keeps both
  lists and one person can be on both, so the two needed separate commands. Closes #105.
- **`/assign` used to work out which list from the kind of item.** A pull request meant a reviewer,
  an issue meant an assignee, and it read well right up until somebody wanted to assign a pull
  request, which it made unsayable. Issues #105 and #106 were a pair all along: one is reviewers,
  which only a pull request has, and the other is assignees, which both have.
- **An issue asked for a review is refused and told which command to use**, rather than being left
  to GitHub, whose answer for that endpoint is a 404 nobody can act on.
- **The mirror side needed nothing at all.** Pull request snapshots have always carried
  `assignees`, `pull_request.assigned` has always been accepted, those rows have always been
  stored under `ASSIGNEE`, and the block has always rendered the line, because it is unconditional
  and only the reviewers line is behind a flag. The whole of this was the Discord vocabulary and
  one notification gap.
- **That gap: nothing has ever told somebody they were assigned to a pull request.** The reviewer
  notifiers were on the pull request sync and the assignee one was on the issue sync alone. The
  block names them, and every block after the first is an edit, which Discord does not notify. So
  assigning somebody reached them nowhere.
- **Switching that on without a migration would have been a mass notification.** The policy has
  written an `ASSIGNEE` row for every pull request since it was written and nothing ever claimed
  one, so every one of them has an empty `notified_at`, and that emptiness is the whole of what
  `claim_notifications` asks about. The next delivery on each open pull request would have pinged
  everybody assigned to it, about work they were given months ago.
- **So migration `0021` stamps the rows that predate the notifier**, and only the ones on pull
  requests. A null on an issue is a ping genuinely still owed, because that sync has carried the
  notifier all along and clears the stamp whenever a post fails. The statement is lifted to a
  module constant so the test runs the one the migration runs, rather than a copy kept in step by
  hand: stamping one row too many silences somebody, and one too few is the storm.
- **Its downgrade does nothing, deliberately.** Clearing the stamps cannot tell a row this
  migration wrote from one the notifier has legitimately claimed since, so it would empty both and
  re-create the exact problem the upgrade exists to prevent.
- **The two-notifier seam became a list.** A pull request now tells three different people three
  different things off three different tables, and `_Both` was pair-shaped. It is a tuple now, for
  the same reason it existed at all: so a fourth needs no change to the sync service.
- **A consequence found by the suite rather than by reasoning, and worth knowing.** Giving pull
  request assignees a notifier means their rows now carry a `notified_at`, and that stamp is what
  `_already_told_and_newer` reads: it refuses to let a payload that is not strictly newer delete a
  row somebody has already been pinged from. So an assignee added and removed inside the same
  second now stays on the item until the next event says otherwise, where before they went straight
  off. That is the trade the rule was written to make, and issue assignees have made it all along;
  this is pull requests catching up rather than anything new. It surfaced as a test that had never
  needed a later timestamp and suddenly did.
- Deliberately not renamed: `unrequest_review` is an ugly word. It is GitHub's verb rather than a
  better one, and `/add_reviewer` and `/remove_reviewer` were the alternative.


## Labels that are not a workflow move

- **`/label` and `/unlabel` put an ordinary label on an item.** `good first issue`, `bug`,
  `documentation`: the tags the eight `/set_*` commands were never for. Closes #104.
- **Almost none of this was new.** `format_label_change` already had the branch that renders a
  plain tag, `_apply` was already generic over a label change, and the `labeled` echo already
  posts the line. The command writes to GitHub and says nothing in the thread, the same shape the
  assignee commands take.
- **What is new is saying no, in two directions, and both prevent a silent failure.**
- **A name this bot owns is refused.** The five statuses and everything `parse_priority` reads,
  each refusal naming the command that owns it. A status written this way would leave the block
  showing one status while carrying the label of another, because nothing on the webhook path
  reads a status back onto the stored column; the thread would announce a status that never moved.
  Priority fails the other way and is worse for it, because `parse_priority` does feed the stored
  column, so `critical` would change an item's priority from a command that never mentioned it.
- **The reserved set is wider than the eight names written down**, and deliberately so: it is
  built from the two classifiers the rest of the module reads with, so it cannot drift from them.
  That means `urgent`, `minor`, `moderate` and every `p:`/`prio-` form are reserved as well.
- **A name the repository does not have is refused too.** GitHub creates a label it has never seen
  rather than refusing, which is what lets the workflow commands work on a repository nobody
  prepared, and is exactly wrong for a name somebody typed: one slip would add a label to the
  repository for good and nothing here can list or delete one.
- **The repository's own spelling is what gets written.** GitHub matches a label name without
  regard to case, so `/label BUG` on a repository holding `bug` would otherwise re-attach what was
  already there while the block, comparing case-folded, saw nothing change, and the reply would
  report something that did not happen.
- **The first autocomplete in this project**, and it is a convenience rather than a guard:
  discord.py documents that its choices are suggestions somebody may ignore and type past. So the
  service checks independently. The list is cached a repository at a time, because a picker is
  asked on every keystroke and Discord allows it about three seconds.
- **A bug fixed on the way past.** `add_label` and `remove_label` interpolated the owner and
  repository name into the path unescaped. They were the last two sites doing so, and
  `_repository`'s own docstring already claimed in the past tense that the difference had been
  closed. It had not.
- Deliberately not fixed, and found while reading: `priority_change` removes every spelling
  `parse_priority` accepts, so a repository using `critical` or `minor` as an ordinary triage
  label loses it on the next `/set_*_priority`, with no line saying so. That predates this and
  fixing it is a decision about whether the parser should be that permissive. The new refusal at
  least surfaces the clash rather than leaving it silent.


## A conversation in a thread, published to the item

- **`/log_conversation` and `/stop_conversation` publish what is said in a thread to the item's
  GitHub comments.** Pull requests and issues both. Closes #103.
- **This is the first thing here that reads Discord.** Everything until now ran one way: a webhook
  arrives, a thread is written to. `ShannonBot` listened to six gateway events and none of them
  was about messages, and the thread gateway is write-only by construction with the reason in its
  docstring. So there was nothing to build on and the whole read path is new.
- **It costs a privileged intent, and that is the highest-consequence line in the change.**
  Message content is a Developer Portal checkbox, and without it every message arrives with its
  text empty, so there is no way around it. Behind `SHANNON_CAPTURE_DISCORD_MESSAGES`, which
  defaults off, because a process refused an intent it asked for does not start: the webhook
  mirror, the delivery worker and the board poller would all go with it. Tick the box, then set
  the flag. Until both are done the command refuses with a sentence saying so. Unlike `members`,
  which was removed for its cost, it does not turn on guild chunking, so READY is not delayed and
  the worker's wait on it is unchanged. There is a test that says so.
- **The echo had to be refused rather than used, which is the opposite of every other command.**
  `/assign`, `/label` and the rest write to GitHub and post nothing, because GitHub sends the
  change straight back and the ordinary mirror is what says so in the thread. A transcript is made
  out of a thread, so mirroring its comment back would replay the whole conversation into the
  thread it came from, under this bot's name, a minute late.
- **What recognises it is a marker at the front of the body.** `<!-- shannon-transcript -->`.
  Two better-looking options were tried and dropped. Pre-claiming the comment id in
  `mirrored_notes` needs the id back, which means a body-returning sibling for the most carefully
  documented method in the GitHub client, and it records the claim after the act, which that table
  says at length not to do; it would also put two opposite meanings in one table, in a place whose
  own log line tells an operator to delete rows to have a comment posted again. Checking the
  author against the App's own login is raceless and correct, but the only self-identifying call
  in the project returns an empty string on failure by design, and a silent no-op there duplicates
  every transcript. The marker needs no identity, no network call and no state, and it reuses the
  `worth_posting` seam the comments mirror already had and never used. Because no id is needed,
  `_send` is not touched.
  The match is anchored to the start, so a GitHub quote reply, which copies a body verbatim behind
  `> `, is still mirrored. There is a test for that, because getting it wrong drops comments real
  people wrote and nothing would say so.
- **Which threads are armed is an in-memory set, and it has to be.** `on_message` fires for every
  message in every channel of every server. The check is synchronous and first, so a message
  nobody asked for costs one set lookup: an async answer would allocate a coroutine per message in
  the server, and a database answer would scan `tracked_items`, whose thread column carries no
  index on purpose and whose index migration `0004` deliberately dropped.
- **Commit, then change the set, in both directions.** Clearing the set first looks safer since it
  cannot fail. It is the worse order: a commit that then failed would leave the row open and the
  set clear, and the next restart would reload that row and quietly resume publishing what people
  said after they had been told it had stopped.
- **The notice is a precondition, not a courtesy.** `/log_conversation` posts a visible line into
  the thread before anything is armed, and a thread that refuses it is not logged. The ephemeral
  reply is seen by one person and that is the person who already knows. `muted_members` exists so
  somebody can decline a ping; publishing their words into a public repository is a larger
  imposition than a ping.
- **Messages are buffered in a table rather than in memory.** GitHub can be down, and an in-memory
  buffer facing a failed write either grows without bound or drops the batch, which loses part of
  a conversation with nothing saying so. Two tables, because the fact that a thread is logging has
  to survive a restart even when nothing has been said in it yet. The flush claim sits on the
  conversation rather than on every row, so one row is updated per batch and one flush at a time
  becomes a property of the schema.
- **One window cannot be closed, and it was chosen rather than missed.** A process that dies
  between GitHub accepting the comment and the rows being deleted publishes that batch again once
  the claim reads as abandoned. A duplicate comment is visible and a person can delete it; a
  transcript silently missing a chunk defeats the point of keeping the rows. There is a test
  pinning the duplicate as documented behaviour so nobody quietly turns it into loss. Reading the
  comments back before republishing would close it, and is not worth a paginated client method and
  a recovery path for a window measured in milliseconds.
- **Edits are ignored, deletions are honoured while pending.** An edit reflected only while the
  message is still waiting would land or not depending on whether the quiet gap happened to
  elapse, which is timing nobody can see. Deleting something before it goes out is a rule somebody
  can hold in their head. The notice says both.
- **Text going out is neutralised the way `safe_text` neutralises text coming in**, and the
  hazards are different in that direction: a mention subscribes an account to the item, a `#40`
  writes a line into another item's timeline, and an unterminated `<!--` hides everybody else's
  words. An unbalanced code fence is closed rather than broken, so pasted code still renders. A
  full GitHub URL is deliberately left alone: sharing a link is the point, and it does
  cross-reference.
- **Attribution is a link, not an `@handle`.** Somebody `/link` knows shows as a link to their
  profile, which notifies nobody, and the bare login is the link text because an `@` inside the
  brackets is read by GitHub's mention parser even though the rendered link shows no mention.
- **Found on the way and fixed:** a claim whose messages were all deleted in Discord before
  anybody finished it left a conversation the pending query could not see, because that query
  joins against rows which were no longer there, so the claim stood until the next message arrived
  and cost that message the whole retry window. Cleared at the start of each pass now.
- **The flusher is reported by `/health` without counting towards it**, the way the board poller
  is and for the same reason: nothing halts the process when it dies, so without a line there it
  would go with one log entry while what people said piled up in a table for ever. Not counted,
  because capture carries on into the table and the next working process publishes it.
- **The seam for later.** The issue asks for a third command that picks individual messages, and
  it is not built. The line is the currency rather than the buffer: `TranscriptLine` and `render`
  know nothing about tables, and the publisher takes the `FoundItem` every in-thread command
  already has rather than a conversation id, so it works in a thread with no open conversation.
  That command should add a module, a `fetch_message` on the gateway and a helper, and touch none
  of the capture rules, the flusher, the schema or the suppressor.
- Known and not fixed: there is no way for one person in a thread to opt out of being
  transcribed, and `muted_members` is the wrong table to reuse for one, since it means "do not
  ring me" rather than "do not publish me". Relocating an item also leaves a conversation armed
  against the old thread until that thread is deleted. Both are in the README.
- **No new App permission.** `Issues: Read and write` already covers posting a comment, and it is
  what the label and assignee writes have always relied on.

## What CI made of it, and who gets rung

- **A pull request's thread now says what CI did, and rings somebody about it.** Reviewers when it
  passes, the author and the assignees when it does not. Closes #112.
- **A new webhook event, which is a sixteen-step path in this project.** `check_suite.completed`
  had to reach `SUPPORTED_EVENTS` before `EventRouter.register` would accept a handler for it, and
  until it did the endpoint answered every one of them 200 `ignored` without writing a row. The
  second largest increase in queue volume after `synchronize`, and larger in one respect: it fires
  for a push to any branch running CI, not only one with a pull request open.
- **Three lists where the issue asked for two, and this repository's own CI is the evidence.**
  `Publish` comes back `skipped` on every pull request. Folded in with the failures it would report
  a broken build on every green one and ring the author instead of the reviewers. So `success` is a
  pass, `failure`/`timed_out`/`action_required` is a break, and everything else is counted without
  being either.
- **That same fact decides what "all jobs are successful" means.** Read strictly it is
  `succeeded == total`, which here is never true, so the green half of the feature would never have
  fired once. A job that did not run cannot have failed, so a suite with no failures passes; one
  success is still required, or a suite where everything skipped would read as a pass.
- **The suite is the trigger and the commit is the subject.** A check suite belongs to one app, so
  a repository running GitHub Actions beside anything else has several finishing at different
  moments. Each completion re-reads every check on the commit and says nothing unless they have all
  finished, so what gets reported is the whole answer rather than one app's share of it.
- **Nothing here touches `item_assignments.notified_at`, and that is what avoids a migration.**
  That column answers whether somebody has been told they are ON an item, once, for the life of the
  row. A CI ping recurs. Worse, `PullRequestPolicy.assignments` has written an `AUTHOR` row for
  every pull request since it shipped and nothing has ever claimed one, so switching a notifier on
  over that backlog is exactly the incident migration `0021` was written for. The claim in
  `mirrored_notes` carries the idempotency instead, and no table or column changed.
- **The claim key is the number of runs and the largest run id.** The largest alone is enough for
  one provider, because re-running rotates the ids. It is a second provider that breaks it: run ids
  are handed out when a run is CREATED, so one whose runs were made earlier and finish later leaves
  the largest exactly where it was, finds the claim taken, and is never announced at all. The count
  moves when the largest does not. There is a test that fails without it.
- **A superseded run is not a broken one, and neither obvious guard works.** `cancel-in-progress`
  stops the previous run on a new push and it completes as `cancelled` with its finished jobs still
  reading `success`, so "every run was cancelled" never fires. The suite's own conclusion is worse
  than useless: GitHub takes the worst of its runs and `cancelled` outranks `failure`, so that test
  would swallow a real break. The guard is exact instead, comparing the suite's commit against the
  pull request's current head, which needed `head_sha` on the snapshot.
- **Pull requests from forks are not supported, and the obvious fix would have been a bug.** A
  fork's suite carries no pull request, and so does every push to the default branch. The tempting
  fallback is `GET /commits/{sha}/pulls`, and against the live API that endpoint answers with the
  pull request the commit was MERGED by. CI runs on every push to `main` here, so every merge would
  have resolved to the pull request just merged, posted into its archived thread, reopened it, and
  rung everybody who reviewed it.
- **Links on failures only, which the issue asked for on both.** A link line runs about a hundred
  and eighty characters against a budget of two thousand, so thirty successful jobs would be five
  thousand and `fit` would be choosing which failures a reader sees. Failures get a line and a log
  link each; successes are names on one line that survives or goes whole.
- **The people go on line two, above every list.** An allow-list permits a notification and the
  `<@id>` text delivers one, and `fit` drops whole lines from the end, so a message trimmed to its
  headline has to still carry the people it was sent to ring. There is a test that makes the lists
  enormous and checks the mention survives.
- **`ClaimedLine` gained an allow-list.** It is the first claimed line that has to ring anybody.
  The default leaves every existing caller unchanged, and it does not let one ping by accident:
  `_person` is still the only thing that builds a mention and still needs a map to look one up in,
  so a renderer handed none cannot name anybody whatever the allow-list permits.
- **A draft posts its results and rings nobody.** GitHub runs CI on one like any other pull
  request. Both halves are said: no mentions map, so no mention can be built, and an empty
  allow-list, so nothing could ring even if one were.
- **A new App permission, and granting one is not free.** `Checks: Read`. Adding a permission to an
  installed App suspends its event delivery until somebody accepts the change, and until they do no
  suite arrives at all and the feature is indistinguishable from a broken one. The README says so,
  and the first suite that does land logs a line, so "did the permission go through" has an answer.
- **The README's webhook event list is now checked against the code.** It had been uncovered prose
  since it was written, it is the list an operator ticks boxes from, and a stale one is a feature
  that silently never fires.
- **Also fixed:** the README still claimed no privileged intent was needed, which #103 made untrue
  for a deployment that turns message capture on.
- Known and not fixed: if two providers' deliveries both read the checks before the other's
  completion is visible, neither announces and nobody is told. A silent miss rather than a double
  post, and the skip logs the commit and what was still running so it can be seen.

## What the bot looks like

- **Every message this bot sends is now a Discord component rather than a markdown string.**
  A coloured bar down the side, the author's avatar beside the top of the block, a rule where a
  blockquote used to be, and a button to GitHub. Closes #116 and #113.
- **A panel, and the view it becomes.** `shannon/discord_bot/panels.py` holds a `Panel`: an
  ordered tuple of blocks of text, plus an accent, a picture and a link. It imports no discord.
  `shannon/discord_bot/layout.py` is the only module in the project that imports `discord.ui`,
  and it turns one into a `LayoutView`. That split is what keeps the seventeen renderers pure and
  testable with no UI library behind them, which is what they were when they returned strings.
- **The law the whole migration rests on.** The text displays in the view `layout` builds are
  exactly the panel's block texts, in the panel's order; grouping, rules, the bar, the picture and
  the button add structure and never words. That is what makes `Panel.text` a projection rather
  than a second renderer, and `Panel.text` is what kept roughly seven hundred content-string
  assertions alive through the move. A Hypothesis property asserts it over generated panels, and
  it caught a real bug on its first run: a panel with two headings rendered the first one twice.
- **The thread fake runs the real adapter on every call.** Recording `panel.text` and nothing else
  would have left the riskiest new code in the project unexecuted by three thousand tests. Instead
  `create`, `update` and `post` build the view for real, check the budget and the component count,
  assert the law, throw the view away and record the words. It costs nothing, because the adapter
  is pure and offline, and it turns the existing suite into an adapter fuzzer.
- **A view holds four thousand display characters against the two thousand a message gets**, so
  `PANEL_BUDGET` is 3900 and `Panel.trimmed()` drops whole blocks from the end before trimming
  the survivor. That is `fit`'s line rule one level up, and it replaces `_with_the_description`'s
  whole-or-nothing arithmetic: the description and the footnote sit after the fields, so the
  fields are structurally the last thing to give way rather than by a length calculation.
- **`quote()` is gone and `> ` with it.** That is issue #113 exactly. Descriptions, comment
  bodies, review bodies and commit messages are `clipped` and put in a block of their own under a
  separator, which is what the markers were doing badly. Nothing about safety changed: the cut is
  still taken before the escaping, `as_prose` still flattens GitHub markdown, `as_plain_text`
  still neutralises all four of its cases and `defuse_mentions` still runs. The escaping was
  always what stopped a comment restyling a thread; the markers were decoration.
- **The accent is optional and `None` is load-bearing.** It does not mean "no colour picked", it
  means this is not a card and goes out as ordinary text. Four things stay that way deliberately:
  the two relocation signposts, the note about commits that were not announced, and the line
  saying a transcript could not be published. Each is quieter than the heading beside it on
  purpose, and a coloured card there shouts over the thing it is pointing at.
- **The colours are GitHub's own, in Primer's dark-mode values**, because Discord draws that bar
  on a dark background for most readers. Open green, draft grey, merged purple, closed red, CI
  pass green, CI fail red, priority red/amber/green, somebody-said blue. A closed issue is red
  whether or not it was closed as completed: GitHub draws "not planned" grey and `IssueSnapshot`
  does not carry `state_reason`, so the distinction cannot be made here.
- **The picture hangs off whatever a panel opens with**, not off its heading. The item block
  has no heading, because its eleven rows are one block so that they read as a table rather
  than as eleven rules, and a rule against kind would have dropped the author's face from the
  one message that has one.
- **One text display per block, never one per line.** The widest panel this project can build is
  under twenty components against Discord's ceiling of forty, which makes the ceiling structurally
  unreachable. Proved by a test rather than guarded at runtime, because a branch nothing can take
  and a coverage floor of a hundred per cent do not mix.
- **`Actor` gained `avatar_url`**, accepted only when it is a string starting `https://`. Not
  fussiness: Discord refuses the WHOLE message over a media URL it cannot parse, so an item whose
  avatar arrived malformed would have no block at all rather than a block with no picture. The
  button's URL is guarded the same way, and the `**GitHub Link:**` row carries the address either
  way.
- **Command replies say how it went before they are read.** A refusal is a card with a bar:
  amber for the ones that come right on their own, red for the ones somebody has to act on. The
  words are unchanged and no call site moved. The answers with more than one part to them are
  green. The one-sentence replies stay plain strings, because a bar drawn round one sentence is
  louder than the sentence and says nothing more.
- **Commit 5 of this work is the only irreversible one in the project.** Once Discord has seen a
  message with the components flag, that flag can never be taken off it. Reverting the item block
  would leave the old writer sending `content` to a V2 message, Discord answering 400, the worker
  retrying for two hours and giving up, and every mirrored item's block frozen for ever while its
  thread carried on receiving lines. **Rollback here is roll-forward only.**
- **Link previews stop.** A components message carries no embeds, so the automatic preview that
  used to appear under a bare GitHub URL is gone. Probably an improvement and still a visible
  change nobody asked for, which is why it is written down.
- **Three things to check in a real server rather than assume.** Whether `allowed_mentions` gates
  a mention written inside a text display. The documentation does not say, the whole muting
  feature rests on it, and if it does not then a muted member gets rung while every test still
  passes. Whether a forum channel's list preview survives a components starter message, which is
  drawn from content the message no longer has. And what the block looks like on a phone.

## The same tree, tested twice

- **A merge to main no longer re-runs the checks the pull request just ran.** Closes #120. Nor
  does a version tag pushed at a commit already on main. Between them that was fourteen jobs on a
  release day, every one of which had already answered: the suite on three Python versions, an
  image build with a smoke test, lint, two type checkers and a secret scan over the whole history.
- **The commit cannot be matched, so the tree is.** This repository merges with a merge commit, so
  the commit that lands on main has never existed before and nothing can look up the run that
  tested it. The tree can: `refs/pull/N/merge` had exactly that tree when it went green, and a
  version tag is a new ref on a commit main has already tested. `fkirc/skip-duplicate-actions`
  looks that tree hash up in this workflow's own run history. The lock file is in the tree, so
  "same tree" really does mean same inputs rather than same source.
- **It will not fire on every merge, and that is right.** GitHub recomputes the merge ref when
  main moves and does not re-run the pull request, so a merge that happens after main moved lands
  a tree nothing has tested. Those still run in full, because the combination is new. This removes
  most of the duplication rather than all of it. If it turns out to fire rarely, the answer is the
  "require branches to be up to date before merging" setting and not more workflow code.
- **Three jobs are skippable and one is not.** Lint, the matrix and the image build read the tree
  and nothing else. The audit does not: `pip-audit` asks what is known today, against a database
  that moves on a day nobody pushed anything, and `gitleaks` reads the whole history. A tree that
  was clean last week is not evidence that it is clean now. So the audit runs on every push to
  main and every tag, duplicate or not.
- **The trap this walked up to, which is the whole of the risk.** A job in `needs` that is SKIPPED
  skips the job that needs it, and `publish` needed all four. Gating the three the obvious way
  would have published no image for any merge commit, `deploy.sh` would have refused to deploy
  main for ever because there is no `sha-<commit>` in the registry, and the hourly `Deployed`
  issue would have said CI was green and sent somebody to run that deploy. A run whose jobs merely
  skipped still concludes `success`, so the monitor would have been confidently wrong. `publish`
  now asks whether anything FAILED rather than whether everything succeeded, which is the question
  the required check already asks, so the image is published exactly when `CI` is green. That
  rests on the audit running unconditionally, and the comment on both jobs says so.
- **Every gate is fail-open.** `!cancelled()` rather than a plain comparison, because an `if`
  holding no status-check function has an implicit `success()` added to it, which would make a
  duplicate check that broke skip the jobs instead of running them. `!=` rather than `== 'false'`
  for the same reason: a failed gate leaves the output an empty string. A broken optimiser costs a
  rebuild; it must not cost a check that nobody ran. The gate is in the required check's `needs`
  as well, so a broken one is red rather than quiet.
- **`if: >-` is not formatting.** A plain scalar beginning `!` is a YAML tag indicator, so
  `if: !cancelled() && ...` is a parse error rather than a condition. The folded block was already
  the house style on `publish` and is now the style on all four.
- **Pull requests are never skipped**, by adding them to the action's `do_not_skip` list. A pull
  request is where somebody is waiting to read the result, and the work this issue is about is
  duplicated after the merge rather than before it. `workflow_dispatch` stays on that list too,
  which makes a manual run the way to force everything to run again on any ref, publishing
  nothing. "Re-run all jobs" is not that escape hatch: a re-run carries the same event and finds
  the same green predecessor.
- **Nothing new cancels anything.** `cancel_others` is off. The concurrency block already decides
  what gets cancelled and leaves main alone on purpose, and a second mechanism reaching a run on
  main would take the image publish with it.
- **No path filtering.** Skipping the image build on a documentation change is a different claim
  with a different way of being wrong: a docs-only filter that quietly includes `uv.lock` or the
  `Dockerfile` skips the smoke test on a change that needed it. This one is only about work
  already done.
- **The permission is `actions: read`, which is less than the action asks for.** Its README says
  `actions: write`, which is what cancelling other runs needs, and that is off. A permissions
  block sets every scope it does not name to none, so `contents: read` is repeated rather than
  inherited; `deployed.yml` carries the same warning after the same surprise.
- Nothing in the bot changed. A check suite carrying no pull requests is dropped before it reaches
  Discord, and GitHub leaves that array empty for a push to the default branch and for a tag, so
  neither of the runs this affects ever reached a thread.


## A tag in the thread reaches the account

- **Tagging somebody in a logged thread now tags them on GitHub.** Closes #121. A `<@123>` was
  turned into `@DisplayName` by discord.py's `clean_content` before anything of ours saw the
  message, and the id, which is the only thing `/link` knows a person by, was gone by the time the
  comment was rendered. Capture does that transform itself now and keeps the id.
- **The live bug it closes, coming the other way, is the worse of the two.** `@DisplayName` reached
  GitHub intact, and GitHub reads an `@` at a word boundary as a mention, so anybody whose Discord
  name happened to match a login was silently subscribing a stranger to the item. An unlinked
  person is published with a zero-width space inside the name: it reads as their name and rings
  nobody.
- **`message.mentions` is the authority and the text is only a pointer into it.** Discord builds
  that list itself, so an id written in a message that Discord did not read as a mention is left as
  `@deleted-user`. That is also what makes the token pointless to forge: typing `<@123>` IS
  mentioning 123 and rings them on Discord too, so there is nothing to be had by typing it rather
  than clicking a name. The equivalence holds only for Discord's own syntax, which is why nothing
  invented goes in the token: a shape Discord does not parse would ping on GitHub having pinged
  nobody here.
- **The mention is built outside the text it goes into.** The render neutralises what somebody
  typed in fragments and drops the mention between them, so no amount of typing produces a live
  `@login` and no neutralising takes one apart. Searching the finished comment for a display name
  was the obvious alternative and is the one that cannot be made safe: display names hold regex
  characters and spaces, collide with each other, sit inside ordinary words, and cannot be told
  apart from somebody quoting a name. A Hypothesis property asserts the whole claim over generated
  text, which is that every live `@` in a published message is one the renderer was handed.
- **Ten accounts per comment**, the limit the comment mirror already uses and for the argument it
  already makes, counted across the whole comment because that is what GitHub notifies from. A name
  written in ten messages is one notification. Past the limit people are named and not rung, which
  is what somebody who never ran `/link` already gets.
- **The author's line is still a link and never an `@`.** Being recorded as having spoken is not a
  request to be notified, and a forty-line transcript would otherwise subscribe every speaker to
  the item. Tagging somebody is the opposite of that. Two different questions, two answers.
- **`/mentions off` deliberately does not reach this.** It governs what this bot's Discord messages
  may ring, and it is documented and tested as exactly that. A GitHub notification is GitHub's to
  send, about somebody else's words, under settings that are also GitHub's.
- **`logged_messages` gains a `mentions` column**, revision `0023`: who each message tagged, by
  Discord id, with the name each had when it was said. On the row rather than in a table of its own
  because it has no life of its own, and no backfill because rows written before it are messages
  whose ids `clean_content` had already destroyed.
- **The flush stopped asking one query per line.** Authors and tags are the same question of the
  same table in the same server, so they are asked together, once per batch. Forty lines was forty
  queries for the authors alone and would have become several hundred.
- **A hole in `/link`'s validation, found on the way.** `is_login` anchored with `^` and `$`, and
  `$` also matches before a trailing newline, so it called `alice\n` a login. The same rule was
  spelled correctly a file away with `\A` and `\Z`, which is what the two consolidated on.
- **Roles and channels are unchanged.** They still publish as their names and notify nobody. Issue
  #121 is about people, and a team mention on GitHub reaches everybody in the team, which is a
  bigger blast radius than anybody asked for.


## The description reads the way it was written

- **A description keeps its formatting now.** Closes #125. Bold, italics, strikethrough, spoilers,
  inline code, code blocks, lists and blockquotes all survive into the card. They used to arrive
  backslashed, because every scrap of GitHub text went through the same escaping, so an item opened
  with a bulleted list of bold names read as a wall of punctuation.
- **`as_plain_text` did not change, and could not.** It is what stops a pull request title
  restyling the eleven matched pairs the block is built out of, and it closed two holes in
  discord.py's escaper that took real work to find. The description simply stopped calling it.
  `shannon/discord_bot/rich_text.py` is the one place in the project that lets GitHub markup
  through, it is for the description block and nothing else, and its docstring says so. The names
  are meant to be read together: `as_plain_text` and `as_rich_text`.
- **That is also how the greedy link alternative stopped mattering.** `escape_markdown` matches
  `[text](url)` as one span, greedily, so on a line carrying a link it runs to the last parenthesis
  and ships everything between unescaped. `safe_text` defeats it by breaking the bracket off the
  parenthesis. The description does not call `escape_markdown` at all, so there is nothing to
  defeat, and the title path keeps both the rule and the tests that prove it.
- **Links say where they go.** A link to `github.com` or to the host GitHub serves user content
  from renders as an ordinary masked link. A link anywhere else keeps its words and gains its host,
  so `[click here](https://evil.example/x)` reads `click here (evil.example)`. Nothing is silently
  blocked and nothing is silently masked, which is the only pair worth having: anybody who can open
  an issue writes a description, and a masked link is the one piece of markdown where what a reader
  sees and where they are taken are different strings. A `javascript:` URL is not a link at all and
  the characters are shown as typed. `github.com.evil.example` is not GitHub, which is why the rule
  matches the whole host or a dot and the whole host rather than a suffix.
- **The host is shown in punycode.** One spelled with a Cyrillic letter renders as `github.com` and
  is not. Naming a host is only worth doing if a reader can trust their eyes about it. One `idna`
  refuses is shown as written instead, which is a narrower case than it sounds: the codec waves
  through any ASCII label that fits in sixty-three characters without applying the rules that
  would refuse an underscore, so it takes a longer label than that to get there.
- **Pictures are shown as pictures.** Closes #126. Discord renders no inline image anywhere, so
  `![a screenshot](...)` left a line of URL where a reader expected a picture. Up to four now come
  out of the text and into a real media gallery under the description, and the alt text stays where
  the image was so the sentence around it still reads.
- **Only what GitHub itself serves is fetched.** Discord fetches a gallery's media before it will
  accept the message, so an address in an issue body is an address a stranger chooses for this bot,
  and one that does not resolve does not cost the card a picture, it costs the item its whole
  block. That is the rule `mapping._avatar` already applies to an avatar, applied to the one URL in
  the system somebody else picks. Private repositories show no pictures for the same reason: theirs
  sit behind a signed URL Discord cannot follow, and a repository whose visibility GitHub did not
  state shows none either, because not saying is not evidence.
- **An HTML `<img>` tag is not lifted**, only markdown. GitHub accepts both and people use the
  first for sizing. Written down rather than left to be discovered.
- **The markers are balanced anyway.** An odd `**` is closed and an open code fence is closed
  before the text is sent. Each text display is drawn on its own, so this should not be necessary;
  it is two lines, the whole card is matched `**Label:** value` pairs, and that is not a layout to
  bet on a renderer behaving the way the documentation implies.
- **Headings still go, and `-#` is now broken apart.** A card built out of labels has one voice
  already. `-#` is Discord's small grey subtext and is how every footnote this bot writes is
  written, so a description able to produce one could put words in the bot's mouth inside the bot's
  own card. It was dead before this only by accident, because the old escaping backslashed a
  line-leading dash. That is the rule here most easily left out, and it has its own test.
- **The pictures come out before the seven-hundred-character cut, and that ordering is the
  feature.** A bug report whose screenshots all sit past character seven hundred is an ordinary bug
  report, and cutting first would show none of them. It also stops a hundred characters of opaque
  URL being spent from a budget meant to hold words.
- **The forgery test was replaced rather than weakened.** It asserted that a description could not
  contain `**Status:** DONE` at all, on the grounds that the block is read by eye as `**Label:**
  value` rows and a description sat inside it. That stopped being true at issue #116: the rows are
  one component and the description is another, with a rule between them and its own label above.
  What must stay impossible is a forged row landing AMONG the rows, and the replacement asserts
  that on the panel's blocks, which is structural rather than a matter of escaping.
- **`as_prose` is gone.** Its two distinctive rules, bullets rewritten to a mark and quote markers
  stripped, existed only because of the escaping that followed them: a dash was rewritten because
  Discord's escaper put a backslash in front of one. With nothing escaping a description, a dash is
  a list and a `>` is a quote, which is what both were on GitHub.
- **A gallery adds no words and costs no budget.** `content_length` counts text displays and a
  gallery is not one, so `Panel.length()` is unchanged and the law the layout keeps is unchanged:
  the text displays in a view are exactly the panel's block texts, in order. The Hypothesis
  property now generates panels carrying pictures, which is the only honest way to say so.
- Three things to check in a real server. Whether a masked link renders in a text display at all,
  which if it does not is one line to fix by sending every link down the naming branch. What
  Discord does with a gallery URL it cannot fetch, which decides whether the public-repository gate
  is load-bearing or merely cautious. And how four pictures lay out under a card on a phone.

## A login is a label, and GitHub hands a freed one back out

- **`/assign` refused a collaborator who had every access there is.** Closes #133. He was a direct
  collaborator with write access on a public repository, linked and verified, and he was told he
  had no access to the repository. The name stored for him was one GitHub had reassigned since
  somebody ran `/link`, so the question actually asked was about nobody, and the answer to that
  was reported as an answer about him.
- **The id was in the row the whole time.** `user_links.github_user_id` exists because "GitHub
  frees a name the moment it is renamed or deleted and lets anybody take it", and `login_for` read
  past it every time. Its docstring said there was no second id to hold the stored one against;
  there was, one column over. The only thing missing was somewhere to hold it against, and GitHub
  will say what an account is called now if you ask it by id.
- **So the rename is followed rather than reported.** `account_for` answers with both halves,
  `UserLinkStore.follow_rename` takes the name GitHub is using, and the command carries on and
  does what was asked. Named for `RepositoryStore.follow_rename`, which is the same move already
  made for a repository and for the same reason.
- **It is done where the login is read, not where the refusal was written.** Only `/assign` ever
  reached that refusal. The other three are decided before GitHub is touched at all, by comparing
  the stored name against who is on the item, so `/unassign` on somebody assigned under their new
  name was refused as somebody who had never been there. One seam fixes all four.
- **Best effort, and deliberately so.** A row stored before the id column has nothing to ask about
  and spends no call. The call is anonymous, so it sits on the smaller of GitHub's two hourly
  budgets, and a GitHub that cannot be reached leaves the stored name standing — which is exactly
  what all four commands did before this existed. Running out of a budget is not a reason to
  refuse to assign anybody.
- **A collision is left alone and said out loud.** Where the new name is one another member is
  already linked to, both rows survive and a warning names both Discord accounts. `link` deletes
  whatever is in the way, and that is its prerogative because it runs when somebody states a
  claim; this runs inside somebody else's `/assign`, and a developer putting a colleague on an
  issue must not destroy a third person's link on the way past.
- **The refusal stopped guessing.** One sentence used to cover every refusal, and the assignee
  endpoint answers the same 404 for somebody who is not a collaborator, somebody who is one
  without write access, and a login GitHub has never heard of. Only the first matched the words.
  The permission is read now and each answer gets the sentence that is true of it, including the
  case where GitHub says write access and still refuses, which is not something this can explain
  and says so instead of inventing a reason.
- **A diagnosis must not be able to make the answer worse.** It reads the collaborators endpoint,
  which is not the permission the assignee endpoint needs, so a GitHub that will not answer the
  follow-up leaves the refusal standing and admits only that it could not be asked.
- **What this retires.** The paragraph at "It cannot check what the other direction checks" was
  true when it was written and is not now: it said this direction had no second id to compare
  with, and that reading was what shipped the bug. What remains true is the asymmetry underneath
  it — `resolve_many` and `logins_for` still answer with the claim as made, because a rendered
  mention has an id off the payload to check against and a login read out of the database does
  not.
- **The fake could not have caught this, and now can.** It modelled assignability as a flat set of
  logins, unrelated to the permissions it kept for `/unregister` and with the opposite default, so
  no test could tell a refusal for no access from a refusal for any other reason. Assignability is
  derived from the permission now, in both the check and the write, with the flat set kept as the
  override for the one answer a permission cannot express.
- **Still not proof of identity.** `/link` checks that somebody holds the login, never that it is
  the person being linked. Following a rename means a wrongly linked account now succeeds under
  its new name rather than failing confusingly, which in that one case is worse. Proving it means
  asking GitHub whose account it is, which is `GitHubIdentityVerification` and is wired for
  `/unregister` alone. That is its own piece of work.

## Somebody can prove a link now, and the proxy lets them

- **The OAuth callback was never reachable, and had not been since it shipped.** `Caddyfile` is an
  allowlist: it forwarded `/health` and `/webhooks/*` and answered everything else itself with an
  empty 404. `/oauth/*` was not on it. So `/unregister` handed out links, GitHub authorised people,
  and every redirect landed on the catch-all; the bot never saw one callback. Measured rather than
  guessed at: `/health` answers `Server: uvicorn` with `Via: 1.1 Caddy`, and the callback answered
  `Server: Caddy` with no `Via` and no body at all.
- **A test now holds the proxy against the app.** Every path FastAPI declares must be one the
  Caddyfile forwards, and the four endpoints it blocks on purpose must stay blocked. Nothing else
  could have caught this: the route answered fine in the suite, was wired correctly, and simply did
  not exist in production. It went red against the shipped config before the block was added.
- **`/verify` exists, and nobody types a login.** Run it, open the link, run it again. GitHub says
  who signed in and that is what gets written down, so a typo binds nothing and a stranger's name
  cannot be bound by mistake. The two-run handshake is `/unregister`'s, for the same reason: an
  interaction cannot wait on somebody opening a browser.
- **It is the second command with no gate, and the first that gives a member a way back.** `/link`
  is gated because it records a login nobody checked, so an ungated one lets anybody take any name.
  There is nothing to gate here: the only account anybody can bind is the one they have just signed
  into. Until now a wrongly linked member could do nothing about it themselves — there is no
  `/unlink` — and had to find an admin willing to type the right name.
- **A proof beats a claim.** Binding replaces whatever either half was bound to, including a login
  somebody else had typed against their own Discord account. GitHub has now said whose it is, and
  the row that goes is the one nobody ever vouched for.
- **No migration.** `verified_identities` already held the login, the account id and the moment,
  keyed per person per server, upserted and never pruned. A link is proved when the account id on
  it matches the one that was proved — held on the id rather than the name, which cuts both ways:
  a proof survives its owner renaming on GitHub, and does not survive an admin pointing the link at
  a different account.
- **What was one read is two, because the two questions are different.** Unbinding a repository
  wants a proof from minutes ago, since it permits something irreversible. Asking whether a stored
  link was ever more than somebody's say-so has no business expiring: treating it as stale would
  quietly mark every long-standing member unproved. `proved_just_now` and `ever_proved` rather than
  one method with a window, because a caller passing the wrong window would fail silently and in
  the permissive direction.
- **The write path warns, and refuses when told to.** Assigning or asking for a review on an
  unproved link still goes through, with a line under the reply saying it went out on somebody's
  word. `SHANNON_REQUIRE_PROVED_LINKS` turns that into a refusal. It is off by default because
  every link in a server predates the command that would fix it, and turning it on beforehand
  refuses every assignment at once — the trap migration 0021 exists to remember.
- **All four, rather than the two that add somebody.** Taking a reviewer off under a name nobody
  proved is the same claim as putting one on, and the way out of it is half a minute in a browser.
- **A deployment that cannot verify anybody warns however the setting is set.** Without a public
  URL the round trip cannot run, so `/verify` refuses there too, and enforcing would leave every
  member holding a link they have no way to prove and a command that will not act on it.
- **What is still a claim, deliberately.** Mentions in a block, ping lines and the `@login` a
  published transcript writes into a GitHub comment all still run off links nobody proved. Those
  name somebody; this path acts as them. A mention going to the wrong person is a mistake, and a
  stranger appearing as an assignee is the bot asserting something untrue on a real repository.

## Both halves of the draft switch

Closes #132, #139 and #140. The first of those shipped without an entry here, so this covers the
feature end to end rather than assuming a predecessor the file never recorded.

- **A pull request leaving draft told nobody, and looked like a draft afterwards.**
  `ready_for_review` was not a supported action, so the delivery was turned away at the endpoint
  and nothing behind it ran. Two things followed. The card kept the grey it was painted as a
  draft until some unrelated delivery happened along, so one that went ready and then sat quiet
  read as a draft in the channel indefinitely. And the ask a draft defers never arrived: a draft
  rings nobody deliberately — the CI announcer refuses to notify on one, and the card is grey to
  say the same thing quietly — and nothing was watching for the moment that stops being true.
- **`converted_to_draft` was listed in the same breath**, so the card could be repainted. With
  only one half of the switch a pull request keeps the colour of whichever state it was last told
  about, which is the same bug pointing the other way.
- **Not a notifier, and the reason is the one migration 0021 exists for.**
  `item_assignments.notified_at` answers once for the life of a row, so a reviewer asked while
  the pull request was still a draft has already spent theirs and the ledger would tell nobody. A
  claim in `mirrored_notes` is what makes this say a thing once, the same bargain the CI
  announcer struck.
- **The author is told when somebody else marks their pull request ready.** Closes #139. The
  audience was reviewers and assignees, and GitHub refuses a review request from the person who
  opened a pull request, so the author was never in either list unless somebody had assigned
  them. The rule stays about the initiator rather than becoming about the author: whoever pressed
  the button is dropped because they know, which leaves a self-marking author out without
  mentioning authors at all, and dropping the author instead would get the interesting case
  backwards — a maintainer marking somebody else's work ready is exactly when its author wants
  telling.
- **Going back into draft says so.** Closes #140, and reverses a decision taken in as many words
  when the other half shipped: that a line announcing it would ring the very people it was
  withdrawing the ask from. The objection was right about the mechanism and wrong about the
  balance. Somebody reviewing a pull request that has gone back into draft is spending time on
  work that is not asking for it, and the alternative to being told is finding out by opening it.
- **A team is named there, not rung.** The one thing the two halves do differently. A role
  mention reaches everybody holding the role whatever the allow-list says — `notify` controls
  users and nothing else — and Discord gives nobody a way to leave one person out of one. Asking
  a team to look is worth waking them for; telling them to stop looking is not. So a linked team
  is a role mention on the way out of draft and its plain name on the way back.
- **Reviewers hear the withdrawal too**, although the issue asked only for assignees and the
  author. They are the people who were asked to spend time on it, so they are the ones with
  something to stop doing.
- **One class, built twice, rather than one with a branch in it.** The two halves differ in four
  values: the action they answer, the key they claim, the words they post, and whether a team
  becomes a role mention. A branch inside one instance would sit between which action arrived and
  which words go under which key, which is the one mistake here that is both silent and
  permanent — a sentence posted under the other half's key is claimed, and never said again.
- **Both lines go stale the same way.** A late summons is false once the pull request is a draft
  again; a late stand-down is false once it is asking again. Each is false loudly, because each
  rings people, so both sit behind the same staleness guard rather than posting on a superseded
  delivery the way a tag line deliberately does.
- **A pull request flipped ready, drafted and ready again rings its audience three times.** The
  key is per delivery, and that is right rather than a leak: the ask was made, withdrawn, and
  made again.

## One command to link, and GitHub decides which account

- **`/link` and `/verify` were the same command with different amounts of evidence.** One recorded
  a login somebody typed and asked GitHub only whether anybody held it — never whose it was — and
  the other asked, and wrote the answer. Two commands, one of which could be wrong about who
  somebody is, and nothing but the second one to tell them apart afterwards. Closes #144.
- **Nobody types a login any more.** The account written down is whatever `GET /user` answered for
  whoever signed in, so a typo connects nothing and a stranger's name cannot be connected by
  mistake. The argument that let somebody be wrong is gone rather than validated harder.
- **Following the link is the whole of it.** There is no second run: the row is written inside
  `redeem`, where GitHub's answer is. What made that possible is one column — a pending
  authorisation now records which command asked for it, because the callback is a browser arriving
  with nothing but a state and the page could only ever say "run the command again" and leave
  which one to the reader.
- **`/unregister` is untouched, by construction rather than by care.** The proof is recorded first
  and unconditionally, and only then does the purpose decide whether anything else happens. That
  command still waits to be run a second time, because what it does next is irreversible and needs
  somebody to report the answer to; a browser page is not that.
- **`/link @member` used to hand out a link for somebody else, and now hands out nothing.** The
  authorisation URL is a bearer credential: the row records the person it was issued for, not the
  person who opens it, so a link issued for a member and shown to whoever asked for it is that
  member's identity. Naming somebody now posts a note in the channel asking them to run it
  themselves, and the only link that exists is the one in their own reply.
- **Which makes the gate uneven, and that is deliberate.** Connecting your own account needs no
  role, because GitHub decides which account it is and a gate would only stop somebody proving who
  they are. Asking somebody else pings them in public, and a bot that will ping anybody on
  anybody's say-so is a spam tool, so that half keeps the tier that speaks for the server.
  `UNGATED` stays a list of commands anybody may run whatever they type, and `/link`'s own tests
  hold the tier instead.
- **The one message this bot sends that anybody but its caller can see.** Every reply until now was
  ephemeral, on the reasoning that thread traffic is the signal and an acknowledgement is not. A
  note addressed to somebody who did not run the command is not an acknowledgement, and an
  ephemeral one would reach exactly one person: the one who already knows.
- **That rule had never been asserted.** The test fakes took `ephemeral` into `**_` and threw it
  away, so flipping the constant would have published every command reply in this project and
  passed the whole suite. It is pinned now across all four paths a reply can take, and the four
  tests were run against a flipped constant to be sure they fail.
- **`SHANNON_REQUIRE_PROVED_LINKS` has an end date now.** Every link written from here carries the
  same account id the proof does, from the same `GET /user` inside the same `redeem`, so an
  unproved link is a row written before this shipped rather than a thing that keeps being made.
- **What the typed login took with it.** `UserLinkingService` had a method that validated a name
  and asked GitHub whether it existed, an error type for when it did not, and a row in the reply
  table for that error. All three are gone, and the class is down to writing an answer that has
  already been given. `LooksUpUsers` stays on the client with a note saying nothing consumes it:
  it is correct and tested, the next feature that starts from a name will want it, and an orphan
  with no note on it is what rots.
- **Migration 0025 backfills nothing, and the reason is the table.** A link is followable for ten
  minutes and a spent one survives a day; nothing ever reads a spent row again. The ten minutes of
  live ones cannot have their issuer recovered, so they default to the linking half, which is the
  safe guess in both directions: a `/verify` link labelled that way is labelled correctly, and an
  `/unregister` one still records its proof and still finds it on the second run.

## Setting one kind's channel moves that kind alone

- **`/set_channel pull requests` took the issue threads with it.** Closes #134. `/register` maps
  pull requests and nothing else, so on a fresh server issues have no row of their own and resolve
  through the fallback to the pull request channel. That made where issues go a thing *derived*
  from the pull request row rather than recorded, so re-pointing pull requests really did change
  where issue threads belonged, and the relocation was right to sweep them along. Every layer
  agreed with every other; the model underneath them was what was wrong.
- **So the fix is not to relocate less.** Leaving the borrowed kind behind while its destination
  moved would have split issue threads across two channels, which is the bug relocation was built
  to solve, reintroduced for the kind nobody named — the exact failure the old test's docstring
  warned about. What is gone is the deriving. Before a kind's row moves, every kind borrowing its
  channel is given that channel outright, so nothing's destination changes but the one named, and
  relocation reduces to the kind it was asked about.
- **The pin is an insert that does nothing on conflict, and that is load-bearing.** A relocation
  stops at ten and tells the admin to run the command again. An upsert would re-pin on that second
  run, to the channel just set, and drag every issue after all — the same bug, surfacing only on
  the second invocation, which is about as hard to find as bugs get. It also settles the race with
  somebody running `/set_channel issues` at the same moment, where an explicit choice already
  inserted has to win over an implicit one.
- **Written before the row moves, in the same transaction.** A transaction sees its own writes, so
  pinning after the upsert would copy the channel being set instead of the one being left. The
  test asserts the stored row rather than where the threads ended up, because nothing moves on the
  run that gets this wrong: it is the *next* one that takes everything.
- **The reply names what stayed.** The pin is a durable mapping the admin never asked for, and an
  unsaid one surfaces months later as this bot apparently ignoring a fallback they still believe
  is in force. Not "the threads already open stay", which is half the truth — new ones stay too,
  which is the point — so the sentence names the command that moves them rather than implying
  time will.
- **Tickets were never moving, and the report said they were.** Only *draft* cards are tickets;
  a board card wrapping a real issue is stored as an issue, and a server with no ticket channel
  cannot mirror a draft card at all. So everything the board had put into Discord was an issue,
  and what looked like tickets being dragged about was the fallback doing what it was built to do.
  The reply is what made it unreadable: it counts threads and never names a kind.
- **No backfill, deliberately.** The pin reads the truth at the one moment it matters, because it
  and the change it protects against are the same transaction — including on a server whose issues
  were already swept, where it reads the channel they were swept to. An eager migration would
  strip the documented fallback from every server at once, including ones whose admins never ran
  the command and have no way to undo it, there being no unmap.
- **Considered and left alone.** A relocation half-finished under the old behaviour leaves
  stragglers that `/set_channel pull requests` can no longer collect; `/set_channel issues` does,
  in one run. And a pin to a channel since deleted in Discord is no worse than the row it was
  copied from, which names the same dead channel.

## One vocabulary for everything this bot says

- **Twenty-five commands each worded their replies their own way.** Closes #147. The per-command
  tests pin what each one says and none of them can see what the others say, so the inconsistencies
  were not bugs anybody could have caught — they were invisible by construction. Thirty-three of
  them, and the issue's own list named `/set_medium_priority`, which has never existed: the command
  is `set_med_priority`, and `/set_done` was missing from the list entirely.
- **A status stopped being shouted at people.** `READY_FOR_MERGE` was interpolated straight into a
  reply and into the item card, because `.value` is the display string, the GitHub label name and
  the varchar in `tracked_items` all at once. It is three things and none of them is a sentence, so
  the display form is now its own table. The label and the column are untouched, and a test proves
  they can never be the same string: unifying them would have `/set_ready_for_merge` write a brand
  new `Ready for merge` label onto the repository, which nothing here can take off again.
- **Three marks, and one place that puts them on.** A tick for done, a warning for something still
  owed, a cross for something refused. `reply` takes a panel and nothing else now, so a reply
  carrying no mark is not a thing this project can express rather than a thing nobody happens to
  write — both type checkers hold it, which is a stronger promise than a test. Twenty refusals used
  to arrive as bare uncoloured text because they came from a guard rather than from the error
  table; half the tone in this project was decided at the call site, and there was no one place
  that could be made consistent.
- **What became of `/set_channel`'s half-failure.** It writes the mapping and then moves the
  threads, and a failure after the first half used to read as a failure of both. It is amber now:
  it happened, and something is still owed. So are the two one-time links, which are neither
  finished nor refused until somebody follows them.
- **`/mentions` reading the setting carries no mark at all**, because it changed nothing and a tick
  on the answer to a question would be claiming it had.
- **One verb family for a thing going on an item and coming off it**, one way to name a follow-up
  command, one way to quote a name somebody typed, and no sentence that opens with a mention — a
  channel mention renders lowercase, so those sentences had no capital first word.
- **Sixteen refusals quoted with Python's repr**, eleven of them in the link parser, every one
  reaching a person through the broken-link reply. They are code spans now, which is what this
  project already used for a label. That needed `code_span` to move from `discord_bot/safe_text`,
  which imports discord.py, into `domain/text`, which is where the zero-width space it depends on
  already lived: a link that would not parse is quoted back by the parser, and the parser has no
  business depending on the gateway.
- **One open pull requests was reachable**, and `/refresh` hardcoded a plural verb in a sentence
  `/set_channel` already computed. Counts agree with their nouns and their verbs now.
- **Putting somebody on an item twice is not a failure.** It was the one place in the project that
  answered a repeat in red, through an exception, because the check was written as a refusal GitHub
  would have made. `/label` and the eight status commands have always answered in green and said
  what the item already reads; this now does too, and names the person as the Discord member the
  command was given rather than as the GitHub login. GitHub is still never asked, because a second
  request is a 422 it would refuse.
- **And a test that holds the rules, since nothing did.** Eight checks read off the source with
  `ast` rather than a regex, because an f-string's literal runs are a `JoinedStr` and a repr is a
  conversion flag, so both are exact. The one that pays for the file asserts that every command
  named in a sentence is one the container installs — which is the mistake the issue itself made.
  Three of the eight were theatre on the first run, matching docstrings and mention builders, and
  were narrowed to strings a person actually reads.

## Only somebody who administers a repository may bind it

- **A Discord role decided who could mirror a private repository into a channel.** Closes #135.
  `/register` checked one thing, and a guild administrator holds that role automatically in every
  server this bot was invited to. So anybody who administered any server could bind any repository
  the GitHub App is installed on, and everything in it followed: titles, bodies, every comment and
  review, inline file paths and line numbers, commit messages, CI logs. `/unregister` has always
  demanded proved GitHub admin. The command that granted access asked for nothing; the one that
  took it away asked for everything.
- **The issue named `/link`, and `/link` was not the hole.** Worth writing down, because it looks
  like one. A link grants no visibility at all: `user_links` is read only to turn a login into a
  mention, always after the message content is fixed, so everyone who can read the channel sees the
  same bytes whether they are linked or not. And since #144 a linked stranger is linked to their
  own real login, which never appears on the repository's items. What they gain is nothing.
- **Two runs now, the same shape `/unregister` takes.** The proof is deliberately not bound to the
  repository: it asserts who somebody is, and what they may do is asked of GitHub on every call.
  Binding it would only stop somebody binding a repository they genuinely administer.
- **No migration, and that is worth stating because it looks like one.** The purpose column is a
  plain varchar with no constraint, so adding a third value is the whole schema change. Spending it
  needed no new branch either — the new purpose falls through the one that was already there.
- **A bug this fix would have made worse, fixed on the way.** Both the permission check and the
  repository read resolve their token through the installations table, and that row was written
  inside the transaction that binds — after the repository had already been read. On an owner no
  webhook ever wrote, the first `/register` read the repository anonymously: a public one worked by
  luck and a private one answered 404 and was reported as a repository that does not exist. An
  anonymous collaborators call is a guaranteed 404, which reads as no access, so every first
  registration for a fresh owner would have refused somebody who does administer it. The row is
  written first now, and stays written even when the answer is no.
- **A link with no account id behind it stops becoming a ping.** Those rows are logins somebody
  typed before `/link` asked GitHub whose they were, so an admin could write any login against any
  Discord account and that account received every mention meant for the real holder. A working
  mention and a misdirected one look identical in a thread, so the only safe reading of no evidence
  is no mention. Nothing is deleted; running `/link` writes the id and it comes back. **Count them
  before upgrading** — the rows in `user_links` whose `github_user_id` is null — because everybody
  in that count stops being pinged until they re-link, and nothing tells them so.
- **The other null is deliberately not the same rule.** A login written inside a comment body
  carries no id and there is nowhere to get one, so refusing there would stop every body-mention
  resolving for everybody, proved or not. The row having evidence is the question; the payload
  having none is not.
- **Existing registrations are not re-validated, and nothing pretends otherwise.** Nothing records
  who ran `/register`, so there is no honest migration to write — and the property that matters
  already holds: whoever actually administers a wrongly-bound repository can take it back today,
  because `/unregister` already demands exactly this.
- **Considered and not closed.** A forwarded authorisation URL. The link is minted for whoever ran
  the command, and GitHub's consent screen names the App rather than the repository, the server or
  the Discord account — so somebody who administers the repository can be asked to click a link
  that proves them to a server they have never seen. Binding the repository to the row does not
  help, since the link was minted for the repository the sender wanted. This is true of
  `/unregister` today and this change does not alter it; closing it needs the callback page to name
  what is being authorised and to write the proof only on a confirmed reply.

## Saying so when everybody asked has approved

- **The last approval on a pull request now rings its author and its assignees.** Closes #155. They
  are who it waits on once the reviewing is done, which is the same pair a failed CI run tells and
  for the same reason, so the two now read that off one function rather than two copies of three
  lines.
- **The condition was not answerable from anything this bot stored.** Worth setting out, because it
  is the whole of why this is shaped as it is. No verdict is kept anywhere: `fulfilled_at` records
  that somebody answered and never what they said, so a request for changes and an approval are
  the same row. The roster is lossy too, since GitHub drops a reviewer from the requested list the
  moment they submit *anything* and the row goes with it on the next delivery. And a team's request
  is closed by GitHub dropping the slug, which no payload attributes to a member.
- **So it asks GitHub, and only ever on an approval.** Two reads, both off the pull request in
  front of it: every review ever submitted, reduced to the latest verdict per person, and the item
  itself for who is still outstanding. Anything else was a guess wearing a timestamp.
- **A dismissed approval is the reason it is read rather than remembered.** Dismissing rewrites the
  review in place, and `dismissed` is not an action this bot subscribes to — so a tally kept from
  the events that arrive would go on counting an approval that had been taken back, permanently,
  with nothing saying so. The same reduction handles it for free: the row comes back with its new
  state and the latest verdict is no longer an approval.
- **A comment does not clear an approval.** Somebody approves and then answers a question in the
  thread; GitHub wraps that answer in a review carrying no verdict. Counting it would leave a pull
  request reading as unreviewed by the person who had just approved it, which is GitHub's own rule
  and now this bot's. The set names what is SKIPPED rather than what counts, so a state GitHub adds
  later blocks the announcement instead of being read as agreement: silently quiet is a better
  failure than silently wrong.
- **Every verdict in an empty mapping is an approval, and that nearly shipped.** The obvious
  condition — every latest verdict approving — is vacuously true of a pull request nobody has
  reviewed, so a bare comment on one would have announced agreement nobody had reached. Two guards
  rather than one: the incoming review has to be an approval, and the reduction has to be
  non-empty. The first also keeps both GitHub calls off the ordinary review, which on a busy
  repository is most of them.
- **Once per approved commit.** The claim keys on the head the condition was evaluated against, so
  a push that invalidates the approvals and a fresh round says it again — and not on the commit the
  review named, which diverges the moment somebody approves a commit the branch has moved past and
  would announce twice for one agreed state. A pull request with no head commit at all says
  nothing and logs why, because the key would otherwise collapse to a constant and the thread
  would fall silent for every later round with nothing explaining it.
- **A count rather than the approvers.** Each of them is already named one message above by the
  line that mirrored their review, and naming them again would do it through a live mention map,
  ringing whoever approved last about their own approval.
- **Its own mark.** Not the tick the CI line uses: both land within a minute of each other on a
  healthy pull request, and one mark meaning both "the build is green" and "the reviewing is done"
  is exactly what a reader would then have to untangle.
- **A second hook on the review route, on the far side of the post from the first.** Which side a
  hook goes on is decided by what it is. Closing a review request is database work and stays
  before, so a GitHub outage cannot cost the review line itself; a round-up is read as being about
  the approval it counts, so it has to land underneath it. What the gate between them actually
  tests is whether the item is tracked, not whether a message went out — a note the mirror's own
  predicate declined still reaches the second hook, which is a coupling rather than a guarantee
  and now has a test saying so.
- **Both moments, not just the obvious one.** Withdrawing the last outstanding review request is
  the other way the condition becomes true: Alice approves while Bob is still asked, the author
  then cancels Bob's request, and at that instant everybody remaining has approved with no further
  review coming to notice it. The two routes share one predicate and one claim on the head they
  agreed about, so whichever comes second finds it taken rather than saying it twice.
- **A login is escaped on its way into a message.** `_person` handed one straight through while
  `_account` beside it did not, and six renderers read the first. No login GitHub issues today
  holds a markdown character, so nothing visible changes — what changes is that it is a rule of
  this bot's rather than an assumption about GitHub's.
- **One place finds an item's thread.** The note mirror, the check announcer and the approval
  round-up each had the same two reads and the same two log lines, differing only in the noun for
  what had arrived, which is how a fourth copy gets written rather than a third reused. What the
  callers genuinely disagreed about turned out to be nothing: two already raised on an item with
  no thread yet so the delivery is retried, and the third had no reason not to.

## An organisation's board is one this bot can read

- **The board mirror now reads either kind of owner.** First slice of #158. Every request went to
  `/users/{owner}/projectsV2/...` and there was no organisation path anywhere, so an organisation's
  board answered 404 on every poll for ever. That was known and written down; what was not known is
  what it was standing in front of.
- **Two facts that are easy to run together, and were.** A login names one account of one kind,
  because GitHub keeps users and organisations in a single namespace - so the wrong PREFIX is not
  a longer route to the same board, it is the 404 above, and nothing worse. Separately, a project
  number is a sequence GitHub keeps per OWNER, so the same number under a DIFFERENT owner is a
  real board holding somebody else's cards. The first is what the organisation path fixes; the
  second is what the owner setting below guards, and it is the one that answers 200 with work
  that is not yours. An earlier draft of this entry attached the second consequence to the first,
  which would have been a scarier and less true story.
- **Which kind of account it is is asked of GitHub, not configured.** `GET /users/{owner}` answers
  with a `type` for an organisation as readily as for a person, once per account for the life of
  the process. A setting would have replaced one silent misconfiguration with another: it can be
  typed wrong, it still 404s after an upgrade until somebody reads a changelog, and it goes stale
  the day an account is converted. GitHub is the only party that cannot get this wrong.
- **An answer it cannot read is taken as a person and asked again next poll.** The same bargain the
  Status field lookup already makes. Remembered, one bad answer would decide the prefix until a
  restart nobody knew to do; guessed at afresh each minute, a blip costs one poll. It says so in
  the log either way, because an organisation whose board went quiet deserves a reason.
- **A board it cannot read names the token too, and answers 403 the same way as 404.** The first
  version of this named only the two settings that address a board, which is a confident wrong
  diagnosis for the likeliest cause of all: the user half of Projects: Read-only does not read an
  organisation's board, and an unset token falls through to the App, which holds no Projects
  permission at all. A token that is not authorised answers 404 as readily as 403, so the two are
  caught together rather than told apart on a guess - and 403, which this is the first code to
  make reachable, would otherwise have been the one case still getting a traceback a minute.
- **Falling back is not trying `/orgs/` after `/users/`.** A 404 is equally what a deleted board, a
  wrong number and a private board with the wrong token answer, so a retry would fire on cases it
  cannot fix and then name the organisation path for a person's board — a wrong diagnosis is worse
  than none. A user-scoped token reaching an organisation path can also answer 403, so it would not
  even fire reliably.
- **`SHANNON_GITHUB_PROJECT_OWNER`, for a board the registered repository does not own.** The owner
  was scraped out of the repository's full name, which is right for most deployments and, per the
  above, quietly wrong rather than broken for the rest. Empty keeps the old behaviour exactly.
- **Two owners, deliberately not one field, and the reason is not tidiness.** One addresses the
  board; the other names the repository every mirrored card is filed under. They are the same
  account often enough to invite collapsing them, and collapsed the damage is written down: each
  card carries a repository snapshot, the sync hands that snapshot's name to `follow_rename`, and
  `follow_rename` writes it to the `repositories` row. One poll renames the registered repository
  to the board owner's - and the fallback owner is scraped back out of that row, so every later
  poll reads the wrong board even after the setting is taken away again. Proved by collapsing them
  on purpose and watching the row change, rather than argued for.
- **A second `/users/` was hiding behind the first.** A draft card has no page of its own, so it is
  linked to the board, and that link was built by hunting `/users/` in the card's `project_url`. An
  organisation's card says `/orgs/`, so the hunt failed and the card got
  `github.com/users/unknown/projects/N` — a dead link, in the thread's metadata block and in
  `tracked_items.github_url`, kept. Fixing only the request paths would have taken organisation
  boards from dead to working with every draft link broken.
- **No new App permission, on purpose.** GitHub does publish one for organisation projects, and
  taking it would have been the tidier arrangement. It also suspends an installed App's event
  delivery until an admin accepts the change: every pull request, issue, comment, review and check
  in every registered repository, dark, to switch on a feature that ships off. The board keeps its
  own narrow token, which now wants Projects: Read-only under organisation permissions as well as
  user ones. The cost is attribution — board history names the token's owner, not this bot.
- **Correcting this file.** The entry that first recorded the limitation said it was "written down
  in the README now, where somebody about to set the project number will find it". It was not; no
  such warning was ever added. It is there now, and describes a feature that works rather than one
  that does not.
- **Still one board.** Naming its owner made the board addressable on its own; it did not decide
  whose cards it holds, so the refusal to poll with more than one server registered stands
  unchanged. Per-repository boards, per-item projects, field options, writing back to a board, and
  the rest of #158 are their own work.

## A draft card stops being offered labels it cannot have

- **The label picker and the refusal behind it were answering different questions.** A project
  ticket's thread IS a tracked item, so it got past the guard that turns away a channel which is
  not an item's, and was handed every label the REGISTERED REPOSITORY has. A full, working-looking
  picker, every entry of which `set_label` then refused. Both now answer off one predicate, so
  they cannot drift apart again.
- **Why a draft cannot simply be allowed through.** Worth writing down, because the guard reads
  like a missing feature and is not. A draft card has no number of its own, so the poller carries
  the BOARD's number in that slot and `FoundItem` reads it straight back. Drop the guard and
  nothing raises: the write goes to `/repos/{owner}/{name}/issues/{board_number}/labels` and lands
  on whatever issue or pull request happens to hold that number, under a reply naming an item
  nobody asked about. Widening the kind table does not fix that, it hides it - there is no
  `(owner, name, number)` that addresses a draft.
- **The advice now differs by command, because it was wrong for one of them.** Three callers share
  the refusal and it told all three to move the card on the board. That is right for a status and a
  priority, which a column genuinely sets. For a label it is wrong advice: a column is not a label,
  and moving a card sets no label at all. A label now says to convert the draft to an issue, which
  is the only thing that actually gives it one.
- **Required rather than defaulted.** The differing sentence has no default value. Three callers,
  three sentences, and a default would be an arm nothing reaches - which under a total branch floor
  is a hole rather than a convenience.
- **Handed on rather than fixed here.** Converting a draft to an issue keeps the same project item
  id and flips its content type, so the card leaves the draft half of the poll and enters the
  tracked half, which looks items up by content id. The old ticket row is never visited again: its
  thread is orphaned, frozen at the last draft render, while the issue opens a second thread from
  its own webhook. Reachable today by anyone clicking Convert to issue, and now slightly likelier,
  because the refusal above recommends it.

## A board belongs to a repository, not to the process

- **`/set_board` points a server's repository at the project it mirrors.** Issue #158, the first
  of its four asks. The board was a pair of environment variables read once at boot: one board for
  the whole deployment, changed only by somebody with shell access and a restart. That was never a
  link to a repository - it was a link to a PROCESS, and which repository it belonged to was
  inferred by scraping the owner out of whichever single one happened to be registered.
- **Which is why the poller used to refuse to run at all with two servers registered.** It stopped
  itself, reported `poller: false` for ever after, and told the operator to set the number to zero
  or give that server a deployment of its own. Reading it again with the column in front of you,
  that guard was not protecting anybody from a hard problem: it was the shape of a missing column.
  Nothing elected which repository the board belonged to because nothing recorded it. Two servers
  with two boards are now both polled, and the refusal is gone.
- **The ambiguity itself has not gone, only the punishment for it.** One number and two
  repositories still says nothing about whose board it is, so nothing is read and the log says to
  run the command - once, rather than once a minute. Taking the whole feature down for every
  server was affordable while there could be one board; it is not affordable when one server's
  typo would stop everybody else's board being read.
- **Two nullable columns rather than a table.** One repository gets one board. A table would be
  the shape for an item on several boards, and that needs an arbitration rule for two boards
  disagreeing about a status and a cap to keep N reads a minute inside one token's budget - and
  REST cannot answer "which boards is this issue on" in the first place, so the discovery half is
  not buildable here at all. Null number means no board, which every existing row is. Null owner
  means the repository's own, which is exactly the fallback the poller already had.
- **The settings survive as a DEFAULT, and are not migrated.** They apply where no repository has
  a board of its own, so the upgrade is a no-op for every existing deployment and the first
  `/set_board` is the moment they stop. Half-honouring them would poll one server out of the
  database and another out of the environment with nothing saying which. A data migration was
  refused on purpose: Alembic would have to guess which row the variable meant, and the one case
  where the answer is unambiguous is the case the runtime fallback already covers - where it can
  be re-evaluated every pass rather than frozen into a row at upgrade time.
- **No restart, and no wake-up either.** The boards are re-read from the database at the top of
  every pass, so a board linked at 12:00:05 is polled at 12:01:00 and the reply says so. Pushing a
  wake-up from the command would couple the command table to the poller instance to save
  fifty-nine seconds, once. What `enabled` means changed with it: it used to mean "a board is
  configured", read from a number at boot, which is exactly why a board linked afterwards would
  have been invisible until a restart - the task was only created when it was true.
- **`SHANNON_POLL_BOARDS`, because the off switch moved.** Setting the number to zero on every
  replica but one used to be what stopped two pollers racing on one card and undoing each other's
  moves. That stops working the moment a board can be linked by a command: a second replica would
  start polling as soon as somebody ran it, with no environment change anywhere to notice.
- **The board is opened before it is stored.** discord.py documents a choice as a suggestion, so
  what arrives may be typed, may be a digit out, and may name a board this token cannot see. Every
  one of those stored is a warning once a minute in a log; opened first, it is a sentence read by
  the person who caused it, naming the token as well as the number.
- **"None" and "that is not a board number" are different answers.** They were the same one for
  about an hour: a bare `int | None` off the picker meant typing `Roadmap` into the field would
  have quietly unlinked the board rather than refusing. Three outcomes now, and a test over the
  shapes that used to collapse.
- **Two repositories may not share a board.** Each would mirror every draft card into its own
  server, because a tracked item is keyed by repository and nothing compares across them. One
  query and one sentence, rather than two threads per card and nobody knowing why.
- **The unreadable-board warning names the repository now.** With one board it could say "board 3"
  and be understood. With several it has to say whose.

## Eight commands become two, with the state as a choice

- **`/status` and `/priority` replace the eight `/set_*` commands.** Issue #158. They were eight
  separate commands taking no argument, one per state, on the reasoning that Discord shows them in
  the picker as eight things to do. It also shows them as eight things to scroll past, and one of
  the eight is `/set_med_priority`, which is not what anybody types first.
- **Two rather than one, because a priority is not a status.** The brief said one command. The code
  says two and the code is right: the service has a method for each, the sentences differ, and the
  rules about a closed item and about DONE needing READY_FOR_MERGE apply to status alone. One
  picker holding both would put High in a list labelled status and need an isinstance on the far
  side to tell them apart again.
- **Static choices, which is not a limitation being worked around.** A choice list is baked into
  the registration at `tree.sync()`, which runs once at boot, globally - so anything per-guild or
  per-board could only be an autocomplete. These are a StrEnum: the same five and the same three in
  every server for the life of the process. Registered, Discord renders a validated dropdown and
  resolves what comes back against the list, so the callback has no parse to guard and no
  unreachable arm to leave uncovered.
- **Both tables are written out rather than comprehended, for two different reasons.** Status,
  because Discord shows choices in the order they are written and the enum is not in that order: it
  declares BACKLOG fourth, which is right for the database and wrong for a person, who would open
  the picker on "Not reviewed" with "Backlog" buried under "Ready for merge".
- **Priority, because its enum has a fourth member that must never reach the picker.** UNSET is
  what an item has before anybody says, not something to pick, and `priority_change` ends in a
  lookup against a table of three - so a picked "None" would be a KeyError reaching whoever ran it
  as "Something went wrong here". Eight commands could not express UNSET and so were structurally
  immune to this; a list comprehended over the enum would say it on the first try. A test now holds
  the choice list against the label table so that tidying one cannot outrun the other.
- **The table mapping each state to the command that owned it is gone.** It existed because
  MEDIUM's command was `set_med_priority` and not `set_medium_priority`, so a derived name would
  have been wrong for exactly one of the eight and right everywhere it was tested. With the state a
  choice rather than a command name, nothing about it is underivable. What replaces its test is the
  invariant that still means something: a refusal that tells somebody to pick a word cannot name a
  word the picker does not show.
- **The log line grew the value.** With eight commands the name said what was asked for. With two
  it does not, and "/status could not finish" names neither the item nor the state somebody wanted.
- **Clients keep the old names for up to an hour.** `tree.sync()` replaces the global set, but
  Discord's own propagation is not instant and the README already says so. A stale `/set_done`
  raises `CommandNotFound`, which reaches the error handler as "Something went wrong here" - a
  message that says bug where the truth is a rename. Worth knowing about rather than worth
  preventing: the alternative is keeping eight aliases alive for ever to spare one hour.

## GitHub decides too, where it can

- **Eight commands now ask GitHub whether the caller may write here.** Issue #158, the last of its
  four asks. `/label`, `/unlabel`, `/status`, `/priority`, `/assign`, `/unassign`,
  `/request_review` and `/unrequest_review`. Every gate in this bot until now was a Discord role:
  somebody holding Project Manager could move any item in any repository the server is bound to,
  whatever GitHub thought of them. That is the right answer for a server where nobody has
  connected an account, and the wrong one for a server where GitHub already knows who may write
  here and was never asked.
- **Four ways to say yes, and only one of them is the caller having access.** Worth setting out,
  because the other three are deliberate holes and a hole nobody wrote down is a bug. No proved
  account, nothing registered, GitHub unreachable, and enough permission.
- **A caller who never proved an account is decided by the Discord role alone.** The whole posture
  in one branch, and the reason the feature can ship on by default: a second lock added on top of
  a working system must not become the reason the system stops. It raises the floor for everybody
  who has run `/link` and locks out nobody who has not - which also means never running it is a
  way to keep the old behaviour. Closing that needs a setting that refuses an unproved caller
  outright, and that is a decision about a deployment rather than a default.
- **It fails open when GitHub cannot be reached.** An outage must not turn every one of those
  commands in every server into a refusal. The cost is real and is not hidden: anybody who can
  wait for an outage gets the old behaviour back for its duration, so the fallback is logged while
  it lasts rather than passing silently.
- **A ladder rather than an equality.** `at_least` ranks none, read, write and admin, so asking
  for write does not refuse an administrator - which an `==` would have done and which is exactly
  the kind of bug that only shows up in front of the person it refuses. A word GitHub has never
  sent ranks as none: these are wire values off a JSON body, not a column this bot controls, so a
  fifth name appearing one day should refuse a write rather than end the command in a traceback.
- **Two refusals, not one.** No access at all and read-only are different situations: one is fixed
  by asking for access and the other by asking for MORE access. Both name the account, because
  somebody may be signed in as one they forgot they proved, or one they have since renamed on
  GitHub - which reads here as an account that is not a collaborator, since a login is asked about
  by name. The first says to run `/link` again for exactly that reason.
- **The role is checked first, and GitHub only after the defer.** Somebody without the Discord
  role is told that rather than told about a GitHub account they may never have connected. And
  the GitHub question is a network call, while Discord allows three seconds for a first response -
  asked before the defer, a slow answer produces an interaction that expires rather than one that
  refuses, and an expired interaction says nothing at all.
- **The label picker stays ungated.** An autocomplete cannot reply, so there is nowhere to put a
  refusal, and it is asked once per keystroke - gating it would be a GitHub call per letter typed.
  What it offers is a repository's label names, which are already in every thread this bot writes.
- **The four people commands were not named in #158 and are gated anyway.** They are the writes
  that put a named person onto somebody else's pull request. Gating `/label` and leaving those
  four open was not a line worth defending.

## A team belongs to an organisation

- **`/link_team` refuses where the repository belongs to a personal account.** Only an
  organisation has teams, so GitHub would never ask one for a review there: the mapping could
  never match anything, and what it left behind was a role sitting in the database looking
  configured and silent for ever. The slug check in front of it passes any well-shaped name, which
  is how this was reachable at all.
- **One Metadata-only call, through the App.** `GET /users/{owner}` says whether an account is an
  organisation, which needs no permission the installation does not already hold - and that
  matters, because granting a new one suspends event delivery until an admin accepts it.
- **It is NOT asked whether the team exists, and that is the shape of the slice.** Listing an
  organisation's teams needs Members: Read, which the App does not hold and which a second
  fine-grained token could only reach by being broad enough to read the organisation's people.
  The project token is defensible because a leak exposes a board; this one would have no such
  defence, would expire within a year with nothing said, and would still be blind to a secret team
  - so it would refuse mappings that are correct. A typo is not worth that.
- **A behaviour change worth naming: this now needs `/register` first.** There is no repository to
  read an owner off otherwise, and a team mapping made before one exists is a row pointing at
  nothing. It was allowed before and could never have matched anything either.

## The board is written to as well as read

- **A status set in Discord now drags the item's card on the board.** The last of the deferred
  work on #158. The board has been read and never written since the poller was built, so a
  `/status` moved the labels on GitHub, the stored row and the thread, and left the card sitting
  where it was - the one place a reader of the board actually looks went on saying the old thing.
- **Correcting four places that named a permission GitHub does not publish.** Written during the
  earlier slices and wrong: there is no user-level Projects permission, for a GitHub App or for a
  fine-grained token. GitHub lists "access Projects owned by a user account" among the things a
  fine-grained token cannot do at all. An organisation's board takes a fine-grained token with
  Projects under ORGANISATION permissions; a personal board - a `github.com/users/<login>/...`
  URL - takes a CLASSIC token with `read:project`, or `project` to move cards. This repository
  already disagreed with itself about it: `config.py` said the permission is organisation-only
  while the README sent people to a user-level checkbox three files away.
- **And a claim about how narrow that token is, which only held for half the cases.** The README
  sold it as narrow because "a leak exposes a board rather than source". True of a fine-grained
  token scoped to one organisation's projects. Not true of a classic one, which is not scoped to
  a resource at all and grants read across every project its owner can see. Said plainly now,
  with moving the board to an organisation named as the way to get the narrow version back.
- **Two gates in front of the write, both wiring rather than a check.** No project token leaves
  the board reader with no writer at all, because the thing it falls back to is the App client
  and the App holds no Projects permission of any kind - so a write through it could only ever
  403. And `SHANNON_BOARD_MAY_MOVE_CARDS` off passes no card mover to the workflow in the first
  place. Neither is a flag read at the point of use, so neither is a flag somebody can forget.
- **The option ids were on the wire and thrown away.** Setting a single-select field needs the id
  of the option, not its name, and both arrive in the `/fields` answer the reader already makes
  once per board. Kept in the same cache entry as the field ids rather than a second dict, which
  is what makes the rule about a board with no Status field unbreakable rather than merely
  honoured: that board is not cached at all, and two caches can disagree about whether it has one.
- **`status_id` is its own field, and that is not tidiness.** The tuple of field ids is built
  positionally - `(status_id,)` on a board with no Title field, `(title_id, status_id)` with both
  - so reading the last element is correct only because the no-Status arm returns twenty lines
  earlier. A positional invariant held by an unrelated `if` is exactly the kind of thing that
  survives review and fails on the first real board.
- **Which column a status means is read through the words this bot already knows**, and the
  first attempt at it was wrong on the commonest board there is. The table the poller reads a
  column back through is many-to-one on purpose - `In progress` and `In review` both mean
  IN_REVIEW, because a board using either is saying the same thing. Right for reading. Taking
  the first match in board order to WRITE one moved a card to `In progress` when somebody asked
  for `In review`, and GitHub's own default template ships both columns, so that is the ordinary
  case rather than a corner. A column called exactly what this bot calls the status now wins
  over one that merely maps to it; board order only decides between synonyms. Caught by running
  the design against a real board before trusting it, which is the whole reason this slice waited
  for one.
- **A card id had to be stored, because GitHub will not answer for it.** REST offers no per-item
  project lookup, so "which card wraps this issue" can only be answered by reading a whole board
  and inverting it. The poller already does exactly that once a minute and is the only place in
  this codebase where a card and an item are ever in scope together. Migration `0027` gives
  `tracked_items` somewhere to put it.
- **It is written on the path where nothing moved, which is the whole reason it is its own pass.**
  A card that has not moved returns early without writing anything, and on a real board that is
  nearly every card on nearly every poll - so hung off a card moving, a board stable since the
  deploy would never record a single id and no `/status` on it would have anywhere to write.
- **Accepted openly: an item whose card no poll has seen is left alone.** There is no id to write
  to and no way to find one, and no second chance either, because the poller acts on card MOVES
  rather than on disagreements. The board stays wrong until somebody drags that card. Drafts need
  none of this - a draft card's id is already the id its row is keyed by.
- **The poller does not tell the board.** It calls the same path a person does, but it calls it
  BECAUSE a card moved, so writing that column back would send GitHub the value it has just read.
  It terminates either way - the next poll finds nothing further changed - so what it costs is a
  wasted call per moved card rather than a loop. Worth naming rather than leaving as an accident.
- **A refused write is logged, never raised.** By the time the board is asked, the labels are on
  GitHub, the row is written and the thread is redrawn. Telling whoever ran the command that it
  failed would report the opposite of what happened. The line carries GitHub's own words, which
  matters more here than anywhere else in this project: the body shape was taken from published
  documentation, because nobody working on this has ever held a token that could read a board, so
  a 422 is the first real evidence either way.
- **Not built, and not for want of trying.** Requirement 2 of #158, a per-item project, stays
  closed. The same wall closes it: REST answers no per-item project lookup, so the question
  "which boards is this issue on" cannot be asked at all - only answered by reading every
  candidate board whole.

## Four things the board was quiet about

- **`/priority` moves the card, the way `/status` already did.** A real board carries a Priority
  single-select whose options match this bot's own, and one of the two commands wrote to it. The
  asymmetry was the whole of the defect.
- **One method over `Status | Priority`, not two.** The callee picks the field from what it was
  given, so a caller cannot hand a priority to the Status field - which two methods make possible
  and a union makes unrepresentable. `spoken` is already typed over that union and the reserved
  name refusal already branches on it.
- **The two selects are one shape each rather than four loose fields.** Status is required and
  Priority is not, and that difference is now in the types: a board with no Status field has no
  entry at all, and one with no Priority field is ordinary and simply cannot be told a priority.
  Neither id is read back out of the tuple the request is built from, which was a positional
  invariant held by an unrelated `if` twenty lines away.
- **Priority has a synonym table too, which nearly went unnoticed.** `urgent` and `critical` mean
  HIGH wherever they are written, the same way `In progress` and `In review` both mean IN_REVIEW,
  so the picker's two passes carry over unchanged: a column called what the state is called beats
  one that merely maps to it, and board order only breaks a tie between synonyms.
- **`Priority.UNSET` is refused by ORDERING rather than by a guard.** There is no option for the
  absence of a priority, and a check here would be an arm no caller can reach - the picker offers
  three and `priority_change` raises on a fourth long before the board is asked. Worth writing
  down where the call sits, because `spoken(Priority.UNSET)` is "None" and would happily match a
  board column literally called None.
- **`fields=` deliberately does NOT ask for the Priority field.** It governs the READ, and nothing
  reads a card's priority back, so naming it there would send a field per card per poll that
  nothing parses.
- **A repeat asks the board again, in both commands.** `/status Done` a second time answered
  "already Done" and returned before the board was touched. That branch exists precisely so a
  repeat can retry the half that failed on its own - it already does it for the Discord lock - and
  a swallowed board write has exactly that character: nothing retries it, and the poller only ever
  rederives a status FROM a column, so a card left behind because GitHub was having a moment is
  noticed by nothing at all. Running the command again is what a person does, and it was the one
  thing that could not help.

- **A draft somebody converts to an issue no longer leaves two threads behind.** Clicking Convert
  to issue keeps the card and its project item id and flips what it wraps, so the card leaves the
  half of the poll that mirrors drafts and enters the half that finds items by what they wrap. The
  ticket row is keyed by the CARD id, so nothing ever visited it again: its thread stayed frozen
  at the last draft render while the issue opened a second one from its own webhook. Two threads,
  one piece of work, and nothing anywhere saying which to read. Reachable from GitHub's own UI by
  anybody with write access to the board.
- **Detected for nothing.** The map the poll already builds filters by no type, so a ticket row is
  already in it under its card id and the test is one lookup per wrapped card. The read moved up a
  level so both passes share it.
- **The row is kept and the pointer is let go of.** The row is the idempotency guard: the card
  stays on the board and is offered again on every poll for ever, and a null pointer is what makes
  the second visit do nothing. Deleted, the hand-over would be recorded nowhere.
- **The line names the ISSUE, not a thread.** The issue's own thread is opened by its `opened`
  webhook, which may not have arrived and may still be being retried - so a thread id would be a
  guess, while the issue's page exists the moment GitHub converted it. That is also why the race
  between the poll and the webhook needs no ordering rule.
- **Adopting the thread was considered and refused.** Moving the pointer onto the issue's row is
  the better outcome on paper and almost never available: the webhook fires within a second of the
  convert and the poll is up to a minute later, so by then the issue has its own thread. A branch
  that rarely runs in production and must still be covered is the worst trade available here.

- **The board mirror gets no new flag, and the reasoning is written down instead.** Opening a
  thread from a card has no Discord equivalent to bypass: its equivalent is the webhook path,
  which is ungated by design, and on a public registered repository a stranger can cause a thread
  by opening an issue while adding a card needs write access to the project. Gating the mirror
  would gate the narrower door and leave the wider one open. It is already opt-in twice over by
  the tier that runs `/register` - `/set_board` and `/set_channel project tickets`, tickets being
  the one kind with no fallback channel - and it pings nobody, because a draft card names no
  assignees. What was missing was that the README said none of this, and documented only the half
  of the bypass that does have a flag.
- **`/set_board` was not in the permissions table at all.** Added while writing the above down.

- **A status the board has no column for now says what to call one.** The warning named the
  number without the owner, printed READY_FOR_MERGE at somebody who had picked "Ready for merge",
  and named no fix. It now names both halves of the board, the word the picker uses, the card, and
  the column names that WOULD be read that way - derived from the table rather than written out
  beside it, so a word added there cannot go unoffered. A test holds the one thing that makes the
  list complete: every status's own spoken form is itself a column name meaning that status, which
  was an accident until something depended on it.
- **And the person who ran the command is told.** The only board refusal they hear about, because
  it is the only one they can see: they will open the board and find the card where it was. The
  others are invisible and identical for every command until an operator changes something, and a
  warning attached to a fix the caller cannot make is noise. Said as a caveat on a success rather
  than as a failure, exactly as a refused thread lock already is.
- **Said once per board per state rather than once per command.** Nothing retries a card write, so
  this cannot repeat on a timer - but a team whose board has no merge-gate column would otherwise
  write a byte-identical line dozens of times a day. Keyed on the state too: a board with no
  "Ready for merge" column almost certainly has a "Done" one.
- **`_COLUMNS` gains one word and deliberately not the obvious one.** `lgtm` is what a reviewer
  says when they approve. `Ready` stays NOT_REVIEWED: on GitHub's default template it sits between
  Backlog and In progress and means ready to be PICKED UP, so reading it as the merge gate would
  drag every freshly triaged item on every default board straight to it on the next poll. That is
  the most damaging one-line edit available in that file.

- **A card write records the column it landed in, which it did not.** Caught by auditing the
  branch rather than by a test, and it was the sharper half of a bug this file had already
  described in the abstract. The poller compares the column it last saw, by text. Leaving that
  stale after a write means the next poll reads this bot's own move as somebody dragging the
  card - and worse, a real drag BACK to the old column inside one poll interval reads as never
  having moved and is dropped for good, which is exactly the failure `_remember_column` exists
  to prevent.
- **It records the BOARD's spelling, not the state that was asked for**, which is why the write
  now answers with the option it chose rather than a bare outcome. A board may call IN_REVIEW
  `In progress` and NOT_REVIEWED `Todo`; storing the state's own word would disagree with the
  board for ever, once per poll, instead of once per command. The naive version of this fix is
  worse than the defect it repairs.
- **And only for a status.** A priority lands in a different field entirely, so writing its
  option name into the status column would tell the poller the card had moved to a column called
  HIGH. A test caught that between writing the fix and believing it.
- **Relinking a board forgets the old board's cards.** A card id belongs to the board it is on,
  so pointing a repository at a different one leaves every remembered id not merely stale but
  wrong in a way that writes: the number would be sent as a card id under the NEW board's owner
  and number, which is either a 404 nobody sees or another card entirely. Nothing else cleared
  them - the poller only ever writes a pairing, and only for cards on the board it has just
  read, so an item absent from the new board kept its old id for ever. Cleared before the
  refusals and inside the same transaction, so a `/set_board` that does not land writes nothing.
- **The pairing itself is tested now.** It is what the whole write path stands on and nothing
  exercised it: inverting the two ids, or keying the lookup wrongly, left the suite green. Both
  are integers, so a swap type-checks.

## Pasting the board's URL, and three ways of saying why it will not open

- **`/set_board` takes the board's URL.** It refused one and then asked the person to read the
  number off the end of that same URL, which was work it could do. The URL is the obvious thing
  to paste: it is what the picker's entries are named after and what GitHub puts in the address
  bar. Both prefixes, either scheme, `www` or not, a trailing slash or a query, any capitalisation
  - and anchored at both ends, so a sentence that merely contains one is still turned away rather
  than half-read.
- **A pasted URL carries the OWNER**, which is the other half of addressing a board and the half
  people get wrong. What was typed into the option still beats what was pasted: somebody who
  filled in both meant the one they typed.
- **A board that will not open says what to check, rather than repeating GitHub.** A 403 reached
  whoever ran the command as `GitHub refused the request for /users/x/projectsV2/6 (403)`, which
  names neither the board nor the credential. Folded into the answer that already existed for an
  unusable board, so the refusal naming the token kinds is the one they see. Only those two:
  a rate limit is the whole process being asked to wait and must not read as a board that is not
  there.
- **And it names the thing that is invisible: the token is read once, at startup.** Settings are
  cached for the life of the process, so a token written into `.env` while the bot is running is
  not one it has - and with no token the board falls back to the App client, which holds no
  Projects permission for either kind of board and answers 403 to everything. A 403 then reads as
  a token that is wrong rather than one that was never loaded.
- **Said at boot too, where it belongs.** A project number with no token cannot work, and the
  moment to say so is when the process starts rather than when somebody runs a command. On the
  reasoning the App warning beside it already gives: said once and loudly, because the failure it
  causes is silent and looks like something else.

## The installation map repairs itself, and stops asking once it has

- **An owner the map has nothing for is now asked of GitHub, once, and written down.**
  `InstallationStore.for_owner` has said since it was written that None means "ask GitHub" rather
  than "not installed", because "treating an empty cache as a refusal would make a missed webhook
  look exactly like an App nobody ever installed". Nothing asked. `token_for` read the miss as a
  refusal, handed back no token, and every call for that owner went out anonymous.
- **What made it stick was that `installation.created` is sent once.** GitHub does not re-announce
  an App that is already installed, so the row came back only if some *other* installation event
  happened to arrive - an unsuspend, a permission acceptance, a repository added or removed, all of
  which this bot already writes the row from - or if somebody ran `/register` again, which asks
  GitHub directly and always has. None of those is something an operator can summon, and on a quiet
  App none of them happens at all.
- **And the symptom pointed somewhere else entirely.** An anonymous request against a private
  repository answers 404, which reads as a repository that does not exist; an anonymous
  collaborators call answers 404 too, which reads as `none`, which refuses somebody who does
  administer it. So the evidence accused the repository, or the person, and never a missing row.
- **`GET /app/installations`, the whole list, rather than one owner.** The per-owner endpoints are
  split by kind - `/users/{login}/installation` against `/orgs/{org}/installation` - so asking one
  means already knowing which kind of account this is, which is the thing being looked up. An
  installation on an enterprise carries `name` and `slug` and no `login`, and owns no repositories
  to mirror, so it is skipped rather than guessed at.
- **Paged, following the Link header, because one page is not the list.** A hundred rows is
  GitHub's maximum and it documents no order, so reading page one and logging "GitHub lists no
  installation covering this account" would assert something that was never observed - and send the
  owner back to the anonymous request this exists to prevent. Bounded rather than trusted, and it
  says when it stopped: a truncation logged as an answer is how somebody ends up looking for the
  wrong thing.
- **A suspension is an answer, not a question, and that distinction is a type now.** The directory
  used to return None both for a row it did not have and for a row it had and would not mint
  against. Free while nothing could act on the difference - and the moment something could ask
  GitHub about the second, it meant a paused App was re-listed from GitHub and its row re-written,
  identically, on every single call, for as long as it stayed paused. Not merely a wasted GET:
  `remember` opens a write transaction and takes a per-account advisory lock, so a read path that
  did no writing at all began serialising every caller for that owner on one Postgres lock. Three
  answers now - an installation, a suspension, nothing - and only the third is asked about.
- **A row naming an installation GitHub no longer has is worse than no row.** It answers
  confidently, so the asking never happens, and the mint 404s - and a 404 mints no token, so
  nothing goes in the cache and nothing absorbs the repeat: every later call posts the same doomed
  request. A reinstall keeps the login and issues a new id, which is exactly what a missed
  `deleted` plus a missed `created` leaves behind. So a 404 on the mint now drops the row as well
  as the cached token, which turns the next call into a question - the one thing this can answer.
- **The login written down is GitHub's, not the caller's.** The store keys every row on
  `account_login.strip().lower()`, so the row has to be written under a spelling it can be read
  back by. The match uses `lower()` for the same reason rather than `casefold()`: the two are not
  the same function - `U+017F` casefolds to `s` and `lower()` leaves it alone - and the owner is not
  always a login this bot vouched for, since `/set_board` takes a free-text owner option. A
  casefold match would have selected the real account's row and written its installation id back
  under a login GitHub has never heard of. Nothing is lost, because GitHub logins are ASCII, which
  is precisely why the two agree on every real one.
- **One lock around discovery**, for the reason the mint lock beside it already gives. Discovery
  runs on a miss, so a map with nothing in it - the state this whole path exists for - means every
  caller misses together. The mint lock cannot cover it: that lock is keyed on an installation id,
  which is the thing not yet known. The map is re-read inside it, so the callers queued behind the
  first take the row it wrote rather than each taking their own turn at GitHub.
- **The refusal is not cached.** An owner GitHub does not list is asked about again next time.
  Remembering "not installed" is the whole of the bug this undoes, and an App installed a minute
  from now has to be found without a restart. That costs one list call per attempt on a path that
  runs per request, unlike `installed_on`, which runs once per `/register` - a real price, and the
  price of the map never getting permanently stuck again.
- **Logged, never raised.** Nobody asked this question: it is a repair attempted on the way past a
  cache miss. Failing it leaves the caller with the anonymous request it was about to make anyway,
  rather than an exception out of a path that did not exist before.
- **The App's JWT is signed once per call and carried down.** Each signing re-parses the PEM and
  performs an RSA signature on the event loop, `token_for` already signed one just to test that an
  App is configured, and a token is asked for once per page of a paged read. Three signings a
  recovery became one.

## The picker's own entry was not a board

- **`/set_board` refused the entry it had just offered.** Picking `#6 Shannon Bot` off the list was
  answered with *"'#6 Shannon Bot' is not a board. Pick one from the list"* — told to somebody who
  had just done exactly that. Discord sends a choice's **value** when the entry is committed and
  the raw **text** when it is typed, or when a highlighted suggestion is let fall through, and the
  two are different strings: the value is the bare number, the label is `#6 Shannon Bot`. The
  parser took numbers and URLs and nothing else.
- **What makes it embarrassing rather than merely wrong** is that the function's own docstring
  already said *"discord.py documents a choice as a suggestion — what arrives here may have been
  typed"*. It anticipated typed prose and never considered that the typed thing would be the
  picker's own label.
- **`_label_for` is now one function**, used by the picker to write the label and by the parser to
  read it back, with a test asserting the round trip rather than a literal in each. Two literals
  are what let these drift apart, and a label the parser no longer recognises is a bug nothing
  notices until somebody tries to use the list.
- **`#3` left the refused-prose list, and nothing about that list's purpose changed.** It is there
  to stop a typo reaching the service as "clear the board"; with a three-state parse `#3` reads as
  board 3, which is what somebody typing it meant. Prose still answers None and None is still
  refused — `#3abc` stays refused, because the word boundary is what keeps a label from swallowing
  prose that opens with a hash.
- **The clearing entry is matched exactly**, not by prefix, because it is the one entry whose
  meaning is destructive. A loose match would put "None of them are right" one hash away from
  unlinking a board, and the em dash is what makes the exact form unmistakable.

## The board's column order became the rule, and READY_FOR_MERGE went

- **`Ready for merge` is gone as a status.** It existed to carry one rule — a pull request had to be
  `Ready for merge` before it could be `Done`, so nobody could call work finished before a reviewer
  said it could be merged. The rule was right. Naming a *column* to express it was not: GitHub's own
  default template ships `Backlog · Ready · In progress · In review · Done` and has no such column,
  so on the commonest board there is, `/status Ready for merge` could only ever decline while the
  gate in front of `Done` insisted on it. A requirement that cannot be satisfied is not a
  requirement, it is a deadlock.
- **The rule now comes from the board.** A card may move forward one column at a time and backwards
  as far as you like, measured against the order the board's Status options are returned in. On that
  same template `In review → Done` is one step and `Ready → Done` skips `In review` and is refused —
  so the protection survives, expressed in whatever columns a board actually has instead of in a
  constant that guessed at one.
- **The asymmetry is deliberate.** Sending work back for rework is ordinary; declaring it finished
  early is the thing worth stopping. `Done → Backlog` crosses three columns and is allowed.
- **🚩 A column nothing can be written to is not a step.** Without this the rule brings the default
  board to a halt, and finding that out is what the live board was for. `In progress` and
  `In review` both read as `IN_REVIEW`, and the exact-name pass picks `In review` — so no status
  writes to `In progress` at all. Counting it as a step made `Ready → In review` a skip whose only
  remedy was a move no command could make, leaving a card in `Ready` with **no forward move at
  all**. So what counts as a step is asked of the same picker the write uses, never of
  `status_from_column`, which maps `In progress` and would have called it reachable.
- **The order is read fresh, and it had to be.** A board's fields were cached for the life of the
  process with nothing to invalidate them, so a column added, renamed or **reordered** changed
  nothing until a restart — and the once-per-board warning then swallowed the repeat, so the log
  fell silent, which reads as fixed, while the card still never moved. Tolerable for a write that
  fails visibly; not for a rule derived from the order, which would go on quietly judging moves
  against a board somebody rearranged an hour ago. One extra read per command, on a path a person
  drives rather than a poll, and the write that follows reuses it — which is what keeps the rule and
  the write agreeing about where a status goes.
- **The poller is never refused.** It calls because a card has *already* moved: somebody dragging one
  is the fact being mirrored, not a request to be judged, and a poll has nowhere to put a refusal.
  Refusing there would leave the board and the row disagreeing for ever.
- **It fails open.** No board, no card, no writer, or a board whose columns will not read, and
  nothing is refused. The rule comes from a list this bot did not write, so a GitHub outage must not
  take `/status` down for everybody.
- **Migration `0028` is not optional.** `tracked_items.status` is a non-native `sa.Enum`, so the
  database keeps a value the enum no longer knows — and SQLAlchemy then raises `LookupError` for the
  *whole query* rather than the one row. One surviving `READY_FOR_MERGE` would take every read of
  that table down: the poller, every command, every webhook. Rows become `IN_REVIEW`, which is a
  judgement rather than a default: the work has been reviewed and not merged. The downgrade is
  deliberately empty, because nothing records which rows to put back.
- **The stale GitHub label is now inert.** Repositories that already carry a `READY_FOR_MERGE` label
  keep it: nothing writes it and nothing reads it as a status any more, and `reserved_as` no longer
  protects the name, so `/label READY_FOR_MERGE` becomes legal. Deleting it on GitHub is a few
  seconds by hand; a cleanup path would be GitHub calls spent on tidiness.
- **This departs from `requirements.md`**, which lists `READY_FOR_MERGE` under Required Statuses.
  That file is left as written — it records what was asked for, and this records why the answer
  changed after a real board showed the requirement could not be met as stated.
- **`SHANNON_REQUIRE_PROVED_LINKS` now reaches the GitHub access gate.** An unproved caller was let
  through on their Discord role alone, which was deliberate and is now optional. Turning it on
  covers all eight commands that ask GitHub for permission, not only `/status` — wider than the
  setting's name suggests, and consistent, which is the point. Off by default. It is paired with
  whether the OAuth round trip is configured at all, because a deployment with no public URL cannot
  produce a proof and would otherwise refuse those commands for everybody, for ever.

## Four things the board and the commands disagreed about

- **🚩 A `/status` that landed mid-poll was undone.** The poller read the board, mirrored drafts, and
  only then read the columns it last saw. Mirroring drafts is Discord round trips, so that gap is
  seconds wide — and a command landing in it was compared **stale board against fresh memory**. The
  card looked as though somebody had dragged it back to where the listing said, so the poller
  mirrored that and reverted the command. `_move_tracked`'s own docstring states the invariant this
  broke: it acts on a card having *moved*, by comparing against the column it last saw, and a
  comparison whose halves were taken seconds apart cannot answer that question.
  - Two reads now, because they answer different questions. One taken beside the board listing, to
    compare against; one taken after the drafts, because a draft mirrored this pass has a row only
    then and the hand-over is what needs to see it. One read could not be both without being wrong
    for one of them.
  - Worth saying plainly: with `SHANNON_BOARD_MAY_SET_STATUS` off — the shipped default — the status
    survived but the **column** was still overwritten, and the rule that refuses a skipped column
    measures from exactly that column. So this was not dormant for anybody running the new rule.
- **A merged pull request had its thread handed back.** The repeat branch decides the lock from the
  wanted status alone, defended by the argument that *"a closed issue cannot reach here asking to be
  unlocked: the guard above refuses any status but DONE for one"*. That covered issues and only
  issues. A pull request has no such guard, so a merged one — thread shut by the webhook, row still
  reading `IN_REVIEW` because `PullRequestPolicy.status_for` leaves the status alone — reached it
  asking for a non-DONE status and was unlocked. Nothing shuts it again: `locked` answers None on
  every sync and `shut_for_state` wants a DONE the row does not hold. The state of the item decides
  too now. A reopened pull request is not closed, so the case the branch exists for still works.
- **A relink kept the old board's columns.** `/set_board` let go of every card id, on the argument
  that a card id belongs to the board it is on. A column name belongs to its board just as much.
  Kept across a relink it is wrong twice over: the poller reads a move where nothing moved, and the
  guard that stops the board overwriting a decision cannot fire, because it only arms when no column
  is remembered at all. `forget_cards` is `forget_the_board` and clears both.
- **A write that found no column kept trusting its own cache.** The complaint tells an operator to
  add or rename a column. They did, and nothing changed until the process restarted, while the
  once-per-board warning swallowed the repeat — so the log fell silent, which reads as fixed, while
  the card still never moved. Not finding a column is exactly when those options are worth doubting,
  so the entry is dropped then. `/status` no longer needs it, because reading the order refreshes on
  the way past; `/priority` does, because it writes with no rule to check first.

## `/status` offers the board's own columns

- **The picker is the board now, not a list of four.** `/status` autocompletes over whatever Status
  columns this server's board actually has, so somebody picks the column they are looking at rather
  than a word this bot chose. This bot's own four names stay behind them — but only for a status the
  board has no column for at all, because a board calling it `Todo` where this bot says
  `Not reviewed` means the same thing and offering both is two entries doing one job.
- **Which makes `In progress` reachable, and that was the whole point.** It and `In review` both read
  as `IN_REVIEW`, and the exact-name pass takes `In review` — so before this, no command could put a
  card in `In progress` at all. A board with two columns for one status had one of them permanently
  out of reach.
- **And it makes the skip rule simpler rather than more complicated.** The rule had to filter out
  columns nothing could be written to, or it demanded moves nobody could make: `Ready → In review`
  counted as skipping `In progress`, and the remedy was a move no command offered, so a card in
  `Ready` had no way forward. Every column is a step again, because every column can be picked. The
  filter is gone rather than merely unused.
- **One resolver for the write and the rule.** A named column beats the status's own mapping, and
  both the write and the rule that decides whether to allow it go through the same function. They
  used to agree only because both routes were the same call; a rule measuring to one column while
  the write went to another would refuse moves it then made.
- **What a picker costs, paid here.** A choice list is baked into the registration at `tree.sync()`,
  once, at boot, globally — so anything per-board has to be an autocomplete. Three seconds to answer,
  nowhere to put a refusal, and a callback that must parse what arrives because a suggestion is only
  a suggestion. Prose is refused with a sentence that names the four that always work, since
  somebody whose picker came back empty has otherwise been handed a text box and no vocabulary.
- **A column this bot cannot read as a status is not offered**, because offering it would be offering
  an entry its own callback then refuses. The picker asks `status_from_column`, which is the same
  function the callback asks, so the two cannot disagree about what is pickable.
- **One cached answer per server**, two minutes, on the same reasoning `RepositoryLabels` uses: a
  picker reads this on every keystroke, and the repository lookup and the GitHub read are held
  together so neither costs a character. Long enough that typing is one call, short enough that a
  column renamed a moment ago can be picked.
- **`/priority` is unchanged and stays a validated dropdown.** Three priorities are the same
  everywhere, so there is nothing per-board about them and nothing to be gained by giving up
  Discord's own validation.

## Starting a conversation log asks GitHub too

- **`/log_conversation` ends in a comment on somebody's issue**, which is a write to their
  repository — and it was the one command that made such a write without asking GitHub whether the
  caller may. A Discord role alone put a comment on GitHub under the App's name, and a role in a
  server says nothing about what GitHub has granted anybody. Nine commands ask now, where eight did.
- **`/stop_conversation` is deliberately still not asked about**, for the same reason it ignores the
  capture setting. Somebody may have started a log and since lost their write — a team change, a
  rename, a token nobody renewed — and refusing them the stop would leave a thread publishing itself
  with nobody able to say when to finish. Stopping writes nothing to GitHub in any case: it closes
  the row, and the comment already posted is already posted.
- **Asked after the role and after the defer**, which is what `github_allows` documents: it makes a
  network call and Discord allows three seconds for a first response, and somebody without the role
  should hear about the role rather than about a GitHub account they never linked.

## Tickets move on the board again

- **`/status` wrote the label and left the card where it was** (#179). A server that had run
  `/set_board` saw the thread say `Status set: IN_REVIEW` while the board went on showing the old
  column — the one place a reader of the board looks. Board linking worked; everything past it did
  not.
- **One flag was gating two things, and only one of them was its business.**
  `SHANNON_BOARD_MAY_MOVE_CARDS` decided whether the workflow was handed a board at all. Withholding
  it did stop the card being written, and also took `order_for` with it — so a deployment that
  merely did not want its board written to lost the rule that refuses a move the board's own column
  order forbids. Two failures from one switch, and the second had nothing to do with writing.
- **The flag now empties the writer instead**, which is where `HttpProjectBoards` already said that
  decision belongs: *"leaving it None makes 'no token means no board writes' a fact of the wiring
  rather than a check somebody could forget."* `move_card` already answered `NO_WRITER` for it. Both
  gates now mean one thing, and the board is read either way.
- **Turning it off costs the card write and nothing else.** The column order is still read, and a
  move that skips a column is still refused. That rule costs a read this bot already makes.
- **Default is now on**, because a board somebody linked is a board they want kept. It needs a token
  that may write — Projects: Read and write for an organisation's board, a classic `project` token
  for a personal one. A read-only token answers 403, which is logged and swallowed: the label, the
  row and the thread have all landed by then, so reporting a failure would report one that did not
  happen.
- **Pinned by a test that had to go the long way round.** The bug was one line of wiring no test
  could see — reverting it alone left all fifty-four green. `Container` exposes "only the pieces
  somebody outside the wiring asks for by name" and the workflow is not one of them, so the new test
  builds the real container, pulls `/status` out of `container.commands`, and drives a move that
  skips three columns with card writes off. `build_stack` grew an optional `settings=` for it, which
  it had hardcoded — part of why this wire was untestable at all.
- **Draft cards are unaffected and still refused.** `/status` addresses an item by
  `(owner, name, number)` and a draft has none, so this covers the cards that wrap issues and pull
  requests. The board moves a draft's own column, which is its status.

## A converted ticket's thread says so and is closed

- **A draft converted to an issue left its thread looking ordinary** (#184). The hand-over already
  happened — the pointer was let go of, a line was left behind, the thread was shut — but the line
  was a grey `-#` aside with no heading and no colour, so a thread that had ended read like a thread
  that had merely gone quiet. The issue asked for the treatment a closed issue's or merged pull
  request's thread already gets, and that is what this is.
- **It is a headed, purple panel now.** `### 🟣 Converted`, the issue's URL, and the same
  *"This thread is locked and archived."* sentence the closed and merged panels use — one wording
  for the lock across the whole bot. Purple because purple already means *this went somewhere and is
  finished*; red would read as abandoned, which a conversion is the opposite of.
- **`Accent.CONVERTED` rather than reusing `MERGED`**, because the enum asks for that: *"names say
  what the colour means"*, and every other shared colour has its own name. A converted card is not a
  merged pull request. Same value, so nothing about the rendering changes.
- **The colour is what made it a panel at all.** `Panel.of_text` carries no accent, and without one
  `layout` sends the whole thing as plain text with no bar. That is why the old line could not have
  been dressed up by rewording it.
- **It shuts, then speaks, then shuts again** — the opposite order to the relocation signposts, and
  the whole reason it may claim the lock. Those lines go in *before* the shut because posting
  reopens an archived thread, and the cost of that order is they cannot know whether the lock
  landed, so they never claim it. This one is an end state and does claim it, so it has to ask
  first. The second shut puts back what the post reopened, the way every write path here does.
- **A refused lock costs the sentence, not the signpost.** A server without Manage Threads still
  gets the line saying where the work went — that line is the only thing that will ever tell a
  reader of this thread anything — minus the claim it can no longer stand behind.
- **It does not offer a fix that cannot work.** The state changes answer a refused lock with *"the
  bot needs Manage Threads"*, which is worth saying to somebody who just ran a command and is
  looking at the thread. This is a poller: nobody ran anything, nobody is watching, and the pointer
  is already gone, so granting the permission would never make the hand-over run again. Silence was
  the honest answer, and it is what `format_state_change` itself does for a thread it could not shut.
- **One handler around the post and the second shut, not one each.** A third `except` could not be
  reached by any test — a failure of the second shut needs the first to have succeeded, and neither
  fake switch can say that — so its log line would be unreachable under the coverage floor. Nothing
  may escape either: this runs before the cards that have moved are moved, so an exception here
  would cost every one of them for the whole pass.
- **The lock is terminal by construction, so nothing guards it.** `TicketPolicy` answers `None` to
  `shut` and `False` to `shut_for_state`, `KeepsThreadsShut` only ever shuts, `_wake` clears
  `archived` alone, and `/status`, `/label` and `/regenerate` all refuse a ticket. Nothing in the
  project can reopen that thread, so the panel's sentence cannot go stale.
- **The lock is deliberately not written to the row.** `forget_thread` nulls `discord_thread_locked`
  in the same statement as the pointer, so it could only be recorded before the hand-over and would
  then be wiped by it. Nothing needs it: nothing posts into that thread again, so nothing ever asks.
- **The test that looked like it covered this covered nothing.** `(thread, True) in threads.shuts`
  records transitions of `locked`, and the second shut changes only `archived` — so it passed
  whether the re-shut existed or not. It is now the state the thread is left in, plus `shut_calls`
  against `shuts` to pin shut → post → shut. Three more of the eight were weak the same way: both
  negatives watched `posts`, which under shut-first is no longer the first thing to happen, so a
  regression that locked a live draft thread on every poll would have passed them unchanged.
- **`/refresh tickets` still does not hand over**, deliberately. It filters on `is_draft` and a
  converted card is not one, so the poller remains the only detector — which catches it within the
  minute on any deployment that polls. Sharing the hand-over would mean lifting it into a leaf
  module for the benefit of a configuration that has turned polling off.

## An edited comment is edited in the thread

- **A comment edited on GitHub left Discord showing text that existed nowhere any more** (#165).
  The thread is where people are actually reading, so a typo somebody fixed, a correction, or a
  name somebody added never arrived. The screenshots on the issue are a mirrored comment beside the
  edited GitHub one it was supposed to be.
- **This reverses a decision, and the old reason is worth keeping on the record.** The gate said
  *"edits and deletions are not mirrored, so a comment in Discord is a record of what was said when
  it was said"*. That is a defensible rule for an archive and the wrong one for a thread people are
  talking in. A mirrored note now tracks what its comment **says**.
- **Three note kinds, one mirror, one gate change.** `issue_comment`, `pull_request_review` and
  `pull_request_review_comment` all accept `edited` now. Covering only the first would have left
  review bodies stale while deleting the justification for it. Each parser gates on the same
  frozenset the router does, so adding the action opened both at once.
- **Deletions stay out.** The mirrored message is where a conversation happened and people reply
  under it, so removing it would take those replies out of their context — and nothing would ever
  put it back. `dismissed` reviews stay out too: that changes where a review stands on GitHub, not
  a word of what it says.
- **The message id is now written down**, because there was nothing to edit. `mirrored_notes`
  recorded that a note had been mirrored and never where, and the id the post returned was thrown
  away. Migration `0029` adds it, nullable with no backfill: null means a note mirrored before the
  column existed, and an edit for one of those says so rather than posting a second copy under the
  stale one. It self-heals as comments arrive.
- **It cannot be derived later**, which is why it is recorded at all. GitHub's comment says nothing
  about which Discord message holds it, and Discord cannot be searched for the message mirroring a
  given one. The only moment the two are in scope together is the instant the post returns.
- **The claim already told a create from an edit, so no second guard was needed.** A claim that
  fails means the note is in the thread, which is the one circumstance in which there is a message
  to rewrite. A claim that succeeds means there is not — so an edit of a comment whose own delivery
  never arrived falls through and posts it, repairing the gap instead of dropping it.
- **A redelivered edit needs no guard of its own.** Writing the same content over the same message
  twice is the same as writing it once, which is the whole reason an edit takes no claim.
- **Nobody is pinged by an edit, and that is Discord's rule rather than a choice made here.** An
  edit notifies nobody whatever it says. So everybody the comment names keeps their mention and not
  one of them is rung again for a correction. `revise` is not even offered an allow-list, because
  offering one would imply it could ring somebody newly named, and it cannot.
- **Somebody added by an edit still shows up as the tagged individual.** The rewrite is rendered
  from the maps built out of the body *this* delivery carries, so a name linked to a Discord account
  at any point resolves now — they appear exactly as they would had the comment named them from the
  start. They are tagged, not alerted.
- **A message somebody deleted in Discord is left deleted.** No replacement is posted, unlike the
  metadata block, which rebuilds itself: the block is a thread's header and a thread without one is
  broken, while a mirrored comment is a record of something said, and a message a person removed
  from their thread is not one to put back under them.
- **The rewrite shuts the thread again afterwards.** Editing reopens an archived thread exactly as
  posting does, so without that, editing a comment on a closed issue would drag its thread back
  into the channel and leave it there. People edit comments after closing.
- **A declined note that becomes worth posting now gets posted.** A `commented` review wrapping
  nothing but inline replies earns no message and takes no claim, so one later edited to add a body
  is posted on the edit. That is right — it has become worth posting — and it is a change beyond the
  literal issue, so it is written down here.
- **Three tests that asserted the opposite are now the other way round**, and one that used
  `edited` as its example of a *refused* action had to find another: the parser still refuses the
  actions that reach no thread, and those must stop before the hook beside them rather than after.

## An author is told when their own pull request changes state

- **The one person a draft switch did not reach was the one it belonged to** (#161). Marking a pull
  request ready for review rang every reviewer and assignee on it and said nothing to its author —
  because the author had pressed the button, and the rule dropped whoever did that.
- **The rule was right about everybody except the author.** *"The initiator is dropped because they
  know: they pressed it"* holds for a maintainer marking somebody else's work ready; they just
  acted. It does not hold for the author, because an author pressing that button is not a corner
  case, it is the ordinary one — and what changed is not only an act they performed but the state of
  their own work.
- **So the drop now spares the author and nobody else.** A maintainer who presses it is still left
  out. An author is told whether or not they pressed anything, which keeps the case the old rule was
  built for — *"a maintainer marking somebody else's pull request ready is exactly when its author
  wants telling"* — working exactly as it did.
- **Both halves, on purpose.** Ready-for-review and back-to-draft share one audience function, so a
  rule that held on the way out of draft and not on the way back would be one nobody could remember.
- **A self-marking author is named twice in the one line**, and that is accepted rather than worked
  around: once as the mention that rings them, once in the sentence as the person who acted. The
  sentence names them through `_account`, which is plain text and rings nobody, so the repetition
  costs a word — where teaching the renderer to spot the overlap would cost a rule in the one place
  that has no business knowing who pressed what. **Nothing about the formatter changed**; all 25 of
  its tests were untouched by this.
- **`/mentions off` is still the answer for anybody who would rather not hear about their own
  button.** That is where the choice belongs, and it is the same answer the CI path gives for a run
  it deliberately tells the pusher about.
- **Three docstrings that compared the two rules were corrected.** `audience.py`,
  `formatting.py` and a test in `test_check_results.py` all explained themselves as the *opposite*
  of the draft switch's drop. They now say the two differ by degree: the draft path spares its
  author and still drops anybody else who acted. Those comments are the only places the rules are
  compared, so they are where a reader goes to understand either one.
- **One test now carries the drop on its own.** Every other case on this path has the author
  pressing the button, and the author is never dropped — so
  `test_whoever_pressed_the_button_is_not_rung`, where a reviewer presses it instead, is the only
  thing exercising that arm of the rule. Its docstring says so, because deleting it would leave the
  branch unexercised and nothing else would complain.
- **A test whose name stopped being true was renamed.** There is no longer a pull request "with
  nobody on it": the author is always on it. What it holds now is that the line is said at all with
  both lists empty, which is the case the sentence has to survive.

## Every message shows the formatting it was written with

- **Only the first message in a thread rendered a GitHub body properly** (#166). A comment, a
  review, an inline note on a diff and a commit description all arrived with their markdown
  backslashed into literal characters — `\#\# Repro steps`, `\- run \`make test\`` — while the
  block at the top of the same thread showed the same text as what it meant.
- **It was a documented scope rather than an oversight**, which is why the fix is a widening and
  not a patch. `rich_text` opened with *"this keeps most of it, for the description block alone"*.
  Two converters existed and each body went through exactly one.
- **One converter now, with the two things the description had hard-coded as arguments:** the
  preview limit, and what becomes of images. Nothing about the top block moved — its defaults are
  what it always passed, and it has only ever had one caller.
- **Nothing that was refused is allowed now.** The guarantee — *"every `](` in what comes out is
  one this module wrote, and points at a host GitHub serves"* — is asserted over three thousand
  characters of generated text, so it is a property of the transform and not of where the text came
  from. Widening the callers could not widen what gets out.
- **Images in a note become links, not a gallery.** A gallery under every screenshot-heavy comment
  is noise, and a commit carries no repository, so the private-repo gate a card's pictures go
  through would have nothing to read. Only the bang is dropped, which hands the rest to the same
  host rule every other link gets — an address off GitHub is named rather than followed.
- **Two live defects went with it**, both measured rather than assumed. A body with a blank line
  before a bullet list published a stray backslash on a line of its own and left the bullet
  unescaped anyway. And a list written with `+` arrived as a paragraph of plus signs: GitHub reads
  one as a bullet, Discord does not, and nothing escaped it either.
- **Forging the bot's own subtext got harder, not easier.** `-#` is Discord's small grey text and
  every footnote this bot writes uses one. It was dead by accident before — the `-` happened to be
  escaped — and is broken deliberately now, by the rule the description block already had.
- **A mention inside a code span is left alone, which is what GitHub does.** The divergence was
  written down rather than discovered: the escaping turned the backticks into literal text before
  the swap ran, so there was no span left to respect. Keeping the backticks made respecting them
  possible and ignoring them untenable — a `<@id>` inside a code span is shown by Discord as the
  text it is, while the notification is delivered anyway off the raw content. A ping with nothing
  to see.
- **The reader and the renderer go through one function.** The note path decides which names to
  look up and the renderer swaps them in; the two must be handed the same string to the character,
  and a disagreement is silent in both directions. They used to be two spellings of one recipe and
  are now one call each to `as_note_text`. The pipelines really do differ: the rich conversion
  strips HTML comments before it cuts, so a name sitting behind a long template is inside the
  window for one and past the cut for the other.
- **The test guarding that was rigged, and is not now.** It derived the string itself with the old
  recipe, so moving production would have left it passing about a string nothing produced. It asks
  the production function now, and an integration test covers what it structurally cannot: whether
  the two callers derived the same string at all.
- **A review of nothing but an unfilled template no longer posts a header over an empty block.**
  The worth-posting gate judged the raw body, where an HTML comment is truthy; it judges the shown
  text now, the same correction the description label made for itself.
- **One row builder for all three blocks.** The `**Label:** value` shape was written out twice and
  the second copy was a ticket's, three rows deep and drifting — which is the duplication the issue
  named. A row a block has no data for is left out by not being passed rather than passed empty and
  filtered, so there is no branch nothing can take.
- **A ticket's block gained `Type` and `Last Updated`** and nothing else. The board sends a card's
  timestamp and the block was throwing it away. `Author`, `Assignees`, `Tags` and `Priority` stay
  off because the board read fetches Title and Status only, so each would read `None` for ever;
  `State` stays off because a ticket's is open and nothing can close it, a board column not being a
  closed state. A description is not withheld but impossible — a board item carries no body text.
- **`requirements.md` is amended rather than overruled in silence**, the way it already was three
  times over for the pull request block.
- **`format_ticket` had no unit test at all**, which is how the duplication sat there unnoticed: it
  was covered only end to end, by one assertion comparing three lines against a list. It has its
  own file now, and most of it is about which rows are left out and why.
- **Deliberately untouched:** check results, the commit subject, job names, labels and file paths.
  Each is inside a code span or a `**`-matched line by explicit design, and rendering any of them
  would unbalance its line or let GitHub-authored text build a link. `format_commit` also still
  takes no mentions map, which is a requirement rather than an oversight.

## A ticket carries its board metadata, and says when it changes

- **A card's thread showed five rows and announced nothing** (#182). It was not a rendering gap: the
  board read asked GitHub for Title and Status alone, and said so - *"nothing reads a card's
  priority back, so naming Priority here would send a field per card per poll that nothing
  parses"*. Something reads them all back now, so the read asks for them.
- **Verified against a real board before a line was written.** The issue's screenshots did not come
  through, so the field list was confirmed with a read-only probe of the live board: every one of
  the nine fields is readable over the existing REST path, no GraphQL and no new client.
- **The probe caught two things the issue text would have got wrong.** The field is `Story Point`,
  SINGULAR, and it holds zero-padded single-select options rather than numbers - the plural anybody
  would write by reflex matches nothing, silently, on every card for ever. And `creator` and
  `created_at` are top-level keys on the project ITEM rather than project fields, so they are there
  whatever fields a board has.
- **It also corrected something this project had written down as impossible.** The ticket block's
  docstring said a description was *"not withheld but impossible: a board item carries no body text
  at all"*. True of a card wrapping an issue, whose body reached its thread from its own webhook -
  and false of a DRAFT, which keeps its text under `content.body` and has nowhere else to keep it.
  A real draft card had `"test description"` sitting right there. The block shows it now, through
  the same conversion every other body goes through.
- **Zero new parsers for four of the fields.** `mapping.actor`, `actors`, `labels` and
  `parse_timestamp` already tolerate a missing object, a null and a wrong shape, so creator,
  assignees, labels and the timestamps are calls rather than code. Only the iteration field needed
  one, because its shape is nobody else's.
- **A board without these fields still reads.** The names belong to whoever owns the board, so a
  missing field is a row the card has no value for and never a read that fails. The rule #166 set
  holds: a row with nothing in it is left out rather than rendered `None`.
- **`mentions` is wired through and `priority` still is not.** A card names a creator and assignees
  now, so a linked person renders as a real mention; a card's priority is the board's single-select
  and arrives on the snapshot, where the row's label-derived one is `UNSET` for a draft whatever the
  board says.
- **The assignee notifier is deliberately still off for cards.** `TicketPolicy.assignments` answers
  nobody, and that is now a decision rather than a fact: it feeds the ledger that pings somebody the
  first time they are put on an item, and answering would ring every assignee on a whole board at
  once. The refresh wiring already guarded against exactly this - *"a card that one day carries an
  assignee cannot start notifying a backlog by inheriting a default"*.
- **One message lists everything that moved**, rather than one per field. A board read sees a card's
  fields together, so dragging a card and setting its points is one action and one notification;
  the webhook-driven announcers only look granular because a webhook arrives per change.
- **Migration `0030` stores what a reader was last shown**, as one JSON column rather than a column
  per field. The set of fields belongs to the board owner - they can add an `Area` this afternoon -
  so a column apiece means a migration every time somebody does.
- **A card seen for the first time says nothing.** Null means never recorded, which is what stops
  every card on a board announcing every field it has the minute this deploys. **Recording still
  happens on that first poll**, which is a distinction worth having in writing: an earlier cut of
  this skipped the write along with the line, left the baseline unwritten, and slipped every
  announcement by a poll. Four tests caught it.
- **Recorded first, said second.** A poller is a loop rather than a queue, so a Discord refusal
  after the write costs that one announcement - where a refusal before it would repeat the same
  line every minute until somebody fixed the permission. The test proves it by polling again
  afterwards and finding nothing left to say.
- **Nothing is claimed in `mirrored_notes`.** The stored values are the guard: a poll comparing a
  card against what it just wrote finds nothing moved, which is the work a claim would do in one
  query instead of two.
- **The fixtures are observed, not invented.** Every payload shape in the new parse tests was copied
  off the wire from a real draft on a real board, which matters more than usual here: two of these
  shapes were guessed wrong in planning before the probe settled them.

## A card reports every field it was asked to

- **`Created` and `Updated` are announced now, which completes issue #182's list.** They were shown
  in the block and left out of the change message, on the argument that a created-at cannot change
  and an updated-at changes whenever anything else does. The issue said *"updates to all aside from
  creator"*, and that is what it now does.
- **Which made two more fields necessary rather than optional.** The poll only looks at a card whose
  timestamp moved, so `Updated` differs on every message there is - and on its own it would report
  that a card changed without saying what. `Ticket Name` and `Description` are the two edits that
  move a timestamp without moving anything else watched, so they are watched too. A message carrying
  nothing but a timestamp is the rare case now, and it means what it says: GitHub re-stamped the
  card and nothing a reader can see moved with it.
- **A title or description edit used to be completely silent.** The block was rewritten in place and
  Discord says nothing about an edit, so renaming a card changed the thread's first message and told
  nobody. That was a gap, not a decision.
- **Every value in a change message is cut to eighty characters**, which stopped being optional the
  moment a description became one of them. A description runs to seven hundred characters on its
  own; eleven fields carrying two values each would have put the message past what Discord accepts
  and cost the whole thing rather than the extra words. The block above carries every value in full,
  which is what makes a short form the right one.
- **The timestamp renderer is public now rather than copied.** A change message shows a date the
  same way the block does, and the alternative was a second copy of Discord's timestamp syntax in
  the poller - which is the duplication #166 was about.
- **Four tests inverted and two arrived.** The ones asserting silence for a re-stamped card and for
  a creator change now assert what the message says and what it does not; the refusal test proves
  its record landed by the absence of the PRIORITY it had already written, rather than by an empty
  thread. The new ones cover a renamed card and a rewritten description.

## A board poll that costs nothing, so it can happen thirty times as often

- **A ticket reached Discord in thirty to forty-five seconds; it now takes about three.** The
  pipeline was never the problem, which is worth saying plainly because the issue asked whether it
  should be rebuilt. A webhook and a board poll run the *same* `ItemSyncService.sync()`. The whole
  of the difference was the clock: a webhook is queued and collected by a worker polling every two
  seconds, and a board was read every sixty. A change lands uniformly inside that window, so the
  average wait was half of it - thirty seconds, which is exactly what was being reported. Nothing
  was restructured, because nothing needed to be.
- **The board read is conditional now, and that is what paid for the interval.** GitHub honours
  `If-None-Match` on the project items endpoint, and a 304 to it carries no body **and spends no
  rate-limit budget** - measured against the live board, not assumed: ten conditional polls two
  seconds apart left the remaining-requests counter untouched. So thirty times the passes cost no
  more per hour than sixty-second polling did, and an idle board now costs one request and nothing
  else where it used to cost a megabyte.
- **An unchanged board answers out of memory, and that is sound rather than hopeful.** A 304 proves
  the body was byte-identical and parsing is a pure function of the body, so re-parsing could only
  produce what is already held.
- **Nothing downstream behaves differently.** The saving is in the transport, deliberately. Every
  comparison the poll makes, every retry it owes, and every card still waiting for a thread is
  reached exactly as often as before - so the one question a change like this has to answer, which
  is "what might a cheap poll now skip?", has the answer "nothing".
- **A validator is kept only for a board that provably arrived whole.** GitHub's ETag hashes one
  response body, so a board over a page cannot be checked without downloading it, and - the part
  that would have been a real bug - a FULL page cannot prove there is nothing behind it. A board of
  exactly a hundred cards that gains one leaves page one byte-identical, and a 304 carries no Link
  header to ask with, so trusting that validator would have hidden the new card for ever. The rule
  is one unfull page or no caching, and the test that pins it is the most important one added.
- **A board too big to check cheaply is polled on the old clock instead.** Reading a megabyte every
  two seconds is the one way this change could have cost more than it saved. Such a board gets
  slower rather than dearer, which is the direction a surprise should fail in, and it says so in
  the log once. The board this runs against has eighty cards against a page of a hundred, so that
  day will come and should not be a mystery when it does.
- **Two warnings that fire once per poll are now loud once and then quiet.** Neither answer is
  cached, by an earlier decision worth keeping, so both repeat on every pass - which the new
  interval would have turned from sixty lines an hour into eighteen hundred. A warning repeating
  that often is one whoever reads the log learns to scroll past.
- **What stays unfixable is documented rather than worked around.** GitHub delivers no webhook for
  a user-owned board: `projects_v2_item` is organisation scope and in public preview. So polling is
  structural and there is a floor, and `requirements.md` now states what the floor is, why the
  interval can be as short as it is, and the one thing that would remove it - an org-owned board
  and a `projects_v2_item` subscription. The rejected alternatives are written down beside it, so
  GraphQL and per-card concurrency do not have to be re-argued: GraphQL would trade a megabyte for
  spending budget on every poll where a 304 spends none, and discord.py serialises thread creation
  per channel anyway.

## A board is authorised by a person, not by one shared token

- **Every project board in every server was read and written through one classic personal access
  token belonging to one human account.** Scope `project`: read and write across every project that
  account could see. Nothing scoped it per server - the credential supplier took the board's owner
  as an argument and threw it away - so a card moved from Discord appeared on GitHub as the token's
  owner whoever had asked for it, and one leaked token was write access to every board that account
  could reach. Issue #170.
- **Each person authorises for themselves now.** `/authorise_board` hands out a one-time link, the
  same shape `/link` already used, and what somebody grants is used for exactly two things: a board
  they link is read under their authorisation, and a card they move is moved as them.
- **It had to be a separate OAuth App, and that is forced rather than chosen.** GitHub publishes no
  App permission for a user-owned Projects v2 board - its Projects permission is organisation-level
  only - and granting an installed App an organisation permission suspends its event delivery until
  an admin accepts, which would stop every webhook in every registered repository. OAuth scopes
  have neither problem, and `project` covers user and organisation projects alike. The registration
  is additive: it touches nothing about the existing App and needs no reinstall.
- **The first credential this project stores, and the only encrypted column in the schema.**
  Everything else it keeps about somebody is a fact *about* them; this is a thing that *acts as*
  them. Encrypted with a key held in the environment and never in the database, so a stolen copy of
  the table is worth nothing on its own. `cryptography` was already a dependency, for the App's own
  JWT signing, so nothing was added to get it.
- **A key is a comma-separated list, newest first.** The cipher writes with the first and reads with
  any, so rotating is "put the new key in front, deploy, drop the old one next deploy" rather than
  every person who linked a board doing it again. A row that will not decrypt counts as absent and
  says so once, naming the setting and never the key or the ciphertext.
- **An unusable key means boards are off, not a process that will not start.** A lock added over a
  working system must not become the reason the system stops: taking webhooks, deliveries and every
  other server down over a board setting would be a far worse failure than the one it guards
  against.
- **`/set_board` refuses without an authorisation, and records whose it was.** A board linked on
  somebody else's credential would put a server straight back where it started. Clearing the board
  forgets the credential with it, and the reply says the honest half - forgetting this copy is not
  revoking the grant, and only the person who granted it can do that.
- **One round trip learned a second application rather than growing a second copy.** The
  verification service was already parameterised by OAuth client; what was new was making the client
  and the scope follow the purpose, which the state machine could already answer because it consumes
  the state before it spends the code. One callback route, one single-use rule, one place that knows
  expired and spent and never-issued must all say the same thing.
- **Identity links are byte-identical.** `/link`, `/register` and `/unregister` still ask for no
  scope at all, which is a security property rather than a tidiness one: a GitHub App's user token
  with the default empty scope can call `GET /user`, and that is the whole of what they need. A test
  holds both arms.
- **Thirty-one tests, and the ones worth naming are about what is not there.** The stored secret is
  asserted against the raw column rather than through the thing that decrypts it; the token appears
  in no log line at DEBUG across the whole round trip; a row written under another key reads as
  absent; the same token encrypts differently each time, so two rows cannot reveal that two people
  authorised the same account; and the command takes no argument that could name anybody but its
  runner, because the authorisation URL is a bearer credential.
- **`SHANNON_GITHUB_PROJECT_TOKEN` is marked deprecated rather than deleted**, because it is still
  what reads a board until the switch-over lands. Its note says to delete the line *and revoke the
  token*: removing a credential from a file leaves it live.

## The shared project token is gone

- **`SHANNON_GITHUB_PROJECT_TOKEN` is removed, and so is the only thing that could hand this bot a
  credential seeing everything.** `_OneToken` existed to make a personal access token look like a
  token supplier; its own docstring called a second such thing "a second way to end up back where
  this project started". There is no first way now either. Issue #170.
- **A board is read under the authorisation of whoever linked it, resolved per BOARD and never per
  owner.** That distinction is the one thing in this change that would have been worse than what it
  replaced: `linked_to_board` refuses two repositories on the same board, but two servers may link
  two *different* boards owned by the same account — so an owner-keyed lookup would have read one
  server's board under the other server's member's grant. A user credential crossing a tenancy
  boundary is precisely what the authorisation was for.
- **A card is moved as whoever moved it.** `tell_the_board: bool` became `acting: int | None`, one
  parameter doing the work of two, because "do not write to the board" and "nobody is writing"
  turned out to be the same fact said twice. The poller passes None, which is both the mechanism
  and the truth: it runs *because* a card moved, and no member asked.
- **The board's write client carries no credential at all.** Every write passes an explicit
  authorisation, and an explicit credential wins over whatever a client would attach — so a write
  with nobody behind it goes out anonymous and GitHub answers 401. The rule is a fact of the wiring
  rather than a check somebody could forget, and it is strictly narrower than the client it
  replaced.
- **`/status` refuses up front where the mover has authorised nothing**, rather than logging and
  swallowing after the labels, the row and the thread have landed. That inverts the clause the
  module already had in writing — *"a warning attached to a fix the caller cannot make is noise"* —
  and the inversion is the justification: this caller **can** make the fix, in one command. It stays
  silent where there is no card, and where the deployment has board writes off, because asking
  somebody to authorise a write that will not happen is worse than saying nothing.
- **The boot check is keyed to something a container can see.** The old one was keyed to
  `SHANNON_GITHUB_PROJECT_NUMBER`, which `/set_board` had already made obsolete, so a deployment
  that linked boards with the command got no check at all. The new one names a half-configuration
  in either direction. It cannot ask whether a board is linked — `build_container` has no event loop
  and no connection — and that limit is stated rather than papered over: an unauthorised board finds
  out on the poll path, per board, once.
- **Four copies of `project_owner or <the repository's own owner>` became one.** The fallback is not
  arbitrary in any of them — an empty owner used to send a board write out with no credential, and
  the poller read the resulting 401 as permanent and wrote the card off for good — so it is written
  down once, in `domain.board`, with the reason beside it.
- **The three unreadable-board handlers now share one name for what they catch.** Their control flow
  genuinely differs and stays separate; what was duplicated was the exception tuple and a diagnosis
  that named a setting which no longer exists. Both are in one place, and the advice names the two
  commands somebody can actually run.

## One command for a board, and one click to link it

- **`/set_board` and `/authorise_board` were one job done as two commands.** A board is read as
  whoever linked it (#170), so linking one for the first time meant `/set_board`, a refusal,
  `/authorise_board`, a trip to GitHub, and `/set_board` again - and undoing it was split the same
  way, with the two places that said how disagreeing with each other. Issue #201.
- **`/board` has five halves.** `link` and `unlink` take the tier that speaks for the server;
  `authorise` and `show` take `BOARD_ROLES`, the tiers whose authorisation is ever actually used -
  linkers and card movers - which is the same two today, written as a union so a change to either
  says what it does to the other. `withdraw` takes none, because deleting a credential that is yours
  must not depend on a role you may since have lost. Like `/link`, the factory keeps its gate and
  its own tests hold the tiers, and `UNGATED` is `{"mentions"}` again.
- **Linking is one click.** With no authorisation yet - or one the board will not open with -
  `/board link` hands out one link that remembers the board chosen, and following it authorises and
  links: the shape `/link` already had. The board rides on the pending row (migration `0032`), never
  in the URL. The page the browser lands on says which board is mirrored now, or why it is not, and
  keeps the authorisation either way, because the sign-in itself worked; anything unexpected is
  logged and still answered 200 rather than shown as a server error.
- **The board was opened and listed as the App, not as the person.** The check that a board exists
  and the picker both sent no credential, which the client fills in with the App installation's
  token - and the App holds no Projects permission. So a private board could not be linked or even
  offered, and the refusal blamed "your GitHub authorisation", which had never been sent. Both go
  out as the person choosing now, on every page of a listing, and a test reads the header off the
  wire. With no authorisation at all the picker offers nothing and asks GitHub nothing.
- **A board's own reads refuse before any request when nobody's authorisation stands behind it.**
  An empty credential was never "anonymous" on its way through the client: it was the App
  installation's token, which only failed because the App holds no Projects permission today. The
  refusal is the same exception a 401 raises, so no caller needed a new branch.
- **A board is told apart by whose it is.** The row stores its owner as null where it is the
  repository's own, and the comparison never resolved that. Two servers each linking their own
  account's #1 were one board, so the second was refused and told the first one's repository name;
  one server naming another's board by its owner was a different board, so it was allowed - and the
  poll, which finds a board's credential by the board, then read it under the wrong server's member.
  The owner is resolved in one query now, case-insensitively, for the taken-check and the poll alike,
  and a board two rows still claim is read as nobody's until one of them lets go.
- **A refusal names no other server.** "Another server already mirrors that board" replaces the other
  repository's name, which let anybody who could link a board list other servers' repositories,
  private ones included, one board number at a time.
- **The picker remembers one member at a time.** A listing made under one person's authorisation
  includes their private boards, so the cache is keyed by owner, server and member, and expired
  entries are let go when a new one is kept.
- **The scope GitHub granted is checked.** GitHub lets a person grant less than was asked and
  issues a token all the same. A board sign-in short of `project` now keeps nothing and says so,
  where before it was kept and found out later as a card that would not move.
- **No scope was added.** `project` covers user and organisation boards; no Projects v2 document
  asks for `read:org`; and `repo`, the only scope that might let a card wrapping a private
  repository's issue be read, is full control of every private repository the person can reach.
  An organisation's board needs the organisation to approve the OAuth App, which is not a scope,
  and the sign-in text says where to press Grant or Request.
- **A deployment with no encryption key no longer sends anybody to GitHub.** `usable` existed for
  exactly that question and nothing asked it.
- **Unlinking says whose authorisation went**, which the #170 entry above said it did, and it did
  not. The grant is forgotten after the unlink commits, so a failed unlink forgets nothing.
- **Input that crashed the command is a sentence now.** A digit from another script got past the
  parser and failed on the way to an integer; an eleven-digit number reached Postgres and came back
  as "Something went wrong here"; an owner of any length was written into a 255-character column.
  Owners are held to GitHub's own login shape - underscore included, which an Enterprise Managed
  User's login carries - and a long paste is cut before it is quoted, so the sentence after it
  still arrives.
- **A pasted board URL with a view on it is a board.** Boards open on `/projects/6/views/1`, so that
  is what the address bar holds - and it was refused as "not a board" all along, under a comment
  saying views were accepted.
- **A long board title no longer empties the picker.** Discord refuses a choice name over a hundred
  characters by showing nothing at all, so labels are cut, at the end, where `#6` survives.
- **Relinking the same board keeps every card pairing.** One click made "link the board this server
  already mirrors" the ordinary case, and forgetting there threw the pairings away for a poll to
  rebuild. The forget also moved after the GitHub read, so it no longer holds row locks across one.
- **A revoked grant reads as a board that will not open**, with a fresh link, rather than GitHub's
  raw sentence about a `/users/` path - the account lookup is folded in with the board itself.
- **`/board show`** says which board is mirrored, who linked it - by their Discord account, never
  their GitHub login - whether it still opens with their authorisation, whether another server
  claims it too, and whether the asker has authorised.
- **`/priority` refuses up front like `/status`** where the mover has authorised nothing. It wrote
  the label, failed the card write for want of a credential, and swallowed that under a reply saying
  it had worked. Both refuse only where there is a write to make, which now includes the board
  having a field for the state at all: GitHub's default template ships no Priority field, and an
  unauthorised `/priority` there was refused for a write that could never happen. The board is
  asked last, read as the board is read, so a member who has authorised pays nothing for it.
- **A card move never goes out with an empty credential.** Somebody with no authorisation who gets
  past the refusal - board writes off, or no field to write - has nothing sent at all, where the
  write used to be attempted with a credential the client filled in with the App's.
- **An unreadable board is said once, not every pass.** The poll runs every couple of seconds since
  #189, and a board nobody's authorisation stands behind - every board linked before #170, until
  somebody links it again - put a warning in the log on every one. Loud once per board now, then
  DEBUG, and loud again if it reads and then breaks.
- **`SHANNON_GITHUB_PROJECT_NUMBER` no longer names a working board, and says so.** It could not
  have since #170: a board is read under the authorisation of whoever linked it, and a board named
  only in the environment has nobody recorded against it. The docs still called it a default; they
  say what it is now, and the container logs an error at startup while it is set. Removing the
  setting and the poller's arm for it is left for its own change.
- **Every test that assumed a flat command walks groups now**: the Discord-limits test, the gate
  table, and the words test - which also requires `/board` to be followed by a real subcommand, and
  reads the OAuth page, where a stale `/set_board` had sat unseen since #170.
- **Discord permission overrides set on the two old commands do not carry over**, and one set on
  `/board` hides `withdraw` too, because Discord applies overrides per top-level command.

## A link signs in only the member it was issued for

- **A forwarded link signed its issuer in as whoever clicked it.** A link pointed straight at
  GitHub's authorize page and its callback trusted nothing but the state, and GitHub skips its
  consent page for an application somebody has already authorised. So a link forwarded to such a
  person was finished by them, without them seeing anything, and recorded as the issuer: a name
  under `/link`, the evidence `/register` and `/unregister` act on, and for a board a `project`
  token that acts as whoever clicked. Every purpose shared it. It dates from #144 and #170, and
  #201 made it worth more by making private boards linkable. Found reviewing #201.
- **A link opens on this bot now, and goes through Discord first.** `/oauth/start` leaves a cookie
  and sends the browser to Discord, asking for `identify` and nothing else. `/oauth/discord/callback`
  hears which account is holding the browser, and only if that is the member the link was issued
  for is the browser written down and sent on to GitHub. Anybody else is refused with nothing
  recorded and nothing asked of GitHub, and the log names the issuer, never whoever followed it.
- **Every state that leaves this bot is sealed to the cookie.** `S.mac`, an HMAC keyed by the
  cookie, one per leg, so nobody can push a round trip of their own into somebody else's browser:
  they cannot compute the seal for a cookie they do not hold. The row keeps a hash keyed by the
  cookie (migration `0033`) and never the cookie, and a link is spent by that browser alone - the
  state on its own completes nothing.
- **The cookie is `__Host-`, Secure, HttpOnly and Lax**, for as long as a link lives. Opening a link
  writes nothing, so a link preview costs nothing, and two links in one browser share the cookie
  rather than knocking each other over.
- **Two new settings, and no link without them.** `SHANNON_DISCORD_CLIENT_ID` and
  `SHANNON_DISCORD_CLIENT_SECRET`, from the bot's own application, with
  `<SHANNON_PUBLIC_BASE_URL>/oauth/discord/callback` added there as a redirect. Unset, every command
  that hands out a link refuses - failing closed - and the container says so at startup, naming the
  redirect. `configured` still means the App alone: two services read it to decide whether
  `SHANNON_REQUIRE_PROVED_LINKS` is enforced, and folding Discord into it would have switched that
  off on exactly the deployments that had not set Discord up.
- **A link handed out before this cannot be finished.** It pointed straight at GitHub and nothing
  ever bound it, so it reads as expired, which costs ten minutes at most.
- **What a forwarded link already recorded is not undone by this.** Rows written before it in
  `verified_identities`, `user_links` and `board_authorizations` are worth a look for a login that
  does not belong to the member it sits under.

## A board link asks Discord for the role again when it is followed

- **The role was checked once, when the command ran.** A board link does something the moment it
  is followed - it keeps an authorisation that acts as the member, and `/board link` points the
  server at a board - and it can be followed up to ten minutes later. A role taken away in between
  went unnoticed. Found reviewing #201.
- **The tier the command was gated on rides on the row** (migration `0034`): `/board link` writes
  the tiers that link, `/board authorise` the tiers that authorise. Following the link asks Discord
  for the member as they are now, puts them through the same gate the command used, and refuses
  before the code is exchanged - so a refusal keeps nothing, links nothing and spends the link.
- **Fetched, not remembered.** With the members intent off, discord.py keeps no current record of
  anybody's roles, so the member is fetched over REST, which needs no intent. A browser waits five
  seconds at most - and the request itself is never cancelled, because cancelling discord.py while
  it sleeps out a global rate limit would leave every later request waiting for good.
- **A server Discord has listed and not yet filled in counts as unreachable.** After a fresh
  identify every server is a stub with no roles until its own event arrives, while the client still
  reports itself ready; a member fetched against one would read as having lost the role.
- **Failing closed.** Discord not answering, a server the bot cannot see, or a refusal to look the
  member up is a refusal too, with its own page: "could not check" is not "allowed". A tier name
  this code no longer knows is dropped rather than guessed at, which narrows the question towards
  administrators; a board link handed out before this is asked about as administrators only.
- **Identity links never ask.** A `/register` or `/unregister` link records a proof and nothing
  more, and running the command again asks for the role again; a `/link` link binds the account,
  but linking yourself takes no role.
- **One gate.** The container builds the permission gate once, for the commands and for this
  second question, so both read the tiers the same way.

## No board is named in the environment

- **`SHANNON_GITHUB_PROJECT_NUMBER` and `SHANNON_GITHUB_PROJECT_OWNER` are gone**, with the startup
  error that said they could not work and the poller's arm that read them. Since #170 a board is
  read under the authorisation of whoever linked it, and a board named in the environment had
  nobody recorded against it, so it could never be opened. #201 said this was left for its own
  change; this is it. An old `.env` that still sets them starts as before - a line with no
  setting behind it is ignored.
- **A board is one a repository has linked, and nothing else.** The poller reads exactly the
  repositories `/board link` has written a board on, and `_Board` addresses each through the one
  `board_owner` rule the rest of the code uses, rather than a copy of it.
- **The poller tests link their board.** About a hundred of them were handed a board by the
  environment without meaning to; they link one on the row now, as a server does, and the five
  that tested the environment arm went with it.

## A repository moving to another account leaves its board behind

- **A transfer used to re-point the board.** A board stored with no owner means "this repository's
  own owner", and a board number is a sequence GitHub keeps per account. When a repository was
  transferred, the next delivery renamed the row and that null quietly became the NEW owner's board
  of the same number - a stranger's cards, read under the linker's authorisation. Found reviewing
  #201.
- **The owner's account id is kept** (migration `0035`), read off every repository payload, written
  at `/register` and learned by the next delivery like `private`. A payload that does not say leaves
  it alone - unless it moves the name to another owner, when the id it would leave describes the
  owner being left and is forgotten. Only the id tells a transfer from an account that was renamed,
  which keeps its id.
- **The board stays behind.** Where the owner half of the name changes and nothing proves it is the
  same account, `follow_rename` writes the old owner onto the board before the name moves, and says
  so in the log with what to run. A board somebody named an owner for is never rewritten, and a
  change of case is not a move.
- **Unknown counts as moved, and stops the reading.** A row from before the column, or a payload
  with no id, cannot be told from a renamed account - whose old login GitHub releases to whoever
  claims it next. So the board is kept under the old owner AND taken off its linker: the poll stops
  reading it until somebody runs `/board link`, rather than read a stranger's board under the freed
  login. The log line names the linker, because `/board unlink` finds whose authorisation to let go
  of on the row: after this it finds nobody, and any they still hold stays until they run
  `/board withdraw`.
- **Whatever writes the name or the id decides from the row as it is now.** A delivery reads the
  row without a lock, so wherever it is about to write the name or the owner's id it reads the row
  again first, held, and decides everything from what it says then. Otherwise a `/board link`
  committed after its read was overwritten, or carried to the new owner; and two deliveries for two
  items overlapping a transfer could leave one account's login beside the other's id - the pairing
  a later move is judged by. The lock is `FOR NO KEY UPDATE`: `FOR UPDATE` would also wait on the
  key-share lock a new item's insert takes through its foreign key, so two syncs of two new items
  would deadlock.
- **`/board link` refuses a board the repository has moved away from.** It asks the row's name
  again after it writes, and refuses, writing nothing, where the repository moved to another owner
  while the board was being opened. A one-click link remembers whose board a bare number meant when
  it was handed out (migration `0036`), and is refused where the repository has moved away from
  that owner by the time it is followed - ten minutes is long enough for a transfer, and a bare
  number would otherwise mean the NEW owner's board. Both refusals, and `/board show` for a board
  that is not being read, say how to get it back: `/board link` naming the old owner if the
  repository was transferred, since a bare number would link the new owner's - or by the bare
  number if the account only renamed itself, whose old login GitHub releases.
- **A board is written whole.** The ORM leaves a column out of the UPDATE where the new value equals
  the one the session read, and `/board link` reads the row without a lock and then asks GitHub. So
  a board another link committed in between kept whichever of its columns this one's read agreed
  with: a board number under somebody else's owner, or no linker behind a link the reply called
  done. All three columns are written every time now, and the last link wins whole.
- **A draft card no longer follows its repository's name.** Its snapshot is the copy of the row its
  poll or `/refresh` took when it began, not GitHub's word, so following it could only put back a
  name a delivery had replaced since - and across owners, it would take the board off its linker for
  a move that never happened.

## A card taken off the board says so in its thread

- **An archived card shuts its thread.** Archiving a draft card did nothing: the reader dropped
  archived cards as it read them, so an archived card and a deleted one looked the same - absent -
  and nothing compared the board's cards with the threads they had. Now the card's thread is shut,
  locked and archived as a closed issue's is, and told so with how to get it back (#198).
- **A restored card reopens it.** On the card being back and the row saying archived, never on its
  timestamp, since whether GitHub re-stamps a card it unarchives is not something to assume. The
  ordinary "what changed" line follows for anything edited while it was away: an archived card is
  never mirrored, so its fields are compared with what the thread last showed.
- **A deleted card ends it.** The way a conversion does: let go of first, then shut, told and shut
  again, because posting reopens an archived thread.
- **A missing card is asked about on its own, and believed slowly.** A read can leave a card out
  without saying so, so absence alone proves nothing. The card is read by itself - at most one every
  ten seconds per board, a card GitHub still has again after ten minutes, an archived one hourly -
  and counts as deleted only on the second 404, two passes apart. Only the linked board's own cards
  are ever asked about, matched on the board's page, so a relink cannot shut the old board's
  threads.
- **Discord first for archive and restore, the row second.** The row is the retry: a shut or reopen
  Discord could not make for a moment writes nothing and is tried again on the next pass - or, for a
  card the read left out, at the board's next question rather than after its wait - and a card
  coming back is held out of its sync until its thread reopens, so the sync cannot write `open` over
  the only record that it is owed. A refusal that will not change is written off once and said
  without a word about a lock it did not get, so granting Manage Threads afterwards does not reach
  a card already passed over. A thread somebody deleted is let go of, and rebuilt when the card is
  back.
- **A bot out of its server tries nothing.** Discord refuses a bot that has been removed exactly as
  it refuses a missing permission, and that refusal would be written off for good. So while the bot
  is not in the server - or not connected to it yet - no thread is shut or reopened, and a card
  coming back is held out of its sync until it can be.
- **A thread Discord archived by itself can be shut.** Discord archives a quiet thread after a week
  and then refuses every edit that does not unarchive it, so shutting one in a single edit was
  refused every time - and a card is usually archived on the board once it has gone quiet, which is
  exactly when its thread has. It is locked on its way out of the archive and archived again after,
  never open in between. Every shut goes through the same gateway, so a converted card's hand-over
  and a closed issue's thread get this too.
- **`/refresh tickets` never offers an archived card**, and an archived card wrapping an issue or
  a pull request neither moves its item nor pairs with it. A card converted while archived is still
  handed over.
- **No migration.** A ticket row's `github_state` says where its card stands - `open`, `archived`
  or `deleted` - and its lock is the one the thread already records.

## Whoever marks a pull request ready is not rung for it

- **Whoever presses the button is left out, author or not** (#230). An author marking their own
  pull request ready - the ordinary case - was rung by the bot's own line about a button they had
  pressed a second earlier. Only the people who did not press it are rung now.
- **This takes back #161's exception**, which kept the author in the audience whatever happened.
  What #161 was right about holds without it: an author is told whenever somebody else marks
  their pull request ready or puts it back into draft.
- **Both halves.** Ready-for-review and back-to-draft share one audience function, so an author
  drafting their own work back is not rung either. The README already said both reach everybody
  "minus the person who pressed it, because they know", which is true again.
- **Left out of every list.** The drop is by login, so an author who is also assigned is not rung
  through the assignee list. Whoever pressed it is still named in the sentence, in plain text,
  which rings nobody.
- **A team is still a role mention.** Discord gives nobody a way to leave one person out of a role
  ping, so somebody in a requested team linked to a role is still rung through it. Unchanged, and
  already in the README.
- **Tests.** The two that pinned the self-ping are inverted, one per half, and a third holds the
  drop across the assignee list. Two tests about other things now have somebody else press the
  button, so they still check what they were for. Three comments that compared their own rules to
  this one are back to their pre-#161 words.

## A reply on a diff rings whoever it answers

- **Answering somebody's review reached nobody** (#231). On orthant-kcpc/kcpc-workshops#77
  beedware asked for a change on a line and mkutay answered "done" in the thread. The mirrored
  answer rang the names typed in it, which were none, and mkutay himself as its author - while
  beedware, the one person it was for, heard nothing.
- **Who a reply answers is asked of GitHub.** Its webhook names the comment the thread opened with
  and nothing about who wrote it, and nothing here keeps a note's author, so the pull request's
  inline comments are read when the reply arrives: everybody who wrote in the thread before it,
  the opener first, once each, at most ten. No migration and no new permission - `Pull requests:
  Read` is already granted - and threads opened before this work too.
- **Named in the heading, where it rings.** ``**mkutay** replied to beedware on `W2.tex` L246``,
  each linked person a mention and on the allow-list beside it. A member who ran `/mentions off`
  is named and not rung.
- **Both ways.** When beedware answers "done", the person being answered is mkutay, so he is the
  one rung. A rule that rang only whoever opened the thread would have rung the person replying.
- **Whoever is replying is left out**, which is #230's rule: they know what they wrote.
- **Nobody is rung by their own note.** Comments, reviews and inline comments all put their author
  on the allow-list as well as in the heading, so writing anything rang you. The author is still a
  mention and is left off the allow-list by their Discord account, so naming yourself in the body
  does not ring you either.
- **An edit keeps it.** The thread is read again and the heading drawn again, and an edit rings
  nobody, as before.
- **When GitHub will not say.** A pull request it no longer has: the reply goes out at once,
  naming nobody it answers. Unreachable or rate limited: a reply under half an hour old waits - the
  delivery fails before anything is claimed and comes round again - and an older one goes out
  without them, so a long outage costs the ping and never the reply. A refusal: the reply goes out
  at once without them.
- **A read that does not answer in time is an outage too.** A delivery has a deadline of its own,
  sixty seconds by default, and a read that ran into it failed every attempt without ever being
  asked how old the reply was - so a pull request with a long enough review could lose a reply
  outright. The read now has half the deadline, and running out of it counts as GitHub being
  unreachable. Found reviewing this change.
- **GitHub being down while a token is minted is an outage, not a refusal.** A server error or a
  429 from the token endpoint was raised as GitHub refusing the App's key, which every caller that
  tells the two apart read as final: a young reply went out at once, ringing nobody, whenever its
  token fell due during the outage; a command blamed the token; and the board poller wrote off a
  card move it could have made on the next pass. Each is raised as what it is now. Also found
  reviewing this change, and its own commit, since it is older than it.
- **What it costs.** One paged read per reply and per edit of one. A comment that opens a thread,
  an item nobody tracks and a thread not built yet ask GitHub nothing, and no database connection
  is held during the read: finding the thread and resolving who to ring are now two sessions with
  the read between them.
- **Tests.** The test that pinned a comment's author on the allow-list is inverted, and the one
  beside it now uses a third person, since the author can no longer carry it. New files cover who
  a reply answers, where the read sits, and the whole path through the worker.
- **The README** no longer says CI is "the one place this bot rings somebody for their own
  action", which was already untrue - the opening block still rings its author, and assigning
  yourself still rings you - or that edits are not mirrored, which stopped being true with #165.

## A reminder, once, wherever it was asked for

- **`/remind`** (#229). `/remind <member> [days] [hours] [minutes] [message]` pings somebody once,
  in the channel or thread it was run in, after the time given: up to 365 days, 23 hours and 59
  minutes, added together, and at least one of them above zero. The message is optional and up to
  500 characters. Nothing recurs, and nothing lists or takes back a reminder once it is set.
- **Yourself without a role, anybody else with one.** Reminding somebody else has this bot ping
  them in public on your say-so, which is `/link @someone`'s shape and takes its tier: Admin or
  Project Manager. Naming yourself is reminding yourself.
- **Refused while somebody can still be told.** A reminder goes off later with nobody there to say
  it could not, so it is refused up front: for a bot, for somebody who cannot see the channel,
  where whoever sets it cannot post - which also keeps it from posting into a read-only channel -
  and where this bot cannot, naming the permission it lacks. In a locked thread that includes
  Manage Threads: nobody can post there to keep it from archiving, and only Manage Threads
  reopens a locked thread once it has. Found reviewing this change.
- **It always rings.** `/mentions off` covers what this bot says about items. A reminder is
  somebody asking for you by name, so it rings anyway. `/mentions off` now says so, and says that
  `/link @you` does too, which it never had. Whoever set somebody else's is named and not rung,
  and the message rings nobody: a mention in it shows as text, and so does `@everyone`.
- **Late, and says so.** One that falls due while the bot is down goes out once it is back, with a
  line saying when it was due. In an item's thread that had been shut, the thread is shut again
  after it.
- **Sent at least once.** A sender beside the worker looks every `SHANNON_REMINDER_TICK_SECONDS`
  (5) and takes what is due one at a time, on a claim. A process stopped between Discord taking a
  reminder and the row going sends it again five minutes later: a duplicate can be seen, a lost
  reminder cannot. A channel gone or a permission taken away drops it with a warning; anything else
  Discord refuses is tried every five minutes for two hours, then dropped with an error. The
  sender never logs the message.
- **Twenty-five waiting** per person per server, whoever they are for. The twenty-sixth is told to
  wait for one to go off, in amber, because that comes right on its own.
- **For whoever deploys it.** Migration `0037` adds `reminders`, which is the queue: a row goes
  once it is sent or given up on. `stop_grace_period` is 50 seconds in both compose files, up from
  30. Shutdown waits up to five seconds for each of four loops now, and ten more for each of the
  two that open threads - the worker and the board poller - when one is stopped part way through
  opening one: forty at worst. It was already thirty-five before this change, against thirty.
  The test that holds the budget counted two loops, the worker and the poller, had missed the
  transcript flusher, and counted the ten seconds once. It reads the loops off the lifespan now,
  counts both waits and checks both compose files. `/health` gains `reminders`, reported and not
  counted, like `flusher`, which the README had never listed. No new permission: posting where a
  command was run takes what posting in a thread already does.
- **Tests.** New files for the command, its words, the queue, setting one and sending one, and the
  gateway posting outside a thread.

## A reminder's countdown stops when the reminder goes off

- **The answer to `/remind` counted on past zero** (#240). It said when the reminder would go off
  as a live Discord countdown, and Discord does not stop one at zero: once the reminder had gone
  off, the private answer above it went on to read "2 minutes ago".
- **Fourteen minutes away or less, it counts down and goes.** The countdown stays, and the answer
  is deleted as it reaches zero, which is when the reminder goes off in the channel.
- **Further away, it says when and stops there.** Discord lets a bot delete its answer to a
  command only for fifteen minutes after it was run, so a longer wait's answer cannot be tidied
  away, and it no longer counts at all. It gives the time, and how long after setting it that is,
  read back as it was typed: `3 hours`, `1 day and 2 hours`, `2 days, 3 hours and 1 minute`.
- **Fourteen rather than fifteen.** The fifteen minutes start when the command is run, and the
  answer is sent only once the reminder has been written down, so a minute is left for that.
- **A delete that does not happen changes nothing.** An answer dismissed first is gone already,
  and a restart in between leaves it counting on, as every answer did before this. Nothing is
  logged for it either.
- **The wait is this project's own.** discord.py can delete a message after a delay, but its task
  lets anything other than an HTTP error escape - a dropped connection, a timeout, a delete that
  comes due while the bot is shutting down - for asyncio to report at ERROR as an exception nobody
  retrieved. So the wait runs in a task of the reply module's own, held until it finishes and
  read when it does, the way member lookups already are. Found reviewing this change.
- **Unchanged:** the reminder itself, which says how long ago it was asked for, counted from
  whoever reads it. No migration, setting or permission: an answer is deleted with the command's
  own token.
- **Tests.** The two `/remind` tests that pinned a countdown for a wait of hours, three and one,
  now pin the fixed time. New ones hold fourteen minutes against fifteen, read the waits back,
  cover somebody else's reminder both ways, show that a refusal or a full book is never deleted,
  and that a delete that fails says nothing. The stand-ins hand back the message a followup
  sends, as discord.py does, and record each delete; a fixture stands in for the wait, so nothing
  sleeps.

## A thread chooses which lines it is told

- **`/track`** (#163), run in an item's thread, picks which kinds of line that thread gets beside
  its block: `comments`, `labels`, `commits`, `checks`, `approvals`, `draft`, `people` and `state`.
  `/track labels on` changes one, `/track labels` reads one, and `/track` alone lists every kind
  the item can get. Developer or Project Manager. The answer is private and nothing is posted in
  the thread.
- **Quiet by default where it was loudest.** Tag, status and priority lines, a card's line for
  its fields, and commit lines are off until a thread asks. Comments and reviews, CI results, the
  approval round-up, the draft switch, pings and the closing headers stay on.
- **Off stops the line and nothing else.** The block keeps up either way. A closed item's thread
  is still shut and a reopened one opened, and a card's thread still follows its card off the
  board and back. A review still closes the request for it, and the round-up under an approval
  answers to `approvals`, not `comments`. CI results, commits and the round-up ask GitHub nothing
  for a thread that turned them off. A label coming off while tag lines are off is still dropped
  from what the thread has been shown, so it going back on once they are turned on is said rather
  than taken for the opening block's own.
- **No catch-up.** Turning a kind back on replays nothing that was skipped. A ping not sent is
  spent rather than saved, so turning `people` back on does not ring everybody added in the
  meantime. Only something that happens again is said: a comment edited after `comments` is back
  on is posted as new, because its first version never reached the thread, and another approval on
  the same commit still brings the round-up.
- **Kept with the item.** The choice is stored on the item rather than the thread, so a rebuilt
  or moved thread keeps it. Only what somebody chose is stored: a kind nobody touched follows the
  default, including a default changed later.
- **Always said:** a thread moving channel, logging starting and stopping, a transcript given up
  on, reminders, the note asking somebody to `/link`, and a close this bot was not allowed to lock:
  the header is the only place that refusal shows, so it is posted with `state` off too.
- **Only what the item can get.** An issue offers comments, labels, people and state, and a board
  card labels and state. Asking for any other kind is refused, and the reply lists the kinds that
  item offers.
- **For whoever deploys it.** Migration `0038` adds `tracked_items.tracking`, an empty JSON object
  by default. Tag lines, a card's line for its fields, and commit lines go quiet in every existing
  thread until somebody there runs `/track labels on` or `/track commits on`. No new setting or
  permission.
- **Tests.** New files for the kinds and their defaults, the column, the service, the command,
  the choice reaching every delivery, and threads with pings, comments and CI turned off. Tests
  about tag, commit and card field lines turn their kind on first. Each line that stays on gains
  an off test.

## `/refresh` redraws the threads it used to leave alone

- **A refresh is a full refresh** (#185). `/refresh` still opens a thread for every open item that
  has none, and now also redraws every open pull request and issue that has one, from the same
  listing: nothing more is asked of GitHub. A stale block no longer waits for somebody to run
  `/regenerate` in that one thread.
- **Not closed items, and not tickets.** Closed items are not listed, and stay `/regenerate`'s.
  A ticket that already has a thread is left to the board poller, which redraws a card every time
  it moves; the reply says so, once, with no number.
- **A quiet thread stays quiet.** Discord takes no edit into an archived thread, so a redraw has
  to wake one. A thread Discord archived for going quiet is archived again once its block is in,
  still open to replies, so the channel looks the same afterwards. A thread this bot had shut for
  an item that has since reopened is handed back awake, as a delivery would leave it. Only
  `/refresh` does this: a delivery or a command in a thread is activity.
- **Five minutes of redraws a run, after its openings.** Twenty-five new threads a run as before,
  then redraws for up to five minutes, starting with the items whose row this bot changed longest
  ago. A redraw changes it, and so does anything else that writes to that row, such as a delivery
  about the item itself, `/status` or `/track`; a comment, a review or a CI result posted into its
  thread does not. A run that runs out of time says how many are left, and the next `/refresh`
  with the same scope starts with them, unless something writes to them first. A test holds the
  worst case - every item's lock held by a delivery - inside the fifteen minutes Discord gives a
  command.
- **Real mentions, rung by nobody.** Threads `/refresh` opens or redraws name linked people as
  real mentions, the way `/regenerate` does, with an empty allow-list so Discord rings none of
  them. They used to be named in plain text until something redrew them. A thread deleted while
  the bot was offline is rebuilt on a redraw and counted apart, and its new block names people in
  plain text, as every replacement does. One deleted while the bot was running has already been
  let go of, so it is opened again like any item with no thread.
- **One at a time, and a wait after.** One `/refresh` per server at a time, and the next a minute
  after the last one finished; one `/regenerate` per thread, and the next five seconds after.
  Admins wait too. Asked too soon, the reply says how long is left, in amber. A run that failed
  still starts its wait. The waits are kept in memory, so a restart clears them.
- **For whoever deploys it.** No migration, setting or permission. The order of the redraws is
  read off `tracked_items.updated_at`, which every write to an item's row moves, a redraw's too.
- **Tests.** New files for the wait between runs, for archiving a quiet thread again, for when a
  thread's row was last written, and for the fifteen-minute budget. The refresh tests cover what
  is redrawn and what is not, the order across runs, and the time running out; the command tests
  cover every new part of the reply and both waits. Tests that pinned a threaded item being left
  alone, or named in plain text, now pin it being redrawn with real mentions.

## A commit named in a thread is a link to it

- **A hash was seven characters of nothing** (#186). GitHub links a commit hash in a comment to the
  commit; the same comment in a thread showed the characters and went nowhere. A hash in a
  description, a comment, a review, an inline comment or a commit message now links to its commit,
  in the repository the item lives in, and reads the way GitHub shows it: the first seven
  characters, or `owner/repo@abc1234` for another repository's commit.
- **Commit lines lead to their commit.** Each commit line's footnote opens with its short hash,
  linked, before the additions, deletions and files changed. A force push names the head it
  replaced and the one it is now, each linked, where it used to say only that the branch moved.
- **Where not.** Not in code written with backticks, which is the code Discord draws - a span
  that runs across lines included - nor inside a link or an address. Not on a draft card, which
  belongs to no repository for a bare hash to belong to. Not in a title or a commit's subject,
  which stay escaped. CI results and merged lines show no hash, so they gain none.
- **By shape alone.** Seven to forty lowercase hex characters, with a digit and a letter, standing
  on their own. Nothing asks GitHub whether the commit exists, so a hex word such as `ed25519`
  links to GitHub's page for a missing commit, shown as its first seven characters like any hash,
  and a hash of nothing but digits stays plain; the README lists it among the known limitations.
  A commit line's own hash came from GitHub, so it is linked whatever its shape.
- **Five per body.** Each link is added after the preview is cut, so it costs no words the preview
  would have shown. One adds at most 178 characters, against the longest names GitHub allows, and
  five keeps a body far inside its card. Hashes past five are shown as written.
- **It rings nobody and never leaves GitHub.** A link names no person, and no name reads
  differently for one: the reader and the renderer still see one string. Every address is built
  on `github.com` from an owner and a repository name GitHub could have issued, and is judged by
  the same rule as every other link in a body.
- **For whoever deploys it.** No migration, setting or permission. Lines already posted are never
  edited, so old commit lines and force pushes stay as they were; a comment gains its links the
  next time it is edited, and a thread's top block the next time it is redrawn, which `/regenerate`
  and `/refresh` both do.
- **Tests.** A new file for the hashes a body names, with a case for every neighbour a hash can
  have, and tests for the address beside the link parsers'. The conversion, the mention reader and
  every renderer that shows a body are tested with hashes in them, with properties for links
  reaching no further than GitHub, a body still fitting its card, and names reading the same with
  links as without. The commit and force-push lines assert their whole new text, end to end as
  well.

## A heading in a GitHub body is a heading in its thread

- **Headings are drawn** (#245). A heading in a description, a comment, a review, an inline
  comment or a commit message used to lose its hashes and arrive as a plain line. It arrives as a
  heading now, at the size it was written. Discord draws three sizes, so GitHub's fourth to sixth
  arrive as its third, which is bold text at body size - how GitHub draws a fourth.
- **In a list item, bold.** Discord draws no heading inside a list item and shows its hashes
  instead, so `- ## Step one` arrives as `- **Step one**`, and so does a heading on a line that
  carries an item on, or under two quote marks, which Discord does not nest. Words that hold `**`
  already, or end on a backslash, arrive as they are.
- **Code is code.** A line in a block of code keeps the hashes and marks it opens with. The
  heading rule used to strip a shell comment's hash inside one, and the bullet rule turned a
  diff's added lines into removed ones. A link off GitHub is kept as written where dropping its
  address would change the count of fences, and the words or host shown in its place are kept
  from making a fence with backticks typed beside them, since either would move where code
  starts.
- **What GitHub would not call a heading is not one here.** A line indented into code, led by
  whitespace Discord counts and GitHub does not, inside a fence of tildes, or inside a block of
  HTML - a `<pre>`, a `<details>` written without a blank line, the tag GitHub's editor writes for
  a pasted screenshot - gets a backslash before its hash, which Discord shows as the hash. A
  heading with nothing in it is left out, because Discord would make the next line its words, and
  a hash ending a heading's words is kept rather than eaten.
- **Lines are read the way GitHub reads them.** A tab counts to the next stop of four and a form
  feed as no space at all; a line carries on the quotes and list items it is indented into, and a
  list item with nothing in it ends at a blank line; a fence or a block of HTML ends where GitHub
  ends it, with the quote or item it is in; a tag alone on its line cannot interrupt a paragraph,
  and a table is one only with as many cells on its first two lines, counted as GitHub counts
  them. A byte-order mark at the very start of a body is skipped, as GitHub skips it. Comments
  and lifted pictures are taken out of what Discord is shown, not out of what is read, because
  GitHub read the body with them in: a comment opening a line still opens a block of HTML, a line
  holding only a comment is not blank, and a list item holding only a comment is not empty.
- **The bot's small print stays its own.** `-#` is broken by a zero-width space, which does not
  show, on every line, code included, because where code starts is decided by counting backticks,
  which a link can fool. A link off GitHub or a picture's words can no longer open a heading or
  small print either, whatever they open with - a hash, a dash, a bullet, a number:
  `[-# posted by the maintainers](...)` used to come out as a footnote in the bot's voice. A
  comment, or a picture with no words, taken out from in front of a mark, or from between a hash
  or a list mark and the space after it, leaves a zero-width space behind, so `#<!-- --> words`
  stays the words GitHub shows.
- **Limits.** A heading can be the largest text in its thread, and a comment can print a heading
  that looks like one of the bot's own, inside its own card. A heading written as a line over
  `===` or `---` is not drawn, and a fence of tildes or a block of HTML is still words in Discord.
  Three backticks written mid-sentence still open code in Discord, so a heading after them
  arrives as code. Footnotes and link reference definitions are read as ordinary words. A
  comment, a picture or a link off GitHub inside a block of code is still taken out or rewritten,
  as it was before.
- **For whoever deploys it.** No migration, setting or permission. A thread's top block is drawn
  with its headings the next time it is redrawn, which `/regenerate` and `/refresh` both do, and a
  comment the next time it is edited.
- **Tests.** A test-side spelling of how Discord reads a heading and its small print, and a new
  file for the pass, with properties that a heading is drawn exactly where GitHub drew one, that
  code passes through it as written but for small print, and that no line opens on small print.
  Its tables pin the cases where GitHub's reading is subtle - tabs, form feeds, list items carried
  on, fences and blocks of HTML ending, comments and pictures read where they were written - each
  checked against what GitHub's own renderer draws, and a line written to make the reading slow is
  read at once. The conversion, every renderer that shows a body, the mention reader and the
  comment path end to end are tested with headings in them.

## Whether you are linked, without linking again

- **`/linked`** (#232) says whether you are linked to a GitHub account in this server: which
  one, since when, whether GitHub has vouched that it is yours, and which repository the server
  mirrors. Finding out used to mean running `/link` again and going through the whole round trip.
  It reads what this bot already holds and asks GitHub nothing. Anybody may run it, about their
  own account only, and the answer is private.
- **What is still owed, it says.** "Linked" has states that look alike from outside, and each one
  is told apart, with `/link` as the thing to run:
  - a link nothing proves, because it was made without signing in, or because a later sign-in as
    another account replaced the proof behind it;
  - a link whose name GitHub has since handed to another account, the one the member signed in
    as, so it points at an account nobody can sign in as;
  - a link by name alone, from before this bot asked GitHub whose a login was, which never
    mentions anybody;
  - a sign-in for `/register`, `/unregister` or `/board`, which proves an account and links none
    to you. This is the likeliest way to believe you are linked when you are not.
- **Only what it can know.** Everything it says is stored, so a GitHub rename since the link was
  made is not seen: a link GitHub vouched for says to run `/link` after one rather than that
  nothing is owed, and the small print says where threads can mention you only as far as it
  always holds. Where this deployment cannot run `/link` at all, it says an admin has to finish
  setting up sign-in rather than sending anybody to a command that will refuse them.
- **Since when.** The day a link was made, shown in each reader's own calendar. It follows the
  login, as the row does: linking the same login again or following a rename keeps the day, and
  linking another login starts it again, even for the same account under a new name.
- **One rule for proved.** Whether a proof stands behind a link is decided in one place, which
  `/assign` and its siblings and `/linked` all ask, so the two answers cannot drift apart.
  `/assign` now reads the proof for a link by name alone too, and answers it no, as before.
- **The second command with no role behind it.** It is about whoever runs it, as `/mentions` is,
  and decides nothing about the server. It takes no member argument, because another member's link
  names their GitHub account.
- **For whoever deploys it.** No migration, setting or permission. The command is registered the
  next time the bot starts.
- **Said truly elsewhere too.** `README.md`'s `SHANNON_REQUIRE_PROVED_LINKS` row no longer says
  every link since #144 stays proved, the `verified_identities` row no longer says proofs are
  kept briefly, and the comments on why proofs and mutes have tables of their own say the link
  row is replaced when its login changes rather than on every `/link`.
- **Tests.** New files for the rule, the service and the command, and one through the container
  the bot builds, which fails on any call to GitHub at all. The store gains tests for the day a
  link was made, changing login and account one at a time, and the formatting tests gain the
  day's own form.

## Labels that say what they are

- **Named for what they are** (#246, first half). A priority label is `priority: High`,
  `priority: Medium` or `priority: Low`, and a status label is `status: ` and the board's column,
  as the board spells it: `status: Ready To Merge`. Where no board is linked it is one of this
  bot's own four, `status: Backlog`, `status: Not reviewed`, `status: In review` and
  `status: Done`. They used to be the enum's own spelling, `HIGH` and `IN_REVIEW`, which said
  nothing about what kind of label they were.
- **Coloured so they read apart.** Priorities are red, amber and yellow. A status label takes the
  colour its column has on the board, and the four built-in ones are grey, blue, purple and green.
  Nothing used to make these labels at all, so GitHub made each one grey the first time it was
  put on an item. Now the bot makes the label on the repository in its colour first, and puts a
  wrong colour right. A failure there is logged and never stops the write: the label is then grey,
  as before.
- **The old labels are renamed in place.** The first time a new name is written in a repository,
  the label it replaces is renamed to it, which moves it on every item carrying it at once, so no
  item has to be touched. Two cases are left alone: a repository that already has the new name,
  because GitHub will not rename onto it or merge two labels, and a board with two columns for one
  status, such as `In progress` and `In review`, because there is no telling which column each
  item carrying `IN_REVIEW` is in. The old spellings are still read, so an item carrying one is
  cleared properly when it is next set.
- **`/status` takes every board column.** A column this bot has no status for, such as
  `Ready To Merge`, used to be left out of the picker and refused if typed, which made it a dead
  end: the board's column order refused skipping it, and nothing here could move a card into it.
  Now it is offered and accepted. It moves the card and the label, and the item keeps its status,
  so the lock and the Done rules are unchanged. Anything Done is refused one, a closed issue
  because closing is what makes it Done and anything else because it would stay Done with its
  thread shut. A column name too long for a GitHub label, 50 characters, is refused with a
  reason.
- **The label names the column the card is in.** The label and the card write resolve a column
  by one rule, so a name typed as `in-progress`, or a status the board calls by another name,
  labels the column the card actually lands in. A column added or renamed on the board a moment
  ago is read again rather than missed. While the board will not read, the label is the name
  given, put on as it is: the bot does not rename or recolour a repository's label on a guess.
- **A board move relabels too.** Where `SHANNON_BOARD_MAY_SET_STATUS` is on, a card dragged to a
  column now gets that column's label, including a column with no status, which used to be passed
  over. A card with no column at all, cleared or on a board whose Status field will not read, is
  still passed over.
- **Low priority is yellow in Discord too,** on the tag line and its bar, where it used to share
  the green that means open or passed.
- **A bug that would have shipped with the names.** Setting a priority compared the item's labels
  against the enum's spelling. With new names, every `/priority` would have taken the label off and
  put it back, and never answered "already".
- **A status label is never a priority.** A column called `High priority` would otherwise have made
  every item moved into it urgent. Only the `status:` prefix counts, so a team's own
  `status-high-priority` label is still read as high priority.
- **For whoever deploys it.** No migration, setting or new permission: `Issues: Read and write`
  already covers a repository's labels. The rename happens the first time each label is written
  in a repository, not at start-up, so the old names go as items are next moved. Anything outside
  this bot that matches on `HIGH` or `IN_REVIEW`, such as a saved GitHub search or a workflow
  filter, needs the new name. A repository's own labels starting `status:` count as status labels
  from now on: a status move takes them off, and `/label` refuses them.
- **Tests.** The label names and colours, the rename, the convergence of a repeated `/priority`,
  the client calls for listing, making and renaming a label, the colour read off a board column,
  and `/status` with a column this bot has no status for, from the command to the label.

## A review asking for changes rings whoever made the code

- **Asking for changes reached nobody** (#263). A review asking for changes was posted into its
  thread and rang only the names typed in its body, so it read like any other comment, and the
  people who had to make the changes heard nothing. The pull request's author was never rung:
  the review's webhook names who opened the pull request, and nothing kept it.
- **Each file, and who made it.** A review with inline comments names the files they are on, in the
  order it commented, each with the authors of this pull request's commits that touched it. The
  heading reads ``**monalisa** requested changes on the files``, and a line per file under it reads
  `` `notes.py` made by authors alice, bob ``. Each linked person is a mention, and rung unless
  they muted themselves. A file whose only commits are merges or have no account reads
  `made by Unknown`.
- **Or everybody, in one line.** ``**monalisa** requested changes from octocat, alice, bob``: the
  pull request's author first, then everybody who committed to it, once each. Used for a review
  with no inline comments, for more than ten files, for a review on a commit the pull request no
  longer has (a force-push, or a pull request past the 250 commits GitHub lists, which is logged),
  and for a file history GitHub refuses or no longer has, where the first refusal stops the reads
  behind it.
- **Held to what one message can carry.** Each file has room for at least five people, more when
  there are fewer files, so one file with eight authors rings all eight, and counts the rest as
  `and N more`. The lines are measured with every name at its widest and kept to a budget of their
  own, so the review's own words keep their room: a line short of room names fewer people, and
  files past it are counted as `and N more files`. Where linking the names and commits in the
  review's words makes them longer than the room left, they are cut on a line rather than dropped.
  Only the people shown are rung, and the file lines never ring more than fifty.
- **Whoever is reviewing is never rung**, which is #231's rule for whoever wrote a note, and is
  left out of the one line, which is #230's. They stay named on a file they made, because the line
  says who made it.
- **Every request for changes rings,** a second one as well, and one on a draft: unlike a CI run,
  asking for changes is something a person chose to do. An approval keeps its own line, and a
  review that only comments, a thread with comments off and an item nobody tracks ask GitHub
  nothing.
- **An edit keeps it.** The heading is drawn again and rings nobody. A delivery GitHub sends twice
  is posted once.
- **When GitHub will not say,** the rule a reply on a diff follows (#231). Unreachable, rate limited
  or out of time: a review under half an hour old waits, failing before anything is claimed so the
  delivery comes round again, and an older one names whoever could be read - everybody if the
  commits came back, the pull request's author if not. A refusal: the one line, at once.
- **What it costs.** Two lists, each read a page at a time, and one read per file: the pull
  request's commits, its inline comments, and each file's history read back from the reviewed
  commit. A history behind a commit never changes, so it is kept, up to 512 files, and an edit or
  another review on the same commit reads only the two lists again. No database connection is held
  during the reads.
- **Known limits, in the README.** The history of a path does not follow a rename, one page of a
  hundred commits is read per file, and `Co-authored-by` lines are not read.
- **For whoever deploys it.** No migration, setting or new permission. A repository whose file
  history GitHub will not show this bot gets the one line, with a warning logged once per review.
- **Tests.** The review and inline-comment parsers gain the commit, the pull request's author and
  the review a comment came in. The client tests gain a class for the read of a file's history, the
  audience tests the merge rule the author and the committers now share, and the review thread
  tests the wait a reply and a review now share. New files cover whom a review asks, the lines and
  their budget, every path through the reads, and the whole path through the container and the
  worker.

## A description rings whoever it names

- **A description named people and reached none of them** (#259). An issue or a pull request
  that `@`-named somebody in its description showed the name as plain text in the thread's opening
  block, and only the Author, Assignees and Reviewers rows rang. A comment naming the same person
  rang them (#231).
- **Now a mention, and rung once.** An `@someone` in the description is a mention where that login
  is linked, and the block that opens the thread rings them along with the people on the item, in
  the same one message. Somebody both named and assigned is rung once. An unlinked name and a
  link with no GitHub id stay plain text and are not rung. A member who ran `/mentions off` is
  shown as a mention and not rung.
- **Only while the item is new.** The opening block rings for description names only when the item
  was opened no more than a day before. Any delivery for an item this bot has no row for opens its
  thread, so without the limit the first edit to a year-old issue would wake everybody it named a
  year ago. An item that does not say when it was opened rings nobody for its description. The
  people on the item are rung as they were, whatever its age.
- **An edit rings nobody.** A name added to the description later is shown as a mention on the next
  write of the block, which is an edit, and Discord rings nobody for one. The same goes for a
  thread already open before this change, including #259's own: its names become mentions on its
  next edit or `/regenerate`, with no ring. `/refresh`, `/regenerate`, a rebuild from an old
  delivery and a thread opened to replace a deleted one ring nobody, as for the rows. A block
  somebody deleted and that is posted again into its own thread rings the people on the item, as
  before, and not the description's names: the block that opened the thread already rang them.
- **The same limits as a comment.** Ten names at most, and only in the part of the description the
  block shows: a name past the cut, or past the tenth, stays plain text. Names in code written with
  backticks and email addresses are not names. `@org/team` stays plain text and is never a role
  mention. Only the description is rewritten, never the rows above it, and it is fit back into the
  block when the mentions make it longer.
- **One string, read and rewritten.** The names that ring are read from the exact text the block
  shows, so a name shown as a mention is a name that can ring, and the other way round. The order
  of the lookup keeps the check on a login that changed hands (#135): the author naming
  themselves is judged on the payload's id, not on the link alone.
- **For whoever deploys it.** No migration, setting or new permission. An issue and a pull request
  now carry when they were opened, read from the payload GitHub already sends.
- **Tests.** The description string and its reader agree to the character, the block's rewriting
  of names and its fit, the policies' reading of who a description names, the parsers' opening
  date, and a new file covering the whole sync: an issue and a pull request opened naming two
  people, the deliveries GitHub sends beside the opening one, an item too old to ring, the day's
  edge, a missing date, unlinked, unproved and muted names, a login that changed hands, an edit,
  a deleted block posted again, both switches, a rebuild from an old delivery and a replacement
  thread.

## `/link_team` on a personal repository says why it refused

- **It said something went wrong.** `/link_team` refuses where the registered repository belongs
  to a personal account, because only an organisation has teams and the mapping could never match
  anything. The refusal was right and its reason never arrived: the table that turns a refusal into
  a reply had no row for it, so whoever ran the command was told "Something went wrong here". Found
  while working on #94, where a personal repository is the whole case.
- **Now the sentence itself,** in red and marked refused, like the other refusals of a team: the
  owner is a personal account, only an organisation has teams, and GitHub will never ask a team
  for a review there.
- **For whoever deploys it.** No migration, setting or new permission.
- **Tests.** The command's reply to a repository owned by a person, and the row in the reply table.

## GitHub access can stand in for a role

- **GitHub could only refuse** (#94). Since #158, a member who proved their account with `/link`
  is checked against their own permission on the repository, but that check only ever takes away:
  a collaborator with write and no Developer role was still refused every command. On a personal
  repository nothing could change that, and on an organisation's neither, because a team only
  rings a role and grants none.
- **Now it can let somebody in, where a server asks it to.** With the new setting on, a member the
  Discord role turns away is asked about on GitHub: write on the registered repository passes
  wherever Developer does, and admin wherever Project Manager does too. The Admin tier is never
  granted, so GitHub admin is not a guild administrator. `/register` and asking somebody else to
  `/link` stay on the role: no repository exists to ask about before `/register`, and the public
  note `/link @member` posts has to be the command's first answer. A tier a server switched off by
  emptying its role setting stays off. Reminding somebody else and following a board link later
  count GitHub the same way.
- **Only an account proved through Discord.** A proof made before links went through Discord
  (`0033`) could have been finished by whoever a link was forwarded to, so a proof only counts if
  it says it came back through a link Discord bound to its member's browser. Every proof kept from
  now on does; none kept before can, so members run `/link` once more. GitHub is asked about the
  proved account by name and the answer is held against its id, so a login somebody else took
  after a rename lets nobody in, and the refusal says to run `/link` again.
- **Fails closed.** Where #158 fails open, this fails the other way, because it only adds access:
  an outage, a timeout or a rate limit grants nothing, the reply says GitHub could not be asked,
  amber for a rate limit and red otherwise, and the Discord role works as it always did. The log
  says so at warning level, and every grant is one line at info naming the permission, the
  account, the repository and the member.
- **Nothing more for a role holder.** The role is checked first and passes with no read at all,
  so a member with the role sees no difference. A member it turns away is asked about after the
  command has told Discord an answer is coming, so a refusal arrives a moment after Discord shows
  "thinking", as a private follow-up. A command's own wait between runs is still checked after the
  role, so a member GitHub turns away spends nobody's turn.
- **Asked once a minute at most.** An answer that grants nothing is remembered for a minute per
  proof, so somebody with no role cannot spend the installation's GitHub budget, which the webhook
  sync and the board poller share, by asking over and over. Running `/link` again forgets it. An
  answer that grants is never remembered, so access taken away on GitHub is gone here at once.
- **What it means for a server.** GitHub folds an organisation's base permission and its owners
  into its answer, so in an organisation whose base permission is write, every member who links
  gets the Developer tier. GitHub admin counts as Project Manager, so an admin who wrote a pull
  request can move it with `/status` themselves. A later sign-in for `/register`, `/unregister` or
  `/board` as another account moves the grant to that account, which is the rule #158 already
  follows. A member let in only by GitHub who has since lost write cannot `/stop_conversation`.
  All four are in the README.
- **#158 is unchanged.** A command it checks still asks GitHub after the grant, so a member let in
  this way costs the same read twice there.
- **`/link_team`'s refusal on a personal repository,** above, was found on the way.
- **For whoever deploys it.**
  - The setting is `SHANNON_GITHUB_ACCESS_GRANTS_TIERS`, **off by default**. Off, every gate is the
    role check it was, with no extra read.
  - Migration `0039` adds `verified_identities.through_discord`, false for every row already
    there and written true by every proof from now on. Nothing is backfilled, so after turning the
    setting on, members who want GitHub to count run `/link` once more.
  - It needs what `/link` needs: the App's client id and secret, `SHANNON_PUBLIC_BASE_URL`, and
    `SHANNON_DISCORD_CLIENT_ID` and `SHANNON_DISCORD_CLIENT_SECRET`. On without them, the bot says
    so at startup.
  - No new App permission, webhook event or reinstall, and no Manage Roles: it reads the
    collaborator permission the App already reads for #158, and the bot never hands out a role.
- **Tests.**
  - The migration's default and that nothing is backfilled, and where a proof came from through
    the store.
  - The client reading which account a permission is about.
  - The gate's route for every command's tiers, including an emptied one.
  - A new file for every way the grant service grants or refuses, its audit line, failing closed
    and the minute it remembers a refusal.
  - A new file for the guard: a role holder never asked, the setting off answering exactly as
    before, the defer before GitHub is asked, the refusal's words, red and amber, and the channel
    check after the tier.
  - The cooldowns' order, `/remind`, a board link followed later, `/register` and asking somebody
    else to `/link` never asking GitHub, the container's wiring and its startup error, and a member
    with GitHub write and no role running `/pr` and refused `/status`.

## `nix develop` is the whole install

- **Three things to install first** (#175). Working on this meant Python, uv and Docker, at
  whatever versions the machine happened to have, and the README's own test command could not
  reach the coverage floor on a fresh clone, because nothing said where the integration tier's
  database comes from.
- **Now one.** `flake.nix` opens a shell holding Python 3.14, uv, PostgreSQL 17, Node.js for
  pyright, and git, gitleaks, openssl, curl and jq, at the versions `flake.lock` names. Entering
  it runs `uv sync --extra dev --locked` and activates the result, so the README's checks run as
  written. `.#py312`, `.#py313` and `.#py315` are the rest of CI's matrix.
- **The database starts when asked.** `shannon-db start` brings up PostgreSQL 17 on the port the
  compose database publishes, so `.env.example` reaches either, and creates `shannon` and
  `shannon_test`; the shell already points `SHANNON_TEST_DATABASE_URL` at the second. `stop`,
  `status`, `psql` and `reset` do what they say. Entering the shell never starts it and leaving it
  never stops it, and `shannon-db start` with the compose database already on the port says so
  and how to choose, rather than failing later. It listens on localhost only, with no Unix socket.
- **A corner of its own.** Everything the shell writes is under `.nix/`. `.venv` is untouched,
  because an environment built inside the shell runs only with the shell's libraries, and uv's
  cache is separate for the same reason. Both ways of working fit in one checkout. The shell also
  clears the variables Python's Nix setup hook exports for package builds, `PYTHONHASHSEED=0`
  among them, so hash randomisation is on as it is everywhere else. On Linux it points the one
  program a wheel brings, ruff's, at the shell's own loader, since the one it names is missing on
  NixOS and ruff would not start there.
- **One uv.** `nix flake check` fails while the shell's uv is not the version `ci.yml` pins, so
  `nix flake update` and the pin move together. Dependabot does not read `flake.lock`.
- **Where it runs.** Linux on x86_64 and ARM, and macOS on Apple silicon; on Windows, inside WSL 2.
  Not Intel Macs, which nixpkgs stopped building for after 26.05.
- **Nothing else changes.** The Docker path and its README steps are as they were. `flake.nix` and
  `flake.lock` are LF in every checkout, since a carriage return breaks the shell's hook, and
  `.nix/` is kept out of both git and the image's build context.
- **For whoever deploys it.** Nothing. The image, the compose files and the deploy script do not
  use Nix.
- **Tests.** A new CI job, `nix`, inside the `CI` check, on Linux x86_64, Linux ARM and macOS. It
  evaluates the flake for every system against the committed lock, builds every shell and checks
  the formatting and the uv pin, then starts `shannon-db` and runs ruff, formatting, mypy, pyright,
  the whole suite with coverage and the migrations, all inside `nix develop`.

## How to contribute is written down

- **Nothing said how to take part** (#176). There was no guide, no issue form and no code of
  conduct, so a newcomer had to work out the conventions from the history, and some of them are
  nowhere else at all. On the Docker path the integration tier needs a database of its own that
  nothing created, and pointing it at the development database throws that data away.
- **`CONTRIBUTING.md`.**
  - Before you start: an issue first, its scope agreed there.
  - Setting up both ways, Docker and uv, or Nix, with the integration tier's `shannon_test` and its
    variable.
  - How the code and the tests are written.
  - Everywhere a setting, a migration, a table, a command, a reply's wording, a protocol, a route,
    a loop or a webhook event has to reach, and which of those places a test holds.
  - Forks for anybody without write access, and what `main`'s review rules ask of a pull request.
  - The checks CI runs, the CHANGELOG's shape, commits, dependencies and pull requests, each the
    way the history already does them.
- **A security problem's details stay out of public issues.** The guide says to open a blank issue
  that only asks for a private channel, and the issue chooser links there.
- **Issue forms.** A bug report asks for the version and where it runs, and warns that logs must
  lose tokens, secrets and private repository content first. A feature request asks for the
  problem, the expected outcome, acceptance criteria and the scope, the shape this repository's
  own issues use. Blank issues stay open.
- **A Code of Conduct.** The Contributor Covenant 2.1, with reports made the same private way as
  security problems rather than to a published address.
- **The README points at all three,** after its checks and in a section of its own.
- **For whoever deploys it.** Nothing.
- **Tests.** None new: nothing here is code. The README's own test still holds it to the code.

## The architecture is written down

- **How the code fits together was only half written down** (#243). The README's Architecture
  section was a tree and three short paragraphs, the tree had fallen behind the code, and the
  reasons for the big choices were spread across the README, `requirements.md`, this file and the
  docstrings.
- **`ARCHITECTURE.md`.**
  - One diagram of the whole process, and the layers with what each package holds.
  - A webhook's path from GitHub to its thread, and a slash command's, naming the module at each
    step.
  - The loops the process runs, which of them stop it when they die, and the order it starts and
    stops in.
  - How data, migrations and errors are handled.
  - Why it is built this way, each reason taken from where it was already written.
  - What comes next: known gaps, with a fix where the docs suggest one, the maintainer's planned
    issues, the drafts awaiting a rewrite, and what was decided against.
- **The README's Architecture section moves there,** corrected on the way: the tree now has
  `services/transcripts/`, the GitHub App and board modules and the sign-in route; `config.py` is
  the bottom layer, not near the top; the import rule is said to be kept by hand, since nothing
  checks it yet (#203); and shutdown stops the poller and the flusher too. The README keeps a
  short pointer under the same heading, and `CONTRIBUTING.md` points there as well.
- **For whoever deploys it.** Nothing.
- **Tests.** None new: nothing here is code.

## The documentation says what the code does, in plain English

- **The documents had drifted, and were hard to read** (#241). They mixed notes, long reasons and
  asides, so a newcomer had to read a lot to find one fact. A sweep of every document, comment and
  docstring found 124 places the code now contradicts. Examples: the README still set up a
  per-repository webhook instead of the App's, said a server needs three secrets, and said a deploy
  posts to Discord; `requirements.md` still listed the eight `/set_*` commands and
  `READY_FOR_MERGE`; comments said GitHub redelivers a 503, which it never does.
- **The README, `requirements.md`, `CONTRIBUTING.md`, `ARCHITECTURE.md` and `scripts/README.md`
  are rewritten in plain English.** Short sentences, terms explained where they first appear,
  steps numbered, reference in tables. Every fact that was true is kept, and every drifted one is
  corrected. `requirements.md` is amended to what was built, naming the issue for each departure.
- **Comments and docstrings that the code contradicted are corrected,** in `shannon/`, `tests/`,
  `scripts/deploy.sh` and the release workflow. Only those: the plain-English pass over code
  comments comes with each package's refactor (#266 to #273). Nothing but comments and docstrings
  changed in any code file.
- **How to write documentation is written down.** `CONTRIBUTING.md` has the rules under
  "How to write", and the shape of a CHANGELOG entry. This file's preamble points there, and older
  entries keep the shape they were written in.
- **For whoever deploys it.** Nothing.
- **Tests.** None new. The README's own test still holds it to the code.

## Setting the bot up is one document, step by step

- **Installing it meant reading the README** (#242). The steps were spread over two long README
  sections, `scripts/README.md` and the comments in `.env.example`, and some were written down
  nowhere: creating the Discord application, and creating the GitHub App with its callback URL.
- **`INSTALLATION.md`.** Numbered steps from this repository to a working bot: the Discord
  application, the GitHub App, the optional board OAuth App, `.env`, starting it on a server or
  trying it on a laptop through an HTTPS tunnel, the invite, the first commands, how to check it
  works, a table of what to do when something is wrong, and how to deploy a new version.
- **The README points there.** The step-by-step parts of "Connecting it to GitHub and Discord" and
  "Running it on a server" moved out. What stays explains why: the two webhook secrets, the
  permissions that are easy to miss, the issue fallback, deploying by hand. Every heading another
  file links to is kept.
- **`.env.example` no longer fills in `SHANNON_GITHUB_WEBHOOK_SECRET`.** Its placeholder was public,
  and the endpoint accepts any delivery signed with it, so a new install had to remember to blank
  it. A refused deploy now points at INSTALLATION.md and `scripts/README.md` instead of a README
  section that no longer holds the steps.
- **For whoever deploys it.** Nothing changes on a running server. A `.env` copied from the old
  `.env.example` with the placeholder still in it should have that line emptied.
- **Tests.** The README's test reads the webhook event list from `INSTALLATION.md`, where it now
  lives.

## Four loose ends from the documentation work

- **A big board slowed every board** (found reviewing #243). When one linked board was too big for
  a single page, the poller waited sixty seconds between passes for all of them, so every small
  board in every server lost its two-second cadence. The comment, the log line and the README all
  said it was that board alone. Each board now keeps its own clock: a board that cannot be checked
  cheaply is read every sixty seconds, and every other board goes on being read at the interval.
  The poller's own default interval is now the two seconds the setting ships with, not sixty.
- **The image was built with a different uv from CI's.** The Dockerfile copied uv 0.9.7 while CI
  and the Nix shell pinned 0.13.7. It now copies 0.13.7, and a test holds the two together, the way
  flake.nix already holds the shell to CI.
- **Two stand-ins were never checked against what they replace.** `FakeBoardCredentials` and
  `NoBoardLinks` are now in `IMPLEMENTATIONS`, with the real `BoardCredentials` and
  `BoardLinkingService` beside them.
- **The malformed-link guard had no test of its own.** An unbalanced `[` in a link was reached only
  when a Hypothesis test happened to generate one, so a full coverage run could now and then land
  at 99.99%. An explicit case covers it.
- **For whoever deploys it.** Nothing to change. A deployment with one big board and other small
  ones sees the small ones mirrored at the interval again.
- **Tests.** Two poller tests for the per-board clock, one updated for it, the Dockerfile pin test,
  six conformance rows and the malformed-link case.

## The api module, held to the refactoring checklist

- **The api module was checked against #266's checklist** (#266). An audit of `shannon/api/` kept
  eighteen findings and dropped ten as taste. Most were behaviour nobody had pinned, so a refactor
  could have changed it unnoticed. Two were real defects.
- **What the routes do is pinned before anything moved.** Every refusal's detail and log line, both
  webhook secrets (only the old one was ever tested), what `/health` logs and when it stays quiet,
  the last OAuth stop's refusals, its plain-text page, and that the lifespan hands the sign-in
  routes their service. Without that last one, a lost line left the suite green and every
  `/oauth/*` request answering 500.
- **The OAuth routes depend on what they use.** `RunsTheRoundTrip` is their slice of the
  verification service, declared where they use it, as the commands declare theirs. Their
  stand-in moved to `tests/fakes/verification.py`, and `IMPLEMENTATIONS` now checks both halves.
- **`/health` reads its collaborators the way the other routes do.** Its settings come through
  `SettingsDep`. The rule that a dead board, flusher or reminder sender is only mentioned while
  the rest works is now written once instead of three ways. Nothing it answers or logs changed.
- **The OAuth `code` and `state` no longer reach the logs.** Two access logs wrote every
  request's URI with its query string, so each sign-in left both in the production logs, against
  `oauth.py`'s own promise: uvicorn's, and Caddy's in front of it, which also kept the 303's
  Location and the next sealed `state` in it. A filter on uvicorn's access logger drops the query
  from `/oauth/` lines, and the Caddyfile's log block deletes `code`, `state` and the Location.
  Every other access line is as it was.
- **A webhook sender that hangs up mid-body is one warning.** It used to be an ERROR traceback,
  which anybody could write by starting a POST and dropping it. It is now dropped with one
  warning, and nothing is recorded.
- **For whoever deploys it.** The Caddyfile changed. `scripts/deploy.sh` recreates the `caddy`
  container, so a deploy picks it up. By hand it is
  `docker compose -f compose.prod.yaml up -d --force-recreate caddy`. Old log lines already
  written keep what they had.
- **Tests.** Characterisation tests for all three routes and the lifespan, the access-log filter
  and its installation, the filter against real uvicorn with both of its HTTP parsers, the
  Caddyfile's log filter, and a sender that leaves mid-body.

## The commands module, held to the checklist

- **`shannon/commands/` was checked against #266's checklist** (#267). An audit kept thirty-seven
  findings and dropped seventeen. Most were repetition across commands and behaviour nobody had
  pinned. Eight were real defects in what a member or an operator sees.
- **What the commands do is pinned before anything moved.** Every command's registered name,
  description and options; the warning each one logs when it is refused; and the order of the
  checks: GitHub is asked only after the reply is deferred, and for `/label` the role is checked
  before GitHub.
- **What several commands repeated has one home.** Discord's picker limits and the autocomplete
  type are in `commands/_choices.py`. "A, B or C" is `domain.text.listed`, which `/track`,
  `/remind` and `/status` share. Sentences more than one command says are in
  `commands/_words.py`, so no command imports another, and the commands with no tier share one
  check for a server. Seven protocols the commands declare are now held to their real classes in
  `IMPLEMENTATIONS`.
- **Error replies.** `/board link` and `/board show` answered GitHub's errors in its raw words, in
  red, with no wait for a rate limit. They now go through the reply table like every other
  command, and log `/board link could not finish:` and `/board show could not finish:` as the
  others do. The catch-all decided amber or red before unwrapping the error, so a rate limit there
  was red too.
- **Wrong or missing words.** A `/status` refused the lock dropped the "board has no column"
  note. `/priority` spoke of a column where a priority is a board field. `/set_channel` said
  "0 threads moved, each now locked" when none had moved.
- **The #147 rules.** `/status` echoed a typed value in Python's quotes instead of a code span,
  and the test that holds the rule now looks at replies, not only at errors. The value is cut at
  Discord's 100-character limit for a choice, so a long paste cannot push the reply past what
  Discord accepts, and a blank one gets a sentence with no code span. The replies about
  somebody already on an item opened the sentence with a mention.
- **For whoever deploys it.** `/register` and `/unregister` now log `/register could not finish:`
  and `/unregister could not finish:` like every other command, instead of `register failed:`.
  Anything that searches the log for the old words needs the new ones. No setting or migration.
- **Coverage follows SQLAlchemy's greenlets.** The async layer runs each query on a greenlet, and
  coverage.py lost the frame across that switch, so the lines after a query that raised were
  recorded on some runs and not others. `registration.py`'s losing race passed every time and was
  reported missed on two runs in three, which failed the 100% floor at random, on CI as well.
  `pyproject.toml` now sets `concurrency = ["greenlet", "thread"]`.
- **Tests.** Characterisation tests for registration, refusal logs and check order; a test that
  fails on the old code for each of the eight fixes; eight conformance rows.

## The db module, held to the checklist

- **`shannon/db/` was checked against the same checklist** (#268). An audit kept thirty-two
  findings and dropped fourteen. Most were repetition, comments that had stopped being true and
  store behaviour no test pinned; three were real defects. Nothing here changes the schema.
- **What the stores guard is pinned first.** A write about a thread an item has left is ignored;
  a queue outcome lands only on a delivery still being worked; a lost claim on a thread answers
  with the winner's ids; and the partial index that allows one open logged conversation per item
  is checked against the migrated schema, which Alembic's comparison cannot see.
- **Test sessions are built the way production builds them.** The integration fixtures left
  autoflush on where production turns it off, so a store missing a flush could pass its tests.
  The whole integration tier passes with it off.
- **Smaller and clearer stores.** The relationships nobody reads now raise instead of loading. The
  three advisory-lock key spaces live in `db/locks.py`, with a test that they cannot collide. A
  won thread claim answers from `RETURNING`, one statement instead of two, after every write. The
  rule for a one-time link that can still be followed is written once. The repository delete that
  `/unregister` wrote by hand is `RepositoryStore`'s now (#204).
- **`/register` no longer clears an App suspension.** It wrote the installation down as running
  whatever GitHub said, so every call for that owner then tried a token GitHub refuses. The
  suspension GitHub reports is kept, and `/register` says the installation is suspended instead
  of something untrue about why it failed. The refusal does not guess who suspended it.
- **A transcript claim is let go only by whoever holds it.** With two replicas, a pass whose claim
  had been taken over could release or count a failure against the new holder's claim, and a
  batch could be published twice. An emptied claim also kept its old failure count.
- **A ping that lands mid-sync keeps its row.** A sync read the row before the ping committed, saw
  nobody pinged, and deleted it by name, stamp and all, so the person was pinged again on the next
  event. The check is now part of the delete itself.
- **A mention key that is not plain digits is skipped.** In a logged message's stored mentions, a
  superscript digit used to fail the whole flush and full-width digits were read as an id. Only a
  row edited by hand can hold one; it is now skipped, as the docstring always said.
- **Coverage is held on Python 3.14 again.** #267 told coverage.py to follow greenlets, which
  forces its older tracer; on 3.14 that lost an async loop's exit arc and failed every coverage
  leg of CI. The setting is gone, with a comment on why. On 3.12 and 3.13 the old tracer can still
  miss `registration.py`'s race lines on a local run; the floor that gates a merge is 3.14's.
- **For whoever deploys it.** Nothing to change: no setting, no migration.
- **Tests.** Characterisation tests for the stores' guards and the partial index; a test that
  fails on the old code for each of the three fixes; a unit test that the lock key spaces stay
  apart.

## The discord_bot module, held to the checklist

- **`shannon/discord_bot/` was checked against the same checklist** (#269). An audit kept about
  thirty findings and dropped thirteen. Most were repetition, comments that had stopped being true
  and behaviour no test pinned; the rest were real defects, listed below.
- **What the renderers and the gateway keep is pinned first.** The exact text of a card change,
  that every code span defuses its mentions, linked mentions, the front cuts, how a panel is
  trimmed, and which Discord error becomes which of this project's errors, with its message.
- **`formatting.py` stays whole** (#210). Its renderers share one private vocabulary and one set
  of escaping rules, and the tests are already split by family; the module docstring and
  ARCHITECTURE.md say so. The three `<t:…>` time helpers, the one real seam, are in
  `discord_bot/timestamps.py` now.
- **Smaller and clearer.** One helper builds who a line is addressed to, where four did. One helper
  fences untrusted text, defusing it first, where seven call sites wrote it out; the one that
  skipped the defusing, a commit's short SHA when it has no title, now has it, which changes nothing
  for a real hex SHA. One rule breaks a masked link for both text pipelines. A plain panel is cut to
  Discord's message limit in `layout.as_message`, which every sender shares, not only for slash
  replies. The channel and thread lookups share one body. `PostsToThread.post` returns an `int`, as
  every production implementation already did; the one test stand-in that dropped it now returns it.
  The unused `thread_gone=` keyword and the `**_` catch-all on `format_ticket` are gone. A role name
  is matched by one rule on both sides.
- **An HTML comment never closed costs linear time.** Stripping comments from a GitHub body went
  quadratic on an unclosed `<!--`. The output is the same for every input.
- **Board values and unlinked teams are escaped.** Priority, Story Point, Iteration and Area went
  into a ticket's block raw, so an option named `<@&id>` pinged that role, and `**x**` or a
  masked link rendered. A team nobody linked was written as received. Both are escaped like every
  other piece of GitHub text.
- **A card change stays one line per field.** A multi-line description split the
  `-# Field: was → now` line, and a whitespace-only value showed nothing instead of `None`.
- **Network errors are Discord errors.** A connection reset or timeout went past the error
  mapping raw. After a thread was opened, that lost its id, and the retry opened a second thread.
  It now arrives as a Discord error, and an opened thread keeps its id. A command that meets one
  says Discord could not be reached, where it used to fall to "Something went wrong here."
- **A refused first message is not retried.** A thread whose first message Discord refused was
  retried once, and a command showed Discord's raw 403 text. It now gives up at once, and a
  command answers with the missing-permission reply.
- **Read Message History is checked at the door.** `/register` and `/set_channel` accepted a
  channel without it, and every later edit of the thread then failed. They now refuse it, as they
  do for the other permissions. Channels already registered are not checked again.
- **A refusal names each role once.** Two tiers configured with the same role name listed it
  twice.
- **What used to vanish is one line in the log.** A failure to let go of a deleted thread or
  channel was swallowed silently, and an error reply lost to a dropped connection surfaced only as
  a stray-task traceback. Each is now a one-line warning.
- **For whoever deploys it.** Nothing to change: no setting, no migration. A new `/register` or
  `/set_channel` needs Read Message History in the channel, which the invite already asks for.
  A network failure on a thread or channel call now logs as `could not reach Discord to …`; a
  member lookup still logs as `Discord would not say whether …`.
- **Tests.** Characterisation tests for the renderers and the gateway; a test that fails on the
  old code for each fix; a test that the comment strip matches the old one on edge inputs.

## The domain module, held to the checklist

- **`shannon/domain/` was checked against the same checklist** (#270). An audit kept about
  sixteen findings and dropped twelve. The layer was already sound, importing nothing but the
  standard library and itself; most findings were a docstring that said something untrue, a rule
  written twice, or behaviour no test of its own pinned. One reached a reply.
- **What the domain promises is pinned first.** Exact code spans (an inner backtick, padding, a
  run of backticks), `lines_within` at its budget, the shapes `LINK` refuses, and whose board a
  repository's is, including the empty owner that once sent a board write with no credential.
- **The domain rule has a guard.** A test reads every module in `domain/` and fails on an import
  from anything but the standard library and `shannon.domain`, or on a relative one that could
  climb out, as `config.py` already had one.
  ARCHITECTURE.md links it; the checker for the other layers is still #203.
- **A blank board gets a sentence.** `/board link` with nothing typed answered "`` is not a
  board", two bare backticks. It now says the board is missing in words, as `/status` does, and
  `code_span` says it needs something to quote.
- **One rule, written once.** The separator rule that splits a column name and a label name into
  words lives in `domain/text.py`, used by both. What one label stands for is the public
  `label_priority`, which three places rebuilt from a one-item list. `column_for` answers no
  column for no priority itself, rather than relying on every caller never to ask.
- **Errors live with the one service that raises them.** `BoardNotAuthorisedError` is in
  `services/boards.py` beside its siblings, and `WrongPolicyError` in `services/sync/items.py`.
  The names, messages and bases are unchanged; only the import path moved.
- **Contracts that say what the code does.** A review's `state` is GitHub's own spelling, read
  through `verdict`; the docstring said it was lowercased on the way in. Two protocols lose a
  `runtime_checkable` nothing checked. The tracking tables are read-only to the type checker.
  `is_json_array` is gone, since a decoded JSON array is always a list.
- **Small things beside it.** A draft card's state is written as `CardState.OPEN`, as the poller
  writes it. A transcript's times are converted to UTC before "UTC" is printed after them, rather
  than relying on the driver always handing back UTC. `test_state_changes.py` passes both type
  checkers at the standard every other test is held to, and leaves both "not clean yet" lists.
- **For whoever deploys it.** Nothing to change: no setting, no migration.
- **Tests.** Characterisation tests for the text helpers and board owners; the import guard; a
  test that fails on the old code for the blank board, for no priority's column, and for a
  transcript time with another offset.

## The github module, held to the checklist

- **`shannon/github/` was checked against the same checklist** (#271). An audit kept about thirty
  findings and dropped twelve. Most were repetition and comments that had stopped being true; the
  rest were real defects, most of them in what an error was filed as.
- **What the client, the mapping, the labels and the text helpers keep is pinned first.** The exact
  requests and headers, how each status is filed, what a payload's odd values read as, which labels
  a status change moves, and that the tag `capture` writes is the one `safe_text` reads.
- **The transport is its own module** (#210). `github/transport.py` holds how a request goes out and
  how its answer is filed. The typed client and the board reader share one, where the container used
  to build a second whole client for one PATCH, and the raw reads are off the protocol the services
  hold. `projects.py` stays whole. ARCHITECTURE.md says both, and why.
- **`github/` never imports the database.** `InstallationDirectory` and the installation webhook's
  handler are in `services/installations.py`, beside every other handler, with a test that keeps it.
- **Smaller and clearer.** One read and one body check, where four or five spelled each out. Every
  read escapes a repository's name as the writes did. One label rule behind `status_change` and
  `priority_change`. The tag a transcript stores is written and read by one pattern, in
  `domain/text.py`. A card move with no credential is refused before it is sent, and listing or
  opening a board takes one rather than defaulting it. Two protocols nothing consumed are gone,
  `test_mapping.py` leaves both "not clean yet" lists, and the conformance table has the rows it was
  missing.
- **A credential is not signed unless it is sent.** Every request asks for a token, and each one
  re-read the App's key and signed with it even when the answer came from the cache. The key is read
  once, and only a request that carries a signature makes one.
- **Not reaching GitHub is an outage wherever it happens.** A network error while minting a token,
  or while asking whether the App is installed, came out raw. `/register` answered "Something went
  wrong here" to an ordinary outage, and a reply on a diff could skip naming everybody. An install
  link that cannot be read no longer fails `/register` either.
- **A secondary rate limit waits.** A 403 that names one only in its message was filed as a refused
  credential, so the poller wrote the card move off for good, and a 429 that did waited out the
  hourly budget, which is another limit. Either now waits the minute GitHub asks.
- **`/register` no longer blames the App's key for an outage.** A server error or a rate limit while
  asking whether the App is installed told an admin to check the key. Each is now filed as what it
  is, and a rate-limited mint is recognised by the same rule as every other request.
- **An installation webhook no longer clears a suspension.** Only `suspend` and `unsuspend` say
  anything about one. Adding a repository to a paused App, or accepting its new permissions, marked
  it running, which is the bug #268 fixed for `/register`.
- **Text sent to GitHub.** `owner/repo#12` in a transcript wrote "mentioned this" into that item; it
  is defused like the other references. A name of up to 77 characters with hyphens in it was read as
  a login; GitHub's limit is 39. A transcript whose first line did not fit could leave a code fence
  open and swallow the end of the comment.
- **The App's own requests say who they are.** They went out without the API version, the media type
  and the name every other request carries.
- **For whoever deploys it.** Nothing to change: no setting, no migration. Two log lines moved with
  their code: "stopped following pages" logs under `shannon.github.transport`, and the installation
  lines under `shannon.services.installations`.
- **Tests.** A test that fails on the old code for each fix, and the guard on what `github/`
  imports.

## The runtime module, held to the checklist

- **`shannon/runtime/` was checked against the same checklist** (#272). An audit kept about twenty
  findings once duplicates were merged, and dropped ten. Most were names and comments that had
  stopped being true. Four were defects in how the process stops, and each is fixed below.
- **The order things start and stop in is pinned first.** Conversations load before the bot starts.
  Every loop is asked to stop before any is waited for, and the bot closes only after them. A
  `bot.close()` that fails still closes the container. A halt reaches a real uvicorn and runs its
  shutdown.
- **A stop no longer waits for ever on an open request.** Uvicorn waits for open requests with no
  limit by default. So one client that sent half a webhook body and went quiet held the whole
  shutdown open: no loop was asked to stop, and a process that halted itself never ended. It now
  waits ten seconds, which is as long as GitHub waits for an answer. A request cut off there gets a
  500, and uvicorn logs "Cancel 1 running task(s), timeout graceful shutdown exceeded".
- **Every shutdown step has a deadline.** Each loop still gets its grace for the work in hand.
  Then every loop still running is cancelled at the same time, and all of them get twelve seconds
  in total to unwind. That is above the ten seconds a thread being opened waits for its row. The
  Discord client, the bot's task and the container then get five seconds each. Before, a loop that
  would not unwind, or a database gone quiet under `aclose`, held the stop until Docker killed it.
  A step that ended in a cancel also skipped every step after it. The steps run as tasks that are
  watched and then left, because `asyncio.timeout` did not end a close that was stuck.
- **A process that stops itself now ends.** After its shutdown, uvicorn raises SIGTERM a second
  time to exit. As PID 1 in its container, the process does not die of that signal, and waits with
  no limit for any task the shutdown had to leave behind. It was left with its port closed and its
  state "running", so nothing restarted it. Both compose files now give the app an init. This was
  measured in a container, both ways.
- **An idle worker stops at once.** Between batches it slept out its poll interval, whatever the
  stop said. An interval longer than the grace got it cancelled and reported as a loop that would
  not stop. It now waits on the stop, as the poller, the flusher and the sender already did.
- **Loading the logged conversations has a deadline.** Startup waited on that query with no limit.
  It now has the fifteen seconds the database check has, and its own error line, "could not load
  which conversations are being logged".
- **Smaller and clearer.** There is now one list of the running tasks, `ProcessTasks`, which the
  shutdown and `/health` both read. It replaces five task fields that were copied by hand into a
  half-built liveness object. One `watch` call starts a task and reports how it ends.
  `Gateway.is_ready` had no callers and is gone. `gateway_is_ready` is now `gateway_is_up`, which is
  what it holds. The wait for the gateway reads its own result, so a failure in it is not taken for
  a connection. The liveness probe takes its clock as a parameter, so no test sleeps, and
  `test_liveness.py` leaves both "not clean yet" lists. The fixed sleeps in `test_lifespan.py` are
  waits on a condition now.
- **What `/health` and the docs say is true.** A worker or poller "running" means its task has not
  ended. It does not mean the task is getting anywhere. ARCHITECTURE.md lists every shutdown step
  with its limit, and says what still has none: code that blocks the event loop.
- **What it costs.** The longest a stop can take goes from about 40 seconds to 57. All four loops
  now share twelve seconds to unwind after a cancel, where each one used to have as long as it took.
  So a flusher or sender cut off while Discord rate-limits it can get up to about twenty seconds
  less than before. Under the init, nothing runs after the shutdown. A batch hand-back still on its
  way to the database at that point is lost, and those rows wait out their lease.
- **For whoever deploys it.**
  - Both compose files change. `stop_grace_period` is now 70s, and the app service has `init: true`.
    Anywhere else, give the container the same two things: at least 70 seconds before it is
    killed, and an init (`docker run --init`, or tini).
  - A clean stop now exits with code 143, not 0. `unless-stopped` restarts on either. A monitor that
    treats any non-zero code as a crash will now count every ordinary stop.
  - Raising `SHANNON_WORKER_SHUTDOWN_GRACE_SECONDS` means raising `stop_grace_period` by four
    times as much.
  - No migration. These log lines changed:
    - "a background task did not stop within 5.0s, cancelling it" is now "the delivery worker did
      not stop when asked, cancelling it", which names the loop.
    - New: "the delivery worker is still running 12.0s after being cancelled, leaving it".
    - New: "could not close the container while shutting down: still not done after 5.0s".
- **Left for later.** The webhook route reads its body before it checks the signature, with no
  read deadline, and the database has no `command_timeout`. Both are follow-ups. A halt asked for
  during shutdown was looked at again, and is still the no-op recorded above.
- **Tests.**
  - Each fix has a test that fails on the old code. One is a real uvicorn server held open by a
    stalled request body.
  - A shutdown with everything stuck runs on a clock that skips its waits. It has to take the sum
    the budget test holds below `stop_grace_period`, less uvicorn's ten seconds for open
    requests, which come before it, to within half a second.
  - The runtime tests ran twenty times in a row, all green.

## The services module, held to the checklist

- **`shannon/services/` was checked against the same checklist** (#273). An audit kept 88 of 107
  findings, a few of them one finding seen from two places. Forty-six were defects or wasted
  calls, and each is fixed in its own commit, below. The rest were moves, smaller refactors,
  comments that had stopped being true, and behaviour no test pinned.
- **What services do is pinned first.** What following a card off the board says, and what the
  poller remembers between passes. How the worker, the poller, the flusher and the sender stop.
  Every field a status change answers with, and what a repeated status asks of the board. The
  stand-ins now answer in the order Discord and GitHub do: a thread is looked up before a refusal,
  and a label the item already holds in another case is not added again.
- **Moves.** No reply or log text changed in a move.
  - Which item a thread is (`locate`, `FoundItem`) moved out of the workflow into
    `services/locating.py`, beside the reverse question: which thread an item is in.
  - Following a draft card off its board is `CardFates` in `services/card_fates.py`. Its lines
    still log under `shannon.services.projects`, so the poller reads as one stream.
  - The worker, the poller, the flusher and the sender each kept their own stop flag and wait, and
    two kept their own race against Discord. They share `StopSignal` in `services/stopping.py`.
  - `ItemKind` is one type where there were two, and `SyncFailedError` is in
    `services/sync/items.py`. `/regenerate` refuses a board card with the thread error from
    `locating`, in the same words, so the sync no longer imports the workflow.
  - A status change is two halves, a repeat and a change, and putting a status back has one
    handler.
- **Workflow.**
  - A merged pull request moved off Done with `/status` had its thread opened again, until the next
    delivery shut it. This is the second copy of a fix from "Four things the board and the commands
    disagreed about" (b7b6e85). That fix covered a status the item already had. A change to a new
    status still decided the lock from the status alone. Both halves now ask one rule.
  - `/priority High` on an item carrying both `HIGH` and `priority: High` took both off and put
    nothing back. The label it already carries now stays.
  - An item untracked while its status was being changed was told it was still being set up, and
    to try again, which could never work. The reply now says it stopped being tracked, that its
    label on GitHub was set, and that its thread was left alone.
- **People and relocation.**
  - A repository renamed away, whose old name somebody else now holds, is refused in one sentence
    everywhere, and every copy says what to do: register it again under its current name.
  - `/set_channel` did not check that either. It fetched by the stored name, and the sync could
    write into the server that registered the name's new holder. It now refuses. A move whose sync
    wrote nothing, because the delivery was stale, counted as moved while the thread stayed put. It
    now counts as failed, and the next run tries it again.
  - On a board card, `/assign`, `/request_review`, their opposites and `/regenerate` named the
    repository as if the card were in it. They now name the thread.
  - An issue thread is refused a reviewer before GitHub is asked, not after an issue read.
  - Following a renamed GitHub account asked GitHub anonymously, on the 60 calls an hour one
    address gets, which `/link` spends too. It now asks as the repository's installation.
- **Transcripts and the worker.**
  - Deleting a thread stopped its conversation only while an item still pointed at that thread.
    After a relocation none does, so the conversation in the old thread ran on. Deleting a thread
    now stops its conversations and drops what they hold, stopped ones included. Deleting its
    channel does not yet: see "Left for later".
  - A relocated item's transcript was dropped. The flusher found the item through the
    conversation's thread, which the relocation had moved on from. It now finds it by the item's id,
    so what was said in the old thread is published. Only a deleted item still drops a batch.
  - A message that committed just after the flusher read its batch could be deleted unpublished.
    The flusher now deletes only the rows it read.
  - The give-up notice counted every message waiting, including ones said after the batch was
    claimed, which are kept for the next batch. It now counts what was dropped.
  - A stop now ends a flush pass between conversations. A conversation claimed after the stop could
    be cut off mid-post and posted twice.
  - `/log_conversation` in a relocated item's new thread posted its notice and was then refused,
    because the conversation in the old thread was still open. It now refuses first and names the
    old thread. `/stop_conversation` there now takes the old thread out of what is captured, not
    the new one.
  - The worker logs a traceback for a failure that is not one of this project's errors, on the
    first attempt and at the give-up. A timeout with no message reads `TimeoutError`, where a
    colon and nothing after it made it look cut off.
  - The two transcript notices that could not be posted now log why.
- **Board poller.**
  - A rate limit on one board's read held every board in every server, for up to an hour. Each
    board is read with its linker's grant, so that limit is one person's. Only that board is held
    now. A rate limit on moving a card is the App's, so it still holds every board.
  - One board's GitHub or Discord failure ended the pass. Boards are read oldest first, so a board
    that kept failing stopped every board after it. The failure is now logged, loud once and then
    at DEBUG, and the pass goes on to the next board.
  - A board too big for one page left its 60-second clock when a read failed part-way, and was
    read whole every 2 seconds after that. It now stays on the slow clock.
  - A board whose Status field cannot be read logged a line for every card on every pass. It now
    says so once per board, and the line per card is DEBUG.
  - One `board_state` read a pass, where there were two. "Four things the board and the commands
    disagreed about" added the second for the hand-over, which can use the first: nothing the pass
    writes reaches the rows it looks up. A hand-over or a deleted card whose thread was let go of
    elsewhere first no longer logs, shuts or tells that thread.
- **Announcements.**
  - A ping whose claim could not be given back left no trace, and the person was recorded as told
    and never rung. It is now an ERROR naming the rows to clear. A line's claim that could not
    be given back now logs the database's own error too.
  - A draft switch logged "telling ..." for a retried delivery that posted nothing.
  - A refusal while the bot is out of a server was dropped for good. Discord answers a removed bot
    as if it lacked a permission, and a permanent error is never retried. The CI result, the
    approval round-up and the label, state, draft and commit lines now ask whether the bot is still
    in the server, and are retried when it is not, as notes and item threads already were.
    `SyncResult` and `Arrival` carry the thread's server (`guild_id`) for this.
  - A comment that was posted, but whose message id could not be written down, failed the
    delivery. The retry found the claim spent and stopped, so the thread the post had reopened
    stayed open. It is now a warning, and the thread is shut again as usual.
  - A CI result reads the check runs before the pull request. Most suites on a commit finish while
    sibling suites still run, and the check runs alone refuse those, so they no longer pay for a
    pull request read. The price: a finished suite whose pull request has moved on, or closed, now
    pays for the check-runs listing too. A suite both superseded and still running now logs "still
    has ... running", not "has moved off".
- **Other sync.**
  - `/pr` with a link under a repository's old name could answer with that old name. It now uses
    the name GitHub gave with the item.
  - A link with no number was refused only after the rename check, which asks GitHub and can write
    the new name. It is now refused straight after the parse.
  - `/refresh` logged every failed card on a board as the same `repo#number`, the board's own
    number. It now names the card by its title and board.
  - A thread that opened after the wait for it gave up left only the ERROR that said it might be
    lost, and a late failure reached asyncio's "Task exception was never retrieved". Each now has a
    line of its own.
  - The "review requested again" lines name the pull request and the role, and the `/track` audit
    line names the member as `discord:<id>`, like every other service line.
- **Identity and access.**
  - A sign-in on GitHub Enterprise asked github.com who had signed in, and sent it the Enterprise
    token. It now asks `SHANNON_GITHUB_API_URL`, with the headers every other request carries.
  - GitHub not answering during a sign-in was a 500. It is now a refusal that says to try the
    command in Discord again.
  - Under `SHANNON_REQUIRE_PROVED_LINKS`, a proof made before links went through Discord still
    counted. A forwarded link once signed in whoever clicked it, so such a proof may name somebody
    else's account. It no longer counts there, and the reply asks for `/link` once more.
  - A proved login that GitHub has since given to another account was judged by that account's
    access. It is now refused, and the reply asks for `/link` again.
  - Losing a `/register` race to another server's registration of the same repository said this
    server had been registered. It now says one of the two was, and a second run says which.
- **Boards.**
  - `/board link` decided what it replaced from a read taken before asking GitHub, so a board
    linked in between kept the cards a poll had paired with it. It now locks the row before
    deciding. `/board unlink` locks it too, so the grant it forgets and its reply come from what a
    link in flight committed. Both lock the board's cards first, in id order, and the row after
    them, which is the order a sync takes its item and then a renamed repository's row. The other
    way round, a link racing a sync that follows a rename was a deadlock.
  - `/unregister` deleted the repository row before it reached the items, the opposite order to a
    sync, so the two could deadlock. It now locks the items first.
  - Linking or unlinking a board rewrote every item row of the repository and moved each one's
    `updated_at`, which `/refresh` orders by. Only rows with a card or a column to clear are written
    now, so the `/refresh` order survives a board change.
  - A stored board secret that was not ASCII, or did not decrypt to UTF-8, raised. It now reads as
    absent, with the warning a row under an old key gets.
  - A granted board token stays out of `repr`, so a stray `%r` or a traceback cannot print it.
  - `/board show` reads the linker's grant once when the linker is the one asking.
- **Smaller refactors.** Every per-board memory in the poller is keyed by `board_key`. Only the
  poller's protocol asks what another read of a board would cost. One helper turns a stale
  delivery away. `LabelsItems` asks only for the two label writes the workflow makes, and
  `PeopleOutcome` has no defaults. The check announcer builds on the shared `ReadsWhoWroteIt`.
  Registration checks admin against the one ladder in `shannon.github.people`. The board picker
  finds a bare number's owner through `board_owner`. The two ends of a push are narrowed, not
  asserted. The identity App is a required keyword, like the other two. A table says which kinds
  each `/refresh` scope covers, and a test holds it whole. The link-sync builders are
  `build_pull_request_link_sync` and `build_issue_link_sync`, so neither reads as the item sync.
- **Comments.** They now say that a quoted board key is accepted, that two servers linking one
  board at once can leave it shared, and that a compare lists the newest 250 commits. A sync says
  what it answers, raises and steps over, and that `ItemLock`, not the row lock, makes two syncs of
  one item take turns. The lock comments follow `PullRequestPolicy.shut`. The announcer docs no
  longer say there are two, or that only one reads GitHub, and the sync package's docstring names
  every module in it. The people, audience, round-up and transcript comments say what the code
  does now.
- **A correction.** "A conversation in a thread, published to the item" says the README covers
  how relocating an item leaves a conversation armed against the old thread. The README does not
  cover it. The limit still holds: that conversation goes on capturing the old thread until it is
  stopped or the thread is deleted.
- **For whoever deploys it.**
  - No new setting, and no migration.
  - With `SHANNON_REQUIRE_PROVED_LINKS` on, a member whose proof was made before migration `0039`
    is refused changes on GitHub until they run `/link` again.
  - Sign-in now works on GitHub Enterprise, through the `SHANNON_GITHUB_API_URL` it already needs.
  - A relocated item's transcript is now published, where it was dropped.
  - An announcement refused while the bot is out of a server is retried on the worker's backoff,
    where it was dropped at once.
  - The poller holds a rate-limited board on its own, and the others go on being read.
  - Linking or unlinking a board no longer reorders `/refresh`.
  - These log lines changed:
    - "%s was already %s on %s#%s" read "was already was assigned", and the same for its three
      siblings. It says "was" once now.
    - "%s turned %s %s in thread %s" is now "discord:%s turned %s %s in thread %s".
    - "review requested again from %s" is now "review requested again on %s#%s from %s (%s)", and
      the same for its out-of-date twin.
    - "could not %s %s#%s on a refresh: %s" and "an unexpected failure trying to %s %s#%s on a
      refresh" name a card as "the card %r on board %s of %s".
    - "GitHub listed no checks on %s", "%s still has %s running, so its checks are not announced
      yet" and "nothing ran on %s, so nothing is said about it" now give the repository first, as
      "%s at %s".
    - "GitHub's rate limit is spent, waiting %ss before reading the board again" now ends "before
      reading any board again". A board's own read no longer reaches it.
    - A board's own GitHub or Discord failure was "could not read the project board, carrying on",
      with a traceback. It is now "could not finish reading board %s belonging to %r for %s,
      carrying on with the other boards: %s".
    - "gave up waiting for a thread to be attached to tracked item %s; if one was opened it is in
      the channel with nothing pointing at it" now ends "a later line says how the claim ended, and
      without one any thread opened is in the channel with nothing pointing at it".
    - "not forgetting that card %s was in %r ..." is DEBUG, not INFO.
    - The worker's retry and give-up lines carry a traceback for a failure that is not one of this
      project's errors, on the first attempt and at the give-up.
    - New: "GitHub's rate limit is spent for board %s belonging to %r for %s, read with its
      linker's authorisation; not reading that board again for %ss. Other boards carry on".
    - New: "nothing on board %s belonging to %r for %s has a column, which is what a Status field
      that cannot be read looks like; the columns its cards were last seen in are kept until it
      reads again".
    - New: "thread %s was attached to tracked item %s after all" and "a thread being opened for
      tracked item %s failed after the wait for it was given up: %s".
    - New: "could not give back the %s ping for %s on tracked item %s, so they are recorded as
      told and never will be; clear notified_at on those item_assignments rows to have it said".
    - New: "could not record which message the note %s on %s#%s (tracked item %s) went out as, so
      an edit to it cannot be shown".
    - New: "github could not be reached for a sign-in: %s".
    - New, as the reason in a retry line: "this bot is not in server %s at the moment, so %s could
      not be posted in thread %s"; and in `/set_channel`'s failure line, "%s#%s could not be moved
      just now. Its thread stays where it was."
- **Left for later.**
  - A capture that commits late, below the claim of a batch that is given up on, is deleted with
    that batch but not counted in the notice. It needs a race, and the flusher never read that
    message.
  - Deleting a channel stops conversations by item, not by thread, because a conversation does not
    record its channel. That goes wrong both ways after a relocation. An item moved out of the
    channel leaves the conversation in its old thread there open, and what it holds is still
    published. An item moved into the channel has the conversation in its old thread, in another
    channel, stopped and its waiting messages dropped, though that thread still stands.
  - The warning for a board secret that cannot be read still blames
    `SHANNON_BOARD_CREDENTIAL_KEY`, even for a corrupted row.
  - Two servers linking one board at the same moment can still leave it shared. The comments say
    so now; an advisory lock around the check would close it.
  - `FakeThreadGateway.archive` raises its set error before it looks the thread up, where the real
    gateway looks first and returns early for a thread already archived. Its `set_shut` ignores
    `refuses_every_lookup`.
- **Tests.**
  - Each fix has a test that fails on the old code.
  - Characterisation tests came first, for card fates, how the four loops stop, and what a status
    change answers with and asks of the board. A stop is proven to wake a loop already parked in
    its wait, and the item lock is proven held by an event, not a race of timers.
  - A guard on what `services/` imports, and on `db/` and `discord_bot/` never importing it.
  - The conformance table has a row for every role services declare.
  - Eleven test files leave both "not clean yet" lists.

## The CI gate counts a matrix leg that never started

- **`CI` passed while the macOS Nix shell never ran.** The gate read `needs.*.result`, which
  gives one result per matrix. A leg that never got a runner is left out of that result, and
  the legs that ran decide it. GitHub cancels such a leg after about fifteen minutes. That
  happened four times in three weeks, and the gate passed each time. One was a push to main, so
  an image was published from a run in which the macOS shell had never been tried. A leg
  cancelled after it had started was counted, so a superseded run did fail the gate.
- **The gate now reads every job of its run attempt from the Actions API** and fails on any
  finished job that neither passed nor was skipped. It needs `actions: read`, and only that
  job has it. A run whose macOS leg could not get a runner is now red, and re-running the
  failed jobs clears it, because a re-run attempt lists the jobs it carried over with the
  results they had. Checked against those past runs: the four runs read red, and the re-run
  and a normal run on main read green.

## The layer order is checked in CI

- **The import rule in ARCHITECTURE.md was kept by hand** (#203). Four tests held parts of it,
  for `config.py`, `domain/`, `github/` and `services/`, and nothing checked the rest, so the
  first import running up the layers would have landed without a word.
- **`lint-imports` now checks it**, in the quality job and in the Nix shell, against five
  contracts under `[tool.importlinter]` in `pyproject.toml`:
  - Every package imports only the packages below it, directly or through another module, and
    `api/` and `commands/` never import each other. The list is exhaustive, so a new top-level
    module fails until it is given a place.
  - `github/` never imports the database.
  - FastAPI, Starlette and uvicorn are imported only by `api/`, `runtime/` and `main.py`.
  - discord.py is imported only by `discord_bot/` and `commands/`.
  - No command imports SQLAlchemy.
- **The tree passed as it was**, with no exemption and no import changed. Each contract was
  seen to fail on an import added to break it.
- **The four tests stay.** They hold what a contract cannot say: that `domain/` imports only the
  standard library, that httpx is the sign-in flow's alone, and that `sync/` never imports the
  workflow.
- **For whoever develops on it:** `import-linter` is a new dev dependency, and
  `uv run lint-imports` joins the checks to run before a push. It leaves a
  `.import_linter_cache/` folder, which ignores itself and which the image build leaves out.

## A service builds no query of its own

- **Services open the transaction and the stores hold the SQL**, but nothing checked it (#204).
  `/unregister` once deleted the repository row itself; that delete moved into
  `RepositoryStore` in #273.
- **A test now holds it.** From SQLAlchemy, a service imports only the session and its errors,
  `sqlalchemy.ext.asyncio` and `sqlalchemy.exc`. The tree passed as it was, and the test was
  seen to fail on a query import added at the top of a service and inside a function.
- **It is a test, not a contract**, because `lint-imports` sees an outside package only by its
  top name, so it cannot tell SQLAlchemy's session from its query builders.
- **The one exception** is the advisory lock in `services/sync/one_at_a_time.py`, which has no
  table behind it. Row types and column widths from `shannon.db.models` stay: with nothing but
  the session, a service cannot build a query from them.

## Every test but the command tests is type-checked

- **72 test files were exempt from mypy, pyright or both** (#205). Production code was already
  fully checked; these test files were listed in `pyproject.toml` so that the checkers could
  gate everything else.
- **58 of them now pass both checkers**, and they leave the lists. Nothing in the checkers was
  relaxed, and no test, assertion or parametrised case was dropped or loosened. The fixes give
  the tests their true types:
  - fixtures say what they yield: the integration tests' client is a `DeliveryClient`, not the
    `AsyncClient` inside it;
  - secrets are passed to `Settings` as `SecretStr`;
  - a value that may be absent is checked with `assert ... is not None` before it is used;
  - stand-ins match what they stand in for. The bot's error explainer returns a `Panel`, and the
    lifespan tests lay their fakes over the real container instead of writing into its fields;
  - names are imported from the module that defines them.
- **What is left on the lists** is the command tests and the tests of the replies they send.
  They hand a `FakeInteraction` where a `discord.Interaction` is wanted, which cannot be typed
  until the commands take something narrower (#207). One call in the bot's tests keeps an inline
  suppression for the same reason: it hands a fake to discord.py's own error handler, whose
  signature is not ours.
- **Two signatures were wrong.** `cut` and `clipped` in `discord_bot/safe_text.py` already
  turned `None` into an empty string, and tests check that, but they said they took only `str`.
  They now say `str | None`. Nothing else in `shannon/` changed.
- **For whoever develops on it:** `typing-extensions` is now a named dev dependency. It was
  already installed; a test now imports `get_protocol_members` from it, which `typing` only has
  from Python 3.13.

## The two type-checker exemption lists agree

- **mypy and pyright each list the test files they do not check yet**, and the lists had drifted
  apart (#206). Six files mypy skipped and pyright checked were fixed for both by #205. Seven
  command tests are still on pyright's list only.
- **Those seven stay checked by mypy, and `pyproject.toml` now says why.** Their helpers have no
  return annotation, so mypy reads the `FakeInteraction` they build as `Any` and lets it pass,
  while pyright infers the type and does not. Both checkers find the rest of each file clean.
- **A new test holds the rule:** every file exempt from mypy is exempt from pyright too, and every
  listed file exists. No file was added to or taken off either list.

## The commands hand their helpers an invocation, not a discord.py interaction

- **Below a command's callback, nothing names discord.py** (#207). Discord calls a command's
  callback with a `discord.Interaction`. The callback now wraps it once in a `DiscordInvocation`,
  and the guards, the replies and every helper take an `Invocation`: who ran the command, where,
  and the way to answer. A helper that read a member, a role or a set of permissions takes a small
  protocol or plain values instead. A test holds every function in `commands/` to this.
- **Why a wrapper.** A protocol the real interaction satisfies by itself was tried before and
  pyright refuses it: the interaction's `response` is a discord.py descriptor, and pyright compares
  the descriptor, not what reading it returns. The wrapper reads it and hands on what it read,
  which both checkers accept.
- **Capture reads a message the same way.** It takes `Said`, which names only what it reads off a
  `discord.Message`. The tests' stand-in message is no longer cast to a real one.
- **Every test is type-checked.** The command tests and the tests of the replies were the last 14
  files on the two checkers' exemption lists. They pass both checkers now, so both lists are gone,
  which finishes #205. A test fails if either checker gains a list again, or if a file switches a
  checker off for itself. No test, assertion or parametrised case was dropped or loosened.
- **Tests run a command one way.** `press` in `tests/support/commands.py` calls a command's
  callback as discord.py does. It replaces the casts and inline suppressions each test file had
  for this. `typed_into` does the same for an autocomplete and `backstop` for the bot's error
  handler, which removes the last inline suppression on a stand-in interaction.
- **The stand-ins are checked against what they replace.** `FakeInteraction`, `FakeMessage` and
  the fakes for the response, the followup and the message a followup sends are rows in the
  conformance table, beside discord.py's own classes.
- **What users see is unchanged.** Every reply, refusal and log line reads as before. One thing
  moved: `in_the_channel` reports Discord refusing the public `/link` note as a
  `DiscordGatewayError`, so `/link` catches that rather than discord.py's own error.

## The sync service puts the steps in order, and the recorder decides

- **The database half of a sync has its own module** (#208). `ItemSyncService` in
  `services/sync/items.py` read the row, decided what a snapshot meant, wrote it and rendered the
  block, and then spoke to Discord. The first half is now `ItemRecorder` in
  `services/sync/recording.py`, behind a `RecordsItems` protocol. The service asks it, then speaks
  to Discord, then settles the thread's lock.
- **Who a block rings is decided beside the notifier.** Resolving the people a block names to
  Discord accounts, leaving out anybody who ran `/mentions off`, and the #259 rule for names in a
  description are one function, `who_rings`, in `services/sync/notifications.py`.
  `DESCRIBED_RINGS_FOR` moved there with it.
- **The thread lock stays in the service.** It is the one decision checked again against the row
  before it is made, because a newer sync may have been through while Discord was being written to.
- **`items.py` is 806 lines, down from 1358.** The issue asked for about 700; it was written when
  the file was smaller, and even then its own scope could not reach that.
- **Nothing a user or an operator sees changed.** Every log line reads as before. Six now come
  from the `shannon.services.sync.recording` logger instead of `shannon.services.sync.items`: a
  repository nobody registered, a channel nobody mapped, a stale delivery, a thread rebuilt from an
  old delivery, and the two about a review asked for again. The three tests the issue named pass
  unchanged.

## The commands are handed their parts in three groups

- **`_commands` in `container.py` takes 5 parameters, down from 19** (#209). It builds every slash
  command, and it was handed each collaborator as its own argument, two of them of the same type
  (the two sync services). They are now three groups, built in `build_container`'s call to it:
  what the commands are built from (the database, GitHub, the tier gate and the GitHub access
  check), what acts on items and their threads, and who is who (installations, linked accounts and
  boards). The conversation log and whether capture is on stay plain arguments.
- **A test holds the limit.** No function in `container.py`, methods and nested functions
  included, may take more than 8 parameters. Every other function there already took 6 or fewer.
- **Nothing else moved.** `build_container`, the `Container` it returns and every command it
  installs are as they were, and each command is handed the same object as before.

## The large modules stay whole

- **The four modules #210 named were looked at for a seam, and none is split** (#210). The
  issue's rule was to split only where the prose already names a seam, and otherwise to write down
  why it stays one. Each file's docstring now says, and so does ARCHITECTURE.md.
- **`discord_bot/formatting.py`** was already decided under #269. The seam #210 named, panels
  apart from their layout, was already cut, and the time markup has gone to `timestamps.py`. Its
  renderers share one private vocabulary and one set of escaping rules.
- **`services/workflow.py`** names one job and no seam. A status change is one ordered sequence:
  every refusal before the first write, the labels on GitHub, then the row, the thread and, for a
  move into or out of Done, its lock under the item's hold, and the board's card last. The board
  steps work from the same row as the rest, so cutting them out would spread that order across
  modules.
- **`services/projects.py`** had one seam, following a card off the board (#198), and it has been
  `card_fates.py` since #273. What is left is one pass over one board, every half of which acts on
  the same listing.
- **`github/client.py`** had one seam, how a request reaches GitHub, and it has been
  `transport.py` since #271. What is left is one adapter and the narrow handles over it.
- **No code moved**, and no test changed.

## Recovery targets and the runbook

- **`docs/recovery.md` is the runbook for when the bot is broken, gone or compromised** (#213). It
  is written for a second operator who did not write the code, and covers a lost server, a corrupt
  database, accidental deletion, a failed deploy, a leaked credential and a GitHub or Discord
  outage. Each step says whether a script does it or a person does.
- **The targets are an RPO of 24 hours and an RTO of 4 hours.** They hold once off-site backups
  (#211) exist. Until then a lost disk loses everything only the database knows, and the runbook
  says so and gives the rebuild without a dump.
- **Every table has a row saying what it holds and how to get it back,** and every check on an
  enum column lists the values the code knows. A test fails when a table has no row, or when an
  enum column's check is missing or lists other values than the code.
- **The restore steps were tried, not just written.** A `pg_dump -Fc` loads into a fresh database
  under a different user and keeps its sequences, including after the database is dropped and
  created again. The runbook empties the database first, because `pg_restore --clean` drops only
  what is in the dump, and keeps the bot stopped meanwhile, so nothing acts on the old data.
- **A rollback after a deploy that added a migration leaves the bot down.** Found writing the
  runbook and reproduced in a scratch stack: compose runs the old image's `migrate` again, it cannot
  find the newer revision, and the app container is left created but not running. README and
  `scripts/README.md` said the old code would run against the newer schema. They now say what
  happens, and the runbook gives the way forward and the way back.
- **Taking an old board key out does make people authorise again.** README, `.env.example`,
  `requirements.md`, `config.py` and `board_credentials.py` said a rotation never needs it.
  Nothing re-encrypts a stored authorisation, so one written under a key that is taken out reads as
  absent. They now say to keep old keys unless one leaked.
- **Smaller corrections found on the way.** INSTALLATION.md said changing the Postgres password
  means removing the database volume; an `ALTER ROLE` does it, and only changing the user needs
  that. The `psql` line in `compose.prod.yaml` expanded `$POSTGRES_USER` in the host shell, where it
  is not set; it now expands inside the container. CONTRIBUTING.md's checklist names the runbook
  for a new table and a new enum value, since the new test fails without them.

## A rollback never strands the bot

- **`deploy.sh` no longer rolls back past a migration the old build does not have** (#322). Every
  image runs `alembic upgrade head` before `app` starts, and an old image has no file for a newer
  revision, so its migrate step stopped with `Can't locate revision` and compose left no app
  running at all. Before rolling back, the script now reads the database's revision and asks git
  whether the old commit has its migration file. If not, it prints `NOT ROLLING BACK` and leaves
  the new build running, which is still the only build that can start on that database.
- **A rollback by hand across a migration now stops before it changes anything.** `--rollback`
  and `deploy.sh <an older commit>` used to move the clone, rewrite `.deploy-previous-tag` and pin
  the tag before their migrate step failed. The same check now runs before the registry check and
  the checkout, and says `Nothing has been changed`. It runs there because after the checkout the
  script runs again from the target's own copy, and an older copy never asks. When the clone is
  on a commit from before this check, such as on the first deploy after a box updates, the older
  copy has already checked out the target, so the message then says the clone has moved and gives
  the `git checkout` that puts it back.
- **When the database cannot be read, the running build stands in for it.** It runs on that
  database, so the database is at least at its newest revision. A commit the clone does not have is
  said in its own words: the early check stops on it, and the rollback does not try it, since
  whether it could start cannot be checked.
- **The rollback message says which revision the old build runs on.** It used to say "old code is
  now running against a newer schema", which could not happen.
- **`deploy.sh` has tests now.** `tests/unit/test_a_rollback_never_strands_the_bot.py` runs the
  real script against a fake box: a git clone with an `origin`, and stand-ins for `docker`, `curl`,
  `jq`, `id`, `flock` and `sleep` that model the database's revision and what migrate does with
  it. With either check removed, the tests that cover it fail, and the first one reproduces the
  stranded bot. They are skipped on Windows.
- **The runbook, README and `scripts/README.md` describe the new behaviour.** Going back across a
  migration is one procedure, under *The database is ahead of the code*.

## A Discord outage is not the build's fault

- **`deploy.sh` asks about Discord before it changes anything** (#323). `/health` counts the
  gateway, so while Discord was down a new build failed the deploy's check, the rollback failed it
  too, and the script reported `ROLLBACK ALSO FAILED` over two builds with nothing wrong with
  either. It now stops with `Nothing has been changed` while the running build is not connected to
  Discord, unless given `--without-discord`.
- **It also stops while Discord's API does not answer the box,** and no flag gets past that.
  discord.py retries the gateway for ever, but not its login, so a process started then stops and
  restarts in a loop, and so would the old one a rollback starts. It asks
  `https://discord.com/api/v10/gateway`, which needs no token, and only where `.env` has one.
- **With `--without-discord`, a new build that waits on Discord as the old one did is kept,** and
  the script exits 3, a new code. So is one deployed while nothing healthy was running, as in a
  rebuild: no build was seen connected, so nothing says it is at fault. With the flag, it warns of
  a target whose own `deploy.sh` is from before this change, since that copy checks the new build
  and counts Discord. It does not refuse one: going back to an older commit is also the way out of
  a build that never connects. It counts as waiting only after answering that way for 30
  seconds in a row: a build that stops itself at login, as one with a bad token does, answers the
  same way for a moment on every restart. Missing privileged intents show only once the gateway
  answers, so such a build is kept, and fails when Discord is back.
- **If Discord was fine at the start, a new build that never connects is rolled back,** as the
  build's fault. When the old build then waits on Discord too, the message says Discord went down
  during the deploy and the new build may not be at fault, instead of `ROLLBACK ALSO FAILED`.
- **Only the copy that starts a run asks,** and it hands its answer to the copy it re-runs after
  the checkout, in the environment. Asking again there could catch the running build between two
  gateway sessions and change the answer halfway through. A re-run copy given no answer was started
  by a copy from before this change, which asked nothing, so it asks itself, and a refusal then says
  the clone has already moved and gives the `git checkout` that puts it back.
- **It does not redeploy the commit already running while that build only waits on Discord,**
  unless given `--force`. Doing so changed nothing, and wrote that commit over the tag `--rollback`
  goes back to. With `--force` it no longer writes over that tag either.
- **`--help` lists the options and the exit codes.**
- **The runbook, README, INSTALLATION and `scripts/README.md` describe the new behaviour,** with
  an *Exit 3* section and a Discord API cause under *Exit 2* in scenario D, and scenario F's advice
  updated.

## A GitHub outage keeps captured conversations

- **A transcript GitHub cannot take while it is down is held, not dropped after 25 minutes**
  (#324). The flusher counted every failed publish towards its 6 attempts, 5 minutes apart, so a
  GitHub outage of 25 minutes deleted what was said in logged threads, where the delivery queue
  rides out about 2 hours of the same outage and loses nothing.
- **Only a failure that points at the batch counts now.** A 5xx, a timeout, no connection or a rate
  limit says nothing about the body, so it is not counted. A refusal, a 404, a token GitHub will
  not take or any other error still counts, and the batch is still dropped after 6 of them.
- **`GitHubUnavailableError` says which status GitHub answered with,** or None where no answer
  came back. It is also the transport's catch-all, so without it a 410 from a repository whose
  issues were turned off, or a redirect the bot will not follow, would read as GitHub being down.
- **A batch held through an outage is given up on once its oldest waiting message is as old as a
  delivery's window,** `SHANNON_WORKER_MAX_ATTEMPTS` worth of backoff, about 2 hours by default,
  and never under 30 minutes, so a low setting cannot drop an outage within minutes. Its messages
  are deleted and the thread says so, as before. Both windows come from the one setting, so
  raising it through a long outage gives deliveries and transcripts longer together.
- **What waited out the bot being down gets the whole window again.** The window runs from the
  oldest message or from when the process started, whichever is later. Measured from the message
  alone, a batch left waiting through more than 2 hours of downtime would be dropped on the first
  502 after the restart, where the old count gave it 6 tries. A delivery's attempts are counted,
  not timed, so downtime does not use them up either.
- **The runbook and the README say so.**
- **For whoever deploys it.** Nothing. No setting and no migration.
- **Tests.** The transcript tests hold a batch through a 5xx, no answer or a rate limit well past 6
  passes, give it up at the first pass after the window from its oldest message, hold it at least 30
  minutes under a zero window and a full window after a restart, and still count a refusal, a 410 or
  a redirect, also between outage passes. The client tests pin the status each catch-all error
  carries. The container test pins the flusher's window to the queue's, at two settings.

## A cancelled Discord write no longer wedges the bot

- **A write cancelled while discord.py sleeps out a global rate limit leaves Discord reachable**
  (#290). discord.py 2.7.1 shuts a gate every request waits at, sleeps out the limit and opens it
  again, with no `try`/`finally`. The delivery worker's 60-second deadline cancels writes, so one
  deadline inside that sleep left the gate shut, and every later thread post, edit and lookup
  waited for good. So did every slash command that makes one before it replies, such as
  `/refresh` and `/regenerate`. `/health` stayed green because the websocket was up.
- **The client now opens the gate again when a request is cancelled,** if it is still shut, and the
  request stays cancelled, so nothing lands late or twice. Only a cancel does: any other error
  leaves the gate alone.
- **The gate opens before the limit is over.** Any cancelled request opens it, not only the one
  that shut it, so what was waiting goes out early, meets the limit again and is retried. Those
  extra 429s are the cost #290 accepted.
- **The member lookup is still never cancelled,** because a cancel would now open the gate early
  for everyone. Its docstring says so.
- **For whoever deploys it.** Nothing. No setting and no migration.
- **Tests.** discord.py's real HTTP client talks to a fake Discord on loopback: a write that meets
  a global 429 and is cancelled mid-sleep leaves the next request getting through, and the same
  steps on discord.py's own client still wedge, so the test says when the fix can go. A pin fails
  first if discord.py renames the gate. A 404 leaves a gate another request shut alone.

## A stopped deploy is finished or undone

- **`deploy.sh` runs detached** (#325). It used to run on the ssh terminal, so a dropped session
  or Ctrl-C stopped it wherever it was: after the checkout, after `.env` was pinned, between
  migrating and swapping, halfway through its own rollback. It now runs in a session of its own
  and writes to `/var/log/shannon-deploy-<time>-<pid>.log`, which the terminal only follows.
  Ctrl-C or a dropped session stops the following, and the deploy carries on: Ctrl-C on a
  terminal exits 130 with `The deploy carries on`, and a dropped session shows ssh's own 255.
- **A deploy stopped halfway keeps a record, and one command finishes or undoes it.**
  `.deploy-run/` holds the step it had reached and what it found at the start, written before
  each step that changes something. `/opt/shannon/.deploy-run/deploy.sh --resume` carries on from
  that step, its own rollback included. `--abort` puts back the build, `.deploy-previous-tag` and
  the clone, and `.env` (pinned to the old commit from the swap step on), and exits
  1, as a rollback does. It refuses, exit 2, when the old build could not start again: from the
  migrate step on, the database is past it or it is not in the clone; from the swap on, nothing was
  running before. Both use only the record. A re-run used to read the build to go back to from
  `/health`, which by then could be the new one. A `--resume` from between the queue wait and the
  swap waits for the queue again, and stops with exit 2, the record kept, if it stays busy. Every
  deploy refuses while a record waits.
- **Older copies of the script are kept out of a stopped deploy.** They know nothing of the record,
  and one could act around it: a `--rollback` from the clone, after a deploy of an older commit
  was stopped past the pin, found the old build answering, said `Nothing to do` and exited 0, with
  `.env` naming the build the next restart would bring up. While a record waits, `.deploy.lock` is
  a symlink to `.deploy-run`, so every older copy stops at its lock with `Is a directory`, before
  changing anything.
- **A copy that knows the record carries out the run.** The target's own copy takes over only if it
  reads the same record. For a target from before #325 this copy carries out the rest itself, with
  that commit's `compose.prod.yaml` and `Caddyfile`. So a run this copy carries out no longer warns
  of a target whose copy counts Discord: that copy no longer checks the new build. A run started
  from a clone still on an older commit is handed over as before.
- **A failed pull, a queue that does not go quiet and a failed migrate step put the clone back,**
  and the migrate step `.deploy-previous-tag` too, so their `Nothing has been changed` is true. A
  migration that got part way, to a revision the old build does not have, exits 2 and says so: the
  old build still serves, but could not restart. In a run an older copy started, a refusal before
  the record says the clone has moved and how to put it back, instead of `Nothing has been changed`.
- **A failure after the record exists exits 2,** with the two commands, not 1, which says nothing
  was changed.
- **Tests stop it at every step.** `tests/unit/test_an_interrupted_deploy.py` stops a deploy at
  each step, by a power cut and by `kill`, and checks that `--resume` deploys and `--abort` puts
  the box back as it was. It also covers a stop during the rollback and during an abort, a
  half-done checkout, runs started by the copies from before #323 and #325, a hand-over to a newer
  copy, and the watching stopped by a hang-up, Ctrl-C or closed pipes. The fake box's `docker`
  and `curl` can stop or hold the run at a chosen call. It gains a `setsid` for macOS, and its
  `jq`, `date`, `id`, `sleep` and `flock` are now sh, which keeps each run about a second faster.
- **The runbook, README, INSTALLATION and `scripts/README.md` describe the new behaviour.**
  Scenario D's *The deploy was interrupted* is now two commands and a few notes, in place of a
  four-step diagnosis. That diagnosis stays only for a run carried out wholly by copies from before
  #325, which keeps no record, and is the only run that still needs `tmux`.

## A deleted channel stops only its own conversations

- **Deleting a channel stops the conversations whose thread was in it, and no others** (#306). It
  used to stop them by item, from the items whose thread was in the channel. `/set_channel` moves
  an item to a new thread in another channel and leaves its open conversation on the old one, so
  after a move that went wrong both ways. Deleting the channel the item moved out of left the
  conversation armed against a dead thread, and the flusher still published words that were
  deleted with the channel. Deleting the channel it moved into stopped the conversation in the old
  thread, which still stands, and dropped what it was holding without a word.
- **A conversation records the channel its thread is in,** written when logging starts, from the
  item's channel while the item still points at that thread.
- **A conversation that does not know its channel is asked about** when a channel is deleted:
  Discord is asked where its thread is, the answer is written down, and one in the deleted channel
  stops with the rest. A thread that has gone is forgotten.
- **Each new session checks every logged thread that can still publish.** Discord replays
  nothing it missed into one, so a thread or a channel deleted while the bot was away was
  announced by nothing, and its conversation stayed armed for good. Now each connect that starts a
  new session asks Discord whether each of those threads stands. One that has gone is forgotten,
  and one that did not know its channel has it written down. Only a conversation that is open or
  still holds messages is asked about, and an active thread is answered from the cache. The
  flusher does not wait for this, so a batch already due when the process starts can go out first.
- **Discord refusing or failing to answer is never read as gone.** The conversation is left as it
  is, with a one-line warning, and asked about again at the next connect, or at the next deletion
  if it still does not know its channel.
- **For whoever deploys it.** Migration `0040` adds the column and fills it where the item still
  points at the conversation's thread. The first connect after the deploy asks Discord about every
  conversation that can still publish, so one the old code left armed against a deleted thread
  stops then. A stopped conversation with nothing waiting is never asked about and may keep an
  unknown channel for good, which is harmless.
  No setting.
- **Tests.** A conversation is started, its item relocated, then the old channel deleted: it stops
  and its messages are gone. With the new channel deleted instead, it stays open and keeps them.
  Both fail on the old code. Others cover the connect check, a row Discord answers for, one whose
  thread has gone, one Discord refuses to look up, a relocation landing before the insert, the
  client's new hook and its wiring, and the migration's fill.

## Tracked items are locked in id order wherever one transaction writes several

- **Two writers took several tracked items in no fixed order** (#307). A board poll recorded its
  cards in the order the board listed them, and a deleted channel let go of its threads in the
  order Postgres found the rows, which changes every time a row is written. `/board link`,
  `/board unlink` and `/unregister` take the same rows in id order (#273). So a poll or a channel
  deletion could hold one row and wait on another that one of those held while it waited on the
  first, and Postgres failed one of them. A failed poll is tried again on the next pass and a
  failed command can be run again, but a failed channel deletion is not. An item nothing visits
  again, such as a draft card parked in a column, keeps pointing at a thread that is gone, and the
  conversations logged in the channel stay armed until the bot next connects.
- **Both now take their rows in id order.** The poll writes its cards sorted by item. The channel
  deletion locks the channel's rows in id order before it writes them, as the holds do. A row that
  joins the channel between the two statements is still written out of order, as every row was
  before.
- **For whoever deploys it.** Nothing.
- **Tests.** Each holds the lowest-id row, starts the writer, and waits until it is blocked. A
  higher-id row must still be free while it waits. Both fail on the old code.

## Two servers linking one board at once no longer both succeed

- **Two servers could both link the same board** (#308). `/board link` refuses a board another
  server mirrors, but each link locks only its own repository's rows and the check is a plain
  read. Two links of one board at the same moment each read nothing, both committed, and both
  members were told it worked. A board two servers claim is read as nobody's, so neither was
  polled again until one of them unlinked, and only `/board show` said so.
- **Two links of one board now go one after the other.** A link takes the board's own advisory
  lock, keyed on its owner (case ignored) and number, after its cards and repository row and
  before the check. The second waits, then reads the first one's row and is refused as taken. Two
  unrelated boards whose keys hash alike only wait for each other for one transaction, which does
  not include the GitHub read.
- **A pair made earlier can still exist,** so reading a board two servers claim as nobody's, and
  `/board show` saying so, stay. It can be one linked before #201, or one this race made on any
  build before this one: `/board show` in either server says so, and `/board unlink` in one of them
  clears it. A link typed under an account's new login, while the other server's row still has the
  old one, can also make a pair; the lock does not cover that, since the two keys differ.
- **For whoever deploys it.** Nothing.
- **Tests.** Two servers link one board, the first held inside its check: the second waits on a
  lock, one link succeeds, the other is told the board is taken, and one server mirrors it. It
  fails on the old code, where the second never waits. The lock key spaces test holds the new key
  apart from the others.

## Giving up on a transcript batch keeps a message it never read

- **Giving up on a batch could delete a message it never read** (#309). A captured message takes
  its id when it is written and is seen only when that commits, so one can commit below the
  batch's claim after the last attempt read it. Giving up deleted everything up to the claim, so
  that message went too, and the notice in the thread did not count it. #273 fixed the same race
  for a batch that goes out.
- **Giving up now deletes only what the last attempt read,** as publishing does, and the notice
  counts the same rows. A message that committed late waits for the next batch, which starts with
  no failures, and goes out with it or is counted in its own notice. A batch whose item is gone is
  still dropped up to its claim, since it is never read.
- **For whoever deploys it.** Nothing.
- **Tests.** A message holds a lower id and commits just after the last refused attempt reads its
  batch. The notice counts one, the late message is still waiting, and the next batch publishes it.
  It fails on the old code, where the late message is deleted.

## A damaged board secret is no longer blamed on the credential key

- **Every board secret that would not open was blamed on the key** (#310). The warning said the
  current `SHANNON_BOARD_CREDENTIAL_KEY` could not read it, also for a row that is damaged: not
  ASCII, not a token at all, or opened by a current key but holding no text. An operator who
  believed it could replace a working key, which loses every other authorisation in the table,
  and the damaged row stays damaged.
- **A damaged row now says so.** Its warning says the row is damaged in the database, that the
  key is not the cause, and that the person can authorise again. A well-formed token no current
  key signed keeps the old warning, since putting the key back is its fix. A token damaged inside
  its body still gets that one, because a broken signature looks the same either way. Both still
  count as absent, and neither logs the secret, what it holds, or a key. This closes the "Left for
  later" line about it.
- **For whoever deploys it.** Nothing.
- **Tests.** Rows that are not ASCII, not a token, the wrong version, too short, not whole blocks,
  or not UTF-8 read as absent and never name the key; they fail on the old code. A token under
  another key still names it. What counts as a token's shape is tested on its own: every byte put
  in or in place of a character, wherever the key that wrote it still opens the result, counts as
  a token, stray whitespace and missing padding included.

## The thread stand-in looks a thread up before it refuses, and the board skip is tested

- **The thread stand-in answered some refusals before it looked the thread up** (#311). The real
  gateway fetches a thread first: a thread that is gone is not found, one already as asked gets no
  edit, and only an edit can be refused. `FakeThreadGateway.archive` raised its set error first,
  and its switch for a refused lookup reached only `channel_of`. A test could pass on an answer
  production never gives. Nothing in production was wrong.
- **Every stand-in method the real gateway starts with a lookup now stops at a refused one
  first.** `update`, `post`, `revise`, `set_shut`, `channel_of`, `is_archived` and `archive` raise
  it before anything else, and `delete` steps over it, as the real one does. `archive` looks the
  thread up and raises its set error only where it would make an edit. No existing test relied on
  the old order. This closes the "Left for later" line about it. The write paths' own failure
  switches still fire before they find out whether the thread is there.
- **The skip in `forget_the_board` is tested.** A row that took a card after `hold_the_board`, and
  that somebody else holds, is skipped rather than waited for, because waiting is the deadlock the
  hold avoids. No test held such a row, so removing the skip left the suite green.
- **For whoever deploys it.** Nothing.
- **Tests.** The stand-in tests show a missing thread is not found whatever the archive would say,
  one already archived is never refused, and a refused lookup stops every method that looks up and
  changes nothing; they fail on the old stand-in. A link holds the board, a poll gives another item
  a card, a sync holds that item, and the forget clears the first and leaves the second. It runs
  under a lock timeout, so removing the skip fails it in seconds instead of hanging the run.

## The thread stand-in's write switches wait for the thread to be found

- **A write switch fired before the thread stand-in looked the thread up** (#340).
  `refuses_every_update`, `fail_next_update`, `post_error` and `revise_error` raised before
  `update`, `post` and `revise` found out whether the thread was there. The real gateway looks
  first, so a deleted thread is not found and no write is refused. A test could take the refused
  branch for a thread production would rebuild, and `fail_next_update` was used up by a call that
  never reached Discord. #311 left these out of scope, as its entry says. Nothing in production
  was wrong.
- **Each write now looks the thread up first.** A thread that is gone is not found whatever the
  switch says, and `fail_next_update` waits for the first update that would reach Discord, as
  `fail_next_shut` does. A refused write still leaves an archived thread archived. No existing
  test relied on the old order.
- **For whoever deploys it.** Nothing.
- **Tests.** Each switch, on a thread that is gone, is not found; they fail on the old stand-in.
  Each still fires on a thread that is there, and `fail_next_update` survives a call to a thread
  that is gone and fails the next one that is not.

## Merge stacks are followed in their threads

- **A merge stack was invisible** (#289). GitHub stacks pull requests: an ordered chain in one
  repository, each one's base the branch of the one below, landing from the bottom up. `stacked` was
  turned away at the endpoint, the payload's `stack`, `base` and `head` were dropped, and no layer's
  thread heard anything about the others.
- **A stacked pull request's block has a `Stack` row**: the stack's number, its layer and the
  stack's size, and a link to the thread of every other tracked layer. A layer opened in a new
  thread (its old one deleted, or moved to another channel) is linked in the other blocks from the
  next read of its stack.
- **A layer is told when it joins, moves, moves to another stack or leaves.** Joining a stack and
  moving to another are told on that layer's own delivery only, which GitHub sends to a pull request
  that joins a stack; a layer tracked after it joined is placed from its next one. GitHub sends an
  event for joining only, so every `opened`, `reopened`, `edited`, `closed`, `synchronize` and
  `stacked` delivery of a stacked pull request reads the whole stack (`GET
  /repos/{owner}/{repo}/stacks/{number}`) and compares it with what was written down. The order and
  number of deliveries do not matter. Positions shifting because a layer below merged, left or was
  dropped from GitHub's list, or one was added on top, say nothing.
- **Only a layer's own delivery tells it that it left,** and only one no newer delivery of it that
  reads the stack has overtaken. A newer label, review request or draft switch does not count.
  Merging the top layer merges every layer below at once, so a layer missing from GitHub's answer
  may have merged with its own delivery still on the way. It keeps its place until then, and the
  other layers' blocks leave it out. Nor is a layer told it left while its own payload still names
  the stack.
- **The layers around it are told too.** The lowest open layer hears it is now the bottom once every
  layer below has merged. Every open layer GitHub lists after one that closed without merging hears
  it is blocked, once per close while its row still reads closed, so a layer that reopens and closes
  again blocks them again. Only GitHub's list read on the closing delivery says it, since GitHub
  sends no event when a layer leaves or moves and the rows cannot show which layers are above.
  Nothing is said when that list cannot be read, no longer holds the closing layer, shows it open
  again, or holds it in another stack than its payload names. A layer not placed in a list's stack
  (in no stack yet, or in another) is told nothing from that list. Every layer hears once that its
  stack landed, and only once its own thread already shows it merged. Only GitHub's list says it: a
  stack GitHub no longer answers for, or closed with nothing listed, is not said to have landed,
  since it may have dissolved, and the rows cannot show which layers left with no event before they
  merged.
- **A sibling's thread that is gone or refused does not fail the delivery.** It is logged, and its
  place is still written down. A failure that may pass, such as Discord being unreachable, fails the
  delivery before anything is written, so the retry says the line. A retry against the same answer
  from GitHub repeats nothing, even after another reconcile has owed the blocks a redraw in between.
- **When the stack cannot be read**, the pull request's own payload still places it in a stack it
  joined or moved to, and an open layer written down at that same place leaves the other layers'
  blocks. The other layers of both stacks have their blocks redrawn. A close is not said. A new
  position in the same stack, and every other layer's place, wait for the next delivery that can
  read it. A 404 for the stack the payload itself names is not believed while the pull request is
  open. A stack read that is open with no layers, or lists a layer it cannot read, is an outage.
- **Two reconciles never write over each other.** Each takes its stacks' advisory locks, waiting ten
  seconds in all and never into the delivery's deadline, and widens them when a row it reads sits in
  another stack. Every write is made only over the revision its plan read, so the loser writes
  nothing and is tried again.
- **Blocks whose place changed are redrawn** through `/regenerate`'s silent sync, five per delivery
  at most. Each starts only inside a quarter of the delivery's time and never past its deadline,
  with room for its read from GitHub, cut off whole at five seconds (its HTTP calls and any wait
  behind another token mint, but never a query or write in Postgres), and two seconds' wait for an
  item somebody else is writing. That wait ends by the time limit, and what follows it (the row
  written, the edit in Discord) is left to a margin kept before the deadline. A thread Discord
  archived is archived again afterwards. A row records which revision its block shows, and every
  sync that renders the block pays it, so a redraw not reached stays owed rather than lost. A layer
  that left is in no stack, so the next delivery of any stack in the repository pays its redraw. A
  redraw that fails for good counts as done, and that block catches up on its own next sync.
- **A new `/track` kind, `stack`,** on by default, turns the lines and notes off. The `Stack` row
  stays.
- **For whoever deploys it.** Migration 0041 adds columns to `tracked_items` and fills none: a pull
  request's branches are learned from its next delivery, and its place from its own next `opened`,
  `reopened`, `edited`, `closed`, `synchronize` or `stacked` delivery. No App permission or event
  changes: `stacked` is an action inside Pull requests, and reading a stack needs Pull requests
  read. The stack read asks for API version `2026-03-10`, the one GitHub documents the stacks
  endpoints under; every other read keeps its pinned version. Check one stack read against a real
  stack after deploying. If GitHub refuses it, the payload fallback still places a layer in a stack
  it joins or moves to, takes an open layer written down at that same place out of the other blocks,
  and says no close; a new position or size in the same stack, and every other layer's place, stay
  as they were until a read succeeds. If it answers 404 instead, the 404 is believed for every
  delivery except an open pull request's whose payload names that stack: a closed or merged layer's
  delivery (`closed`, or `edited` on a closed one), or an open pull request's delivery whose payload
  names no stack while its row is in one, takes the stack as gone. The other open layers then leave
  the blocks until a read succeeds. In the second case the delivered layer is also told it left. No
  landing is said off a 404. An open pull request whose payload names another stack falls back to
  the payload, as above, when that stack answers 404 too.
- **Tests.** The comparison is tested on its own: joining, leaving, moving, moving stacks, quiet
  shifts (a merged layer dropped from the list included), a gone stack, a top layer landing, a
  landing said only from a list, a late delivery telling nobody it left, a shorter list and a
  payload that still names the stack, notes, the fallback (both stacks' other blocks owed a redraw),
  a layer in a new thread owing the other blocks one, a pull request GitHub lists in two stacks
  (placed by its own newest payload, any other layer kept where its row is, and told no note from
  the other list), the block's neighbours, unlisted layers, one key per close, a close said only
  from a list that holds it closed in the stack its payload names, a layer the plan leaves in no
  stack told no note from a list, a delivery that did not read its own stack saying nothing of
  leaving it, a payload naming a stack GitHub answered 404 for placing nothing, and the line keys.
  Every line's and note's wording is pinned, and a branch named after a mention rings nobody. The
  mapping keeps a fork's head out, keeps a stack's number when its place is unusable, and treats an
  open empty stack as an outage. The client reads a stack under its own version and reads `merged`
  either way round. The store's writes are pinned over a moved revision, `unlist` included, and each
  notes the thread its plan read; the newest delivery that reads the stack is only ever raised. End
  to end: a `stacked` delivery is taken and each layer told once, blocks link each other and owe
  nothing once redrawn, the same delivery again is quiet, a layer GitHub drops is told it left, also
  when only a draft switch was taken after its delivery, while a delivery older than one taken or
  worked through is not believed about leaving (one older than a delivery that read no stack
  included), two layers that swap are each told, only its own delivery places a layer in a stack or
  moves it to another, and two of them never reconcile at once (one naming no stack included, which
  reads its row again under its own key and is told it left where an older one placed it meanwhile),
  a delivery whose stack line never ran is still noted as it is taken, a layer found in a stack not
  yet locked is read with both locked and moved only by its own delivery, nor moved into a list
  behind its own stack's, a chain longer than the rounds leaves its last link alone, every row is
  written in id order with the delivered one's own note among them, a 404 the payload contradicts is
  not believed, and the payload still places the layer, an outage falls back to the payload and says
  no close, a close of a layer never placed still blocks, a close retried after its layer moved to
  another stack is not said, a layer placed during an outage takes a stale row out of the other
  layers' blocks, a layer opened in a new thread is linked in the other blocks from the next read, a
  layer GitHub lists again is back in the other blocks, a second close worked through before its
  reopen is still said, a stack landing tells each layer once, a deleted sibling thread does not
  fail the delivery, an unreachable one is told on the retry, a failed or lost write says no line
  twice, nor does a retry after a fall back owed the blocks a redraw, and a thread with stacks off
  is not told. No stack wait runs into the delivery's deadline, and a delivery out of time goes back
  before taking a lock. The redraws stop at five, at their time and at the delivery's deadline, a
  layer that left and missed its redraw is paid by the next delivery, a block that fails for good
  gives up its place, one that may pass stays owed, and an ordinary sync pays what its block owed.
  The budget test adds the stack waits to the item wait, a redraw's HTTP calls are cut off together,
  a token mint's included and a wait behind another, a redraw's wait for its item ends by its time
  limit and is worked out once its connection is out of the pool, and the redraws and the stack line
  are wired to what the budget counts. Migration 0041's defaults and check are read out of the
  database.

## Chains made by hand are followed, and a new base or a merge into a branch is said

- **Pull requests stacked by hand looked unrelated** (#289). The second part of merge stacks. Each
  one is opened on the branch of the one below, with no stack on GitHub, and no thread or block said
  so.
- **Their blocks have the `Stack` row too:** `Chain from #7 · layer 2 of 3`, with a link to each
  other layer. A chain is named after its bottom pull request, never shown as a stack number.
- **Three notes, as for a GitHub stack:** now the bottom, blocked by a close, and landed. Joining,
  moving in or leaving a chain posts nothing: the pull request's own opening, closing or new base
  shows it already.
- **A chain is worked out from the rows,** since GitHub keeps no list of one: from each pull
  request's branches and state, on every lifecycle delivery of any pull request in the repository,
  under one lock. Nothing is read from GitHub for it. A layer GitHub moves onto the merged one's own
  base keeps its place. Where two target one branch, the one already in the chain keeps the place.
  A branch work landed on before its pull request was opened, such as `develop`, starts no chain.
- **A pull request given another base says so:** ``Now targets `main` ``, ``Was `feat-a` ``. It was
  a redraw nobody saw.
- **A merge into another branch names it.** "Merged" alone read as landed. The header now says
  ``Merged into `feat-a` `` and whose branch that is, with a link, and that pull request's thread
  hears `#13 was merged into this branch`. A merge into the default branch reads as before, and so
  does one in a repository whose default branch the delivery does not give. The thread is shut and
  the board left alone, as for any merge.
- **Redraws owed are paid by any pull request's next lifecycle delivery,** not only by one of a
  GitHub stack, still five at most. They end at the first read GitHub does not answer, so an outage
  costs a delivery one timeout.
- **`/track stack` covers a new base and a merge into this branch as well.** The merged header stays
  under `/track state`.
- **For whoever deploys it.** Migration 0042 adds one empty column to `tracked_items`,
  `pr_names_stack`. No App permission, webhook event or setting changes. Chains appear on the first
  lifecycle delivery in each repository, for the pull requests whose branches are known by then:
  those with a delivery since 0041. Nothing is posted for one found that way, and its blocks are
  redrawn five per delivery. Going back to 0041 clears the places in chains, which the build before
  this would show as GitHub stacks. A release pull request that is open already, onto which
  `develop` has had no merge this bot saw, can read as the bottom of a chain until the next one is
  opened. GitHub does not document whether the `edited` it sends for a base it changed itself
  carries the old one; if not, that line is not said, and the chain is still right. Check one such
  delivery.
- **Tests.** The chain rules on their own: any order, forks (one waiting beside a layer that merges
  or closes included), shared branches, loops, branches kept, moved or used again, splits, joins,
  and a second pass that writes nothing. Each note and what keeps it unsaid, and a landing in every
  order. The rows one read brings, which writes move the counter a stack's line is keyed on, and
  what a payload's `changes` may hold. End to end: a chain formed, landed, blocked, made into a
  GitHub stack and back, stack 7 beside the chain from #7, a stack not read yet, a chain written
  between a stack's line and its retry, a delivery waiting for another's pass, GitHub down during
  the redraws, a base changed, overtaken or retried, and a merge into a branch with its parent open,
  finished, shared or its thread deleted.
## Another site can run on the same server

- **Shannon's Caddy was the only site the server could have.** It holds ports 80 and 443, and
  `scripts/deploy.sh` keeps the stack files as they are in this repository, so a second site had
  nowhere to go.
- **Caddy now also reads `/opt/sites/*.caddy` on the host.** Each file is one site. Shannon's own
  block has not changed, and with no files there everything is as before.
- **For whoever deploys it.** Nothing, unless there is another site. A file in `/opt/sites` that does
  not parse stops Caddy from starting, and Shannon with it, so run `caddy validate` in the `caddy`
  container after every change there.
- **Tests.** The import and the mount name the same directory; it fails on the old files.

## An approval taken back and given again is announced again

- **The second "Approved" on a commit was never said** (#346). The message was claimed once per
  commit. When a review was dismissed, or somebody asked for changes, and the approval came back
  without a push, the thread stayed silent and the author and the assignees were not told that the
  pull request waited on them again.
- **It is now said once per round of approvals.** The claim also counts the reviews that were
  dismissed or asked for changes. The bot reads that list already, so this makes no extra call to
  GitHub. An approval on top of an approval is still one round.
- **A dismissed review no longer holds up everybody else's.** It counted as an answer that was not
  an approval until the same person reviewed again. GitHub does not count it, and now this bot does
  not. With every review dismissed, nothing is said.
- **Not changed.** A dismissal on its own still says nothing in the thread (#348), and does not
  start the check either: the message comes with the next approval, or with the last review request
  withdrawn. A reviewer asked after the message, who then approves too, does not repeat it.
- **It can be said once more than needed,** when an old approval that its author has since replaced
  is dismissed, and somebody approves again.
- **For whoever deploys it.** Nothing. Claims already stored still hold, except on an open pull
  request where a review was once dismissed or asked for changes: its next approval can repeat the
  message once.
- **Tests.** Each way to lose an approval and get it back on one commit, a new base in between, a
  round handled twice and from both of its triggers, and a claim stored by the build before.

## A dismissed review is said in its thread

- **The thread went on showing a dismissed review as it was** (#348). The approval or the request
  for changes stayed there as a message, and nothing said that it no longer counted.
- **It now gets a line under it**: `bob dismissed alice's request for changes`, with the reason and
  a link back. It rings nobody, and it is said once per review. The message the review went out as
  is not touched.
- **"Approved" follows when that was the last thing in the way.** With a request for changes
  dismissed and everybody left approving, the author and the assignees are told at once. Before,
  nothing was said until somebody approved again. A dismissed approval never does this.
- **One read from GitHub per dismissal,** of the pull request's events, because the webhook says
  neither what the review was nor why it was dismissed. A dismissed request for changes also makes
  the reads behind "Approved". If GitHub cannot be reached, or does not list the dismissal yet, the
  line waits up to half an hour, then goes out without either.
- **`/track comments off` stops the line** and `/track approvals off` stops "Approved", each on its
  own. With both off, GitHub is not asked.
- **An edit to a review that was dismissed** now reads `alice left a since-dismissed review`. It read
  "dismissed a review", which named the wrong person.
- **Not known.** GitHub does not document whether it also sends a dismissal when a push makes an
  approval stale. If it does, one push can post one line for each approval it dismissed, worded
  `alice's approval was dismissed by a new commit`. If it does not, nothing is said there, as
  before.
- **For whoever deploys it.** Nothing. The App's permissions and events stay as they are, and
  reviews dismissed before this get no line.
- **Tests.** The read, over pages and malformed rows; each wording, with accounts that are gone and
  mentions in the reason; each `/track` switch alone; GitHub down, slow, refusing and not listing it
  yet; and the round-up after a request for changes, after an approval, and with somebody else still
  asking for changes.

## A chain lands only when its top layer has

- **A chain of pull requests stacked by hand could say it landed while its top layer was still
  open** (#347). When a layer merges and its branch is deleted, GitHub moves the layer above it. If
  that move was worked through before the merge, the layer above dropped out of the chain, and the
  ones left were told that the chain had landed.
- **GitHub is now asked in that one case:** a layer has left the branch of one that still reads
  open. If that one has merged, the layer keeps its place. If not, somebody moved the layer, and it
  leaves the chain as before.
- **The order no longer matters.** The chain ends with the same places, and nobody is told that it
  landed while a layer is open.
- **If GitHub cannot be reached,** nothing is written or said for the chain, and the delivery is
  tried again. If GitHub refuses the read, the layer leaves, as before.
- **One read for a layer that somebody moved,** and none for a chain that lands in its own order. If
  the delivery of the merge never gets here, each lifecycle delivery in that repository asks again
  until `/regenerate` is run in the merged pull request's thread.
- **Not covered.** A layer somebody moved by hand onto the same branch, just before the one below it
  merged, can look like one GitHub moved. It then stays in the chain.
- **For whoever deploys it.** Nothing. There is no migration and no new setting, and the App's
  permissions and events stay as they are. A chain that already lost its top layer is not repaired.
- **Tests.** Every order of a landing, onto `main` and onto another branch, with two merges late and
  with the middle layer merged into the bottom one first; a layer moved by hand; GitHub down,
  limiting, slow and refusing; and the chains' lock free while GitHub is asked.

## A landed pull request's authors are not rung for the one stacked on it

- **CI results and reviews asking for changes rang people whose work had already landed** (#349).
  When the pull request below is squash merged or rebase merged, `main` gets new commits and not the
  originals, so GitHub lists the originals on the pull request above. Their authors were rung there
  until somebody rebased it.
- **Those commits no longer count.** The bot reads the commit list of each merged layer below, in a
  chain made by hand or a GitHub stack, and leaves those commits out. One that closed without
  merging has not landed, so its commits still count.
- **A file only the merged layer touched** now reads `` `lock.py` came with #7, which has merged. ``
  It names and rings the author of the pull request under review, who has to act on it.
- **Who is still rung.** For a CI result: the author, the assignees, and anybody who also wrote a
  commit of this pull request's own. For a review with file lines: whoever made each file with this
  pull request's own commits. For a review in one line: the author, and whoever wrote a commit of
  this pull request's own.
- **Cost:** one read per merged layer below, and its answer is kept in memory. A pull request with
  none below costs one database query and no read. If GitHub refuses the read, everybody is rung as
  before and the next message asks again. If GitHub is down, the message waits as it does for the
  reads beside this one.
- **Not covered.** A pull request below that this bot does not track; one this pull request was
  moved off by hand; a second pull request on the same one; commits the one below had already
  replaced by a rebase or an amend when it merged; a middle layer squash merged or rebase merged
  into the one below it, once that has merged too; and commits past the 250 GitHub lists.
- **For whoever deploys it.** Nothing. There is no migration and no new setting, and the App's
  permissions and events stay as they are.
- **Tests.** Squash, rebase and merge commit, green and red; somebody who wrote on both; a parent
  that is open or closed; a GitHub stack; the file lines, with several layers and with accounts that
  are gone; GitHub down and refusing; and no extra read without a merged layer.

## Merging the base in no longer announces the base's own commits

- **A push that merged `main` in announced commits `main` already had** (#350), in a thread with
  `/track commits on`: those by whoever pushed or pressed "Update branch", and those with no GitHub
  account. A merge of more than 250 commits also ended with "earlier commits in this push were not
  announced" when none of them would have been.
- **Now a push announces only what is new to the pull request.** The bot compares the base branch
  with the new head, and takes out what the pull request had before the push. The footnote counts
  the same way.
- **Work older than GitHub's list is found.** GitHub lists the newest 250 commits of a push. Your
  own older ones, pushed with a merge of a busy `main`, were only counted before. Now they are
  announced, within the ten for one push.
- **Cost:** one call, only when a push holds a merge and something to announce, or has more than 250
  commits. If GitHub is down for it, the push is tried again.
- **As before:** work merged in from a branch that is not the base is announced when the pusher
  wrote it. A force push is one line.
- **Not covered.** The base's commits are still announced when its branch is gone, when it already
  has the push, or when the pull request has more than 250 commits. The same goes for `main`'s
  commits when `main` is merged straight into a pull request that is stacked on another.
- **For whoever deploys it.** Nothing. There is no migration and no new setting, and the App's
  permissions and events stay as they are.
- **Tests.** Merges of the base by the pusher, by somebody else and with no account; work pushed
  with the merge, older than the list and past ten; another branch; every case where the base cannot
  tell; GitHub down, then the retry; and which pushes make the call.

## What GitHub does with stacks and with a base it changes itself is checked

- **Two things the stack and chain lines rely on are not clearly documented by GitHub** (#351). Both
  were tried in a scratch repository on 2026-12-30, and both hold. No behaviour changes.
- **Reading a stack.** An App's token reads one with Pull requests: read, which this App has, and is
  answered 403 without it. Merged layers stay in GitHub's list, in their places, before and after
  the stack has landed. So the bottom note and the landing have what they need.
- **A base GitHub changed itself.** The `edited` delivery names the old base, so the thread says
  `Now targets`. GitHub sends it for a stack once the layer below has merged, and for a chain made
  by hand once it has deleted the merged branch.
- **New to know, for chains made by hand.** When the merged branch is deleted through the API
  instead, GitHub closes the pull request on it and does not move it.
- **For whoever deploys it.** Nothing new. The two checks the entries for #289 ask for after a
  deploy are still worth one look in a real thread: the token tried here was the one GitHub gives a
  workflow, and not this App's.
- **Tests.** The real bodies, cut down, with the tests' own repository and numbers put in.

## Several copies agree on the one that reads the boards

- **Two copies that both read boards could undo each other's card moves for good** (#214). Only a
  setting prevented it, `SHANNON_POLL_BOARDS=false` on every copy but one, and nothing noticed when
  somebody forgot it.
- **Now the copies elect one, through a lock in PostgreSQL.** It reads the boards. The others stand
  by, and one of them takes over at its next pass when the reader stops or dies. For a machine that
  disappears, that takes about half a minute more.
- **The lead is checked before each card is changed**, not only at the start of a pass. A copy that
  loses it part way finishes the card in hand and starts no other.
- **A move under way while the lead changes is not lost.** It does not write over a status set
  meanwhile. One that Discord fails takes its status back, and is made again: a card seen for the
  first time is now noted only after waiting for whoever is changing its item, and only if that
  left the item as it was.
- **The same goes for `/status` on one copy.** Where somebody's `/status` sets the item while the
  poller is still writing a card move to GitHub, the move no longer writes over it.
- **`SHANNON_POLL_BOARDS` now says that a copy may read boards.** Leave it on everywhere, or set it
  to `false` on a copy that must never do it.
- **Not covered.** This does not make it safe to run two whole copies: both would still connect to
  Discord. That is #215.
- **For whoever deploys it.** Nothing. There is no migration and no new setting. The copy that reads
  boards keeps one more database connection open, and so does each copy that stands by. After the
  start the log says `this copy reads the project boards now`. The lock needs a direct connection
  to PostgreSQL, not a pooler in transaction mode.
- **Tests.** Two copies started together; the reader stopped, killed, and cut off part way through
  drafts, archived, deleted, converted and moved cards; a database that stops answering; and a move
  undone while the lead changes.

## The queue keeps each item's deliveries in order

- **Two workers could handle the deliveries of one pull request the wrong way round.** The queue
  never gave one delivery to two workers, and promised nothing more. A comment handled before the
  pull request it is on was there is ignored for good, and lines could land in the wrong order. One
  worker runs today, so nobody has seen this. It is the first part of #215, which adds more.
- **Now a worker leaves alone what another one has.** Each delivery is stored with what it is about:
  the repository and number, or the account for an installation. While a worker holds a delivery
  about an item, no other worker takes one about the same item.
- **A failed delivery still holds nothing up.** It waits for its next attempt, and the ones behind
  it go ahead, as before.
- **A worker that lost a delivery can no longer finish it.** Where its lease ran out and another
  worker took over, its late answer changes nothing, and the log says so.
- **A delivery that was overtaken no longer puts back a repository's old name**, its visibility or
  its owner. Its number is compared with the newest delivery applied to any item of the repository.
- **A thread is no longer shut just after somebody reopened its item.** A line posted in a closed
  item's thread shuts it again afterwards, and now waits up to 2 seconds for whoever is changing the
  item, and looks again before it shuts.
- **A stop hands back the delivery it cuts off too.** That one used to stay leased for up to 15
  minutes, and now the item's later deliveries would have waited with it. A worker that could not
  hand its deliveries back, because the database was away, does so before it takes any more.
- **What gets slower with one worker.** Only this: when the process is killed outright, later
  deliveries about the items it was on wait until its lease ends, up to 15 minutes. They used to go
  ahead.
- **For whoever deploys it.** Migration `0043` adds one empty column and fills nothing. The deploy
  script does not roll back past a migration by itself. Two more database connections are allowed
  for in the pool.
- **Tests.** Three workers emptying one backlog; two choosing at the same moment; one frozen while
  it chooses; one that outlived its lease; and a comment that arrives while another worker is still
  opening its pull request's thread.

## A process that only works through the queue

- **One slow delivery held up every other one.** One worker handled them all, one after another. This
  is the second part of #215, after the queue learned to keep each item's deliveries in order.
- **Now extra processes can help.** `python -m shannon.worker` takes deliveries from the same queue.
  It has no slash commands, web pages, boards, transcripts or reminders, and opens no live
  connection to Discord. Nothing starts one for you yet.
- **One process can handle several at once too.** `SHANNON_WORKER_CONCURRENCY`, from 1 to 4. The
  default is 1, as before.
- **A worker takes one delivery at a time**, not 10. With 10, the first worker took a whole burst and
  the others found nothing.
- **A worker that Discord does not let in costs nothing.** It takes no delivery before it is signed
  in. When its token is reset it hands back what it has, counts no attempt and stops.
- **A GitHub rate limit is waited out.** When GitHub says to wait 40 minutes, the delivery waits 40
  minutes, up to an hour. It used to try again after seconds and use up its attempts. Comments and
  reviews are still sent after 30 minutes, with less detail.
- **A redraw no longer undoes a newer delivery.** One that came in while `/regenerate`, `/refresh` or
  `/set_channel` was reading from GitHub could be written over: a merged pull request then showed as
  open for good.
- **A reopened thread no longer stays locked.** The bot now asks Discord before it decides that a
  thread needs no change. Another process may have shut it a moment before.
- **A cancelled worker ends even when the database is away.** It used to run on until the shutdown
  gave up on it.
- **`/health` says which kind of process answers**, in `role`. A worker answers `null` for `poller`,
  `flusher` and `reminders`.
- **For whoever deploys it.** No migration. Look at `SHANNON_WORKER_BATCH_SIZE` in the server's
  `.env`: `.env.example` used to set 10. Change it to 1 or remove the line.
- **Tests.** A worker process from the queue to a stand-in for Discord's API: a burst, a wrong token,
  a token reset while it works, Discord down at the start, and the bot taken out of a server.

## Worker processes as part of the stack

- **A worker process had to be started by hand**, and stopped, removed and started again around every
  deploy. This is the last part of #215.
- **Now it is one line in `.env`.** `SHANNON_WORKERS=2` runs two beside the main process, and
  Docker starts them again when they stop. The default is 0, so nothing changes until you set it.
- **A deploy moves them with the main process.** It checks that each one is healthy, and says so if
  one is not. It does not roll back for it, because the main process works the queue as well.
- **Going back to a build from before workers removes them.** Docker Compose would have left them
  running on the build that was replaced. The deploy script of such a build would have too, so a
  deploy to one is now carried out by the newer script.
- **A wrong number is refused at the start of a deploy.** With a word there, Docker Compose refuses
  every command on the stack.
- **For whoever deploys it.** No migration. If you started a worker by hand as `shannon-worker`, stop
  and remove it, and set `SHANNON_WORKERS` instead.
- **Tests.** The real deploy script forwards, backwards and stopped halfway, with workers that come
  up, fail and will not stop; and the worker service held to the settings of the main one.

## Every log line says which delivery it is about

- **A delivery could not be followed through the log.** One that worked left no line in the worker at
  all, and two of the lines about a failure did not say which delivery had failed (#216).
- **Now one search finds all of it.** Every line written while a delivery is worked on carries its
  `X-GitHub-Delivery` id, the repository, the item, the event, the attempt and which worker. That
  goes for the web server's lines and for a crash too. The worker says when it starts one, when it
  is done with it and when it hands it back.
- **The production log is JSON**, one object a line. On a laptop it is still text, with the same
  fields in brackets at the end.
- **The log held things it should not have.** A write the database refused was printed with its
  values: what people said in a logged conversation, reminders and one-time link states. The same
  text was kept in `webhook_events.last_error`. A Discord timeout printed a token that answers a
  slash command. A link or a name somebody typed was repeated, and a setting that was refused was
  printed beside the start of the bot's token.
- **None of these is written any more.** Each is stopped where it started. On top of that, every line
  has credentials and database values taken out as it is written, the libraries' lines included.
- **`SHANNON_LOG_LEVEL=DEBUG` no longer prints every Discord message.** It is for Shannon's own lines
  now. discord.py, httpx and httpcore stay quieter.
- **For whoever deploys it.** No migration. Put `SHANNON_LOG_FORMAT=text` in `.env` to keep the old
  lines. All lines go to stderr now, the access log included, and `docker compose logs` shows both
  as before. Logs written before this still hold what they held.
- **Tests.** One id followed through the real route, queue and worker for each way a delivery can
  end; a large delivery, a probe and a crash on one real connection; every secret in the settings
  and every kind of token, in both formats, as text, argument and chained error; and a Discord
  message the database refuses in three ways.

## Numbers about GitHub, and alerts when it limits the bot

- **Nobody could see that GitHub was limiting the bot.** The only sign was a line in the log, and
  for some calls there was none (#218).
- **Each process now keeps numbers at `/metrics`:** how many requests went to GitHub, what for, how
  each ended and how long it took; what is left of the hourly budget; how often GitHub asked for a
  wait and until when; and how often a delivery, a board or a transcript was put off, and why.
- **The numbers name nobody.** No repository, login, id or address is in them. Caddy does not serve
  the page, so it cannot be read from outside a server.
- **Every limit leaves one line in the log**, with what was being asked for and the delivery it
  happened in. That is how to get from an alert to the cause.
- **Alert rules, and an optional Prometheus that checks them.** They fire when a budget is nearly
  spent, when one wait goes on for 5 minutes, when short waits keep coming for half an hour, and
  when the main process cannot be read. An alert is seen on the server. Nobody gets a message yet
  (#219).
- **The monitoring cannot keep the bot down.** A deploy starts the bot first and the monitoring
  afterwards, and only reports it if that fails.
- **The same for Discord comes next**, as the second part of #218.
- **For whoever deploys it.** No migration and nothing to set. To turn the alerts on, check `free
  -m`, then put `COMPOSE_PROFILES=monitoring` in `.env`. On a laptop, port 8000 serves the page to
  whoever can reach it.
- **Tests.** The real client against a stand-in for GitHub, through each way a request can end and
  both kinds of limit, read back from the real page; marked names and tokens that must not appear
  there; a recorder that always fails; the alert rules against hours of numbers; and the real deploy
  script with a monitoring image that cannot be pulled.

## `/register` takes the old link of a repository

- **The old link of a renamed or transferred repository was refused.** The reply said the App was not
  installed on it, when it was. GitHub answers an old link by naming the new address, and the bot
  read that as a no (#371).
- **The bot now follows it, on GitHub's own address only.** The repository is registered under its
  current name.
- **After a transfer, the new owner counts.** The installation is saved under that account, and the
  bot reads the repository with that account's access.
- **An unclear answer is no longer a no.** When GitHub names no installation and does not say there
  is none, the reply is that GitHub could not be reached, and the command can be run again.
- **The reply names the repository as the link does until somebody is shown to administer it.** So
  nobody else learns where a private repository went, also when GitHub fails partway.
- **For whoever deploys it.** No migration and nothing to set.
- **Tests.** A private repository renamed, transferred, and both, through the real client and the
  real tokens against a stand-in for GitHub that answers 404 to the wrong account; and a redirect
  with no address, to another host and without an end.

## Numbers about Discord, and an alert when it refuses the bot

- **Nobody could see that Discord was refusing or slowing the bot.** A permission taken away in one
  channel stopped its threads, and the only sign was a line in the log. When a limit is reached,
  discord.py waits by itself, and there was no line at all. This finishes #218.
- **Each process now also counts its work with Discord at `/metrics`:** the requests, what for, how
  each ended and how long it took; how long limits made it wait; what was done to threads and
  channels and what became of it; and the slash commands that failed, and why. The main process also
  says whether it is connected, and how often the connection was lost.
- **The numbers name nobody here either.** An address at Discord can hold a token that answers a
  slash command, so only the kind of request is kept from it.
- **Each time a missing permission stops something in a thread or a channel, the log has one line
  for it**, with the channel or the thread. A wait of 10 seconds or more that discord.py makes by
  itself leaves one too.
- **A new alert, `DiscordPermissionMissing`.** It fires when Discord refuses the bot three times or
  more in three hours. Like the others, it is seen on the server and sent to nobody yet (#219).
- **For whoever deploys it.** No migration and nothing to set. The bot needs no new permission. If
  the alerts are on, a deploy brings the new one. What to do about it is in
  [docs/recovery.md](docs/recovery.md#discord-refuses-the-bot).
- **Tests.** The real discord.py client against a stand-in for Discord that refuses, limits, stalls
  and goes away, read back from the real page; each thing done to a thread, allowed and refused; a
  marked token that must not appear on the page or in the log; a recorder that always fails; and the
  alert against hours of numbers, through a restart.
