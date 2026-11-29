"""The moderation commands: ``/warn``, ``/timeout``, ``/untimeout``, ``/kick``, ``/ban``,
``/softban`` and ``/unban`` (#232).

Every invocation defers privately first (REST calls can outlast Discord's three seconds), then
runs :func:`aha.modperms.check_action` on the invoker, because Discord checks role hierarchy for the
bot only. Kick, ban and softban ask for confirmation: the request waits in ``mod_pending`` under a
nonce (the reason does not fit in a ``custom_id``), the button is a persistent ``DynamicItem`` that
only the moderator can press, and the click checks everything again with fresh data, because roles
may have changed in the meantime. :class:`aha.moderation.Sanctions` does the work.
"""

from __future__ import annotations

import contextlib
import logging
import re
import time
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any, Protocol

import discord
from discord import app_commands
from discord.ext import commands

from aha import embeds, modperms
from aha.bot import AhaBot
from aha.commands import hybrid_command
from aha.components import require_invoker
from aha.db import Database
from aha.durations import DurationError, parse_duration
from aha.guildsettings_store import GuildSettings
from aha.i18n import DEFAULT_LOCALE, locale_of, t
from aha.jobstore import Job
from aha.modcasestore import PENDING_WINDOW, Case, ModCaseStore
from aha.moderation import (
    BAN_MAX,
    DESTRUCTIVE,
    TIMEOUT_MAX,
    TIMEOUT_MIN,
    UNBAN_KIND,
    Escalation,
    Outcome,
    Sanctions,
    clip_reason,
    party_of,
)
from aha.replies import reply, respond
from aha.textutil import plain

__all__ = [
    "ConfirmButton",
    "CtxSpeaker",
    "InteractionSpeaker",
    "Moderation",
    "Speaker",
    "setup",
]

log = logging.getLogger(__name__)
audit = logging.getLogger("aha.audit")

#: Discord shows at most this many autocomplete choices.
MAX_CHOICES = 25

#: How long a server's ban list is reused for autocomplete, and for how many servers.
BAN_CACHE_SECONDS = 15.0
BAN_CACHE_GUILDS = 50


def now() -> float:
    """Unix time in seconds (a seam for tests)."""
    return time.time()


def utcnow() -> datetime:
    """The current time in UTC (a seam for tests)."""
    return datetime.fromtimestamp(now(), UTC)


def parse_length(text: str, low: timedelta, high: timedelta) -> timedelta | None:
    """``text`` as a length of time within ``low`` and ``high``, or ``None``."""
    try:
        length = parse_duration(text)
    except DurationError:
        return None
    return length if low <= length <= high else None


def summary(outcome: Outcome, action: str, target: int, locale: str) -> discord.Embed:
    """The moderator's answer: the case and what the person was told, or why nothing happened."""
    if outcome.error is not None:
        message = t(outcome.error, locale)
        if outcome.dm == "delivered":  # the message went out before Discord refused
            message += " " + t("mod.dm_sent_anyway", locale)
        return embeds.error(message)
    text = t(f"mod.done.{action}", locale, target=f"<@{target}>")
    if outcome.case is not None:
        text = t("mod.done.case", locale, number=outcome.case.case_no, what=text)
    if outcome.dm != "none":
        text += " " + t(f"mod.dm_{outcome.dm}", locale)
    if outcome.warning is not None:
        return embeds.warning(text + "\n" + t(outcome.warning, locale))
    return embeds.success(text)


class ConfirmButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=(
        r"aha:mod:confirm:(?P<action>kick|ban|softban):(?P<target>\d+):(?P<actor>\d+)"
        r":(?P<expires>\d+):(?P<nonce>[0-9a-f]{16})"
    ),
):
    """``aha:mod:confirm:<action>:<target>:<moderator>:<expiry>:<nonce>``; the rest is stored."""

    def __init__(
        self,
        action: str,
        target_id: int,
        actor_id: int,
        expires: int,
        nonce: str,
        locale: str = DEFAULT_LOCALE,
    ) -> None:
        super().__init__(
            discord.ui.Button(
                label=t("mod.confirm.button", locale),
                style=discord.ButtonStyle.danger,
                custom_id=f"aha:mod:confirm:{action}:{target_id}:{actor_id}:{expires}:{nonce}",
            )
        )
        self.action = action
        self.target_id = target_id
        self.actor_id = actor_id
        self.expires = expires
        self.nonce = nonce

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction[Any],
        item: discord.ui.Item[Any],
        match: re.Match[str],
        /,
    ) -> ConfirmButton:
        """Rebuild the button from a ``custom_id`` that matched the template."""
        return cls(
            match["action"],
            int(match["target"]),
            int(match["actor"]),
            int(match["expires"]),
            match["nonce"],
        )

    async def interaction_check(self, interaction: discord.Interaction[Any]) -> bool:
        """Only the moderator who asked may confirm."""
        return await require_invoker(
            interaction, self.actor_id, message=t("mod.not_yours", locale_of(interaction))
        )

    async def callback(self, interaction: discord.Interaction[Any]) -> None:
        """Check everything again with fresh data, then carry the sanction out."""
        locale = locale_of(interaction)
        await interaction.response.defer()
        bot: AhaBot = interaction.client
        guild = interaction.guild

        async def say(embed: discord.Embed) -> None:
            await interaction.edit_original_response(embed=embed, view=None)

        if bot.db is None or guild is None or not isinstance(interaction.user, discord.Member):
            await say(embeds.error(t("mod.unavailable", locale)))
            return
        cases = ModCaseStore(bot.db)
        pending = None
        if now() <= self.expires:
            pending = await cases.take_pending(self.nonce, guild.id, self.actor_id, utcnow())
        if pending is None or pending.target_id != self.target_id or pending.action != self.action:
            # Edit nothing: a double click's second press must not overwrite the first one's answer.
            await interaction.followup.send(
                embed=embeds.error(t("mod.expired", locale)), ephemeral=True
            )
            return
        target = await fetch_target(bot, guild, pending.target_id)
        if target is None:
            await say(embeds.error(t("mod.error.not_found", locale)))
            return
        refused = check(guild, interaction.user, interaction.permissions, pending.action, target)
        if refused is not None:
            await say(embeds.error(t(refused.key, locale, permission=refused.detail)))
            return
        settings = await settings_of(bot, guild.id)
        duration = timedelta(seconds=pending.duration_s) if pending.duration_s else None
        outcome = await Sanctions(cases).perform(
            guild,
            interaction.user,
            target,
            pending.action,
            reason=pending.reason,
            locale=locale,
            now=utcnow(),
            duration=duration,
            delete_seconds=pending.delete_seconds,
            dm_enabled=settings.mod_dm,
        )
        audit.info(
            "Moderation action taken",
            extra={"event": "moderation.action", "moderation": pending.action},
        )
        await say(summary(outcome, pending.action, pending.target_id, locale))


async def settings_of(bot: AhaBot, guild_id: int) -> GuildSettings:
    """The server's settings (defaults when there is no cache)."""
    cache = bot.guild_settings
    return await cache.get(guild_id) if cache is not None else GuildSettings(guild_id)


async def fetch_target(
    bot: AhaBot, guild: discord.Guild, user_id: int
) -> discord.Member | discord.User | None:
    """The member (fresh roles) or else the user; ``None`` when no such account exists.

    There is no member cache, so this asks Discord; a person who left is still a user a moderator
    may ban.
    """
    try:
        return await guild.fetch_member(user_id)
    except discord.NotFound:
        pass
    try:
        return await bot.fetch_user(user_id)
    except discord.NotFound:
        return None


def check(
    guild: discord.Guild,
    actor: discord.Member,
    permissions: discord.Permissions,
    action: str,
    target: discord.abc.Snowflake,
) -> modperms.Refused | None:
    """:func:`aha.modperms.check_action` for these objects; the refusal, or ``None``."""
    me = guild.me
    result = modperms.check_action(
        action,
        permissions,
        party_of(actor),
        party_of(target) if isinstance(target, discord.Member) else modperms.Party(target.id, None),
        party_of(me),
        me.guild_permissions,
        guild.owner_id,
    )
    return result if isinstance(result, modperms.Refused) else None


class Speaker(Protocol):
    """Who is asking, and how to answer them privately: a command, or a modal being submitted."""

    guild: discord.Guild | None
    author: discord.User | discord.Member
    permissions: discord.Permissions
    locale: str

    async def defer(self) -> None:
        """Acknowledge at once (REST calls can outlast Discord's three seconds)."""

    async def say(self, embed: discord.Embed, *, view: discord.ui.View | None = None) -> None:
        """Answer privately."""


class CtxSpeaker:
    """A slash or text command."""

    def __init__(self, ctx: commands.Context[commands.Bot]) -> None:
        self._ctx = ctx
        self.guild = ctx.guild
        self.author = ctx.author
        self.permissions = ctx.permissions
        self.locale = locale_of(ctx)

    async def defer(self) -> None:
        await self._ctx.defer(ephemeral=True)

    async def say(self, embed: discord.Embed, *, view: discord.ui.View | None = None) -> None:
        if view is None:
            await reply(self._ctx, embed=embed, ephemeral=True)
        else:
            await reply(self._ctx, embed=embed, view=view, ephemeral=True)


class InteractionSpeaker:
    """A modal or menu interaction (a user context menu, a submitted form)."""

    def __init__(self, interaction: discord.Interaction[Any]) -> None:
        self._interaction = interaction
        self.guild = interaction.guild
        self.author = interaction.user
        self.permissions = interaction.permissions
        self.locale = locale_of(interaction)

    async def defer(self) -> None:
        if not self._interaction.response.is_done():  # a form may already have answered
            await self._interaction.response.defer(ephemeral=True, thinking=True)

    async def say(self, embed: discord.Embed, *, view: discord.ui.View | None = None) -> None:
        if view is None:
            await respond(self._interaction, embed=embed, ephemeral=True)
        else:
            await respond(self._interaction, embed=embed, view=view, ephemeral=True)


class Moderation(commands.Cog):
    """Warn, time out, kick, ban, softban and unban."""

    def __init__(self, bot: AhaBot) -> None:
        self.bot = bot
        self._ban_cache: dict[int, tuple[float, list[tuple[int, str]]]] = {}

    # -- shared flow --------------------------------------------------------------------------

    async def _begin(
        self,
        ctx: Speaker,
        action: str,
        target: discord.abc.Snowflake,
        reason: str,
    ) -> tuple[GuildSettings, discord.abc.Snowflake, discord.Guild, Database] | None:
        """Defer, then refuse (privately) what may not happen; the settings and target if it may.

        A prefix command resolves a ``User`` even for a member, so a member is fetched here (the
        slash command already delivers one) and the role rules see the real roles.
        """
        locale = ctx.locale
        await ctx.defer()
        guild = ctx.guild
        if self.bot.db is None or guild is None or not isinstance(ctx.author, discord.Member):
            await ctx.say(embeds.info(t("mod.unavailable", locale)))
            return None
        settings = await settings_of(self.bot, guild.id)
        if action in DESTRUCTIVE and settings.mod_require_reason and not reason:
            await ctx.say(embeds.error(t("mod.reason_required", locale)))
            return None
        if isinstance(target, discord.User):
            with contextlib.suppress(discord.NotFound):
                target = await guild.fetch_member(target.id)
        refused = check(guild, ctx.author, ctx.permissions, action, target)
        if refused is not None:
            message = t(refused.key, locale, permission=refused.detail)
            await ctx.say(embeds.error(message))
            return None
        return settings, target, guild, self.bot.db

    async def run_action(
        self,
        ctx: Speaker,
        action: str,
        target: discord.abc.Snowflake,
        reason: str,
        *,
        duration: timedelta | None = None,
        delete_seconds: int = 0,
    ) -> None:
        """Check, then either ask for confirmation or act at once."""
        reason = clip_reason(reason)
        begun = await self._begin(ctx, action, target, reason)
        if begun is None:
            return
        settings, target, guild, database = begun
        locale = ctx.locale
        cases = ModCaseStore(database)
        if action in DESTRUCTIVE:
            nonce = await cases.create_pending(
                guild.id,
                ctx.author.id,
                target.id,
                action,
                reason=reason,
                duration_s=int(duration.total_seconds()) if duration is not None else None,
                delete_seconds=delete_seconds,
                expires_at=utcnow() + PENDING_WINDOW,
            )
            view = discord.ui.View(timeout=None)
            expires = int(now() + PENDING_WINDOW.total_seconds())
            view.add_item(ConfirmButton(action, target.id, ctx.author.id, expires, nonce, locale))
            text = t(f"mod.confirm.{action}", locale, target=f"<@{target.id}>")
            if reason:
                text += "\n" + t("mod.dm.reason", locale, reason=plain(reason))
            await ctx.say(embeds.warning(text), view=view)
            return
        assert isinstance(ctx.author, discord.Member)
        sanctions = Sanctions(cases)
        outcome = await sanctions.perform(
            guild,
            ctx.author,
            target,
            action,
            reason=reason,
            locale=locale,
            now=utcnow(),
            duration=duration,
            dm_enabled=settings.mod_dm,
            warn_expiry=timedelta(days=settings.warn_expiry_days),
        )
        audit.info(
            "Moderation action taken", extra={"event": "moderation.action", "moderation": action}
        )
        await ctx.say(summary(outcome, action, target.id, locale))
        if outcome.escalation is not None and outcome.case is not None:
            try:
                await self._escalate(
                    ctx, sanctions, guild, target, outcome.case, outcome.escalation, settings.mod_dm
                )
            except Exception:
                # The warning is already recorded and reported; do not turn that into a failure.
                log.exception("An escalation failed")
                await ctx.say(embeds.error(t("mod.error.failed", ctx.locale)))

    async def _escalate(
        self,
        ctx: Speaker,
        sanctions: Sanctions,
        guild: discord.Guild,
        target: discord.abc.Snowflake,
        trigger: Case,
        escalation: Escalation,
        dm_enabled: bool,
    ) -> None:
        """A warning reached a threshold the server's admin set: act, as Aha, if allowed."""
        author = ctx.author
        if not isinstance(target, discord.Member) or not isinstance(author, discord.Member):
            # Left the server since the warning: nothing to act on, but say so in the mod log.
            note = await sanctions.note_escalation(
                guild, target.id, escalation.rule, trigger, "skipped: not_in_server"
            )
            skipped = Outcome(note, "none", warning="mod.warning.escalation_skipped")
            embed = summary(skipped, "note", target.id, ctx.locale)
            embed.title = t("mod.escalation.title", ctx.locale, count=escalation.count)
            await ctx.say(embed)
            return
        outcome = await sanctions.escalate(
            guild,
            author,
            ctx.permissions,
            target,
            trigger,
            escalation,
            locale=ctx.locale,
            now=utcnow(),
            dm_enabled=dm_enabled,
        )
        audit.info(
            "Escalation ran",
            extra={"event": "moderation.escalation", "moderation": escalation.rule.action},
        )
        # A skipped escalation recorded a note, not the action: say what actually happened.
        shown = outcome.case.action if outcome.case is not None else escalation.rule.action
        embed = summary(outcome, shown, target.id, ctx.locale)
        embed.title = t("mod.escalation.title", ctx.locale, count=escalation.count)
        await ctx.say(embed)

    async def _length(
        self,
        ctx: Speaker,
        text: str,
        low: timedelta,
        high: timedelta,
    ) -> timedelta | None:
        """Parse a duration option; explain (privately) when it is out of range."""
        length = parse_length(text, low, high)
        if length is None:
            message = t(
                "mod.bad_duration",
                ctx.locale,
                low=int(low.total_seconds()) // 60,
                high=int(high.total_seconds()) // 86400,
            )
            await ctx.say(embeds.error(message))
        return length

    # -- commands -----------------------------------------------------------------------------

    @hybrid_command(
        name="warn",
        description="Warn a member and record a case.",
        extras={"category": "Admin"},
    )
    @app_commands.describe(
        member="Who to warn.", reason="Why (shown to them and kept in the case)."
    )
    @app_commands.default_permissions(moderate_members=True)
    @commands.guild_only()
    async def warn(
        self, ctx: commands.Context[commands.Bot], member: discord.Member, reason: str = ""
    ) -> None:
        """Only a record and, unless the server turned it off, a message to the member."""
        await self.run_action(CtxSpeaker(ctx), "warn", member, reason)

    @hybrid_command(
        name="timeout",
        description="Time a member out (they cannot talk or react).",
        extras={"category": "Admin"},
    )
    @app_commands.describe(
        member="Who to time out.",
        duration="How long, from 1m to 28d (for example 30m, 2h, 7d).",
        reason="Why.",
    )
    @app_commands.default_permissions(moderate_members=True)
    @commands.guild_only()
    async def timeout(
        self,
        ctx: commands.Context[commands.Bot],
        member: discord.Member,
        duration: str,
        reason: str = "",
    ) -> None:
        """Sets Discord's own timeout; a repeat moves the end and opens a new case."""
        length = await self._length(CtxSpeaker(ctx), duration, TIMEOUT_MIN, TIMEOUT_MAX)
        if length is not None:
            await self.run_action(CtxSpeaker(ctx), "timeout", member, reason, duration=length)

    @hybrid_command(
        name="untimeout",
        description="End a member's timeout.",
        extras={"category": "Admin"},
    )
    @app_commands.describe(member="Whose timeout to end.", reason="Why.")
    @app_commands.default_permissions(moderate_members=True)
    @commands.guild_only()
    async def untimeout(
        self, ctx: commands.Context[commands.Bot], member: discord.Member, reason: str = ""
    ) -> None:
        """Clears ``communication_disabled_until``."""
        await self.run_action(CtxSpeaker(ctx), "untimeout", member, reason)

    @hybrid_command(
        name="kick",
        description="Remove a member from the server (they can rejoin).",
        extras={"category": "Admin"},
    )
    @app_commands.describe(
        member="Who to kick.", reason="Why (required unless the server allows none)."
    )
    @app_commands.default_permissions(kick_members=True)
    @commands.guild_only()
    async def kick(
        self, ctx: commands.Context[commands.Bot], member: discord.Member, reason: str = ""
    ) -> None:
        """Asks for confirmation first."""
        await self.run_action(CtxSpeaker(ctx), "kick", member, reason)

    @hybrid_command(
        name="ban",
        description="Ban a person, for good or for a while.",
        extras={"category": "Admin"},
    )
    @app_commands.describe(
        user="Who to ban (they need not be in the server).",
        reason="Why (required unless the server allows none).",
        duration="Ban for this long (for example 7d); leave out for a permanent ban.",
        delete_messages="Delete their messages from the last 0 to 7 days.",
    )
    @app_commands.default_permissions(ban_members=True)
    @commands.guild_only()
    async def ban(
        self,
        ctx: commands.Context[commands.Bot],
        user: discord.User,
        reason: str = "",
        duration: str | None = None,
        delete_messages: app_commands.Range[int, 0, 7] = 0,
    ) -> None:
        """Asks for confirmation first. With a duration, a scheduled job lifts it."""
        length = None
        if duration:
            length = await self._length(CtxSpeaker(ctx), duration, TIMEOUT_MIN, BAN_MAX)
            if length is None:
                return
        await self.run_action(
            CtxSpeaker(ctx),
            "ban",
            user,
            reason,
            duration=length,
            delete_seconds=delete_messages * 86400,
        )

    @hybrid_command(
        name="softban",
        description="Ban and at once unban a member, to delete their recent messages.",
        extras={"category": "Admin"},
    )
    @app_commands.describe(
        member="Who to softban.",
        reason="Why (required unless the server allows none).",
        delete_messages="Delete their messages from the last 1 to 7 days (default 1).",
    )
    @app_commands.default_permissions(ban_members=True)
    @commands.guild_only()
    async def softban(
        self,
        ctx: commands.Context[commands.Bot],
        member: discord.Member,
        reason: str = "",
        delete_messages: app_commands.Range[int, 1, 7] = 1,
    ) -> None:
        """Asks for confirmation first."""
        await self.run_action(
            CtxSpeaker(ctx), "softban", member, reason, delete_seconds=delete_messages * 86400
        )

    @hybrid_command(
        name="unban",
        description="Lift a ban.",
        extras={"category": "Admin"},
    )
    @app_commands.describe(user="Who to unban (start typing a name).", reason="Why.")
    @app_commands.default_permissions(ban_members=True)
    @commands.guild_only()
    async def unban(self, ctx: commands.Context[commands.Bot], user: str, reason: str = "") -> None:
        """Closes any active ban case of the person."""
        text = user.strip()
        if not (text.isascii() and text.isdecimal() and 0 < len(text) <= 20 and int(text) > 0):
            await reply(ctx, embed=embeds.error(t("mod.bad_user", locale_of(ctx))), ephemeral=True)
            return
        await self.run_action(CtxSpeaker(ctx), "unban", discord.Object(int(text)), reason)

    @unban.autocomplete("user")
    async def unban_autocomplete(
        self, interaction: discord.Interaction[Any], current: str
    ) -> list[app_commands.Choice[str]]:
        """Banned people whose name or id starts with what was typed."""
        guild = interaction.guild
        if guild is None or not interaction.permissions.ban_members:
            return []
        typed = current.strip().lower()
        bans = await self._banned(guild)
        choices: list[app_commands.Choice[str]] = []
        for user_id, name in bans:
            if typed and not (name.lower().startswith(typed) or str(user_id).startswith(typed)):
                continue
            choices.append(
                app_commands.Choice(name=f"{name} ({user_id})"[:100], value=str(user_id))
            )
            if len(choices) == MAX_CHOICES:
                break
        return choices

    async def _banned(self, guild: discord.Guild) -> list[tuple[int, str]]:
        """``(id, name)`` of the server's bans, cached for a few seconds on this pod.

        Autocomplete asks on every keystroke and Discord allows three seconds, so one REST read
        serves a burst of keystrokes. It is only a speed-up: a stale list costs a missing or extra
        suggestion, never a wrong action (``/unban`` re-reads Discord).
        """
        cached = self._ban_cache.get(guild.id)
        if cached is not None and monotonic() - cached[0] < BAN_CACHE_SECONDS:
            return cached[1]
        try:
            found = [(entry.user.id, entry.user.name) async for entry in guild.bans(limit=1000)]
        except discord.HTTPException:
            return []
        if len(self._ban_cache) >= BAN_CACHE_GUILDS:
            self._ban_cache.pop(next(iter(self._ban_cache)))
        self._ban_cache[guild.id] = (monotonic(), found)
        return found

    # -- temporary bans -----------------------------------------------------------------------

    async def end_ban(self, job: Job) -> None:
        """The ``mod_unban`` job handler (any pod: REST only)."""
        if self.bot.db is None:
            return
        await Sanctions(ModCaseStore(self.bot.db)).end_temporary_ban(job, self.bot.http)


async def setup(bot: AhaBot) -> None:
    """Add the cog, the persistent confirm button and, with a scheduler, the unban handler."""
    bot.add_dynamic_items(ConfirmButton)
    cog = Moderation(bot)
    await bot.add_cog(cog)
    if bot.scheduler is not None:
        bot.scheduler.register(UNBAN_KIND, cog.end_ban)
