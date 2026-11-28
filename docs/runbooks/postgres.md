# Runbook: PostgreSQL connections and settings

This page covers how the bot uses the database so that sizing is not guesswork.

## Provisioning

Each environment (staging and production) runs its own PostgreSQL 17 as a one-replica StatefulSet
with its own volume, in the homelab repository (`apps/aha-db`, `apps/aha-staging-db`). It is plain
PostgreSQL, not CloudNativePG and not a shared instance: a single small database does not need an
operator, and separate instances keep staging from touching production data.

## Backups

A nightly `pg_dump` (03:17 UTC, 14 days kept) writes to its own volume, and Longhorn copies that
volume to an NFS server outside the cluster at 03:47 UTC (production only, 14 kept). If the cluster
is lost the newest off-cluster copy is at most about 24.5 hours old, so expect to lose up to that much
data (RPO, longer if a nightly job failed), and minutes to restore a database this size (RTO).

Restore drills: 2026-11-14, and 2026-11-28 on the current schema in both staging and production. Each
restores the newest dump into a scratch database on the same server, checks that `schema_migrations`
and the tables are there, and drops it; it does not run the bot's smoke test against the restored
data. The same day a restore from the off-cluster copy (a scratch volume made from the NFS backup)
was read back. The manifests, the drill pod and the recovery steps are in the homelab repository,
`apps/aha/README.md` (section "Backups and the restore drill"). Run the drill again after a major
schema or storage change and record the date there.

The bot connects as `aha_app` (data changes only). In the deployment, `aha migrate` runs as a Job that
is given the `aha_migrate` URL, the only role that can change the schema; with the bot's own
`DATABASE_URL` it would run as `aha_app` and fail on DDL.

## Configuration

| Variable | Default | Meaning |
|----------|---------|---------|
| `DATABASE_URL` / `DATABASE_URL_FILE` | unset | `postgres://` or `postgresql://` URL. **Contains the password**, so mount it from a Secret as a file in a cluster. Unset means no database: stateful features are unavailable and the bot runs as before. |
| `DB_POOL_MAX` | `5` | Connections per process (1 to 50). A small pool is enough: queries are short. |
| `DB_STATEMENT_TIMEOUT` | `2.0` | Seconds before the server cancels a query (up to 60). Kept below Discord's 3 s acknowledgement window so one slow query cannot hold a pool connection past it. |

## Sizing

`max_connections` on the server must exceed `pods x DB_POOL_MAX` plus the migration Job (1),
maintenance and monitoring connections. Example: 4 pods x 5 + 1 + headroom 10 = 31, comfortably
under the default 100. If pods multiply, lower `DB_POOL_MAX` or put PgBouncer in front (in
transaction mode it breaks session-level advisory locks, so run `aha migrate` against the server
directly, not through the pooler).

Connections identify themselves in `pg_stat_activity.application_name` as `aha` (pool) and
`aha-job` (migrations), so a DBA can see who holds what.

## When the bot will not start

- `The database schema is behind (pending: ...). Run 'aha migrate'.` The Job did not run, or ran
  against another database. Run `aha migrate --status`, then `aha migrate`.
- `DATABASE_URL must start with postgres:// ...` The value is malformed (the URL itself is never
  echoed, because it holds the password).
- Connection errors at startup are fatal on purpose: a bot that silently runs without its
  database would drop reminders and settings.
