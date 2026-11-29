"""Diagnostics and meta commands."""

from __future__ import annotations

import discord
from discord.ext import commands

from aha import embeds
from aha.bot import AhaBot
from aha.botinfo import build_info, format_latency
from aha.commands import hybrid_command
from aha.i18n import locale_of, t
from aha.replies import reply

__all__ = ["PRIVACY_URL", "REPORT_URL", "TERMS_URL", "Meta", "setup"]

#: Where the policy and terms live until they are published somewhere more formal.
PRIVACY_URL = "https://github.com/aomarai/Aha/blob/main/docs/privacy.md"
TERMS_URL = "https://github.com/aomarai/Aha/blob/main/docs/terms.md"

#: Where anyone can report a bug, misuse of the bot, or a security problem (the issue chooser).
REPORT_URL = "https://github.com/aomarai/Aha/issues/new/choose"


class Meta(commands.Cog):
    """Basic bot introspection."""

    def __init__(self, bot: AhaBot) -> None:
        self.bot = bot

    @hybrid_command(
        name="ping", description="Check the bot's WebSocket latency.", extras={"category": "Info"}
    )
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def ping(self, ctx: commands.Context[commands.Bot]) -> None:
        """Reply with the current gateway latency in milliseconds."""
        text = t("ping.latency", locale_of(ctx), latency=format_latency(self.bot.latency))
        try:
            await reply(ctx, embed=embeds.status(text))
        except discord.HTTPException:
            # The channel may lack embed permission; keep the reply alive.
            await reply(ctx, text)

    @hybrid_command(
        name="about",
        description="Show the bot's version, uptime and status.",
        extras={"category": "Info"},
    )
    @commands.cooldown(1, 10, commands.BucketType.user)
    async def about(self, ctx: commands.Context[commands.Bot]) -> None:
        """Reply with the running version, commit, uptime and this process's shards and guilds.

        Static metadata only: no secrets, no guild names, no user data. The guild count covers
        the shards of *this* process; a fleet-wide total needs shared state (#84).
        """
        locale = locale_of(ctx)
        info = build_info()
        shards = ", ".join(str(state.shard_id) for state in self.bot.shard_states())
        fields = [
            (t("about.version", locale), f"v{info.version}"),
            (t("about.commit", locale), info.short_commit),
            (t("about.started", locale), f"<t:{int(self.bot.started_at)}:R>"),
            (t("about.guilds", locale), str(len(self.bot.guilds))),
            (t("about.shards", locale), shards or t("about.none", locale)),
            (t("about.latency", locale), format_latency(self.bot.latency)),
            (t("about.runtime", locale), f"Python {info.python}, discord.py {info.discord_py}"),
        ]
        try:
            await reply(
                ctx,
                embed=embeds.info(
                    f"{t('about.source', locale)}\n{t('about.report', locale, url=REPORT_URL)}",
                    title=t("about.title", locale),
                    fields=[(name, value, True) for name, value in fields],
                ),
            )
        except discord.HTTPException:
            # The channel may lack embed permission; keep the reply alive.
            await reply(ctx, "\n".join(f"{name}: {value}" for name, value in fields))

    @hybrid_command(
        name="privacy",
        description="Show what the bot stores and where the policy is.",
        extras={"category": "Info"},
    )
    @commands.cooldown(1, 10, commands.BucketType.user)
    async def privacy(self, ctx: commands.Context[commands.Bot]) -> None:
        """Summarise the privacy policy and link to it (private to the invoker)."""
        locale = locale_of(ctx)
        text = t("privacy.body", locale, privacy_url=PRIVACY_URL, terms_url=TERMS_URL)
        try:
            await reply(
                ctx, embed=embeds.info(text, title=t("privacy.title", locale)), ephemeral=True
            )
        except discord.HTTPException:
            await reply(ctx, text, ephemeral=True)


async def setup(bot: AhaBot) -> None:
    """Register the cog with the bot (called by ``load_extension``)."""
    await bot.add_cog(Meta(bot))
