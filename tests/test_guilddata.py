"""Which stores a ``/serverdata`` scope touches, and that no guild table is left out (#228)."""

from __future__ import annotations

import asyncio
from typing import Any, cast

import pytest

from aha.cogs.remind import KIND as REMINDER
from aha.guilddata import REMINDER_KIND, SCOPE_TABLES, SCOPES, GuildStores, count, export, purge
from aha.privacy import GUILD_TABLES


class Calls:
    def __init__(self) -> None:
        self.log: list[tuple[str, ...]] = []


class FakeStore:
    """One store: ``name`` is recorded with every call, ``rows`` is what it counts."""

    def __init__(self, calls: Calls, name: str, rows: int | dict[str, int] = 2) -> None:
        self.calls = calls
        self.name = name
        self.rows = rows

    async def count_guild(self, guild_id: int, kind: str | None = None) -> Any:
        self.calls.log.append((self.name, "count", str(guild_id), str(kind)))
        return self.rows

    async def export_guild(self, guild_id: int) -> dict[str, list[dict[str, Any]]]:
        self.calls.log.append((self.name, "export", str(guild_id)))
        return {self.name: [{"guild_id": guild_id}]}

    async def purge_guild(self, guild_id: int) -> int:
        self.calls.log.append((self.name, "purge", str(guild_id)))
        return 3

    async def purge_guild_kind(self, guild_id: int, kind: str) -> int:
        self.calls.log.append((self.name, "purge_kind", str(guild_id), kind))
        return 4

    async def delete(self, guild_id: int) -> bool:
        self.calls.log.append((self.name, "delete", str(guild_id)))
        return True


def stores(calls: Calls, *, events: dict[str, int] | None = None) -> GuildStores:
    return GuildStores(
        settings=FakeStore(calls, "guild_settings", 1),
        shows=FakeStore(calls, "show_subscriptions", 5),
        queue=FakeStore(calls, "voice_queue", 0),
        events=cast("Any", FakeStore(calls, "events", events or {"events": 2, "event_rsvps": 9})),
        jobs=FakeStore(calls, "scheduled_jobs", 7),
        cases=cast("Any", FakeStore(calls, "mod_cases", {"mod_cases": 4, "mod_case_counters": 1})),
    )


def test_every_guild_table_is_covered_by_the_scope_that_deletes_everything() -> None:
    covered = set(SCOPE_TABLES["all"])

    assert covered >= GUILD_TABLES, f"no /serverdata scope for {sorted(GUILD_TABLES - covered)}"


def test_every_other_scope_is_part_of_all_and_every_scope_is_listed() -> None:
    assert SCOPES[0] == "all" and set(SCOPES) == set(SCOPE_TABLES)
    for scope, tables in SCOPE_TABLES.items():
        assert set(tables) <= set(SCOPE_TABLES["all"]), scope


def test_the_reminder_kind_is_the_one_the_remind_cog_uses() -> None:
    assert REMINDER_KIND == REMINDER == "reminder"


@pytest.mark.parametrize(
    ("scope", "expected"),
    [
        ("settings", {"guild_settings": 1}),
        ("events", {"events": 2, "event_rsvps": 9}),
        ("music", {}),  # nothing queued: nothing to list
        ("shows", {"show_subscriptions": 5}),
        ("reminders", {"scheduled_jobs": 7}),
        ("moderation", {"mod_cases": 4, "mod_case_counters": 1}),
        (
            "all",
            {
                "guild_settings": 1,
                "events": 2,
                "event_rsvps": 9,
                "show_subscriptions": 5,
                "scheduled_jobs": 7,
                "mod_cases": 4,
                "mod_case_counters": 1,
            },
        ),
    ],
)
def test_counts_cover_the_scope_and_leave_out_empty_tables(
    scope: str, expected: dict[str, int]
) -> None:
    assert asyncio.run(count(stores(Calls()), 9, scope)) == expected


def test_reminders_count_only_reminder_jobs_and_all_counts_every_job() -> None:
    calls = Calls()

    asyncio.run(count(stores(calls), 9, "reminders"))
    asyncio.run(count(stores(calls), 9, "all"))

    jobs = [entry for entry in calls.log if entry[0] == "scheduled_jobs"]
    assert jobs == [
        ("scheduled_jobs", "count", "9", "reminder"),
        ("scheduled_jobs", "count", "9", "None"),
    ]


@pytest.mark.parametrize(
    ("scope", "expected"),
    [
        ("settings", [("guild_settings", "delete", "9")]),
        ("events", [("events", "purge", "9")]),
        ("music", [("voice_queue", "purge", "9")]),
        ("shows", [("show_subscriptions", "purge", "9")]),
        ("reminders", [("scheduled_jobs", "purge_kind", "9", "reminder")]),
        ("moderation", [("mod_cases", "purge", "9")]),
        (
            "all",
            [
                ("show_subscriptions", "purge", "9"),
                ("voice_queue", "purge", "9"),
                ("events", "purge", "9"),
                ("mod_cases", "purge", "9"),
                ("guild_settings", "delete", "9"),
                ("scheduled_jobs", "purge", "9"),  # the jobs go last
            ],
        ),
    ],
)
def test_a_scope_deletes_exactly_its_stores_in_order(
    scope: str, expected: list[tuple[str, ...]]
) -> None:
    calls = Calls()

    asyncio.run(purge(stores(calls), 9, scope))

    assert calls.log == expected


def test_the_deleted_total_adds_every_store_and_counts_a_settings_row_as_one() -> None:
    assert asyncio.run(purge(stores(Calls()), 9, "all")) == 3 + 3 + 3 + 3 + 1 + 3
    assert asyncio.run(purge(stores(Calls()), 9, "reminders")) == 4
    assert asyncio.run(purge(stores(Calls()), 9, "settings")) == 1


def test_a_missing_settings_row_counts_as_nothing_deleted() -> None:
    class Empty(FakeStore):
        async def delete(self, guild_id: int) -> bool:
            return False

    tuple_ = stores(Calls())
    tuple_ = GuildStores(
        settings=Empty(Calls(), "guild_settings"),
        shows=tuple_.shows,
        queue=tuple_.queue,
        events=tuple_.events,
        jobs=tuple_.jobs,
        cases=tuple_.cases,
    )

    assert asyncio.run(purge(tuple_, 9, "settings")) == 0


def test_the_export_merges_every_stores_tables() -> None:
    calls = Calls()

    result = asyncio.run(export(stores(calls), 9))

    assert sorted(result.tables) == [
        "events",
        "guild_settings",
        "mod_cases",
        "scheduled_jobs",
        "show_subscriptions",
        "voice_queue",
    ]
    assert sorted(entry[0] for entry in calls.log if entry[1] == "export") == sorted(result.tables)
