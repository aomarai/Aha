"""Cases, notes, the user menus and the info commands (#233)."""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar, cast

import discord
import pytest

from aha.cogs import cases as cases_module
from aha.cogs.cases import (
    PAGE_SIZE,
    PREVIEW,
    Cases,
    CasesButton,
    ReasonModal,
    case_line,
    page,
    pager,
    summary_line,
)
from aha.cogs.cases import setup as cases_setup
from aha.cogs.moderation import Moderation, Speaker
from aha.guildsettings_store import GuildSettings
from tests.helpers import Named, StubContext, StubInteraction, as_context, as_interaction
from tests.modfakes import FakeCases, FakeGuild, FakeMember, FakeUser, make_case

ALL = discord.Permissions.all()
STAMP = datetime(2030, 5, 1, tzinfo=UTC)


class FakeSettingsCache:
    def __init__(self, settings: GuildSettings) -> None:
        self.settings = settings

    async def get(self, guild_id: int) -> GuildSettings:
        return self.settings


class FakeTree:
    def __init__(self) -> None:
        self.added: list[Any] = []
        self.removed: list[tuple[str, Any]] = []

    def add_command(self, menu: Any) -> None:
        self.added.append(menu)

    def remove_command(self, name: str, *, type: Any = None) -> None:  # noqa: A002
        self.removed.append((name, type))


class FakeBot:
    def __init__(self, db: Any = None) -> None:
        self.db = db
        self.guild_settings: Any = FakeSettingsCache(GuildSettings(11))
        self.cogs: list[Any] = []
        self.items: list[Any] = []
        self.known_cogs: dict[str, Any] = {}
        self.channels: dict[int, Any] = {}
        self.guild_counts: Any = Named(approximate_member_count=250)
        self.fetch_guild_error: BaseException | None = None
        self.tree = FakeTree()
        self.users: dict[int, Any] = {}

    def get_cog(self, name: str) -> Any:
        return self.known_cogs.get(name)

    async def fetch_channel(self, channel_id: int) -> Any:
        return self.channels[channel_id]

    async def fetch_guild(self, guild_id: int, *, with_counts: bool = False) -> Any:
        assert with_counts is True
        if self.fetch_guild_error is not None:
            raise self.fetch_guild_error
        return self.guild_counts

    async def fetch_user(self, user_id: int, /) -> Any:
        found = self.users.get(user_id)
        if found is None:
            raise discord.NotFound(cast("Any", Named(status=404, reason="x")), "no user")
        return found

    async def add_cog(self, cog: Any) -> None:
        self.cogs.append(cog)

    def add_dynamic_items(self, *items: Any) -> None:
        self.items.extend(items)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    log: list[Any] = []
    store = FakeCases(log)
    dbs: list[Any] = []

    def make_store(db: Any) -> FakeCases:
        dbs.append(db)
        return store

    monkeypatch.setattr(cases_module, "ModCaseStore", make_store)
    bot = FakeBot(db=Named())
    guild = FakeGuild(log=log)
    moderator = FakeMember(60, name="Mod", position=5, log=log)
    return Named(bot=bot, store=store, guild=guild, moderator=moderator, log=log, dbs=dbs)


def ctx_for(world: Any, *, permissions: discord.Permissions = ALL) -> StubContext:
    ctx = StubContext()
    ctx.guild = world.guild
    ctx.author = world.moderator
    ctx.permissions = permissions
    ctx.bot = world.bot
    return ctx


def run(world: Any, ctx: StubContext, name: str, *args: Any) -> None:
    cog = Cases(cast("Any", world.bot))
    asyncio.run(cast("Any", getattr(cog, name).callback)(cog, as_context(ctx), *args))


def last(ctx: StubContext) -> tuple[discord.Embed, dict[str, Any]]:
    ((_, kwargs),) = ctx.replies
    assert kwargs["ephemeral"] is True
    return cast("discord.Embed", kwargs["embed"]), kwargs


def text(ctx: StubContext) -> str:
    return last(ctx)[0].description or ""


# ------------------------------------------------------------------------------ rendering


def test_the_summary_counts_each_kind_with_how_many_are_active() -> None:
    summary = {"ban": (1, 1), "warn": (3, 1), "timeout": (2, 0)}

    assert (
        summary_line(summary, "en-US")
        == "Warning: 3 (1 active) · Timeout: 2 (0 active) · Ban: 1 (1 active)"
    )
    assert summary_line({}, "en-US") == "No cases."
    assert summary_line({"warn": (2, 2)}, "de") == "Verwarnung: 2 (2 aktiv)"


def test_a_case_line_shows_number_action_status_date_moderator_and_reason() -> None:
    case = make_case(case_no=12, action="warn", reason="spam", created_at=STAMP)

    assert case_line(case, "en-US") == (
        f"**#12** Warning · Active · <t:{int(STAMP.timestamp())}:d> · <@60>\n> spam"
    )


def test_a_case_line_without_reason_or_moderator_is_one_line() -> None:
    case = make_case(case_no=3, action="ban", moderator_id=None, status="revoked", created_at=STAMP)

    assert case_line(case, "en-US") == (
        f"**#3** Ban · Revoked · <t:{int(STAMP.timestamp())}:d> · unknown"
    )


def test_a_long_reason_is_cut_with_an_ellipsis_and_cannot_ping() -> None:
    long = case_line(make_case(reason="x" * (PREVIEW + 50), created_at=STAMP), "en-US")
    exact = case_line(make_case(reason="y" * PREVIEW, created_at=STAMP), "en-US")
    ping = case_line(make_case(reason="@everyone **hi**", created_at=STAMP), "en-US")

    assert long.endswith("x" * (PREVIEW - 1) + "…")
    assert exact.endswith("y" * PREVIEW)
    assert "**hi**" not in ping and "@everyone" not in ping.replace("@​everyone", "")


def test_a_page_reads_one_more_than_it_shows_to_know_there_is_more() -> None:
    store = FakeCases()
    store.listing = [make_case(case_no=n, created_at=STAMP) for n in range(9, 3, -1)]  # 6 cases
    store.summary = {"warn": (6, 6)}

    embed, more = asyncio.run(
        page(cast("Any", store), 11, 50, 20, include_revoked=False, action="warn", locale="en-US")
    )

    assert store.list_calls == [(11, 50, PAGE_SIZE + 1, 20, "warn", False)]
    assert store.summary_calls == [(11, 50)]
    assert more == 5  # the fifth case shown: continue after it
    assert embed.title == "Cases of <@50>"
    assert (embed.description or "").startswith("Warning: 6 (6 active)\n\n**#9**")
    assert (embed.description or "").count("**#") == PAGE_SIZE


def test_the_last_page_has_no_continuation_and_an_empty_list_says_so() -> None:
    store = FakeCases()
    store.listing = [make_case(case_no=2, created_at=STAMP)]
    _, more = asyncio.run(
        page(cast("Any", store), 11, 50, None, include_revoked=True, action=None, locale="en-US")
    )
    store.listing = []
    embed, none = asyncio.run(
        page(cast("Any", store), 11, 50, None, include_revoked=True, action=None, locale="en-US")
    )

    assert more is None and none is None
    assert (embed.description or "").endswith("No cases.")
    assert store.list_calls[1][4:] == (None, True)


def test_the_pager_has_a_button_only_when_there_is_more() -> None:
    assert pager(50, None, 60, False, "", "en-US") is None
    view = pager(50, 7, 60, True, "warn", "en-US")

    assert view is not None and view.timeout is None
    (button,) = view.children
    assert cast("Any", button).custom_id == "aha:cases:50:7:60:1:warn"


# ---------------------------------------------------------------------------- the button


def click(button: CasesButton, interaction: Any) -> None:
    asyncio.run(button.callback(as_interaction(interaction)))


class Click(StubInteraction):
    def __init__(self, world: Any, *, permissions: discord.Permissions = ALL) -> None:
        super().__init__(user_id=60)
        self.user: Any = world.moderator
        self.guild: Any = world.guild
        self.client: Any = world.bot
        self.permissions = permissions


def test_the_paging_button_rebuilds_from_its_custom_id_alone() -> None:
    pattern = CasesButton.__discord_ui_compiled_template__.pattern
    match = re.fullmatch(pattern, "aha:cases:50:7:60:1:warn")
    assert match is not None

    button = asyncio.run(
        CasesButton.from_custom_id(as_interaction(StubInteraction()), cast("Any", Named()), match)
    )

    assert (button.target_id, button.before, button.owner_id) == (50, 7, 60)
    assert (button.include_revoked, button.action) == (True, "warn")
    plain = re.fullmatch(pattern, "aha:cases:50:7:60:0:")
    assert plain is not None and plain["action"] == "" and plain["revoked"] == "0"
    assert re.fullmatch(pattern, "aha:cases:50:7:60:2:warn") is None
    assert re.fullmatch(pattern, "aha:cases:50:7:60:0:Warn") is None


def test_only_the_asker_may_page_and_only_while_they_are_a_moderator(world: Any) -> None:
    button = CasesButton(50, 7, 60, include_revoked=False)

    other = Click(world)
    other.user = FakeMember(61)
    assert asyncio.run(button.interaction_check(as_interaction(other))) is False
    assert other.sent[0][1] == "These pages aren't yours."

    demoted = Click(world, permissions=discord.Permissions(send_messages=True))
    assert asyncio.run(button.interaction_check(as_interaction(demoted))) is False
    assert demoted.sent[0][2]["embed"].description == "Only moderators can see case data."
    assert demoted.sent[0][2]["ephemeral"] is True

    assert asyncio.run(button.interaction_check(as_interaction(Click(world)))) is True


def test_the_next_page_keeps_the_filters_and_offers_older_ones(world: Any) -> None:
    world.store.listing = [make_case(case_no=n, created_at=STAMP) for n in range(20, 10, -1)]
    interaction = Click(world)

    click(CasesButton(50, 25, 60, include_revoked=True, action="warn"), interaction)

    assert world.store.list_calls == [(11, 50, PAGE_SIZE + 1, 25, "warn", True)]
    (edited,) = interaction.edited
    assert edited["embed"].title == "Cases of <@50>"
    (button,) = edited["view"].children
    assert button.custom_id == "aha:cases:50:16:60:1:warn"


def test_the_last_page_removes_the_button_and_a_german_page_is_german(world: Any) -> None:
    world.store.listing = [make_case(case_no=2, created_at=STAMP)]
    interaction = Click(world)
    interaction.locale = discord.Locale.german

    click(CasesButton(50, 5, 60, include_revoked=False), interaction)

    (edited,) = interaction.edited
    assert edited["view"] is None
    assert edited["embed"].title == "Fälle von <@50>"
    assert world.dbs == [world.bot.db]


def test_paging_without_a_database_or_server_says_so(world: Any) -> None:
    for patch in ({"db": None}, {"guild": None}):
        interaction = Click(world)
        if "db" in patch:
            world.bot.db = None
        else:
            interaction.guild = None
        click(CasesButton(50, 5, 60, include_revoked=False), interaction)
        (edited,) = interaction.edited
        assert edited["view"] is None
        assert edited["embed"].description == (
            "Moderation needs a server and a database; neither is available here."
        )
        world.bot.db = Named()


# ----------------------------------------------------------------------------- commands


def test_a_non_moderator_cannot_use_the_case_commands(world: Any) -> None:
    for name, args in (
        ("case", (1,)),
        ("casereason", (1, "x")),
        ("caserevoke", (1, "")),
        ("cases", (FakeUser(50), None, False)),
        ("note", (FakeUser(50), "x")),
    ):
        ctx = ctx_for(world, permissions=discord.Permissions(send_messages=True))
        run(world, ctx, name, *args)
        assert text(ctx) == "Only moderators can see case data."
        assert ctx.deferred == [True]
    assert world.store.opened == [] and world.store.list_calls == []


def test_without_a_database_the_case_commands_say_so(world: Any) -> None:
    world.bot.db = None
    ctx = ctx_for(world)

    run(world, ctx, "case", 1)

    assert text(ctx) == "Moderation needs a server and a database; neither is available here."


def test_case_shows_one_case_with_a_link_to_its_post(world: Any) -> None:
    world.store.cases[(11, 4)] = make_case(case_no=4, action="ban", log_message_id=999)
    world.bot.guild_settings = FakeSettingsCache(GuildSettings(11, mod_log_channel_id=555))
    ctx = ctx_for(world)

    run(world, ctx, "case", 4)

    embed, _ = last(ctx)
    assert embed.title == "Case #4 · Ban"
    post = {f.name: f.value for f in embed.fields}["Mod log"]
    assert post == "[Open the post](https://discord.com/channels/11/555/999)"


def test_case_without_a_post_or_a_mod_log_has_no_link(world: Any) -> None:
    world.store.cases[(11, 4)] = make_case(case_no=4)
    ctx = ctx_for(world)
    run(world, ctx, "case", 4)
    assert "Mod log" not in {f.name for f in last(ctx)[0].fields}

    world.store.cases[(11, 5)] = make_case(case_no=5, log_message_id=9)
    ctx = ctx_for(world)  # a post exists but the channel setting was cleared
    run(world, ctx, "case", 5)
    assert "Mod log" not in {f.name for f in last(ctx)[0].fields}


def test_an_unknown_case_is_explained(world: Any) -> None:
    for name, args in (("case", (9,)), ("casereason", (9, "x")), ("caserevoke", (9, ""))):
        ctx = ctx_for(world)
        run(world, ctx, name, *args)
        assert text(ctx) == "There is no case with that number."


class LogChannel:
    def __init__(self) -> None:
        self.edits: list[tuple[int, dict[str, Any]]] = []

    def get_partial_message(self, message_id: int) -> Any:
        outer = self

        class Partial:
            async def edit(self, **kwargs: Any) -> None:
                import inspect

                inspect.signature(discord.PartialMessage.edit).bind(self, **kwargs)
                outer.edits.append((message_id, kwargs))

        return Partial()


def test_the_cases_own_moderator_can_change_its_reason_and_the_post_follows(world: Any) -> None:
    world.store.cases[(11, 4)] = make_case(
        case_no=4, moderator_id=60, reason="old", log_message_id=999
    )
    channel = LogChannel()
    world.bot.channels[555] = channel
    world.bot.guild_settings = FakeSettingsCache(
        GuildSettings(11, mod_log_channel_id=555, locale="de")
    )
    ctx = ctx_for(world, permissions=discord.Permissions(moderate_members=True))

    run(world, ctx, "casereason", 4, "  better  ")

    assert text(ctx) == "Changed the reason of case #4."
    assert world.store.reasons == [(11, 4, "better")]
    ((message_id, sent),) = channel.edits
    assert message_id == 999
    assert sent["embed"].title == "Fall #4 · Verwarnung"
    assert {f.name: f.value for f in sent["embed"].fields}["Grund"] == "better"
    assert sent["allowed_mentions"].users is False


def test_another_moderator_needs_manage_server_to_change_a_reason(world: Any) -> None:
    world.store.cases[(11, 4)] = make_case(case_no=4, moderator_id=77)
    ctx = ctx_for(world, permissions=discord.Permissions(moderate_members=True))
    run(world, ctx, "casereason", 4, "x")
    assert text(ctx).startswith("Only the moderator who made the case")
    assert world.store.reasons == []

    ctx = ctx_for(world, permissions=discord.Permissions(moderate_members=True, manage_guild=True))
    run(world, ctx, "casereason", 4, "x")
    assert text(ctx) == "Changed the reason of case #4."


def test_a_reason_edit_for_a_case_without_a_post_edits_nothing_in_discord(world: Any) -> None:
    world.store.cases[(11, 4)] = make_case(case_no=4, moderator_id=60)
    channel = LogChannel()
    world.bot.channels[555] = channel
    world.bot.guild_settings = FakeSettingsCache(GuildSettings(11, mod_log_channel_id=555))

    run(world, ctx_for(world), "casereason", 4, "x")

    assert channel.edits == []


def test_a_case_that_vanishes_between_the_read_and_the_edit_is_explained(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.store.cases[(11, 4)] = make_case(case_no=4, moderator_id=60)

    async def gone(guild_id: int, case_no: int, reason: str) -> None:
        return None

    monkeypatch.setattr(world.store, "edit_reason", gone)
    ctx = ctx_for(world)

    run(world, ctx, "casereason", 4, "x")

    assert text(ctx) == "There is no case with that number."


def test_a_warning_is_revoked_without_touching_discord(world: Any) -> None:
    world.store.cases[(11, 4)] = make_case(case_no=4, action="warn")
    ctx = ctx_for(world)

    run(world, ctx, "caserevoke", 4, "mistake")

    assert text(ctx) == "Revoked case #4. "[:-1]
    assert world.store.revoked_cases == [(11, 4)]
    assert world.guild.calls == [] and world.store.opened == []


@pytest.mark.parametrize(
    "case",
    [
        make_case(case_no=4, action="warn", status="revoked"),
        make_case(case_no=4, action="warn", status="expired"),
        make_case(case_no=4, action="kick"),
        make_case(case_no=4, action="unban"),
    ],
    ids=["revoked", "expired", "kick", "unban"],
)
def test_only_an_active_warning_note_timeout_or_ban_can_be_revoked(world: Any, case: Any) -> None:
    world.store.cases[(11, 4)] = case
    ctx = ctx_for(world)

    run(world, ctx, "caserevoke", 4, "")

    assert text(ctx) == "Only an active warning, note, timeout or ban can be revoked."
    assert world.store.revoked_cases == []


def test_revoking_a_timeout_ends_it_like_untimeout_then_revokes_the_case(world: Any) -> None:
    target = FakeMember(50, position=1, log=world.log)
    target.timed_out_until = STAMP
    world.guild.known[50] = target
    world.store.cases[(11, 4)] = make_case(
        case_no=4, action="timeout", target_id=50, expires_at=STAMP
    )
    ctx = ctx_for(world)

    run(world, ctx, "caserevoke", 4, "calmed down")

    assert target.timeouts == [(None, {"reason": "Mod (60): calmed down"})]
    assert [o["action"] for o in world.store.opened] == ["untimeout"]
    assert world.store.revoked_cases == [(11, 4)]
    assert text(ctx) == "Revoked case #4."


def test_revoking_a_ban_unbans_through_the_same_path_and_closes_the_case(world: Any) -> None:
    world.store.cases[(11, 4)] = make_case(case_no=4, action="ban", target_id=50)
    ctx = ctx_for(world)

    run(world, ctx, "caserevoke", 4, "")

    ((name, (user,), kwargs),) = world.guild.calls
    assert (name, user.id) == ("unban", 50)
    assert kwargs["reason"] == "Mod (60): Case #4 revoked"  # a default reason names the case
    assert (
        world.store.opened[0]["action"] == "unban" and world.store.opened[0]["close_bans"] is True
    )
    assert world.store.revoked_cases == [(11, 4)]


def test_revoking_a_timeout_of_someone_who_left_just_closes_the_case(world: Any) -> None:
    world.store.cases[(11, 4)] = make_case(case_no=4, action="timeout", target_id=50)
    world.bot.users[50] = FakeUser(50)  # a user, no longer a member
    ctx = ctx_for(world)

    run(world, ctx, "caserevoke", 4, "")

    assert text(ctx) == (
        "Revoked case #4. They are no longer in the server, so Discord already ended the timeout."
    )
    assert world.store.opened == [] and world.store.revoked_cases == [(11, 4)]


def test_a_revoke_the_moderator_may_not_perform_is_refused_and_changes_nothing(world: Any) -> None:
    boss = FakeMember(50, position=9, log=world.log)  # above the moderator
    boss.timed_out_until = STAMP
    world.guild.known[50] = boss
    world.store.cases[(11, 4)] = make_case(
        case_no=4, action="timeout", target_id=50, expires_at=STAMP
    )
    ctx = ctx_for(world)

    run(world, ctx, "caserevoke", 4, "")

    assert text(ctx).startswith("You can't do that to someone whose highest role")
    assert world.store.revoked_cases == [] and world.store.opened == []


def test_a_revoke_whose_unban_discord_refuses_leaves_the_case_active(world: Any) -> None:
    world.store.cases[(11, 4)] = make_case(case_no=4, action="ban", target_id=50)
    world.guild.unban_error = discord.Forbidden(cast("Any", Named(status=403, reason="x")), "no")
    ctx = ctx_for(world)

    run(world, ctx, "caserevoke", 4, "")

    assert text(ctx).startswith("Discord refused")
    assert world.store.revoked_cases == []


# ------------------------------------------------------------------- listing and notes


def test_cases_lists_a_members_cases_privately_with_the_filters(world: Any) -> None:
    world.store.listing = [make_case(case_no=n, created_at=STAMP) for n in range(9, 2, -1)]
    world.store.summary = {"warn": (7, 7)}
    ctx = ctx_for(world)

    run(world, ctx, "cases", FakeUser(50), "warn", True)

    assert world.store.list_calls == [(11, 50, PAGE_SIZE + 1, None, "warn", True)]
    embed, kwargs = last(ctx)
    assert embed.title == "Cases of <@50>"
    (button,) = kwargs["view"].children
    assert button.custom_id == "aha:cases:50:5:60:1:warn"


def test_a_short_list_has_no_button_and_defaults_hide_revoked(world: Any) -> None:
    world.store.listing = [make_case(case_no=1, created_at=STAMP)]
    ctx = ctx_for(world)

    run(world, ctx, "cases", FakeUser(50), None, False)

    assert "view" not in last(ctx)[1]
    assert world.store.list_calls == [(11, 50, PAGE_SIZE + 1, None, None, False)]


def test_a_note_is_a_private_case_that_needs_moderate_members(world: Any) -> None:
    ctx = ctx_for(world)

    run(world, ctx, "note", FakeUser(50), "  quiet type  ")

    assert text(ctx) == "Added note #1 about <@50>. Only staff can see it."
    assert world.store.opened == [
        {
            "guild_id": 11,
            "action": "note",
            "target_id": 50,
            "moderator_id": 60,
            "reason": "quiet type",
        }
    ]
    assert "dm" not in world.log  # never sent to the person


def test_a_moderator_without_moderate_members_cannot_add_a_note(world: Any) -> None:
    ctx = ctx_for(world, permissions=discord.Permissions(manage_messages=True))

    run(world, ctx, "note", FakeUser(50), "x")

    assert text(ctx) == "Only moderators can see case data."
    assert world.store.opened == []


# ------------------------------------------------------------------------ info commands


class Role:
    def __init__(self, role_id: int, default: bool = False) -> None:
        self.mention = f"<@&{role_id}>"
        self._default = default

    def is_default(self) -> bool:
        return self._default


class InfoMember(FakeMember):
    """A member with the fields ``/userinfo`` reads."""

    def __init__(self, user_id: int, **kwargs: Any) -> None:
        super().__init__(user_id, **kwargs)
        self.joined_at: datetime | None = STAMP
        self.timed_out_until: datetime | None = None
        self.role_list: list[Any] = [Role(1, default=True), Role(2), Role(3)]
        self.avatar_stub = Named(url="https://cdn/avatar.png")

    roles = cast("Any", property(lambda self: self.role_list))
    display_avatar = cast("Any", property(lambda self: self.avatar_stub))


def fields(embed: discord.Embed) -> dict[str, str]:
    return {f.name or "": f.value or "" for f in embed.fields}


def test_userinfo_shows_what_the_command_carries(world: Any) -> None:
    member = InfoMember(50, name="*Cool* Person")
    ctx = ctx_for(world, permissions=discord.Permissions.none())

    run(world, ctx, "userinfo", member)

    embed, _ = last(ctx)
    created = int(discord.utils.snowflake_time(50).timestamp())
    assert embed.title == "\\*Cool\\* Person" and embed.description == "<@50>"
    assert fields(embed) == {
        "Account created": f"<t:{created}:D>",
        "Joined": f"<t:{int(STAMP.timestamp())}:D>",
        "Top roles": "<@&3> <@&2>",
    }
    assert embed.thumbnail.url == "https://cdn/avatar.png"
    assert world.store.summary_calls == []  # case data stays with moderators


def test_userinfo_notes_a_running_timeout_and_a_member_with_no_roles(world: Any) -> None:
    member = InfoMember(50)
    member.timed_out_until = STAMP
    member.role_list = [Role(1, default=True)]
    member.joined_at = None
    ctx = ctx_for(world, permissions=discord.Permissions.none())

    run(world, ctx, "userinfo", member)

    shown = fields(last(ctx)[0])
    assert shown["Top roles"] == "none"
    assert shown["Timed out until"] == f"<t:{int(STAMP.timestamp())}:R>"
    assert "Joined" not in shown


def test_userinfo_lists_only_the_top_roles(world: Any) -> None:
    member = InfoMember(50)
    member.role_list = [Role(1, default=True), *(Role(10 + n) for n in range(8))]
    ctx = ctx_for(world, permissions=discord.Permissions.none())

    run(world, ctx, "userinfo", member)

    assert fields(last(ctx)[0])["Top roles"] == " ".join(f"<@&{17 - n}>" for n in range(5))


def test_a_moderator_also_sees_the_case_count_in_userinfo(world: Any) -> None:
    world.store.summary = {"warn": (3, 1), "ban": (1, 0)}
    ctx = ctx_for(world)

    run(world, ctx, "userinfo", InfoMember(50))

    assert fields(last(ctx)[0])["Moderation"] == "4 case(s), 1 active"
    assert world.store.summary_calls == [(11, 50)]


def test_userinfo_works_without_a_database(world: Any) -> None:
    world.bot.db = None
    ctx = ctx_for(world)

    run(world, ctx, "userinfo", InfoMember(50))

    assert "Moderation" not in fields(last(ctx)[0])


def test_userinfo_speaks_german(world: Any) -> None:
    ctx = ctx_for(world, permissions=discord.Permissions.none())
    ctx.interaction = Named(locale=discord.Locale.german, guild_locale=None)

    run(world, ctx, "userinfo", InfoMember(50))

    assert set(fields(last(ctx)[0])) == {"Konto erstellt", "Beigetreten", "Oberste Rollen"}


class InfoGuild(FakeGuild):
    def __init__(self, members: int | None = 249, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.cached_members = members
        self.rules: list[Any] | BaseException = [Named(), Named(), Named()]
        self.roles_list = [Role(n) for n in range(7)]
        self.channels_list = [Named() for _ in range(12)]

    created_at = cast("Any", property(lambda self: STAMP))
    member_count = cast("Any", property(lambda self: self.cached_members))
    premium_subscription_count = cast("Any", property(lambda self: 4))
    premium_tier = cast("Any", property(lambda self: 1))
    verification_level = cast("Any", property(lambda self: discord.VerificationLevel.medium))
    roles = cast("Any", property(lambda self: self.roles_list))
    channels = cast("Any", property(lambda self: self.channels_list))

    async def fetch_automod_rules(self) -> Any:
        if isinstance(self.rules, BaseException):
            raise self.rules
        return self.rules


def test_serverinfo_shows_the_facts_with_the_exact_member_count(world: Any) -> None:
    world.guild = InfoGuild(name="*Cool* Server")
    ctx = ctx_for(world, permissions=discord.Permissions.none())

    run(world, ctx, "serverinfo")

    embed, _ = last(ctx)
    assert embed.title == "\\*Cool\\* Server"
    assert fields(embed) == {
        "Created": f"<t:{int(STAMP.timestamp())}:D>",
        "Members": "250",
        "Boosts": "4 (level 1)",
        "Verification": "medium",
        "Roles": "7",
        "Channels": "12",
    }


def test_serverinfo_falls_back_to_the_cached_count_and_hides_automod_from_everyone(
    world: Any,
) -> None:
    world.guild = InfoGuild()
    world.bot.fetch_guild_error = discord.HTTPException(
        cast("Any", Named(status=500, reason="x")), "x"
    )
    ctx = ctx_for(world, permissions=discord.Permissions.none())

    run(world, ctx, "serverinfo")

    shown = fields(last(ctx)[0])
    assert shown["Members"] == "249" and "AutoMod rules" not in shown


def test_serverinfo_shows_moderators_the_automod_rule_count_when_it_can_be_read(
    world: Any,
) -> None:
    world.guild = InfoGuild()
    ctx = ctx_for(world)
    run(world, ctx, "serverinfo")
    assert fields(last(ctx)[0])["AutoMod rules"] == "3"

    world.guild.rules = discord.Forbidden(cast("Any", Named(status=403, reason="x")), "no")
    ctx = ctx_for(world)
    run(world, ctx, "serverinfo")
    assert "AutoMod rules" not in fields(last(ctx)[0])  # needs Manage Server: left out, not failed


def test_serverinfo_without_a_count_at_all_shows_a_question_mark(world: Any) -> None:
    world.guild = InfoGuild(members=None)
    world.bot.guild_counts = Named(approximate_member_count=None)
    ctx = ctx_for(world, permissions=discord.Permissions.none())
    run(world, ctx, "serverinfo")

    assert fields(last(ctx)[0])["Members"] == "?"


# ------------------------------------------------------------------------- user menus


def menu_interaction(world: Any, *, permissions: discord.Permissions = ALL) -> Any:
    interaction: Any = StubInteraction(user_id=60)
    interaction.user = world.moderator
    interaction.guild = world.guild
    interaction.client = world.bot
    interaction.permissions = permissions
    interaction.modals = []

    async def send_modal(modal: Any) -> None:
        interaction.modals.append(modal)

    interaction.response.send_modal = send_modal
    return interaction


def test_the_three_menus_are_registered_for_moderators_only(world: Any) -> None:
    cog = Cases(cast("Any", world.bot))

    asyncio.run(cog.cog_load())

    assert [m.name for m in world.bot.tree.added] == ["Warn…", "Timeout 10 minutes", "View cases"]
    for menu in world.bot.tree.added:
        assert menu.guild_only is True
        assert menu.default_permissions == discord.Permissions(moderate_members=True)
    asyncio.run(cog.cog_unload())
    assert [name for name, _ in world.bot.tree.removed] == [
        "Warn…",
        "Timeout 10 minutes",
        "View cases",
    ]


def test_the_warn_menu_checks_first_then_opens_a_form(world: Any) -> None:
    cog = Cases(cast("Any", world.bot))
    interaction = menu_interaction(world)

    asyncio.run(cog.menu_warn(interaction, FakeMember(50, log=world.log)))

    (modal,) = interaction.modals
    assert (modal.action, modal.target_id) == ("warn", 50)
    assert modal.title == "Warn member" and modal.length is None


def test_the_timeout_menu_offers_ten_minutes_to_edit(world: Any) -> None:
    cog = Cases(cast("Any", world.bot))
    interaction = menu_interaction(world)

    asyncio.run(cog.menu_timeout(interaction, FakeMember(50, log=world.log)))

    (modal,) = interaction.modals
    assert modal.action == "timeout" and modal.length is not None
    assert modal.length.default == "10m" and modal.length.max_length == 10


@pytest.mark.parametrize(
    ("member_position", "permissions", "expected"),
    [
        (9, ALL, "You can't do that to someone whose highest role"),
        (1, discord.Permissions.none(), "You need the Moderate Members permission to do that."),
    ],
)
def test_a_menu_refuses_before_opening_a_form_when_the_commands_would(
    world: Any, member_position: int, permissions: discord.Permissions, expected: str
) -> None:
    cog = Cases(cast("Any", world.bot))
    interaction = menu_interaction(world, permissions=permissions)

    asyncio.run(cog.menu_warn(interaction, FakeMember(50, position=member_position, log=world.log)))

    assert interaction.modals == []
    ((_, _, kwargs),) = interaction.sent
    assert kwargs["embed"].description.startswith(expected) and kwargs["ephemeral"] is True


def test_a_menu_outside_a_server_does_nothing(world: Any) -> None:
    cog = Cases(cast("Any", world.bot))
    interaction = menu_interaction(world)
    interaction.guild = None

    asyncio.run(cog.menu_warn(interaction, FakeMember(50)))

    assert interaction.modals == []
    assert interaction.sent[0][2]["embed"].description.startswith("Moderation needs a server")


def test_view_cases_shows_the_first_page_privately(world: Any) -> None:
    world.store.listing = [make_case(case_no=n, created_at=STAMP) for n in range(9, 2, -1)]
    cog = Cases(cast("Any", world.bot))
    interaction = menu_interaction(world)
    interaction.response.is_done = lambda: True  # the menu defers first

    asyncio.run(cog.menu_cases(interaction, FakeUser(50)))

    assert interaction.deferred == [True]
    ((kind, _, kwargs),) = interaction.sent
    assert kind == "followup" and kwargs["ephemeral"] is True
    (button,) = kwargs["view"].children
    assert button.custom_id == "aha:cases:50:5:60:0:"
    assert world.store.list_calls == [(11, 50, PAGE_SIZE + 1, None, None, False)]


def test_view_cases_is_for_moderators_and_needs_a_database(world: Any) -> None:
    cog = Cases(cast("Any", world.bot))
    interaction = menu_interaction(world, permissions=discord.Permissions.none())
    asyncio.run(cog.menu_cases(interaction, FakeUser(50)))
    assert interaction.sent[0][2]["embed"].description == "Only moderators can see case data."
    assert interaction.deferred == [] and world.store.list_calls == []

    world.bot.db = None
    interaction = menu_interaction(world)
    asyncio.run(cog.menu_cases(interaction, FakeUser(50)))
    assert interaction.sent[0][2]["embed"].description.startswith("Moderation needs a server")


# ----------------------------------------------------------------------------- the form


class Submit(StubInteraction):
    def __init__(self, world: Any) -> None:
        super().__init__(user_id=60)
        self.user: Any = world.moderator
        self.guild: Any = world.guild
        self.client: Any = world.bot
        self.permissions = ALL


class FakeModeration(Moderation):
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.fail: BaseException | None = None

    async def run_action(
        self,
        ctx: Speaker,
        action: str,
        target: discord.abc.Snowflake,
        reason: str,
        *,
        duration: timedelta | None = None,
        delete_seconds: int = 0,
    ) -> None:
        self.calls.append((ctx.locale, action, target.id, reason, {"duration": duration}))
        if self.fail is not None:
            raise self.fail


def submit(modal: ReasonModal, interaction: Any) -> None:
    asyncio.run(modal.on_submit(as_interaction(interaction)))


def test_the_forms_fields_follow_the_action(world: Any) -> None:
    warn = ReasonModal("warn", 50)
    timeout = ReasonModal("timeout", 50, "de")

    assert warn.length is None and warn.reason.required is False
    assert warn.reason.max_length == 512
    assert [type(child).__name__ for child in warn.children] == ["Label"]
    assert timeout.title == "Mitglied stummschalten"
    assert len(timeout.children) == 2


def test_submitting_a_warning_runs_the_commands_own_flow(world: Any) -> None:
    moderation = FakeModeration()
    world.bot.known_cogs["Moderation"] = moderation
    world.guild.known[50] = FakeMember(50, log=world.log)
    modal = ReasonModal("warn", 50)
    modal.reason._value = "spamming"  # what the moderator typed
    interaction = Submit(world)

    submit(modal, interaction)

    assert interaction.deferred == [True]
    assert moderation.calls == [("en-US", "warn", 50, "spamming", {"duration": None})]


def test_submitting_a_timeout_passes_the_parsed_length(world: Any) -> None:
    moderation = FakeModeration()
    world.bot.known_cogs["Moderation"] = moderation
    world.guild.known[50] = FakeMember(50, log=world.log)
    modal = ReasonModal("timeout", 50)
    assert modal.length is not None
    modal.length._value = "2h"
    submit(modal, Submit(world))

    assert moderation.calls[0][4] == {"duration": timedelta(hours=2)}
    assert moderation.calls[0][3] == ""  # no reason typed


@pytest.mark.parametrize("bad", ["30s", "29d", "soon"])
def test_a_bad_length_in_the_form_is_explained_and_nothing_runs(world: Any, bad: str) -> None:
    moderation = FakeModeration()
    world.bot.known_cogs["Moderation"] = moderation
    modal = ReasonModal("timeout", 50)
    assert modal.length is not None
    modal.length._value = bad
    interaction = Submit(world)

    submit(modal, interaction)

    assert moderation.calls == []
    ((_, _, kwargs),) = interaction.sent
    assert kwargs["embed"].description == (
        "Give a length like `30m`, `2h` or `7d`, from 1 minute(s) to 28 days."
    )


def test_a_form_for_someone_who_is_gone_says_so(world: Any) -> None:
    moderation = FakeModeration()
    world.bot.known_cogs["Moderation"] = moderation
    interaction = Submit(world)

    submit(ReasonModal("warn", 50), interaction)

    assert moderation.calls == []
    assert interaction.sent[0][2]["embed"].description.startswith(
        "Discord does not know that person"
    )


def test_a_form_without_the_moderation_cog_or_a_server_says_so(world: Any) -> None:
    interaction = Submit(world)
    submit(ReasonModal("warn", 50), interaction)
    assert interaction.sent[0][2]["embed"].description.startswith("Moderation needs a server")

    world.bot.known_cogs["Moderation"] = FakeModeration()
    interaction = Submit(world)
    interaction.guild = None
    submit(ReasonModal("warn", 50), interaction)
    assert interaction.sent[0][2]["embed"].description.startswith("Moderation needs a server")


def test_a_form_that_fails_is_logged_and_answered(
    world: Any, caplog: pytest.LogCaptureFixture
) -> None:
    moderation = FakeModeration()
    moderation.fail = RuntimeError("boom")
    world.bot.known_cogs["Moderation"] = moderation
    world.guild.known[50] = FakeMember(50, log=world.log)
    interaction = Submit(world)

    with caplog.at_level("ERROR", logger="aha.cogs.cases"):
        submit(ReasonModal("warn", 50), interaction)

    assert caplog.messages == ["A moderation menu failed"]
    assert interaction.sent[-1][2]["embed"].description.startswith("Discord could not do that")


def test_a_failure_to_even_report_a_failure_is_survived(
    world: Any, caplog: pytest.LogCaptureFixture
) -> None:
    moderation = FakeModeration()
    moderation.fail = RuntimeError("boom")
    world.bot.known_cogs["Moderation"] = moderation
    world.guild.known[50] = FakeMember(50, log=world.log)
    interaction = Submit(world)
    cast("Any", interaction.response).is_done = lambda: True  # followups from here on

    async def broken(*args: Any, **kwargs: Any) -> None:
        raise discord.HTTPException(cast("Any", Named(status=500, reason="x")), "x")

    cast("Any", interaction.followup).send = broken

    with caplog.at_level("WARNING", logger="aha.cogs.cases"):
        submit(ReasonModal("warn", 50), interaction)

    assert "Could not tell the moderator that the menu failed" in caplog.messages


def test_setup_adds_the_cog_and_the_paging_button(world: Any) -> None:
    asyncio.run(cases_setup(cast("Any", world.bot)))

    assert world.bot.items == [CasesButton]
    (cog,) = world.bot.cogs
    assert isinstance(cog, Cases) and cog.bot is world.bot


# ------------------------------------------------------------ mutation-killing details


def german(ctx: StubContext) -> StubContext:
    ctx.interaction = Named(locale=discord.Locale.german, guild_locale=None)
    return ctx


def test_the_menus_hand_the_interaction_and_member_to_the_right_handler(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str, Any, Any]] = []
    cog = Cases(cast("Any", world.bot))

    for name in ("menu_warn", "menu_timeout", "menu_cases"):

        async def record(interaction: Any, member: Any, name: str = name) -> None:
            seen.append((name, interaction, member))

        monkeypatch.setattr(cog, name, record)
    interaction, member = object(), object()

    for menu in cog._menus:
        asyncio.run(menu.callback(cast("Any", interaction), cast("Any", member)))

    assert seen == [
        ("menu_warn", interaction, member),
        ("menu_timeout", interaction, member),
        ("menu_cases", interaction, member),
    ]


def test_unloading_removes_each_menu_by_name_and_kind(world: Any) -> None:
    cog = Cases(cast("Any", world.bot))

    asyncio.run(cog.cog_unload())

    assert world.bot.tree.removed == [
        ("Warn…", discord.AppCommandType.user),
        ("Timeout 10 minutes", discord.AppCommandType.user),
        ("View cases", discord.AppCommandType.user),
    ]


def test_a_summary_with_nothing_in_it_and_one_with_only_unknown_kinds_is_empty() -> None:
    assert summary_line({"made_up": (4, 4)}, "en-US") == "No cases."
    assert summary_line({}, "de") == "Keine Fälle."


def test_a_case_line_in_german_has_german_words_and_an_exact_cut() -> None:
    case = make_case(
        case_no=2,
        action="ban",
        status="revoked",
        moderator_id=None,
        created_at=STAMP,
        reason="r" * 150,
    )

    assert case_line(case, "de") == (
        f"**#2** Bann · Aufgehoben · <t:{int(STAMP.timestamp())}:d> · unbekannt\n> "
        + "r" * (PREVIEW - 1)
        + "…"
    )


def test_exactly_one_page_of_cases_has_no_next_page_and_pages_join_with_a_blank_line() -> None:
    store = FakeCases()
    store.listing = [make_case(case_no=n, created_at=STAMP) for n in range(PAGE_SIZE, 0, -1)]
    store.summary = {"warn": (PAGE_SIZE, PAGE_SIZE)}

    embed, more = asyncio.run(
        page(cast("Any", store), 11, 50, None, include_revoked=True, action=None, locale="en-US")
    )

    assert more is None
    lines = [case_line(c, "en-US") for c in store.listing]
    assert embed.description == "Warning: 5 (5 active)\n\n" + "\n\n".join(lines)


def test_an_empty_page_and_the_button_speak_german() -> None:
    store = FakeCases()
    embed, _ = asyncio.run(
        page(cast("Any", store), 11, 50, None, include_revoked=True, action=None, locale="de")
    )
    view = pager(50, 7, 60, False, "", "de")

    assert embed.description == "Keine Fälle.\n\nKeine Fälle."
    assert view is not None and cast("Any", view.children[0]).item.label == "Ältere"
    plain = CasesButton(50, 7, 60, include_revoked=False)
    assert plain.custom_id == "aha:cases:50:7:60:0:"
    assert cast("Any", plain.item).label == "Older"
    assert cast("Any", plain.item).style == discord.ButtonStyle.secondary  # the default


def test_the_paging_checks_speak_german(world: Any) -> None:
    button = CasesButton(50, 7, 60, include_revoked=False)
    other = Click(world)
    other.user = FakeMember(61)
    other.locale = discord.Locale.german
    asyncio.run(button.interaction_check(as_interaction(other)))
    assert other.sent[0][1] == "Diese Seiten gehören dir nicht."

    demoted = Click(world, permissions=discord.Permissions.none())
    demoted.locale = discord.Locale.german
    asyncio.run(button.interaction_check(as_interaction(demoted)))
    assert demoted.sent[0][2]["embed"].description == "Nur Moderatoren sehen Falldaten."

    world.bot.db = None
    gone = Click(world)
    gone.locale = discord.Locale.german
    click(button, gone)
    assert gone.edited[0]["embed"].description.startswith("Moderation braucht einen Server")


def test_the_staff_gate_speaks_german_and_uses_the_bots_database(world: Any) -> None:
    ctx = german(ctx_for(world, permissions=discord.Permissions.none()))
    run(world, ctx, "case", 1)
    assert text(ctx) == "Nur Moderatoren sehen Falldaten."

    world.bot.db = None
    ctx = german(ctx_for(world))
    run(world, ctx, "case", 1)
    assert text(ctx).startswith("Moderation braucht einen Server")

    world.bot.db = Named()
    run(world, ctx_for(world), "case", 1)
    assert world.dbs[-1] is world.bot.db


def test_a_short_list_is_sent_as_the_embed_itself(world: Any) -> None:
    world.store.listing = [make_case(case_no=1, created_at=STAMP)]
    world.store.summary = {"warn": (1, 1)}
    ctx = ctx_for(world)

    run(world, ctx, "cases", FakeUser(50), None, False)

    embed, _ = last(ctx)
    assert (embed.description or "").startswith("Warning: 1 (1 active)\n\n**#1**")


class LiftSpy:
    """Stands in for ``Sanctions`` to see exactly what a revoke asks for."""

    calls: ClassVar[list[tuple[Any, ...]]] = []
    outcome: ClassVar[Any] = None

    def __init__(self, store: Any) -> None:
        self.store = store

    async def perform(
        self, guild: Any, moderator: Any, target: Any, action: str, **kwargs: Any
    ) -> Any:
        LiftSpy.calls.append((guild, moderator, target, action, kwargs))
        return LiftSpy.outcome


def test_a_revoke_asks_the_sanctions_for_exactly_the_lift_in_the_moderators_language(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aha.moderation import Outcome

    LiftSpy.calls = []
    LiftSpy.outcome = Outcome(make_case(), "none")
    monkeypatch.setattr(cases_module, "Sanctions", LiftSpy)
    world.store.cases[(11, 4)] = make_case(case_no=4, action="ban", target_id=50)
    ctx = german(ctx_for(world))

    run(world, ctx, "caserevoke", 4, "")

    ((guild, moderator, target, action, kwargs),) = LiftSpy.calls
    assert (guild, moderator, action) == (world.guild, world.moderator, "unban")
    assert target.id == 50
    assert kwargs["locale"] == "de"
    assert kwargs["reason"] == "Fall #4 aufgehoben"
    assert abs((kwargs["now"] - discord.utils.utcnow()).total_seconds()) < 60
    assert kwargs["now"].tzinfo is not None
    assert "dm_enabled" not in kwargs
    assert text(ctx) == "Fall #4 aufgehoben."


def test_a_revoke_that_discord_refuses_speaks_german_and_so_does_a_refusal(world: Any) -> None:
    world.store.cases[(11, 4)] = make_case(case_no=4, action="ban", target_id=50)
    world.guild.unban_error = discord.Forbidden(cast("Any", Named(status=403, reason="x")), "no")
    ctx = german(ctx_for(world))
    run(world, ctx, "caserevoke", 4, "")
    assert text(ctx).startswith("Discord hat abgelehnt")

    boss = FakeMember(50, position=9, log=world.log)
    boss.timed_out_until = STAMP
    world.guild.known[50] = boss
    world.store.cases[(11, 5)] = make_case(
        case_no=5, action="timeout", target_id=50, expires_at=STAMP
    )
    ctx = german(ctx_for(world))
    run(world, ctx, "caserevoke", 5, "")
    assert text(ctx).startswith("Das kannst du bei niemandem tun")

    world.guild.known.pop(50)
    world.bot.users[50] = FakeUser(50)
    ctx = german(ctx_for(world))
    run(world, ctx, "caserevoke", 5, "")
    assert text(ctx) == (
        "Fall #5 aufgehoben. Die Person ist nicht mehr auf dem Server, "
        "Discord hat die Stummschaltung also schon beendet."
    )


def test_a_refusal_of_a_menu_names_the_missing_permission_in_the_moderators_language(
    world: Any,
) -> None:
    cog = Cases(cast("Any", world.bot))
    interaction = menu_interaction(world, permissions=discord.Permissions.none())
    interaction.locale = discord.Locale.german

    asyncio.run(cog.menu_warn(interaction, FakeMember(50, log=world.log)))

    ((_, _, kwargs),) = interaction.sent
    assert kwargs["embed"].description == "Dafür brauchst du die Berechtigung Moderate Members."
    assert kwargs["ephemeral"] is True


def test_the_menus_unavailable_answers_are_private_and_german(world: Any) -> None:
    cog = Cases(cast("Any", world.bot))
    for which in ("warn", "cases"):
        interaction = menu_interaction(world)
        interaction.locale = discord.Locale.german
        interaction.guild = None
        if which == "warn":
            asyncio.run(cog.menu_warn(interaction, FakeMember(50)))
        else:
            asyncio.run(cog.menu_cases(interaction, FakeUser(50)))
        ((_, _, kwargs),) = interaction.sent
        assert kwargs["ephemeral"] is True
        assert kwargs["embed"].description.startswith("Moderation braucht einen Server")


def test_the_form_is_in_the_moderators_language_and_expires_in_five_minutes() -> None:
    warn = ReasonModal("warn", 50, "de")
    timeout = ReasonModal("timeout", 50, "de")

    assert warn.timeout == 300 and timeout.timeout == 300
    assert [child.text for child in cast("Any", warn.children)] == ["Grund"]
    assert [child.text for child in cast("Any", timeout.children)] == [
        "Wie lange (1m bis 28d)",
        "Grund",
    ]
    assert warn.reason.style == discord.TextStyle.paragraph
    assert warn.reason.required is False
    assert cast("Any", warn.children[0]).component is warn.reason
    assert cast("Any", timeout.children[0]).component is timeout.length


def test_every_answer_of_the_form_is_in_the_moderators_language(world: Any) -> None:
    interaction = Submit(world)
    interaction.locale = discord.Locale.german
    submit(ReasonModal("warn", 50), interaction)  # no Moderation cog
    assert interaction.sent[0][2]["embed"].description.startswith("Moderation braucht einen Server")

    world.bot.known_cogs["Moderation"] = FakeModeration()
    modal = ReasonModal("timeout", 50)
    assert modal.length is not None
    modal.length._value = "soon"
    interaction = Submit(world)
    interaction.locale = discord.Locale.german
    submit(modal, interaction)
    assert interaction.sent[0][2]["embed"].description == (
        "Gib eine Dauer wie `30m`, `2h` oder `7d` an, von 1 Minute(n) bis 28 Tagen."
    )

    interaction = Submit(world)
    interaction.locale = discord.Locale.german
    submit(ReasonModal("warn", 50), interaction)  # nobody with that id
    assert interaction.sent[0][2]["embed"].description.startswith("Discord kennt die Person nicht")

    world.bot.known_cogs["Moderation"].fail = RuntimeError("x")
    world.guild.known[50] = FakeMember(50, log=world.log)
    interaction = Submit(world)
    interaction.locale = discord.Locale.german
    submit(ReasonModal("warn", 50), interaction)
    assert interaction.sent[-1][2]["embed"].description.startswith(
        "Discord konnte das gerade nicht"
    )


def test_a_moderator_without_the_needed_permission_is_told_which_one(world: Any) -> None:
    sleeper = FakeMember(50, position=1, log=world.log)
    sleeper.timed_out_until = STAMP
    world.guild.known[50] = sleeper
    world.store.cases[(11, 4)] = make_case(
        case_no=4, action="timeout", target_id=50, expires_at=STAMP
    )
    only_messages = discord.Permissions(manage_messages=True)

    ctx = ctx_for(world, permissions=only_messages)
    run(world, ctx, "caserevoke", 4, "")
    assert text(ctx) == "You need the Moderate Members permission to do that."

    ctx = german(ctx_for(world, permissions=only_messages))
    run(world, ctx, "caserevoke", 4, "")
    assert text(ctx) == "Dafür brauchst du die Berechtigung Moderate Members."


def test_the_form_a_menu_opens_is_in_the_moderators_language(world: Any) -> None:
    cog = Cases(cast("Any", world.bot))
    interaction = menu_interaction(world)
    interaction.locale = discord.Locale.german

    asyncio.run(cog.menu_timeout(interaction, FakeMember(50, log=world.log)))

    (modal,) = interaction.modals
    assert modal.title == "Mitglied stummschalten"


def test_a_non_moderator_is_refused_privately_and_in_their_language_by_view_cases(
    world: Any,
) -> None:
    cog = Cases(cast("Any", world.bot))
    interaction = menu_interaction(world, permissions=discord.Permissions.none())
    interaction.locale = discord.Locale.german

    asyncio.run(cog.menu_cases(interaction, FakeUser(50)))

    ((_, _, kwargs),) = interaction.sent
    assert kwargs["ephemeral"] is True
    assert kwargs["embed"].description == "Nur Moderatoren sehen Falldaten."


# ------------------------------------------------------------- review fixes (#233)


def timed_out(world: Any, until: datetime | None, case_ends: datetime | None = STAMP) -> FakeMember:
    member = FakeMember(50, position=1, log=world.log)
    member.timed_out_until = until
    world.guild.known[50] = member
    world.store.cases[(11, 4)] = make_case(
        case_no=4, action="timeout", target_id=50, expires_at=case_ends
    )
    return member


@pytest.mark.parametrize(
    "until",
    [None, STAMP + timedelta(days=1), STAMP - timedelta(minutes=5)],
    ids=["ended", "replaced-by-a-longer-one", "replaced-by-a-shorter-one"],
)
def test_revoking_an_old_timeout_never_cuts_short_a_different_one(world: Any, until: Any) -> None:
    member = timed_out(world, until)
    ctx = ctx_for(world)

    run(world, ctx, "caserevoke", 4, "")

    assert member.timeouts == [] and world.store.opened == []
    assert text(ctx) == (
        "Revoked case #4. Their timeout had already ended or was replaced by a newer one, "
        "so nothing was lifted."
    )
    assert world.store.revoked_cases == [(11, 4)]


def test_a_timeout_end_within_the_tolerance_still_counts_as_the_same_one(world: Any) -> None:
    member = timed_out(world, STAMP + timedelta(seconds=59))

    run(world, ctx_for(world), "caserevoke", 4, "")

    assert member.timeouts == [(None, {"reason": "Mod (60): Case #4 revoked"})]


def test_a_timeout_end_just_beyond_the_tolerance_is_a_different_timeout(world: Any) -> None:
    member = timed_out(world, STAMP + timedelta(seconds=61))

    run(world, ctx_for(world), "caserevoke", 4, "")

    assert member.timeouts == []


def test_a_timeout_case_without_an_end_cannot_be_matched_to_a_running_timeout(world: Any) -> None:
    member = timed_out(world, STAMP, case_ends=None)

    run(world, ctx_for(world), "caserevoke", 4, "")

    assert member.timeouts == [] and world.store.revoked_cases == [(11, 4)]


def test_a_ban_the_person_is_no_longer_under_can_still_be_closed(world: Any) -> None:
    world.store.cases[(11, 4)] = make_case(case_no=4, action="ban", target_id=50)
    world.guild.unban_error = discord.NotFound(cast("Any", Named(status=404, reason="x")), "none")
    ctx = ctx_for(world)

    run(world, ctx, "caserevoke", 4, "")

    assert (
        text(ctx) == "Revoked case #4. They are not banned any more, so there was nothing to lift."
    )
    assert world.store.revoked_cases == [(11, 4)] and world.store.opened == []


def test_a_revoke_that_loses_a_race_says_the_case_has_already_ended(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.store.cases[(11, 4)] = make_case(case_no=4, action="warn")

    async def lost(guild_id: int, case_no: int) -> None:
        return None

    monkeypatch.setattr(world.store, "revoke_case", lost)
    ctx = ctx_for(world)

    run(world, ctx, "caserevoke", 4, "")

    assert text(ctx) == "Only an active warning, note, timeout or ban can be revoked."


@pytest.mark.parametrize(
    ("permissions", "case_moderator", "allowed"),
    [
        (discord.Permissions(manage_messages=True), 77, False),
        (discord.Permissions(manage_messages=True), 60, True),
        (discord.Permissions(manage_messages=True, manage_guild=True), 77, True),
        (discord.Permissions(moderate_members=True), 77, True),
    ],
    ids=["purge-only", "own-case", "manage-server", "moderate-members"],
)
def test_who_may_revoke_a_warning_or_note(
    world: Any, permissions: discord.Permissions, case_moderator: int, allowed: bool
) -> None:
    world.store.cases[(11, 4)] = make_case(case_no=4, action="note", moderator_id=case_moderator)
    ctx = ctx_for(world, permissions=permissions)

    run(world, ctx, "caserevoke", 4, "")

    assert (world.store.revoked_cases == [(11, 4)]) is allowed
    if not allowed:
        assert text(ctx) == (
            "Only someone who can warn (Moderate Members), the moderator who made the case, or "
            "someone with Manage Server can revoke a warning or note."
        )


def test_the_refusal_to_revoke_speaks_german(world: Any) -> None:
    world.store.cases[(11, 4)] = make_case(case_no=4, action="warn", moderator_id=77)
    ctx = german(ctx_for(world, permissions=discord.Permissions(manage_messages=True)))

    run(world, ctx, "caserevoke", 4, "")

    assert text(ctx).startswith("Eine Verwarnung oder Notiz heben nur auf")


def test_a_revoke_redraws_the_mod_log_post_as_revoked(world: Any) -> None:
    case = make_case(case_no=4, action="warn", log_message_id=999)
    world.store.cases[(11, 4)] = case
    channel = LogChannel()
    world.bot.channels[555] = channel
    world.bot.guild_settings = FakeSettingsCache(GuildSettings(11, mod_log_channel_id=555))

    async def revoke(guild_id: int, case_no: int) -> Any:
        from dataclasses import replace

        return replace(case, status="revoked")

    world.store.revoke_case = revoke
    ctx = ctx_for(world)

    run(world, ctx, "caserevoke", 4, "")

    ((message_id, sent),) = channel.edits
    assert message_id == 999
    assert {f.name: f.value for f in sent["embed"].fields}["Status"] == "Revoked"


def test_a_timeout_end_exactly_at_the_tolerance_is_still_the_same_timeout(world: Any) -> None:
    member = timed_out(world, STAMP + timedelta(seconds=cases_module.TIMEOUT_MATCH))

    run(world, ctx_for(world), "caserevoke", 4, "")

    assert member.timeouts != []


def test_the_nothing_to_lift_notes_speak_german(world: Any) -> None:
    timed_out(world, None)
    ctx = german(ctx_for(world))
    run(world, ctx, "caserevoke", 4, "")
    assert text(ctx) == (
        "Fall #4 aufgehoben. Die Stummschaltung war schon beendet oder durch eine neuere "
        "ersetzt, es wurde also nichts aufgehoben."
    )

    world.store.cases[(11, 6)] = make_case(case_no=6, action="ban", target_id=51)
    world.guild.unban_error = discord.NotFound(cast("Any", Named(status=404, reason="x")), "none")
    ctx = german(ctx_for(world))
    run(world, ctx, "caserevoke", 6, "")
    assert text(ctx) == (
        "Fall #6 aufgehoben. Die Person ist nicht mehr gebannt, es gab also nichts aufzuheben."
    )
