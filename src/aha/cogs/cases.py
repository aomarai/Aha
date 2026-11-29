"""Looking at and changing cases: ``/case``, ``/cases``, ``/note``, the user menus and the info
commands (#233).

Case data is for moderators only: anyone holding any moderation permission *in this channel*
(``interaction.permissions``, so it is checked on the server, not just hidden by Discord), and every
reply is private. A note is a case of its own kind: it is never sent to the person and appears only
in the staff mod log. Paging uses a persistent button whose ``custom_id`` carries the whole state
(``aha:cases:<member>:<before>:<owner>:<revoked>:<action>``), so it survives a restart and any pod
can answer; the click checks the clicker and their permission again.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Literal

import discord
from discord import app_commands
from discord.ext import commands

from aha import embeds, modlog, modperms
from aha.bot import AhaBot
from aha.cogs.moderation import (
    InteractionSpeaker,
    Moderation,
    check,
    fetch_target,
    parse_length,
    settings_of,
)
from aha.commands import hybrid_command
from aha.components import require_invoker
from aha.i18n import DEFAULT_LOCALE, locale_of, t
from aha.modcasestore import ACTIONS, REASON_LIMIT, Case, ModCaseStore
from aha.moderation import TIMEOUT_MAX, TIMEOUT_MIN, Sanctions, clip_reason
from aha.replies import edit_message, reply, respond
from aha.textutil import plain

__all__ = ["Cases", "CasesButton", "ReasonModal", "setup"]

log = logging.getLogger(__name__)
audit = logging.getLogger("aha.audit")

#: Cases per page, and the longest reason shown in a list.
PAGE_SIZE = 5
PREVIEW = 100

#: Cases that can be revoked, and how: a warn or note just stops counting; a timeout or a ban also
#: lifts the sanction through the same path as ``/untimeout`` and ``/unban``.
REVOCABLE = frozenset({"warn", "note", "timeout", "ban"})

#: Seconds a member's timeout end may differ from the case's (the case records its own clock).
TIMEOUT_MATCH = 60

#: Top roles listed in ``/userinfo``.
ROLES_SHOWN = 5

Action = Literal[
    "warn",
    "note",
    "timeout",
    "untimeout",
    "kick",
    "softban",
    "ban",
    "unban",
]


def _still_timed_out(member: discord.Member, found: Case) -> bool:
    """Whether the member's running timeout is the one this case recorded.

    Timeout cases are never closed by Discord ending them, so an old case can outlive its timeout
    and a newer timeout can replace it; lifting must touch only the timeout the case describes.
    """
    if member.timed_out_until is None or found.expires_at is None:
        return False
    return abs((member.timed_out_until - found.expires_at).total_seconds()) <= TIMEOUT_MATCH


def summary_line(summary: dict[str, tuple[int, int]], locale: str) -> str:
    """``Warning: 3 (1 active) · Timeout: 1``; ``No cases.`` when there are none."""
    parts = []
    for action in ACTIONS:
        if action in summary:
            total, active = summary[action]
            label = t(f"mod.log.action.{action}", locale)
            parts.append(t("mod.cases.item", locale, label=label, total=total, active=active))
    return " · ".join(parts) if parts else t("mod.cases.none", locale)


def case_line(case: Case, locale: str) -> str:
    """One case in a list: number, action, status, date, moderator and the start of the reason."""
    action = t(f"mod.log.action.{case.action}", locale)
    status = t(f"mod.log.status.{case.status}", locale)
    moderator = f"<@{case.moderator_id}>" if case.moderator_id else t("mod.log.unknown", locale)
    reason = plain(case.reason)
    if len(reason) > PREVIEW:
        reason = reason[: PREVIEW - 1] + "…"
    stamp = f"<t:{int(case.created_at.timestamp())}:d>"
    head = f"**#{case.case_no}** {action} · {status} · {stamp} · {moderator}"
    return f"{head}\n> {reason}" if reason else head


async def page(
    store: ModCaseStore,
    guild_id: int,
    target_id: int,
    before: int | None,
    *,
    include_revoked: bool,
    action: str | None,
    locale: str,
) -> tuple[discord.Embed, int | None]:
    """One page of a member's cases and the number to continue after (``None`` on the last)."""
    found = await store.list_for_target(
        guild_id,
        target_id,
        PAGE_SIZE + 1,
        before,
        action=action,
        include_revoked=include_revoked,
    )
    shown = found[:PAGE_SIZE]
    summary = await store.summary_for_target(guild_id, target_id)
    body = "\n\n".join(case_line(case, locale) for case in shown) or t("mod.cases.none", locale)
    embed = embeds.info(
        summary_line(summary, locale) + "\n\n" + body,
        title=t("mod.cases.title", locale, member=f"<@{target_id}>"),
    )
    more = shown[-1].case_no if len(found) > PAGE_SIZE else None
    return embed, more


class CasesButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=(
        r"aha:cases:(?P<target>\d+):(?P<before>\d+):(?P<owner>\d+):(?P<revoked>[01]):"
        r"(?P<action>[a-z_]*)"
    ),
):
    """The "Older" button: the member, the case number to continue after, who asked, the filters."""

    def __init__(
        self,
        target_id: int,
        before: int,
        owner_id: int,
        *,
        include_revoked: bool,
        action: str = "",
        locale: str = DEFAULT_LOCALE,
    ) -> None:
        super().__init__(
            discord.ui.Button(
                label=t("mod.cases.older", locale),
                custom_id=(
                    f"aha:cases:{target_id}:{before}:{owner_id}:{int(include_revoked)}:{action}"
                ),
            )
        )
        self.target_id = target_id
        self.before = before
        self.owner_id = owner_id
        self.include_revoked = include_revoked
        self.action = action

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction[Any],
        item: discord.ui.Item[Any],
        match: re.Match[str],
        /,
    ) -> CasesButton:
        """Rebuild the button from a ``custom_id`` that matched the template."""
        return cls(
            int(match["target"]),
            int(match["before"]),
            int(match["owner"]),
            include_revoked=match["revoked"] == "1",
            action=match["action"],
        )

    async def interaction_check(self, interaction: discord.Interaction[Any]) -> bool:
        """Only the moderator who asked, and only while they still are one."""
        locale = locale_of(interaction)
        if not await require_invoker(
            interaction, self.owner_id, message=t("mod.cases.not_yours", locale)
        ):
            return False
        if not modperms.is_moderator(interaction.permissions):
            await respond(
                interaction, embed=embeds.error(t("mod.cases.staff_only", locale)), ephemeral=True
            )
            return False
        return True

    async def callback(self, interaction: discord.Interaction[Any]) -> None:
        """Show the next page."""
        locale = locale_of(interaction)
        bot: AhaBot = interaction.client
        if bot.db is None or interaction.guild is None:
            await edit_message(
                interaction, embed=embeds.info(t("mod.unavailable", locale)), view=None
            )
            return
        embed, more = await page(
            ModCaseStore(bot.db),
            interaction.guild.id,
            self.target_id,
            self.before,
            include_revoked=self.include_revoked,
            action=self.action or None,
            locale=locale,
        )
        view = pager(self.target_id, more, self.owner_id, self.include_revoked, self.action, locale)
        await edit_message(interaction, embed=embed, view=view)


def pager(
    target_id: int,
    more: int | None,
    owner_id: int,
    include_revoked: bool,
    action: str,
    locale: str,
) -> discord.ui.View | None:
    """The view with an "Older" button, or ``None`` on the last page."""
    if more is None:
        return None
    view = discord.ui.View(timeout=None)
    view.add_item(
        CasesButton(
            target_id, more, owner_id, include_revoked=include_revoked, action=action, locale=locale
        )
    )
    return view


class ReasonModal(discord.ui.Modal):
    """The form behind the "Warn…" and "Timeout 10 minutes" menus: a reason (and a length)."""

    def __init__(self, action: str, target_id: int, locale: str = DEFAULT_LOCALE) -> None:
        super().__init__(title=t(f"mod.menu.{action}.title", locale), timeout=300)
        # In memory on purpose (docs/components.md, rule 5): it holds only the action and target.
        self.action = action
        self.target_id = target_id
        self.length: discord.ui.TextInput[Any] | None = None
        if action == "timeout":
            self.length = discord.ui.TextInput(default="10m", max_length=10)
            self.add_item(
                discord.ui.Label(text=t("mod.menu.length", locale), component=self.length)
            )
        self.reason: discord.ui.TextInput[Any] = discord.ui.TextInput(
            style=discord.TextStyle.paragraph, max_length=REASON_LIMIT, required=False
        )
        self.add_item(discord.ui.Label(text=t("mod.menu.reason", locale), component=self.reason))

    async def on_submit(self, interaction: discord.Interaction[Any]) -> None:
        """Run the same flow as the command: checks, DM, the action, the case."""
        speaker = InteractionSpeaker(interaction)
        bot: AhaBot = interaction.client
        moderation = bot.get_cog("Moderation")
        guild = interaction.guild
        try:
            await speaker.defer()
            if not isinstance(moderation, Moderation) or guild is None:
                await speaker.say(embeds.info(t("mod.unavailable", speaker.locale)))
                return
            duration = None
            if self.length is not None:
                duration = parse_length(self.length.value, TIMEOUT_MIN, TIMEOUT_MAX)
                if duration is None:
                    message = t("mod.bad_duration", speaker.locale, low=1, high=28)
                    await speaker.say(embeds.error(message))
                    return
            target = await fetch_target(bot, guild, self.target_id)
            if target is None:
                await speaker.say(embeds.error(t("mod.error.not_found", speaker.locale)))
                return
            await moderation.run_action(
                speaker, self.action, target, self.reason.value or "", duration=duration
            )
        except Exception:
            log.exception("A moderation menu failed")
            try:
                await speaker.say(embeds.error(t("mod.error.failed", speaker.locale)))
            except discord.HTTPException:
                log.warning("Could not tell the moderator that the menu failed")


class Cases(commands.Cog):
    """Cases, notes, the user menus and the info commands."""

    def __init__(self, bot: AhaBot) -> None:
        self.bot = bot

        # Plain functions defined here, like ``polls``: discord.py reads their annotations from
        # the function's own module, which a bound method (or a mutation wrapper) cannot give it.
        async def warn(interaction: discord.Interaction[Any], member: discord.Member) -> None:
            await self.menu_warn(interaction, member)

        async def timeout(interaction: discord.Interaction[Any], member: discord.Member) -> None:
            await self.menu_timeout(interaction, member)

        async def view(interaction: discord.Interaction[Any], member: discord.User) -> None:
            await self.menu_cases(interaction, member)

        self._menus = [
            app_commands.ContextMenu(name="Warn…", callback=warn),
            app_commands.ContextMenu(name="Timeout 10 minutes", callback=timeout),
            app_commands.ContextMenu(name="View cases", callback=view),
        ]
        for menu in self._menus:
            menu.guild_only = True
            menu.default_permissions = discord.Permissions(moderate_members=True)

    async def cog_load(self) -> None:
        """Register the user menus (they are not part of the cog's command list)."""
        for menu in self._menus:
            self.bot.tree.add_command(menu)

    async def cog_unload(self) -> None:
        """Take the menus out of the tree again."""
        for menu in self._menus:
            self.bot.tree.remove_command(menu.name, type=menu.type)

    # -- shared -------------------------------------------------------------------------------

    def _store(self) -> ModCaseStore | None:
        return ModCaseStore(self.bot.db) if self.bot.db is not None else None

    async def _staff(self, ctx: commands.Context[commands.Bot]) -> ModCaseStore | None:
        """Defer, then the store if this is a server with a database and a moderator is asking."""
        locale = locale_of(ctx)
        await ctx.defer(ephemeral=True)
        store = self._store()
        if store is None or ctx.guild is None:
            await reply(ctx, embed=embeds.info(t("mod.unavailable", locale)), ephemeral=True)
            return None
        if not modperms.is_moderator(ctx.permissions):
            await reply(ctx, embed=embeds.error(t("mod.cases.staff_only", locale)), ephemeral=True)
            return None
        return store

    async def _show_cases(
        self,
        send: Any,
        store: ModCaseStore,
        guild_id: int,
        target_id: int,
        owner_id: int,
        locale: str,
        *,
        include_revoked: bool,
        action: str | None,
    ) -> None:
        embed, more = await page(
            store,
            guild_id,
            target_id,
            None,
            include_revoked=include_revoked,
            action=action,
            locale=locale,
        )
        view = pager(target_id, more, owner_id, include_revoked, action or "", locale)
        if view is None:
            await send(embed=embed, ephemeral=True)
        else:
            await send(embed=embed, view=view, ephemeral=True)

    # -- commands -----------------------------------------------------------------------------

    @hybrid_command(
        name="case",
        description="Show one moderation case.",
        extras={"category": "Admin"},
    )
    @app_commands.describe(number="The case number.")
    @app_commands.default_permissions(moderate_members=True)
    @commands.guild_only()
    async def case(self, ctx: commands.Context[commands.Bot], number: int) -> None:
        """Moderators only; private."""
        store = await self._staff(ctx)
        if store is None or ctx.guild is None:
            return
        locale = locale_of(ctx)
        found = await store.get(ctx.guild.id, number)
        if found is None:
            await reply(ctx, embed=embeds.error(t("mod.case.unknown", locale)), ephemeral=True)
            return
        embed = modlog.render(found, locale)
        settings = await settings_of(self.bot, ctx.guild.id)
        if found.log_message_id is not None and settings.mod_log_channel_id is not None:
            url = (
                f"https://discord.com/channels/{ctx.guild.id}/"
                f"{settings.mod_log_channel_id}/{found.log_message_id}"
            )
            embed.add_field(
                name=t("mod.case.post", locale),
                value=t("mod.case.post_link", locale, url=url),
                inline=False,
            )
        await reply(ctx, embed=embed, ephemeral=True)

    @hybrid_command(
        name="casereason",
        description="Change the reason of a case (and its mod-log post).",
        extras={"category": "Admin"},
    )
    @app_commands.describe(number="The case number.", text="The new reason.")
    @app_commands.default_permissions(moderate_members=True)
    @commands.guild_only()
    async def casereason(self, ctx: commands.Context[commands.Bot], number: int, text: str) -> None:
        """The case's own moderator, or anyone with Manage Server."""
        store = await self._staff(ctx)
        if store is None or ctx.guild is None:
            return
        locale = locale_of(ctx)
        found = await store.get(ctx.guild.id, number)
        if found is None:
            await reply(ctx, embed=embeds.error(t("mod.case.unknown", locale)), ephemeral=True)
            return
        if found.moderator_id != ctx.author.id and not ctx.permissions.manage_guild:
            await reply(ctx, embed=embeds.error(t("mod.case.not_allowed", locale)), ephemeral=True)
            return
        edited = await store.edit_reason(ctx.guild.id, number, clip_reason(text))
        if edited is None:
            await reply(ctx, embed=embeds.error(t("mod.case.unknown", locale)), ephemeral=True)
            return
        settings = await settings_of(self.bot, ctx.guild.id)
        await modlog.refresh_post(
            edited,
            settings.mod_log_channel_id,
            self.bot.fetch_channel,
            settings.locale or DEFAULT_LOCALE,
        )
        audit.info("Case reason changed", extra={"event": "moderation.reason"})
        await reply(
            ctx,
            embed=embeds.success(t("mod.case.reason_done", locale, number=number)),
            ephemeral=True,
        )

    @hybrid_command(
        name="caserevoke",
        description="Revoke a case; for a timeout or ban this also lifts it.",
        extras={"category": "Admin"},
    )
    @app_commands.describe(
        number="The case number.",
        reason="Why (goes in Discord's audit log when a timeout or ban is lifted).",
    )
    @app_commands.default_permissions(moderate_members=True)
    @commands.guild_only()
    async def caserevoke(
        self, ctx: commands.Context[commands.Bot], number: int, reason: str = ""
    ) -> None:
        """A warning or note stops counting; a timeout or ban is lifted like ``/untimeout``."""
        store = await self._staff(ctx)
        guild = ctx.guild
        if store is None or guild is None or not isinstance(ctx.author, discord.Member):
            return
        locale = locale_of(ctx)
        found = await store.get(guild.id, number)
        if found is None:
            await reply(ctx, embed=embeds.error(t("mod.case.unknown", locale)), ephemeral=True)
            return
        if found.status != "active" or found.action not in REVOCABLE:
            await reply(
                ctx, embed=embeds.error(t("mod.case.cannot_revoke", locale)), ephemeral=True
            )
            return
        if (
            found.action in ("warn", "note")
            and not ctx.permissions.moderate_members
            and found.moderator_id != ctx.author.id
            and not ctx.permissions.manage_guild
        ):
            message = t("mod.case.revoke_not_allowed", locale)
            await reply(ctx, embed=embeds.error(message), ephemeral=True)
            return
        reason = clip_reason(reason)
        warning = ""
        if found.action in ("timeout", "ban") and found.target_id is not None:
            lifted = await self._lift(ctx, store, guild, ctx.author, found, reason, locale)
            if lifted is None:
                return
            warning = lifted
        revoked = await store.revoke_case(guild.id, number)
        if revoked is None:  # ended or revoked by someone else while we were lifting it
            await reply(
                ctx, embed=embeds.error(t("mod.case.cannot_revoke", locale)), ephemeral=True
            )
            return
        settings = await settings_of(self.bot, guild.id)
        await modlog.refresh_post(
            revoked,
            settings.mod_log_channel_id,
            self.bot.fetch_channel,
            settings.locale or DEFAULT_LOCALE,
        )
        audit.info(
            "Case revoked", extra={"event": "moderation.revoked", "moderation": found.action}
        )
        text = t("mod.case.revoked", locale, number=number)
        await reply(ctx, embed=embeds.success((text + " " + warning).strip()), ephemeral=True)

    async def _lift(
        self,
        ctx: commands.Context[commands.Bot],
        store: ModCaseStore,
        guild: discord.Guild,
        actor: discord.Member,
        found: Case,
        reason: str,
        locale: str,
    ) -> str | None:
        """Lift the sanction behind a case; ``""`` or a note on success, ``None`` if refused."""
        assert found.target_id is not None
        lift = "untimeout" if found.action == "timeout" else "unban"
        target: discord.abc.Snowflake | None
        if lift == "unban":
            target = discord.Object(found.target_id)
        else:
            target = await fetch_target(self.bot, guild, found.target_id)
            if not isinstance(target, discord.Member):
                return t("mod.case.already_gone", locale)  # they left: Discord ended it
            if not _still_timed_out(target, found):
                # Ended already, or replaced by a newer timeout: lifting would cut that one short.
                return t("mod.case.already_ended", locale)
        refused = check(guild, actor, ctx.permissions, lift, target)
        if refused is not None:
            message = t(refused.key, locale, permission=refused.detail)
            await reply(ctx, embed=embeds.error(message), ephemeral=True)
            return None
        outcome = await Sanctions(store).perform(
            guild,
            actor,
            target,
            lift,
            reason=reason or t("mod.case.revoke_reason", locale, number=found.case_no),
            locale=locale,
            now=discord.utils.utcnow(),
        )
        if outcome.error == "mod.error.not_found" and lift == "unban":
            return t("mod.case.already_lifted", locale)  # not banned any more: nothing to lift
        if outcome.error is not None:
            await reply(ctx, embed=embeds.error(t(outcome.error, locale)), ephemeral=True)
            return None
        return ""

    @hybrid_command(
        name="cases",
        description="List a member's moderation cases.",
        extras={"category": "Admin"},
    )
    @app_commands.describe(
        member="Whose cases.",
        action="Only this kind of case.",
        include_revoked="Also show revoked cases.",
    )
    @app_commands.default_permissions(moderate_members=True)
    @commands.guild_only()
    async def cases(
        self,
        ctx: commands.Context[commands.Bot],
        member: discord.User,
        action: Action | None = None,
        include_revoked: bool = False,
    ) -> None:
        """Newest first, five at a time; private."""
        store = await self._staff(ctx)
        if store is None or ctx.guild is None:
            return

        async def send(**kwargs: Any) -> None:
            await reply(ctx, **kwargs)

        await self._show_cases(
            send,
            store,
            ctx.guild.id,
            member.id,
            ctx.author.id,
            locale_of(ctx),
            include_revoked=include_revoked,
            action=action,
        )

    @hybrid_command(
        name="note",
        description="Add a private staff note about a member.",
        extras={"category": "Admin"},
    )
    @app_commands.describe(member="Who the note is about.", text="The note.")
    @app_commands.default_permissions(moderate_members=True)
    @commands.guild_only()
    async def note(
        self, ctx: commands.Context[commands.Bot], member: discord.User, text: str
    ) -> None:
        """Never sent to the person; only in the staff mod log."""
        store = await self._staff(ctx)
        guild = ctx.guild
        if store is None or guild is None:
            return
        locale = locale_of(ctx)
        if not ctx.permissions.moderate_members:
            await reply(ctx, embed=embeds.error(t("mod.cases.staff_only", locale)), ephemeral=True)
            return
        opened = await store.open_case(
            guild.id,
            "note",
            target_id=member.id,
            moderator_id=ctx.author.id,
            reason=clip_reason(text),
        )
        assert opened is not None  # no audit entry id, so it cannot be a repeat
        await reply(
            ctx,
            embed=embeds.success(
                t("mod.note.done", locale, number=opened.case_no, target=f"<@{member.id}>")
            ),
            ephemeral=True,
        )

    @hybrid_command(
        name="userinfo",
        description="Show what Discord tells Aha about a member.",
        extras={"category": "Info"},
    )
    @app_commands.describe(member="Who to look at.")
    @commands.guild_only()
    async def userinfo(self, ctx: commands.Context[commands.Bot], member: discord.Member) -> None:
        """From what the command carries (no member lookup); moderators also see a case count."""
        locale = locale_of(ctx)
        fields: list[embeds.Field] = [
            (
                t("userinfo.created", locale),
                f"<t:{int(discord.utils.snowflake_time(member.id).timestamp())}:D>",
                True,
            )
        ]
        if member.joined_at is not None:
            fields.append(
                (t("userinfo.joined", locale), f"<t:{int(member.joined_at.timestamp())}:D>", True)
            )
        roles = [role.mention for role in reversed(member.roles) if not role.is_default()]
        fields.append(
            (
                t("userinfo.roles", locale),
                " ".join(roles[:ROLES_SHOWN]) or t("userinfo.no_roles", locale),
                False,
            )
        )
        if member.timed_out_until is not None:
            fields.append(
                (
                    t("userinfo.timeout", locale),
                    f"<t:{int(member.timed_out_until.timestamp())}:R>",
                    True,
                )
            )
        store = self._store()
        if store is not None and ctx.guild is not None and modperms.is_moderator(ctx.permissions):
            summary = await store.summary_for_target(ctx.guild.id, member.id)
            total = sum(count for count, _ in summary.values())
            active = sum(active for _, active in summary.values())
            fields.append(
                (
                    t("userinfo.cases", locale),
                    t("userinfo.cases_value", locale, total=total, active=active),
                    False,
                )
            )
        embed = embeds.info(f"<@{member.id}>", title=plain(member.display_name), fields=fields)
        embed.set_thumbnail(url=member.display_avatar.url)
        await reply(ctx, embed=embed, ephemeral=True)

    @hybrid_command(
        name="serverinfo",
        description="Show facts about this server.",
        extras={"category": "Info"},
    )
    @commands.guild_only()
    async def serverinfo(self, ctx: commands.Context[commands.Bot]) -> None:
        """Anyone; moderators also see how many AutoMod rules there are."""
        locale = locale_of(ctx)
        guild = ctx.guild
        if guild is None:
            return
        members = guild.member_count
        try:
            counted = await self.bot.fetch_guild(guild.id, with_counts=True)
            members = counted.approximate_member_count or members
        except discord.HTTPException:
            log.warning("Could not read the member count")
        fields: list[embeds.Field] = [
            (t("serverinfo.created", locale), f"<t:{int(guild.created_at.timestamp())}:D>", True),
            (t("serverinfo.members", locale), str(members if members is not None else "?"), True),
            (
                t("serverinfo.boosts", locale),
                t(
                    "serverinfo.boosts_value",
                    locale,
                    count=guild.premium_subscription_count,
                    tier=guild.premium_tier,
                ),
                True,
            ),
            (t("serverinfo.verification", locale), str(guild.verification_level), True),
            (t("serverinfo.roles", locale), str(len(guild.roles)), True),
            (t("serverinfo.channels", locale), str(len(guild.channels)), True),
        ]
        if modperms.is_moderator(ctx.permissions):
            try:
                rules = await guild.fetch_automod_rules()
                fields.append((t("serverinfo.automod", locale), str(len(rules)), True))
            except discord.HTTPException:
                pass  # needs Manage Server; leave it out rather than fail
        await reply(
            ctx, embed=embeds.info("", title=plain(guild.name), fields=fields), ephemeral=True
        )

    # -- user menus ---------------------------------------------------------------------------

    async def _menu_modal(
        self, interaction: discord.Interaction[Any], member: discord.Member, action: str
    ) -> None:
        """Check first (so no one types a reason they cannot use), then open the form."""
        locale = locale_of(interaction)
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            await respond(
                interaction, embed=embeds.info(t("mod.unavailable", locale)), ephemeral=True
            )
            return
        refused = check(guild, interaction.user, interaction.permissions, action, member)
        if refused is not None:
            message = t(refused.key, locale, permission=refused.detail)
            await respond(interaction, embed=embeds.error(message), ephemeral=True)
            return
        await interaction.response.send_modal(ReasonModal(action, member.id, locale))

    async def menu_warn(
        self, interaction: discord.Interaction[Any], member: discord.Member
    ) -> None:
        """Right-click a member: Apps → Warn…"""
        await self._menu_modal(interaction, member, "warn")

    async def menu_timeout(
        self, interaction: discord.Interaction[Any], member: discord.Member
    ) -> None:
        """Right-click a member: Apps → Timeout 10 minutes."""
        await self._menu_modal(interaction, member, "timeout")

    async def menu_cases(self, interaction: discord.Interaction[Any], member: discord.User) -> None:
        """Right-click a member: Apps → View cases."""
        locale = locale_of(interaction)
        store = self._store()
        if store is None or interaction.guild is None:
            await respond(
                interaction, embed=embeds.info(t("mod.unavailable", locale)), ephemeral=True
            )
            return
        if not modperms.is_moderator(interaction.permissions):
            await respond(
                interaction, embed=embeds.error(t("mod.cases.staff_only", locale)), ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        await self._show_cases(
            lambda **kwargs: respond(interaction, **kwargs),
            store,
            interaction.guild.id,
            member.id,
            interaction.user.id,
            locale,
            include_revoked=False,
            action=None,
        )


async def setup(bot: AhaBot) -> None:
    """Add the cog and the persistent paging button."""
    bot.add_dynamic_items(CasesButton)
    await bot.add_cog(Cases(bot))
