"""Details that mutation testing showed to be unasserted in older code: exact wiring, boundaries,
separators and counts. Each test names the behaviour it protects."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any, cast

import pytest

from aha import dataexport, guilddata
from aha.cogs import mydata as mydata_module
from aha.cogs import retention as retention_cog
from aha.cogs.forget import fingerprint
from aha.dataexport import Export, render
from aha.guilddata import GuildStores
from aha.jobstore import Job
from aha.retention import BATCH, KIND, RetentionSweep
from tests.helpers import Named
from tests.test_retention import FakeQueue, FakeStore

NOW = datetime(2030, 1, 1, tzinfo=UTC)

# ------------------------------------------------------------------------- retention


def test_a_sweep_adds_up_every_batch_it_deleted(caplog: pytest.LogCaptureFixture) -> None:
    store = FakeStore(BATCH + 5)
    deleted: list[tuple[str, int]] = []
    sweep = RetentionSweep(
        FakeQueue(),
        cast("Any", {"t": store}),
        lambda table, count: deleted.append((table, count)),
        clock=lambda: NOW,
    )

    with caplog.at_level(logging.INFO, logger="aha.retention"):
        asyncio.run(sweep.run(Job(7, KIND, NOW, None, None, {}, 1)))

    assert deleted == [("t", BATCH), ("t", 5)]
    assert caplog.messages == [f"Retention sweep deleted {BATCH + 5} rows from t"]


def test_the_tables_that_failed_are_named_together_in_the_error() -> None:
    sweep = RetentionSweep(
        FakeQueue(),
        cast("Any", {"a": FakeStore(fail=True), "b": FakeStore(), "c": FakeStore(fail=True)}),
        clock=lambda: NOW,
    )

    with pytest.raises(RuntimeError) as error:
        asyncio.run(sweep.run(Job(7, KIND, NOW, None, None, {}, 1)))

    assert str(error.value) == "retention sweep failed for a, c"


class _Bot:
    def __init__(self) -> None:
        self.db = Named()
        self.scheduler = Named(register=lambda kind, handler: None)
        self.metrics = Named(
            retention_deleted=Named(labels=lambda table: Named(inc=lambda n: None))
        )
        self.cogs: list[Any] = []

    async def add_cog(self, cog: Any) -> None:
        self.cogs.append(cog)


def test_every_sweeper_is_built_on_the_given_database() -> None:
    database = Named()

    stores = retention_cog.sweepers(cast("Any", database))

    for table in ("summarize_usage", "data_exports", "mod_cases"):
        assert cast("Any", stores[table])._db is database, table
    pending = cast("Any", stores["mod_pending"])
    assert pending._store._db is database


def test_the_pending_sweeper_passes_its_limit_to_the_case_store() -> None:
    seen: list[int] = []

    class Store:
        async def sweep_pending(self, limit: int) -> int:
            seen.append(limit)
            return 3

    sweeper = retention_cog.PendingSweeper(cast("Any", Store()))

    assert asyncio.run(sweeper.sweep(250)) == 3 and seen == [250]


def test_setup_builds_the_sweep_on_the_bots_database_and_keeps_the_bot() -> None:
    bot = _Bot()

    asyncio.run(retention_cog.setup(cast("Any", bot)))

    (cog,) = bot.cogs
    assert cog.bot is bot
    assert cast("Any", cog.sweep._queue)._db is bot.db
    assert cast("Any", cog.sweep.sweepers["mod_cases"])._db is bot.db


def test_mydata_setup_gives_the_cog_its_bot() -> None:
    class Bot:
        def __init__(self) -> None:
            self.cogs: list[Any] = []

        async def add_cog(self, cog: Any) -> None:
            self.cogs.append(cog)

    bot = Bot()

    asyncio.run(mydata_module.setup(cast("Any", bot)))

    assert bot.cogs[0].bot is bot


# ------------------------------------------------------------------------- guild data


class _Store:
    """A store that records exactly what it was asked, and for which server."""

    def __init__(self, name: str, log: list[tuple[Any, ...]], rows: int = 0) -> None:
        self.name = name
        self.log = log
        self.rows = rows

    async def count_guild(self, guild_id: int, kind: str | None = None) -> Any:
        self.log.append((self.name, "count", guild_id))
        if self.name in ("events", "cases"):
            return {self.name: self.rows}
        return self.rows

    async def export_guild(self, guild_id: int) -> dict[str, list[dict[str, Any]]]:
        self.log.append((self.name, "export", guild_id))
        return {self.name: [{"guild_id": guild_id}]}

    async def purge_guild(self, guild_id: int) -> int:
        self.log.append((self.name, "purge", guild_id))
        return {"shows": 1, "queue": 2, "events": 4, "cases": 8, "jobs": 16}[self.name]

    async def purge_guild_kind(self, guild_id: int, kind: str) -> int:
        self.log.append((self.name, "purge_kind", guild_id))
        return 16

    async def delete(self, guild_id: int) -> bool:
        self.log.append((self.name, "delete", guild_id))
        return True


def _stores(log: list[tuple[Any, ...]], **rows: int) -> GuildStores:
    return GuildStores(
        settings=cast("Any", _Store("settings", log, rows.get("settings", 0))),
        shows=cast("Any", _Store("shows", log, rows.get("shows", 0))),
        queue=cast("Any", _Store("queue", log, rows.get("queue", 0))),
        events=cast("Any", _Store("events", log, rows.get("events", 0))),
        jobs=cast("Any", _Store("jobs", log, rows.get("jobs", 0))),
        cases=cast("Any", _Store("cases", log, rows.get("cases", 0))),
    )


def test_every_store_is_asked_about_the_servers_own_id_for_a_count() -> None:
    log: list[tuple[Any, ...]] = []

    counts = asyncio.run(guilddata.count(_stores(log, queue=3, cases=2, events=1), 77, "all"))

    assert counts == {"voice_queue": 3, "cases": 2, "events": 1}
    assert {entry[2] for entry in log} == {77}
    assert {entry[0] for entry in log} == {"settings", "shows", "queue", "events", "jobs", "cases"}


def test_the_music_scope_counts_the_queue_and_only_the_queue() -> None:
    log: list[tuple[Any, ...]] = []

    counts = asyncio.run(guilddata.count(_stores(log, queue=3, shows=9), 77, "music"))

    assert counts == {"voice_queue": 3} and [entry[0] for entry in log] == ["queue"]


def test_every_store_is_exported_for_the_servers_own_id() -> None:
    log: list[tuple[Any, ...]] = []

    export = asyncio.run(guilddata.export(_stores(log), 77))

    assert sorted((entry[0], entry[2]) for entry in log) == sorted(
        (name, 77) for name in ("settings", "shows", "queue", "events", "jobs", "cases")
    )
    assert all(row == [{"guild_id": 77}] for row in export.tables.values())


def test_a_purge_adds_up_what_each_store_deleted_and_jobs_go_last() -> None:
    log: list[tuple[Any, ...]] = []

    deleted = asyncio.run(guilddata.purge(_stores(log), 77, "all"))

    assert deleted == 1 + 2 + 4 + 8 + 1 + 16  # settings counts as one row when it existed
    assert log[-1][:2] == ("jobs", "purge") and {entry[2] for entry in log} == {77}
    only = asyncio.run(guilddata.purge(_stores([]), 77, "reminders"))
    assert only == 16


# ------------------------------------------------------------------------- data export


def _items() -> Export:
    return Export({"events": [{"guild_id": 1, "title": "Café ☕ " + "x" * 200} for _ in range(6)]})


def test_the_document_is_indented_json_with_real_characters_in_utf_8() -> None:
    (document,) = render(
        Export({"events": [{"guild_id": 1, "title": "Café ☕"}]}), NOW, 10**6, user_id=7
    )

    text = document.decode("utf-8")
    assert "Café ☕" in text and "\\u" not in text
    assert text.startswith('{\n  "schema": 1,\n  "generated_at": ')
    assert '\n    "events": {' in text
    assert json.loads(text)["tables"]["events"]["1"][0]["title"] == "Café ☕"


def test_a_document_exactly_at_the_limit_is_not_split_and_one_byte_over_is() -> None:
    export = _items()
    whole = render(export, NOW, 10**9, user_id=7)
    assert len(whole) == 1
    widest = (dataexport._WIDEST_PART, dataexport._WIDEST_PART)
    flat = [
        (table, str(row.get("guild_id", dataexport.NO_SERVER)), row)
        for table, rows in export.tables.items()
        for row in rows
    ]
    exact = len(dataexport._document(flat, {"user_id": 7}, NOW, widest))

    assert len(render(export, NOW, exact, user_id=7)) == 1
    assert len(render(export, NOW, exact - 1, user_id=7)) > 1


def test_the_size_is_measured_with_the_part_numbers_that_will_be_written() -> None:
    export = _items()
    flat = [
        (table, str(row.get("guild_id", dataexport.NO_SERVER)), row)
        for table, rows in export.tables.items()
        for row in rows
    ]
    without_parts = len(dataexport._document(flat, {"user_id": 7}, NOW, None))

    parts = render(export, NOW, without_parts, user_id=7)

    assert len(parts) > 1  # the part and parts fields push it over, so it must split
    assert all(len(part) <= without_parts for part in parts)


# ------------------------------------------------------------------------- /forgetme


def test_the_ban_fingerprint_is_the_hash_of_the_sorted_guild_and_end_pairs() -> None:
    a, b = datetime(2030, 1, 2, tzinfo=UTC), datetime(2030, 1, 3, tzinfo=UTC)
    expected = hashlib.sha256(f"1:{int(a.timestamp())},2:{int(b.timestamp())}".encode()).hexdigest()

    assert fingerprint([(2, b), (1, a)]) == expected[:8]
    assert fingerprint([]) == hashlib.sha256(b"").hexdigest()[:8]


# ------------------------------------------------------------------------- /forgetme (button)


def test_the_forget_button_asks_for_this_persons_bans_on_the_bots_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aha.cogs.forget import ForgetButton, now
    from tests.test_forget import FakeBot as ForgetBot
    from tests.test_forget import FakeCases, click, interaction_with

    dbs: list[Any] = []
    store = FakeCases()
    store.bans = [(11, datetime(2030, 1, 2, tzinfo=UTC))]

    def make(db: Any) -> FakeCases:
        dbs.append(db)
        return store

    # The module the button came from: other tests reload cogs, so not the package attribute.
    monkeypatch.setattr(sys.modules[ForgetButton.__module__], "ModCaseStore", make)
    database = Named()
    interaction = interaction_with(ForgetBot(db=database))
    interaction.locale = __import__("discord").Locale.german

    # a button whose warning listed different bans: it must refuse, in German, deleting nothing
    click(ForgetButton(33, int(now()) + 10, bans="deadbeef"), interaction)

    assert store.asked == [33] and dbs == [database]
    assert store.users == []
    assert interaction.edited[0]["embed"].description.startswith("Deine befristeten Banns")


def test_the_warning_lines_are_german_for_a_known_and_an_unknown_server() -> None:
    from aha.cogs.forget import Forget
    from tests.test_forget import FakeBot as ForgetBot

    bot = ForgetBot(db=Named())
    bot.guilds = {11: Named(name="Server")}
    cog = Forget(cast("Any", bot))
    ends = datetime(2030, 1, 2, tzinfo=UTC)
    stamp = f"<t:{int(ends.timestamp())}:R>"

    assert cog._ban_line(11, ends, "de") == f"- Server: wäre {stamp} abgelaufen"
    assert cog._ban_line(12, ends, "de") == f"- ein Server: wäre {stamp} abgelaufen"
