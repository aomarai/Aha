"""Who may act on whom: the permission and hierarchy rules every moderation command shares (#230).

Discord checks role hierarchy for the *bot* only: a moderator who lacks authority over a member can
still make Aha act on them, because Aha's role is high enough. So Aha re-checks the **invoker** on
every action. :func:`check_action` is pure: it reads only what an interaction already carries (the
invoker's permissions in the channel, role positions from the cached guild, the owner id), so it
needs no members intent and is tested exhaustively.

The rules, in the order they are checked (the first that fails is the reason shown):

1. the invoker holds the Discord permission the action needs (a command override in Server
   Settings can reveal a command but never grants the permission);
2. the target is not the invoker, the server's owner or Aha;
3. the target is not an Administrator, unless the invoker is the owner or an Administrator;
4. the invoker's highest role is strictly above the target's, unless the invoker is the owner;
5. Aha's highest role is above the target's, which Discord would otherwise refuse (checking first
   gives a clear message and does not count towards the invalid-request limit, ADR 0001 section 6);
6. Aha holds the permission itself.

A target who is not in the server (``top_position`` is ``None``) skips rules 3 to 5: there is no
role to compare, and rules 1, 2 and 6 still apply.
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlencode

import discord

__all__ = [
    "ACTION_PERMISSION",
    "BASE_PERMISSIONS",
    "FEATURE_PERMISSIONS",
    "MODERATOR_PERMISSIONS",
    "Allowed",
    "Party",
    "Refused",
    "check_action",
    "invite_permissions",
    "invite_url",
    "is_moderator",
    "permission_label",
]

#: The Discord permission an action needs, held by the invoker and by Aha.
ACTION_PERMISSION: dict[str, str] = {
    "kick": "kick_members",
    "ban": "ban_members",
    "softban": "ban_members",
    "unban": "ban_members",
    "timeout": "moderate_members",
    "untimeout": "moderate_members",
    "warn": "moderate_members",
    "purge": "manage_messages",
    "nick": "manage_nicknames",
    "role": "manage_roles",
    "lock": "manage_channels",
    "slowmode": "manage_channels",
}

#: Holding any of these makes someone a moderator: they may see case data (all replies private).
MODERATOR_PERMISSIONS = frozenset(ACTION_PERMISSION.values())

#: What the plain invite grants: View Channel, Send Messages, Embed Links, Read Message History.
BASE_PERMISSIONS = 84992

#: Bot permissions each feature needs, for ``/modsetup`` and the moderation invite.
FEATURE_PERMISSIONS: dict[str, tuple[str, ...]] = {
    "core": ("kick_members", "ban_members", "moderate_members", "view_audit_log"),
    "purge": ("manage_messages",),
    "nick": ("manage_nicknames",),
    "roles": ("manage_roles",),
    "lock": ("manage_channels",),
    # Manage Server is needed only for AutoMod rules, bulk ban and lockdown.
    "automod": ("manage_guild",),
}


@dataclass(frozen=True)
class Party:
    """One side of an action: a member of the server, or a user who is not in it."""

    user_id: int
    #: Position of the highest role (``@everyone`` is 0); ``None`` when not in the server.
    top_position: int | None
    administrator: bool = False


@dataclass(frozen=True)
class Allowed:
    """The action may go ahead."""


@dataclass(frozen=True)
class Refused:
    """The action may not; ``key`` is the message catalogue key that says why."""

    key: str
    #: A value for the message: the permission's label, where one applies.
    detail: str = ""


def is_moderator(permissions: discord.Permissions) -> bool:
    """Whether ``permissions`` (the invoker's, from the interaction) include a moderation one."""
    return permissions.administrator or any(
        getattr(permissions, name) for name in MODERATOR_PERMISSIONS
    )


def permission_label(name: str) -> str:
    """``kick_members`` as ``Kick Members``."""
    return name.replace("_", " ").title()


def check_action(
    action: str,
    permissions: discord.Permissions,
    actor: Party,
    target: Party | None,
    bot: Party,
    bot_permissions: discord.Permissions,
    owner_id: int | None,
) -> Allowed | Refused:
    """Whether ``actor`` may do ``action`` to ``target`` (``None`` for an action on no member).

    ``permissions`` is the invoker's permission set in the channel (``interaction.permissions``) and
    ``bot_permissions`` Aha's in the same place. Raises ``KeyError`` for an unknown action: a typo
    must fail in a test, not quietly allow everything.
    """
    needed = ACTION_PERMISSION[action]
    label = permission_label(needed)
    if not getattr(permissions, needed):
        return Refused("mod.refused.permission", label)
    is_owner = actor.user_id == owner_id
    if target is not None:
        if target.user_id == actor.user_id:
            return Refused("mod.refused.self")
        if target.user_id == owner_id:
            return Refused("mod.refused.owner")
        if target.user_id == bot.user_id:
            return Refused("mod.refused.bot")
        if target.top_position is not None:
            if target.administrator and not (is_owner or actor.administrator):
                return Refused("mod.refused.administrator")
            if not is_owner and (
                actor.top_position is None or actor.top_position <= target.top_position
            ):
                return Refused("mod.refused.hierarchy")
            if bot.top_position is None or bot.top_position <= target.top_position:
                return Refused("mod.refused.bot_hierarchy")
    if not getattr(bot_permissions, needed):
        return Refused("mod.refused.bot_permission", label)
    return Allowed()


def invite_permissions(*features: str) -> discord.Permissions:
    """The permissions of an invite that adds ``features`` (every one when none are named)."""
    chosen = features or tuple(FEATURE_PERMISSIONS)
    value = discord.Permissions(BASE_PERMISSIONS)
    for feature in chosen:
        value.update(**dict.fromkeys(FEATURE_PERMISSIONS[feature], True))
    return value


def invite_url(
    application_id: int | str, permissions: discord.Permissions, guild_id: int | None = None
) -> str:
    """The OAuth2 link that (re-)authorises Aha with exactly ``permissions``.

    With ``guild_id`` the server is preselected and cannot be changed, so a "grant what is missing"
    link cannot be used to add the bot somewhere else by accident.
    """
    query: dict[str, object] = {
        "client_id": application_id,
        "scope": "bot applications.commands",
        "permissions": permissions.value,
    }
    if guild_id is not None:
        query["guild_id"] = guild_id
        query["disable_guild_select"] = "true"
    return f"https://discord.com/oauth2/authorize?{urlencode(query)}"
