"""``/mydata``: a copy of everything Aha stores about the invoker (#225).

Private to the invoker (ephemeral), works in direct messages and servers, and limited to one export
per hour per person on every pod (:class:`aha.exportstore.ExportStore`). The file is built in memory
and never written to disk or logged; the audit trail records only that the command ran.
"""

from __future__ import annotations

import io
import logging
import time
from datetime import UTC, datetime

import discord
from discord.ext import commands

from aha import embeds
from aha.bot import AhaBot
from aha.commands import hybrid_command
from aha.dataexport import EXPORTERS, collect, render
from aha.exportstore import ExportStore
from aha.i18n import locale_of, t
from aha.replies import reply

__all__ = ["DM_FILE_LIMIT", "FILES_PER_MESSAGE", "INTERVAL", "MyData", "setup"]

log = logging.getLogger(__name__)

#: Seconds between two exports by the same person.
INTERVAL = 3600

#: Attachment size assumed in direct messages (a server's own limit is read from the server).
DM_FILE_LIMIT = 10 * 1024 * 1024

#: Most attachments Discord accepts in one message.
FILES_PER_MESSAGE = 10


def clock() -> float:
    """Unix time in seconds (a seam for tests)."""
    return time.time()


def utcnow() -> datetime:
    """The current time in UTC (a seam for tests)."""
    return datetime.now(UTC)


class MyData(commands.Cog):
    """The data-export command."""

    def __init__(self, bot: AhaBot) -> None:
        self.bot = bot

    @hybrid_command(
        name="mydata",
        description="Get a copy of everything Aha stores about you.",
        extras={"category": "Info"},
    )
    @commands.cooldown(1, 30, commands.BucketType.user)
    async def mydata(self, ctx: commands.Context[commands.Bot]) -> None:
        """Send the invoker a JSON copy of their data, privately."""
        locale = locale_of(ctx)
        db = self.bot.db
        if db is None:
            await reply(ctx, embed=embeds.info(t("mydata.unavailable", locale)), ephemeral=True)
            return
        await ctx.defer(ephemeral=True)
        limits = ExportStore(db)
        wait = await limits.claim(ctx.author.id, INTERVAL)
        if wait is not None:
            when = f"<t:{int(clock()) + wait}:R>"
            message = t("mydata.limited", locale, when=when)
            await reply(ctx, embed=embeds.error(message), ephemeral=True)
            return
        try:
            export = await collect([store(db) for store in EXPORTERS], ctx.author.id)
            limit = ctx.guild.filesize_limit if ctx.guild is not None else DM_FILE_LIMIT
            documents = render(export, utcnow(), limit, user_id=ctx.author.id)
        except Exception:
            # Not the person's fault: give the slot back so they can try again.
            log.exception("Could not build a data export")
            await limits.release(ctx.author.id)
            await reply(ctx, embed=embeds.error(t("mydata.failed", locale)), ephemeral=True)
            return
        files = [
            discord.File(
                io.BytesIO(document),
                filename="aha-mydata.json"
                if len(documents) == 1
                else f"aha-mydata-{number}-of-{len(documents)}.json",
            )
            for number, document in enumerate(documents, start=1)
        ]
        text = t("mydata.summary", locale, rows=export.rows, servers=export.servers)
        try:
            for start in range(0, len(files), FILES_PER_MESSAGE):
                batch = files[start : start + FILES_PER_MESSAGE]
                embed = embeds.success(text) if start == 0 else None
                await reply(ctx, embed=embed, files=batch, ephemeral=True)
        except discord.HTTPException:
            # Discord refused the upload (too large, a network error): the person got nothing
            # useful, so do not make them wait an hour.
            log.exception("Could not send a data export")
            await limits.release(ctx.author.id)
            await reply(ctx, embed=embeds.error(t("mydata.send_failed", locale)), ephemeral=True)


async def setup(bot: AhaBot) -> None:
    """Add the cog."""
    await bot.add_cog(MyData(bot))
