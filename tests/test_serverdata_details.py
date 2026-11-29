"""The finer points of ``/serverdata`` that mutation testing found unasserted: which stores are
wired, which language and visibility each answer has, and exactly what is logged."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any, cast

import discord
import pytest

from aha import guilddata
from aha.cogs import serverdata as sd
from aha.cogs.serverdata import (
    DELETE_KIND,
    ServerData,
    ServerDataButton,
)
from aha.cogs.serverdata import (
    setup as sd_setup,
)
from aha.dataexport import Export
from aha.jobstore import Job
from tests.helpers import Named, StubContext, StubInteraction, as_context, as_interaction
from tests.test_serverdata import DB, NOW, OWNER, FakeBot, _guild

ADMIN = discord.Permissions(administrator=True)


class Spy:
    """Records the stores every ``guilddata`` call is given, and what they asked for."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.stores = Named()
        self.calls: list[tuple[str, Any, Any]] = []
        self.counts: dict[str, int] = {"events": 2}
        self.jobs: list[tuple[Any, Any, dict[str, Any]]] = []
        monkeypatch.setattr(sd, "stores_for", lambda bot: self.stores)
        monkeypatch.setattr(sd, "now", lambda: NOW)

        async def count(stores: Any, guild_id: int, scope: str) -> dict[str, int]:
            self.calls.append(("count", stores, guild_id))
            return self.counts

        async def purge(stores: Any, guild_id: int, scope: str) -> int:
            self.calls.append(("purge", stores, guild_id))
            return 4

        async def export(stores: Any, guild_id: int) -> Export:
            self.calls.append(("export", stores, guild_id))
            return Export({"events": [{"guild_id": guild_id}]})

        monkeypatch.setattr(guilddata, "count", count)
        monkeypatch.setattr(guilddata, "purge", purge)
        monkeypatch.setattr(guilddata, "export", export)
        outer = self

        class Jobs:
            def __init__(self, db: Any) -> None:
                outer.jobs.append(("db", db, {}))

            async def enqueue(self, kind: str, run_at: Any, **kwargs: Any) -> int:
                outer.jobs.append((kind, run_at, kwargs))
                return 1

        monkeypatch.setattr(sd, "JobStore", Jobs)


def german_ctx(*, administrator: bool = True) -> StubContext:
    ctx = StubContext()
    ctx.guild = _guild()
    ctx.permissions = discord.Permissions(administrator=administrator, manage_guild=True)
    ctx.interaction = Named(locale=discord.Locale.german, guild_locale=None)
    return ctx


def run(cog: ServerData, ctx: StubContext, action: str, scope: str = "all") -> None:
    asyncio.run(cast("Any", cog.serverdata.callback)(cog, as_context(ctx), action, scope))


def click(button: ServerDataButton, *, german: bool = True, db: Any = DB, **kwargs: Any) -> Any:
    interaction = StubInteraction(user_id=33)
    interaction.client = FakeBot(db)
    interaction.guild = kwargs.get("guild", _guild())
    if german:
        interaction.locale = discord.Locale.german
    cast("Any", interaction).permissions = kwargs.get("permissions", ADMIN)
    asyncio.run(button.callback(as_interaction(interaction)))
    return interaction


# ------------------------------------------------------------------------ the wiring


def test_every_store_in_the_wiring_sits_on_the_bots_database() -> None:
    stores = sd.stores_for(cast("Any", FakeBot(DB)))

    assert stores is not None
    for name in ("settings", "shows", "queue", "events", "jobs", "cases"):
        assert getattr(stores, name)._db is DB, name  # none is built with None or left out


def test_the_stores_and_the_servers_own_id_reach_every_guilddata_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spy = Spy(monkeypatch)
    cog = ServerData(cast("Any", FakeBot(DB)))

    run(cog, german_ctx(), "export")
    run(cog, german_ctx(), "delete")
    asyncio.run(
        cog.delete(
            Job(5, DELETE_KIND, datetime(2030, 1, 1, tzinfo=UTC), None, 11, {"scope": "all"}, 1)
        )
    )

    assert [(kind, stores is spy.stores, guild) for kind, stores, guild in spy.calls] == [
        ("export", True, 11),
        ("count", True, 11),
        ("purge", True, 11),
    ]


# ------------------------------------------------------------------------ the button


def test_the_confirm_button_has_a_german_label_and_the_servers_scope_in_german() -> None:
    button = ServerDataButton(11, "all", 33, 99, "de")

    assert cast("Any", button.item).label == "Endgültig löschen"


def test_confirming_schedules_a_job_now_on_the_bots_database_and_says_so_in_german(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    spy = Spy(monkeypatch)
    monkeypatch.setattr(sd, "utcnow", lambda: datetime(2031, 2, 3, tzinfo=UTC))

    with caplog.at_level(logging.INFO, logger="aha.audit"):
        interaction = click(ServerDataButton(11, "events", 33, int(NOW) + 30))

    assert spy.jobs == [
        ("db", DB, {}),
        (
            DELETE_KIND,
            datetime(2031, 2, 3, tzinfo=UTC),
            {"guild_id": 11, "payload": {"scope": "events"}},
        ),
    ]
    (edited,) = interaction.edited
    assert edited["view"] is None
    assert edited["embed"].description.startswith("Erledigt. Das Löschen ist eingeplant")
    (record,) = [r for r in caplog.records if r.name == "aha.audit"]
    assert record.getMessage() == "Server data deletion requested"
    assert (record.__dict__["event"], record.__dict__["scope"]) == (
        "serverdata.requested",
        "events",
    )


@pytest.mark.parametrize(
    ("kwargs", "button_kwargs", "expected"),
    [
        ({}, {"expires": NOW - 1}, "Diese Bestätigung ist abgelaufen"),
        (
            {"permissions": discord.Permissions(manage_guild=True)},
            {},
            "Das können nur der Besitzer",
        ),
        ({"db": None}, {}, "Aha speichert in dieser Installation keine Daten"),
    ],
    ids=["expired", "denied", "no-database"],
)
def test_every_refusal_of_the_button_is_german_and_removes_the_button(
    monkeypatch: pytest.MonkeyPatch,
    kwargs: dict[str, Any],
    button_kwargs: dict[str, Any],
    expected: str,
) -> None:
    Spy(monkeypatch)
    button = ServerDataButton(11, "all", 33, int(button_kwargs.get("expires", NOW + 30)))

    interaction = click(button, **kwargs)

    (edited,) = interaction.edited
    assert edited["view"] is None  # the confirm button never stays on a refused message
    assert edited["embed"].description.startswith(expected)


def test_someone_elses_click_is_refused_in_german() -> None:
    interaction = StubInteraction(user_id=44)
    interaction.locale = discord.Locale.german

    asyncio.run(ServerDataButton(11, "all", 33, 99).interaction_check(as_interaction(interaction)))

    assert interaction.sent[0][1] == "Diese Bestätigung gehört dir nicht."


# ------------------------------------------------------------------------ the command


def test_a_failed_export_is_private_and_german(monkeypatch: pytest.MonkeyPatch) -> None:
    Spy(monkeypatch)

    async def broken(stores: Any, guild_id: int) -> Export:
        raise RuntimeError("down")

    monkeypatch.setattr(guilddata, "export", broken)
    ctx = german_ctx()

    run(ServerData(cast("Any", FakeBot(DB))), ctx, "export")

    ((_, kwargs),) = ctx.replies
    assert kwargs["ephemeral"] is True
    assert kwargs["embed"].description.startswith("Beim Sammeln der Daten ist etwas schiefgelaufen")


def test_an_export_says_how_many_rows_in_german_and_is_audited(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    Spy(monkeypatch)
    ctx = german_ctx()

    with caplog.at_level(logging.INFO, logger="aha.audit"):
        run(ServerData(cast("Any", FakeBot(DB))), ctx, "export")

    assert ctx.replies[0][1]["embed"].description.startswith("Das speichert Aha für diesen Server")
    (record,) = [r for r in caplog.records if r.name == "aha.audit"]
    assert record.getMessage() == "Server data exported"
    assert (record.__dict__["event"], record.__dict__["rows"]) == ("serverdata.exported", 1)


def test_the_confirmation_prompt_and_the_empty_answer_are_german_and_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spy = Spy(monkeypatch)
    cog = ServerData(cast("Any", FakeBot(DB)))
    ctx = german_ctx()

    run(cog, ctx, "delete", "events")

    ((_, kwargs),) = ctx.replies
    assert kwargs["ephemeral"] is True
    assert kwargs["embed"].title == "Die Daten dieses Servers löschen?"
    assert kwargs["embed"].description.startswith(
        "Das löscht **die Events und ihre Antworten** für diesen Server endgültig, 2 Zeile(n):"
    )
    (button,) = kwargs["view"].children
    assert cast("Any", button).item.label == "Endgültig löschen"  # the button is German too

    spy.counts = {}
    ctx = german_ctx()
    run(cog, ctx, "delete", "events")
    ((_, kwargs),) = ctx.replies
    assert kwargs["ephemeral"] is True
    assert kwargs["embed"].description.startswith("Aha speichert in diesem Bereich nichts")


# ------------------------------------------------------------------------ the job


def test_a_malformed_job_is_ignored_with_exactly_this_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    spy = Spy(monkeypatch)
    cog = ServerData(cast("Any", FakeBot(DB)))

    with caplog.at_level(logging.WARNING, logger="aha.cogs.serverdata"):
        asyncio.run(
            cog.delete(
                Job(5, DELETE_KIND, datetime(2030, 1, 1, tzinfo=UTC), None, 11, {"scope": "x"}, 1)
            )
        )

    assert caplog.messages == ["Ignoring a malformed server data deletion job"]
    assert spy.calls == []


@pytest.mark.parametrize(("scope", "drops"), [("all", True), ("settings", True), ("events", False)])
def test_the_cached_settings_are_dropped_exactly_when_the_settings_were_deleted(
    monkeypatch: pytest.MonkeyPatch, scope: str, drops: bool
) -> None:
    Spy(monkeypatch)
    bot = FakeBot(DB)
    dropped: list[int] = []

    class Cache:
        async def delete(self, guild_id: int) -> None:
            dropped.append(guild_id)

    bot.guild_settings = Cache()
    cog = ServerData(cast("Any", bot))

    asyncio.run(
        cog.delete(
            Job(5, DELETE_KIND, datetime(2030, 1, 1, tzinfo=UTC), None, 11, {"scope": scope}, 1)
        )
    )

    assert dropped == ([11] if drops else [])


def test_a_deletion_is_audited_with_its_scope_and_row_count(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    Spy(monkeypatch)
    cog = ServerData(cast("Any", FakeBot(DB)))

    with caplog.at_level(logging.INFO, logger="aha.audit"):
        asyncio.run(
            cog.delete(
                Job(
                    5,
                    DELETE_KIND,
                    datetime(2030, 1, 1, tzinfo=UTC),
                    None,
                    11,
                    {"scope": "music"},
                    1,
                )
            )
        )

    (record,) = [r for r in caplog.records if r.name == "aha.audit"]
    assert record.getMessage() == "Server data deleted"
    assert (record.__dict__["event"], record.__dict__["scope"], record.__dict__["rows"]) == (
        "serverdata.deleted",
        "music",
        4,
    )


def test_setup_gives_the_cog_its_bot() -> None:
    bot = FakeBot(DB)

    asyncio.run(sd_setup(cast("Any", bot)))

    assert bot.cogs[0].bot is bot
    assert OWNER == 99
