"""``/modsetup``: permission checklist, role order and the re-authorisation link (#230)."""

from __future__ import annotations

import asyncio
from typing import Any, cast
from urllib.parse import parse_qs, urlparse

import discord
import pytest
from discord.ext import commands

from aha import modperms
from aha.cogs import modsetup
from aha.cogs.modsetup import MAX_ROLES, ModSetup, roles_above
from aha.cogs.modsetup import setup as modsetup_setup
from aha.guildsettings_store import GuildSettings
from tests.helpers import Named, StubContext, as_context, http_error


class Role:
    def __init__(self, role_id: int, position: int, *, default: bool = False) -> None:
        self.id = role_id
        self.position = position
        self.mention = f"<@&{role_id}>"
        self._default = default

    def is_default(self) -> bool:
        return self._default


class FakeBot:
    def __init__(self, counts: Any = None, application_id: int | None = 555) -> None:
        self.application_id = application_id
        self.guild_settings: Any = None
        self.cogs: list[Any] = []
        self.requests: list[Any] = []
        self.counts = counts
        outer = self

        class Http:
            async def request(self, route: Any) -> Any:
                outer.requests.append(route)
                if isinstance(outer.counts, Exception):
                    raise outer.counts
                return outer.counts

        self.http = Http()

    async def add_cog(self, cog: Any) -> None:
        self.cogs.append(cog)


def _guild(permissions: discord.Permissions, roles: list[Role], top: int = 5) -> Any:
    me = Named(guild_permissions=permissions, top_role=Role(900, top))
    return Named(id=11, me=me, roles=roles)


def _ctx(guild: Any, *, manage_guild: bool = True) -> StubContext:
    ctx = StubContext()
    ctx.guild = guild
    ctx.permissions = discord.Permissions(manage_guild=manage_guild)
    return ctx


def run(cog: ModSetup, ctx: StubContext) -> None:
    asyncio.run(cast("Any", cog.modsetup.callback)(cog, as_context(ctx)))


def _embed(ctx: StubContext) -> discord.Embed:
    ((_, kwargs),) = ctx.replies
    assert kwargs["ephemeral"] is True
    return cast("discord.Embed", kwargs["embed"])


def test_roles_above_lists_populated_roles_over_aha_highest_first() -> None:
    roles = cast(
        "list[discord.Role]",
        [
            Role(1, 0, default=True),
            Role(2, 3),
            Role(3, 7),
            Role(4, 9),
            Role(5, 8),
            Role(6, 5),
        ],
    )

    above = roles_above(
        roles, cast("Any", Role(900, 5)), {1: 9, 2: 9, 3: 2, 4: 1, 5: 0, 6: 4, 900: 9}
    )

    # Role 6 ties with Aha's role (position 5) and has members, so it is in the way too.
    assert [role.id for role in above] == [4, 3, 6]


def test_aha_own_role_is_never_listed() -> None:
    own = Role(900, 5)

    assert roles_above(cast("Any", [own]), cast("Any", own), {900: 3}) == []


def test_a_missing_role_count_means_no_members() -> None:
    roles = cast("list[discord.Role]", [Role(3, 7)])

    assert roles_above(roles, cast("Any", Role(900, 5)), {}) == []


def test_a_server_with_every_permission_gets_a_clean_report() -> None:
    bot = FakeBot(counts={"3": 1})
    guild = _guild(modperms.invite_permissions(), [Role(3, 4)])
    ctx = _ctx(guild)

    run(ModSetup(cast("Any", bot)), ctx)

    embed = _embed(ctx)
    assert ctx.deferred == [True]
    assert embed.title == "Moderation setup"
    assert embed.description is not None
    assert "holds every permission" in embed.description
    assert "authorize" not in embed.description
    fields = {field.name: field.value for field in embed.fields}
    assert fields["Core moderation"] == (
        "✅ Kick Members\n✅ Ban Members\n✅ Moderate Members\n✅ View Audit Log"
    )
    assert fields["Role order"] is not None
    assert fields["Role order"].startswith("Aha's role is above every role")
    assert [route.url for route in bot.requests] == [
        "https://discord.com/api/v10/guilds/11/roles/member-counts"
    ]


def test_missing_permissions_are_marked_and_linked() -> None:
    held = discord.Permissions(kick_members=True, manage_messages=True)
    ctx = _ctx(_guild(held, []))

    run(ModSetup(cast("Any", FakeBot(counts={}))), ctx)

    embed = _embed(ctx)
    fields = {field.name: field.value for field in embed.fields}
    assert fields["Core moderation"] == (
        "✅ Kick Members\n❌ Ban Members\n❌ Moderate Members\n❌ View Audit Log"
    )
    assert fields["Message clean-up"] == "✅ Manage Messages"
    assert fields["Roles"] == "❌ Manage Roles"
    assert embed.description is not None
    link = embed.description.split("](")[1].split(")")[0]
    query = parse_qs(urlparse(link).query)
    assert query["client_id"] == ["555"]
    assert query["guild_id"] == ["11"]
    assert query["disable_guild_select"] == ["true"]
    # Everything Aha holds is kept, and everything moderation uses is asked for.
    asked = discord.Permissions(int(query["permissions"][0]))
    assert held.is_subset(asked)
    assert modperms.invite_permissions().is_subset(asked)
    assert "holds every permission" not in embed.description


def test_the_link_does_not_copy_unrelated_permissions() -> None:
    held = discord.Permissions(
        modperms.BASE_PERMISSIONS
        | discord.Permissions(kick_members=True, mention_everyone=True).value
    )
    ctx = _ctx(_guild(held, []))

    run(ModSetup(cast("Any", FakeBot(counts={}))), ctx)

    description = _embed(ctx).description
    assert description is not None
    link = description.split("](")[1].split(")")[0]
    asked = discord.Permissions(int(parse_qs(urlparse(link).query)["permissions"][0]))
    assert asked.mention_everyone is False
    assert asked.kick_members is True
    assert asked.ban_members is True


def test_no_link_without_an_application_id() -> None:
    ctx = _ctx(_guild(discord.Permissions.none(), []))

    run(ModSetup(cast("Any", FakeBot(counts={}, application_id=None))), ctx)

    description = _embed(ctx).description
    assert description is not None
    assert "](" not in description
    assert "holds every permission" not in description


def test_roles_above_aha_are_named() -> None:
    roles = [Role(1, 0, default=True), Role(3, 9), Role(4, 4)]
    ctx = _ctx(_guild(modperms.invite_permissions(), roles))

    run(ModSetup(cast("Any", FakeBot(counts={"1": 50, "3": 2, "4": 3}))), ctx)

    value = {field.name: field.value for field in _embed(ctx).fields}["Role order"]
    assert value == (
        "Aha's highest role is <@&900>. It cannot act on members who hold these roles, because "
        "Discord only lets a bot act on members below its own role. Move Aha's role above them in "
        "Server Settings → Roles:\n<@&3>"
    )


def test_a_long_role_list_is_cut() -> None:
    roles = [Role(100 + i, 10 + i) for i in range(MAX_ROLES + 3)]
    counts = {str(role.id): 1 for role in roles}
    ctx = _ctx(_guild(modperms.invite_permissions(), roles))

    run(ModSetup(cast("Any", FakeBot(counts=counts))), ctx)

    value = {field.name: field.value for field in _embed(ctx).fields}["Role order"]
    assert value is not None
    assert value.count("<@&1") == MAX_ROLES  # the highest ten, nearest first
    assert "<@&112>\n<@&111>" in value
    assert "<@&102>" not in value
    assert value.endswith("\n…and 3 more")


@pytest.mark.parametrize(
    "counts", [http_error(), "nonsense", {"x": "y"}, None], ids=["http", "str", "keys", "none"]
)
def test_unknown_member_counts_are_reported_not_guessed(
    counts: Any, caplog: pytest.LogCaptureFixture
) -> None:
    ctx = _ctx(_guild(modperms.invite_permissions(), [Role(3, 9)]))

    with caplog.at_level("WARNING", logger="aha.cogs.modsetup"):
        run(ModSetup(cast("Any", FakeBot(counts=counts))), ctx)

    value = {field.name: field.value for field in _embed(ctx).fields}["Role order"]
    assert (
        value
        == "Discord would not say which roles have members, so the role order was not checked."
    )
    assert caplog.messages in (
        ["Could not read role member counts"],
        ["Unexpected role member counts payload"],
    )


def test_it_needs_manage_server_even_if_discord_showed_the_command() -> None:
    ctx = _ctx(_guild(modperms.invite_permissions(), []), manage_guild=False)
    bot = FakeBot(counts={})

    run(ModSetup(cast("Any", bot)), ctx)

    ((_, kwargs),) = ctx.replies
    assert kwargs["embed"].description == "You need the Manage Server permission to run this."
    assert kwargs["ephemeral"] is True
    assert bot.requests == []
    assert ctx.deferred == []


def test_outside_a_server_it_says_so() -> None:
    ctx = _ctx(None)

    run(ModSetup(cast("Any", FakeBot())), ctx)

    ((_, kwargs),) = ctx.replies
    assert kwargs["embed"].description == "This only works inside a server."


def test_the_command_is_admin_only_and_registered() -> None:
    command = ModSetup.modsetup
    assert command.extras["category"] == "Admin"
    assert isinstance(command, commands.HybridCommand)
    assert command.app_command is not None
    assert command.app_command.default_permissions == discord.Permissions(manage_guild=True)
    assert command.app_command.guild_only is True

    bot = FakeBot()
    asyncio.run(modsetup_setup(cast("Any", bot)))
    assert [type(cog) for cog in bot.cogs] == [ModSetup]
    assert modsetup.MAX_ROLES == 10


def test_the_member_counts_are_read_with_a_get_for_the_servers_own_id() -> None:
    bot = FakeBot(counts={})
    run(ModSetup(cast("Any", bot)), _ctx(_guild(modperms.invite_permissions(), [])))

    (route,) = bot.requests
    assert (route.method, route.url) == (
        "GET",
        "https://discord.com/api/v10/guilds/11/roles/member-counts",
    )


def test_the_role_order_field_is_a_wide_one_in_every_state() -> None:
    for counts, roles in (
        ({}, []),  # nothing in the way
        (http_error(), []),  # unknown
        ({"3": 1}, [Role(3, 9)]),  # a role above Aha
    ):
        ctx = _ctx(_guild(modperms.invite_permissions(), roles))
        run(ModSetup(cast("Any", FakeBot(counts=counts))), ctx)

        field = next(f for f in _embed(ctx).fields if f.name == "Role order")
        assert field.inline is False


def test_exactly_the_most_roles_that_fit_are_listed_without_a_more_line() -> None:
    roles = [Role(100 + i, 10 + i) for i in range(MAX_ROLES)]
    counts = {str(role.id): 1 for role in roles}
    ctx = _ctx(_guild(modperms.invite_permissions(), roles))

    run(ModSetup(cast("Any", FakeBot(counts=counts))), ctx)

    value = {field.name: field.value for field in _embed(ctx).fields}["Role order"]
    assert value is not None and "more" not in value
    assert value.count("<@&1") == MAX_ROLES


def test_the_whole_report_speaks_german() -> None:
    roles = [Role(3, 9)]
    ctx = _ctx(_guild(discord.Permissions.none(), roles))
    ctx.interaction = Named(locale=discord.Locale.german, guild_locale=None)
    run(ModSetup(cast("Any", FakeBot(counts={"3": 1}))), ctx)
    fields = {f.name: f.value for f in _embed(ctx).fields}
    assert fields["Rollenreihenfolge"] is not None
    assert fields["Rollenreihenfolge"].startswith("Ahas höchste Rolle ist <@&900>.")

    many = [Role(100 + i, 10 + i) for i in range(MAX_ROLES + 2)]
    ctx = _ctx(_guild(modperms.invite_permissions(), many))
    ctx.interaction = Named(locale=discord.Locale.german, guild_locale=None)
    run(ModSetup(cast("Any", FakeBot(counts={str(r.id): 1 for r in many}))), ctx)
    listed = {f.name: f.value for f in _embed(ctx).fields}["Rollenreihenfolge"]
    assert listed is not None and listed.endswith("…und 2 weitere")

    for counts, expected in (
        ({}, "Ahas Rolle steht über jeder Rolle mit Mitgliedern"),
        (http_error(), "Discord hat nicht verraten"),
    ):
        ctx = _ctx(_guild(modperms.invite_permissions(), []))
        ctx.interaction = Named(locale=discord.Locale.german, guild_locale=None)
        run(ModSetup(cast("Any", FakeBot(counts=counts))), ctx)
        value = {f.name: f.value for f in _embed(ctx).fields}["Rollenreihenfolge"]
        assert value is not None and value.startswith(expected)


def test_setup_keeps_the_bot_in_the_cog() -> None:
    bot = FakeBot()

    asyncio.run(modsetup_setup(cast("Any", bot)))

    assert bot.cogs[0].bot is bot


# ----------------------------------------------------------------- the mod-log field (#234)


class Everyone:
    def __init__(self, can_view: bool) -> None:
        self.view = can_view


class LogChannel:
    def __init__(
        self,
        *,
        post: bool = True,
        public: bool = False,
        view: bool = True,
        send: bool = True,
        embed: bool = True,
    ) -> None:
        self.mention = "<#55>"
        self._post = post
        self._public = public
        self._perms = (view and post, send and post, embed and post)

    def permissions_for(self, who: Any) -> discord.Permissions:
        if isinstance(who, Everyone):
            return discord.Permissions(view_channel=who.view)
        assert hasattr(who, "guild_permissions")  # asked about Aha's own member
        view, send, embed = self._perms
        return discord.Permissions(view_channel=view, send_messages=send, embed_links=embed)


def modlog_field(
    settings: GuildSettings,
    channel: Any,
    *,
    audit: bool = True,
    public: bool = False,
    german: bool = False,
    spy: list[int] | None = None,
) -> discord.embeds.EmbedProxy | Any:
    permissions = modperms.invite_permissions()
    permissions.update(view_audit_log=audit)
    guild = _guild(permissions, [])
    guild.get_channel = lambda channel_id: channel if channel_id == 55 else None
    guild.default_role = Everyone(public)
    bot = FakeBot(counts={})
    bot.guild_settings = Named(get=_settings_of(settings, spy))
    channel_perms = channel
    if channel is not None and public:
        channel._public = True
    ctx = _ctx(guild)
    if german:
        ctx.interaction = Named(locale=discord.Locale.german, guild_locale=None)
    run(ModSetup(cast("Any", bot)), ctx)
    name = "Mod-Log" if german else "Mod log"
    (field,) = [f for f in _embed(ctx).fields if f.name == name]
    assert field.value is not None and channel_perms is channel
    return field


def modlog_report(settings: GuildSettings, channel: Any, **kwargs: Any) -> str:
    return cast("str", modlog_field(settings, channel, **kwargs).value)


def _settings_of(settings: GuildSettings, spy: list[int] | None = None) -> Any:
    async def get(guild_id: int) -> GuildSettings:
        if spy is not None:
            spy.append(guild_id)
        return settings

    return get


def test_with_no_mod_log_the_report_says_how_to_set_one() -> None:
    assert modlog_report(GuildSettings(11), None) == (
        "No mod log is set. Pick a staff-only channel with `/configure mod-log`."
    )


def test_a_deleted_mod_log_channel_is_reported() -> None:
    assert modlog_report(GuildSettings(11, mod_log_channel_id=77), None) == (
        "The mod log channel was deleted. Pick another with `/configure mod-log`."
    )


def test_a_healthy_mod_log_lists_the_channel_and_that_capture_is_on() -> None:
    value = modlog_report(GuildSettings(11, mod_log_channel_id=55), LogChannel())

    assert value == (
        "Cases are posted to <#55>.\n✅ Bans, kicks and timeouts made in Discord are recorded too "
        "(from the moment Aha could view the audit log; Discord keeps no earlier entries for it)."
    )


def test_a_channel_aha_cannot_post_in_is_flagged() -> None:
    value = modlog_report(GuildSettings(11, mod_log_channel_id=55), LogChannel(post=False))

    assert (
        "❌ Aha cannot post there: it needs View Channel, Send Messages and Embed Links." in value
    )


def test_a_channel_everyone_can_read_is_warned_about() -> None:
    value = modlog_report(GuildSettings(11, mod_log_channel_id=55), LogChannel(), public=True)

    assert "⚠️ Everyone can read that channel." in value
    healthy = modlog_report(GuildSettings(11, mod_log_channel_id=55), LogChannel())
    assert "Everyone" not in healthy


def test_capture_is_explained_when_it_is_off_or_cannot_work() -> None:
    off = modlog_report(GuildSettings(11, mod_log_channel_id=55, mod_capture=False), LogChannel())
    assert off.endswith(
        "Moderation done in Discord itself is not recorded "
        "(`/configure mod-capture on` to record it)."
    )
    blind = modlog_report(GuildSettings(11, mod_log_channel_id=55), LogChannel(), audit=False)
    assert blind.endswith(
        "❌ Aha cannot see the audit log, so moderation done in Discord is not recorded. "
        "Grant View Audit Log."
    )


def test_the_mod_log_report_speaks_german() -> None:
    value = modlog_report(
        GuildSettings(11, mod_log_channel_id=55), LogChannel(post=False), public=True, german=True
    )

    assert value.splitlines()[0] == "Fälle werden in <#55> gepostet."
    assert "❌ Aha kann dort nicht posten" in value and "⚠️ Alle können diesen Kanal lesen." in value
    assert value.splitlines()[-1].startswith("✅ Banns, Kicks und Stummschaltungen")


def test_the_mod_log_field_is_wide_in_every_state_and_asks_for_this_server() -> None:
    asked: list[int] = []
    for settings, channel, audit in (
        (GuildSettings(11), None, True),  # none
        (GuildSettings(11, mod_log_channel_id=77), None, True),  # gone
        (GuildSettings(11, mod_log_channel_id=55), LogChannel(), True),  # healthy
    ):
        field = modlog_field(settings, channel, audit=audit, spy=asked)
        assert field.inline is False
    assert set(asked) == {11}


@pytest.mark.parametrize("missing", ["view", "send", "embed"])
def test_each_permission_aha_needs_in_the_mod_log_matters(missing: str) -> None:
    value = modlog_report(GuildSettings(11, mod_log_channel_id=55), LogChannel(**{missing: False}))

    assert "❌ Aha cannot post there" in value
    assert "❌ Aha cannot post there" not in modlog_report(
        GuildSettings(11, mod_log_channel_id=55), LogChannel()
    )


def test_every_state_of_the_mod_log_field_speaks_german() -> None:
    assert modlog_report(GuildSettings(11), None, german=True).startswith("Kein Mod-Log gesetzt.")
    assert modlog_report(GuildSettings(11, mod_log_channel_id=77), None, german=True).startswith(
        "Der Mod-Log-Kanal wurde gelöscht."
    )
    off = modlog_report(
        GuildSettings(11, mod_log_channel_id=55, mod_capture=False), LogChannel(), german=True
    )
    assert off.endswith(
        "Moderation direkt in Discord wird nicht erfasst "
        "(`/configure mod-capture on` schaltet das ein)."
    )
    blind = modlog_report(
        GuildSettings(11, mod_log_channel_id=55), LogChannel(), audit=False, german=True
    )
    assert blind.endswith("Erteile Audit-Log ansehen.")
