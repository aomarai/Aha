# Runbook: a security incident (unauthorised access to data)

Use this when someone who should not have it may have had access to the bot token, the database, a
backup, a log, or any data Aha holds about people. When in doubt, treat it as an incident and
decide afterwards that it was not one.

Two rules decide the deadlines:

- **Discord Developer Terms 5c:** report unauthorised access to users "to the extent required by
  applicable laws", and promptly notify Discord.
- **GDPR (where it applies, i.e. when the data of people in the EU is involved):** notify the
  supervisory authority within **72 hours** of becoming aware of a breach that risks people's
  rights, and the people themselves without undue delay when the risk is high.

Write down the time you became aware of it first. Everything below is dated from that moment.

## 1. Detect

| Source | What it tells you | Where |
|--------|-------------------|-------|
| **gitleaks** | A secret was committed | pre-commit and the CI `pre-commit` job |
| **GitHub secret scanning** and **Discord** | A bot token was posted publicly. Discord resets tokens it finds on public GitHub and messages the application owner | email from GitHub; a DM from Discord |
| **Trivy** | A fixable HIGH or CRITICAL vulnerability in the image | CI, code scanning |
| `aha_rest_rate_limited_total` | A spike in 429s: someone is using the token elsewhere, or a bug | Prometheus / `/metrics` |
| Login failures in the logs (`LoginFailure`, `Improper token`) | The token was reset by someone | pod logs |
| Unexpected rows or deletions | Database access | see "Scope" |
| A report from a user or server | Any of the above, seen from outside | see "Reports" below |

## 2. Contain (do these first, in this order)

1. **Rotate the Discord bot token.** Follow [token-rotation.md](token-rotation.md). This also ends
   any session an attacker holds with the old token.
2. **Rotate the database passwords** (`aha-postgres` SealedSecret: `superuser-password`,
   `app-password`, `migrate-password`). Change the roles in PostgreSQL **first** (`ALTER ROLE
   aha_app PASSWORD '...'`, and likewise `aha_migrate` and `postgres`), **then** reseal and let
   Argo CD apply the new secret; sealing first leaves the bot unable to log in. See
   `apps/aha/README.md` in the homelab repository.
3. **If the web dashboard exists** (#215): rotate the OAuth client secret in the Developer Portal and
   revoke every dashboard session (`DELETE FROM web_sessions;`).
4. **If a backup or a volume is involved:** until encryption at rest is in place (#226) the dump
   volume and its off-cluster copy on the NFS server are **not encrypted**, so treat every dump
   and backup that the person could read as exposed. Once #226 is done, the encryption keys held
   by the owner (see [postgres.md](postgres.md)) are what must be rotated instead, and backups
   made under a leaked key count as exposed.
5. **Stop the bleeding if you cannot yet tell what happened.** Rotating the token (step 1) already
   makes the old bot session useless. To keep the bot off as well, set `replicas: 0` in
   `apps/aha/statefulset.yaml` in the homelab repository and merge it; Argo CD applies it within
   minutes. `kubectl scale` or disabling auto-sync on the `aha` application **does not hold**: both
   `aha` and its parent `root` application have `selfHeal` on, so the change is reverted within
   minutes. A bot that is off exposes nothing new.
6. **Preserve evidence:** do not delete logs, pods or volumes yet. Save `kubectl logs` for the
   window, and a copy of the relevant Argo CD and Git history.

## 3. Scope: what, whose, when

Answer these in writing:

- **Which data?** Look up the tables in `src/aha/datainventory.py`. Most hold reminders, settings
  and event answers; moderation cases, reports and profiles come with the admin epics (#223).
- **Whose?** Users (`user_id` columns) and servers (`guild_id`). Count them per server.
- **Which time window?** From the earliest evidence to the moment of containment.
- **Was it read, changed or deleted?** Compare with the latest backup; the Postgres logs and
  `pg_stat_statements` (if enabled) help.
- **Was the data encrypted?** Only once encryption at rest is in place (#226): if only an
  encrypted volume or backup was taken and the key was not, the data was not exposed. Say so, and
  why. Until then, assume it was readable.

Useful queries (read-only, as the `postgres` role; start `psql` with `-v from="'2030-01-01 00:00+00'"
-v to="'2030-01-02 00:00+00'"` so that `:from` and `:to` below are the window):

```sql
-- Rows written inside the window, per table, to see where an attacker was active.
SELECT 'scheduled_jobs' AS t, count(*) FROM scheduled_jobs WHERE created_at BETWEEN :from AND :to
UNION ALL SELECT 'events', count(*) FROM events WHERE created_at BETWEEN :from AND :to
UNION ALL SELECT 'show_subscriptions', count(*) FROM show_subscriptions WHERE created_at BETWEEN :from AND :to;

-- Which servers' data is in scope (settings changed in the window).
SELECT guild_id FROM guild_settings WHERE updated_at BETWEEN :from AND :to;
```

## 4. Notify

Decide with the facts from section 3. Keep a copy of everything sent.

### Discord (always, if the bot token, the API data or user data was exposed)

Submit a request to Discord Developer Support (<https://support-dev.discord.com/>, "Submit a
request"), as the application's owner. Template:

> Subject: Security incident affecting application <name> (<application id>)
>
> On <date, time, timezone> we became aware that <what happened, in one or two sentences>. The bot
> token was <rotated at … / not affected>. The data involved is <categories: user ids, server ids,
> reminder text, …> for about <n> users in <m> servers, covering <window>. We have <contained the
> incident by …>. We will notify the affected users and servers by <date>. Contact: <email>.

### Users and servers

- Post in the support server (if there is one) and as a GitHub security advisory or issue on the
  repository, so the notice has a stable URL. Servers where Aha has a configured log channel may
  also be told there by an admin-only post (never a DM to many users).
- Write for a person: what happened, what data, what we did, what they should do (usually
  nothing; say so), and how to reach us. Do not blame, do not minimise, do not speculate.

> **Aha security notice, <date>.** On <date> we found that <plain description>. This involved
> <data>, for people who used <features> between <dates>. It did **not** involve <what was not
> affected: your messages, passwords, payment details, … as true>. We have <actions>. You do not
> need to do anything. If you want your data deleted, run `/forgetme`, or ask us at <contact>. We are
> sorry. A full account will follow at <url> by <date>.

### The supervisory authority (GDPR, only where it applies)

Within 72 hours of becoming aware, through the authority's online form (the lead authority is the
one where the operator is established). Include: the nature of the breach and the approximate
number of people and records, the contact point, the likely consequences, and the measures taken.
If something is not yet known, say that and send the rest; add it later.

## 5. Recover

- Restore from a backup that predates the incident if data was altered or deleted
  ([postgres.md](postgres.md)); then re-apply what was legitimately written since.
- Bring the bot back up with the rotated secrets: set `replicas: 1` again in
  `apps/aha/statefulset.yaml` and merge, then check `/readyz`.
- If Discord reset the token, check the application page for other changes (redirects, teams).

## 6. Learn

Within a week write a post-mortem as a GitHub issue labelled `area:security`, using the template
below. No blame: ask what let it happen and what would have caught it sooner.

```markdown
## Incident <date>: <title>
**Aware at:** <time>  **Contained at:** <time>  **Notified at:** <time per audience>
**Impact:** <data, how many people and servers, window>
**Timeline:** <time, what we saw or did, one line each>
**Root cause:** <what allowed it>
**What went well / badly:** <detection, speed, communication>
**Actions:** <owner, issue, date> (each becomes an issue)
```

## Reports from users

Anyone can report a problem with Aha, including misuse of its moderation tools by a server:

- `/about` links to the issue chooser: **bug report**, **abuse report** (a server using Aha to
  harass people, or any misuse), and the private security advisory form for vulnerabilities.
- The owner reviews reports on a best-effort basis, at least weekly. A report of unauthorised access
  starts this runbook at once.
- Stopping a server from using Aha is the owner's decision. There is no operator tool for it yet:
  the owner can remove the bot from a server they administer, or ask Discord. A block list that
  makes the bot leave (and refuse to rejoin) a server is proposed in a separate issue.

## Tabletop exercise

Practise once a year, and after any change to this runbook: pick a scenario ("the bot token is in a
public gist") and walk through sections 2 to 4 aloud, timing each step and checking that every
command, link and secret location is real. Record the date and what was fixed here:

| Date | Scenario | Who | Fixed |
|------|----------|-----|-------|
| 2026-11-29 | A bot token posted in a public gist (read-only check of the live cluster, not a timed drill) | Claude, for the owner | Every object the runbook names exists (StatefulSet `aha`, SealedSecrets `aha-postgres`, `aha-discord`, `aha-db`, the three secret keys, the three database roles). Found and fixed: `kubectl scale` and disabling auto-sync do not hold because both `aha` and `root` self-heal, so stopping the bot means a `replicas: 0` change in git. Still to do: a timed walk-through by the owner (rotate the token on staging) |
