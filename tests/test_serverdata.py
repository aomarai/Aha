"""``/serverdata``: export and two-step deletion for a server's owner or an administrator (#228)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any, cast

import discord
import pytest
from discord.ext import commands

from aha import dataexport, guilddata
from aha.cogs import serverdata as sd
from aha.cogs.serverdata import (
    CONFIRM_WINDOW,
    DELETE_KIND,
    FILES_PER_MESSAGE,
    ServerData,
    ServerDataButton,
)
from aha.cogs.serverdata import setup as sd_setup
from aha.dataexport import Export
from aha.jobstore import Job
from tests.helpers import Named, StubContext, StubInteraction, as_context, as_interaction

NOW = 1_900_000_000.0
OWNER = 99
DB = Named()


class FakeBot:
    def __init__(self, db: Any = None) -> None:
        self.db = db
        self.guild_settings: Any = None
        self.scheduler: Any = None
        self.cogs: list[Any] = []
        self.items: list[Any] = []

    async def add_cog(self, cog: Any) -> None:
        self.cogs.append(cog)

    def add_dynamic_items(self, *items: Any) -> None:
        self.items.extend(items)


class State:
    """Replaces the store wiring and the guilddata functions with recorders."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.stores = Named()
        self.counts: dict[str, int] = {"events": 2, "event_rsvps": 5}
        self.calls: list[tuple[Any, ...]] = []
        self.export = Export({"events": [{"guild_id": 11}]})
        self.fail: Exception | None = None
        self.jobs: list[tuple[Any, ...]] = []
        monkeypatch.setattr(sd, "stores_for", lambda bot: None if bot.db is None else self.stores)
        monkeypatch.setattr(sd, "now", lambda: NOW)

        async def count(stores: Any, guild_id: int, scope: str) -> dict[str, int]:
            self.calls.append(("count", guild_id, scope))
            return self.counts

        async def purge(stores: Any, guild_id: int, scope: str) -> int:
            self.calls.append(("purge", guild_id, scope))
            return 7

        async def export(stores: Any, guild_id: int) -> Export:
            self.calls.append(("export", guild_id))
            if self.fail:
                raise self.fail
            return self.export

        monkeypatch.setattr(guilddata, "count", count)
        monkeypatch.setattr(guilddata, "purge", purge)
        monkeypatch.setattr(guilddata, "export", export)

        class Jobs:
            def __init__(self, db: Any) -> None:
                self.db = db

            async def enqueue(self, kind: str, run_at: Any, **kwargs: Any) -> int:
                outer.jobs.append((kind, kwargs))
                return 1

        outer = self
        monkeypatch.setattr(sd, "JobStore", Jobs)


def _guild(*, owner: int = OWNER, limit: int = 25_000_000) -> Any:
    return Named(id=11, owner_id=owner, filesize_limit=limit)


def _ctx(*, user: int = 33, administrator: bool = False, guild: Any = None) -> StubContext:
    ctx = StubContext()
    ctx.author = Named(id=user)
    ctx.guild = guild if guild is not None else _guild()
    ctx.permissions = discord.Permissions(administrator=administrator, manage_guild=True)
    return ctx


def run(cog: ServerData, ctx: StubContext, action: str, scope: str = "all") -> None:
    asyncio.run(cast("Any", cog.serverdata.callback)(cog, as_context(ctx), action, scope))


def _cog(db: Any = DB) -> ServerData:
    return ServerData(cast("Any", FakeBot(db)))


# ------------------------------------------------------------------------------ permissions


@pytest.mark.parametrize("action", ["export", "delete"])
def test_manage_server_alone_is_refused(monkeypatch: pytest.MonkeyPatch, action: str) -> None:
    state = State(monkeypatch)
    ctx = _ctx()

    run(_cog(), ctx, action)

    ((_, kwargs),) = ctx.replies
    assert kwargs["ephemeral"] is True
    assert kwargs["embed"].description == "Only the server's owner or an administrator can do this."
    assert state.calls == []  # nothing was counted, exported or deleted


def test_an_administrator_and_the_owner_are_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    state = State(monkeypatch)

    run(_cog(), _ctx(administrator=True), "delete")
    run(_cog(), _ctx(user=OWNER), "delete")

    assert state.calls == [("count", 11, "all"), ("count", 11, "all")]


def test_may_manage_is_the_owner_or_the_administrator_permission() -> None:
    admin, plain = discord.Permissions(administrator=True), discord.Permissions(manage_guild=True)

    assert sd.may_manage(plain, 5, 5) and sd.may_manage(admin, 5, 6)
    assert not sd.may_manage(plain, 5, 6) and not sd.may_manage(plain, None, 6)


def test_without_a_database_there_is_nothing_to_do(monkeypatch: pytest.MonkeyPatch) -> None:
    State(monkeypatch)
    ctx = _ctx(administrator=True)

    run(_cog(None), ctx, "export")

    ((_, kwargs),) = ctx.replies
    assert "nothing to export or delete" in kwargs["embed"].description


# ------------------------------------------------------------------------------ export


def test_the_export_is_a_private_json_file_sized_for_the_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = State(monkeypatch)
    captured: list[Any] = []
    real = dataexport.render

    def render(export: Export, generated_at: Any, limit: int, **subject: int) -> list[bytes]:
        captured.append((subject, limit))
        return real(export, generated_at, limit, **subject)

    monkeypatch.setattr("aha.cogs.serverdata.render", render)
    ctx = _ctx(administrator=True, guild=_guild(limit=52_428_800))

    run(_cog(), ctx, "export")

    assert ctx.deferred == [True]
    assert state.calls == [("export", 11)]
    assert captured == [({"guild_id": 11}, 52_428_800)]
    ((_, kwargs),) = ctx.replies
    assert kwargs["ephemeral"] is True
    assert kwargs["embed"].description.startswith("Here is what Aha stores for this server: 1 row")
    (file,) = kwargs["files"]
    assert file.filename == "aha-serverdata.json"
    assert json.loads(file.fp.read())["guild_id"] == "11"


def test_a_failed_export_sends_nothing_and_says_so(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    state = State(monkeypatch)
    state.fail = RuntimeError("down")
    ctx = _ctx(administrator=True)

    with caplog.at_level(logging.ERROR, logger="aha.cogs.serverdata"):
        run(_cog(), ctx, "export")

    ((_, kwargs),) = ctx.replies
    assert "nothing was sent" in kwargs["embed"].description and "files" not in kwargs
    assert [r.getMessage() for r in caplog.records] == ["Could not build a server data export"]


def test_a_big_export_goes_in_several_messages(monkeypatch: pytest.MonkeyPatch) -> None:
    State(monkeypatch)
    monkeypatch.setattr(
        "aha.cogs.serverdata.render", lambda *a, **k: [b"{}"] * (FILES_PER_MESSAGE + 1)
    )
    ctx = _ctx(administrator=True)

    run(_cog(), ctx, "export")

    first, second = (kwargs for _, kwargs in ctx.replies)
    assert [len(first["files"]), len(second["files"])] == [FILES_PER_MESSAGE, 1]
    assert first["embed"] is not None and second["embed"] is None
    assert second["files"][0].filename == "aha-serverdata-11-of-11.json"


# ------------------------------------------------------------------------------ delete: ask


def test_deleting_first_shows_the_counts_and_an_expiring_button_only_the_invoker_can_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    State(monkeypatch)
    ctx = _ctx(administrator=True)

    run(_cog(), ctx, "delete", "events")

    ((_, kwargs),) = ctx.replies
    assert kwargs["ephemeral"] is True
    embed = kwargs["embed"]
    assert embed.title == "Delete this server's data?"
    assert embed.description == (
        "This permanently deletes **the events and their answers** for this server, 7 row(s):\n"
        "- events: 2\n- event answers: 5\n\n"
        "It cannot be undone, and people's own `/forgetme` and `/mydata` are not affected. "
        "Press the button within 60 seconds to confirm."
    )
    (button,) = kwargs["view"].children
    assert button.custom_id == f"aha:serverdata:del:11:events:33:{int(NOW) + CONFIRM_WINDOW}"
    assert button.item.style == discord.ButtonStyle.danger
    assert kwargs["view"].timeout is None


def test_a_scope_with_nothing_in_it_deletes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    state = State(monkeypatch)
    state.counts = {}
    ctx = _ctx(administrator=True)

    run(_cog(), ctx, "delete", "music")

    ((_, kwargs),) = ctx.replies
    assert kwargs["embed"].description == "Aha stores nothing for this server in that scope."
    assert "view" not in kwargs


def test_the_command_metadata() -> None:
    command = ServerData.serverdata
    assert command.qualified_name == "serverdata"
    assert command.extras["category"] == "Admin"
    assert command.cooldown is not None
    assert (command.cooldown.rate, command.cooldown.per) == (1, 10)
    # per user, so a non-admin who may see the command cannot lock the real admin out
    assert command._buckets.type == commands.BucketType.user
    assert (DELETE_KIND, CONFIRM_WINDOW) == ("guild_data_delete", 60)


# ------------------------------------------------------------------------------ the button


def _click(
    button: ServerDataButton,
    *,
    user: int = 33,
    guild: Any = "default",
    administrator: bool = True,
    db: Any = DB,
) -> StubInteraction:
    interaction = StubInteraction(user_id=user)
    interaction.client = FakeBot(db)
    interaction.guild = _guild() if guild == "default" else guild
    cast("Any", interaction).permissions = discord.Permissions(administrator=administrator)
    asyncio.run(button.callback(as_interaction(interaction)))
    return interaction


def _button(scope: str = "all", expires: float = NOW + 30, guild_id: int = 11) -> ServerDataButton:
    return ServerDataButton(guild_id, scope, 33, int(expires))


def test_a_confirmed_click_schedules_the_deletion_job_for_this_server(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    state = State(monkeypatch)

    with caplog.at_level(logging.INFO, logger="aha.audit"):
        interaction = _click(_button("music"))

    assert state.jobs == [("guild_data_delete", {"guild_id": 11, "payload": {"scope": "music"}})]
    (edited,) = interaction.edited
    assert edited["view"] is None  # the button is gone, so it cannot be pressed twice
    assert "scheduled" in edited["embed"].description
    (record,) = caplog.records
    extra = cast("Any", record)
    assert (extra.event, extra.scope) == ("serverdata.requested", "music")


def test_an_expired_confirmation_deletes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    state = State(monkeypatch)

    interaction = _click(_button(expires=NOW - 1))

    assert state.jobs == []
    assert "expired" in interaction.edited[0]["embed"].description


def test_a_click_at_exactly_the_expiry_still_works(monkeypatch: pytest.MonkeyPatch) -> None:
    state = State(monkeypatch)

    _click(_button(expires=NOW))

    assert len(state.jobs) == 1


@pytest.mark.parametrize(
    "case",
    ["demoted", "other_server", "no_guild", "bad_scope"],
)
def test_a_click_is_refused_when_the_clicker_may_no_longer_manage_or_it_is_the_wrong_place(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    state = State(monkeypatch)
    kwargs: dict[str, Any] = {}
    button = _button()
    if case == "demoted":
        kwargs["administrator"] = False
    elif case == "other_server":
        kwargs["guild"] = Named(id=12, owner_id=OWNER)
    elif case == "no_guild":
        kwargs["guild"] = None
    else:
        button = _button("everything")

    interaction = _click(button, **kwargs)

    assert state.jobs == []
    assert "owner or an administrator" in interaction.edited[0]["embed"].description


def test_the_owner_may_confirm_without_the_administrator_permission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = State(monkeypatch)

    _click(_button(), user=33, guild=_guild(owner=33), administrator=False)

    assert len(state.jobs) == 1


def test_a_click_without_a_database_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    state = State(monkeypatch)

    interaction = _click(_button(), db=None)

    assert state.jobs == []
    assert "nothing to export or delete" in interaction.edited[0]["embed"].description


def test_someone_elses_click_is_refused_privately() -> None:
    interaction = StubInteraction(user_id=44)

    allowed = asyncio.run(_button().interaction_check(as_interaction(interaction)))

    assert allowed is False
    ((kind, content, kwargs),) = interaction.sent
    assert (kind, content, kwargs["ephemeral"]) == (
        "response",
        "This confirmation isn't yours.",
        True,
    )


def test_the_invoker_passes_the_check() -> None:
    interaction = StubInteraction(user_id=33)

    assert asyncio.run(_button().interaction_check(as_interaction(interaction))) is True


def test_a_button_is_rebuilt_from_its_custom_id_alone() -> None:
    pattern = ServerDataButton.__discord_ui_compiled_template__.pattern
    match = re.fullmatch(pattern, "aha:serverdata:del:11:events:33:1900000100")
    assert match is not None

    button = asyncio.run(
        ServerDataButton.from_custom_id(
            as_interaction(StubInteraction()), cast("Any", Named()), match
        )
    )

    assert (button.guild_id, button.scope, button.owner_id, button.expires) == (
        11,
        "events",
        33,
        1_900_000_100,
    )
    assert re.fullmatch(pattern, "aha:serverdata:del:11:events:33") is None


# ------------------------------------------------------------------------------ the job


def _job(payload: dict[str, Any], guild_id: int | None = 11) -> Job:
    from datetime import UTC, datetime

    return Job(5, DELETE_KIND, datetime(2030, 1, 1, tzinfo=UTC), None, guild_id, payload, 1)


def test_the_job_deletes_the_scope_logs_the_count_and_drops_the_cached_settings(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    state = State(monkeypatch)
    dropped: list[int] = []

    class Cache:
        async def delete(self, guild_id: int) -> bool:
            dropped.append(guild_id)
            return True

    bot = FakeBot(Named())
    bot.guild_settings = Cache()
    cog = ServerData(cast("Any", bot))

    with caplog.at_level(logging.INFO, logger="aha.audit"):
        asyncio.run(cog.delete(_job({"scope": "all"})))

    assert state.calls == [("purge", 11, "all")]
    assert dropped == [11]
    (record,) = caplog.records
    extra = cast("Any", record)
    assert (extra.event, extra.scope, extra.rows) == ("serverdata.deleted", "all", 7)


def test_a_scope_that_leaves_the_settings_alone_does_not_touch_the_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    State(monkeypatch)
    bot = FakeBot(Named())
    bot.guild_settings = Named(delete=lambda guild_id: pytest.fail("cache touched"))

    asyncio.run(ServerData(cast("Any", bot)).delete(_job({"scope": "events"})))


def test_a_malformed_job_is_ignored_not_retried(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    state = State(monkeypatch)
    cog = _cog()

    with caplog.at_level(logging.WARNING, logger="aha.cogs.serverdata"):
        asyncio.run(cog.delete(_job({"scope": "bogus"})))
        asyncio.run(cog.delete(_job({})))
        asyncio.run(cog.delete(_job({"scope": "all"}, guild_id=None)))
        asyncio.run(_cog(None).delete(_job({"scope": "all"})))

    assert state.calls == []
    assert len(caplog.records) == 4


# ------------------------------------------------------------------------------ setup


def test_setup_registers_the_button_the_cog_and_the_job_handler() -> None:
    bot = FakeBot()
    registered: list[tuple[str, Any]] = []
    bot.scheduler = Named(register=lambda kind, handler: registered.append((kind, handler)))

    asyncio.run(sd_setup(cast("Any", bot)))

    (cog,) = bot.cogs
    assert bot.items == [ServerDataButton]
    assert registered == [(DELETE_KIND, cog.delete)]


def test_setup_without_a_scheduler_only_adds_the_cog() -> None:
    bot = FakeBot()

    asyncio.run(sd_setup(cast("Any", bot)))

    assert len(bot.cogs) == 1


def test_the_stores_sit_on_the_bots_database() -> None:
    database = Named()

    stores = sd.stores_for(cast("Any", FakeBot(database)))

    assert stores is not None
    assert all(
        cast("Any", store)._db is database
        for store in (stores.settings, stores.shows, stores.queue, stores.events, stores.jobs)
    )
    assert sd.stores_for(cast("Any", FakeBot(None))) is None


def test_the_clock_seams_are_real(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.undo()

    assert abs(sd.now() - __import__("time").time()) < 5
    assert sd.utcnow().tzinfo is not None


def test_the_describe_helper_lists_one_line_per_table_in_german() -> None:
    assert sd.describe({"voice_queue": 3, "events": 1}, "de") == (
        "- Titel in der Warteschlange: 3\n- Events: 1"
    )
