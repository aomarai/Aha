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

## Encryption at rest (Developer Terms 5c, #226)

Discord's Developer Terms require encryption of the data at rest. In the homelab deployment that is
two layers, each protecting against a different loss:

| Layer | What it protects | How |
|-------|------------------|-----|
| **Encrypted volumes** | the live database, the dump volume, and every Longhorn backup of them (the off-cluster copy on the NFS server) | the `longhorn-encrypted` StorageClass: LUKS2 (`aes-xts-plain64`, 256-bit key, argon2i) on the node, with the passphrase in the Secret `longhorn-crypto` |
| **Encrypted dumps** | the nightly `pg_dump` files themselves | the dump is piped through [`age`](https://age-encryption.org) to the owner's **public** key, so a plain dump never exists on any volume; the private key is not in the cluster |

Status (update this table when it changes):

| Environment | Data volume | Dump volume | Dumps | Restore drill from an encrypted backup |
|-------------|-------------|-------------|-------|---------------------------------------|
| Staging | encrypted | encrypted | `age` | 2026-11-29: decrypted off-cluster, restored into a scratch database, row counts equal to the live database |
| Production | encrypted | encrypted | `age` | 2026-11-29: same drill, row counts equal to the live database; the Longhorn copy on the NFS server is the encrypted volume's, and the old plain-text ones were deleted |

### Keys and who holds them

Two secrets exist, **held by the owner outside the cluster** (a password manager, with a second copy
somewhere else):

1. **The Longhorn volume passphrase.** Also sealed into the homelab repository
   (`apps/longhorn/sealed-crypto.yaml`) so the cluster can mount the volumes. If the passphrase and the
   cluster are both lost, **every encrypted volume and every Longhorn backup of one is unrecoverable.**
   That is the point of encryption, so keep the owner's copy safe.
2. **The `age` private key** that decrypts dumps. It is **never** put in the cluster, so a compromise
   of the cluster does not expose the backups. If it is lost, the dumps are unreadable; the live database
   is unaffected, but there is no backup until a new key is in place (see rotation).

The matching public key (`age1...`) is not secret and sits in the backup CronJob
(`AGE_RECIPIENT`). The keys were generated on 2026-11-29 and handed to the owner to store.

### Rotation

- **The `age` key.** Generate a new pair (`age-keygen`), put the new public key in `AGE_RECIPIENT` in
  `apps/aha-db/backup.yaml` and `apps/aha-staging-db/backup.yaml`, and sync. New dumps use the new key.
  Keep the **old private key until the old dumps have expired** (14 days), then discard it. If the old
  key leaked, treat dumps made under it as exposed (see
  [security-incident.md](security-incident.md)).
- **The volume passphrase** cannot be replaced under existing volumes: replacing the Secret would make
  them unreadable. To change it, create a new StorageClass and Secret and move the data with the
  procedure below. `apps/longhorn/seal-crypto.sh` only re-seals the *same* passphrase, for a rebuilt
  cluster.

### Restore from an encrypted backup (the drill)

The drill cannot run inside the cluster any more, because the cluster does not hold the key. Run it from
a machine that has the private key and `age`:

```bash
# 1. Read the newest dump out of the volume with a throwaway read-only pod (kubectl or the cluster MCP).
#    Mount aha-db-backups read-only in a pod labelled app=aha-db-backup, then:
kubectl -n aha-staging exec aha-backup-read -- sh -c 'base64 -w0 $(ls -1t /backups/*.dump.age | head -1)' \
  | base64 -d > aha.dump.age
# 2. Decrypt (a wrong key fails with "no identity matched any of the recipients").
age -d -i ~/path/to/aha-backup-age.key aha.dump.age > aha.dump
# 3. Restore into a scratch PostgreSQL and compare with the live row counts.
docker run -d --rm --name drill -e POSTGRES_PASSWORD=pw -e POSTGRES_DB=aha postgres:17-alpine
docker exec drill psql -U postgres -d aha -c 'create role aha_migrate; create role aha_app'
docker cp aha.dump drill:/tmp/aha.dump && docker exec drill pg_restore -U postgres -d aha /tmp/aha.dump
docker exec drill psql -U postgres -d aha -c 'select version from schema_migrations order by 1'
```

Delete the throwaway pod and the local files afterwards. Record the date in the status table above.
To recover for real, restore into the `aha` database as shown in the homelab `apps/aha/README.md`
(stop the bot first), with `pg_restore` run as `postgres` so that tables keep their owners and grants.

### Moving a database onto encrypted storage (the procedure used on staging and production)

The `volumeClaimTemplates` of a StatefulSet and an existing PVC's class are immutable, so a database
moves by dump, recreate, restore. Do staging first; for production pick a quiet moment (the bot is
unavailable for about five minutes).

1. Record the row counts (`psql -Atc 'select count(*) from ...'` for each table) and take a fresh plain
   dump to the old dump volume.
2. Merge the manifest change (`storageClassName: longhorn-encrypted` for the data and dump volumes, and
   the age-based backup job). Argo CD applies everything except the two immutable resources and reports
   the sync as failed; that is expected.
3. Delete the StatefulSet `aha-postgres` and then the PVC `data-aha-postgres-0` (the old volume and its
   data go with it, which is why step 1 comes first). Argo CD recreates the StatefulSet within a second,
   and its new pod can re-attach the old claim while that is still terminating (this happened on
   production): if `kubectl get pvc` shows `Terminating` and the database pod is old, take a second dump
   and delete that pod. The claim then finishes deleting and the StatefulSet creates an encrypted one
   with a fresh database and the roles from `init.yaml`.
4. Restore the dump from a pod that mounts the old dump volume read-only, as `postgres`, into the empty
   `aha` database: `pg_restore -h aha-postgres -U postgres -d aha /backups/<dump>`.
5. Compare the row counts, check the bot's grants (`has_table_privilege('aha_app', ...)`), and restart
   the bot pod.
6. Delete the old dump volume (the plain dumps go with it) and let Argo CD recreate it encrypted. Delete
   any completed pod that still references it first: a finished pod keeps `kubernetes.io/pvc-protection`
   in place. Argo CD does not retry a failed sync of the same revision by itself, so trigger a sync.
7. Run the backup job once and do the restore drill above.
8. Production only: label the new Longhorn *volume* `recurring-job.longhorn.io/aha-db-backups-daily:
   enabled` (the label on the claim is not copied to it), run the recurring job once, then delete the
   **old backup volume** (`backupvolumes.longhorn.io` in `longhorn-system`) so no plain-text dump
   remains on the NFS target.

### Running Aha yourself

The software does not encrypt the database: **you** are responsible for encryption at rest for your own
copy (see [privacy.md](../privacy.md)). Options:

- **Docker or Compose:** keep the PostgreSQL volume on an encrypted filesystem (LUKS/dm-crypt on Linux,
  FileVault on macOS, BitLocker on Windows, or an encrypted cloud disk), and encrypt dumps before they
  leave the machine (`pg_dump -Fc | age -r <public key> > aha.dump.age`).
- **Kubernetes:** an encrypted StorageClass (Longhorn as above, or your provider's CSI driver with a
  managed key), and encrypted dumps and backups as above.
- Keep the keys outside the machine that holds the data, and test a restore from an encrypted backup.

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
