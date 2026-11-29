"""``/serverdata``: a server's owner or an administrator can export or delete its data (#228).

Both need the server's owner or the Administrator permission: Manage Server is not enough for an
irreversible bulk deletion. The permission is checked on the server from the interaction (not only
as Discord-side visibility), and again when the confirm button is pressed. Deleting takes two steps
(docs/components.md rule 3): the command shows how many rows each table would lose and a button
that only the invoker can press for 60 seconds. The button schedules a ``guild_data_delete`` job,
so a large deletion survives a restart; the audit trail records the scope and the counts, never
the data.
"""

from __future__ import annotations

import io
import logging
import re
import time
from datetime import UTC, datetime
from typing import Any, Literal

import discord
from discord import app_commands
from discord.ext import commands

from aha import embeds, guilddata
from aha.bot import AhaBot
from aha.commands import hybrid_command
from aha.components import require_invoker
from aha.dataexport import render
from aha.eventstore import EventStore
from aha.guilddata import SCOPES, GuildStores
from aha.guildsettings_store import GuildSettingsStore
from aha.i18n import DEFAULT_LOCALE, locale_of, t
from aha.jobstore import Job, JobStore
from aha.modcasestore import ModCaseStore
from aha.queuestore import QueueStore
from aha.replies import edit_message, reply
from aha.showstore import ShowStore

__all__ = [
    "CONFIRM_WINDOW",
    "DELETE_KIND",
    "FILES_PER_MESSAGE",
    "ServerData",
    "ServerDataButton",
    "setup",
]

log = logging.getLogger(__name__)
audit = logging.getLogger("aha.audit")

#: ``scheduled_jobs.kind`` of a requested deletion.
DELETE_KIND = "guild_data_delete"

#: Seconds the confirm button stays valid.
CONFIRM_WINDOW = 60

#: Most attachments Discord accepts in one message.
FILES_PER_MESSAGE = 10


def now() -> float:
    """Unix time in seconds (a seam for tests)."""
    return time.time()


def utcnow() -> datetime:
    """The current time in UTC (a seam for tests)."""
    return datetime.now(UTC)


def stores_for(bot: AhaBot) -> GuildStores | None:
    """The stores on the bot's database, or ``None`` without one."""
    if bot.db is None:
        return None
    return GuildStores(
        settings=GuildSettingsStore(bot.db),
        shows=ShowStore(bot.db),
        queue=QueueStore(bot.db),
        events=EventStore(bot.db),
        jobs=JobStore(bot.db),
        cases=ModCaseStore(bot.db),
    )


def may_manage(permissions: discord.Permissions, owner_id: int | None, user_id: int) -> bool:
    """Only the server's owner or an administrator (Manage Server is not enough)."""
    return user_id == owner_id or permissions.administrator


def describe(counts: dict[str, int], locale: str) -> str:
    """One line per table: ``- events: 3``."""
    return "\n".join(
        f"- {t(f'serverdata.table.{table}', locale)}: {rows}" for table, rows in counts.items()
    )


class ServerDataButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=r"aha:serverdata:del:(?P<guild>\d+):(?P<scope>[a-z]+):(?P<owner>\d+):(?P<expires>\d+)",
):
    """The confirm button: ``aha:serverdata:del:<guild>:<scope>:<invoker>:<expiry>`` (unix time)."""

    def __init__(
        self,
        guild_id: int,
        scope: str,
        owner_id: int,
        expires: int,
        locale: str = DEFAULT_LOCALE,
    ) -> None:
        super().__init__(
            discord.ui.Button(
                label=t("serverdata.button", locale),
                style=discord.ButtonStyle.danger,
                custom_id=f"aha:serverdata:del:{guild_id}:{scope}:{owner_id}:{expires}",
            )
        )
        self.guild_id = guild_id
        self.scope = scope
        self.owner_id = owner_id
        self.expires = expires

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction[Any],
        item: discord.ui.Item[Any],
        match: re.Match[str],
        /,
    ) -> ServerDataButton:
        """Rebuild the button from a ``custom_id`` that matched the template."""
        return cls(int(match["guild"]), match["scope"], int(match["owner"]), int(match["expires"]))

    async def interaction_check(self, interaction: discord.Interaction[Any]) -> bool:
        """Only the person who asked may confirm."""
        return await require_invoker(
            interaction, self.owner_id, message=t("serverdata.not_yours", locale_of(interaction))
        )

    async def callback(self, interaction: discord.Interaction[Any]) -> None:
        """Schedule the deletion, unless it expired, is for another server or is not allowed."""
        locale = locale_of(interaction)
        guild = interaction.guild
        if now() > self.expires:
            message = t("serverdata.expired", locale)
            await edit_message(interaction, embed=embeds.error(message), view=None)
            return
        if (
            guild is None
            or guild.id != self.guild_id
            or self.scope not in SCOPES
            or not may_manage(interaction.permissions, guild.owner_id, interaction.user.id)
        ):
            message = t("serverdata.denied", locale)
            await edit_message(interaction, embed=embeds.error(message), view=None)
            return
        bot: AhaBot = interaction.client
        if bot.db is None:
            message = t("serverdata.unavailable", locale)
            await edit_message(interaction, embed=embeds.info(message), view=None)
            return
        await JobStore(bot.db).enqueue(
            DELETE_KIND, utcnow(), guild_id=self.guild_id, payload={"scope": self.scope}
        )
        audit.info(
            "Server data deletion requested",
            extra={"event": "serverdata.requested", "scope": self.scope},
        )
        message = t("serverdata.scheduled", locale)
        await edit_message(interaction, embed=embeds.success(message), view=None)


class ServerData(commands.Cog):
    """Export and delete a server's data."""

    def __init__(self, bot: AhaBot) -> None:
        self.bot = bot

    @hybrid_command(
        name="serverdata",
        description="Export or delete the data Aha stores for this server.",
        extras={"category": "Admin"},
    )
    @app_commands.describe(
        action="Export a copy, or delete.",
        scope="What to delete: everything, or one feature's data (default: everything).",
    )
    @app_commands.default_permissions(administrator=True)
    @commands.guild_only()
    @commands.cooldown(1, 10, commands.BucketType.user)
    async def serverdata(
        self,
        ctx: commands.Context[commands.Bot],
        action: Literal["export", "delete"],
        scope: Literal[
            "all", "settings", "events", "music", "shows", "reminders", "moderation"
        ] = "all",
    ) -> None:
        """Owner or Administrator only; both actions are private to the invoker."""
        locale = locale_of(ctx)
        guild = ctx.guild
        stores = stores_for(self.bot)
        if guild is None or stores is None:
            await reply(ctx, embed=embeds.info(t("serverdata.unavailable", locale)), ephemeral=True)
            return
        if not may_manage(ctx.permissions, guild.owner_id, ctx.author.id):
            await reply(ctx, embed=embeds.error(t("serverdata.denied", locale)), ephemeral=True)
            return
        if action == "export":
            await self._export(ctx, stores, guild, locale)
        else:
            await self._ask(ctx, stores, guild, scope, locale)

    async def _export(
        self,
        ctx: commands.Context[commands.Bot],
        stores: GuildStores,
        guild: discord.Guild,
        locale: str,
    ) -> None:
        await ctx.defer(ephemeral=True)
        try:
            export = await guilddata.export(stores, guild.id)
            documents = render(export, utcnow(), guild.filesize_limit, guild_id=guild.id)
        except Exception:
            log.exception("Could not build a server data export")
            await reply(ctx, embed=embeds.error(t("serverdata.failed", locale)), ephemeral=True)
            return
        audit.info(
            "Server data exported", extra={"event": "serverdata.exported", "rows": export.rows}
        )
        files = [
            discord.File(
                io.BytesIO(document),
                filename="aha-serverdata.json"
                if len(documents) == 1
                else f"aha-serverdata-{number}-of-{len(documents)}.json",
            )
            for number, document in enumerate(documents, start=1)
        ]
        text = t("serverdata.export", locale, rows=export.rows)
        for start in range(0, len(files), FILES_PER_MESSAGE):
            embed = embeds.success(text) if start == 0 else None
            await reply(
                ctx, embed=embed, files=files[start : start + FILES_PER_MESSAGE], ephemeral=True
            )

    async def _ask(
        self,
        ctx: commands.Context[commands.Bot],
        stores: GuildStores,
        guild: discord.Guild,
        scope: str,
        locale: str,
    ) -> None:
        counts = await guilddata.count(stores, guild.id, scope)
        if not counts:
            await reply(ctx, embed=embeds.info(t("serverdata.nothing", locale)), ephemeral=True)
            return
        view = discord.ui.View(timeout=None)
        view.add_item(
            ServerDataButton(guild.id, scope, ctx.author.id, int(now()) + CONFIRM_WINDOW, locale)
        )
        text = t(
            "serverdata.confirm",
            locale,
            scope=t(f"serverdata.scope.{scope}", locale),
            rows=sum(counts.values()),
            counts=describe(counts, locale),
            seconds=CONFIRM_WINDOW,
        )
        await reply(
            ctx,
            embed=embeds.error(text, title=t("serverdata.title", locale)),
            view=view,
            ephemeral=True,
        )

    async def delete(self, job: Job) -> None:
        """Run a requested deletion (a ``guild_data_delete`` job; idempotent, at-least-once)."""
        stores = stores_for(self.bot)
        scope = job.payload.get("scope")
        if job.guild_id is None or stores is None or scope not in SCOPES:
            log.warning("Ignoring a malformed server data deletion job")
            return
        deleted = await guilddata.purge(stores, job.guild_id, scope)
        cache = self.bot.guild_settings
        if cache is not None and scope in ("all", "settings"):
            await cache.delete(job.guild_id)  # drop this pod's cached copy of the deleted row
        audit.info(
            "Server data deleted",
            extra={"event": "serverdata.deleted", "scope": scope, "rows": deleted},
        )


async def setup(bot: AhaBot) -> None:
    """Add the cog, the persistent confirm button and, with a scheduler, the deletion handler."""
    bot.add_dynamic_items(ServerDataButton)
    cog = ServerData(bot)
    await bot.add_cog(cog)
    if bot.scheduler is not None:
        bot.scheduler.register(DELETE_KIND, cog.delete)
