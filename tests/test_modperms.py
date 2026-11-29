from __future__ import annotations

import itertools

import discord
import pytest

from aha import modperms
from aha.modperms import ACTION_PERMISSION, Allowed, Party, Refused, check_action

OWNER = 1
ACTOR = Party(10, 5)
TARGET = Party(20, 3)
BOT = Party(99, 8)
ALL = discord.Permissions.all()
NONE = discord.Permissions.none()


def run(
    action: str = "kick",
    *,
    permissions: discord.Permissions = ALL,
    actor: Party = ACTOR,
    target: Party | None = TARGET,
    bot: Party = BOT,
    bot_permissions: discord.Permissions = ALL,
    owner_id: int | None = OWNER,
) -> Allowed | Refused:
    return check_action(action, permissions, actor, target, bot, bot_permissions, owner_id)


def test_a_plain_allowed_case() -> None:
    assert run() == Allowed()


@pytest.mark.parametrize(("action", "name"), sorted(ACTION_PERMISSION.items()))
def test_every_action_needs_its_permission_from_both_sides(action: str, name: str) -> None:
    label = modperms.permission_label(name)
    only = discord.Permissions(**{name: True})

    assert run(action, permissions=only, bot_permissions=only) == Allowed()
    assert run(action, permissions=NONE) == Refused("mod.refused.permission", label)
    assert run(action, bot_permissions=NONE) == Refused("mod.refused.bot_permission", label)


def test_a_command_override_cannot_grant_a_missing_permission() -> None:
    # The invoker may see /ban (an integration override) but Discord's own permission is absent.
    result = run("ban", permissions=discord.Permissions(kick_members=True))

    assert result == Refused("mod.refused.permission", "Ban Members")


def test_the_permission_is_checked_before_who_the_target_is() -> None:
    assert run(permissions=NONE, target=Party(OWNER, 99)) == Refused(
        "mod.refused.permission", "Kick Members"
    )


def test_the_invoker_may_not_act_on_themselves() -> None:
    assert run(target=Party(ACTOR.user_id, 5)) == Refused("mod.refused.self")


def test_nobody_acts_on_the_owner() -> None:
    assert run(target=Party(OWNER, 1)) == Refused("mod.refused.owner")
    assert run(actor=Party(OWNER, 99), target=Party(OWNER, 99)) == Refused("mod.refused.self")


def test_nobody_acts_on_the_bot() -> None:
    assert run(target=Party(BOT.user_id, 8)) == Refused("mod.refused.bot")


def test_the_owner_as_target_is_refused_even_outside_the_server() -> None:
    assert run("ban", target=Party(OWNER, None)) == Refused("mod.refused.owner")


def test_the_actor_must_be_strictly_above_the_target() -> None:
    assert run(target=Party(20, 4)) == Allowed()
    assert run(target=Party(20, 5)) == Refused("mod.refused.hierarchy")
    assert run(target=Party(20, 6)) == Refused("mod.refused.hierarchy")


def test_the_owner_skips_the_actor_hierarchy_only() -> None:
    owner = Party(OWNER, 0)

    assert run(actor=owner, target=Party(20, 7)) == Allowed()
    assert run(actor=owner, target=Party(20, 8)) == Refused("mod.refused.bot_hierarchy")


def test_the_bot_must_be_strictly_above_the_target() -> None:
    assert run(actor=Party(10, 20), target=Party(20, 7)) == Allowed()
    assert run(actor=Party(10, 20), target=Party(20, 8)) == Refused("mod.refused.bot_hierarchy")
    assert run(actor=Party(10, 20), target=Party(20, 9)) == Refused("mod.refused.bot_hierarchy")


def test_an_actor_with_no_role_position_is_refused() -> None:
    assert run(actor=Party(10, None)) == Refused("mod.refused.hierarchy")


def test_a_bot_with_no_role_position_is_refused() -> None:
    assert run(bot=Party(99, None)) == Refused("mod.refused.bot_hierarchy")


def test_an_administrator_target_needs_the_owner_or_an_administrator() -> None:
    admin = Party(20, 3, administrator=True)

    assert run(target=admin) == Refused("mod.refused.administrator")
    assert run(actor=Party(10, 5, administrator=True), target=admin) == Allowed()
    assert run(actor=Party(OWNER, 5), target=admin) == Allowed()


def test_an_administrator_still_respects_hierarchy() -> None:
    boss = Party(20, 9, administrator=True)

    assert run(actor=Party(10, 5, administrator=True), target=boss) == Refused(
        "mod.refused.hierarchy"
    )


def test_a_target_outside_the_server_skips_the_role_rules_only() -> None:
    outside = Party(20, None)

    assert run("ban", target=outside, actor=Party(10, None), bot=Party(99, None)) == Allowed()
    assert run("ban", target=outside, permissions=NONE) == Refused(
        "mod.refused.permission", "Ban Members"
    )
    assert run("ban", target=outside, bot_permissions=NONE) == Refused(
        "mod.refused.bot_permission", "Ban Members"
    )
    assert run("ban", target=Party(ACTOR.user_id, None)) == Refused("mod.refused.self")


def test_an_action_on_no_member_checks_permissions_only() -> None:
    assert run("purge", target=None, actor=Party(10, None), bot=Party(99, None)) == Allowed()
    assert run("lock", target=None, permissions=NONE) == Refused(
        "mod.refused.permission", "Manage Channels"
    )


def test_a_guild_without_a_known_owner_gives_nobody_owner_rights() -> None:
    assert run(owner_id=None, target=Party(20, 5)) == Refused("mod.refused.hierarchy")
    assert run(owner_id=None, actor=Party(OWNER, 0)) == Refused("mod.refused.hierarchy")


def test_an_unknown_action_is_an_error_not_an_allow() -> None:
    with pytest.raises(KeyError):
        run("bna")


def test_the_rules_never_allow_what_a_single_rule_forbids() -> None:
    # Exhaustive: over every combination of the facts, Allowed implies every rule holds.
    for perm, bot_perm, tpos, apos, bpos, admin_t, admin_a, who in itertools.product(
        (True, False),
        (True, False),
        (None, 1, 5, 9),
        (None, 1, 5, 9),
        (None, 1, 5, 9),
        (True, False),
        (True, False),
        ("other", "self", "owner", "bot"),
    ):
        target_id = {"other": 20, "self": 10, "owner": OWNER, "bot": 99}[who]
        actor = Party(10, apos, administrator=admin_a)
        result = run(
            "kick",
            permissions=ALL if perm else NONE,
            bot_permissions=ALL if bot_perm else NONE,
            actor=actor,
            target=Party(target_id, tpos, administrator=admin_t),
            bot=Party(99, bpos),
        )
        if not isinstance(result, Allowed):
            continue
        assert perm
        assert bot_perm
        assert who == "other"
        if tpos is not None:
            assert apos is not None
            assert apos > tpos
            assert bpos is not None
            assert bpos > tpos
            assert admin_a or not admin_t


def test_the_invite_permissions_are_the_base_plus_every_feature() -> None:
    value = modperms.invite_permissions()

    assert discord.Permissions(modperms.BASE_PERMISSIONS).is_subset(value)
    for names in modperms.FEATURE_PERMISSIONS.values():
        for name in names:
            assert getattr(value, name), name
    assert value.administrator is False
    assert value.send_messages is True


def test_a_single_feature_adds_only_its_permissions() -> None:
    value = modperms.invite_permissions("purge")

    assert (
        value.value == modperms.BASE_PERMISSIONS | discord.Permissions(manage_messages=True).value
    )


def test_the_readme_invite_matches_the_code() -> None:
    from pathlib import Path

    readme = Path(__file__).parents[1].joinpath("README.md").read_text(encoding="utf-8")

    assert f"permissions={modperms.invite_permissions().value}" in readme
    assert f"permissions={modperms.BASE_PERMISSIONS}" in readme


def test_the_plain_invite_value_is_what_the_readme_says_it_grants() -> None:
    perms = discord.Permissions(modperms.BASE_PERMISSIONS)

    granted = {name for name, on in perms if on}
    assert granted == {"read_messages", "send_messages", "embed_links", "read_message_history"}


def test_a_grant_link_preselects_the_server() -> None:
    url = modperms.invite_url(123, discord.Permissions(kick_members=True), guild_id=456)

    assert url == (
        "https://discord.com/oauth2/authorize?client_id=123&scope=bot+applications.commands"
        "&permissions=2&guild_id=456&disable_guild_select=true"
    )


def test_a_plain_link_has_no_server() -> None:
    url = modperms.invite_url("123", discord.Permissions(modperms.BASE_PERMISSIONS))

    assert url == (
        "https://discord.com/oauth2/authorize?client_id=123&scope=bot+applications.commands"
        "&permissions=84992"
    )


def test_permission_labels() -> None:
    assert modperms.permission_label("moderate_members") == "Moderate Members"


def test_every_moderation_permission_makes_a_moderator_and_nothing_else_does() -> None:
    for name in modperms.MODERATOR_PERMISSIONS:
        assert modperms.is_moderator(discord.Permissions(**{name: True})), name
    assert frozenset(ACTION_PERMISSION.values()) == modperms.MODERATOR_PERMISSIONS
    assert not modperms.is_moderator(discord.Permissions.none())
    assert not modperms.is_moderator(
        discord.Permissions(send_messages=True, manage_guild=True, view_audit_log=True)
    )
    assert modperms.is_moderator(discord.Permissions(administrator=True)) is True
