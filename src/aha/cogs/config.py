"""Per-server settings: ``/config`` shows them, ``/configure`` changes them (#98).

Both need Manage Server, are guild-only and reply ephemerally. The permission check runs on the
server for both the slash and message surfaces (``commands.has_permissions`` runs in ``prepare``),
not only as Discord-side visibility. Every change writes one ``aha.audit`` record naming the
setting (never the value). A server that removes the bot has its settings and jobs deleted after
:data:`PURGE_DELAY`, unless the bot is back by then (#99).
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import discord
from discord import app_commands
from discord.ext import commands

from aha import embeds
from aha.bot import AhaBot
from aha.commands import hybrid_command
from aha.escalation import RulesError, format_rules, parse_rules
from aha.eventstore import EventStore
from aha.guildsettings import PROTECTED_COMMANDS, GuildSettingsCache
from aha.i18n import DEFAULT_LOCALE, locale_of, t
from aha.jobstore import Job, JobStore
from aha.modcasestore import ModCaseStore
from aha.queuestore import QueueStore
from aha.replies import reply, respond
from aha.showstore import ShowStore
from aha.textutil import code

__all__ = ["MOD_RETENTION_MAX", "MOD_RETENTION_MIN", "PURGE_DELAY", "PURGE_KIND", "Config", "setup"]

log = logging.getLogger(__name__)
audit = logging.getLogger("aha.audit")

#: ``scheduled_jobs.kind`` of the delayed deletion of a departed guild's data.
PURGE_KIND = "guild_purge"

#: The range of days a server may keep moderation cases (``guild_settings`` enforces it too).
MOD_RETENTION_MIN = 30

#: Shown in the empty rules form; commands and numbers, so the same in every language.
ESCALATION_EXAMPLE = "3 → timeout 1h\n5 → kick\n7 → ban 7d"

#: The range of days a warning counts as active, and how a value for it is written.
WARN_EXPIRY_MIN = 7
WARN_EXPIRY_MAX = 365
_DAYS = re.compile(r"[0-9]{1,3}d?")
MOD_RETENTION_MAX = 730

#: How long after the bot leaves a guild its data is deleted (kept so a re-invite restores it).
PURGE_DELAY = timedelta(days=30)

_CHANNEL = re.compile(r"(?:<#)?(\d{1,20})>?")


def _span(text: str) -> str:
    """Show ``text`` as inline code."""
    return f"`{code(text)}`"


def utcnow() -> datetime:
    """Return the current time in UTC (a seam for tests)."""
    return datetime.now(UTC)


class EscalationModal(discord.ui.Modal):
    """The rules form: one rule per line; submitting valid rules is the admin's opt-in (#235)."""

    def __init__(self, guild_id: int, current: str, locale: str = DEFAULT_LOCALE) -> None:
        super().__init__(title=t("config.esc.title", locale), timeout=600)
        # In memory on purpose (docs/components.md, rule 5): it holds only the server id.
        self.guild_id = guild_id
        self.rules: discord.ui.TextInput[Any] = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            default=current or None,
            placeholder=ESCALATION_EXAMPLE,
            max_length=300,
            required=False,
        )
        self.add_item(discord.ui.Label(text=t("config.esc.label", locale), component=self.rules))

    async def on_submit(self, interaction: discord.Interaction[Any]) -> None:
        """Validate, store, and show back what will happen (empty text switches it off)."""
        locale = locale_of(interaction)
        bot: AhaBot = interaction.client
        if (
            bot.db is None
            or interaction.guild is None
            or interaction.guild.id != self.guild_id
            or not interaction.permissions.manage_guild
        ):
            await respond(
                interaction, embed=embeds.error(t("config.unavailable", locale)), ephemeral=True
            )
            return
        try:
            rules = parse_rules(self.rules.value or "")
        except RulesError as error:
            message = t(error.key, locale, line=error.line)
            await respond(interaction, embed=embeds.error(message), ephemeral=True)
            return
        await ModCaseStore(bot.db).set_escalation(self.guild_id, rules)
        audit.info(
            "Escalation rules changed", extra={"event": "config.escalation", "rules": len(rules)}
        )
        if not rules:
            await respond(
                interaction, embed=embeds.success(t("config.esc.off", locale)), ephemeral=True
            )
            return
        text = t("config.esc.on", locale, rules=format_rules(rules))
        await respond(interaction, embed=embeds.success(text), ephemeral=True)


class Config(commands.Cog):
    """View and change this server's settings, and clean up after a departed server."""

    def __init__(
        self,
        bot: AhaBot,
        store: JobStore | None = None,
        shows: ShowStore | None = None,
        queue: QueueStore | None = None,
        events: EventStore | None = None,
        cases: ModCaseStore | None = None,
    ) -> None:
        self.bot = bot
        self._jobs = store if store is not None else (JobStore(bot.db) if bot.db else None)
        self._shows = shows if shows is not None else (ShowStore(bot.db) if bot.db else None)
        self._queue = queue if queue is not None else (QueueStore(bot.db) if bot.db else None)
        self._events = events if events is not None else (EventStore(bot.db) if bot.db else None)
        self._cases = cases if cases is not None else (ModCaseStore(bot.db) if bot.db else None)

    def _settings(self) -> GuildSettingsCache | None:
        return self.bot.guild_settings

    @hybrid_command(
        name="config", description="Show this server's settings.", extras={"category": "Admin"}
    )
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @commands.cooldown(1, 5, commands.BucketType.guild)
    async def config(self, ctx: commands.Context[commands.Bot]) -> None:
        """Show the settings in force for this server."""
        locale = locale_of(ctx)
        settings = self._settings()
        if settings is None or ctx.guild is None:
            await reply(ctx, embed=embeds.error(t("config.unavailable", locale)), ephemeral=True)
            return
        current = await settings.get(ctx.guild.id)
        channel = (
            f"<#{current.log_channel_id}>"
            if current.log_channel_id
            else t("config.not_set", locale)
        )
        disabled = ", ".join(_span(name) for name in sorted(current.disabled_commands)) or t(
            "config.none", locale
        )
        summaries = t("config.on" if current.summaries_enabled else "config.off", locale)
        text = t(
            "config.view",
            locale,
            channel=channel,
            disabled=disabled,
            summaries=summaries,
            days=current.mod_retention_days,
            dm=t("config.on" if current.mod_dm else "config.off", locale),
            reasons=t("config.on" if current.mod_require_reason else "config.off", locale),
            modlog=(
                f"<#{current.mod_log_channel_id}>"
                if current.mod_log_channel_id
                else t("config.not_set", locale)
            ),
            capture=t("config.on" if current.mod_capture else "config.off", locale),
            expiry=current.warn_expiry_days,
            escalation=await self._escalation_line(ctx.guild.id, locale),
        )
        await reply(ctx, embed=embeds.info(text), ephemeral=True)

    @hybrid_command(
        name="configure",
        description="Change a server setting.",
        extras={"category": "Admin"},
    )
    @app_commands.describe(
        setting="What to change.",
        value=(
            "A channel (or off), a command for disable/enable, on/off for summaries, "
            "on/off for mod-dm, mod-reasons and mod-capture, a channel (or off) for mod-log, "
            "30 to 730 days for mod-retention, 7 to 365 days for warn-expiry (anything for "
            "escalation, which opens a form)."
        ),
    )
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @commands.cooldown(1, 5, commands.BucketType.guild)
    async def configure(
        self,
        ctx: commands.Context[commands.Bot],
        setting: Literal[
            "log-channel",
            "disable",
            "enable",
            "summaries",
            "mod-retention",
            "mod-dm",
            "mod-reasons",
            "mod-log",
            "mod-capture",
            "warn-expiry",
            "escalation",
        ],
        value: str,
    ) -> None:
        """Change one setting. Only members with Manage Server get this far."""
        locale = locale_of(ctx)
        settings = self._settings()
        if settings is None or ctx.guild is None:
            await reply(ctx, embed=embeds.error(t("config.unavailable", locale)), ephemeral=True)
            return
        guild, by, text = ctx.guild, ctx.author.id, value.strip()
        if setting == "log-channel":
            channel_id = self._parse_channel(guild, text)
            if channel_id is False:
                message = t("config.bad_channel", locale)
                await reply(ctx, embed=embeds.error(message), ephemeral=True)
                return
            await settings.set_log_channel(guild.id, channel_id, by)
            done = t("config.log_cleared" if channel_id is None else "config.log_set", locale)
        elif setting == "summaries":
            answer = text.lower()
            if answer not in ("on", "off"):
                await reply(ctx, embed=embeds.error(t("config.bad_toggle", locale)), ephemeral=True)
                return
            await settings.set_summaries(guild.id, answer == "on", by)
            done = t("config.summaries_on" if answer == "on" else "config.summaries_off", locale)
        elif setting == "mod-log":
            channel_id = self._parse_channel(guild, text)
            if channel_id is False:
                message = t("config.bad_channel", locale)
                await reply(ctx, embed=embeds.error(message), ephemeral=True)
                return
            await settings.set_mod_log_channel(guild.id, channel_id, by)
            done = t("config.modlog_cleared" if channel_id is None else "config.modlog_set", locale)
        elif setting in ("mod-dm", "mod-reasons", "mod-capture"):
            answer = text.lower()
            if answer not in ("on", "off"):
                await reply(ctx, embed=embeds.error(t("config.bad_toggle", locale)), ephemeral=True)
                return
            column = {
                "mod-dm": "mod_dm",
                "mod-reasons": "mod_require_reason",
                "mod-capture": "mod_capture",
            }[setting]
            await settings.set_mod_flag(guild.id, column, answer == "on", by)
            done = t(f"config.{setting}_{answer}", locale)
        elif setting == "warn-expiry":
            days = int(text.lower().removesuffix("d")) if _DAYS.fullmatch(text.lower()) else 0
            if not WARN_EXPIRY_MIN <= days <= WARN_EXPIRY_MAX:
                message = t("config.bad_expiry", locale, low=WARN_EXPIRY_MIN, high=WARN_EXPIRY_MAX)
                await reply(ctx, embed=embeds.error(message), ephemeral=True)
                return
            await settings.set_warn_expiry(guild.id, days, by)
            done = t("config.expiry_set", locale, days=days)
        elif setting == "escalation":
            await self._ask_escalation(ctx, locale)
            return
        elif setting == "mod-retention":
            days = int(text) if text.isascii() and text.isdecimal() and len(text) <= 4 else 0
            if not MOD_RETENTION_MIN <= days <= MOD_RETENTION_MAX:
                message = t(
                    "config.bad_retention", locale, low=MOD_RETENTION_MIN, high=MOD_RETENTION_MAX
                )
                await reply(ctx, embed=embeds.error(message), ephemeral=True)
                return
            await settings.set_mod_retention(guild.id, days, by)
            done = t("config.retention_set", locale, days=days)
        else:
            name = text.lstrip("/").lower()
            if name in PROTECTED_COMMANDS:
                message = t("config.protected", locale, name=_span(name))
                await reply(ctx, embed=embeds.error(message), ephemeral=True)
                return
            if ctx.bot.get_command(name) is None:
                message = t("config.unknown_command", locale, name=_span(name))
                await reply(ctx, embed=embeds.error(message), ephemeral=True)
                return
            if setting == "disable":
                await settings.disable(guild.id, name, by)
                done = t("config.disabled", locale, name=_span(name))
            else:
                await settings.enable(guild.id, name, by)
                done = t("config.enabled", locale, name=_span(name))
        audit.info("Server setting changed", extra={"event": "config.changed", "setting": setting})
        await reply(ctx, embed=embeds.success(done), ephemeral=True)

    async def _escalation_line(self, guild_id: int, locale: str) -> str:
        """``off`` or ``on (3 rules)`` for ``/config``."""
        rules = await self._cases.get_escalation(guild_id) if self._cases is not None else []
        if not rules:
            return t("config.off", locale)
        return t("config.escalation_on", locale, count=len(rules))

    async def _ask_escalation(self, ctx: commands.Context[commands.Bot], locale: str) -> None:
        """Open the rules form (only a slash command can; it must be the first response)."""
        guild, interaction = ctx.guild, ctx.interaction
        if self._cases is None or guild is None or interaction is None:
            await reply(ctx, embed=embeds.error(t("config.unavailable", locale)), ephemeral=True)
            return
        rules = await self._cases.get_escalation(guild.id)
        await interaction.response.send_modal(
            EscalationModal(guild.id, format_rules(rules), locale)
        )

    @staticmethod
    def _parse_channel(guild: discord.Guild, text: str) -> int | Literal[False] | None:
        """A text channel id from a mention or id; ``None`` for ``off``; ``False`` if invalid."""
        if text.lower() == "off":
            return None
        match = _CHANNEL.fullmatch(text)
        if match is None:
            return False
        channel = guild.get_channel(int(match.group(1)))
        return channel.id if isinstance(channel, discord.abc.Messageable) else False

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        """Schedule the deletion of a departed guild's data (kept for a re-invite)."""
        if self._jobs is None:
            return
        await self._jobs.enqueue(PURGE_KIND, utcnow() + PURGE_DELAY, guild_id=guild.id)
        log.info("Left guild %s: its data is scheduled for deletion", guild.id)

    async def purge_guild(self, job: Job) -> None:
        """Delete a departed guild's settings and jobs, unless the bot has rejoined it."""
        guild_id = job.guild_id
        if guild_id is None or self._jobs is None or self.bot.get_guild(guild_id) is not None:
            return
        settings = self._settings()
        if settings is not None:
            await settings.delete(guild_id)
        # Subscriptions first: purging the jobs deletes this very job, which could then not be
        # retried if the subscription purge failed.
        if self._shows is not None:
            await self._shows.purge_guild(guild_id)
        if self._queue is not None:
            await self._queue.purge_guild(guild_id)
        if self._events is not None:
            await self._events.purge_guild(guild_id)
        if self._cases is not None:
            await self._cases.purge_guild(guild_id)
        await self._jobs.purge_guild(guild_id)
        log.info("Deleted the data of departed guild %s", guild_id)


async def setup(bot: AhaBot) -> None:
    """Add the cog and register the purge handler when a scheduler exists."""
    cog = Config(bot)
    await bot.add_cog(cog)
    if bot.scheduler is not None:
        bot.scheduler.register(PURGE_KIND, cog.purge_guild)
