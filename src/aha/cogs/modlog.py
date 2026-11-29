"""The mod log: posts each case to the staff channel and records moderation done in Discord (#234).

No commands. The ``mod_log_post`` job handler runs on any pod (it reaches Discord over REST); the
audit-log listener runs on the pod that owns the server's shard and keeps no state of its own.
Capture needs the ``GUILD_MODERATION`` intent (not privileged) and View Audit Log; it is on once a
server has configured a mod log, and ``/configure mod-capture off`` opts out.
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime

import discord
from discord.ext import commands

from aha import modlog
from aha.bot import AhaBot
from aha.cogs.moderation import settings_of
from aha.i18n import DEFAULT_LOCALE
from aha.jobstore import Job
from aha.modcasestore import LOG_KIND, ModCaseStore

__all__ = ["ModLog", "setup"]

log = logging.getLogger(__name__)


def utcnow() -> datetime:
    """The current time in UTC (a seam for tests)."""
    return datetime.fromtimestamp(time.time(), UTC)


class ModLog(commands.Cog):
    """Posts cases to the mod log and captures native moderation."""

    def __init__(self, bot: AhaBot) -> None:
        self.bot = bot

    async def post(self, job: Job) -> None:
        """The ``mod_log_post`` job handler."""
        if self.bot.db is None or job.guild_id is None:
            return

        async def channel_of(guild_id: int) -> int | None:
            return (await settings_of(self.bot, guild_id)).mod_log_channel_id

        async def locale_of_guild(guild_id: int) -> str:
            return (await settings_of(self.bot, guild_id)).locale or DEFAULT_LOCALE

        await modlog.post_case(
            job, ModCaseStore(self.bot.db), channel_of, self.bot.fetch_channel, locale_of_guild
        )

    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry: discord.AuditLogEntry) -> None:
        """Turn a ban, unban, kick or timeout made outside Aha into a case."""
        if self.bot.db is None or self.bot.user is None:
            return
        settings = await settings_of(self.bot, entry.guild.id)
        if settings.mod_log_channel_id is None or not settings.mod_capture:
            return
        try:
            await modlog.capture(
                entry, ModCaseStore(self.bot.db), bot_id=self.bot.user.id, now=utcnow()
            )
        except Exception:
            log.exception("Could not record a native moderation action")


async def setup(bot: AhaBot) -> None:
    """Add the cog and, with a scheduler, the job handler."""
    cog = ModLog(bot)
    await bot.add_cog(cog)
    if bot.scheduler is not None:
        bot.scheduler.register(LOG_KIND, cog.post)
