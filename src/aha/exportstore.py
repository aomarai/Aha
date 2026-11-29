"""The SQL behind the ``/mydata`` rate limit: one export per user per interval, on every pod.

Pure SQL, verified against a real PostgreSQL (tests/test_postgres_integration.py) and excluded
from mutation testing like :mod:`aha.jobstore`.
"""

from __future__ import annotations

from typing import Any

from aha.db import Database

__all__ = ["KEEP_HOURS", "ExportStore"]

#: Hours a row is kept; the limit is far shorter, so a day only has to outlast it.
KEEP_HOURS = 24


class ExportStore:
    """Reads and writes ``data_exports``."""

    #: Tables :meth:`export_user` covers (a test compares every store's list with the inventory).
    EXPORTS = frozenset({"data_exports"})

    def __init__(self, database: Database) -> None:
        self._db = database

    async def claim(self, user_id: int, interval_seconds: int) -> int | None:
        """Take the user's export slot: ``None`` when granted, else the seconds still to wait.

        One atomic statement, so two pods cannot both grant the same user.
        """
        async with self._db.acquire() as conn:
            granted = await conn.fetchval(
                "INSERT INTO data_exports (user_id, last_at) VALUES ($1, now()) "
                "ON CONFLICT (user_id) DO UPDATE SET last_at = now() "
                "WHERE data_exports.last_at <= now() - make_interval(secs => $2) "
                "RETURNING user_id",
                user_id,
                interval_seconds,
            )
            if granted is not None:
                return None
            remaining = await conn.fetchval(
                "SELECT GREATEST(1, CEIL(EXTRACT(EPOCH FROM "
                "last_at + make_interval(secs => $2) - now())))::integer "
                "FROM data_exports WHERE user_id = $1",
                user_id,
                interval_seconds,
            )
        # The row can have been deleted (by /forgetme) between the two statements: free to retry.
        return 1 if remaining is None else int(remaining)

    async def release(self, user_id: int) -> None:
        """Give the slot back, when building the export failed through no fault of the user."""
        async with self._db.acquire() as conn:
            await conn.execute("DELETE FROM data_exports WHERE user_id = $1", user_id)

    async def export_user(self, user_id: int) -> dict[str, list[dict[str, Any]]]:
        """When the user last exported, for ``/mydata`` itself."""
        async with self._db.acquire() as conn:
            rows = await conn.fetch("SELECT last_at FROM data_exports WHERE user_id = $1", user_id)
        return {"data_exports": [dict(row) for row in rows]}

    async def purge_user(self, user_id: int) -> int:
        """Delete the user's row (privacy deletion)."""
        async with self._db.acquire() as conn:
            result: str = await conn.execute("DELETE FROM data_exports WHERE user_id = $1", user_id)
        return int(result.rsplit(" ", 1)[-1])

    async def sweep(self, limit: int) -> int:
        """Delete up to ``limit`` rows older than :data:`KEEP_HOURS`; return how many."""
        async with self._db.acquire() as conn:
            result: str = await conn.execute(
                "DELETE FROM data_exports WHERE ctid IN ("
                "SELECT ctid FROM data_exports "
                "WHERE last_at < now() - make_interval(hours => $1) LIMIT $2)",
                KEEP_HOURS,
                limit,
            )
        return int(result.rsplit(" ", 1)[-1])
