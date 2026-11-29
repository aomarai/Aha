"""The SQL behind per-guild settings (#98): atomic upserts, no read-modify-write races.

Pure SQL, verified against a real PostgreSQL (tests/test_postgres_integration.py) and excluded from
mutation testing for the same reason as :mod:`aha.jobstore`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from aha.db import Database

__all__ = ["MOD_FLAGS", "GuildSettings", "GuildSettingsStore"]

#: The yes/no moderation settings, by column.
MOD_FLAGS = frozenset({"mod_dm", "mod_require_reason", "mod_capture"})


@dataclass(frozen=True, slots=True)
class GuildSettings:
    """A guild's settings. The defaults apply to a guild with no row."""

    guild_id: int
    locale: str | None = None
    disabled_commands: frozenset[str] = field(default_factory=frozenset)
    log_channel_id: int | None = None
    #: Whether ``/summarize`` may send text from this server to the model API (off by default).
    summaries_enabled: bool = False
    #: Days a moderation case is kept (30 to 730).
    mod_retention_days: int = 365
    #: Whether a sanctioned person gets a message saying so (warn, timeout, kick, ban).
    mod_dm: bool = True
    #: Whether kick, ban and softban need a reason.
    mod_require_reason: bool = True
    #: Staff channel where each moderation case is posted, or ``None``.
    mod_log_channel_id: int | None = None
    #: Whether bans, kicks and timeouts made in Discord's own interface become cases too.
    mod_capture: bool = True
    #: Days a warning counts as active (7 to 365).
    warn_expiry_days: int = 90


class GuildSettingsStore:
    """Reads and writes ``guild_settings``."""

    def __init__(self, database: Database) -> None:
        self._db = database

    async def get(self, guild_id: int) -> GuildSettings | None:
        """The guild's row, or ``None`` when it has never changed a setting."""
        async with self._db.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT locale, disabled_commands, log_channel_id, summaries_enabled, "
                "mod_retention_days, mod_dm, mod_require_reason, mod_log_channel_id, mod_capture, "
                "warn_expiry_days "
                "FROM guild_settings "
                "WHERE guild_id = $1",
                guild_id,
            )
        if row is None:
            return None
        return GuildSettings(
            guild_id,
            locale=row["locale"],
            disabled_commands=frozenset(row["disabled_commands"]),
            log_channel_id=row["log_channel_id"],
            summaries_enabled=row["summaries_enabled"],
            mod_retention_days=row["mod_retention_days"],
            mod_dm=row["mod_dm"],
            mod_require_reason=row["mod_require_reason"],
            mod_log_channel_id=row["mod_log_channel_id"],
            mod_capture=row["mod_capture"],
            warn_expiry_days=row["warn_expiry_days"],
        )

    async def set_log_channel(self, guild_id: int, channel_id: int | None, by: int) -> None:
        """Set (or clear with ``None``) the audit log channel."""
        async with self._db.acquire() as conn:
            await conn.execute(
                "INSERT INTO guild_settings (guild_id, log_channel_id, updated_by) "
                "VALUES ($1, $2, $3) ON CONFLICT (guild_id) DO UPDATE "
                "SET log_channel_id = $2, updated_by = $3, updated_at = now()",
                guild_id,
                channel_id,
                by,
            )

    async def set_summaries(self, guild_id: int, enabled: bool, by: int) -> None:
        """Turn ``/summarize`` on or off for the guild."""
        async with self._db.acquire() as conn:
            await conn.execute(
                "INSERT INTO guild_settings (guild_id, summaries_enabled, updated_by) "
                "VALUES ($1, $2, $3) ON CONFLICT (guild_id) DO UPDATE "
                "SET summaries_enabled = $2, updated_by = $3, updated_at = now()",
                guild_id,
                enabled,
                by,
            )

    async def set_mod_retention(self, guild_id: int, days: int, by: int) -> None:
        """Set how many days the server keeps moderation cases (30 to 730)."""
        async with self._db.acquire() as conn:
            await conn.execute(
                "INSERT INTO guild_settings (guild_id, mod_retention_days, updated_by) "
                "VALUES ($1, $2, $3) ON CONFLICT (guild_id) DO UPDATE "
                "SET mod_retention_days = $2, updated_by = $3, updated_at = now()",
                guild_id,
                days,
                by,
            )

    async def set_warn_expiry(self, guild_id: int, days: int, by: int) -> None:
        """Set how many days a warning counts as active (7 to 365)."""
        async with self._db.acquire() as conn:
            await conn.execute(
                "INSERT INTO guild_settings (guild_id, warn_expiry_days, updated_by) "
                "VALUES ($1, $2, $3) ON CONFLICT (guild_id) DO UPDATE "
                "SET warn_expiry_days = $2, updated_by = $3, updated_at = now()",
                guild_id,
                days,
                by,
            )

    async def set_mod_log_channel(self, guild_id: int, channel_id: int | None, by: int) -> None:
        """Set (or clear with ``None``) the channel moderation cases are posted to."""
        async with self._db.acquire() as conn:
            await conn.execute(
                "INSERT INTO guild_settings (guild_id, mod_log_channel_id, updated_by) "
                "VALUES ($1, $2, $3) ON CONFLICT (guild_id) DO UPDATE "
                "SET mod_log_channel_id = $2, updated_by = $3, updated_at = now()",
                guild_id,
                channel_id,
                by,
            )

    async def set_mod_flag(self, guild_id: int, column: str, value: bool, by: int) -> None:
        """Set ``mod_dm`` or ``mod_require_reason`` (the column name is checked, never typed)."""
        if column not in MOD_FLAGS:
            raise ValueError(column)
        async with self._db.acquire() as conn:
            await conn.execute(
                f"INSERT INTO guild_settings (guild_id, {column}, updated_by) "
                f"VALUES ($1, $2, $3) ON CONFLICT (guild_id) DO UPDATE "
                f"SET {column} = $2, updated_by = $3, updated_at = now()",
                guild_id,
                value,
                by,
            )

    async def disable(self, guild_id: int, command: str, by: int) -> None:
        """Add ``command`` to the disabled set (idempotent)."""
        async with self._db.acquire() as conn:
            await conn.execute(
                "INSERT INTO guild_settings (guild_id, disabled_commands, updated_by) "
                "VALUES ($1, ARRAY[$2]::text[], $3) ON CONFLICT (guild_id) DO UPDATE "
                "SET disabled_commands = array_append("
                "array_remove(guild_settings.disabled_commands, $2), $2), "
                "updated_by = $3, updated_at = now()",
                guild_id,
                command,
                by,
            )

    async def enable(self, guild_id: int, command: str, by: int) -> None:
        """Remove ``command`` from the disabled set (idempotent)."""
        async with self._db.acquire() as conn:
            await conn.execute(
                "UPDATE guild_settings SET "
                "disabled_commands = array_remove(disabled_commands, $2), "
                "updated_by = $3, updated_at = now() WHERE guild_id = $1",
                guild_id,
                command,
                by,
            )

    async def anonymise_user(self, user_id: int) -> int:
        """Replace a user's id as "last changed by" with 0; return how many rows were touched."""
        async with self._db.acquire() as conn:
            result: str = await conn.execute(
                "UPDATE guild_settings SET updated_by = 0 WHERE updated_by = $1", user_id
            )
        return int(result.rsplit(" ", 1)[-1])

    async def count_guild(self, guild_id: int) -> int:
        """How many settings rows a guild has (0 or 1)."""
        async with self._db.acquire() as conn:
            value = await conn.fetchval(
                "SELECT count(*) FROM guild_settings WHERE guild_id = $1", guild_id
            )
        return int(value)

    async def export_guild(self, guild_id: int) -> dict[str, list[dict[str, Any]]]:
        """A guild's settings, for ``/serverdata export``."""
        async with self._db.acquire() as conn:
            rows = await conn.fetch(
                "SELECT guild_id, locale, disabled_commands, log_channel_id, summaries_enabled, "
                "mod_retention_days, mod_dm, mod_require_reason, mod_log_channel_id, mod_capture, "
                "warn_expiry_days, updated_at, updated_by "
                "FROM guild_settings "
                "WHERE guild_id = $1",
                guild_id,
            )
        return {"guild_settings": [dict(row) for row in rows]}

    #: Tables :meth:`export_user` covers (a test compares every store's list with the inventory).
    EXPORTS = frozenset({"guild_settings"})

    async def export_user(self, user_id: int) -> dict[str, list[dict[str, Any]]]:
        """The servers whose settings this user changed last, for ``/mydata``."""
        async with self._db.acquire() as conn:
            rows = await conn.fetch(
                "SELECT guild_id, updated_at FROM guild_settings WHERE updated_by = $1 "
                "ORDER BY guild_id",
                user_id,
            )
        return {"guild_settings": [dict(row) for row in rows]}

    async def delete(self, guild_id: int) -> bool:
        """Delete a guild's row; ``True`` when there was one."""
        async with self._db.acquire() as conn:
            result: str = await conn.execute(
                "DELETE FROM guild_settings WHERE guild_id = $1", guild_id
            )
        return result.rsplit(" ", 1)[-1] == "1"
