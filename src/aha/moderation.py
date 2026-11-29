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
from aha.modcasestore import REASON_LIMIT, Case, EscalationRule, ModCaseStore
from aha.modperms import Party, Refused, check_action
from aha.textutil import plain

__all__ = [
    "BAN_MAX",
    "DESTRUCTIVE",
    "DM_ACTIONS",
    "DM_TIMEOUT",
    "TIMEOUT_MAX",
    "TIMEOUT_MIN",
    "UNBAN_KIND",
    "Escalation",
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
class Escalation:
    """A warning brought a member to a threshold: the rule that fires and the warnings counted."""

    rule: EscalationRule
    count: int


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
    #: Set when this warning reached an escalation threshold (the caller then escalates).
    escalation: Escalation | None = None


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
        warn_expiry: timedelta | None = None,
        source: str = "command",
    ) -> Outcome:
        """Tell the person, do ``action`` to ``target``, and record the case.

        ``warn_expiry`` is how long a warning counts as active; ``source`` is ``escalation`` when
        Aha acts on a threshold.
        """
        audit = audit_reason(moderator.display_name, moderator.id, reason)
        ends = now + duration if duration is not None else None
        dm: Dm = "none"
        if action in DM_ACTIONS:
            dm = (
                await self._tell(guild, target, action, reason, ends, locale)
                if dm_enabled
                else "off"
            )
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
            if recorded == "warn":
                return await self._warn(guild, moderator, target, reason, dm, now, warn_expiry)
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
                close_bans=recorded in ("ban", "unban"),
                source=source,
            )
        except Exception:
            # The sanction stands (Discord holds it); never undo it because the note failed.
            log.exception(
                "Could not record a case",
                extra={"guild": guild.id, "target": target.id, "moderation": action},
            )
            return Outcome(None, dm, warning="mod.warning.unrecorded")
        return Outcome(case, dm, warning=warning)

    async def _warn(
        self,
        guild: discord.Guild,
        moderator: discord.Member,
        target: discord.abc.Snowflake,
        reason: str,
        dm: Dm,
        now: datetime,
        expiry: timedelta | None,
    ) -> Outcome:
        """Record a warning and see whether it reached an escalation threshold."""
        case, count, rule = await self._cases.open_warning(
            guild.id,
            target.id,
            moderator.id,
            reason,
            now + expiry if expiry is not None else None,
        )
        return Outcome(case, dm, escalation=Escalation(rule, count) if rule else None)

    async def escalate(
        self,
        guild: discord.Guild,
        warner: discord.Member,
        permissions: discord.Permissions,
        target: discord.Member,
        trigger: Case,
        escalation: Escalation,
        *,
        locale: str,
        now: datetime,
        dm_enabled: bool = True,
    ) -> Outcome:
        """Do what a threshold says, as Aha, if the moderator who warned could have done it.

        A moderator who may only warn cannot get someone banned by warning them: the bot-side checks
        run as always, and the *warner's* permission and rank are checked for the escalated action.
        When they fail, a note says so in the mod log and nothing happens to the member.
        """
        rule = escalation.rule
        me = guild.me
        refusal = check_action(
            rule.action,
            permissions,
            party_of(warner),
            party_of(target),
            party_of(me),
            me.guild_permissions,
            guild.owner_id,
        )
        if isinstance(refusal, Refused):
            skipped = refusal.key.removeprefix("mod.refused.")
            note = await self.note_escalation(
                guild, target.id, rule, trigger, f"skipped: {skipped}"
            )
            return Outcome(note, "none", warning="mod.warning.escalation_skipped")
        outcome = await self.perform(
            guild,
            me,
            target,
            rule.action,
            reason=f"Escalation after case #{trigger.case_no}: {escalation.count} active warnings",
            locale=locale,
            now=now,
            duration=timedelta(seconds=rule.duration_s) if rule.duration_s else None,
            dm_enabled=dm_enabled,
            source="escalation",
        )
        if outcome.error is not None:
            # The threshold was crossed and the rule did not run; the count moves on, so it will
            # not try again. Leave a trace the mod log shows.
            await self.note_escalation(
                guild,
                target.id,
                rule,
                trigger,
                f"failed: {outcome.error.removeprefix('mod.error.')}",
            )
        return outcome

    async def note_escalation(
        self,
        guild: discord.Guild,
        target_id: int,
        rule: EscalationRule,
        trigger: Case,
        what: str,
    ) -> Case | None:
        """Record, as a staff note by Aha, that a threshold was crossed and the rule did not run."""
        try:
            return await self._cases.open_case(
                guild.id,
                "note",
                target_id=target_id,
                moderator_id=guild.me.id,
                reason=f"Escalation to {rule.action} after case #{trigger.case_no} {what}",
                source="escalation",
            )
        except Exception:
            log.exception("Could not record a skipped or failed escalation")
            return None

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
        values = {"server": plain(guild.name)}
        if ends is not None:
            values["until"] = f"<t:{int(ends.timestamp())}:f>"
        text = t(key, locale, **values)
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
        except discord.NotFound:
            pass  # lifted by hand in Discord: nothing to undo, but the case still closes
        else:
            reason = f"Temporary ban ended (case #{number})"
            with contextlib.suppress(discord.NotFound):  # lifted between the two calls
                await http.unban(case.target_id, guild_id, reason=reason)
        if await self._cases.advance_job(guild_id, number, job.id):
            await self._cases.set_status(guild_id, number, "expired")
