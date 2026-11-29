"""The SQL behind moderation cases (#231): numbered, per-server notes about what moderators did.

Discord is the system of record for a sanction (a ban is Discord's ban, a timeout is the member's
``communication_disabled_until``); a case is Aha's note about it. So deleting a case, at the
target's ``/forgetme`` or by retention, never lifts anything. Case numbers are per server and
gapless: a counter row is bumped in the same transaction as the insert, under that row's lock.
Native capture is idempotent: a unique index on ``(guild_id, audit_entry_id)`` turns a redelivered
gateway event into a no-op. A case that ends a temporary sanction owns a live ``scheduled_jobs`` row
through ``job_id``, moved on with a compare-and-swap like :mod:`aha.eventstore`. Pure SQL, verified
against a real PostgreSQL (tests/test_postgres_integration.py) and excluded from mutation testing.
"""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from aha.db import Database

__all__ = [
    "ACTIONS",
    "DEFAULT_RETENTION_DAYS",
    "ESCALATION_ACTIONS",
    "LOG_KIND",
    "MAX_RULES",
    "PENDING_WINDOW",
    "REASON_LIMIT",
    "SOURCES",
    "STATUSES",
    "Case",
    "EscalationRule",
    "ModCaseStore",
    "Pending",
]

#: What a case can record, in the order the table's check constraint lists them.
ACTIONS = (
    "warn",
    "note",
    "timeout",
    "untimeout",
    "kick",
    "softban",
    "ban",
    "unban",
    "purge",
    "lock",
    "unlock",
    "role_add",
    "role_remove",
    "nick",
)
STATUSES = ("active", "expired", "revoked")
SOURCES = ("command", "native", "automod", "escalation")

#: Longest reason, the same as Discord's audit-log reason.
REASON_LIMIT = 512

#: How long a server keeps cases unless it chose otherwise (``guild_settings.mod_retention_days``).
DEFAULT_RETENTION_DAYS = 365

#: ``scheduled_jobs.kind`` of the post of a case to the mod log.
LOG_KIND = "mod_log_post"

#: How long a confirmation waits for its button.
PENDING_WINDOW = timedelta(minutes=2)

#: The warnings of one member that still count: ``$1`` is the server, ``$2`` the member.
_ACTIVE_WARNING = (
    "guild_id = $1 AND target_id = $2 AND action = 'warn' AND status = 'active' "
    "AND (expires_at IS NULL OR expires_at > now())"
)

_COLUMNS = (
    "guild_id, case_no, action, target_id, moderator_id, reason, duration_s, expires_at, status, "
    "source, channel_id, audit_entry_id, log_message_id, job_id, created_at"
)


@dataclass(frozen=True, slots=True)
class Case:
    """One moderation case."""

    guild_id: int
    case_no: int
    action: str
    target_id: int | None
    moderator_id: int | None
    reason: str
    duration_s: int | None
    expires_at: datetime | None
    status: str
    source: str
    channel_id: int | None
    audit_entry_id: int | None
    log_message_id: int | None
    job_id: int | None
    created_at: datetime


#: What an escalation rule may do, and how many rules a server may have.
ESCALATION_ACTIONS = ("timeout", "kick", "ban")
MAX_RULES = 5


@dataclass(frozen=True, slots=True)
class EscalationRule:
    """When a member reaches ``threshold`` active warnings, Aha does ``action`` to them."""

    threshold: int
    action: str
    #: Seconds a timeout or temporary ban lasts; ``None`` for a kick or a permanent ban.
    duration_s: int | None = None


@dataclass(frozen=True, slots=True)
class Pending:
    """A kick, ban or softban waiting for its confirm button."""

    nonce: str
    guild_id: int
    actor_id: int
    target_id: int
    action: str
    reason: str
    duration_s: int | None
    delete_seconds: int
    expires_at: datetime


def _case(row: Any) -> Case:
    return Case(**{name: row[name] for name in Case.__dataclass_fields__})


class ModCaseStore:
    """Reads and writes ``mod_cases`` (and the jobs a case owns)."""

    def __init__(self, database: Database) -> None:
        self._db = database

    async def open_case(
        self,
        guild_id: int,
        action: str,
        *,
        target_id: int | None,
        moderator_id: int | None,
        reason: str = "",
        duration_s: int | None = None,
        expires_at: datetime | None = None,
        source: str = "command",
        channel_id: int | None = None,
        audit_entry_id: int | None = None,
        job_kind: str | None = None,
        job_run_at: datetime | None = None,
        job_user_id: int | None = None,
        close_bans: bool = False,
    ) -> Case | None:
        """Record a case and return it, or ``None`` when ``audit_entry_id`` was already recorded.

        The number is the server's next one, with no gaps: a duplicate audit entry takes none. With
        ``job_kind`` and ``job_run_at`` the case also owns a scheduled job (payload: its number),
        created in the same transaction, for the end of a temporary sanction.
        """
        try:
            return await self._open(
                guild_id,
                action,
                target_id,
                moderator_id,
                reason,
                duration_s,
                expires_at,
                source,
                channel_id,
                audit_entry_id,
                job_kind,
                job_run_at,
                job_user_id,
                close_bans,
            )
        except _DuplicateError:
            return None

    async def _open(
        self,
        guild_id: int,
        action: str,
        target_id: int | None,
        moderator_id: int | None,
        reason: str,
        duration_s: int | None,
        expires_at: datetime | None,
        source: str,
        channel_id: int | None,
        audit_entry_id: int | None,
        job_kind: str | None,
        job_run_at: datetime | None,
        job_user_id: int | None,
        close_bans: bool,
    ) -> Case | None:
        async with self._db.acquire() as conn, conn.transaction():
            return await self._insert(
                conn,
                guild_id,
                action,
                target_id,
                moderator_id,
                reason,
                duration_s,
                expires_at,
                source,
                channel_id,
                audit_entry_id,
                job_kind,
                job_run_at,
                job_user_id,
                close_bans,
            )

    async def _insert(
        self,
        conn: Any,
        guild_id: int,
        action: str,
        target_id: int | None,
        moderator_id: int | None,
        reason: str,
        duration_s: int | None,
        expires_at: datetime | None,
        source: str,
        channel_id: int | None,
        audit_entry_id: int | None,
        job_kind: str | None,
        job_run_at: datetime | None,
        job_user_id: int | None,
        close_bans: bool,
    ) -> Case | None:
        if audit_entry_id is not None:
            seen = await conn.fetchval(
                "SELECT 1 FROM mod_cases WHERE guild_id = $1 AND audit_entry_id = $2",
                guild_id,
                audit_entry_id,
            )
            if seen:
                return None
        if close_bans and target_id is not None:
            # Same transaction as the insert: a new ban or an unban supersedes the earlier
            # ban cases, so a stale temporary-ban job can never lift what came after it.
            await _revoke_bans(conn, guild_id, target_id)
        number = int(
            await conn.fetchval(
                "INSERT INTO mod_case_counters (guild_id, last_case) VALUES ($1, 1) "
                "ON CONFLICT (guild_id) DO UPDATE "
                "SET last_case = mod_case_counters.last_case + 1 RETURNING last_case",
                guild_id,
            )
        )
        row = await conn.fetchrow(
            "INSERT INTO mod_cases (guild_id, case_no, action, target_id, moderator_id, "
            "reason, duration_s, expires_at, source, channel_id, audit_entry_id) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11) "
            f"ON CONFLICT DO NOTHING RETURNING {_COLUMNS}",
            guild_id,
            number,
            action,
            target_id,
            moderator_id,
            reason,
            duration_s,
            expires_at,
            source,
            channel_id,
            audit_entry_id,
        )
        if row is None:  # lost a race on the audit entry: roll the counter back too
            raise _DuplicateError
        if job_kind is not None and job_run_at is not None:
            job_id = await conn.fetchval(
                "INSERT INTO scheduled_jobs (kind, run_at, guild_id, user_id, payload) "
                "VALUES ($1, $2, $3, $4, $5::jsonb) RETURNING id",
                job_kind,
                job_run_at,
                guild_id,
                job_user_id,
                json.dumps({"case_no": number}),
            )
            row = await conn.fetchrow(
                f"UPDATE mod_cases SET job_id = $3 WHERE guild_id = $1 AND case_no = $2 "
                f"RETURNING {_COLUMNS}",
                guild_id,
                number,
                job_id,
            )
        # The mod-log post is a job created in the same transaction, so a recorded case is
        # never missing from the log, and only when the server has a mod-log channel.
        await conn.execute(
            "INSERT INTO scheduled_jobs (kind, run_at, guild_id, payload) "
            "SELECT $3, now(), $1, $2::jsonb WHERE EXISTS ("
            "SELECT 1 FROM guild_settings "
            "WHERE guild_id = $1 AND mod_log_channel_id IS NOT NULL)",
            guild_id,
            json.dumps({"case_no": number}),
            LOG_KIND,
        )
        return _case(row)

    async def open_warning(
        self,
        guild_id: int,
        target_id: int,
        moderator_id: int | None,
        reason: str,
        expires_at: datetime | None,
    ) -> tuple[Case, int, EscalationRule | None]:
        """Record a warning and, in the same transaction, how many active warnings that makes.

        Returns the case, the member's active-warning count and the escalation rule whose threshold
        the count *just reached* (``None`` when none). The member's warnings are serialised by an
        advisory lock, so two moderators warning at once see different counts and exactly one of
        them reaches a threshold: a crossing fires once.
        """
        async with self._db.acquire() as conn, conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                f"mod-escalate:{guild_id}:{target_id}",
            )
            case = await self._insert(
                conn,
                guild_id,
                "warn",
                target_id,
                moderator_id,
                reason,
                None,
                expires_at,
                "command",
                None,
                None,
                None,
                None,
                None,
                False,
            )
            assert case is not None  # no audit entry id, so it cannot be a repeat
            count = int(
                await conn.fetchval(
                    f"SELECT count(*) FROM mod_cases WHERE {_ACTIVE_WARNING}",
                    guild_id,
                    target_id,
                )
            )
            row = await conn.fetchrow(
                "SELECT threshold, action, duration_s FROM mod_escalation_rules "
                "WHERE guild_id = $1 AND threshold = $2",
                guild_id,
                count,
            )
        return case, count, None if row is None else EscalationRule(**dict(row))

    async def active_warnings(self, guild_id: int, target_id: int) -> int:
        """How many warnings of a member still count: active and not past their end."""
        async with self._db.acquire() as conn:
            value = await conn.fetchval(
                f"SELECT count(*) FROM mod_cases WHERE {_ACTIVE_WARNING}", guild_id, target_id
            )
        return int(value)

    async def get_escalation(self, guild_id: int) -> list[EscalationRule]:
        """A server's escalation rules, lowest threshold first (none means escalation is off)."""
        async with self._db.acquire() as conn:
            rows = await conn.fetch(
                "SELECT threshold, action, duration_s FROM mod_escalation_rules "
                "WHERE guild_id = $1 ORDER BY threshold",
                guild_id,
            )
        return [EscalationRule(**dict(row)) for row in rows]

    async def set_escalation(self, guild_id: int, rules: list[EscalationRule]) -> None:
        """Replace a server's escalation rules (an empty list switches escalation off)."""
        async with self._db.acquire() as conn, conn.transaction():
            await conn.execute("DELETE FROM mod_escalation_rules WHERE guild_id = $1", guild_id)
            for rule in rules:
                await conn.execute(
                    "INSERT INTO mod_escalation_rules (guild_id, threshold, action, duration_s) "
                    "VALUES ($1, $2, $3, $4)",
                    guild_id,
                    rule.threshold,
                    rule.action,
                    rule.duration_s,
                )

    async def get(self, guild_id: int, case_no: int) -> Case | None:
        """One case, or ``None``."""
        async with self._db.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT {_COLUMNS} FROM mod_cases WHERE guild_id = $1 AND case_no = $2",
                guild_id,
                case_no,
            )
        return None if row is None else _case(row)

    async def list_for_target(
        self,
        guild_id: int,
        target_id: int,
        limit: int,
        before: int | None = None,
        *,
        action: str | None = None,
        include_revoked: bool = True,
    ) -> list[Case]:
        """A member's cases, newest first; ``before`` is the case number to continue after.

        ``action`` keeps one kind of case; ``include_revoked=False`` leaves out revoked ones.
        """
        async with self._db.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT {_COLUMNS} FROM mod_cases WHERE guild_id = $1 AND target_id = $2 "
                "AND ($3::integer IS NULL OR case_no < $3) "
                "AND ($5::text IS NULL OR action = $5) "
                "AND ($6 OR status <> 'revoked') ORDER BY case_no DESC LIMIT $4",
                guild_id,
                target_id,
                before,
                limit,
                action,
                include_revoked,
            )
        return [_case(row) for row in rows]

    async def summary_for_target(self, guild_id: int, target_id: int) -> dict[str, tuple[int, int]]:
        """``{action: (how many, how many still active)}`` for a member's cases."""
        async with self._db.acquire() as conn:
            rows = await conn.fetch(
                "SELECT action, count(*) AS total, count(*) FILTER (WHERE status = 'active') "
                "AS active FROM mod_cases WHERE guild_id = $1 AND target_id = $2 GROUP BY action",
                guild_id,
                target_id,
            )
        return {row["action"]: (row["total"], row["active"]) for row in rows}

    async def revoke_case(self, guild_id: int, case_no: int) -> Case | None:
        """Mark an *active* case revoked and drop its end job.

        Returns the case, or ``None`` when there is none or it is no longer active (revoked or
        expired already, say by a concurrent revoke or the end of a temporary ban): a case that has
        ended is never overwritten.
        """
        async with self._db.acquire() as conn, conn.transaction():
            old = await conn.fetchval(
                "SELECT job_id FROM mod_cases WHERE guild_id = $1 AND case_no = $2 "
                "AND status = 'active' FOR UPDATE",
                guild_id,
                case_no,
            )
            row = await conn.fetchrow(
                "UPDATE mod_cases SET status = 'revoked', job_id = NULL "
                f"WHERE guild_id = $1 AND case_no = $2 AND status = 'active' RETURNING {_COLUMNS}",
                guild_id,
                case_no,
            )
            await _delete_jobs(conn, [old])
        return None if row is None else _case(row)

    async def edit_reason(self, guild_id: int, case_no: int, reason: str) -> Case | None:
        """Change a case's reason (never its moderator); ``None`` when there is no such case."""
        async with self._db.acquire() as conn:
            row = await conn.fetchrow(
                f"UPDATE mod_cases SET reason = $3 WHERE guild_id = $1 AND case_no = $2 "
                f"RETURNING {_COLUMNS}",
                guild_id,
                case_no,
                reason,
            )
        return None if row is None else _case(row)

    async def set_status(self, guild_id: int, case_no: int, status: str) -> bool:
        """Mark a case ``active``, ``expired`` or ``revoked``; ``True`` when it exists."""
        async with self._db.acquire() as conn:
            result: str = await conn.execute(
                "UPDATE mod_cases SET status = $3 WHERE guild_id = $1 AND case_no = $2",
                guild_id,
                case_no,
                status,
            )
        return result.rsplit(" ", 1)[-1] == "1"

    async def set_log_message(self, guild_id: int, case_no: int, message_id: int) -> None:
        """Remember the mod-log post that shows the case."""
        async with self._db.acquire() as conn:
            await conn.execute(
                "UPDATE mod_cases SET log_message_id = $3 WHERE guild_id = $1 AND case_no = $2",
                guild_id,
                case_no,
                message_id,
            )

    async def advance_job(
        self,
        guild_id: int,
        case_no: int,
        expected_job_id: int,
        *,
        next_job: tuple[str, datetime] | None = None,
    ) -> bool:
        """Finish or replace a case's live job, only if it is still ``expected_job_id``.

        A compare-and-swap, so a job delivered twice cannot start a second chain: the second
        delivery finds a different ``job_id`` and returns ``False``. With ``next_job`` (kind, when)
        the case moves on to a new job; without it the chain ends and ``job_id`` becomes NULL. The
        finished job's own row is left for the scheduler to delete.
        """
        async with self._db.acquire() as conn, conn.transaction():
            current = await conn.fetchval(
                "SELECT job_id FROM mod_cases WHERE guild_id = $1 AND case_no = $2 FOR UPDATE",
                guild_id,
                case_no,
            )
            if current != expected_job_id:
                return False
            new_id: int | None = None
            if next_job is not None:
                new_id = await conn.fetchval(
                    "INSERT INTO scheduled_jobs (kind, run_at, guild_id, payload) "
                    "VALUES ($1, $2, $3, $4::jsonb) RETURNING id",
                    next_job[0],
                    next_job[1],
                    guild_id,
                    json.dumps({"case_no": case_no}),
                )
            await conn.execute(
                "UPDATE mod_cases SET job_id = $3 WHERE guild_id = $1 AND case_no = $2",
                guild_id,
                case_no,
                new_id,
            )
        return True

    async def revoke_bans(self, guild_id: int, user_id: int) -> int:
        """Close every active ban case of a member after an unban, and drop their end jobs."""
        async with self._db.acquire() as conn, conn.transaction():
            return await _revoke_bans(conn, guild_id, user_id)

    async def active_temporary_bans(
        self, user_id: int, now: datetime
    ) -> list[tuple[int, datetime]]:
        """``(guild_id, ends_at)`` of every temporary ban of ``user_id`` that has not ended."""
        async with self._db.acquire() as conn:
            rows = await conn.fetch(
                "SELECT guild_id, expires_at FROM mod_cases WHERE target_id = $1 "
                "AND action = 'ban' AND status = 'active' AND expires_at > $2 "
                "ORDER BY expires_at, guild_id",
                user_id,
                now,
            )
        return [(row["guild_id"], row["expires_at"]) for row in rows]

    # -- confirmations ----------------------------------------------------------------------

    async def create_pending(
        self,
        guild_id: int,
        actor_id: int,
        target_id: int,
        action: str,
        *,
        reason: str,
        duration_s: int | None,
        delete_seconds: int,
        expires_at: datetime,
    ) -> str:
        """Park a request until its confirm button is pressed; returns the nonce for its id."""
        nonce = secrets.token_hex(8)
        async with self._db.acquire() as conn:
            await conn.execute(
                "INSERT INTO mod_pending (nonce, guild_id, actor_id, target_id, action, reason, "
                "duration_s, delete_seconds, expires_at) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)",
                nonce,
                guild_id,
                actor_id,
                target_id,
                action,
                reason,
                duration_s,
                delete_seconds,
                expires_at,
            )
        return nonce

    async def take_pending(
        self, nonce: str, guild_id: int, actor_id: int, now: datetime
    ) -> Pending | None:
        """Use a confirmation: return it and delete it, or ``None``.

        ``None`` means unknown, expired, for another server or person, or already used. It is one
        atomic DELETE, so a double click acts once.
        """
        async with self._db.acquire() as conn:
            row = await conn.fetchrow(
                "DELETE FROM mod_pending WHERE nonce = $1 AND guild_id = $2 AND actor_id = $3 "
                "AND expires_at > $4 RETURNING nonce, guild_id, actor_id, target_id, action, "
                "reason, duration_s, delete_seconds, expires_at",
                nonce,
                guild_id,
                actor_id,
                now,
            )
        return None if row is None else Pending(**dict(row))

    async def sweep_pending(self, limit: int) -> int:
        """Delete at most ``limit`` expired confirmations; return how many."""
        async with self._db.acquire() as conn:
            result: str = await conn.execute(
                "DELETE FROM mod_pending WHERE nonce IN "
                "(SELECT nonce FROM mod_pending WHERE expires_at < now() LIMIT $1)",
                limit,
            )
        return int(result.rsplit(" ", 1)[-1])

    # -- data protection (#223) ---------------------------------------------------------------

    async def purge_user(self, user_id: int) -> int:
        """Delete every case about ``user_id`` (and their jobs); remove their name from the rest.

        Cases where the user is the *moderator* stay for the server, with ``moderator_id`` NULL.
        Lifts no sanction: Discord's ban or timeout is untouched. Returns the rows changed.
        """
        async with self._db.acquire() as conn, conn.transaction():
            rows = await conn.fetch(
                "DELETE FROM mod_cases WHERE target_id = $1 RETURNING job_id", user_id
            )
            await _delete_jobs(conn, [row["job_id"] for row in rows])
            anonymised: str = await conn.execute(
                "UPDATE mod_cases SET moderator_id = NULL WHERE moderator_id = $1", user_id
            )
            waiting: str = await conn.execute(
                "DELETE FROM mod_pending WHERE actor_id = $1 OR target_id = $1", user_id
            )
        return len(rows) + int(anonymised.rsplit(" ", 1)[-1]) + int(waiting.rsplit(" ", 1)[-1])

    async def purge_guild(self, guild_id: int) -> int:
        """Delete a server's cases, their jobs and its counter."""
        async with self._db.acquire() as conn, conn.transaction():
            rows = await conn.fetch(
                "DELETE FROM mod_cases WHERE guild_id = $1 RETURNING job_id", guild_id
            )
            await _delete_jobs(conn, [row["job_id"] for row in rows])
            await conn.execute("DELETE FROM mod_case_counters WHERE guild_id = $1", guild_id)
            await conn.execute("DELETE FROM mod_pending WHERE guild_id = $1", guild_id)
            await conn.execute("DELETE FROM mod_escalation_rules WHERE guild_id = $1", guild_id)
        return len(rows)

    async def count_guild(self, guild_id: int) -> dict[str, int]:
        """How many cases and counters a server has."""
        async with self._db.acquire() as conn:
            cases = await conn.fetchval(
                "SELECT count(*) FROM mod_cases WHERE guild_id = $1", guild_id
            )
            counters = await conn.fetchval(
                "SELECT count(*) FROM mod_case_counters WHERE guild_id = $1", guild_id
            )
            waiting = await conn.fetchval(
                "SELECT count(*) FROM mod_pending WHERE guild_id = $1", guild_id
            )
            rules = await conn.fetchval(
                "SELECT count(*) FROM mod_escalation_rules WHERE guild_id = $1", guild_id
            )
        return {
            "mod_cases": int(cases),
            "mod_case_counters": int(counters),
            "mod_pending": int(waiting),
            "mod_escalation_rules": int(rules),
        }

    async def export_guild(self, guild_id: int) -> dict[str, list[dict[str, Any]]]:
        """A server's cases and counter, for ``/serverdata export``."""
        async with self._db.acquire() as conn:
            cases = await conn.fetch(
                f"SELECT {_COLUMNS} FROM mod_cases WHERE guild_id = $1 ORDER BY case_no", guild_id
            )
            counters = await conn.fetch(
                "SELECT guild_id, last_case FROM mod_case_counters WHERE guild_id = $1", guild_id
            )
            waiting = await conn.fetch(
                "SELECT guild_id, actor_id, target_id, action, reason, duration_s, delete_seconds, "
                "expires_at FROM mod_pending WHERE guild_id = $1 ORDER BY expires_at",
                guild_id,
            )
            rules = await conn.fetch(
                "SELECT guild_id, threshold, action, duration_s FROM mod_escalation_rules "
                "WHERE guild_id = $1 ORDER BY threshold",
                guild_id,
            )
        return {
            "mod_cases": [dict(row) for row in cases],
            "mod_case_counters": [dict(row) for row in counters],
            "mod_pending": [dict(row) for row in waiting],
            "mod_escalation_rules": [dict(row) for row in rules],
        }

    #: Tables :meth:`export_user` covers (a test compares every store's list with the inventory).
    EXPORTS = frozenset({"mod_cases", "mod_pending"})

    async def export_user(self, user_id: int) -> dict[str, list[dict[str, Any]]]:
        """Cases about the user, and cases the user handled, for ``/mydata``.

        A case about the user shows everything about them but not the moderator (that is the
        moderator's data); a case the user handled shows no target id (that is the target's).
        """
        async with self._db.acquire() as conn:
            about = await conn.fetch(
                "SELECT guild_id, case_no, action, reason, duration_s, expires_at, status, "
                "source, channel_id, created_at FROM mod_cases WHERE target_id = $1 "
                "ORDER BY guild_id, case_no",
                user_id,
            )
            handled = await conn.fetch(
                "SELECT guild_id, case_no, action, reason, duration_s, expires_at, status, "
                "source, channel_id, created_at FROM mod_cases WHERE moderator_id = $1 "
                "ORDER BY guild_id, case_no",
                user_id,
            )
            waiting = await conn.fetch(
                "SELECT guild_id, action, reason, duration_s, delete_seconds, expires_at "
                "FROM mod_pending WHERE actor_id = $1 ORDER BY expires_at",
                user_id,
            )
        return {
            "mod_cases": [{**row, "as": "target"} for row in map(dict, about)]
            + [{**row, "as": "moderator"} for row in map(dict, handled)],
            "mod_pending": [dict(row) for row in waiting],
        }

    async def sweep(self, limit: int) -> int:
        """Delete at most ``limit`` cases older than their server's retention; return how many.

        Retention counts from when a case was recorded, but a sanction that is still active is
        kept until it ends plus the retention period, so a long ban never loses its record early.
        A revoked or expired case no longer has a running sanction, so only its age counts.
        """
        async with self._db.acquire() as conn, conn.transaction():
            # First let warnings that ran out stop counting as active in lists (the count itself
            # already ignores them); they stay in the history until retention deletes them.
            await conn.execute(
                "UPDATE mod_cases SET status = 'expired' WHERE (guild_id, case_no) IN ("
                "SELECT guild_id, case_no FROM mod_cases WHERE action = 'warn' "
                "AND status = 'active' AND expires_at <= now() LIMIT $1)",
                limit,
            )
            rows = await conn.fetch(
                "DELETE FROM mod_cases WHERE (guild_id, case_no) IN ("
                "SELECT c.guild_id, c.case_no FROM mod_cases c "
                "LEFT JOIN guild_settings s ON s.guild_id = c.guild_id "
                "WHERE greatest(c.created_at, "
                "CASE WHEN c.status = 'active' THEN c.expires_at END) < "
                f"now() - make_interval(days => coalesce(s.mod_retention_days, "
                f"{DEFAULT_RETENTION_DAYS})) ORDER BY c.created_at LIMIT $1) RETURNING job_id",
                limit,
            )
            await _delete_jobs(conn, [row["job_id"] for row in rows])
        return len(rows)


class _DuplicateError(Exception):
    """A concurrent insert recorded the same audit entry first (rolls the transaction back)."""


async def _revoke_bans(conn: Any, guild_id: int, user_id: int) -> int:
    """Revoke a member's active ban cases and delete their end jobs; return how many."""
    # RETURNING would give the *new* job_id (NULL), so read the jobs under a lock first.
    rows = await conn.fetch(
        "SELECT case_no, job_id FROM mod_cases WHERE guild_id = $1 AND target_id = $2 "
        "AND action = 'ban' AND status = 'active' FOR UPDATE",
        guild_id,
        user_id,
    )
    await conn.execute(
        "UPDATE mod_cases SET status = 'revoked', job_id = NULL "
        "WHERE guild_id = $1 AND case_no = ANY($2::integer[])",
        guild_id,
        [row["case_no"] for row in rows],
    )
    await _delete_jobs(conn, [row["job_id"] for row in rows])
    return len(rows)


async def _delete_jobs(conn: Any, job_ids: list[int | None]) -> None:
    ids = [job_id for job_id in job_ids if job_id is not None]
    if ids:
        await conn.execute("DELETE FROM scheduled_jobs WHERE id = ANY($1::bigint[])", ids)
