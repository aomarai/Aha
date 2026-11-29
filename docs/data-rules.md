# Data rules

The rules every change that stores, reads or sends personal data must follow. They come from
Discord's [Developer Terms of Service](https://support-dev.discord.com/hc/en-us/articles/8562894815383)
and [Developer Policy](https://support-dev.discord.com/hc/en-us/articles/8563934450327) (the
versions effective **2024-07-08**), and from privacy law where it applies (GDPR access and erasure).
Tests enforce what a test can; the rest is on the author and the reviewer.

> **Source status.** The quotes below were checked on 2026-11-29 against the last copy of both
> documents that Discord kept in its public
> [`discord/discord-api-docs`](https://github.com/discord/discord-api-docs) repository (commit
> `4487d29`, 2026-02-09, `docs/policies-and-agreements/`): **word for word the same** as the 2024-07-08
> text quoted here, effective date July 8, 2024. Since February 2026 that repository only links to the
> help-centre pages, which refuse automated readers (HTTP 403), so a change published after that date
> could not be read. **Open item for a person with a browser:** read both pages once, and if the text
> or the effective date differs, update the table and the date above in the same PR.

## The rules

| # | Rule | Source | What it means here |
|---|------|--------|--------------------|
| 1 | Delete data when it is no longer necessary, or when the user asks. The only exception is retention required by law | Terms 5b | **No moderation-record exception.** `/forgetme` deletes cases about a person. Discord's own ban list and audit log are Discord's data and stay. Every table has a bounded retention |
| 2 | Give users an easy way to have their data modified and deleted, and access to it | Terms 5b, privacy law | `/forgetme` deletes, `/mydata` exports (#225), `/serverdata` does both for a server (#228) |
| 3 | Encrypt data at rest, and notify users and Discord of unauthorised access | Terms 5c | Encrypted database volume and backups (#226), an incident runbook (#227) |
| 4 | Use API data only for the stated functionality | Policy 15 | Every table states a **purpose**, and it must be the "Why" of a row in `docs/privacy.md` |
| 5 | No profiling of users, their identities or relationships; no sensitive information | Policy 16 | **Per server, never across servers.** No global reputation, no shared ban lists. A profile shows only what the user wrote. No pronouns, health, location or real names |
| 6 | Do not start processes on a user's or server's behalf without permission | Policy 2 | **No automatic action without an admin opt-in**, off by default, with a description of what it does |
| 7 | DMs only for messages related to the application's function | Policy 5 | DMs are a direct result of something the person did or asked for. Never promotional |
| 8 | No illegal gambling; nothing directed at under-13s | Policy 8, 9 | Game currency has no real-world value: never bought, cashed out or transferred. No age or birth year is collected |
| 9 | No manufactured engagement | Policy 13 | No message-activity XP, no "keep the server alive" posts |
| 10 | Privileged intents need approval beyond 10,000 users | Developer Portal | **No privileged intent without a decision record** (see #242). Use the documented exceptions: a context-menu target message, the bot's own DMs |

## What every new table must do

1. **Be in the inventory** (`src/aha/datainventory.py`) with:
   - the column holding the user id and/or the guild id (`test_datainventory.py` fails for a table
     that is not listed, and for one without a deletion path in `aha.privacy`);
   - a **purpose**, copied from the "Why" column of its row in `docs/privacy.md`;
   - a **retention** in words, and a **policy** in the closed vocabulary:
     `rolling:<N>d` (deleted `N` days after it was written or last used) or `until-<event>[+<N>d]`.
2. **Be deleted by something.** A `rolling:*` policy names its mechanism in `swept_by`: either the
   daily `retention_sweep` (a store with `sweep(limit)`, listed in
   `aha.cogs.retention.sweepers`; a test compares the two lists) or the scheduler's own clean-up.
   An `until-*` policy is ended by the feature's own chain, by `/forgetme`, or by the departed-server
   purge.
3. **Be exportable and purgeable**: user tables in `aha.privacy.USER_TABLES`, server tables in
   `GUILD_TABLES`.
4. **Be described** in `docs/privacy.md`: what is kept, for how long, and what `/forgetme` does.

## Design rules

- **Content lives in Discord, not in Aha.** Report evidence, mod-mail conversations and appeal text
  go into Discord messages and threads that the server owns. Aha stores ids and status only, so
  deleting a row never destroys a server's own records, and our database holds less.
- **Ids over text.** Store what is needed to find or act on something, not a copy of what people
  wrote, unless the feature is that text (a reminder, an event title).
- **Per server.** A statistic, a record or a score belongs to one server's members. Nothing joins
  rows of one user across servers.
- **Opt-in for anything automatic**, and say plainly what it will do.
- **Short retention.** If a feature works with 30 days, do not keep 365. A server may choose
  *shorter*; where it may choose longer the maximum is stated and justified.
- **Logs are not a database.** Log ids and option names, never free text (see `AGENTS.md`).

## The daily sweep

`retention_sweep` (`aha.retention`) is a scheduled job owned by no user or server, kept as a
singleton (`JobStore.enqueue_singleton`) so any pod may run it and exactly one row exists. Each run
asks every registered store to `sweep(limit)` in batches of 1,000 (at most 100 batches per table, so a
huge backlog finishes over several days instead of holding locks), counts the rows removed in
`aha_retention_deleted_total{table}`, and queues the next run for a day later *before* it starts
deleting, so one failing store cannot end the schedule. A store that fails is logged and the job
is retried; the other stores still run.

Adding a time-limited table: give its store `async def sweep(self, limit: int) -> int`, add it to
`aha.cogs.retention.sweepers`, and set `policy="rolling:<N>d"` and `swept_by="retention_sweep"` in
the inventory.
