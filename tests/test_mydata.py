"""The ``/mydata`` command (#225)."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, cast

import discord
import pytest

from aha.cogs import mydata as mydata_module
from aha.cogs.mydata import DM_FILE_LIMIT, FILES_PER_MESSAGE, INTERVAL, MyData
from aha.cogs.mydata import setup as mydata_setup
from aha.dataexport import Export
from tests.helpers import Named, StubContext, as_context, http_error

NOW = 1_900_000_000.0


class FakeBot:
    def __init__(self, db: Any = None) -> None:
        self.db = db
        self.cogs: list[Any] = []

    async def add_cog(self, cog: Any) -> None:
        self.cogs.append(cog)


class FakeLimits:
    def __init__(self, wait: int | None = None) -> None:
        self.wait = wait
        self.claims: list[tuple[int, int]] = []
        self.released: list[int] = []

    async def claim(self, user_id: int, interval: int) -> int | None:
        self.claims.append((user_id, interval))
        return self.wait

    async def release(self, user_id: int) -> None:
        self.released.append(user_id)


class Setup:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.limits = FakeLimits()
        self.export = Export({"t": [{"guild_id": 1}, {"guild_id": 2}, {}]})
        self.collected: list[tuple[Any, int]] = []
        self.rendered: list[tuple[Export, dict[str, int], Any, int]] = []
        self.documents = [b'{"a": 1}']
        self.fail: Exception | None = None
        monkeypatch.setattr(mydata_module, "ExportStore", lambda db: self.limits)
        monkeypatch.setattr(mydata_module, "clock", lambda: NOW)
        monkeypatch.setattr(mydata_module, "EXPORTERS", (lambda db: Named(db=db),))

        async def collect(exporters: Any, user_id: int) -> Export:
            self.collected.append((exporters, user_id))
            if self.fail:
                raise self.fail
            return self.export

        def render(export: Export, generated_at: Any, limit: int, **subject: int) -> list[bytes]:
            self.rendered.append((export, subject, generated_at, limit))
            return self.documents

        monkeypatch.setattr(mydata_module, "collect", collect)
        monkeypatch.setattr(mydata_module, "render", render)


def run(cog: MyData, ctx: StubContext) -> None:
    asyncio.run(cast("Any", cog.mydata.callback)(cog, as_context(ctx)))


def _ctx(*, guild: Any = None) -> StubContext:
    ctx = StubContext()
    ctx.guild = guild
    return ctx


def test_the_export_is_sent_privately_as_a_json_file_with_a_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = Setup(monkeypatch)
    db = Named()
    cog = MyData(cast("Any", FakeBot(db)))
    ctx = _ctx()

    run(cog, ctx)

    assert ctx.deferred == [True]
    assert state.limits.claims == [(33, INTERVAL)]
    ((exporters, user_id),) = state.collected
    assert user_id == 33 and [e.db for e in exporters] == [db]
    ((_, rendered_subject, _, limit),) = state.rendered
    assert (rendered_subject, limit) == ({"user_id": 33}, DM_FILE_LIMIT)
    ((_, kwargs),) = ctx.replies
    assert kwargs["ephemeral"] is True
    assert kwargs["embed"].description.startswith("Here is your data: 3 row(s) across 2 server(s).")
    (file,) = kwargs["files"]
    assert file.filename == "aha-mydata.json"
    assert json.loads(file.fp.read()) == {"a": 1}
    assert state.limits.released == []


def test_in_a_server_the_servers_attachment_limit_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    state = Setup(monkeypatch)
    cog = MyData(cast("Any", FakeBot(Named())))

    run(cog, _ctx(guild=Named(filesize_limit=52_428_800)))

    assert state.rendered[0][3] == 52_428_800


def test_a_second_request_within_the_hour_is_refused_with_the_time_to_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = Setup(monkeypatch)
    state.limits.wait = 600
    cog = MyData(cast("Any", FakeBot(Named())))
    ctx = _ctx()

    run(cog, ctx)

    ((_, kwargs),) = ctx.replies
    assert kwargs["ephemeral"] is True
    assert kwargs["embed"].description == (
        f"You already exported your data recently. You can do it again <t:{int(NOW) + 600}:R>."
    )
    assert state.collected == [] and "files" not in kwargs  # nothing was built or sent


def test_a_failure_gives_the_slot_back_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    state = Setup(monkeypatch)
    state.fail = RuntimeError("database down")
    cog = MyData(cast("Any", FakeBot(Named())))
    ctx = _ctx()

    with caplog.at_level(logging.ERROR, logger="aha.cogs.mydata"):
        run(cog, ctx)

    assert state.limits.released == [33]
    ((_, kwargs),) = ctx.replies
    assert "nothing was sent" in kwargs["embed"].description and "files" not in kwargs
    assert [r.getMessage() for r in caplog.records] == ["Could not build a data export"]


def test_more_files_than_one_message_holds_go_in_several_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = Setup(monkeypatch)
    state.documents = [b"{}"] * (FILES_PER_MESSAGE + 3)
    cog = MyData(cast("Any", FakeBot(Named())))
    ctx = _ctx()

    run(cog, ctx)

    first, second = (kwargs for _, kwargs in ctx.replies)
    assert [len(first["files"]), len(second["files"])] == [FILES_PER_MESSAGE, 3]
    assert first["embed"] is not None and second["embed"] is None
    assert first["files"][0].filename == f"aha-mydata-1-of-{FILES_PER_MESSAGE + 3}.json"
    assert second["files"][-1].filename == f"aha-mydata-{FILES_PER_MESSAGE + 3}-of-13.json"
    assert all(isinstance(f, discord.File) for f in first["files"] + second["files"])
    assert all(kwargs["ephemeral"] is True for kwargs in (first, second))


def test_without_a_database_there_is_nothing_to_export() -> None:
    cog = MyData(cast("Any", FakeBot(None)))
    ctx = _ctx()

    run(cog, ctx)

    ((_, kwargs),) = ctx.replies
    assert kwargs["ephemeral"] is True
    assert "nothing to export" in kwargs["embed"].description
    assert ctx.deferred == []


def test_the_command_metadata() -> None:
    assert MyData.mydata.qualified_name == "mydata"
    assert MyData.mydata.extras["category"] == "Info"
    cooldown = MyData.mydata.cooldown
    assert cooldown is not None
    assert (cooldown.rate, cooldown.per) == (1, 30)
    assert (INTERVAL, DM_FILE_LIMIT, FILES_PER_MESSAGE) == (3600, 10 * 1024 * 1024, 10)


def test_the_command_works_in_direct_messages() -> None:
    assert not getattr(MyData.mydata.callback, "__commands_guild_only__", False)


def test_setup_adds_the_cog() -> None:
    bot = FakeBot()

    asyncio.run(mydata_setup(cast("Any", bot)))

    assert [type(cog) for cog in bot.cogs] == [MyData]


def test_the_default_clock_and_time_are_real(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.undo()

    assert abs(mydata_module.clock() - __import__("time").time()) < 5
    assert mydata_module.utcnow().tzinfo is not None


def test_mydata_speaks_german_to_a_german_client(monkeypatch: pytest.MonkeyPatch) -> None:
    state = Setup(monkeypatch)
    state.limits.wait = 60
    cog = MyData(cast("Any", FakeBot(Named())))
    ctx = _ctx()
    ctx.interaction = Named(locale=discord.Locale.german)

    run(cog, ctx)

    ((_, kwargs),) = ctx.replies
    assert kwargs["embed"].description.startswith("Du hast deine Daten gerade erst exportiert.")


class _RefusesFiles(StubContext):
    """Discord rejects any message that carries files."""

    async def reply(self, content: str | None = None, **kwargs: Any) -> None:
        if "files" in kwargs:
            raise http_error()
        await super().reply(content, **kwargs)


def test_a_failed_upload_gives_the_slot_back_and_says_so(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    state = Setup(monkeypatch)
    cog = MyData(cast("Any", FakeBot(Named())))
    ctx = _RefusesFiles()
    ctx.guild = None  # a direct message

    with caplog.at_level(logging.ERROR, logger="aha.cogs.mydata"):
        run(cog, ctx)

    assert state.limits.released == [33]
    ((_, kwargs),) = ctx.replies
    assert "refused the upload" in kwargs["embed"].description
    assert [r.getMessage() for r in caplog.records] == ["Could not send a data export"]
