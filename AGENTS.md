# AGENTS.md

Guidance for AI coding agents working in this repository.

## What this is

Aha is a small Discord bot (discord.py, src layout, managed with `uv`). Python is pinned to 3.14
(`requires-python = ">=3.14,<3.15"` — the upper bound is deliberate, see the comment in
`pyproject.toml`). Always run tools via `uv run` so versions match `uv.lock`.

## Commands

```bash
uv sync                                   # install runtime + dev deps
uv run aha                                # run the bot (needs DISCORD_BOT_TOKEN in .env)
uv run aha sync [--dry-run] [--guild ID]  # sync slash commands over REST, only if changed
uv run ruff check .                       # lint
uv run ruff format .                      # format (CI runs `--check`)
uv run mypy                               # strict type check of src/, tests/, scripts/
uv run pytest                             # full suite, enforces 95% coverage
uv run pytest tests/test_bot.py::test_name --no-cov   # single test (--no-cov skips the 95% gate)
uv run pre-commit run --all-files         # ruff + hygiene + gitleaks secret scan
uv run python -m scripts.gen_command_docs # regenerate docs/commands.md after adding or changing a command
uv run mutmut run && uv run mutmut export-cicd-stats && uv run python scripts/mutation_score.py
uv run python scripts/mutation_invalidate.py # before `mutmut run`, to reuse a previous campaign
```

Running a subset of tests without `--no-cov` will report a coverage failure even when every test
passes — that is the global `--cov-fail-under=95` in `addopts`, not a real failure.

## CI gates (all must pass)

`.github/workflows/ci.yml`: ruff lint, ruff format check, pre-commit (incl. gitleaks), mypy
strict, pytest with 95% branch coverage, then a **mutation-testing job** that fails if the
mutmut score drops below `THRESHOLD` in `scripts/mutation_score.py` (currently 0.98 against a
measured 100%, a ratchet meant to be raised as surviving mutants are killed) and when the campaign
enumerates fewer than `MIN_MUTANTS`, so a silently shrinking campaign cannot pass. Pull requests run
it **incrementally**: they restore the campaign the last push to `main` cached and re-test only the
mutants their change can affect (mutmut's per-function hashes and caller tracking, plus
`scripts/mutation_invalidate.py`, which resets mutants covered by changed test files and every unkilled
one, and deletes the cache when shared test code changes); a watched non-Python change (`uv.lock`,
`pyproject.toml`) only warns (`on_dependency_change = "warn"`), so a dependency-only change keeps
the cached verdicts and re-tests only what the hashes and invalidation script reset; the locales and migrations
are not watched, because the invalidation script re-copies a changed one and most features touch them. Every push to
`main` runs the full campaign from scratch and saves it, so a stale verdict cannot outlive one merge;
the gate always scores the whole campaign. Everything that can be is cached in the Actions cache
(free up to 10 GB per repository, so never move it to paid storage): uv and its Python, pre-commit's
hook environments, mypy and ruff, the mutation campaign and Docker layers (`scope=aha-image`). Only
`main` writes the shared caches, which every pull request reads; a pull request saves only its own
mutation campaign, for its next push. Separate
workflows run security checks and SonarQube (advisory only: the job is `continue-on-error` because the
cluster is short on memory, and Community Build gates `main`, not PRs). Every third-party action in `.github/workflows/` is pinned to a full commit SHA with a version
comment (`# v7.0.1`); Dependabot's `github-actions` ecosystem bumps both. A new `uses:` must be pinned the
same way, and a checkout that does not push sets `persist-credentials: false`.
`.github/workflows/image.yml` builds the production
image on every PR, smoke-tests it (`scripts/smoke_image.sh`: unprivileged user, imports, `--version`,
`aha sync --help`, a missing token fails with exit code 1) and scans it with Trivy, failing on
**fixable** HIGH/CRITICAL findings; an exception goes in `.trivyignore` with a justification and an
expiry. The SARIF report goes to code scanning and a CycloneDX SBOM is kept as a build artifact.
Anything that changes what the image needs (a new stdlib module the image strips, a new data file)
must keep the smoke test passing; extend `scripts/smoke_image.sh` when you add such a dependency.

Consequence: tests must be *assertive*, not just covering. A test that executes a line but would
still pass if that line were deleted or altered lets the mutant survive. When writing or fixing
tests, assert on observable effects (exact log messages, call arguments, call order) so that
removing or mutating the code under test fails the test.

## Architecture

The target runtime architecture is recorded in
[`docs/adr/0001-runtime-architecture.md`](docs/adr/0001-runtime-architecture.md): scale out by
shard groups (one StatefulSet pod per disjoint block of shards), Postgres as the shared system of
record, command sync as a deploy step. Follow it rather than re-deciding it in a PR. The invariant
every change must keep:

> **A handler must stay correct when the next interaction from the same user or guild lands on a
> different pod, or after a restart.** Nothing that must survive lives only in process memory;
> component `custom_id`s carry their own state.

- `__main__.main()` loads `.env` from the **current directory only** (not parent dirs; real env
  vars win), builds `Settings`, configures logging, then runs `AhaBot` via `_serve` (not
  `bot.run()`): it owns the event loop so SIGTERM cancels `bot.start()` and closes the bot (POSIX only; SIGINT
  is left to `asyncio.run` so a second Ctrl+C can break a hung shutdown;
  `bot.start()` installs no log handler, so `logging_setup` owns all handlers).
  Misconfiguration returns exit code 1.
- `config.Settings` is a frozen dataclass built by `Settings.from_env(env=None)`. Pass an explicit
  mapping in tests instead of mutating `os.environ`. Invalid values raise `ConfigError` at
  startup rather than silently falling back. The token comes from `DISCORD_BOT_TOKEN` or the file named by
  `DISCORD_BOT_TOKEN_FILE` (exactly one; never put it in an error message or log).
- `bot.AhaBot.setup_hook` loads every module in `COG_MODULES` and, only when `/sync` is meant to
  exist (`DEV_GUILD_ID` or `SYNC_ON_STARTUP`), `OPERATOR_COG` (`aha.cogs.ops`, the owner-only
  `/sync`). It syncs the command tree at startup only in those same modes
  (`bot.sync_on_startup`); production syncs through `aha sync` (a deploy Job run *after* the
  rollout, ADR 0001 §4). `sync_commands()` diffs each target against Discord's raw payloads
  (`aha.cmdsync`, raw because discord.py 2.7 parses `contexts`/`integration_types` lossily) and
  writes only on a difference. With `DEV_GUILD_ID` set it copies globals to that guild, syncs it,
  then clears and re-syncs the global set so no stale global commands remain. Sync overwrites
  remote commands; two overlapping revisions still race (fencing arrives with the database).
- A command that must exist in production belongs in `COG_MODULES`; the tree `aha sync` pushes
  must equal the tree the pods serve, so never register commands conditionally on anything but
  the settings both read (`sync_command_enabled`).
- Cogs live in `src/aha/cogs/`, each exposing `async def setup(bot)`. **Adding a cog requires
  appending its dotted path to `COG_MODULES` in `bot.py`** (a test asserts all entries are under
  `aha.cogs.`).
- Use `aha.commands.hybrid_command` / `aha.commands.hybrid_group`, not
  `discord.ext.commands.hybrid_command` / `hybrid_group`, for hybrid commands and groups. They
  are slash commands only: the bot subscribes to no message events (the `@Aha` mention surface
  was removed, #101), so the prefix half never fires. The wrappers exist purely so mypy strict
  accepts the decorators on cog methods without `# type: ignore`.
- A group declares its subcommands with `aha.commands.hybrid_subcommand(group, ...)` (the
  mypy-safe `HybridGroup.command()` shortcut); each subcommand is a hybrid command, so
  `prepare()` checks, cooldowns and error handling apply to it like anywhere else.
  `app_commands.default_permissions`, `app_commands.guild_only` (applied below the group
  decorator, like for commands) and the `extras` category sit on the group (#197): `/help` and
  `docs/commands.md` list subcommands as `/group sub` under the group's category, and
  `aha.cmdsync` prunes and sorts nested option lists, so reordering subcommands is never a
  sync difference.
- Hybrid commands run `prepare()` on the slash path too, so `commands.cooldown`,
  `commands.guild_only`, and `commands.has_permissions` apply to both surfaces.
  `app_commands.default_permissions` (Discord-side visibility) and `app_commands.checks.*`
  (interaction-time checks) must be applied *below* `@hybrid_command` so `HybridCommand` reads
  them off the callback. `commands.guild_only()` also sets the app command's `guild_only` flag.

## Conventions

- Every module starts with a docstring and `from __future__ import annotations` (a bare package
  marker — an `__init__.py` holding only a docstring — is exempt). Modules under `src/aha/` also
  declare `__all__`; test modules and `scripts/` are not a public API, so they need not.
  Module-level logger: `log = logging.getLogger(__name__)`; use %-style log args.
- Line length 100; ruff rule set is in `pyproject.toml`. No `# type: ignore` — fix types instead.
- Every command declares its `/help` category: `@hybrid_command(..., extras={"category": "Info"})`
  (`Info`, `Fun`, `Admin`; a test fails for a command without one). A group declares the category
  for its subcommands, which inherit it. `/help` groups by it, with headers only when more than
  one category exists.
- Cog replies go through `aha.replies.reply`, which defaults to
  `allowed_mentions=AllowedMentions.none()`; never call `ctx.reply` directly, or user text can
  ping roles or `@everyone`. A bot-wide per-user budget is enforced by
  `AhaTree.interaction_check` (slash) and `AhaBot._enforce_rate_limit` (text commands; unreachable without message intents), so a new
  command inherits rate limiting without its own decorator. The budget lives behind
  `aha.ratelimit.RateLimitBackend` (async `consume`; `bot.rate_limiter`) and is per process today
  (`LocalBackend`): a user whose interactions reach several processes can use up to `rate` times
  the number of processes per window. A shared (Redis) backend implements the same protocol and
  should fail open; it is deferred until a measured need (#102, ADR 0001). Interaction responses use
  `aha.replies.respond` / `edit_message`, which apply the same mention policy.
- Logging: `aha.logctx` carries the per-invocation fields (`shard_id`, `guild_id`, `channel_id`,
  `user_id`, `interaction_id`/`message_id`, `command`) in a `ContextVar`, bound by
  `AhaTree.interaction_check` (slash), `AhaBot._enforce_rate_limit` (text commands; unreachable without message intents) and a view's own
  `interaction_check` (button clicks never pass the tree, so call `logctx.bind_interaction`
  there); `TaskRegistry` runs spawned tasks in a clean context. The JSON
  formatter (`LOG_FORMAT=json`) adds them to every record, so do not repeat those ids in log
  messages. Structured extras go in `extra={...}`. Both formatters mask the bot token. Never log
  `settings.token` deliberately, and keep new log fields free of user-supplied free text.
- API docs: `docs/openapi.yaml` (OpenAPI 3.1) describes the health server and `docs/commands.md` is
  generated from the command tree (`scripts/gen_command_docs.py`). Both are checked by tests
  (`test_openapi.py`, `test_command_docs.py`): changing a route, a response, a metric, a command or an
  option text fails them until the doc is updated (regenerate the command reference; edit the spec
  by hand and list new metrics in its `/metrics` table).
- Health and metrics: `aha.health.HealthServer` (started by `setup_hook` as the critical,
  restartable `health-server` task unless `HEALTH_PORT=0`) serves `/livez`, `/readyz`, `/metrics`;
  readiness is `bot.shard_states()` plus `bot.tasks.healthy`. Metrics live in the per-bot
  registry `bot.metrics`; commands are counted only in `cogs/observability.py` (from
  `command_completion`, `command_error`, `app_command_error`; not `app_command_completion`,
  which discord.py also fires for hybrid commands and would double-count), so never increment
  `aha_commands_total` from a cog. Tests get an idle fake server from `tests/conftest.py`.
- Components (buttons, menus) follow `docs/components.md`: state in the `custom_id` via a
  registered `DynamicItem`, invoker re-checked on every click with `aha.components.require_invoker`,
  no per-process `View` state for anything that must survive a restart. `HelpButton` is the example.
- **Never fetch a user-supplied URL any way but `aha.net.fetch_preview`** (or build on its
  `SafeResolver`/`validate_url`/`FetchPolicy`): it refuses private, loopback, link-local, multicast
  and reserved addresses (judged on what the name *resolves* to, then connected to those same
  addresses), re-validates every redirect, allows only http(s) on ports 80/443 with no credentials,
  and bounds time, redirects and bytes. Untrusted text (user input, remote page titles) goes through
  `aha.textutil.plain`/`code` before it is shown. A production deployment should also restrict
  egress at the network layer (#109); this is the application layer, not a substitute.
- **Versioning** (SemVer, `docs/releasing.md`): while below 1.0, `0.MINOR.PATCH`. A new command, option,
  config variable, metric or migration is a **minor** bump; a bug fix with no new surface is a
  **patch**; breaking a command, config variable or deployed behaviour needs a minor bump with a
  `### Changed`/`### Removed` entry (after 1.0 it is a major). Docs, CI and test-only changes do not
  bump. Every user-visible change adds its line under `## [Unreleased]` in `CHANGELOG.md` in the same
  PR. The version itself is bumped in a separate release PR (never in a feature PR, so concurrent PRs
  do not conflict): change `pyproject.toml`, `aha.__version__` and the `aha` entry in `uv.lock`
  together, move the `Unreleased` entries under `## [X.Y.Z] - date`, merge, then tag `vX.Y.Z`.
  Cut a release when a user-visible change has been verified on staging and before it goes to
  production: **production runs the digest of a tagged release; staging runs `sha-*` builds**.
  Never move or reuse a tag; ship a new patch instead.
- Database: `DATABASE_URL`(`_FILE`) is optional; when set, `setup_hook` opens `bot.db` (a pooled,
  statement-timeout-bounded `aha.db.Database`) and refuses to start if the schema is behind. The
  schema changes only through `src/aha/migrations/NNNN_*.sql`, applied by `aha migrate` as a deploy
  Job and never at startup, forward-only and expand/contract (see `docs/migrations.md`). Every new
  table needs a user/guild purge path (#99).
- Sharding and the gateway: `AhaBot` is an `AutoShardedBot`. `SHARD_COUNT` plus `SHARD_IDS` or
  `SHARDS_PER_POD` + `POD_INDEX` give a pod its disjoint block (validated in `config._parse_shards`;
  `shard_ids` is always passed to discord.py as a **list**, and only with `shard_count`; see
  `docs/sharding.md`, a reshard is stop-the-world). Readiness, reconnect metrics and the watchdog are
  **per shard** (`bot._shard_down`, driven by `on_shard_disconnect/ready/resumed`), so never add a
  process-wide "connected" flag. Cog constructors take `aha.commands.BotLike` (`Bot | AutoShardedBot`),
  not `commands.Bot`, which mypy does not treat as a supertype. `setup_hook` reads the session budget
  (`aha.gatewaybudget`, floor `SESSION_START_FLOOR`) and, with a database and explicit shards,
  `before_identify_hook` takes a cross-pod advisory lock (`aha.identify`, fails open); a REST-only job
  builds the bot with `gateway=False` to skip both (`docs/runbooks/session-budget.md`).
- Per-server settings: `guild_settings` (cache `aha.guildsettings`, SQL `guildsettings_store`) is
  read through a 60 s per-pod cache that every write invalidates; `AhaBot.ensure_command_enabled`
  refuses disabled commands on both the slash and message surfaces and fails open. `config`,
  `configure` and `help` can never be disabled. A guild that removes the bot is purged after 30 days
  by a `guild_purge` scheduled job (`cogs/config.py`).
- `/summarize` (`cogs/summarize.py`, `aha.summarizer`) is the only feature that sends *message text* to
  a third party (`/watch` sends only a typed show title to TVmaze, disclosed in docs/privacy.md), so it is **off per server** (`guild_settings.summaries_enabled`) and **off without a
  key**. Keep every control (quota with refund, input cap, bounded output, 20 s timeout after
  `defer`, text as data, no mentions) when touching it; the API client is always faked in tests, never
  called over the network. `summarize_store.py` is pure SQL and excluded from mutation.
- Data rules (`docs/data-rules.md`, #223): every table has a purpose (the "Why" of its `docs/privacy.md`
  row), a retention policy and a deletion path, all in `aha.datainventory` and enforced by
  `tests/test_datainventory.py`. Time-limited rows are deleted by the daily `retention_sweep`
  (`aha.retention`, `aha.cogs.retention.sweepers`); per server, never across servers; no automatic
  action without an admin opt-in; no privileged intent without a decision record.
- Server data (`cogs/serverdata.py`, `aha.guilddata`, #228): `/serverdata export|delete` for the owner
  or an Administrator only (checked from the interaction, and again on the confirm button). A scope
  names features (`aha.guilddata.SCOPE_TABLES`); every table in `GUILD_TABLES` must be in the `all`
  scope (a test), and each store has `count_guild`, `export_guild` and `purge_guild`. Export a
  person's own data the same way: every table in `USER_TABLES` needs a store with `export_user`
  and an entry in `aha.dataexport.EXPORTERS` (`/mydata`, #225; a test compares the two lists).
- Deleting a person's data: `/forgetme` (`cogs/forget.py`, `aha.privacy`) purges every table with a
  user column. A new table must be added to `aha.privacy.USER_TABLES` / `GUILD_TABLES` and get a purge
  method, or `tests/test_datainventory.py` fails. Its confirm button is a persistent `DynamicItem`
  that expires (state in the `custom_id`).
- Strings: user-facing text goes through `aha.i18n.t(key, locale_of(ctx), ...)` with the English in
  `src/aha/locales/en-US.json` (new commands should; older commands still use literals and migrate
  as touched). discord.py marks command text translatable, and `_sync_target` compares the
  translated payload, so keep that when touching sync. See `docs/i18n.md`.
- Reminders (`cogs/remind.py`, `aha.durations`) are `scheduled_jobs` of kind `reminder`; delivery
  pings only the invoker and falls back to a DM (`aha.delivery.send_to_user`, shared with `/watch`).
- Voice (`voice.py`, `cogs/voice.py`, ADR 0002): audio runs in a Lavalink node, never in this process.
  Cogs use the `aha.voice.AudioBackend` protocol, never Wavelink directly (the adapter is the only
  place that imports it). A voice session lives on the pod that owns the guild's shard, so scheduled
  jobs must never touch it. Commands exist even without `LAVALINK_URL` (the command tree must match
  on every process) and say playback is off. The bot joins deafened; listeners are read from
  `channel.voice_states` because there is no member cache. The node connection is a supervised,
  non-critical task (`AUDIO_TASK`): the bot stays ready when Lavalink is down. Fakes for Discord
  objects must be real subclasses (`discord.VoiceChannel`, `wavelink.Player`) so `isinstance` holds.
- The voice queue (`aha.playback`, `aha.queuestore`, `cogs/playback.py`): tracks wait in PostgreSQL
  (`voice_queue`); a guild's lowest id is the track playing now and finishing it deletes its row.
  `PlaybackQueue` decides what plays next under a per-guild lock, ignores end events for any video it
  did not start, and drops a queued track that no longer loads rather than stalling. The controls
  (commands and buttons) share one rule set: anyone in the bot's channel may pause; only a track's
  requester or Manage Channels may skip, remove or stop. `queuestore.py` is pure SQL, excluded from
  mutation, covered by the real-PostgreSQL tests.
- Show reminders (`cogs/shows.py`, `aha.tvmaze`, `aha.showstore`): a `show_subscriptions` row owns one
  live `scheduled_jobs` row (kind `show`, `job_id`); the handler announces the episode and moves the
  chain on with `ShowStore.advance`, a compare-and-swap on `job_id` that stops a redelivered job from
  starting a second chain. TVmaze errors must never end a subscription (retry in an hour). Only the
  typed show title goes to TVmaze, which is why `/watch` needs no per-server opt-in; keep it that way
  (never send ids), and the client is always faked in tests. `showstore.py` is pure SQL, excluded from
  mutation, covered by the real-PostgreSQL tests.
- Event sign-ups (`cogs/events.py`, `aha.eventstore`, `aha.eventtime`): `/event` opens a create modal,
  posts a card with Going / Maybe / Can't go buttons (`RsvpButton`, `aha:rsvp:<answer>:<event id>`,
  all state in the database, the card is always redrawn from it); Going opens a second modal for
  guests and a note. Modals are the one in-memory exception (docs/components.md rule 5): the create
  modal carries only the lead time, the edit modal the event id with its version, the Going modal
  only the event id. Their `on_error` cannot be overridden type-correctly, so every submit goes
  through `_guard`. An event owns one live `scheduled_jobs` row (kind `event`, guild id only, so
  the per-user job purge leaves it alone and `/forgetme` deletes the events a person hosts through
  `EventStore.purge_user`). `eventstore.py` is pure SQL, excluded from mutation, covered by the
  real-PostgreSQL tests. `/editevent` edits an open event through a prefilled form checked
  against its version. The commands stay flat (`/event`, `/events`, `/myevents`, `/editevent`,
  `/cancelevent`); groups are supported since #197 (`aha.commands.hybrid_group`), but regrouping
  `/event` is a breaking change proposed in #198.
- Moderation (`aha.modperms`, `aha.moderation`, `aha.modcasestore`, `aha.modlog`, `cogs/moderation.py`,
  `cogs/modlog.py`, `cogs/modsetup.py`, #229): Discord is the system of record for a sanction and a
  case is Aha's note about it, so deleting a case never lifts a ban. `modperms.check_action` (pure)
  re-checks the **invoker's** hierarchy because Discord checks only the bot's; run it on every use
  and again on the confirm click. Kick, ban and softban wait in `mod_pending` under a nonce and are
  taken with one atomic DELETE. The order is DM, Discord call, case; a failed call opens no case and
  a failed case insert never undoes the sanction. A new ban or an unban supersedes earlier ban cases
  in `open_case`'s own transaction (`close_bans`), so a stale `mod_unban` job cannot lift it. The
  mod-log post is a job created in the case's transaction; native audit entries are captured by
  `modlog.capture` and deduped on `audit_entry_id`. `modcasestore.py` is pure SQL, excluded from
  mutation, covered by the real-PostgreSQL tests. Warnings expire (`warn_expiry_days`; the active count ignores a warning past its `expires_at` at
  once, the daily sweep only flips its status) and escalation is opt-in (`mod_escalation_rules`: no rows,
  no automatic action). `ModCaseStore.open_warning` records the warning, counts the member's active
  warnings and reads the rule they just reached in one transaction under an advisory lock, so a
  crossing fires once; `Sanctions.escalate` then acts as Aha itself but runs `check_action` with the
  **warner's** permissions and rank, and a refusal leaves a staff note instead of acting. Case data is staff-only (`modperms.is_moderator` on `interaction.permissions`, private replies), per
  server, never shared. The user menus open a modal that carries only the action and target id and
  then runs the same `Moderation.run_action` as the commands, through a `Speaker` (command or
  interaction), so the checks cannot drift; menu callbacks are nested functions because discord.py
  reads their annotations from the function's own module (a bound or mutation-wrapped method fails).
- Scheduled work: due jobs live in `scheduled_jobs` and any pod runs them (`aha.scheduler`,
  `aha.jobstore`, see `docs/scheduler.md`). Handlers are at-least-once: make them idempotent, never
  rely on in-memory timers for anything that must fire. `jobstore.py` is pure SQL, excluded from
  mutation testing (`do_not_mutate`) and covered by the real-PostgreSQL tests.
- Audit trail: `cogs/observability.py` writes one `aha.audit` INFO record per completed command
  (`extra={event, outcome, arguments, duration_ms}`; who/where come from the log context). Log
  argument **names** only, never values, and never use `args`, `msg`, `message` or the other
  reserved `LogRecord` names as `extra` keys (logging raises `KeyError`).
- Background tasks: never call `asyncio.create_task` in a cog or hook for long-running work. Use
  `bot.tasks.spawn(factory, name=..., restart=..., critical=...)` (`aha.tasks.TaskRegistry`): it
  keeps a strong reference, logs failures with the task name, restarts with capped back-off when
  asked, feeds the readiness probe through `bot.tasks.healthy`, and is cancelled by `bot.close()`.
  `spawn` takes a zero-argument *factory* (not a coroutine) so a restart can build a fresh one.
- Concurrency: every process is one asyncio event loop. `RateLimiter` and `sync_commands`
  state is process-local and safe because no critical section awaits; `sync_commands`
  serializes with an `asyncio.Lock` and restores the local tree in a `finally`. In-process
  `AutoShardedClient` shards share that state; separate processes are the shard-group model in
  `docs/sharding.md`.
- Test doubles must not hide bad calls: a fake that takes `**kwargs` accepts any argument, which is how
  an invalid `send(enforce_nonce=...)` reached production and stopped every reminder. Where a call
  goes into discord.py (or another library), bind the keywords to the real signature
  (`inspect.signature(...).bind`, see `tests/test_delivery.py`). And check a reviewer's claim about a
  library against its source before changing code to match it.
- Tests are plain pytest functions (`tests/test_config.py` tests `Settings`; the `/config` cog is in
  `tests/test_guild_config.py`); async code is driven with `asyncio.run(...)`. The one exception
  is `tests/test_postgres_integration.py`, which uses pytest-asyncio (strict mode, opt-in per module)
  and runs only when `AHA_TEST_DATABASE_URL` points at a real PostgreSQL. Discord collaborators are replaced with `monkeypatch.setattr` fakes that
  record calls; logs are checked with `caplog` against the `aha.*` logger.
- Locally, `mutmut run` reuses `mutants/` from the last run: `rm -rf mutants` for a clean campaign, or
  run `scripts/mutation_invalidate.py` first so edited tests are re-tested; check the log has no
  `failed to collect stats`. `jobstore.py` and `guildsettings_store.py` are pure SQL and
  excluded (`do_not_mutate`); the real-PostgreSQL tests cover them. A `pytest.raises(match=...)` is a
  regex *search*, so mutants that only add text survive it: assert the exact message instead.
- Mutmut copies the repo to `mutants/` and runs `tests/` there with `--no-cov`; `scripts/` is in
  `also_copy` because `tests/test_mutation_score.py` imports the gate module. Keep that in mind
  if tests start importing other top-level directories.
