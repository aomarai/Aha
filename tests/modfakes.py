"""Fakes for the moderation tests: real ``discord.Member`` / ``discord.Guild`` subclasses.

``isinstance`` checks in the code under test must hold, so these subclass the real classes and
skip their constructors. Every Discord call a fake records is first bound to the real method's
signature (``inspect.signature(...).bind``), so a call with an argument discord.py does not have
fails here instead of in production (tests/test_delivery.py started this habit).
"""

from __future__ import annotations

import inspect
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import datetime
from typing import Any, cast

import discord

from aha.modcasestore import Case

__all__ = ["FakeCases", "FakeGuild", "FakeMember", "FakeUser", "make_case"]


class FakeRole:
    def __init__(self, position: int) -> None:
        self.position = position


class FakeUser(discord.User):
    """A user who is not in the server (or whose DMs we can fake)."""

    def __init__(self, user_id: int, name: str = "user", log: list[Any] | None = None) -> None:
        self._fid = user_id
        self._fname = name
        self.log = log if log is not None else []
        #: What ``send`` does: ``None`` delivers; an exception is raised instead.
        self.dm_error: BaseException | None = None
        self.sent: list[dict[str, Any]] = []

    id = cast("Any", property(lambda self: self._fid))
    name = cast("Any", property(lambda self: self._fname))

    async def send(self, *args: Any, **kwargs: Any) -> Any:
        inspect.signature(discord.User.send).bind(self, *args, **kwargs)
        self.log.append("dm")
        if self.dm_error is not None:
            raise self.dm_error
        self.sent.append(kwargs)


class FakeMember(discord.Member):
    """A member with a top role position and permissions; records DMs and timeouts."""

    def __init__(
        self,
        user_id: int,
        *,
        name: str = "member",
        position: int = 1,
        administrator: bool = False,
        permissions: discord.Permissions | None = None,
        log: list[Any] | None = None,
    ) -> None:
        self._fid = user_id
        self._fname = name
        self._position = position
        self._perms = permissions or discord.Permissions(administrator=administrator)
        self.log = log if log is not None else []
        self.timed_out_until: datetime | None = None
        self.dm_error: BaseException | None = None
        self.timeout_error: BaseException | None = None
        self.sent: list[dict[str, Any]] = []
        self.timeouts: list[tuple[Any, dict[str, Any]]] = []

    id = cast("Any", property(lambda self: self._fid))
    name = cast("Any", property(lambda self: self._fname))
    display_name = cast("Any", property(lambda self: self._fname))
    top_role = cast("Any", property(lambda self: FakeRole(self._position)))
    guild_permissions = cast("Any", property(lambda self: self._perms))

    async def send(self, *args: Any, **kwargs: Any) -> Any:
        inspect.signature(discord.Member.send).bind(self, *args, **kwargs)
        self.log.append("dm")
        if self.dm_error is not None:
            raise self.dm_error
        self.sent.append(kwargs)

    async def timeout(self, until: Any, /, *, reason: str | None = None) -> None:
        inspect.signature(discord.Member.timeout).bind(self, until, reason=reason)
        self.log.append("timeout")
        if self.timeout_error is not None:
            raise self.timeout_error
        self.timeouts.append((until, {"reason": reason}))


class FakeGuild(discord.Guild):
    """A server that records kick, ban and unban calls in order."""

    def __init__(
        self,
        guild_id: int = 11,
        *,
        name: str = "Cool Server",
        owner_id: int = 1,
        me: FakeMember | None = None,
        log: list[Any] | None = None,
    ) -> None:
        self._fid = guild_id
        self._fname = name
        self._owner = owner_id
        self._me = me or FakeMember(
            99, name="Aha", position=10, permissions=discord.Permissions.all()
        )
        self.log = log if log is not None else []
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        #: Raised by the next kick, ban or unban.
        self.error: BaseException | None = None
        #: Raised by unban only (a softban whose unban fails).
        self.unban_error: BaseException | None = None
        self.known: dict[int, Any] = {}
        self.ban_entries: list[Any] = []
        self.ban_error: BaseException | None = None
        self.bans_calls: list[dict[str, Any]] = []

    id = cast("Any", property(lambda self: self._fid))
    name = cast("Any", property(lambda self: self._fname))
    owner_id = cast("Any", property(lambda self: self._owner))
    me = cast("Any", property(lambda self: self._me))
    shard_id = cast("Any", property(lambda self: 0))

    async def kick(self, user: Any, *, reason: str | None = None) -> None:
        inspect.signature(discord.Guild.kick).bind(self, user, reason=reason)
        self._record("kick", user, reason=reason)

    async def ban(self, user: Any, **kwargs: Any) -> None:
        inspect.signature(discord.Guild.ban).bind(self, user, **kwargs)
        self._record("ban", user, **kwargs)

    async def unban(self, user: Any, *, reason: str | None = None) -> None:
        inspect.signature(discord.Guild.unban).bind(self, user, reason=reason)
        self.log.append("unban")
        self.calls.append(("unban", (user,), {"reason": reason}))
        if self.unban_error is not None:
            raise self.unban_error

    def _record(self, name: str, user: Any, **kwargs: Any) -> None:
        self.log.append(name)
        if self.error is not None:
            raise self.error
        self.calls.append((name, (user,), kwargs))

    async def fetch_member(self, member_id: int, /) -> Any:
        inspect.signature(discord.Guild.fetch_member).bind(self, member_id)
        found = self.known.get(member_id)
        if isinstance(found, BaseException):
            raise found
        if found is None:
            raise discord.NotFound(_response(404), "unknown member")
        return found

    async def bans(self, **kwargs: Any) -> AsyncIterator[Any]:
        inspect.signature(discord.Guild.bans).bind(self, **kwargs)
        self.bans_calls.append(kwargs)
        if self.ban_error is not None:
            raise self.ban_error
        for entry in self.ban_entries:
            yield entry


def _response(status: int) -> Any:
    class _Response:
        def __init__(self) -> None:
            self.status = status
            self.reason = "x"

    return _Response()


def make_case(guild_id: int = 11, case_no: int = 1, **kwargs: Any) -> Case:
    """A case with sensible defaults."""
    values: dict[str, Any] = {
        "guild_id": guild_id,
        "case_no": case_no,
        "action": "warn",
        "target_id": 50,
        "moderator_id": 60,
        "reason": "",
        "duration_s": None,
        "expires_at": None,
        "status": "active",
        "source": "command",
        "channel_id": None,
        "audit_entry_id": None,
        "log_message_id": None,
        "job_id": None,
        "created_at": datetime(2030, 1, 1),
    }
    values.update(kwargs)
    return Case(**values)


class FakeCases:
    """The case store: records calls (bound to the real signatures) and serves canned cases."""

    def __init__(self, log: list[Any] | None = None) -> None:
        self.log = log if log is not None else []
        self.opened: list[dict[str, Any]] = []
        self.fail_open: BaseException | None = None
        self.audit_seen: set[int] = set()
        self.warn_count = 1
        self.rules: list[Any] = []
        self.rules_set: list[list[Any]] = []
        self.rules_asked: list[int] = []
        self.rules_guild: list[int] = []
        self.warn_rule: Any = None
        self.logged: list[tuple[int, int, int]] = []
        self.revoked: list[tuple[int, int]] = []
        self.cases: dict[tuple[int, int], Case] = {}
        self.advanced: list[tuple[Any, ...]] = []
        self.advance_result = True
        self.statuses: list[tuple[int, int, str]] = []
        self.pending_created: list[dict[str, Any]] = []
        self.pending_taken: list[tuple[Any, ...]] = []
        self.pending: Any = None
        self.listing: list[Case] = []
        self.list_calls: list[tuple[Any, ...]] = []
        self.summary: dict[str, tuple[int, int]] = {}
        self.summary_calls: list[tuple[int, int]] = []
        self.reasons: list[tuple[int, int, str]] = []
        self.revoked_cases: list[tuple[int, int]] = []

    async def open_case(self, guild_id: int, action: str, **kwargs: Any) -> Any:
        inspect.signature(_open_case_signature).bind(self, guild_id, action, **kwargs)
        self.log.append("case")
        if self.fail_open is not None:
            raise self.fail_open
        audit_id = kwargs.get("audit_entry_id")
        if audit_id is not None:
            if audit_id in self.audit_seen:
                return None  # a replayed audit entry opens nothing
            self.audit_seen.add(audit_id)
        self.opened.append({"guild_id": guild_id, "action": action, **kwargs})
        return make_case(
            guild_id, len(self.opened), action=action, target_id=kwargs.get("target_id")
        )

    async def list_for_target(
        self,
        guild_id: int,
        target_id: int,
        limit: int,
        before: int | None = None,
        *,
        action: str | None = None,
        include_revoked: bool = True,
    ) -> list[Case]:
        self.list_calls.append((guild_id, target_id, limit, before, action, include_revoked))
        return self.listing[:limit]

    async def summary_for_target(self, guild_id: int, target_id: int) -> dict[str, tuple[int, int]]:
        self.summary_calls.append((guild_id, target_id))
        return self.summary

    async def edit_reason(self, guild_id: int, case_no: int, reason: str) -> Case | None:
        self.reasons.append((guild_id, case_no, reason))
        found = self.cases.get((guild_id, case_no))
        if found is None:
            return None
        edited = replace(found, reason=reason)
        self.cases[(guild_id, case_no)] = edited
        return edited

    async def revoke_case(self, guild_id: int, case_no: int) -> Case | None:
        self.revoked_cases.append((guild_id, case_no))
        return self.cases.get((guild_id, case_no))

    async def set_log_message(self, guild_id: int, case_no: int, message_id: int) -> None:
        self.logged.append((guild_id, case_no, message_id))

    async def open_warning(
        self,
        guild_id: int,
        target_id: int,
        moderator_id: int | None,
        reason: str,
        expires_at: datetime | None,
    ) -> tuple[Case, int, Any]:
        self.log.append("case")
        if self.fail_open is not None:
            raise self.fail_open
        self.opened.append(
            {
                "guild_id": guild_id,
                "action": "warn",
                "target_id": target_id,
                "moderator_id": moderator_id,
                "reason": reason,
                "expires_at": expires_at,
            }
        )
        case = make_case(guild_id, len(self.opened), action="warn", target_id=target_id)
        return case, self.warn_count, self.warn_rule

    async def get_escalation(self, guild_id: int) -> list[Any]:
        self.rules_asked.append(guild_id)
        return list(self.rules)

    async def set_escalation(self, guild_id: int, rules: list[Any]) -> None:
        self.rules_guild.append(guild_id)
        self.rules_set.append(rules)
        self.rules = rules

    async def revoke_bans(self, guild_id: int, user_id: int) -> int:
        self.log.append("revoke")
        self.revoked.append((guild_id, user_id))
        return 1

    async def get(self, guild_id: int, case_no: int) -> Case | None:
        return self.cases.get((guild_id, case_no))

    async def advance_job(
        self,
        guild_id: int,
        case_no: int,
        expected_job_id: int,
        *,
        next_job: tuple[str, datetime] | None = None,
    ) -> bool:
        self.advanced.append((guild_id, case_no, expected_job_id, next_job))
        return self.advance_result

    async def set_status(self, guild_id: int, case_no: int, status: str) -> bool:
        self.statuses.append((guild_id, case_no, status))
        return True

    async def create_pending(
        self,
        guild_id: int,
        actor_id: int,
        target_id: int,
        action: str,
        *,
        reason: str,
        duration_s: int | None,
        delete_seconds: int,
        expires_at: datetime,
    ) -> str:
        self.pending_created.append(
            {
                "guild_id": guild_id,
                "actor_id": actor_id,
                "target_id": target_id,
                "action": action,
                "reason": reason,
                "duration_s": duration_s,
                "delete_seconds": delete_seconds,
                "expires_at": expires_at,
            }
        )
        return "0123456789abcdef"

    async def take_pending(self, nonce: str, guild_id: int, actor_id: int, now: datetime) -> Any:
        self.pending_taken.append((nonce, guild_id, actor_id, now))
        return self.pending


async def _open_case_signature(
    self: Any,
    guild_id: int,
    action: str,
    *,
    target_id: int | None,
    moderator_id: int | None,
    reason: str = "",
    duration_s: int | None = None,
    expires_at: datetime | None = None,
    source: str = "command",
    channel_id: int | None = None,
    audit_entry_id: int | None = None,
    job_kind: str | None = None,
    job_run_at: datetime | None = None,
    job_user_id: int | None = None,
    close_bans: bool = False,
) -> None:
    """Mirrors ``ModCaseStore.open_case`` (a test keeps the two equal)."""
