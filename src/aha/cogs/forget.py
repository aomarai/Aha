"""``/forgetme``: delete everything Aha stores about the invoker (#99).

A destructive action, so it takes two steps (docs/components.md rule 3): the command shows what
will be deleted with a confirm button that only the invoker can press and that expires after five
minutes. The button is a persistent ``DynamicItem`` (state in its ``custom_id``), so it keeps
working after a restart and on whichever pod receives the click.
"""

from __future__ import annotations

import hashlib
import re
import time
from datetime import UTC, datetime
from typing import Any

import discord
from discord.ext import commands

from aha import embeds
from aha.bot import AhaBot
from aha.commands import hybrid_command
from aha.components import require_invoker
from aha.eventstore import EventStore
from aha.exportstore import ExportStore
from aha.guildsettings_store import GuildSettingsStore
from aha.i18n import DEFAULT_LOCALE, locale_of, t
from aha.jobstore import JobStore
from aha.modcasestore import ModCaseStore
from aha.privacy import purge_user
from aha.queuestore import QueueStore
from aha.replies import edit_message, reply
from aha.showstore import ShowStore
from aha.summarize_store import UsageStore
from aha.textutil import plain

__all__ = ["CONFIRM_WINDOW", "Forget", "ForgetButton", "setup"]

#: Seconds the confirm button stays valid.
CONFIRM_WINDOW = 300


#: Most temporary bans listed in the warning (the rest are counted), so it fits one embed.
MAX_LISTED_BANS = 15


def fingerprint(bans: list[tuple[int, datetime]]) -> str:
    """Eight hex digits that change when the set of running temporary bans changes."""
    text = ",".join(f"{guild}:{int(ends.timestamp())}" for guild, ends in sorted(bans))
    return hashlib.sha256(text.encode()).hexdigest()[:8]


def now() -> float:
    """Unix time in seconds (a seam for tests)."""
    return time.time()


class ForgetButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=r"aha:forget:(?P<owner>\d+):(?P<expires>\d+)(?::(?P<bans>[0-9a-f]{8}))?",
):
    """The confirm button: ``aha:forget:<owner id>:<expiry, unix seconds>[:<bans>]``.

    ``bans`` fingerprints the temporary bans the warning listed, so a ban placed after the person
    read it is not deleted unseen: the click asks them to run ``/forgetme`` again.
    """

    def __init__(
        self, owner_id: int, expires: int, locale: str = DEFAULT_LOCALE, bans: str | None = None
    ) -> None:
        super().__init__(
            discord.ui.Button(
                label=t("forget.button", locale),
                style=discord.ButtonStyle.danger,
                custom_id=f"aha:forget:{owner_id}:{expires}" + (f":{bans}" if bans else ""),
            )
        )
        self.owner_id = owner_id
        self.expires = expires
        self.bans = bans

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction[Any],
        item: discord.ui.Item[Any],
        match: re.Match[str],
        /,
    ) -> ForgetButton:
        """Rebuild the button from a ``custom_id`` that matched the template."""
        return cls(int(match["owner"]), int(match["expires"]), bans=match["bans"])

    async def interaction_check(self, interaction: discord.Interaction[Any]) -> bool:
        """Only the person asking to be forgotten may confirm."""
        return await require_invoker(
            interaction, self.owner_id, message="This confirmation isn't yours."
        )

    async def callback(self, interaction: discord.Interaction[Any]) -> None:
        """Delete the invoker's data, unless the confirmation expired."""
        locale = locale_of(interaction)
        if now() > self.expires:
            message = t("forget.expired", locale)
            await edit_message(interaction, embed=embeds.error(message), view=None)
            return
        bot: AhaBot = interaction.client
        if bot.db is None:
            await edit_message(
                interaction, embed=embeds.info(t("forget.unavailable", locale)), view=None
            )
            return
        if self.bans is not None:
            current = fingerprint(
                await ModCaseStore(bot.db).active_temporary_bans(self.owner_id, datetime.now(UTC))
            )
            if current != self.bans:
                message = t("forget.bans_changed", locale)
                await edit_message(interaction, embed=embeds.error(message), view=None)
                return
        result = await purge_user(
            JobStore(bot.db),
            GuildSettingsStore(bot.db),
            UsageStore(bot.db),
            ShowStore(bot.db),
            QueueStore(bot.db),
            EventStore(bot.db),
            ExportStore(bot.db),
            ModCaseStore(bot.db),
            self.owner_id,
        )
        text = t(
            "forget.done",
            locale,
            jobs=result.jobs,
            shows=result.shows,
            tracks=result.tracks,
            events=result.events,
            settings=result.settings,
            cases=result.cases,
        )
        await edit_message(interaction, embed=embeds.success(text), view=None)


class Forget(commands.Cog):
    """The data-deletion command."""

    def __init__(self, bot: AhaBot) -> None:
        self.bot = bot

    def _ban_line(self, guild_id: int, ends: datetime, locale: str) -> str:
        """``- Server: would have ended <t:...:R>`` for one active temporary ban."""
        guild = self.bot.get_guild(guild_id)
        name = plain(guild.name) if guild is not None else t("forget.bans_unknown", locale)
        return t("forget.ban_line", locale, server=name, when=f"<t:{int(ends.timestamp())}:R>")

    @hybrid_command(
        name="forgetme",
        description="Delete everything Aha stores about you.",
        extras={"category": "Info"},
    )
    @commands.cooldown(1, 30, commands.BucketType.user)
    async def forgetme(self, ctx: commands.Context[commands.Bot]) -> None:
        """Explain what will be deleted and ask for confirmation (private to the invoker)."""
        locale = locale_of(ctx)
        if self.bot.db is None:
            message = t("forget.unavailable", locale)
            await reply(ctx, embed=embeds.info(message), ephemeral=True)
            return
        text = t("forget.confirm", locale)
        bans = await ModCaseStore(self.bot.db).active_temporary_bans(
            ctx.author.id, datetime.now(UTC)
        )
        if bans:
            lines = "\n".join(
                self._ban_line(guild_id, ends, locale) for guild_id, ends in bans[:MAX_LISTED_BANS]
            )
            if len(bans) > MAX_LISTED_BANS:
                lines += "\n" + t("forget.bans_more", locale, count=len(bans) - MAX_LISTED_BANS)
            text += "\n\n" + t("forget.bans", locale, count=len(bans), bans=lines)
        view = discord.ui.View(timeout=None)
        fingerprinted = fingerprint(bans) if bans else None
        view.add_item(
            ForgetButton(ctx.author.id, int(now()) + CONFIRM_WINDOW, locale, bans=fingerprinted)
        )
        await reply(
            ctx,
            embed=embeds.error(text, title=t("forget.title", locale)),
            view=view,
            ephemeral=True,
        )


async def setup(bot: AhaBot) -> None:
    """Add the cog and register the persistent confirm button."""
    bot.add_dynamic_items(ForgetButton)
    await bot.add_cog(Forget(bot))
