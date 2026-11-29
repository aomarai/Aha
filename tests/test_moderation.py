"""Carrying out a sanction: order of effects, exact reasons, DM handling, temporary bans (#232)."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import discord
import pytest

from aha.jobstore import Job
from aha.modcasestore import EscalationRule
from aha.moderation import (
    BAN_MAX,
    DM_TIMEOUT,
    TIMEOUT_MAX,
    TIMEOUT_MIN,
    UNBAN_KIND,
    Escalation,
    Outcome,
    Sanctions,
    audit_reason,
    clip_reason,
    party_of,
)
from aha.modperms import Party
from tests.helpers import Named
from tests.modfakes import FakeCases, FakeGuild, FakeMember, FakeUser, make_case

NOW = datetime(2030, 6, 1, 12, 0, tzinfo=UTC)
AUDIT = "Mod (60): spam"


def build() -> tuple[Sanctions, FakeCases, FakeGuild, FakeMember, list[Any]]:
    log: list[Any] = []
    cases = FakeCases(log)
    guild = FakeGuild(log=log)
    moderator = FakeMember(60, name="Mod", position=5, log=log)
    return Sanctions(cast("Any", cases)), cases, guild, moderator, log


def perform(
    sanctions: Sanctions,
    guild: FakeGuild,
    moderator: FakeMember,
    target: Any,
    action: str,
    **kwargs: Any,
) -> Outcome:
    options: dict[str, Any] = {"reason": "spam", "locale": "en-US", "now": NOW}
    options.update(kwargs)
    return asyncio.run(sanctions.perform(guild, moderator, target, action, **options))


def test_the_reason_is_clipped_and_the_audit_reason_names_the_moderator() -> None:
    assert clip_reason("  spam  ") == "spam"
    assert len(clip_reason("x" * 600)) == 512
    assert audit_reason("Mod", 60, "spam") == "Mod (60): spam"
    assert len(audit_reason("M" * 600, 60, "spam")) == 512


def test_a_party_carries_the_top_role_and_administrator() -> None:
    admin = FakeMember(7, position=4, administrator=True)

    assert party_of(admin) == Party(7, 4, True)
    assert party_of(FakeMember(8, position=2)) == Party(8, 2, False)


def test_the_limits_are_discords_for_timeouts_and_a_year_for_bans() -> None:
    assert (timedelta(seconds=60), timedelta(days=28)) == (TIMEOUT_MIN, TIMEOUT_MAX)
    assert timedelta(days=365) == BAN_MAX
    assert DM_TIMEOUT == 2.0
    assert UNBAN_KIND == "mod_unban"


def test_a_warning_tells_the_person_then_records_the_case() -> None:
    sanctions, cases, guild, moderator, log = build()
    target = FakeMember(50, log=log)

    outcome = perform(sanctions, guild, moderator, target, "warn")

    assert log == ["dm", "case"]
    assert outcome.dm == "delivered" and outcome.error is None and outcome.warning is None
    assert outcome.case is not None and outcome.case.action == "warn"
    (sent,) = target.sent
    assert sent["embed"].description == "You were warned in **Cool Server**.\nReason: spam"
    assert sent["allowed_mentions"].users is False
    assert cases.opened == [
        {
            "guild_id": 11,
            "action": "warn",
            "target_id": 50,
            "moderator_id": 60,
            "reason": "spam",
            "expires_at": None,
        }
    ]


def test_a_timeout_sets_discords_timeout_with_the_audit_reason_and_records_its_end() -> None:
    sanctions, cases, guild, moderator, log = build()
    target = FakeMember(50, log=log)
    length = timedelta(hours=2)

    outcome = perform(sanctions, guild, moderator, target, "timeout", duration=length)

    assert log == ["dm", "timeout", "case"]
    assert target.timeouts == [(length, {"reason": AUDIT})]
    (case,) = cases.opened
    assert (case["duration_s"], case["expires_at"]) == (7200, NOW + length)
    assert (case["job_kind"], case["job_run_at"], case["job_user_id"]) == (None, None, None)
    assert outcome.case is not None
    description = target.sent[0]["embed"].description
    assert description == (
        f"You were timed out in **Cool Server** until <t:{int((NOW + length).timestamp())}:f>."
        "\nReason: spam"
    )


def test_ending_a_timeout_clears_it_and_tells_nobody() -> None:
    sanctions, cases, guild, moderator, log = build()
    target = FakeMember(50, log=log)

    outcome = perform(sanctions, guild, moderator, target, "untimeout")

    assert log == ["timeout", "case"]
    assert target.timeouts == [(None, {"reason": AUDIT})]
    assert outcome.dm == "none" and target.sent == []
    assert cases.opened[0]["duration_s"] is None


def test_ending_a_timeout_ignores_any_length_it_is_given() -> None:
    sanctions, _cases, guild, moderator, log = build()
    target = FakeMember(50, log=log)

    perform(sanctions, guild, moderator, target, "untimeout", duration=timedelta(hours=1))

    assert target.timeouts == [(None, {"reason": AUDIT})]


def test_a_kick_tells_the_person_before_it_happens() -> None:
    sanctions, _cases, guild, moderator, log = build()
    target = FakeMember(50, log=log)

    outcome = perform(sanctions, guild, moderator, target, "kick")

    assert log == ["dm", "kick", "case"]
    assert guild.calls == [("kick", (target,), {"reason": AUDIT})]
    assert outcome.dm == "delivered"
    assert target.sent[0]["embed"].description == (
        "You were removed from **Cool Server**.\nReason: spam"
    )


def test_a_ban_deletes_no_messages_unless_asked() -> None:
    sanctions, _cases, guild, moderator, log = build()
    target = FakeUser(50, log=log)

    perform(sanctions, guild, moderator, target, "ban")

    assert guild.calls[0][2]["delete_message_seconds"] == 0


def test_a_discord_failure_is_logged_with_its_traceback(caplog: pytest.LogCaptureFixture) -> None:
    sanctions, _cases, guild, moderator, log = build()
    guild.error = discord.HTTPException(cast("Any", Named(status=500, reason="x")), "boom")

    with caplog.at_level(logging.ERROR, logger="aha.moderation"):
        perform(sanctions, guild, moderator, FakeUser(50, log=log), "ban")

    assert caplog.messages == ["Discord refused a moderation action"]
    assert caplog.records[0].exc_info is not None


def test_a_permanent_ban_passes_the_message_deletion_through_and_schedules_nothing() -> None:
    sanctions, cases, guild, moderator, log = build()
    target = FakeUser(50, log=log)

    outcome = perform(sanctions, guild, moderator, target, "ban", delete_seconds=172800)

    assert log == ["dm", "ban", "case"]
    assert guild.calls == [("ban", (target,), {"reason": AUDIT, "delete_message_seconds": 172800})]
    assert target.sent[0]["embed"].description == (
        "You were banned from **Cool Server**.\nReason: spam"
    )
    (case,) = cases.opened
    assert (case["job_kind"], case["job_run_at"], case["job_user_id"]) == (None, None, None)
    assert outcome.case is not None


def test_a_temporary_ban_owns_a_job_that_names_the_banned_person() -> None:
    sanctions, cases, guild, moderator, log = build()
    target = FakeUser(50, log=log)
    length = timedelta(days=7)

    perform(sanctions, guild, moderator, target, "ban", duration=length)

    (case,) = cases.opened
    assert case["duration_s"] == 7 * 86400
    assert case["expires_at"] == NOW + length
    assert (case["job_kind"], case["job_run_at"], case["job_user_id"]) == (
        UNBAN_KIND,
        NOW + length,
        50,
    )
    until = f"<t:{int((NOW + length).timestamp())}:f>"
    assert target.sent[0]["embed"].description == (
        f"You were banned from **Cool Server** until {until}.\nReason: spam"
    )


def test_a_softban_bans_then_unbans_and_sends_no_message() -> None:
    sanctions, cases, guild, moderator, log = build()
    target = FakeMember(50, log=log)

    outcome = perform(sanctions, guild, moderator, target, "softban", delete_seconds=86400)

    assert log == ["ban", "unban", "case"]
    assert guild.calls == [
        ("ban", (target,), {"reason": AUDIT, "delete_message_seconds": 86400}),
        ("unban", (target,), {"reason": AUDIT}),
    ]
    assert outcome.dm == "none" and target.sent == []
    assert cases.opened[0]["action"] == "softban"
    assert cases.opened[0]["job_kind"] is None


def test_a_softban_whose_unban_fails_is_recorded_as_a_ban_with_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sanctions, cases, guild, moderator, log = build()
    guild.unban_error = discord.HTTPException(cast("Any", Named(status=500, reason="x")), "boom")

    with caplog.at_level(logging.ERROR, logger="aha.moderation"):
        outcome = perform(sanctions, guild, moderator, FakeMember(50, log=log), "softban")

    assert cases.opened[0]["action"] == "ban"
    assert outcome.warning == "mod.warning.softban_stuck" and outcome.case is not None
    assert "A softban could not be undone; the person stays banned" in caplog.messages


def test_an_unban_lifts_the_ban_and_closes_the_persons_ban_cases() -> None:
    sanctions, cases, guild, moderator, log = build()
    target = discord.Object(50)

    outcome = perform(sanctions, guild, moderator, target, "unban")

    assert log == ["unban", "case"]
    assert guild.calls == [("unban", (target,), {"reason": AUDIT})]
    assert cases.opened[0]["close_bans"] is True  # in the same transaction as the case
    assert outcome.dm == "none" and outcome.case is not None


@pytest.mark.parametrize(
    ("action", "closes"),
    [
        ("ban", True),
        ("unban", True),
        ("kick", False),
        ("warn", False),
        ("timeout", False),
        ("untimeout", False),
        ("softban", False),
    ],
)
def test_only_a_ban_or_an_unban_supersedes_earlier_ban_cases(action: str, closes: bool) -> None:
    sanctions, cases, guild, moderator, log = build()
    target = FakeMember(50, log=log)

    perform(sanctions, guild, moderator, target, action, duration=timedelta(hours=1))

    assert cases.opened[0].get("close_bans", False) is closes


def test_a_softban_that_could_not_be_undone_supersedes_earlier_bans_as_the_ban_it_is() -> None:
    sanctions, cases, guild, moderator, log = build()
    guild.unban_error = discord.HTTPException(cast("Any", Named(status=500, reason="x")), "boom")

    perform(sanctions, guild, moderator, FakeMember(50, log=log), "softban")

    assert cases.opened[0]["close_bans"] is True


# ------------------------------------------------------------------------------------- DMs


@pytest.mark.parametrize(
    "error",
    [
        discord.Forbidden(cast("Any", Named(status=403, reason="x")), "closed"),
        discord.HTTPException(cast("Any", Named(status=500, reason="x")), "boom"),
        TimeoutError(),
    ],
    ids=["forbidden", "http", "timeout"],
)
def test_a_dm_that_fails_never_stops_the_action(error: BaseException) -> None:
    sanctions, _cases, guild, moderator, log = build()
    target = FakeMember(50, log=log)
    target.dm_error = error

    outcome = perform(sanctions, guild, moderator, target, "kick")

    assert outcome.dm == "closed" and outcome.case is not None
    assert log == ["dm", "kick", "case"]


def test_a_slow_dm_is_given_up_after_the_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    sanctions, _cases, guild, moderator, log = build()
    target = FakeMember(50, log=log)
    waited: list[float] = []

    async def slow(awaitable: Any, timeout: float) -> Any:
        waited.append(timeout)
        awaitable.close()
        raise TimeoutError

    monkeypatch.setattr("aha.moderation.asyncio.wait_for", slow)

    outcome = perform(sanctions, guild, moderator, target, "warn")

    assert waited == [2.0] and outcome.dm == "closed"


def test_a_target_that_cannot_receive_messages_counts_as_closed() -> None:
    sanctions, _cases, guild, moderator, _log = build()

    outcome = perform(sanctions, guild, moderator, discord.Object(50), "kick")

    assert outcome.dm == "closed" and outcome.case is not None


def test_a_server_can_turn_the_dm_off() -> None:
    sanctions, _cases, guild, moderator, log = build()
    target = FakeMember(50, log=log)

    outcome = perform(sanctions, guild, moderator, target, "ban", dm_enabled=False)

    assert outcome.dm == "off" and target.sent == []
    assert log == ["ban", "case"]


def test_the_dm_has_no_reason_line_when_there_is_none() -> None:
    sanctions, _cases, guild, moderator, log = build()
    target = FakeMember(50, log=log)

    perform(sanctions, guild, moderator, target, "warn", reason="")

    assert target.sent[0]["embed"].description == "You were warned in **Cool Server**."


def test_text_in_the_dm_cannot_ping_or_format() -> None:
    sanctions, _cases, guild, moderator, log = build()
    guild._fname = "*Big* @everyone"
    target = FakeMember(50, log=log)

    perform(sanctions, guild, moderator, target, "warn", reason="see @everyone **now**")

    description = target.sent[0]["embed"].description
    assert "**Cool" not in description
    assert "@everyone" not in description.replace("@​everyone", "")
    assert "\\*Big\\*" in description


def test_the_dm_is_in_the_requested_language() -> None:
    sanctions, _cases, guild, moderator, log = build()
    target = FakeMember(50, log=log)

    perform(sanctions, guild, moderator, target, "warn", locale="de")

    assert target.sent[0]["embed"].description == (
        "Du wurdest auf **Cool Server** verwarnt.\nGrund: spam"
    )


# --------------------------------------------------------------------------------- failures


@pytest.mark.parametrize(
    ("status", "error", "exception"),
    [
        (403, "mod.error.forbidden", discord.Forbidden),
        (404, "mod.error.not_found", discord.NotFound),
        (500, "mod.error.failed", discord.HTTPException),
    ],
)
def test_a_discord_failure_opens_no_case_and_says_why(
    status: int, error: str, exception: type[discord.HTTPException]
) -> None:
    sanctions, cases, guild, moderator, log = build()
    guild.error = exception(cast("Any", Named(status=status, reason="x")), "no")

    outcome = perform(sanctions, guild, moderator, FakeUser(50, log=log), "ban")

    assert outcome == Outcome(None, "delivered", error=error)
    assert cases.opened == [] and "case" not in log


def test_a_failed_timeout_opens_no_case() -> None:
    sanctions, cases, guild, moderator, log = build()
    target = FakeMember(50, log=log)
    target.timeout_error = discord.Forbidden(cast("Any", Named(status=403, reason="x")), "no")

    outcome = perform(sanctions, guild, moderator, target, "timeout", duration=timedelta(hours=1))

    assert outcome.error == "mod.error.forbidden" and cases.opened == []


def test_a_case_that_cannot_be_recorded_leaves_the_sanction_in_place(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sanctions, cases, guild, moderator, log = build()
    cases.fail_open = RuntimeError("database down")
    target = FakeUser(50, log=log)

    with caplog.at_level(logging.ERROR, logger="aha.moderation"):
        outcome = perform(sanctions, guild, moderator, target, "ban")

    assert outcome == Outcome(None, "delivered", warning="mod.warning.unrecorded")
    assert [call[0] for call in guild.calls] == ["ban"]  # never rolled back
    record = next(r for r in caplog.records if r.message == "Could not record a case")
    extra = record.__dict__
    assert (extra["guild"], extra["target"], extra["moderation"]) == (11, 50, "ban")


# ----------------------------------------------------------------------- temporary ban job


def job(case_no: int | Any = 1, job_id: int = 5, guild_id: int | None = 11) -> Job:
    return Job(
        id=job_id,
        kind=UNBAN_KIND,
        run_at=NOW,
        user_id=50,
        guild_id=guild_id,
        payload={"case_no": case_no},
        attempts=1,
    )


class FakeHttp:
    """The REST client: ``get_ban`` and ``unban`` bound to discord.py's real signatures."""

    def __init__(self) -> None:
        self.banned = True
        self.unban_error: BaseException | None = None
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    async def get_ban(self, user_id: int, guild_id: int) -> dict[str, Any]:
        self.calls.append(("get_ban", (user_id, guild_id), {}))
        if not self.banned:
            raise discord.NotFound(cast("Any", Named(status=404, reason="x")), "no ban")
        return {}

    async def unban(self, user_id: int, guild_id: int, *, reason: str | None = None) -> None:
        self.calls.append(("unban", (user_id, guild_id), {"reason": reason}))
        if self.unban_error is not None:
            raise self.unban_error


def end(sanctions: Sanctions, http: FakeHttp, the_job: Job) -> None:
    asyncio.run(sanctions.end_temporary_ban(the_job, http))


def test_the_job_lifts_the_ban_once_and_closes_the_case_as_expired() -> None:
    sanctions, cases, *_ = build()
    http = FakeHttp()
    cases.cases[(11, 1)] = make_case(action="ban", job_id=5, expires_at=NOW)

    end(sanctions, http, job())

    assert http.calls == [
        ("get_ban", (50, 11), {}),
        ("unban", (50, 11), {"reason": "Temporary ban ended (case #1)"}),
    ]
    assert cases.advanced == [(11, 1, 5, None)]
    assert cases.statuses == [(11, 1, "expired")]


def test_a_redelivered_job_does_nothing_the_second_time() -> None:
    sanctions, cases, *_ = build()
    http = FakeHttp()
    cases.cases[(11, 1)] = make_case(action="ban", job_id=5)
    cases.advance_result = False  # the first delivery already moved the case on

    end(sanctions, http, job())

    assert cases.statuses == []


@pytest.mark.parametrize(
    "case",
    [
        None,
        make_case(action="ban", job_id=5, status="revoked"),
        make_case(action="ban", job_id=5, status="expired"),
        make_case(action="ban", job_id=6),  # a different, newer job owns the case now
        make_case(action="ban", job_id=None),
        make_case(action="ban", job_id=5, target_id=None),
    ],
    ids=["gone", "revoked", "expired", "other-job", "no-job", "no-target"],
)
def test_the_job_leaves_a_case_that_is_no_longer_its_to_end(case: Any) -> None:
    sanctions, cases, *_ = build()
    http = FakeHttp()
    if case is not None:
        cases.cases[(11, 1)] = case

    end(sanctions, http, job())

    assert http.calls == [] and cases.advanced == [] and cases.statuses == []


def test_a_ban_lifted_by_hand_is_not_undone_or_unbanned_again() -> None:
    sanctions, cases, *_ = build()
    http = FakeHttp()
    http.banned = False
    cases.cases[(11, 1)] = make_case(action="ban", job_id=5)

    end(sanctions, http, job())

    assert [call[0] for call in http.calls] == ["get_ban"]
    assert cases.statuses == [(11, 1, "expired")]  # the case still closes


def test_a_ban_lifted_between_the_two_calls_is_fine() -> None:
    sanctions, cases, *_ = build()
    http = FakeHttp()
    http.unban_error = discord.NotFound(cast("Any", Named(status=404, reason="x")), "gone")
    cases.cases[(11, 1)] = make_case(action="ban", job_id=5)

    end(sanctions, http, job())

    assert cases.statuses == [(11, 1, "expired")]


def test_a_failing_unban_is_raised_so_the_scheduler_retries_it() -> None:
    sanctions, cases, *_ = build()
    http = FakeHttp()
    http.unban_error = discord.Forbidden(cast("Any", Named(status=403, reason="x")), "no")
    cases.cases[(11, 1)] = make_case(action="ban", job_id=5)

    with pytest.raises(discord.Forbidden):
        end(sanctions, http, job())

    assert cases.advanced == [] and cases.statuses == []  # still active: the retry finds it


@pytest.mark.parametrize(
    "bad", [job(guild_id=None), job(case_no="1"), job(case_no=None)], ids=["guild", "str", "none"]
)
def test_a_malformed_job_is_ignored_with_a_warning(
    bad: Job, caplog: pytest.LogCaptureFixture
) -> None:
    sanctions, _cases, *_ = build()
    http = FakeHttp()

    with caplog.at_level(logging.WARNING, logger="aha.moderation"):
        end(sanctions, http, bad)

    assert http.calls == []
    assert caplog.messages == ["Ignoring a malformed temporary ban job"]


# ----------------------------------------------------------------------- warnings (#235)


def test_a_warning_counts_as_active_for_the_servers_chosen_time() -> None:
    sanctions, cases, guild, moderator, log = build()

    perform(
        sanctions, guild, moderator, FakeMember(50, log=log), "warn", warn_expiry=timedelta(days=30)
    )

    assert cases.opened[0]["expires_at"] == NOW + timedelta(days=30)


def test_a_warning_given_no_expiry_never_ends() -> None:
    sanctions, cases, guild, moderator, log = build()

    outcome = perform(sanctions, guild, moderator, FakeMember(50, log=log), "warn")

    assert cases.opened[0]["expires_at"] is None and outcome.escalation is None


def test_a_warning_that_reaches_a_threshold_hands_back_the_rule_and_the_count() -> None:
    sanctions, cases, guild, moderator, log = build()
    cases.warn_count = 3
    cases.warn_rule = EscalationRule(3, "timeout", 3600)

    outcome = perform(sanctions, guild, moderator, FakeMember(50, log=log), "warn")

    assert outcome.escalation == Escalation(EscalationRule(3, "timeout", 3600), 3)


def test_a_warning_that_is_not_recorded_hands_back_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sanctions, cases, guild, moderator, log = build()
    cases.fail_open = RuntimeError("down")

    with caplog.at_level(logging.ERROR, logger="aha.moderation"):
        outcome = perform(sanctions, guild, moderator, FakeMember(50, log=log), "warn")

    assert outcome == Outcome(None, "delivered", warning="mod.warning.unrecorded")


def escalate(
    sanctions: Sanctions,
    guild: FakeGuild,
    warner: FakeMember,
    target: FakeMember,
    rule: EscalationRule,
    *,
    permissions: discord.Permissions | None = None,
    count: int = 3,
    dm_enabled: bool | None = None,
) -> Outcome:
    trigger = make_case(case_no=41, action="warn", target_id=target.id)
    return asyncio.run(
        sanctions.escalate(
            guild,
            warner,
            permissions or discord.Permissions.all(),
            target,
            trigger,
            Escalation(rule, count),
            locale="en-US",
            now=NOW,
            **({} if dm_enabled is None else {"dm_enabled": dm_enabled}),
        )
    )


def test_a_threshold_times_the_member_out_as_aha_itself() -> None:
    sanctions, cases, guild, moderator, log = build()
    target = FakeMember(50, log=log)

    outcome = escalate(sanctions, guild, moderator, target, EscalationRule(3, "timeout", 3600))

    assert target.timeouts == [
        (timedelta(hours=1), {"reason": "Aha (99): Escalation after case #41: 3 active warnings"})
    ]
    (opened,) = cases.opened
    assert (opened["action"], opened["moderator_id"], opened["source"]) == (
        "timeout",
        99,
        "escalation",
    )
    assert opened["reason"] == "Escalation after case #41: 3 active warnings"
    assert opened["duration_s"] == 3600 and opened["expires_at"] == NOW + timedelta(hours=1)
    assert outcome.case is not None and outcome.dm == "delivered"
    assert target.sent[0]["embed"].description.startswith("You were timed out in **Cool Server**")


def test_a_threshold_can_kick_or_ban_for_good_or_for_a_while() -> None:
    sanctions, cases, guild, moderator, log = build()

    escalate(sanctions, guild, moderator, FakeMember(50, log=log), EscalationRule(5, "kick", None))
    escalate(
        sanctions, guild, moderator, FakeMember(51, log=log), EscalationRule(7, "ban", 7 * 86400)
    )
    escalate(sanctions, guild, moderator, FakeMember(52, log=log), EscalationRule(9, "ban", None))

    assert [call[0] for call in guild.calls] == ["kick", "ban", "ban"]
    kick, tempban, permanent = cases.opened
    assert (kick["action"], kick["source"]) == ("kick", "escalation")
    assert (tempban["job_kind"], tempban["job_user_id"], tempban["duration_s"]) == (
        UNBAN_KIND,
        51,
        7 * 86400,
    )
    assert (permanent["job_kind"], permanent["duration_s"]) == (None, None)


def test_the_servers_dm_setting_applies_to_an_escalation() -> None:
    sanctions, _cases, guild, moderator, log = build()
    target = FakeMember(50, log=log)

    outcome = escalate(
        sanctions, guild, moderator, target, EscalationRule(3, "kick", None), dm_enabled=False
    )

    assert outcome.dm == "off" and target.sent == []


@pytest.mark.parametrize(
    ("permissions", "target_position", "why"),
    [
        (discord.Permissions(moderate_members=True), 1, "permission"),  # may warn, may not ban
        (discord.Permissions.all(), 5, "hierarchy"),  # the warner does not outrank the member
        (discord.Permissions.all(), 20, "bot_hierarchy"),  # nor does Aha
    ],
)
def test_a_warner_who_could_not_do_it_themselves_gets_no_escalation_and_a_note_says_why(
    permissions: discord.Permissions, target_position: int, why: str
) -> None:
    sanctions, cases, guild, moderator, log = build()
    if why == "bot_hierarchy":
        moderator._position = 30
    target = FakeMember(50, position=target_position, log=log)

    outcome = escalate(
        sanctions,
        guild,
        moderator,
        target,
        EscalationRule(3, "ban", None),
        permissions=permissions,
    )

    assert guild.calls == [] and target.sent == []  # nothing happened to the member
    (note,) = cases.opened
    assert (note["action"], note["source"], note["moderator_id"]) == ("note", "escalation", 99)
    assert note["reason"] == f"Escalation to ban after case #41 skipped: {why}"
    assert outcome.warning == "mod.warning.escalation_skipped" and outcome.case is not None


def test_a_bot_that_lacks_the_permission_skips_the_escalation_too() -> None:
    sanctions, cases, guild, moderator, log = build()
    guild._me._perms = discord.Permissions.none()

    escalate(sanctions, guild, moderator, FakeMember(50, log=log), EscalationRule(3, "kick", None))

    assert guild.calls == []
    assert cases.opened[0]["reason"].endswith("skipped: bot_permission")


@pytest.mark.parametrize("action", ["kick", "ban", "unban", "timeout", "untimeout", "softban"])
def test_every_case_records_the_server_the_member_the_moderator_the_reason_and_its_source(
    action: str,
) -> None:
    sanctions, cases, guild, moderator, log = build()
    target = FakeMember(50, log=log)

    perform(sanctions, guild, moderator, target, action, duration=timedelta(hours=1))

    (opened,) = cases.opened
    assert (opened["guild_id"], opened["target_id"], opened["moderator_id"]) == (11, 50, 60)
    assert (opened["reason"], opened["source"]) == ("spam", "command")


def test_an_escalation_is_never_recorded_as_a_command_and_names_the_server_and_member() -> None:
    sanctions, cases, guild, moderator, log = build()

    escalate(sanctions, guild, moderator, FakeMember(50, log=log), EscalationRule(3, "kick", None))

    (opened,) = cases.opened
    assert (opened["guild_id"], opened["target_id"], opened["source"]) == (11, 50, "escalation")


def test_an_escalation_messages_the_member_unless_the_server_said_not_to() -> None:
    sanctions, _cases, guild, moderator, log = build()
    target = FakeMember(50, log=log)

    outcome = escalate(sanctions, guild, moderator, target, EscalationRule(3, "kick", None))

    assert outcome.dm == "delivered" and len(target.sent) == 1


def test_nobody_can_be_escalated_against_the_servers_owner() -> None:
    sanctions, cases, guild, moderator, log = build()
    owner = FakeMember(guild.owner_id, position=1, log=log)

    outcome = escalate(sanctions, guild, moderator, owner, EscalationRule(3, "kick", None))

    assert guild.calls == [] and outcome.warning == "mod.warning.escalation_skipped"
    assert cases.opened[0]["reason"].endswith("skipped: owner")
    assert (cases.opened[0]["guild_id"], cases.opened[0]["target_id"]) == (11, owner.id)


def test_an_escalation_discord_refuses_leaves_a_note_that_says_what_failed() -> None:
    sanctions, cases, guild, moderator, log = build()
    guild.error = discord.Forbidden(cast("Any", Named(status=403, reason="x")), "no")

    outcome = escalate(
        sanctions, guild, moderator, FakeMember(50, log=log), EscalationRule(3, "ban", None)
    )

    assert outcome.error == "mod.error.forbidden"
    (note,) = cases.opened
    assert (note["action"], note["source"], note["moderator_id"]) == ("note", "escalation", 99)
    assert note["reason"] == "Escalation to ban after case #41 failed: forbidden"
    assert (note["guild_id"], note["target_id"]) == (11, 50)


def test_a_note_that_cannot_be_recorded_is_logged_and_never_raised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sanctions, cases, guild, _moderator, _log = build()
    cases.fail_open = RuntimeError("down")
    rule = EscalationRule(3, "kick", None)
    trigger = make_case(case_no=41)

    with caplog.at_level(logging.ERROR, logger="aha.moderation"):
        note = asyncio.run(sanctions.note_escalation(guild, 50, rule, trigger, "skipped: x"))

    assert note is None and caplog.messages == ["Could not record a skipped or failed escalation"]
