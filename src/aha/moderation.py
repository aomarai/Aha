"""Carrying out a sanction: the DM, the Discord call, the case and the end of a temporary ban.

The order matters (#232). The person is told **before** a kick or ban, because afterwards they may
share no server with the bot and the message cannot be delivered; the Discord call comes next, with
the moderator named in the audit-log reason; the case is recorded last. A failed call opens no case.
If the case cannot be recorded after the call succeeded the sanction stands, since Discord holds
it, and the moderator is told: a sanction is never rolled back automatically.

A temporary ban owns a ``mod_unban`` job (guild id and the banned person's id, so the person's
``/forgetme`` finds it). It unbans only while the case is still active, so a ban that a moderator
lifted and later re-imposed is not undone by the old job, and only once however often the job is
delivered.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

import discord

from aha import embeds
from aha.i18n import t
from aha.jobstore import Job
from aha.modcasestore import REASON_LIMIT, Case, ModCaseStore
from aha.modperms import Party
from aha.textutil import plain

__all__ = [
    "BAN_MAX",
    "DESTRUCTIVE",
    "DM_ACTIONS",
    "DM_TIMEOUT",
    "TIMEOUT_MAX",
    "TIMEOUT_MIN",
    "UNBAN_KIND",
    "Outcome",
    "Sanctions",
    "audit_reason",
    "clip_reason",
    "party_of",
]

log = logging.getLogger(__name__)

#: ``scheduled_jobs.kind`` of the end of a temporary ban.
UNBAN_KIND = "mod_unban"

#: Actions that ask for confirmation first.
DESTRUCTIVE = frozenset({"kick", "ban", "softban"})

#: Actions that tell the person (when the server has not turned that off).
DM_ACTIONS = frozenset({"warn", "timeout", "kick", "ban"})

#: Seconds to wait for a direct message before giving up (people with closed DMs can be slow).
DM_TIMEOUT = 2.0

#: Discord's limits for a timeout, and ours for a temporary ban.
TIMEOUT_MIN = timedelta(seconds=60)
TIMEOUT_MAX = timedelta(days=28)
BAN_MAX = timedelta(days=365)

Dm = Literal["delivered", "closed", "off", "none"]


def clip_reason(text: str) -> str:
    """A typed reason, trimmed and cut to the length the audit log accepts."""
    return text.strip()[:REASON_LIMIT]


def audit_reason(moderator_name: str, moderator_id: int, reason: str) -> str:
    """``<moderator> (<id>): <reason>`` for ``X-Audit-Log-Reason``, at most 512 characters."""
    return f"{moderator_name} ({moderator_id}): {reason}"[:REASON_LIMIT]


def party_of(member: discord.Member) -> Party:
    """The permission rules' view of a member of the server."""
    return Party(member.id, member.top_role.position, member.guild_permissions.administrator)


@dataclass(frozen=True, slots=True)
class Outcome:
    """What happened when a sanction was carried out."""

    #: The case, or ``None`` when the call failed or the case could not be recorded.
    case: Case | None
    #: ``delivered``, ``closed`` (DMs closed or too slow), ``off`` (the server turned it off) or
    #: ``none`` (this action sends none).
    dm: Dm
    #: Catalogue key of why nothing was done (the call failed), else ``None``.
    error: str | None = None
    #: Catalogue key of something the moderator must know although the action went through.
    warning: str | None = None


class Sanctions:
    """Does what a moderation command asked for, on the bot's own database."""

    def __init__(self, cases: ModCaseStore) -> None:
        self._cases = cases

    async def perform(
        self,
        guild: discord.Guild,
        moderator: discord.Member,
        target: discord.abc.Snowflake,
        action: str,
        *,
        reason: str,
        locale: str,
        now: datetime,
        duration: timedelta | None = None,
        delete_seconds: int = 0,
        dm_enabled: bool = True,
    ) -> Outcome:
        """Tell the person, do ``action`` to ``target``, and record the case."""
        audit = audit_reason(moderator.display_name, moderator.id, reason)
        ends = now + duration if duration is not None else None
        dm: Dm = "none"
        if action in DM_ACTIONS:
            dm = (
                await self._tell(guild, target, action, reason, ends, locale)
                if dm_enabled
                else "off"
            )
        warning: str | None = None
        try:
            warning = await self._act(guild, target, action, audit, duration, delete_seconds)
        except discord.Forbidden:
            return Outcome(None, dm, error="mod.error.forbidden")
        except discord.NotFound:
            return Outcome(None, dm, error="mod.error.not_found")
        except discord.HTTPException:
            log.exception("Discord refused a moderation action")
            return Outcome(None, dm, error="mod.error.failed")
        recorded = "ban" if warning == "mod.warning.softban_stuck" else action
        temporary_ban = recorded == "ban" and duration is not None
        try:
            case = await self._cases.open_case(
                guild.id,
                recorded,
                target_id=target.id,
                moderator_id=moderator.id,
                reason=reason,
                duration_s=int(duration.total_seconds()) if duration is not None else None,
                expires_at=ends,
                job_kind=UNBAN_KIND if temporary_ban else None,
                job_run_at=ends if temporary_ban else None,
                job_user_id=target.id if temporary_ban else None,
            )
            if action == "unban":
                await self._cases.revoke_bans(guild.id, target.id)
        except Exception:
            # The sanction stands (Discord holds it); never undo it because the note failed.
            log.exception(
                "Could not record a case",
                extra={"guild": guild.id, "target": target.id, "moderation": action},
            )
            return Outcome(None, dm, warning="mod.warning.unrecorded")
        return Outcome(case, dm, warning=warning)

    async def _tell(
        self,
        guild: discord.Guild,
        target: discord.abc.Snowflake,
        action: str,
        reason: str,
        ends: datetime | None,
        locale: str,
    ) -> Dm:
        """Send the sanction message; best effort, so a closed or slow DM never stops the action."""
        send: Any = getattr(target, "send", None)
        if send is None:
            return "closed"
        key = "mod.dm.tempban" if action == "ban" and ends is not None else f"mod.dm.{action}"
        text = t(
            key,
            locale,
            server=plain(guild.name),
            until=f"<t:{int(ends.timestamp())}:f>" if ends is not None else "",
        )
        if reason:
            text += "\n" + t("mod.dm.reason", locale, reason=plain(reason))
        try:
            await asyncio.wait_for(
                send(embed=embeds.warning(text), allowed_mentions=discord.AllowedMentions.none()),
                DM_TIMEOUT,
            )
        except discord.HTTPException, TimeoutError:
            return "closed"
        return "delivered"

    @staticmethod
    async def _act(
        guild: discord.Guild,
        target: discord.abc.Snowflake,
        action: str,
        audit: str,
        duration: timedelta | None,
        delete_seconds: int,
    ) -> str | None:
        """The Discord call. Returns a warning key when it went through only in part."""
        if action in ("timeout", "untimeout"):
            assert isinstance(target, discord.Member)
            await target.timeout(duration if action == "timeout" else None, reason=audit)
        elif action == "kick":
            await guild.kick(target, reason=audit)
        elif action in ("ban", "softban"):
            await guild.ban(target, reason=audit, delete_message_seconds=delete_seconds)
            if action == "softban":
                try:
                    await guild.unban(target, reason=audit)
                except discord.HTTPException:
                    log.exception("A softban could not be undone; the person stays banned")
                    return "mod.warning.softban_stuck"
        elif action == "unban":
            await guild.unban(target, reason=audit)
        return None

    async def end_temporary_ban(self, job: Job, http: Any) -> None:
        """Run a ``mod_unban`` job: lift the ban, once, and close its case as expired.

        ``http`` is the bot's REST client: the job may run on a pod that does not hold the server's
        shard, so nothing here may need the gateway cache.
        """
        guild_id = job.guild_id
        number = job.payload.get("case_no")
        if guild_id is None or not isinstance(number, int):
            log.warning("Ignoring a malformed temporary ban job")
            return
        case = await self._cases.get(guild_id, number)
        if (
            case is None
            or case.status != "active"
            or case.job_id != job.id
            or case.target_id is None
        ):
            return  # revoked, forgotten, or already ended by an earlier delivery
        try:
            await http.get_ban(case.target_id, guild_id)
            banned = True
        except discord.NotFound:
            banned = False  # lifted by hand in Discord: nothing to undo
        if banned:
            reason = f"Temporary ban ended (case #{number})"
            with contextlib.suppress(discord.NotFound):  # lifted between the two calls
                await http.unban(case.target_id, guild_id, reason=reason)
        if await self._cases.advance_job(guild_id, number, job.id):
            await self._cases.set_status(guild_id, number, "expired")
