"""A server's data: what Aha holds for it, and exporting or deleting it by scope (#228).

``/serverdata`` lets a server's owner or administrators see what is stored for their server and
delete it now, instead of waiting for the 30 days after the bot leaves (#99). The scopes name
features, so an admin can delete the music queue without losing the server's settings; ``all`` is
everything. Each store already knows how to delete a guild (``purge_guild``); this module only
chooses which stores a scope touches and in what order.

Every table with a guild column in :data:`aha.privacy.GUILD_TABLES` must be covered by some scope
(a test fails otherwise), so a new feature cannot hold server data that an admin cannot delete.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from aha.dataexport import Export

__all__ = [
    "REMINDER_KIND",
    "SCOPES",
    "SCOPE_TABLES",
    "GuildStores",
    "count",
    "export",
    "purge",
]

#: ``scheduled_jobs.kind`` of a reminder (``aha.cogs.remind.KIND``; a test keeps them equal).
REMINDER_KIND = "reminder"

#: What an admin can name, ``all`` first.
SCOPES = ("all", "settings", "events", "music", "shows", "reminders", "moderation")

#: The tables (as they are called in counts and exports) each scope covers.
SCOPE_TABLES: dict[str, tuple[str, ...]] = {
    "settings": ("guild_settings",),
    "events": ("events", "event_rsvps"),
    "music": ("voice_queue",),
    "shows": ("show_subscriptions",),
    "reminders": ("scheduled_jobs",),
    "moderation": ("mod_cases", "mod_case_counters", "mod_pending", "mod_escalation_rules"),
    "all": (
        "guild_settings",
        "events",
        "event_rsvps",
        "voice_queue",
        "show_subscriptions",
        "scheduled_jobs",
        "mod_cases",
        "mod_case_counters",
        "mod_pending",
        "mod_escalation_rules",
    ),
}


class _Settings(Protocol):
    async def count_guild(self, guild_id: int) -> int:
        """Settings rows of a guild."""

    async def export_guild(self, guild_id: int) -> dict[str, list[dict[str, Any]]]:
        """A guild's settings."""

    async def delete(self, guild_id: int) -> bool:
        """Delete a guild's settings."""


class _Counted(Protocol):
    async def count_guild(self, guild_id: int) -> int:
        """Rows of a guild."""

    async def export_guild(self, guild_id: int) -> dict[str, list[dict[str, Any]]]:
        """A guild's rows."""

    async def purge_guild(self, guild_id: int) -> int:
        """Delete a guild's rows."""


class _Events(Protocol):
    async def count_guild(self, guild_id: int) -> dict[str, int]:
        """Events and answers of a guild."""

    async def export_guild(self, guild_id: int) -> dict[str, list[dict[str, Any]]]:
        """A guild's events and answers."""

    async def purge_guild(self, guild_id: int) -> int:
        """Delete a guild's events."""


class _Cases(Protocol):
    async def count_guild(self, guild_id: int) -> dict[str, int]:
        """Cases and counters of a guild."""

    async def export_guild(self, guild_id: int) -> dict[str, list[dict[str, Any]]]:
        """A guild's cases and counter."""

    async def purge_guild(self, guild_id: int) -> int:
        """Delete a guild's cases and counter."""


class _Jobs(Protocol):
    async def count_guild(self, guild_id: int, kind: str | None = None) -> int:
        """Jobs of a guild."""

    async def export_guild(self, guild_id: int) -> dict[str, list[dict[str, Any]]]:
        """A guild's jobs (no payloads)."""

    async def purge_guild(self, guild_id: int) -> int:
        """Delete every job of a guild."""

    async def purge_guild_kind(self, guild_id: int, kind: str) -> int:
        """Delete a guild's jobs of one kind."""


@dataclass(frozen=True, slots=True)
class GuildStores:
    """The stores that hold a guild's data."""

    settings: _Settings
    shows: _Counted
    queue: _Counted
    events: _Events
    jobs: _Jobs
    cases: _Cases


async def count(stores: GuildStores, guild_id: int, scope: str) -> dict[str, int]:
    """How many rows of each table ``scope`` would delete (tables with none are left out)."""
    found: dict[str, int] = {}
    if scope in ("all", "settings"):
        found["guild_settings"] = await stores.settings.count_guild(guild_id)
    if scope in ("all", "events"):
        found.update(await stores.events.count_guild(guild_id))
    if scope in ("all", "music"):
        found["voice_queue"] = await stores.queue.count_guild(guild_id)
    if scope in ("all", "shows"):
        found["show_subscriptions"] = await stores.shows.count_guild(guild_id)
    if scope in ("all", "moderation"):
        found.update(await stores.cases.count_guild(guild_id))
    if scope == "reminders":
        found["scheduled_jobs"] = await stores.jobs.count_guild(guild_id, REMINDER_KIND)
    elif scope == "all":
        found["scheduled_jobs"] = await stores.jobs.count_guild(guild_id)
    return {table: rows for table, rows in found.items() if rows}


async def purge(stores: GuildStores, guild_id: int, scope: str) -> int:
    """Delete what ``scope`` covers; return how many rows went.

    Deleting is idempotent, so a retried job is harmless. Jobs go last: purging them can delete
    the very job that is running this, which then could not be retried if an earlier step failed.
    """
    deleted: list[int] = []
    if scope in ("all", "shows"):
        deleted.append(await stores.shows.purge_guild(guild_id))
    if scope in ("all", "music"):
        deleted.append(await stores.queue.purge_guild(guild_id))
    if scope in ("all", "events"):
        deleted.append(await stores.events.purge_guild(guild_id))
    if scope in ("all", "moderation"):
        deleted.append(await stores.cases.purge_guild(guild_id))
    if scope in ("all", "settings"):
        deleted.append(int(await stores.settings.delete(guild_id)))
    if scope == "reminders":
        deleted.append(await stores.jobs.purge_guild_kind(guild_id, REMINDER_KIND))
    elif scope == "all":
        deleted.append(await stores.jobs.purge_guild(guild_id))
    return sum(deleted)


async def export(stores: GuildStores, guild_id: int) -> Export:
    """Every row Aha holds for the guild, by table."""
    tables: dict[str, list[dict[str, Any]]] = {}
    for part in (
        await stores.settings.export_guild(guild_id),
        await stores.events.export_guild(guild_id),
        await stores.queue.export_guild(guild_id),
        await stores.shows.export_guild(guild_id),
        await stores.jobs.export_guild(guild_id),
        await stores.cases.export_guild(guild_id),
    ):
        tables.update(part)
    return Export(tables)
