"""The moderation commands: refusals, confirmations, the confirm button and unban search (#232)."""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import discord
import pytest

from aha.cogs import moderation as cog_module
from aha.cogs.moderation import (
    ConfirmButton,
    CtxSpeaker,
    InteractionSpeaker,
    Moderation,
    parse_length,
    summary,
)
from aha.cogs.moderation import setup as moderation_setup
from aha.guildsettings_store import GuildSettings
from aha.jobstore import Job
from aha.modcasestore import EscalationRule, Pending
from aha.moderation import UNBAN_KIND, Outcome, Sanctions
from tests.helpers import Named, StubContext, StubInteraction, as_context, as_interaction
from tests.modfakes import FakeCases, FakeGuild, FakeMember, FakeUser, make_case

NOW = 1_900_000_000.0
NONCE = "0123456789abcdef"
ALL = discord.Permissions.all()


class FakeSettingsCache:
    def __init__(self, settings: GuildSettings) -> None:
        self.settings = settings

    async def get(self, guild_id: int) -> GuildSettings:
        return self.settings


class FakeBot:
    def __init__(self, db: Any = None) -> None:
        self.db = db
        self.guild_settings: Any = FakeSettingsCache(GuildSettings(11))
        self.cogs: list[Any] = []
        self.items: list[Any] = []
        self.scheduler: Any = None
        self.http = Named()
        self.users: dict[int, Any] = {}

    async def fetch_user(self, user_id: int, /) -> Any:
        found = self.users.get(user_id)
        if found is None:
            raise discord.NotFound(cast("Any", Named(status=404, reason="x")), "no such user")
        return found

    async def add_cog(self, cog: Any) -> None:
        self.cogs.append(cog)

    def add_dynamic_items(self, *items: Any) -> None:
        self.items.extend(items)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A bot with a database, fake stores and a frozen clock."""
    log: list[Any] = []
    cases = FakeCases(log)
    dbs: list[Any] = []

    def make_store(db: Any) -> FakeCases:
        dbs.append(db)
        return cases

    monkeypatch.setattr(cog_module, "ModCaseStore", make_store)
    monkeypatch.setattr(cog_module, "now", lambda: NOW)
    bot = FakeBot(db=Named())
    guild = FakeGuild(log=log)
    moderator = FakeMember(60, name="Mod", position=5, log=log)
    return Named(bot=bot, cases=cases, guild=guild, moderator=moderator, log=log, dbs=dbs)


def ctx_for(world: Any, *, permissions: discord.Permissions = ALL) -> StubContext:
    ctx = StubContext()
    ctx.guild = world.guild
    ctx.author = world.moderator
    ctx.permissions = permissions
    ctx.bot = world.bot
    return ctx


def run(world: Any, ctx: StubContext, name: str, *args: Any) -> None:
    cog = Moderation(cast("Any", world.bot))
    command = getattr(cog, name)
    asyncio.run(cast("Any", command.callback)(cog, as_context(ctx), *args))


def embed_of(ctx: StubContext) -> discord.Embed:
    ((_, kwargs),) = ctx.replies
    assert kwargs["ephemeral"] is True
    return cast("discord.Embed", kwargs["embed"])


def text(ctx: StubContext) -> str:
    return embed_of(ctx).description or ""


# ------------------------------------------------------------------------------- helpers


def test_a_length_must_parse_and_sit_between_the_bounds() -> None:
    low, high = timedelta(seconds=60), timedelta(days=28)

    assert parse_length("1m", low, high) == low
    assert parse_length("28d", low, high) == high
    assert parse_length("30s", low, high) is None
    assert parse_length("29d", low, high) is None
    assert parse_length("soon", low, high) is None


def test_the_summary_names_the_case_the_person_and_what_they_were_told() -> None:
    case = make_case(case_no=42)

    ok = summary(Outcome(case, "delivered"), "ban", 50, "en-US")
    assert (ok.description, ok.color.value if ok.color is not None else None) == (
        "Case #42: Banned <@50>. (They were told.)",
        0x57F287,
    )
    assert summary(Outcome(case, "closed"), "kick", 50, "en-US").description == (
        "Case #42: Kicked <@50>. (They could not be messaged: DMs closed.)"
    )
    assert summary(Outcome(case, "off"), "warn", 50, "en-US").description == (
        "Case #42: Warned <@50>. (They were not messaged: this server turned that off.)"
    )
    assert summary(Outcome(case, "none"), "unban", 50, "en-US").description == (
        "Case #42: Unbanned <@50>."
    )
    assert summary(Outcome(case, "none"), "unban", 50, "de").description == (
        "Fall #42: <@50> entbannt."
    )


def test_the_summary_warns_when_the_case_was_not_recorded_and_errors_when_nothing_happened() -> (
    None
):
    unrecorded = summary(
        Outcome(None, "none", warning="mod.warning.unrecorded"), "ban", 50, "en-US"
    )
    assert unrecorded.description == (
        "Banned <@50>.\nThe action went through, but the case could not be recorded. "
        "It is still in effect in Discord."
    )
    assert unrecorded.color is not None and unrecorded.color.value == 0xFEE75C
    failed = summary(Outcome(None, "none", error="mod.error.forbidden"), "ban", 50, "en-US")
    assert failed.color is not None and failed.color.value == 0xED4245
    assert failed.description is not None and failed.description.startswith("Discord refused")


# ----------------------------------------------------------------------------- immediate


def test_a_warning_goes_through_at_once_and_replies_with_the_case(world: Any) -> None:
    target = FakeMember(50, log=world.log)
    ctx = ctx_for(world)

    run(world, ctx, "warn", target, "spam")

    assert ctx.deferred == [True]
    assert text(ctx) == "Case #1: Warned <@50>. (They were told.)"
    assert world.log == ["dm", "case"]
    assert world.cases.opened[0]["reason"] == "spam"


def test_a_timeout_is_checked_for_its_length_and_applied(world: Any) -> None:
    target = FakeMember(50, log=world.log)
    ctx = ctx_for(world)

    run(world, ctx, "timeout", target, "2h", "calm down")

    assert text(ctx) == "Case #1: Timed out <@50>. (They were told.)"
    assert target.timeouts == [(timedelta(hours=2), {"reason": "Mod (60): calm down"})]
    assert (world.cases.opened[0]["duration_s"], world.cases.opened[0]["expires_at"]) == (
        7200,
        datetime.fromtimestamp(NOW, UTC) + timedelta(hours=2),
    )


@pytest.mark.parametrize("bad", ["59s", "29d", "later", "0"])
def test_a_timeout_outside_discords_limits_is_refused_with_the_range(world: Any, bad: str) -> None:
    target = FakeMember(50, log=world.log)
    ctx = ctx_for(world)

    run(world, ctx, "timeout", target, bad, "")

    assert text(ctx) == "Give a length like `30m`, `2h` or `7d`, from 1 minute(s) to 28 days."
    assert target.timeouts == [] and world.cases.opened == []


def test_a_timeout_can_be_ended(world: Any) -> None:
    target = FakeMember(50, log=world.log)
    ctx = ctx_for(world)

    run(world, ctx, "untimeout", target, "")

    assert text(ctx) == "Case #1: Ended the timeout of <@50>."
    assert target.timeouts == [(None, {"reason": "Mod (60): "})]


def test_unban_takes_a_numeric_id_and_lifts_the_ban(world: Any) -> None:
    ctx = ctx_for(world)

    run(world, ctx, "unban", " 50 ", "appealed")

    assert text(ctx) == "Case #1: Unbanned <@50>."
    ((name, (user,), kwargs),) = world.guild.calls
    assert (name, user.id, kwargs) == ("unban", 50, {"reason": "Mod (60): appealed"})
    assert world.cases.opened[0]["close_bans"] is True


@pytest.mark.parametrize("bad", ["", "abc", "-5", "50 60", "\u0665\u0660", "9" * 21, "0"])
def test_unban_refuses_anything_but_a_user_id(world: Any, bad: str) -> None:
    ctx = ctx_for(world)

    run(world, ctx, "unban", bad, "")

    assert text(ctx) == "Pick someone from the list, or give their numeric user id."
    assert world.guild.calls == []


def test_a_person_who_is_not_banned_is_explained(world: Any) -> None:
    world.guild.error = None
    original = world.guild.unban

    async def not_banned(user: Any, *, reason: str | None = None) -> None:
        await original(user, reason=reason)
        raise discord.NotFound(cast("Any", Named(status=404, reason="x")), "unknown ban")

    world.guild.unban = not_banned
    ctx = ctx_for(world)

    run(world, ctx, "unban", "50", "")

    assert text(ctx).startswith("Discord does not know that person")
    assert world.cases.opened == []


# ------------------------------------------------------------------------------ refusals


@pytest.mark.parametrize(
    ("setup", "expected"),
    [
        ("no_permission", "You need the Kick Members permission to do that."),
        ("self", "You can't do that to yourself."),
        ("owner", "You can't do that to the server's owner."),
        ("bot", "I won't do that to myself."),
        ("administrator", "Only the owner or an administrator can act on an administrator."),
        (
            "hierarchy",
            "You can't do that to someone whose highest role is the same as or above yours.",
        ),
        (
            "bot_hierarchy",
            "I can't do that to someone whose highest role is the same as or above mine.",
        ),
        ("bot_permission", "I'm missing the Kick Members permission."),
    ],
)
def test_every_refusal_from_the_permission_rules_reaches_the_moderator(
    world: Any, setup: str, expected: str
) -> None:
    target = FakeMember(50, position=1, log=world.log)
    permissions = ALL
    if setup == "no_permission":
        permissions = discord.Permissions.none()
    elif setup == "self":
        target = world.moderator
    elif setup == "owner":
        target = FakeMember(1, position=1, log=world.log)
    elif setup == "bot":
        target = world.guild.me
    elif setup == "administrator":
        target = FakeMember(50, position=1, administrator=True, log=world.log)
    elif setup == "hierarchy":
        target = FakeMember(50, position=5, log=world.log)
    elif setup == "bot_hierarchy":
        target = FakeMember(50, position=20, log=world.log)
        world.moderator._position = 30
    else:
        world.guild.me._perms = discord.Permissions.none()
    ctx = ctx_for(world, permissions=permissions)

    run(world, ctx, "kick", target, "reason")

    assert expected in text(ctx)
    colour = embed_of(ctx).color
    assert colour is not None and colour.value == 0xED4245
    assert world.cases.pending_created == [] and world.guild.calls == []


def test_a_refusal_applies_to_the_immediate_commands_too(world: Any) -> None:
    ctx = ctx_for(world, permissions=discord.Permissions.none())

    run(world, ctx, "warn", FakeMember(50, log=world.log), "")

    assert text(ctx) == "You need the Moderate Members permission to do that."
    assert world.cases.opened == []


def test_refusals_speak_the_moderators_language(world: Any) -> None:
    ctx = ctx_for(world, permissions=discord.Permissions.none())
    ctx.interaction = Named(locale=discord.Locale.german, guild_locale=None)

    run(world, ctx, "kick", FakeMember(50, log=world.log), "x")

    assert text(ctx) == "Dafür brauchst du die Berechtigung Kick Members."


def test_without_a_database_nothing_is_attempted(world: Any) -> None:
    world.bot.db = None
    ctx = ctx_for(world)

    run(world, ctx, "warn", FakeMember(50), "x")

    assert text(ctx) == "Moderation needs a server and a database; neither is available here."
    assert ctx.deferred == [True]


def test_outside_a_server_nothing_is_attempted(world: Any) -> None:
    ctx = ctx_for(world)
    ctx.guild = None

    run(world, ctx, "warn", FakeMember(50), "x")

    assert text(ctx).startswith("Moderation needs a server")


# ------------------------------------------------------------------------- confirmations


def test_a_reason_is_required_for_kick_ban_and_softban_but_not_the_rest(world: Any) -> None:
    for name, args in (
        ("kick", (FakeMember(50, log=world.log), "  ")),
        ("ban", (FakeUser(50), "")),
        ("softban", (FakeMember(50, log=world.log), "")),
    ):
        ctx = ctx_for(world)
        run(world, ctx, name, *args)
        assert text(ctx).startswith("A reason is required for kick, ban and softban")
    assert world.cases.pending_created == []

    ctx = ctx_for(world)
    run(world, ctx, "warn", FakeMember(50, log=world.log), "")
    assert text(ctx).startswith("Case #1")


def test_a_server_can_make_reasons_optional(world: Any) -> None:
    world.bot.guild_settings = FakeSettingsCache(GuildSettings(11, mod_require_reason=False))
    ctx = ctx_for(world)

    run(world, ctx, "kick", FakeMember(50, log=world.log), "")

    assert text(ctx) == "Kick <@50> from the server? They can rejoin."
    assert world.cases.pending_created[0]["reason"] == ""


def test_a_kick_waits_for_confirmation_and_does_nothing_yet(world: Any) -> None:
    target = FakeMember(50, log=world.log)
    ctx = ctx_for(world)

    run(world, ctx, "kick", target, " spamming ")

    assert text(ctx) == "Kick <@50> from the server? They can rejoin.\nReason: spamming"
    assert world.log == [] and world.guild.calls == [] and target.sent == []
    assert world.cases.pending_created == [
        {
            "guild_id": 11,
            "actor_id": 60,
            "target_id": 50,
            "action": "kick",
            "reason": "spamming",
            "duration_s": None,
            "delete_seconds": 0,
            "expires_at": datetime.fromtimestamp(NOW, UTC) + timedelta(minutes=2),
        }
    ]
    ((_, kwargs),) = ctx.replies
    (button,) = kwargs["view"].children
    assert button.custom_id == f"aha:mod:confirm:kick:50:60:{int(NOW) + 120}:{NONCE}"
    assert len(button.custom_id) <= 100
    assert button.item.label == "Confirm" and button.item.style == discord.ButtonStyle.danger
    assert kwargs["view"].timeout is None  # persistent


def test_a_ban_keeps_its_length_and_message_deletion_for_the_click(world: Any) -> None:
    ctx = ctx_for(world)

    run(world, ctx, "ban", FakeUser(50), "raid", "7d", 3)

    assert text(ctx) == "Ban <@50>? Press Confirm within 2 minutes.\nReason: raid"
    pending = world.cases.pending_created[0]
    assert (pending["action"], pending["duration_s"], pending["delete_seconds"]) == (
        "ban",
        7 * 86400,
        3 * 86400,
    )


def test_a_permanent_ban_has_no_duration(world: Any) -> None:
    ctx = ctx_for(world)

    run(world, ctx, "ban", FakeUser(50), "raid", None, 0)

    assert world.cases.pending_created[0]["duration_s"] is None


@pytest.mark.parametrize("bad", ["30s", "400d", "forever"])
def test_a_ban_length_outside_a_minute_to_a_year_is_refused(world: Any, bad: str) -> None:
    ctx = ctx_for(world)

    run(world, ctx, "ban", FakeUser(50), "raid", bad, 0)

    assert text(ctx) == "Give a length like `30m`, `2h` or `7d`, from 1 minute(s) to 365 days."
    assert world.cases.pending_created == []


def test_a_ban_can_target_someone_who_is_not_in_the_server(world: Any) -> None:
    ctx = ctx_for(world)

    run(world, ctx, "ban", FakeUser(50), "raid", None, 0)

    assert text(ctx).startswith("Ban <@50>?")  # no hierarchy to compare, rules 1 and 5 passed


def test_a_softban_confirmation_keeps_the_deletion_window(world: Any) -> None:
    ctx = ctx_for(world)

    run(world, ctx, "softban", FakeMember(50, log=world.log), "spam", 2)

    assert text(ctx).startswith("Softban <@50>: ban and at once unban")
    pending = world.cases.pending_created[0]
    assert (pending["action"], pending["delete_seconds"]) == ("softban", 2 * 86400)


def test_the_reason_in_the_prompt_cannot_ping_or_format(world: Any) -> None:
    ctx = ctx_for(world)

    run(world, ctx, "kick", FakeMember(50, log=world.log), "@everyone **x**")

    assert "\\*\\*x\\*\\*" in text(ctx)
    assert "@everyone" not in text(ctx).replace("@​everyone", "")


# ------------------------------------------------------------------------------- the click


class Click(StubInteraction):
    """A button press by ``world.moderator`` in ``world.guild``."""

    def __init__(self, world: Any, *, permissions: discord.Permissions = ALL) -> None:
        super().__init__(user_id=60)
        self.user: Any = world.moderator
        self.guild: Any = world.guild
        self.client: Any = world.bot
        self.permissions = permissions
        self.original: list[dict[str, Any]] = []
        outer = self

        async def edit_original_response(**kwargs: Any) -> None:
            outer.original.append(kwargs)

        self.edit_original_response = edit_original_response


def pending(**kwargs: Any) -> Pending:
    values: dict[str, Any] = {
        "nonce": NONCE,
        "guild_id": 11,
        "actor_id": 60,
        "target_id": 50,
        "action": "kick",
        "reason": "spam",
        "duration_s": None,
        "delete_seconds": 0,
        "expires_at": datetime.fromtimestamp(NOW, UTC),
    }
    values.update(kwargs)
    return Pending(**values)


def press(button: ConfirmButton, click: Click) -> None:
    asyncio.run(button.callback(as_interaction(click)))


def button_for(**kwargs: Any) -> ConfirmButton:
    values: dict[str, Any] = {
        "action": "kick",
        "target_id": 50,
        "actor_id": 60,
        "expires": int(NOW) + 60,
        "nonce": NONCE,
    }
    values.update(kwargs)
    return ConfirmButton(**values)


def refused_quietly(click: Click) -> str:
    """A press that found nothing to confirm answers on its own, leaving the message alone."""
    assert click.original == []  # the earlier press's answer is not overwritten
    ((kind, _, kwargs),) = click.sent
    assert kind == "followup" and kwargs["ephemeral"] is True
    return cast("str", kwargs["embed"].description)


def said(click: Click) -> str:
    ((kwargs),) = click.original
    assert kwargs["view"] is None  # the button goes, so it cannot be pressed twice
    return cast("str", kwargs["embed"].description)


def test_the_template_and_rebuild_use_only_the_custom_id() -> None:
    pattern = ConfirmButton.__discord_ui_compiled_template__.pattern
    match = re.fullmatch(pattern, f"aha:mod:confirm:softban:50:60:1900000100:{NONCE}")
    assert match is not None

    button = asyncio.run(
        ConfirmButton.from_custom_id(as_interaction(StubInteraction()), cast("Any", Named()), match)
    )

    assert (button.action, button.target_id, button.actor_id, button.expires, button.nonce) == (
        "softban",
        50,
        60,
        1_900_000_100,
        NONCE,
    )
    assert re.fullmatch(pattern, f"aha:mod:confirm:warn:50:60:1:{NONCE}") is None
    assert re.fullmatch(pattern, "aha:mod:confirm:kick:50:60:1:short") is None


def test_only_the_moderator_who_asked_can_press_it(world: Any) -> None:
    click = Click(world)
    click.user = FakeMember(61)

    allowed = asyncio.run(button_for().interaction_check(as_interaction(click)))

    assert allowed is False
    assert click.sent[0][1] == "This confirmation isn't yours."
    assert click.original == [] and world.cases.pending_taken == []


def test_pressing_it_kicks_after_the_dm_and_records_the_case(world: Any) -> None:
    target = FakeMember(50, log=world.log)
    world.guild.known[50] = target
    world.cases.pending = pending()
    click = Click(world)

    press(button_for(), click)

    assert click.deferred == [False]
    assert world.log == ["dm", "kick", "case"]
    assert world.guild.calls == [("kick", (target,), {"reason": "Mod (60): spam"})]
    assert said(click) == "Case #1: Kicked <@50>. (They were told.)"
    assert world.cases.pending_taken == [(NONCE, 11, 60, datetime.fromtimestamp(NOW, UTC))]


def test_the_temporary_ban_from_the_prompt_is_carried_out_with_its_length(world: Any) -> None:
    target = FakeUser(50, log=world.log)
    world.bot.users[50] = target
    world.cases.pending = pending(action="ban", duration_s=86400, delete_seconds=172800)
    click = Click(world)

    press(button_for(action="ban"), click)

    assert world.guild.calls == [
        ("ban", (target,), {"reason": "Mod (60): spam", "delete_message_seconds": 172800})
    ]
    case = world.cases.opened[0]
    assert (case["duration_s"], case["job_kind"], case["job_user_id"]) == (86400, UNBAN_KIND, 50)
    assert said(click) == "Case #1: Banned <@50>. (They were told.)"


def test_the_click_respects_the_servers_dm_setting(world: Any) -> None:
    world.guild.known[50] = FakeMember(50, log=world.log)
    world.cases.pending = pending()
    world.bot.guild_settings = FakeSettingsCache(GuildSettings(11, mod_dm=False))
    click = Click(world)

    press(button_for(), click)

    assert "dm" not in world.log
    assert said(click).endswith("(They were not messaged: this server turned that off.)")


def test_the_click_answers_in_the_moderators_language(world: Any) -> None:
    world.guild.known[50] = FakeMember(50, log=world.log)
    world.cases.pending = pending()
    click = Click(world)
    click.locale = discord.Locale.german

    press(button_for(), click)

    assert said(click) == "Fall #1: <@50> gekickt. (Die Person wurde benachrichtigt.)"


def test_a_press_after_the_expiry_does_nothing(world: Any) -> None:
    world.cases.pending = pending()
    click = Click(world)

    press(button_for(expires=int(NOW) - 1), click)

    assert (
        refused_quietly(click)
        == "This confirmation expired or was already used. Run the command again."
    )
    assert world.cases.pending_taken == [] and world.guild.calls == []


def test_a_press_at_exactly_the_expiry_still_works(world: Any) -> None:
    world.guild.known[50] = FakeMember(50, log=world.log)
    world.cases.pending = pending()
    click = Click(world)

    press(button_for(expires=int(NOW)), click)

    assert said(click).startswith("Case #1")


@pytest.mark.parametrize(
    "stored",
    [None, pending(target_id=51), pending(action="ban")],
    ids=["used", "other-target", "other-action"],
)
def test_a_confirmation_that_is_gone_or_does_not_match_is_refused(
    world: Any, stored: Pending | None
) -> None:
    world.guild.known[50] = FakeMember(50, log=world.log)
    world.cases.pending = stored
    click = Click(world)

    press(button_for(), click)

    assert refused_quietly(click).startswith("This confirmation expired or was already used")
    assert world.guild.calls == []


def test_the_press_checks_roles_again_with_fresh_data(world: Any) -> None:
    world.guild.known[50] = FakeMember(50, position=7, log=world.log)  # promoted since the prompt
    world.cases.pending = pending()
    click = Click(world)

    press(button_for(), click)

    assert said(click).startswith("You can't do that to someone whose highest role")
    assert world.guild.calls == [] and world.log == []


def test_the_press_checks_the_permission_again(world: Any) -> None:
    world.guild.known[50] = FakeMember(50, log=world.log)
    world.cases.pending = pending()
    click = Click(world, permissions=discord.Permissions.none())

    press(button_for(), click)

    assert said(click) == "You need the Kick Members permission to do that."
    assert world.guild.calls == []


def test_a_person_who_no_longer_exists_is_explained(world: Any) -> None:
    world.cases.pending = pending(action="ban")
    click = Click(world)

    press(button_for(action="ban"), click)

    assert said(click).startswith("Discord does not know that person")


def test_a_banned_person_who_left_is_fetched_as_a_user(world: Any) -> None:
    world.guild.known[50] = discord.NotFound(cast("Any", Named(status=404, reason="x")), "left")
    target = FakeUser(50, log=world.log)
    world.bot.users[50] = target
    world.cases.pending = pending(action="ban")
    click = Click(world)

    press(button_for(action="ban"), click)

    assert world.guild.calls[0][1] == (target,)


def test_without_a_database_the_press_says_so(world: Any) -> None:
    world.bot.db = None
    click = Click(world)

    press(button_for(), click)

    assert said(click) == "Moderation needs a server and a database; neither is available here."


def test_outside_a_server_the_press_says_so(world: Any) -> None:
    click = Click(world)
    click.guild = None

    press(button_for(), click)

    assert said(click).startswith("Moderation needs a server")


# -------------------------------------------------------------------------- unban search


def entry(user_id: int, name: str) -> Any:
    return Named(user=Named(id=user_id, name=name))


def search(world: Any, current: str, *, ban_members: bool = True) -> list[tuple[str, str]]:
    cog = Moderation(cast("Any", world.bot))
    interaction: Any = StubInteraction()
    interaction.guild = world.guild
    interaction.permissions = discord.Permissions(ban_members=ban_members)
    choices = asyncio.run(cast("Any", cog).unban_autocomplete(interaction, current))
    return [(choice.name, choice.value) for choice in choices]


def test_the_unban_search_matches_a_name_or_id_prefix_and_shows_the_id(world: Any) -> None:
    world.guild.ban_entries = [entry(5001, "Alice"), entry(5002, "alan"), entry(7001, "Bob")]

    assert search(world, "al") == [("Alice (5001)", "5001"), ("alan (5002)", "5002")]
    assert search(world, "700") == [("Bob (7001)", "7001")]
    assert search(world, "") == [
        ("Alice (5001)", "5001"),
        ("alan (5002)", "5002"),
        ("Bob (7001)", "7001"),
    ]
    assert search(world, "zzz") == []


def test_the_unban_search_stops_at_discords_limit_of_choices(world: Any) -> None:
    world.guild.ban_entries = [entry(1000 + n, f"user{n}") for n in range(40)]

    assert len(search(world, "user")) == 25


def test_the_unban_search_shows_nothing_to_someone_who_cannot_ban(world: Any) -> None:
    world.guild.ban_entries = [entry(5001, "Alice")]

    assert search(world, "", ban_members=False) == []


def test_the_unban_search_survives_a_discord_error(world: Any) -> None:
    world.guild.ban_error = discord.HTTPException(cast("Any", Named(status=500, reason="x")), "x")

    assert search(world, "a") == []


def test_the_unban_search_outside_a_server_is_empty(world: Any) -> None:
    cog = Moderation(cast("Any", world.bot))
    interaction = StubInteraction(guild=False)

    assert asyncio.run(cast("Any", cog).unban_autocomplete(interaction, "a")) == []


# ---------------------------------------------------------------------- job and setup


def test_the_cog_hands_the_temporary_ban_job_to_the_sanctions_with_the_bots_rest_client(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Any] = []

    class FakeSanctions:
        def __init__(self, store: Any) -> None:
            seen.append(store)

        async def end_temporary_ban(self, job: Job, http: Any) -> None:
            seen.append((job, http))

    monkeypatch.setattr(cog_module, "Sanctions", FakeSanctions)
    job = Job(5, UNBAN_KIND, datetime.now(UTC), 50, 11, {"case_no": 1}, 1)

    asyncio.run(Moderation(cast("Any", world.bot)).end_ban(job))

    assert seen == [world.cases, (job, world.bot.http)]


def test_the_job_does_nothing_without_a_database(world: Any) -> None:
    world.bot.db = None
    job = Job(5, UNBAN_KIND, datetime.now(UTC), 50, 11, {"case_no": 1}, 1)

    asyncio.run(Moderation(cast("Any", world.bot)).end_ban(job))  # nothing to assert but no error


def test_setup_registers_the_button_the_cog_and_the_job_handler(world: Any) -> None:
    registered: list[tuple[str, Any]] = []
    world.bot.scheduler = Named(register=lambda kind, handler: registered.append((kind, handler)))

    asyncio.run(moderation_setup(cast("Any", world.bot)))

    assert world.bot.items == [ConfirmButton]
    (cog,) = world.bot.cogs
    assert registered == [(UNBAN_KIND, cog.end_ban)]


def test_setup_without_a_scheduler_still_adds_the_commands(world: Any) -> None:
    asyncio.run(moderation_setup(cast("Any", world.bot)))

    assert len(world.bot.cogs) == 1


def test_the_commands_are_hidden_from_members_and_guild_only() -> None:
    expected = {
        "warn": "moderate_members",
        "timeout": "moderate_members",
        "untimeout": "moderate_members",
        "kick": "kick_members",
        "ban": "ban_members",
        "softban": "ban_members",
        "unban": "ban_members",
    }
    for name, permission in expected.items():
        command = getattr(Moderation, name)
        assert command.extras["category"] == "Admin"
        assert command.app_command.guild_only is True
        assert command.app_command.default_permissions == discord.Permissions(**{permission: True})


# ------------------------------------------------------------ review fixes (#232)


def test_a_prefix_ban_of_a_member_still_meets_the_hierarchy_rules(world: Any) -> None:
    """A prefix command resolves a User even for a member; roles are fetched before the check."""
    boss = FakeMember(50, position=9, log=world.log)  # above the moderator (5)
    world.guild.known[50] = boss
    ctx = ctx_for(world)

    run(world, ctx, "ban", FakeUser(50), "raid", None, 0)

    assert text(ctx).startswith("You can't do that to someone whose highest role")
    assert world.cases.pending_created == []


def test_a_member_fetched_for_a_ban_is_the_target_that_is_confirmed(world: Any) -> None:
    world.guild.known[50] = FakeMember(50, position=1, log=world.log)
    ctx = ctx_for(world)

    run(world, ctx, "ban", FakeUser(50), "raid", None, 0)

    assert text(ctx).startswith("Ban <@50>?")


def test_a_double_click_does_not_overwrite_the_first_answer(world: Any) -> None:
    world.guild.known[50] = FakeMember(50, log=world.log)
    world.cases.pending = pending()
    first = Click(world)
    press(button_for(), first)
    assert said(first).startswith("Case #1")
    world.cases.pending = None  # the row is gone: the second press finds nothing
    second = Click(world)

    press(button_for(), second)

    assert second.original == []  # nothing edited, so the first answer stays on the message
    assert second.sent[0][0] == "followup"


def test_a_refused_action_still_tells_the_moderator_the_person_was_messaged() -> None:
    sent = summary(Outcome(None, "delivered", error="mod.error.forbidden"), "ban", 50, "en-US")
    silent = summary(Outcome(None, "off", error="mod.error.forbidden"), "ban", 50, "en-US")

    assert sent.description is not None and sent.description.endswith(
        " They had already been messaged."
    )
    assert silent.description is not None
    assert "messaged" not in silent.description


def test_the_ban_list_is_read_once_for_a_burst_of_keystrokes(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ticks = iter([100.0, 100.0, 101.0, 101.0])
    monkeypatch.setattr(cog_module, "monotonic", lambda: next(ticks))
    reads: list[int] = []
    original = world.guild.bans

    def counting(**kwargs: Any) -> Any:
        reads.append(1)
        return original(**kwargs)

    world.guild.bans = counting
    world.guild.ban_entries = [entry(5001, "Alice")]
    cog = Moderation(cast("Any", world.bot))
    interaction: Any = StubInteraction()
    interaction.guild = world.guild
    interaction.permissions = discord.Permissions(ban_members=True)

    for typed in ("a", "al"):
        asyncio.run(cast("Any", cog).unban_autocomplete(interaction, typed))

    assert reads == [1]


def test_the_ban_list_is_read_again_after_it_goes_stale(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ticks = iter([100.0, 200.0, 200.0])  # store, then a stale check, then store again
    monkeypatch.setattr(cog_module, "monotonic", lambda: next(ticks))
    world.guild.ban_entries = [entry(5001, "Alice")]
    cog = Moderation(cast("Any", world.bot))
    interaction: Any = StubInteraction()
    interaction.guild = world.guild
    interaction.permissions = discord.Permissions(ban_members=True)
    asyncio.run(cast("Any", cog).unban_autocomplete(interaction, "a"))
    world.guild.ban_entries = [entry(5001, "Alice"), entry(5002, "Alan")]

    names = asyncio.run(cast("Any", cog).unban_autocomplete(interaction, "a"))

    assert [choice.value for choice in names] == ["5001", "5002"]


def test_the_ban_cache_forgets_its_oldest_server_when_full(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cog_module, "BAN_CACHE_GUILDS", 2)
    cog = Moderation(cast("Any", world.bot))
    for guild_id in (1, 2, 3):
        guild = FakeGuild(guild_id)
        guild.ban_entries = [entry(5001, "Alice")]
        asyncio.run(cog._banned(guild))

    assert list(cog._ban_cache) == [2, 3]


# ------------------------------------------------------------- mutation-killing details


def german_ctx(world: Any, **kwargs: Any) -> StubContext:
    ctx = ctx_for(world, **kwargs)
    ctx.interaction = Named(locale=discord.Locale.german, guild_locale=None)
    return ctx


def german(click: Click) -> Click:
    click.locale = discord.Locale.german
    return click


def test_the_stores_are_built_on_the_bots_own_database(world: Any) -> None:
    run(world, ctx_for(world), "warn", FakeMember(50, log=world.log), "x")
    world.guild.known[50] = FakeMember(50, log=world.log)
    world.cases.pending = pending()
    press(button_for(), Click(world))

    assert world.dbs == [world.bot.db, world.bot.db]
    run(world, ctx_for(world), "warn", FakeMember(50, log=world.log), "x")
    assert world.dbs[-1] is world.bot.db


def test_the_settings_are_read_for_the_servers_own_id(world: Any) -> None:
    class Spy(FakeSettingsCache):
        def __init__(self) -> None:
            super().__init__(GuildSettings(11))
            self.asked: list[int] = []

        async def get(self, guild_id: int) -> GuildSettings:
            self.asked.append(guild_id)
            return await super().get(guild_id)

    spy = Spy()
    world.bot.guild_settings = spy
    run(world, ctx_for(world), "warn", FakeMember(50, log=world.log), "x")
    world.guild.known[50] = FakeMember(50, log=world.log)
    world.cases.pending = pending()
    press(button_for(), Click(world))

    assert spy.asked == [11, 11]


def test_without_a_settings_cache_the_defaults_apply(world: Any) -> None:
    world.bot.guild_settings = None

    settings = asyncio.run(cog_module.settings_of(cast("Any", world.bot), 11))

    assert settings == GuildSettings(11)
    assert settings.guild_id == 11


def test_the_dm_setting_applies_to_the_commands_that_act_at_once(world: Any) -> None:
    world.bot.guild_settings = FakeSettingsCache(GuildSettings(11, mod_dm=False))
    target = FakeMember(50, log=world.log)
    ctx = ctx_for(world)

    run(world, ctx, "warn", target, "x")

    assert target.sent == []
    assert text(ctx).endswith("(They were not messaged: this server turned that off.)")


def test_a_ban_of_someone_who_is_not_in_the_server_still_cannot_target_the_owner(
    world: Any,
) -> None:
    owner = FakeUser(1)  # the server's owner, resolved as a plain user
    ctx = ctx_for(world)

    run(world, ctx, "ban", owner, "x", None, 0)

    assert text(ctx) == "You can't do that to the server's owner."


def test_the_commands_log_one_audit_record_with_the_action_name(
    world: Any, caplog: pytest.LogCaptureFixture
) -> None:
    world.guild.known[50] = FakeMember(50, log=world.log)
    world.cases.pending = pending()
    with caplog.at_level("INFO", logger="aha.audit"):
        run(world, ctx_for(world), "warn", FakeMember(50, log=world.log), "x")
        press(button_for(), Click(world))

    records = [r for r in caplog.records if r.name == "aha.audit"]
    assert [r.message for r in records] == ["Moderation action taken"] * 2
    assert [(r.__dict__["event"], r.__dict__["moderation"]) for r in records] == [
        ("moderation.action", "warn"),
        ("moderation.action", "kick"),
    ]


def test_the_press_checks_the_moderator_who_asked_passes(world: Any) -> None:
    allowed = asyncio.run(button_for().interaction_check(as_interaction(Click(world))))

    assert allowed is True


def test_the_confirmation_is_in_the_moderators_language_from_prompt_to_click(
    world: Any,
) -> None:
    ctx = german_ctx(world)
    run(world, ctx, "kick", FakeMember(50, log=world.log), "Spam")
    ((_, kwargs),) = ctx.replies
    assert text(ctx) == "<@50> vom Server kicken? Die Person kann wieder beitreten.\nGrund: Spam"
    (button,) = kwargs["view"].children
    assert button.item.label == "Bestätigen"

    world.guild.known[50] = FakeMember(50, log=world.log)
    world.cases.pending = pending()
    click = german(Click(world))
    press(button_for(locale="de"), click)
    assert said(click) == "Fall #1: <@50> gekickt. (Die Person wurde benachrichtigt.)"


def test_every_refusal_on_the_way_speaks_german(world: Any) -> None:
    ctx = german_ctx(world)
    run(world, ctx, "kick", FakeMember(50, log=world.log), "")
    assert text(ctx).startswith("Für Kick, Bann und Softban ist ein Grund nötig")

    ctx = german_ctx(world)
    run(world, ctx, "timeout", FakeMember(50, log=world.log), "soon", "")
    assert text(ctx) == "Gib eine Dauer wie `30m`, `2h` oder `7d` an, von 1 Minute(n) bis 28 Tagen."

    world.bot.db = None
    ctx = german_ctx(world)
    run(world, ctx, "warn", FakeMember(50), "")
    assert (
        text(ctx) == "Moderation braucht einen Server und eine Datenbank; hier ist beides nicht da."
    )


def test_every_failure_of_the_click_speaks_german(world: Any) -> None:
    world.bot.db = None
    click = german(Click(world))
    press(button_for(), click)
    assert said(click).startswith("Moderation braucht einen Server")
    world.bot.db = Named()

    world.cases.pending = None
    click = german(Click(world))
    press(button_for(), click)
    assert refused_quietly(click).startswith("Diese Bestätigung ist abgelaufen")

    world.cases.pending = pending(action="ban")
    click = german(Click(world))
    press(button_for(action="ban"), click)
    assert said(click).startswith("Discord kennt die Person nicht")

    world.guild.known[50] = FakeMember(50, position=7, log=world.log)
    world.cases.pending = pending()
    click = german(Click(world))
    press(button_for(), click)
    assert said(click).startswith("Das kannst du bei niemandem tun")

    other = german(Click(world))
    other.user = FakeMember(61)
    assert asyncio.run(button_for().interaction_check(as_interaction(other))) is False
    assert other.sent[0][1] == "Diese Bestätigung gehört dir nicht."


def test_a_summary_in_german_covers_the_error_dm_note_and_warning() -> None:
    sent = summary(Outcome(None, "delivered", error="mod.error.failed"), "ban", 50, "de")
    assert sent.description == (
        "Discord konnte das gerade nicht tun. Es wurde nichts aufgezeichnet; versuche es erneut. "
        "Die Person war schon benachrichtigt worden."
    )
    warned = summary(
        Outcome(make_case(case_no=2), "none", warning="mod.warning.softban_stuck"), "ban", 50, "de"
    )
    assert warned.description == (
        "Fall #2: <@50> gebannt.\nDer Bann ging durch, das Entbannen schlug fehl, die Person "
        "bleibt also gebannt. Heb ihn mit `/unban` auf."
    )


def test_the_error_note_is_added_to_the_error_not_in_its_place() -> None:
    sent = summary(Outcome(None, "delivered", error="mod.error.forbidden"), "ban", 50, "en-US")

    assert sent.description == (
        "Discord refused: Aha lacks the permission or its role is too low. `/modsetup` shows what "
        "is missing. They had already been messaged."
    )


def test_the_ban_list_is_asked_for_up_to_a_thousand_entries(world: Any) -> None:
    world.guild.ban_entries = [entry(5001, "Alice")]
    cog = Moderation(cast("Any", world.bot))
    interaction: Any = StubInteraction()
    interaction.guild = world.guild
    interaction.permissions = discord.Permissions(ban_members=True)

    asyncio.run(cast("Any", cog).unban_autocomplete(interaction, "a"))

    assert world.guild.bans_calls == [{"limit": 1000}]


def test_the_ban_list_is_stale_exactly_at_its_age_limit(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ticks = iter([100.0, 115.0, 115.0])
    monkeypatch.setattr(cog_module, "monotonic", lambda: next(ticks))
    world.guild.ban_entries = [entry(5001, "Alice")]
    cog = Moderation(cast("Any", world.bot))
    interaction: Any = StubInteraction()
    interaction.guild = world.guild
    interaction.permissions = discord.Permissions(ban_members=True)

    asyncio.run(cast("Any", cog).unban_autocomplete(interaction, "a"))
    asyncio.run(cast("Any", cog).unban_autocomplete(interaction, "a"))

    assert len(world.guild.bans_calls) == 2


def test_the_job_handler_uses_the_bots_database_and_the_cog_keeps_its_bot(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Quiet:
        def __init__(self, store: Any) -> None:
            pass

        async def end_temporary_ban(self, job: Job, http: Any) -> None:
            pass

    monkeypatch.setattr(cog_module, "Sanctions", Quiet)
    job = Job(5, UNBAN_KIND, datetime.now(UTC), 50, 11, {"case_no": 1}, 1)
    asyncio.run(Moderation(cast("Any", world.bot)).end_ban(job))
    asyncio.run(moderation_setup(cast("Any", world.bot)))

    assert world.dbs == [world.bot.db]
    assert world.bot.cogs[0].bot is world.bot


# --------------------------------------------------------------------- the speakers


def test_a_command_speaker_reads_who_asks_and_answers_privately(world: Any) -> None:
    ctx = ctx_for(world)
    ctx.interaction = Named(locale=discord.Locale.german, guild_locale=None)
    speaker = CtxSpeaker(as_context(ctx))

    asyncio.run(speaker.defer())
    asyncio.run(speaker.say(discord.Embed(description="a")))
    asyncio.run(speaker.say(discord.Embed(description="b"), view=discord.ui.View()))

    assert (speaker.guild, speaker.author, speaker.permissions) == (
        world.guild,
        world.moderator,
        ALL,
    )
    assert speaker.locale == "de" and ctx.deferred == [True]
    (_, plain), (_, with_view) = ctx.replies
    assert plain["ephemeral"] is True and "view" not in plain
    assert with_view["ephemeral"] is True and isinstance(with_view["view"], discord.ui.View)
    assert plain["embed"].description == "a" and with_view["embed"].description == "b"


class FormInteraction(StubInteraction):
    def __init__(self, world: Any, *, done: bool = False) -> None:
        super().__init__(user_id=60, done=done)
        self.user: Any = world.moderator
        self.guild: Any = world.guild
        self.permissions = ALL
        self.locale = discord.Locale.german


def test_an_interaction_speaker_reads_who_asks_and_defers_once(world: Any) -> None:
    fresh = FormInteraction(world)
    speaker = InteractionSpeaker(as_interaction(fresh))

    asyncio.run(speaker.defer())

    assert (speaker.guild, speaker.author, speaker.permissions) == (
        world.guild,
        world.moderator,
        ALL,
    )
    assert speaker.locale == "de" and fresh.deferred == [True]
    assert fresh.thinking == [True]  # shows "Aha is thinking…" while the action runs
    answered = FormInteraction(world, done=True)
    asyncio.run(InteractionSpeaker(as_interaction(answered)).defer())
    assert answered.deferred == []  # already acknowledged: nothing more to send


def test_an_interaction_speaker_answers_privately_with_or_without_buttons(world: Any) -> None:
    interaction = FormInteraction(world, done=True)
    speaker = InteractionSpeaker(as_interaction(interaction))

    asyncio.run(speaker.say(discord.Embed(description="a")))
    asyncio.run(speaker.say(discord.Embed(description="b"), view=discord.ui.View()))

    (first, second) = interaction.sent
    assert first[0] == "followup" and first[2]["ephemeral"] is True and "view" not in first[2]
    assert first[2]["embed"].description == "a"
    assert second[2]["ephemeral"] is True and isinstance(second[2]["view"], discord.ui.View)
    assert second[2]["embed"].description == "b"
    assert first[2]["allowed_mentions"].users is False


# ------------------------------------------------------- warnings and escalation (#235)


def test_a_warning_counts_for_the_days_the_server_chose(world: Any) -> None:
    world.bot.guild_settings = FakeSettingsCache(GuildSettings(11, warn_expiry_days=30))
    ctx = ctx_for(world)

    run(world, ctx, "warn", FakeMember(50, log=world.log), "x")

    assert world.cases.opened[0]["expires_at"] == datetime.fromtimestamp(NOW, UTC) + timedelta(
        days=30
    )


def test_a_warning_that_reaches_a_threshold_is_followed_by_aha_acting(world: Any) -> None:
    world.cases.warn_count = 3
    world.cases.warn_rule = EscalationRule(3, "kick", None)
    target = FakeMember(50, position=1, log=world.log)
    ctx = ctx_for(world)

    run(world, ctx, "warn", target, "third time")

    warned, escalated = ctx.replies
    assert warned[1]["embed"].description == "Case #1: Warned <@50>. (They were told.)"
    embed = escalated[1]["embed"]
    assert embed.title == "Escalation after 3 active warnings"
    assert embed.description == "Case #2: Kicked <@50>. (They were told.)"
    assert escalated[1]["ephemeral"] is True
    ((name, (kicked,), kwargs),) = world.guild.calls
    assert (name, kicked, kwargs["reason"]) == (
        "kick",
        target,
        "Aha (99): Escalation after case #1: 3 active warnings",
    )
    assert world.cases.opened[1]["source"] == "escalation"


def test_a_warning_below_a_threshold_is_just_a_warning(world: Any) -> None:
    world.cases.warn_count = 2
    ctx = ctx_for(world)

    run(world, ctx, "warn", FakeMember(50, log=world.log), "x")

    assert len(ctx.replies) == 1 and world.guild.calls == []


def test_a_moderator_who_may_only_warn_cannot_get_someone_banned_by_warning_them(
    world: Any,
) -> None:
    world.cases.warn_count = 5
    world.cases.warn_rule = EscalationRule(5, "ban", None)
    ctx = ctx_for(world, permissions=discord.Permissions(moderate_members=True))

    run(world, ctx, "warn", FakeMember(50, position=1, log=world.log), "x")

    warned, skipped = ctx.replies
    assert warned[1]["embed"].description.startswith("Case #1: Warned")
    assert skipped[1]["embed"].title == "Escalation after 5 active warnings"
    assert skipped[1]["embed"].description == (
        "Case #2: Added a staff note about <@50>.\nThe warning reached an escalation threshold, "
        "but the moderator who issued it could not do that themselves, so nothing was done. A "
        "staff note in the mod log says why."
    )
    assert world.guild.calls == []
    assert world.cases.opened[1]["action"] == "note"


def test_escalation_speaks_the_moderators_language_and_honours_the_dm_setting(world: Any) -> None:
    world.cases.warn_count = 3
    world.cases.warn_rule = EscalationRule(3, "kick", None)
    world.bot.guild_settings = FakeSettingsCache(GuildSettings(11, mod_dm=False))
    target = FakeMember(50, position=1, log=world.log)
    ctx = german_ctx(world)

    run(world, ctx, "warn", target, "x")

    assert ctx.replies[1][1]["embed"].title == "Eskalation nach 3 aktiven Verwarnungen"
    assert target.sent == []
    assert ctx.replies[1][1]["embed"].description.endswith(
        "(Die Person wurde nicht benachrichtigt: Der Server hat das abgeschaltet.)"
    )


def test_the_menu_warning_escalates_through_the_same_flow(world: Any) -> None:
    world.cases.warn_count = 3
    world.cases.warn_rule = EscalationRule(3, "timeout", 3600)
    target = FakeMember(50, position=1, log=world.log)
    interaction = FormInteraction(world, done=True)
    interaction.locale = None
    speaker = InteractionSpeaker(as_interaction(interaction))
    cog = Moderation(cast("Any", world.bot))

    asyncio.run(cog.run_action(speaker, "warn", target, "x"))

    assert target.timeouts == [
        (timedelta(hours=1), {"reason": "Aha (99): Escalation after case #1: 3 active warnings"})
    ]
    assert [m[2]["embed"].title for m in interaction.sent][
        -1
    ] == "Escalation after 3 active warnings"


def test_an_escalation_that_could_not_be_recorded_still_says_what_was_done(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.cases.warn_count = 3
    world.cases.warn_rule = EscalationRule(3, "kick", None)
    target = FakeMember(50, position=1, log=world.log)
    original = world.cases.open_case

    async def failing(guild_id: int, action: str, **kwargs: Any) -> Any:
        raise RuntimeError("down")

    monkeypatch.setattr(world.cases, "open_case", failing)
    ctx = ctx_for(world)

    run(world, ctx, "warn", target, "x")

    assert original is not failing
    embed = ctx.replies[1][1]["embed"]
    assert embed.description == (
        "Kicked <@50>. (They were told.)\nThe action went through, but the case could not be "
        "recorded. It is still in effect in Discord."
    )
    assert world.guild.calls[0][0] == "kick"


def test_an_escalation_is_audited_with_its_action(
    world: Any, caplog: pytest.LogCaptureFixture
) -> None:
    world.cases.warn_count = 3
    world.cases.warn_rule = EscalationRule(3, "timeout", 3600)
    target = FakeMember(50, position=1, log=world.log)

    with caplog.at_level("INFO", logger="aha.audit"):
        run(world, ctx_for(world), "warn", target, "x")

    records = [r for r in caplog.records if r.message == "Escalation ran"]
    assert [(r.__dict__["event"], r.__dict__["moderation"]) for r in records] == [
        ("moderation.escalation", "timeout")
    ]


def test_a_threshold_reached_by_someone_who_left_is_noted_not_dropped(world: Any) -> None:
    world.cases.warn_count = 3
    world.cases.warn_rule = EscalationRule(3, "kick", None)
    ctx = ctx_for(world)

    cog = Moderation(cast("Any", world.bot))
    asyncio.run(cog.run_action(CtxSpeaker(as_context(ctx)), "warn", FakeUser(50), "x"))

    assert world.guild.calls == []
    note = world.cases.opened[1]
    assert (note["action"], note["source"], note["moderator_id"]) == ("note", "escalation", 99)
    assert note["reason"] == "Escalation to kick after case #1 skipped: not_in_server"
    escalated = ctx.replies[1][1]["embed"]
    assert escalated.title == "Escalation after 3 active warnings"
    assert note["target_id"] == 50 and note["guild_id"] == 11
    assert escalated.description == (
        "Case #2: Added a staff note about <@50>.\nThe warning reached an escalation threshold, "
        "but the moderator who issued it could not do that themselves, so nothing was done. A "
        "staff note in the mod log says why."
    )


def test_that_note_speaks_the_moderators_language(world: Any) -> None:
    world.cases.warn_count = 3
    world.cases.warn_rule = EscalationRule(3, "kick", None)
    ctx = german_ctx(world)

    cog = Moderation(cast("Any", world.bot))
    asyncio.run(cog.run_action(CtxSpeaker(as_context(ctx)), "warn", FakeUser(50), "x"))

    embed = ctx.replies[1][1]["embed"]
    assert embed.title == "Eskalation nach 3 aktiven Verwarnungen"
    assert embed.description.startswith("Fall #2: Team-Notiz über <@50> angelegt.")


def test_an_escalation_that_discord_refuses_leaves_a_note_and_tells_the_moderator(
    world: Any,
) -> None:
    world.cases.warn_count = 3
    world.cases.warn_rule = EscalationRule(3, "kick", None)
    world.guild.error = discord.Forbidden(cast("Any", Named(status=403, reason="x")), "no")
    ctx = ctx_for(world)

    run(world, ctx, "warn", FakeMember(50, position=1, log=world.log), "x")

    assert ctx.replies[1][1]["embed"].description.startswith("Discord refused")
    (warning, note) = world.cases.opened
    assert warning["action"] == "warn"
    assert (note["action"], note["source"]) == ("note", "escalation")
    assert note["reason"] == "Escalation to kick after case #1 failed: forbidden"


def test_an_escalation_that_blows_up_does_not_undo_the_warning_it_follows(
    world: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    world.cases.warn_count = 3
    world.cases.warn_rule = EscalationRule(3, "kick", None)

    async def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("down")

    monkeypatch.setattr(Sanctions, "escalate", boom)
    ctx = ctx_for(world)

    with caplog.at_level("ERROR", logger="aha.cogs.moderation"):
        run(world, ctx, "warn", FakeMember(50, position=1, log=world.log), "x")

    assert ctx.replies[0][1]["embed"].description.startswith("Case #1: Warned")
    assert ctx.replies[1][1]["embed"].description.startswith("Discord could not do that")
    assert caplog.messages == ["An escalation failed"]

    german = german_ctx(world)
    with caplog.at_level("ERROR", logger="aha.cogs.moderation"):
        run(world, german, "warn", FakeMember(50, position=1, log=world.log), "x")
    assert german.replies[1][1]["embed"].description.startswith("Discord konnte das gerade nicht")
