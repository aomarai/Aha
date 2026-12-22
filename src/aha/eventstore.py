"""The SQL behind ``/event``: events, RSVPs and the one scheduled job each open event owns.

An event points at its live ``scheduled_jobs`` row through ``job_id``. Moving it on to its next
step (:meth:`EventStore.advance`) is a compare-and-swap on that id inside one transaction, so a job
that is delivered twice (a crash after Discord accepted the message, a lease that expired) cannot
start a second chain. The jobs carry only the guild id, so the per-user job purge leaves them
alone and the guild purge removes them. Pure SQL, verified against a real PostgreSQL
(tests/test_postgres_integration.py) and excluded from mutation testing like :mod:`aha.showstore`.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from aha.db import Database

__all__ = [
    "KIND",
    "Event",
    "EventChanges",
    "EventConflictError",
    "EventLimitError",
    "EventStore",
    "Rsvp",
    "Summary",
]

log = logging.getLogger(__name__)

#: ``scheduled_jobs.kind`` of an event's next step.
KIND = "event"

_RESPONSES = ("going", "maybe", "no")


class EventLimitError(Exception):
    """The server or the host already has as many open events as they may."""

    def __init__(self, scope: str, limit: int) -> None:
        super().__init__(f"more than {limit} open events ({scope})")
        #: ``"guild"`` or ``"host"``.
        self.scope = scope
        self.limit = limit


class EventConflictError(Exception):
    """The event moved on between the read that prefilled the edit form and its submit (#200)."""


@dataclass(frozen=True, slots=True)
class EventChanges:
    """The editable fields of an event, as one edit replaces them (#200)."""

    title: str
    description: str
    starts_at: datetime
    lead_seconds: int
    zone: str | None
    #: The role the reminder pings, or ``None`` when the event has none (#201).
    ping_role_id: int | None = None
    #: ``attendees``, ``role`` or ``both``: who the reminder pings (#201).
    ping_mode: str = "attendees"


@dataclass(frozen=True, slots=True)
class Event:
    """One event."""

    id: int
    guild_id: int
    channel_id: int
    message_id: int | None
    host_id: int
    title: str
    description: str
    starts_at: datetime
    lead_seconds: int
    #: ``open``, ``cancelled`` or ``started``.
    status: str
    locale: str
    #: The IANA zone the host typed, or ``None`` for events created before #200 (shown in UTC).
    zone: str | None
    #: The role the reminder pings, or ``None`` (#201). Guild data, never a person's.
    ping_role_id: int | None
    #: ``attendees``, ``role`` or ``both``: who the reminder pings (#201).
    ping_mode: str
    #: Optimistic-concurrency version, bumped by every edit (#200).
    version: int
    #: The live ``scheduled_jobs`` row, or ``None`` when the chain ended.
    job_id: int | None


@dataclass(frozen=True, slots=True)
class Rsvp:
    """One person's answer."""

    user_id: int
    response: str
    guests: int
    note: str


@dataclass(frozen=True, slots=True)
class Summary:
    """Who answered an event, grouped by answer (each list oldest answer first)."""

    going: list[Rsvp]
    maybe: list[Rsvp]
    no: list[Rsvp]

    @property
    def headcount(self) -> int:
        """People going, with their guests."""
        return sum(1 + r.guests for r in self.going)


_COLUMNS = (
    "e.id, e.guild_id, e.channel_id, e.message_id, e.host_id, e.title, e.description, "
    "e.starts_at, e.lead_seconds, e.status, e.locale, e.zone, e.ping_role_id, e.ping_mode, "
    "e.version, e.job_id"
)

_PURGE_HOST = "DELETE FROM events WHERE host_id = $1 RETURNING job_id"
_PURGE_GUILD = "DELETE FROM events WHERE guild_id = $1 RETURNING job_id"


def _event(row: Any) -> Event:
    return Event(
        id=row["id"],
        guild_id=row["guild_id"],
        channel_id=row["channel_id"],
        message_id=row["message_id"],
        host_id=row["host_id"],
        title=row["title"],
        description=row["description"],
        starts_at=row["starts_at"],
        lead_seconds=row["lead_seconds"],
        status=row["status"],
        locale=row["locale"],
        zone=row["zone"],
        ping_role_id=row["ping_role_id"],
        ping_mode=row["ping_mode"],
        version=row["version"],
        job_id=row["job_id"],
    )


async def _enqueue(
    conn: Any, event_id: int, guild_id: int, run_at: datetime, payload: dict[str, Any]
) -> int:
    """Insert the event's job (inside the caller's transaction) and return its id."""
    return int(
        await conn.fetchval(
            "INSERT INTO scheduled_jobs (kind, run_at, guild_id, payload) "
            "VALUES ($1, $2, $3, $4::jsonb) RETURNING id",
            KIND,
            run_at,
            guild_id,
            json.dumps({**payload, "event_id": event_id}),
        )
    )


class EventStore:
    """Reads and writes ``events`` and ``event_rsvps`` (and the jobs events own)."""

    def __init__(self, database: Database) -> None:
        self._db = database

    async def create(
        self,
        *,
        guild_id: int,
        channel_id: int,
        host_id: int,
        title: str,
        description: str,
        starts_at: datetime,
        lead_seconds: int,
        locale: str,
        zone: str,
        ping_role_id: int | None = None,
        ping_mode: str = "attendees",
        run_at: datetime,
        payload: dict[str, Any],
        guild_limit: int,
        host_limit: int,
    ) -> int:
        """Create an event and schedule its first step.

        Raises :class:`EventLimitError` when the server or the host would have more than their
        limit of open events: the check runs under a per-guild lock inside the transaction, so
        concurrent ``/event create`` calls cannot all slip under it.
        """
        async with self._db.acquire() as conn, conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"event-create:{guild_id}"
            )
            counts: Any = await conn.fetchrow(
                "SELECT count(*) AS guild, count(*) FILTER (WHERE host_id = $2) AS host "
                "FROM events WHERE guild_id = $1 AND status = 'open'",
                guild_id,
                host_id,
            )
            if counts["guild"] >= guild_limit:
                raise EventLimitError("guild", guild_limit)
            if counts["host"] >= host_limit:
                raise EventLimitError("host", host_limit)
            event_id = int(
                await conn.fetchval(
                    "INSERT INTO events (guild_id, channel_id, host_id, title, description, "
                    "starts_at, lead_seconds, locale, zone, ping_role_id, ping_mode) "
                    "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11) RETURNING id",
                    guild_id,
                    channel_id,
                    host_id,
                    title,
                    description,
                    starts_at,
                    lead_seconds,
                    locale,
                    zone,
                    ping_role_id,
                    ping_mode,
                )
            )
            job_id = await _enqueue(conn, event_id, guild_id, run_at, payload)
            await conn.execute("UPDATE events SET job_id = $2 WHERE id = $1", event_id, job_id)
        return event_id

    async def edit(
        self, event_id: int, version: int, changes: EventChanges, reschedule: bool
    ) -> Event | None:
        """Apply one edit to an open event, unless its version moved on meanwhile (#200).

        ``version`` is the version the editor read: when it differs, the event was edited between
        that read and this call and :class:`EventConflictError` is raised, so two people editing at
        once can never silently overwrite each other. ``None`` when the event is not open any more.

        Everything happens in one transaction under ``FOR UPDATE``. When ``reschedule``, the live
        job is deleted and the first stage of the new chain takes its place, by the same rule as
        :meth:`create`'s caller: a reminder when it is still more than a minute away, the start
        otherwise.
        """
        async with self._db.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                f"SELECT {_COLUMNS} FROM events e WHERE e.id = $1 AND e.status = 'open' FOR UPDATE",
                event_id,
            )
            if row is None:
                return None
            if row["version"] != version:
                raise EventConflictError(f"event {event_id} moved past version {version}")
            await conn.execute(
                "UPDATE events SET title = $2, description = $3, starts_at = $4, "
                "lead_seconds = $5, zone = $6, ping_role_id = $7, ping_mode = $8, "
                "version = version + 1 WHERE id = $1",
                event_id,
                changes.title,
                changes.description,
                changes.starts_at,
                changes.lead_seconds,
                changes.zone,
                changes.ping_role_id,
                changes.ping_mode,
            )
            job_id = row["job_id"]
            if reschedule:
                if job_id is not None:
                    await conn.execute("DELETE FROM scheduled_jobs WHERE id = $1", job_id)
                remind_at = changes.starts_at - timedelta(seconds=changes.lead_seconds)
                now = datetime.now(UTC)
                stage, run_at = (
                    ("remind", remind_at)
                    if remind_at > now + timedelta(minutes=1)
                    else ("start", changes.starts_at)
                )
                job_id = await _enqueue(conn, event_id, row["guild_id"], run_at, {"stage": stage})
                await conn.execute(
                    "UPDATE events SET job_id = $2 WHERE id = $1",
                    event_id,
                    job_id,
                )
        return replace(
            _event(row),
            title=changes.title,
            description=changes.description,
            starts_at=changes.starts_at,
            lead_seconds=changes.lead_seconds,
            zone=changes.zone,
            ping_role_id=changes.ping_role_id,
            ping_mode=changes.ping_mode,
            version=int(row["version"]) + 1,
            job_id=job_id,
        )

    async def set_message(self, event_id: int, message_id: int) -> None:
        """Remember the message that shows the event."""
        async with self._db.acquire() as conn:
            await conn.execute(
                "UPDATE events SET message_id = $2 WHERE id = $1", event_id, message_id
            )

    async def get(self, event_id: int) -> Event | None:
        """One event, or ``None`` when it does not exist (or was deleted)."""
        async with self._db.acquire() as conn:
            row = await conn.fetchrow(f"SELECT {_COLUMNS} FROM events e WHERE e.id = $1", event_id)
        return None if row is None else _event(row)

    async def list_upcoming(self, guild_id: int, limit: int) -> list[Event]:
        """A server's open events, soonest first."""
        async with self._db.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT {_COLUMNS} FROM events e WHERE e.guild_id = $1 AND e.status = 'open' "
                "ORDER BY e.starts_at, e.id LIMIT $2",
                guild_id,
                limit,
            )
        return [_event(row) for row in rows]

    async def list_for_user(
        self, user_id: int, guild_id: int, limit: int
    ) -> list[tuple[Event, Rsvp]]:
        """The open events of a server a user answered, soonest first, with their answer.

        An answer this revision does not know is dropped from the listing rather than handed to
        the user as an internal key (no API renders a raw translation key).
        """
        async with self._db.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT {_COLUMNS}, r.response, r.guests, r.note, r.user_id AS rsvp_user "
                "FROM event_rsvps r JOIN events e ON e.id = r.event_id "
                "WHERE r.user_id = $1 AND e.guild_id = $2 AND e.status = 'open' "
                "ORDER BY e.starts_at, e.id LIMIT $3",
                user_id,
                guild_id,
                limit,
            )
        answered: list[tuple[Event, Rsvp]] = []
        for row in rows:
            response = row["response"]
            if response not in _RESPONSES:
                log.debug("Event %s: ignoring newer-revision response %r", row["id"], response)
                continue
            answered.append(
                (
                    _event(row),
                    Rsvp(row["rsvp_user"], response, row["guests"], row["note"]),
                )
            )
        return answered

    async def set_rsvp(
        self, event_id: int, user_id: int, response: str, *, guests: int = 0, note: str = ""
    ) -> bool:
        """Record (or change) a person's answer. ``False`` when the event is not open any more."""
        if response not in _RESPONSES:
            raise ValueError(f"unknown response {response!r}")
        async with self._db.acquire() as conn:
            # One statement: the event row is checked and the answer written together, so an
            # answer cannot land on an event that was cancelled or started a moment earlier.
            result: str = await conn.execute(
                "INSERT INTO event_rsvps (event_id, user_id, response, guests, note) "
                "SELECT e.id, $2, $3, $4, $5 FROM events e WHERE e.id = $1 AND e.status = 'open' "
                "ON CONFLICT (event_id, user_id) DO UPDATE SET response = EXCLUDED.response, "
                "guests = EXCLUDED.guests, note = EXCLUDED.note, updated_at = now()",
                event_id,
                user_id,
                response,
                guests if response == "going" else 0,
                note if response == "going" else "",
            )
        return result.rsplit(" ", 1)[-1] == "1"

    async def get_rsvp(self, event_id: int, user_id: int) -> Rsvp | None:
        """One person's answer, or ``None``."""
        async with self._db.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT user_id, response, guests, note FROM event_rsvps "
                "WHERE event_id = $1 AND user_id = $2",
                event_id,
                user_id,
            )
        return (
            None
            if row is None
            else Rsvp(row["user_id"], row["response"], row["guests"], row["note"])
        )

    async def summary(self, event_id: int) -> Summary:
        """Everyone who answered, grouped by answer."""
        async with self._db.acquire() as conn:
            rows = await conn.fetch(
                "SELECT user_id, response, guests, note FROM event_rsvps WHERE event_id = $1 "
                "ORDER BY updated_at, user_id",
                event_id,
            )
        groups: dict[str, list[Rsvp]] = {"going": [], "maybe": [], "no": []}
        for row in rows:
            response = row["response"]
            if response not in _RESPONSES:
                # An answer a newer revision knows (a waitlist on the event ships with #202):
                # an older pod skips it rather than crash, and the row stays for the new one.
                log.debug("Event %s: skipping answer %r from a newer revision", event_id, response)
                continue
            groups[response].append(Rsvp(row["user_id"], response, row["guests"], row["note"]))
        return Summary(going=groups["going"], maybe=groups["maybe"], no=groups["no"])

    async def cancel(self, event_id: int, purge_at: datetime) -> Event | None:
        """Cancel an open event: its job is replaced by one that deletes the event at ``purge_at``.

        ``None`` when the event was not open. A cancelled event is kept for a while (the card still
        names it) and then deleted like a finished one, so no row outlives its retention.
        """
        async with self._db.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                f"SELECT {_COLUMNS} FROM events e WHERE e.id = $1 AND e.status = 'open' FOR UPDATE",
                event_id,
            )
            if row is None:
                return None
            if row["job_id"] is not None:
                await conn.execute("DELETE FROM scheduled_jobs WHERE id = $1", row["job_id"])
            job_id = await _enqueue(conn, event_id, row["guild_id"], purge_at, {"stage": "purge"})
            await conn.execute(
                "UPDATE events SET status = 'cancelled', job_id = $2 WHERE id = $1",
                event_id,
                job_id,
            )
        return replace(_event(row), status="cancelled", job_id=job_id)

    async def advance(
        self,
        event_id: int,
        expected_job_id: int,
        run_at: datetime,
        payload: dict[str, Any],
        *,
        status: str | None = None,
    ) -> bool:
        """Schedule the next step (and maybe change the status), only if the job is still live.

        ``False`` means the event was cancelled or deleted, or already moved on: do nothing more.
        """
        async with self._db.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                "SELECT guild_id FROM events WHERE id = $1 AND job_id = $2 FOR UPDATE",
                event_id,
                expected_job_id,
            )
            if row is None:
                return False
            job_id = await _enqueue(conn, event_id, row["guild_id"], run_at, payload)
            await conn.execute(
                "UPDATE events SET job_id = $2, status = COALESCE($3, status) WHERE id = $1",
                event_id,
                job_id,
                status,
            )
        return True

    async def drop(self, event_id: int, expected_job_id: int) -> bool:
        """Delete an event (and, by cascade, its answers) if the job is still the live one."""
        async with self._db.acquire() as conn:
            result: str = await conn.execute(
                "DELETE FROM events WHERE id = $1 AND job_id = $2", event_id, expected_job_id
            )
        return result.rsplit(" ", 1)[-1] == "1"

    async def count_guild(self, guild_id: int) -> dict[str, int]:
        """How many events and answers a guild has."""
        async with self._db.acquire() as conn:
            events = await conn.fetchval(
                "SELECT count(*) FROM events WHERE guild_id = $1", guild_id
            )
            answers = await conn.fetchval(
                "SELECT count(*) FROM event_rsvps r JOIN events e ON e.id = r.event_id "
                "WHERE e.guild_id = $1",
                guild_id,
            )
        return {"events": int(events), "event_rsvps": int(answers)}

    async def export_guild(self, guild_id: int) -> dict[str, list[dict[str, Any]]]:
        """A guild's events and everyone's answers, for ``/serverdata export``."""
        async with self._db.acquire() as conn:
            events = await conn.fetch(
                "SELECT id, guild_id, channel_id, host_id, title, description, starts_at, "
                "lead_seconds, status, created_at FROM events WHERE guild_id = $1 "
                "ORDER BY starts_at, id",
                guild_id,
            )
            answers = await conn.fetch(
                "SELECT r.event_id, e.guild_id, r.user_id, r.response, r.guests, r.note, "
                "r.updated_at FROM event_rsvps r JOIN events e ON e.id = r.event_id "
                "WHERE e.guild_id = $1 ORDER BY r.event_id, r.user_id",
                guild_id,
            )
        return {
            "events": [dict(row) for row in events],
            "event_rsvps": [dict(row) for row in answers],
        }

    #: Tables :meth:`export_user` covers (a test compares every store's list with the inventory).
    EXPORTS = frozenset({"events", "event_rsvps"})

    async def export_user(self, user_id: int) -> dict[str, list[dict[str, Any]]]:
        """The events a user hosts and their own answers, for ``/mydata``.

        Other people's answers to an event the user hosts are not included: they are data about
        those people, not about the user.
        """
        async with self._db.acquire() as conn:
            hosted = await conn.fetch(
                "SELECT id, guild_id, channel_id, title, description, starts_at, status, "
                "created_at FROM events WHERE host_id = $1 ORDER BY starts_at, id",
                user_id,
            )
            answers = await conn.fetch(
                "SELECT r.event_id, e.guild_id, r.response, r.guests, r.note, r.updated_at "
                "FROM event_rsvps r JOIN events e ON e.id = r.event_id WHERE r.user_id = $1 "
                "ORDER BY r.event_id",
                user_id,
            )
        return {
            "events": [dict(row) for row in hosted],
            "event_rsvps": [dict(row) for row in answers],
        }

    async def purge_user(self, user_id: int) -> int:
        """Delete a user's answers and the events they host (privacy deletion)."""
        async with self._db.acquire() as conn, conn.transaction():
            answers: str = await conn.execute("DELETE FROM event_rsvps WHERE user_id = $1", user_id)
            hosted = await self._delete_events(conn, _PURGE_HOST, user_id)
        return int(answers.rsplit(" ", 1)[-1]) + hosted

    async def purge_guild(self, guild_id: int) -> int:
        """Delete every event of a guild (their answers go with them) and their jobs."""
        async with self._db.acquire() as conn, conn.transaction():
            return await self._delete_events(conn, _PURGE_GUILD, guild_id)

    @staticmethod
    async def _delete_events(conn: Any, delete_sql: str, value: int) -> int:
        """Delete events first, then the jobs they pointed at *when they were deleted*.

        Deleting an event row waits for a concurrent :meth:`advance` holding it and then returns
        the replacement ``job_id``, so no job is orphaned by a race with a delivery.
        """
        rows = await conn.fetch(delete_sql, value)
        job_ids = [row["job_id"] for row in rows if row["job_id"] is not None]
        if job_ids:
            await conn.execute("DELETE FROM scheduled_jobs WHERE id = ANY($1::bigint[])", job_ids)
        return len(rows)
