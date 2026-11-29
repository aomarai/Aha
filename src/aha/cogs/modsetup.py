"""``/modsetup``: what Aha can and cannot do for moderation in this server (#230).

A checklist per feature of the permissions Aha holds, whether its role is high enough to act on the
people who matter, and a link that re-authorises Aha with exactly the permissions that are missing.
Nothing is granted silently: the link opens Discord's own consent screen, and an administrator
presses the button there. The command only reads (cached guild, one REST call), so it is safe to
run any time and on any pod.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from aha import embeds, modperms
from aha.bot import AhaBot
from aha.cogs.moderation import settings_of
from aha.commands import hybrid_command
from aha.i18n import locale_of, t
from aha.replies import reply

__all__ = ["ModSetup", "roles_above", "setup"]

log = logging.getLogger(__name__)

#: Longest role list shown; the rest are counted.
MAX_ROLES = 10


def roles_above(
    roles: Sequence[discord.Role], own: discord.Role, counts: dict[int, int]
) -> list[discord.Role]:
    """Roles at or above ``own`` (Aha's highest) that have members, highest first.

    Aha cannot act on a member whose highest role is at or above its own, so a role that ties with
    it counts (Discord breaks a tie by id, and Aha refuses either way). ``own`` itself,
    ``@everyone`` and roles nobody holds are left out.
    """
    return sorted(
        (
            role
            for role in roles
            if not role.is_default()
            and role.id != own.id
            and role.position >= own.position
            and counts.get(role.id, 0) > 0
        ),
        key=lambda role: role.position,
        reverse=True,
    )


class ModSetup(commands.Cog):
    """The moderation diagnostics command."""

    def __init__(self, bot: AhaBot) -> None:
        self.bot = bot

    async def member_counts(self, guild: discord.Guild) -> dict[int, int] | None:
        """How many members hold each role, or ``None`` when Discord will not say."""
        route = discord.http.Route(
            "GET", "/guilds/{guild_id}/roles/member-counts", guild_id=guild.id
        )
        try:
            data: Any = await self.bot.http.request(route)
        except discord.HTTPException:
            log.warning("Could not read role member counts")
            return None
        try:
            return {int(role_id): int(count) for role_id, count in data.items()}
        except AttributeError, TypeError, ValueError:
            log.warning("Unexpected role member counts payload")
            return None

    @hybrid_command(
        name="modsetup",
        description="Check what Aha needs to moderate this server.",
        extras={"category": "Admin"},
    )
    @app_commands.default_permissions(manage_guild=True)
    @commands.guild_only()
    @commands.cooldown(1, 10, commands.BucketType.guild)
    async def modsetup(self, ctx: commands.Context[commands.Bot]) -> None:
        """Manage Server only; the answer is private to the invoker."""
        locale = locale_of(ctx)
        guild = ctx.guild
        me = guild.me if guild is not None else None
        if guild is None or me is None:
            await reply(ctx, embed=embeds.info(t("mod.setup.unavailable", locale)), ephemeral=True)
            return
        if not ctx.permissions.manage_guild:
            await reply(ctx, embed=embeds.error(t("mod.setup.denied", locale)), ephemeral=True)
            return
        await ctx.defer(ephemeral=True)
        held = me.guild_permissions
        missing: list[str] = []
        fields: list[embeds.Field] = []
        for feature, names in modperms.FEATURE_PERMISSIONS.items():
            lines = []
            for name in names:
                ok = getattr(held, name)
                if not ok and name not in missing:
                    missing.append(name)
                lines.append(f"{'✅' if ok else '❌'} {modperms.permission_label(name)}")
            fields.append((t(f"mod.feature.{feature}", locale), "\n".join(lines), True))
        fields.append(await self._hierarchy(guild, me, locale))
        fields.append(await self._modlog(guild, me, locale))
        description = t("mod.setup.intro", locale)
        application_id = self.bot.application_id
        if missing and application_id is not None:
            # Re-authorising replaces the integration role's permissions, so keep the moderation
            # ones Aha has and add the missing; never copy in unrelated ones it merely inherits.
            wanted = modperms.invite_permissions()
            asked = discord.Permissions(modperms.BASE_PERMISSIONS | (held.value & wanted.value))
            asked.update(**dict.fromkeys(missing, True))
            url = modperms.invite_url(application_id, asked, guild_id=guild.id)
            description += "\n\n" + t("mod.setup.grant", locale, url=url)
        elif not missing:
            description += "\n\n" + t("mod.setup.complete", locale)
        await reply(
            ctx,
            embed=embeds.status(description, title=t("mod.setup.title", locale), fields=fields),
            ephemeral=True,
        )

    async def _modlog(self, guild: discord.Guild, me: discord.Member, locale: str) -> embeds.Field:
        """The mod-log field: is a channel set, can Aha post there, who else can read it."""
        name = t("mod.setup.modlog", locale)
        settings = await settings_of(self.bot, guild.id)
        if settings.mod_log_channel_id is None:
            return (name, t("mod.setup.modlog_none", locale), False)
        channel = guild.get_channel(settings.mod_log_channel_id)
        if channel is None:
            return (name, t("mod.setup.modlog_gone", locale), False)
        lines = [t("mod.setup.modlog_set", locale, channel=channel.mention)]
        held = channel.permissions_for(me)
        if not (held.view_channel and held.send_messages and held.embed_links):
            lines.append(t("mod.setup.modlog_cannot_post", locale))
        if channel.permissions_for(guild.default_role).view_channel:
            lines.append(t("mod.setup.modlog_public", locale))
        if not settings.mod_capture:
            lines.append(t("mod.setup.capture_off", locale))
        elif not me.guild_permissions.view_audit_log:
            lines.append(t("mod.setup.capture_needs_audit", locale))
        else:
            lines.append(t("mod.setup.capture_on", locale))
        return (name, "\n".join(lines), False)

    async def _hierarchy(
        self, guild: discord.Guild, me: discord.Member, locale: str
    ) -> embeds.Field:
        """The field that says which roles Aha's own role sits below."""
        name = t("mod.setup.hierarchy", locale)
        counts = await self.member_counts(guild)
        if counts is None:
            return (name, t("mod.setup.hierarchy_unknown", locale), False)
        above = roles_above(guild.roles, me.top_role, counts)
        if not above:
            return (name, t("mod.setup.hierarchy_ok", locale), False)
        shown = "\n".join(f"{role.mention}" for role in above[:MAX_ROLES])
        if len(above) > MAX_ROLES:
            shown += "\n" + t("mod.setup.more", locale, count=len(above) - MAX_ROLES)
        return (
            name,
            t("mod.setup.hierarchy_above", locale, role=me.top_role.mention, roles=shown),
            False,
        )


async def setup(bot: AhaBot) -> None:
    """Add the cog."""
    await bot.add_cog(ModSetup(bot))
