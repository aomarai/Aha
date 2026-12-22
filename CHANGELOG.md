# Changelog

All notable changes to Aha. The format follows [Keep a Changelog](https://keepachangelog.com/),
and the project uses [Semantic Versioning](https://semver.org/). See [docs/releasing.md](docs/releasing.md)
for how a release is cut.

## [Unreleased]

### Added
- `/editevent` (#200): the host of an event, or anyone with Manage Events, edits an open event —
  title, start, description, reminder lead and timezone — through a form prefilled with the stored
  values. Two people editing at the same moment cannot overwrite each other (the loser is told the
  event changed meanwhile), and when the start or the lead moves the reminder chain is re-staged and
  the channel gets one notice mentioning those who answered Going or Maybe. Migration 0014.
- Role pings for events (#201): `/event` takes a `role:` picker and a `ping:` choice (`attendees`,
  `role` or `both`) — with a role and `role` or `both`, the card is posted with the role mention so
  its members are notified, and the reminder pings the role in its first message (and the people who
  answered with `both`). The card shows "Pings: @Role"; `/editevent`'s `role:` parameter changes or
  clears the role (clearing resets the mode to `attendees`). A role that is `@everyone`, managed, or
  not mentionable without the permission is refused with an explanation, and a non-mentionable role
  needs Mention Everyone for Aha to notify it. Migration 0015.

### Fixed
- Event reads are forward-compatible: the card summary on an older revision skips an answer a
  newer release added (a waitlist ships with #202) instead of crashing, and an event job whose
  stage a revision does not know is retried until a pod that knows it takes the job, instead of
  being completed (#199).

## [0.5.0] - 2026-11-29

Moderation (#229). Migrations 0010 to 0013 apply on upgrade (`aha migrate` runs first). The bot now
subscribes to the non-privileged `GUILD_MODERATION` gateway event group, which needs no change in the
Developer Portal. Nothing happens in a server until its admins use the new commands: escalation is
off, capture of moderation done in Discord needs a mod log, and a server that wants the moderation
commands should re-invite Aha with the moderation permissions (`/modsetup` shows what is missing).

### Added
- Warning expiry and opt-in escalation (#235), migration 0013. A warning counts as active for the
  days a server chooses (`/configure warn-expiry`, 7 to 365, default 90) and is then marked expired by
  the daily clean-up. **Escalation is off until an admin sets rules** with `/configure escalation` (a form,
  one rule per line: `3 → timeout 1h`, `5 → kick`, `7 → ban 7d`; at most five). When a warning brings a
  member to a threshold, Aha acts by itself, recorded as its own case, but only if the moderator who
  warned could have done it (permission and role rank): a moderator who may only warn cannot get
  someone banned by warning them. Concurrent warnings cross a threshold exactly once.
- Looking at and changing cases (#233): `/case`, `/casereason`, `/caserevoke` (a timeout or ban is also
  lifted, through the same path as `/untimeout` and `/unban`), `/cases` (paged, with the kind and
  revoked filters), `/note` (a private staff note, never sent to the person), the user menus **Warn…**,
  **Timeout 10 minutes** and **View cases**, `/userinfo` and `/serverinfo`. Case data is for
  moderators only and every reply is private; the commands are flat (`/casereason`, not
  `/case reason`) until command groups exist (#197).
- A mod log (#234): `/configure mod-log <channel>` posts every moderation case as an embed to a staff
  channel (a job, so an action never waits for it, and nothing in it pings), and, once a mod log is set,
  bans, unbans, kicks and timeouts done in Discord's own interface become cases too (`GUILD_MODERATION`
  intent, not privileged; `/configure mod-capture off` opts out). `/modsetup` reports whether Aha can
  post there, whether everyone can read the channel, and whether it can see the audit log. Migration 0012.
- `/warn`, `/timeout`, `/untimeout`, `/kick`, `/ban` (permanent or for a length, with message
  deletion), `/softban` and `/unban` (with a search over the server's bans) (#232). Aha checks the
  invoker's role against the target's on every use and again when the confirm button of a kick, ban
  or softban is pressed; each action is recorded as a numbered case and carries the moderator in
  Discord's audit log. The person is messaged first (a server can turn that off with
  `/configure mod-dm off`), a reason is required for kick, ban and softban unless
  `/configure mod-reasons off`, and a temporary ban is lifted by a scheduled job exactly once.
  Migration 0011.
- `/configure mod-retention`: how long a server keeps moderation cases, 30 to 730 days (#231).
- Moderation cases (migration 0010): numbered per server, deleted by the daily clean-up after the
  server's retention, included in `/mydata` and `/serverdata`. `/forgetme` deletes cases about you,
  removes your id from cases you handled and warns you first about any temporary ban it would stop
  from ending (#231).
- `/modsetup` (Manage Server): which permissions Aha holds for moderation, which roles sit above
  Aha's own, and a link that re-authorises Aha with exactly the missing permissions (#230).
- `aha.modperms`: the permission and hierarchy rules every moderation command will share. Aha checks
  the invoker's role against the target's itself, because Discord checks only the bot's (#230).
- A moderation invite link in the README (permissions computed from the same table).

## [0.4.0] - 2026-11-29

Data protection (#223). Migrations 0008 and 0009 apply on upgrade (`aha migrate` runs first); no new
setting. The database and backups should be on encrypted storage before this is deployed anywhere
that holds personal data (docs/runbooks/postgres.md).

### Added
- A daily retention sweep (new `retention_sweep` job, migration 0008) deletes rows that outlived
  their retention, in bounded batches, and counts them in `aha_retention_deleted_total{table}`.
- `docs/data-rules.md`: the data rules every change follows (Discord's Developer Terms and Policy).
  The data inventory now records each table's purpose and a retention policy, and tests enforce them.
- `/mydata`: a private JSON copy of everything Aha stores about you, grouped by table and then by
  server (works in direct messages too; once an hour; very large exports are split into several
  files). It never includes other people's answers to an event you host. Migration 0009 adds one
  small table, `data_exports`, that remembers when you last exported so the limit holds on every
  pod; it is deleted a day later and by `/forgetme`.
- `/serverdata export` and `/serverdata delete` (the server's owner or an Administrator): a private
  JSON copy of everything Aha stores for the server, and an immediate, two-step deletion of all of
  it or of one feature's data (settings, events, music, show reminders, reminders set there). The
  deletion runs as a `guild_data_delete` job, so it survives a restart. No new table.
- `/about` links to the issue chooser ("Report a problem"), which gains an abuse report template.
  New runbook `docs/runbooks/security-incident.md` (detection, containment, scoping, notifying
  Discord, users and authorities, post-mortem).

### Fixed
- `/summarize` usage counters are now deleted after 7 days even for people who never use it again
  (before, only a returning user's old counters were dropped).

## [0.3.0] - 2026-11-28

Event sign-ups. Migration 0007 applies on upgrade (`aha migrate` runs first); no new setting.

### Added
- Event sign-ups: `/event` (Manage Events) opens a form for the title, date and time (`2026-12-05
  19:30` in the timezone you give, or `3d`), timezone and description, then posts an event card with
  Going, Maybe and Can't go buttons. Going asks for guests (0 to 9) and a note. Every answer redraws
  the card from the database, so the buttons keep working across restarts and pods. `/events` lists
  the server's upcoming events, `/myevents` your answers, and `/cancelevent` (the host, or anyone
  with Manage Events) cancels one. Limits: 25 open events per server and 10 per host, a start within
  a year.
- A reminder is posted in the channel before the start (an hour, or `/event lead:`), pinging only the
  people who answered Going or Maybe. At the start the card loses its buttons, and a week later the
  event and its answers are deleted (a cancelled event too).
- `/forgetme` deletes your answers and the events you host, and the departed-server purge deletes a
  server's events (new tables `events` and `event_rsvps`, migration 0007; declared in the data
  inventory and `docs/privacy.md`).
- The commands are in English and German.

### Fixed
- The incremental mutation run in CI kept stale cached copies of changed non-Python files (the
  message catalogue), and so tested against old text.

## [0.2.1] - 2026-11-28

A voice fix. No migration and no new setting.

### Fixed
- A paused voice session now counts as idle: the bot leaves after `VOICE_IDLE_MINUTES` paused, even
  with people in the channel, instead of holding the channel and its Lavalink player indefinitely.
  A pause and resume restarts the idle time, and a pause, resume or `/play` sent while the bot is
  leaving is refused instead of appearing to work.

## [0.2.0] - 2026-11-23

Show reminders, YouTube voice playback, API documentation and the Postgres-backed scheduler.
Migrations 0005 and 0006 apply on upgrade (`aha migrate` runs first). `LAVALINK_URL` is optional: without
it the voice commands say playback is off.

### Added
- The voice queue and controls (#171): `/play` queues when something is playing; `/queue`,
  `/nowplaying`, `/skip`, `/pause`, `/resume`, `/stop` and `/remove`, plus Pause/Skip/Stop buttons on
  the now-playing message. The queue is stored in PostgreSQL (`voice_queue`, migration 0006), so it
  survives a restart; `VOICE_MAX_QUEUE` caps it. Only the requester of a track (or someone with Manage
  Channels) may skip, remove or stop it. `/forgetme` and the departed-server purge delete queued
  tracks.
- `/play <YouTube link>` (#170): plays one video through the Lavalink node. Only YouTube video links
  are accepted (an allowlist; the node is asked for a canonical link built from the video id), and
  playlists, live streams and tracks over `VOICE_MAX_TRACK_MINUTES` are refused. A track the node
  cannot play is reported once in the channel. `aha_voice_tracks_total{outcome}` counts requests.
- Voice foundation (#169, ADR 0002): `/join` and `/leave`, an `AudioBackend` interface with a Lavalink
  (Wavelink) adapter, the `voice_states` intent, `LAVALINK_URL` / `LAVALINK_PASSWORD` /
  `VOICE_MAX_PLAYERS` / `VOICE_IDLE_MINUTES`, an idle janitor, and the `aha_voice_players` and
  `aha_lavalink_up` gauges. Off unless `LAVALINK_URL` is set.
- API documentation: an OpenAPI 3.1 spec for the health, readiness and metrics endpoints
  (`docs/openapi.yaml`) and a generated command reference (`docs/commands.md`), each kept in sync by
  a test.
- `/watch`, `/watching` and `/unwatch`: follow a show and get a reminder (by DM, or a ping in the
  channel) when each new episode comes out, optionally with a lead time. Schedules come from TVmaze;
  a postponed episode is rescheduled, and the subscription ends when the show does. `/forgetme` and
  the departed-server purge delete subscriptions (new table `show_subscriptions`, migration 0005).
- Token rotation runbook now documents the Sealed Secrets procedure, rehearsed on staging (#106).
- `aha sync [--guild ID] [--dry-run]`: syncs slash commands over REST, only when they differ.
  Production no longer syncs at startup; `SYNC_ON_STARTUP` opts a single process in.
- Health, readiness and Prometheus metrics server (`/livez`, `/readyz`, `/metrics`) with
  `HEALTH_BIND` / `HEALTH_PORT`.
- `LOG_FORMAT=json` structured logs with shard, guild, user, interaction and command context;
  the bot token is masked in both formats.
- Supervised background tasks (`TaskRegistry`) with failure logging, restart back-off and health.
- Image build, smoke test and Trivy scan on every pull request; versioned images published to GHCR.
- `/privacy`, draft privacy policy and terms, and a data inventory rule: a test fails when a
  migration creates a table that is not declared with its owner columns and retention.
- `/remind`, `/reminders`, `/unremind`: reminders stored in PostgreSQL and delivered by whichever
  pod runs the scheduler (needs `DATABASE_URL`). Delivery pings only the invoker, falls back to a
  DM, and drops the reminder if neither works. Limits: 25 per user, 1 year ahead, 1,000 characters.
- The bot and `aha migrate` wait up to 60 s for the database when it is not reachable yet (a new pod's
  first packets can be dropped while the cluster programs its network policy; PostgreSQL may still be
  starting), instead of failing the pod or the deploy.
- The `@Aha command` mention surface is removed: the bot subscribes to **no message events**
  (`guilds` is the only gateway intent). `aha sync --check` is a dry
  run that exits 3 on drift (a post-deploy smoke test); gitleaks rules for Discord bot tokens and
  Anthropic keys; `docs/environments.md` describes staging versus production.
- Staging environment in the cluster (docs/environments.md): generated from production, own database
  and Discord application, smoke-checked before promotion.
- Commands and menus declare **server-only** installs, so they stay server-only even if user installs
  are enabled in the Developer Portal.
- `aha_rest_rate_limited_total{kind=global|route}` (counted from discord.py's 429 log lines) with
  alerts `AhaGlobalRateLimit` and `AhaRouteRateLimited`; the trigger and candidate for a shared REST
  proxy are in ADR 0001 section 6.
- `/summarize` and a "Summarize" message menu (Claude API): off in every server until an admin runs
  `/configure summaries on`, unavailable without `ANTHROPIC_API_KEY`, a per-user daily quota that is
  refunded when the model call fails, bounded input and output, the text sent as data, answers shown
  privately as plain text, token metrics, and only counters stored (deleted by `/forgetme`).
- Translations (`aha.i18n`, `docs/i18n.md`): a JSON message catalogue with safe fallbacks, localized
  command names and descriptions sent by `aha sync`, and German as the first language; `/ping` and
  `/coin`, every error reply, reminders, server settings and `/forgetme` use the user's Discord
  language.
- `/forgetme`: deletes the invoker's reminders and scheduled jobs and anonymises their id in server
  settings, behind an expiring, invoker-only confirm button. A test fails when a table with personal
  data has no purge path.
- Gateway session-start budget: logged and exported at startup, a guard that waits for Discord's
  reset instead of identifying when it is nearly spent (`SESSION_START_FLOOR`), and a PostgreSQL
  advisory lock that serialises IDENTIFY across pods. Runbook: `docs/runbooks/session-budget.md`.
- Explicit shard assignment: `SHARD_COUNT`, `SHARD_IDS` or `SHARDS_PER_POD` + `POD_INDEX`, validated
  at startup; the bot is now an `AutoShardedBot` with per-shard readiness, reconnect metrics and
  disconnect watchdog. See `docs/sharding.md` (including the stop-the-world reshard procedure).
- Per-server settings: `/config` shows them and `/configure` changes them (Manage Server only): a log
  channel and per-command disabling (`config`, `configure` and `help` can never be disabled). Stored
  in `guild_settings` with a 60 s per-pod cache; a server that removes the bot has its data deleted
  after 30 days unless it is re-invited. Needs `DATABASE_URL`.
- Durable job scheduler on PostgreSQL (`scheduled_jobs`): any pod claims due jobs with
  `FOR UPDATE SKIP LOCKED`, at-least-once delivery, retry with back-off, dead-lettering,
  `aha_scheduler_lag_seconds` and an alert.
- PostgreSQL support: an optional pooled connection (`DATABASE_URL`), `aha migrate` plain-SQL
  migrations (advisory lock, one transaction each, bounded `lock_timeout`), and a startup check
  that refuses to run on a schema that is behind. No tables yet.
- `/url`: a link preview that cannot be pointed at internal addresses (SSRF-safe fetcher in
  `aha.net`: public addresses only, redirects re-validated, bounded time and size).
- `/poll` (native Discord polls: Discord stores the votes) and a "Count reactions" message
  context menu.
- `/time` (with timezone autocomplete), `/8ball` and `/countdown`; the `tzdata` package so zones
  resolve in the distroless image.
- `CONTRIBUTING.md`, `SECURITY.md`, a Code of Conduct, issue and pull request templates and
  `CODEOWNERS`.
- `aha --version`; build identity (`AHA_VERSION`, `AHA_COMMIT`) baked into the image.
- Architecture decision record for horizontal scaling (`docs/adr/0001-runtime-architecture.md`).

### Changed
- `/sync` moved to an operator cog that is loaded only with `DEV_GUILD_ID` or `SYNC_ON_STARTUP`
  and requires the bot owner as well as Manage Server.

## [0.1.0]

Initial development version (it predates tagged releases): slash commands (`/ping`, `/help`,
`/roll`, `/coin`, `/sync`), global error handling, embeds, rate limiting, mention-safe replies, a
gateway watchdog, a distroless production image, and strict quality gates (mypy, 95% coverage,
mutation testing).
