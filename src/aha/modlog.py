"""The mod log (#234): each case as an embed in a staff channel, and native actions as cases.

A case is posted by a ``mod_log_post`` job that the case's own transaction creates (so a recorded
case is never missing from the log, and an action never waits for the post). The job is idempotent:
it skips a case that already has a post and sends with a nonce Discord deduplicates, so a redelivery
cannot post twice. Nothing in a post can ping: every send uses ``AllowedMentions.none()``.

Bans, kicks and timeouts a moderator does in Discord's own interface arrive as audit-log entries
(``GUILD_MODERATION``, not privileged; Discord sends them only while Aha holds View Audit Log).
:func:`capture` turns one into a case; entries Aha made itself are skipped (the command already
opened the case) and a replayed entry opens nothing (the audit entry id is unique per server).
"""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime
from typing import Any

import discord

from aha import embeds
from aha.i18n import t
from aha.jobstore import Job
from aha.modcasestore import REASON_LIMIT, Case, ModCaseStore
from aha.textutil import plain

__all__ = [
    "MODERATION_ACTIONS",
    "capture",
    "format_length",
    "nonce_for",
    "post_case",
    "refresh_post",
    "render",
    "target_of",
]

log = logging.getLogger(__name__)

#: Embed colours: severity from a note to a ban.
_COLOURS = {
    "ban": 0xED4245,
    "softban": 0xED4245,
    "kick": 0xE67E22,
    "timeout": 0xFEE75C,
    "warn": 0xFEE75C,
}


#: The audit-log actions that can be moderation (everything else is ignored before any lookup).
MODERATION_ACTIONS = frozenset(
    {
        discord.AuditLogAction.ban,
        discord.AuditLogAction.unban,
        discord.AuditLogAction.kick,
        discord.AuditLogAction.member_update,
    }
)


def format_length(seconds: int) -> str:
    """``7d``, ``2h 30m``, ``45s``: a length without words, so it needs no translation."""
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    parts = [
        f"{value}{unit}" for value, unit in ((days, "d"), (hours, "h"), (minutes, "m")) if value
    ]
    if secs or not parts:
        parts.append(f"{secs}s")
    return " ".join(parts)


def nonce_for(guild_id: int, case_no: int) -> str:
    """A Discord message nonce (at most 25 characters) that is the same for one case every time."""
    return hashlib.sha256(f"modlog{guild_id}.{case_no}".encode()).hexdigest()[:24]


def render(case: Case, locale: str) -> discord.Embed:
    """The case as an embed: what, to whom, by whom, why, and until when."""
    action = t(f"mod.log.action.{case.action}", locale)
    title = t("mod.log.title", locale, number=case.case_no, action=action)
    if case.duration_s:
        title += f" ({format_length(case.duration_s)})"
    fields: list[embeds.Field] = []
    if case.target_id is not None:
        fields.append(
            (t("mod.log.target", locale), f"<@{case.target_id}> ({case.target_id})", True)
        )
    moderator = f"<@{case.moderator_id}>" if case.moderator_id else t("mod.log.unknown", locale)
    fields.append((t("mod.log.moderator", locale), moderator, True))
    fields.append(
        (t("mod.log.reason", locale), plain(case.reason) or t("mod.log.none", locale), False)
    )
    if case.expires_at is not None:
        fields.append(
            (t("mod.log.until", locale), f"<t:{int(case.expires_at.timestamp())}:R>", True)
        )
    if case.status != "active":
        fields.append(
            (t("mod.log.status", locale), t(f"mod.log.status.{case.status}", locale), True)
        )
    if case.source != "command":
        fields.append(
            (t("mod.log.source", locale), t(f"mod.log.source.{case.source}", locale), True)
        )
    embed = embeds.info("", title=title, fields=fields)
    embed.color = discord.Colour(_COLOURS.get(case.action, 0x5865F2))
    return embed


async def post_case(
    job: Job,
    cases: ModCaseStore,
    log_channel_of: Any,
    fetch_channel: Any,
    locale_of_guild: Any,
) -> None:
    """Run a ``mod_log_post`` job: send the case to the mod log, once.

    ``log_channel_of(guild_id)`` gives the configured channel id (or ``None``), ``fetch_channel`` is
    the bot's REST channel lookup (any pod can run the job) and ``locale_of_guild`` the server's
    language. A missing or forbidden channel is logged and dropped: the case is recorded either way,
    and ``/modsetup`` shows the problem.
    """
    guild_id = job.guild_id
    number = job.payload.get("case_no")
    if guild_id is None or not isinstance(number, int):
        log.warning("Ignoring a malformed mod log job")
        return
    case = await cases.get(guild_id, number)
    if case is None or case.log_message_id is not None:
        return  # forgotten, or already posted by an earlier delivery
    channel_id = await log_channel_of(guild_id)
    if channel_id is None:
        return
    try:
        channel = await fetch_channel(channel_id)
        message = await channel.send(
            embed=render(case, await locale_of_guild(guild_id)),
            allowed_mentions=discord.AllowedMentions.none(),
            nonce=nonce_for(guild_id, number),
        )
    except discord.Forbidden, discord.NotFound:
        log.warning("Could not post a case to the mod log")
        return
    await cases.set_log_message(guild_id, number, message.id)


async def refresh_post(case: Case, channel_id: int | None, fetch_channel: Any, locale: str) -> bool:
    """Redraw a case's mod-log post after an edit; ``True`` if there was one to edit."""
    if case.log_message_id is None or channel_id is None:
        return False
    try:
        channel = await fetch_channel(channel_id)
        await channel.get_partial_message(case.log_message_id).edit(
            embed=render(case, locale), allowed_mentions=discord.AllowedMentions.none()
        )
    except discord.HTTPException, AttributeError:
        # Forbidden, deleted, a server error, or a channel that cannot hold messages: the case is
        # already saved, and a stale post is better than a failed command.
        log.warning("Could not update a case in the mod log")
        return False
    return True


def target_of(entry: discord.AuditLogEntry) -> int | None:
    """The id of the member an audit entry is about."""
    return getattr(entry.target, "id", None)


def _timeout_change(entry: discord.AuditLogEntry) -> tuple[bool, datetime | None]:
    """``(is a timeout change, new end)`` for a member update; the end is ``None`` when lifted."""
    after = getattr(entry.after, "timed_out_until", discord.utils.MISSING)
    if after is discord.utils.MISSING:
        return False, None
    return True, after


async def capture(
    entry: discord.AuditLogEntry,
    cases: ModCaseStore,
    *,
    bot_id: int,
) -> Case | None:
    """Record the case a native audit entry stands for; ``None`` if it is none or a repeat."""
    if entry.user_id == bot_id:
        return None  # Aha did it: the command opened the case
    target = target_of(entry)
    if target is None:
        return None
    action: str
    ends: datetime | None = None
    duration: int | None = None
    if entry.action is discord.AuditLogAction.ban:
        action = "ban"
    elif entry.action is discord.AuditLogAction.unban:
        action = "unban"
    elif entry.action is discord.AuditLogAction.kick:
        action = "kick"
    elif entry.action is discord.AuditLogAction.member_update:
        is_timeout, ends = _timeout_change(entry)
        if not is_timeout:
            return None
        action = "untimeout" if ends is None else "timeout"
        if ends is not None:
            # From the entry's own time, not when it arrived: a late event keeps the real length.
            duration = max(1, int((ends - entry.created_at).total_seconds()))
    else:
        return None
    return await cases.open_case(
        entry.guild.id,
        action,
        target_id=target,
        moderator_id=entry.user_id,
        reason=(entry.reason or "")[:REASON_LIMIT],
        duration_s=duration,
        expires_at=ends,
        source="native",
        audit_entry_id=entry.id,
        close_bans=action in ("ban", "unban"),
    )
