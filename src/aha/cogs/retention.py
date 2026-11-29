"""The daily retention sweep (#224): deletes rows that outlived their retention.

No commands. The cog only wires :class:`aha.retention.RetentionSweep` to the database, the
scheduler and the metrics, and makes sure the daily job exists once the bot is ready.
"""

from __future__ import annotations

import logging

from discord.ext import commands

from aha.bot import AhaBot
from aha.db import Database
from aha.exportstore import ExportStore
from aha.jobstore import JobStore
from aha.modcasestore import ModCaseStore
from aha.retention import KIND, RetentionSweep, Sweepable
from aha.summarize_store import UsageStore

__all__ = ["PendingSweeper", "Retention", "setup", "sweepers"]

log = logging.getLogger(__name__)


class PendingSweeper:
    """Adapts the case store's expired-confirmation sweep to :class:`Sweepable`."""

    def __init__(self, store: ModCaseStore) -> None:
        self._store = store

    async def sweep(self, limit: int) -> int:
        return await self._store.sweep_pending(limit)


def sweepers(db: Database) -> dict[str, Sweepable]:
    """The stores with rows that expire on a clock, by table name.

    A table whose retention in :mod:`aha.datainventory` is ``rolling:*`` and that is swept here
    must be listed; a test compares the two.
    """
    return {
        "summarize_usage": UsageStore(db),
        "data_exports": ExportStore(db),
        "mod_cases": ModCaseStore(db),
        "mod_pending": PendingSweeper(ModCaseStore(db)),
    }


class Retention(commands.Cog):
    """Runs the sweep and keeps its daily job alive."""

    def __init__(self, bot: AhaBot, sweep: RetentionSweep) -> None:
        self.bot = bot
        self.sweep = sweep

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """Queue the first sweep (every pod does; only one row results)."""
        try:
            await self.sweep.ensure_scheduled()
        except Exception:
            # Not worth failing readiness over: the next restart tries again.
            log.exception("Could not schedule the retention sweep")


async def setup(bot: AhaBot) -> None:
    """Add the cog and register the job handler, when there is a database and a scheduler."""
    if bot.db is None or bot.scheduler is None:
        return
    sweep = RetentionSweep(
        JobStore(bot.db),
        sweepers(bot.db),
        lambda table, count: bot.metrics.retention_deleted.labels(table=table).inc(count),
    )
    await bot.add_cog(Retention(bot, sweep))
    bot.scheduler.register(KIND, sweep.run)
