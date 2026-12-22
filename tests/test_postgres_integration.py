"""Integration tests against a real PostgreSQL; skipped unless AHA_TEST_DATABASE_URL is set.

They prove what a fake connection cannot: that a failed migration really rolls back, that the
advisory lock serialises concurrent runs, that the statement timeout cancels slow queries, and
that ``lock_timeout`` stops a migration from queueing behind another transaction's lock.
Each test works in its own schema, so they never touch real data. This is the one module that
uses pytest-asyncio; the rest of the suite drives coroutines with ``asyncio.run``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest
import pytest_asyncio

from aha import dbmigrate, guilddata
from aha.dataexport import EXPORTERS, collect, render
from aha.db import Database
from aha.dbmigrate import (
    Migration,
    SchemaError,
    load_migrations,
    migrate,
    require_current,
    status,
)
from aha.eventstore import Event, EventChanges, EventConflictError, EventLimitError, EventStore
from aha.exportstore import ExportStore
from aha.guilddata import GuildStores
from aha.guildsettings_store import GuildSettings, GuildSettingsStore
from aha.identify import IdentifyCoordinator
from aha.jobstore import JobStore
from aha.modcasestore import EscalationRule, ModCaseStore
from aha.privacy import GUILD_TABLES
from aha.queuestore import QueueFullError, QueueStore
from aha.showstore import ShowLimitError, ShowStore
from aha.summarize_store import UsageStore

URL = os.environ.get("AHA_TEST_DATABASE_URL")

pytestmark = [
    pytest.mark.skipif(URL is None, reason="AHA_TEST_DATABASE_URL is not set"),
    pytest.mark.asyncio,
]

A = Migration(1, "one", "CREATE TABLE t1 (id int);")
B = Migration(2, "two", "CREATE TABLE t2 (id int);")
BAD = Migration(2, "bad", "CREATE TABLE t2 (id int); SELECT 1/0;")
C = Migration(3, "three", "CREATE TABLE t3 (id int);")


@pytest_asyncio.fixture
async def schema() -> AsyncIterator[str]:
    assert URL is not None
    name = f"t_{uuid.uuid4().hex[:12]}"
    admin = await asyncpg.connect(URL)
    await admin.execute(f'CREATE SCHEMA "{name}"')
    try:
        yield name
    finally:
        await admin.execute(f'DROP SCHEMA "{name}" CASCADE')
        await admin.close()


async def _connect(schema: str) -> asyncpg.Connection[Any]:
    assert URL is not None
    return await asyncpg.connect(URL, server_settings={"search_path": schema})


async def _tables(conn: asyncpg.Connection[Any], schema: str) -> set[str]:
    rows = await conn.fetch("SELECT tablename FROM pg_tables WHERE schemaname = $1", schema)
    return {row["tablename"] for row in rows}


async def test_packaged_migrations_apply_and_a_second_run_is_a_no_op(schema: str) -> None:
    conn = await _connect(schema)
    try:
        migrations = load_migrations()
        first = await migrate(conn, migrations)
        second = await migrate(conn, migrations)

        assert len(first) == len(migrations)
        assert second == []
        assert (await status(conn, migrations)).pending == ()
    finally:
        await conn.close()


async def test_migrations_create_their_tables_and_record_versions(schema: str) -> None:
    conn = await _connect(schema)
    try:
        await migrate(conn, [A, B])

        assert await _tables(conn, schema) == {"schema_migrations", "t1", "t2"}
        rows = await conn.fetch("SELECT version, name FROM schema_migrations ORDER BY version")
        assert [(r["version"], r["name"]) for r in rows] == [(1, "one"), (2, "two")]
    finally:
        await conn.close()


async def test_a_failing_migration_rolls_back_and_stops_the_run(schema: str) -> None:
    conn = await _connect(schema)
    try:
        with pytest.raises(asyncpg.DivisionByZeroError):
            await migrate(conn, [A, BAD, C])

        assert await _tables(conn, schema) == {"schema_migrations", "t1"}  # t2 rolled back, no t3
        rows = await conn.fetch("SELECT version FROM schema_migrations")
        assert [r["version"] for r in rows] == [1]
        # The advisory lock was released: this same session can take it again.
        assert await conn.fetchval("SELECT pg_try_advisory_lock($1)", dbmigrate.LOCK_ID) is True
    finally:
        await conn.close()


async def test_concurrent_runs_apply_each_migration_once(schema: str) -> None:
    slow = Migration(1, "slow", "SELECT pg_sleep(0.6); CREATE TABLE slow_t (id int);")
    first, second = await _connect(schema), await _connect(schema)
    try:
        results = await asyncio.gather(migrate(first, [slow]), migrate(second, [slow]))

        assert sorted(len(r) for r in results) == [0, 1]  # one applied it, one found it done
        assert await first.fetchval("SELECT count(*) FROM schema_migrations") == 1
    finally:
        await first.close()
        await second.close()


async def test_a_migration_does_not_queue_behind_another_transactions_lock(
    schema: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dbmigrate, "LOCK_TIMEOUT", "200ms")
    holder, runner = await _connect(schema), await _connect(schema)
    try:
        await migrate(runner, [A])
        transaction = holder.transaction()
        await transaction.start()
        await holder.execute("LOCK TABLE t1 IN ACCESS EXCLUSIVE MODE")
        alter = Migration(2, "alter", "ALTER TABLE t1 ADD COLUMN x int;")

        with pytest.raises(asyncpg.LockNotAvailableError):
            await asyncio.wait_for(migrate(runner, [A, alter]), timeout=5)

        await transaction.rollback()
    finally:
        await holder.close()
        await runner.close()


async def test_require_current_tracks_a_real_database(schema: str) -> None:
    conn = await _connect(schema)
    try:
        with pytest.raises(SchemaError, match=r"pending: 0001, 0002"):
            await require_current(conn, [A, B])
        await migrate(conn, [A, B])
        await require_current(conn, [A, B])
        await require_current(conn, [A])  # a database ahead of the code is fine
    finally:
        await conn.close()


async def test_the_pool_cancels_a_query_that_exceeds_the_statement_timeout() -> None:
    assert URL is not None
    database = await Database.connect(URL, max_size=2, statement_timeout=0.2)
    try:
        async with database.acquire() as conn:
            assert await conn.fetchval("SHOW statement_timeout") == "200ms"
            assert await conn.fetchval("SHOW application_name") == "aha"
            with pytest.raises(asyncpg.QueryCanceledError):
                await conn.fetchval("SELECT pg_sleep(2)")
        assert await database.ping() is True
    finally:
        await database.close()


# ------------------------------------------------------------------------------ job store


@pytest_asyncio.fixture
async def store(schema: str) -> AsyncIterator[JobStore]:
    """A job store on a pool whose search_path is the test schema, with every migration applied."""
    assert URL is not None
    conn = await _connect(schema)
    try:
        await migrate(conn, load_migrations())
    finally:
        await conn.close()
    pool = await asyncpg.create_pool(
        URL, min_size=1, max_size=4, server_settings={"search_path": schema}
    )
    try:
        yield JobStore(Database(pool))
    finally:
        await pool.close()


def _later(seconds: float) -> datetime:
    return datetime.now(UTC) + timedelta(seconds=seconds)


async def test_a_due_job_is_claimed_with_its_data_and_a_future_one_is_not(store: JobStore) -> None:
    due = await store.enqueue(
        "reminder", _later(-1), user_id=33, guild_id=11, payload={"text": "hi", "n": [1, 2]}
    )
    await store.enqueue("reminder", _later(3600), user_id=33)

    claimed = await store.claim(10, 60.0)

    assert [job.id for job in claimed] == [due]
    job = claimed[0]
    assert (job.kind, job.user_id, job.guild_id, job.attempts) == ("reminder", 33, 11, 1)
    assert job.payload == {"text": "hi", "n": [1, 2]}


async def test_a_claimed_job_is_leased_until_the_lease_expires(store: JobStore) -> None:
    await store.enqueue("reminder", _later(-1), user_id=1)

    first = await store.claim(10, 0.3)
    during = await store.claim(10, 0.3)
    await asyncio.sleep(0.5)
    after = await store.claim(10, 60.0)

    assert (len(first), len(during), len(after)) == (1, 0, 1)
    assert after[0].attempts == 2  # attempts are counted at claim, so a crash loop ends


async def test_concurrent_claimers_never_get_the_same_job(store: JobStore) -> None:
    for _ in range(30):
        await store.enqueue("reminder", _later(-1), user_id=1)

    batches = await asyncio.gather(*(store.claim(10, 60.0) for _ in range(4)))
    ids = [job.id for batch in batches for job in batch]

    assert len(ids) == 30
    assert len(set(ids)) == 30  # SKIP LOCKED: no job was handed to two claimers


async def test_jobs_are_claimed_oldest_first_up_to_the_limit(store: JobStore) -> None:
    newest = await store.enqueue("k", _later(-1), user_id=1)
    oldest = await store.enqueue("k", _later(-100), user_id=1)
    middle = await store.enqueue("k", _later(-50), user_id=1)

    claimed = await store.claim(2, 60.0)

    assert [job.id for job in claimed] == [oldest, middle]
    assert newest not in [job.id for job in claimed]


async def test_completing_a_job_deletes_it(store: JobStore) -> None:
    job_id = await store.enqueue("k", _later(-1), user_id=1)
    await store.claim(10, 60.0)

    await store.complete(job_id)

    assert await store.claim(10, 60.0) == []
    assert await store.lag() == 0.0


async def test_a_failed_job_is_retried_later_with_its_error_kept(store: JobStore) -> None:
    job_id = await store.enqueue("k", _later(-1), user_id=1)
    await store.claim(10, 60.0)

    await store.fail(job_id, "ValueError: boom", retry_in=0.2, dead=False)

    assert await store.claim(10, 60.0) == []  # not due yet
    await asyncio.sleep(0.4)
    (retry,) = await store.claim(10, 60.0)
    assert (retry.id, retry.attempts) == (job_id, 2)


async def test_a_dead_job_is_never_claimed_again_and_is_purged_after_retention(
    store: JobStore,
) -> None:
    job_id = await store.enqueue("k", _later(-1), user_id=1)
    await store.claim(10, 60.0)

    await store.fail(job_id, "gave up", retry_in=0.0, dead=True)

    assert await store.claim(10, 60.0) == []
    assert await store.purge_dead(3600.0) == 0  # too recent to delete
    await asyncio.sleep(0.2)
    assert await store.purge_dead(0.1) == 1  # older than 0.1 s


async def test_lag_is_how_long_the_oldest_due_unclaimed_job_has_waited(store: JobStore) -> None:
    assert await store.lag() == 0.0
    await store.enqueue("k", _later(-30), user_id=1)
    await store.enqueue("k", _later(-5), user_id=1)
    await store.enqueue("k", _later(3600), user_id=1)  # not due: ignored

    assert 29.0 < await store.lag() < 40.0

    await store.claim(10, 60.0)  # claimed jobs are being handled, so they are not lag

    assert await store.lag() == 0.0


async def test_a_users_or_a_guilds_jobs_can_be_deleted(store: JobStore) -> None:
    await store.enqueue("k", _later(60), user_id=1, guild_id=10)
    await store.enqueue("k", _later(60), user_id=1, guild_id=11)
    await store.enqueue("k", _later(60), user_id=2, guild_id=10)
    await store.enqueue("k", _later(60), user_id=3)

    assert await store.purge_user(1) == 2
    assert await store.purge_guild(10) == 1  # user 2's job in guild 10
    assert await store.purge_guild(10) == 0
    assert await store.purge_user(3) == 1


async def test_a_job_with_no_owner_is_rejected_by_the_database(store: JobStore) -> None:
    with pytest.raises(asyncpg.CheckViolationError):
        await store.enqueue("k", _later(1))


async def test_only_the_retention_sweep_may_have_no_owner(store: JobStore) -> None:
    async with store._db.acquire() as conn:
        await conn.execute(
            "INSERT INTO scheduled_jobs (kind, run_at) VALUES ('retention_sweep', now())"
        )
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute("INSERT INTO scheduled_jobs (kind, run_at) VALUES ('other', now())")


async def test_a_singleton_job_is_queued_once_even_when_pods_race(store: JobStore) -> None:
    ids = await asyncio.gather(
        *(store.enqueue_singleton("retention_sweep", _later(60)) for _ in range(8))
    )

    assert len([i for i in ids if i is not None]) == 1
    async with store._db.acquire() as conn:
        rows = await conn.fetch(
            "SELECT user_id, guild_id, payload FROM scheduled_jobs WHERE kind = 'retention_sweep'"
        )
    assert [(r["user_id"], r["guild_id"], json.loads(r["payload"])) for r in rows] == [
        (None, None, {})
    ]


async def test_a_running_singleton_queues_its_successor_exactly_once(store: JobStore) -> None:
    first = await store.enqueue_singleton("retention_sweep", _later(-1))
    assert first is not None

    # The handler asks for the next run while its own row still exists; a redelivery asks again.
    second = await store.enqueue_singleton("retention_sweep", _later(86400), excluding=first)
    again = await store.enqueue_singleton("retention_sweep", _later(86400), excluding=first)

    assert second is not None and again is None
    await store.complete(first)
    assert await store.enqueue_singleton("retention_sweep", _later(60)) is None  # successor lives


async def test_a_dead_singleton_does_not_block_a_new_one(store: JobStore) -> None:
    job = await store.enqueue_singleton("retention_sweep", _later(-1))
    assert job is not None
    await store.fail(job, "boom", retry_in=60, dead=True)

    assert await store.enqueue_singleton("retention_sweep", _later(60)) is not None


async def test_an_empty_kind_is_rejected_by_the_database(store: JobStore) -> None:
    with pytest.raises(asyncpg.CheckViolationError):
        await store.enqueue("", _later(1), user_id=1)


async def test_user_queries_count_list_and_cancel_only_the_owners_live_jobs(
    store: JobStore,
) -> None:
    soon = datetime.now(UTC) + timedelta(minutes=5)
    later = soon + timedelta(hours=1)
    second = await store.enqueue("reminder", later, user_id=1, payload={"text": "b"})
    first = await store.enqueue("reminder", soon, user_id=1, payload={"text": "a"})
    other_user = await store.enqueue("reminder", soon, user_id=2)
    await store.enqueue("other", soon, user_id=1)

    assert await store.count("reminder", 1) == 2
    assert await store.count("reminder", 3) == 0
    listed = await store.list_for_user("reminder", 1, 10)
    assert [(j.id, j.payload["text"]) for j in listed] == [(first, "a"), (second, "b")]
    assert [j.id for j in await store.list_for_user("reminder", 1, 1)] == [first]

    assert await store.cancel("reminder", 1, other_user) is False  # someone else's
    assert await store.cancel("reminder", 1, 999_999) is False
    assert await store.cancel("reminder", 1, first) is True
    assert await store.cancel("reminder", 1, first) is False
    assert await store.count("reminder", 1) == 1
    assert await store.count("reminder", 2) == 1


@pytest_asyncio.fixture
async def settings_store(store: JobStore) -> GuildSettingsStore:
    """The guild-settings store over the same migrated schema as ``store``."""
    return GuildSettingsStore(store._db)


async def test_guild_settings_default_to_no_row_and_upserts_are_atomic(
    settings_store: GuildSettingsStore,
) -> None:
    assert await settings_store.get(5) is None

    await settings_store.set_log_channel(5, 99, by=7)
    await settings_store.disable(5, "roll", by=8)
    await settings_store.disable(5, "coin", by=8)
    await settings_store.disable(5, "roll", by=9)  # idempotent

    row = await settings_store.get(5)
    assert row == GuildSettings(5, disabled_commands=frozenset({"roll", "coin"}), log_channel_id=99)

    await settings_store.enable(5, "roll", by=9)
    await settings_store.enable(5, "never-disabled", by=9)
    await settings_store.set_log_channel(5, None, by=9)
    row = await settings_store.get(5)
    assert row == GuildSettings(5, disabled_commands=frozenset({"coin"}))
    assert await settings_store.get(6) is None  # guilds are separate


async def test_enabling_in_a_guild_with_no_row_creates_nothing(
    settings_store: GuildSettingsStore,
) -> None:
    await settings_store.enable(5, "roll", by=1)

    assert await settings_store.get(5) is None


async def test_deleting_guild_settings_reports_whether_there_was_a_row(
    settings_store: GuildSettingsStore,
) -> None:
    await settings_store.set_log_channel(5, 1, by=1)

    assert await settings_store.delete(5) is True
    assert await settings_store.delete(5) is False
    assert await settings_store.get(5) is None


async def test_the_disabled_command_cap_is_enforced_by_the_database(
    settings_store: GuildSettingsStore,
) -> None:
    for number in range(100):
        await settings_store.disable(5, f"c{number}", by=1)

    with pytest.raises(asyncpg.CheckViolationError):
        await settings_store.disable(5, "one-too-many", by=1)


async def test_the_identify_lock_serialises_a_bucket_across_connections(
    store: JobStore,
) -> None:
    released: list[asyncio.Task[None]] = []

    def spawn(factory: Any, name: str) -> None:
        released.append(asyncio.create_task(factory(), name=name))

    first = IdentifyCoordinator(store._db, spawn, hold=0.3, poll=0.05, timeout=5.0)
    impatient = IdentifyCoordinator(store._db, spawn, hold=0.3, poll=0.05, timeout=0.1)

    await first.acquire(0)
    await impatient.acquire(0)  # same bucket while the first still holds it: gives up
    assert len(released) == 1

    await impatient.acquire(1)  # another bucket is free at once
    assert len(released) == 2

    await asyncio.gather(*released)  # the holds elapse and the locks are released
    await impatient.acquire(0)
    assert len(released) == 3
    await asyncio.gather(*released)


async def test_forgetme_removes_every_row_belonging_to_the_user(
    store: JobStore, settings_store: GuildSettingsStore
) -> None:
    from aha.privacy import UserPurge, purge_user

    soon = datetime.now(UTC) + timedelta(hours=1)
    await store.enqueue("reminder", soon, user_id=7, guild_id=1)
    await store.enqueue("reminder", soon, user_id=7)
    keep = await store.enqueue("reminder", soon, user_id=8)
    await settings_store.set_log_channel(1, 5, by=7)
    await settings_store.disable(2, "roll", by=7)
    await settings_store.disable(3, "roll", by=8)

    usage = UsageStore(store._db)
    await usage.consume(7, 10)
    await usage.consume(8, 10)

    shows = ShowStore(store._db)
    queue = QueueStore(store._db)
    await queue.add(1, video_id="dQw4w9WgXcQ", title="t", length_ms=1, requester_id=7, limit=5)
    await queue.add(1, video_id="dQw4w9WgXcQ", title="t", length_ms=1, requester_id=8, limit=5)
    events = EventStore(store._db)
    hosted = await _event(events, host_id=7)  # their event goes
    theirs = await _event(events, host_id=8)
    await events.set_rsvp(theirs, 7, "going")  # their answer goes, the event stays
    exports = ExportStore(store._db)
    assert await exports.claim(7, 3600) is None and await exports.claim(8, 3600) is None
    moderation = ModCaseStore(store._db)
    result = await purge_user(
        store, settings_store, usage, shows, queue, events, exports, moderation, 7
    )

    assert result == UserPurge(
        jobs=2, settings=2, usage=1, shows=0, tracks=1, events=2, exports=1, cases=0
    )
    assert await exports.claim(8, 3600) is not None  # the other user's slot is still taken
    assert await events.get(hosted) is None and await events.get(theirs) is not None
    assert await usage.consume(8, 1) is None  # the other user's counter survived
    assert await store.count("reminder", 7) == 0
    assert [job.id for job in await store.list_for_user("reminder", 8, 10)] == [keep]
    async with store._db.acquire() as conn:
        rows = await conn.fetch("SELECT guild_id, updated_by FROM guild_settings ORDER BY guild_id")
    assert [(r["guild_id"], r["updated_by"]) for r in rows] == [(1, 0), (2, 0), (3, 8)]
    # the settings themselves survive; only the person is forgotten
    assert (await settings_store.get(1)) == GuildSettings(1, log_channel_id=5)


async def test_the_daily_quota_is_atomic_and_refundable(store: JobStore) -> None:
    usage = UsageStore(store._db)

    assert [await usage.consume(7, 2) for _ in range(3)] == [1, 2, None]  # the third is refused
    assert await usage.consume(8, 2) == 1  # another user has their own count

    await usage.refund(7)
    assert await usage.consume(7, 2) == 2  # the refunded one can be used again
    await usage.refund(99)  # refunding a user with no row changes nothing


async def test_concurrent_requests_cannot_overspend_the_quota(store: JobStore) -> None:
    usage = UsageStore(store._db)

    results = await asyncio.gather(*(usage.consume(7, 3) for _ in range(10)))

    assert sorted(r for r in results if r is not None) == [1, 2, 3]
    assert results.count(None) == 7


async def test_old_counters_are_dropped_and_a_users_counters_can_be_purged(
    store: JobStore,
) -> None:
    usage = UsageStore(store._db)
    async with store._db.acquire() as conn:
        await conn.execute(
            "INSERT INTO summarize_usage (user_id, day, used) VALUES "
            "(7, (now() AT TIME ZONE 'utc')::date - 30, 5), "
            "(8, (now() AT TIME ZONE 'utc')::date - 30, 5)"
        )

    await usage.consume(7, 10)  # drops this user's old rows on the way

    async with store._db.acquire() as conn:
        rows = await conn.fetch("SELECT user_id, used FROM summarize_usage ORDER BY user_id")
    assert [(r["user_id"], r["used"]) for r in rows] == [(7, 1), (8, 5)]
    assert await usage.purge_user(7) == 1
    assert await usage.purge_user(7) == 0


async def test_the_sweep_deletes_expired_counters_in_batches_for_every_user(
    store: JobStore,
) -> None:
    usage = UsageStore(store._db)
    async with store._db.acquire() as conn:
        await conn.execute(
            "INSERT INTO summarize_usage (user_id, day, used) "
            "SELECT g, (now() AT TIME ZONE 'utc')::date - 8 - g % 3, 1 "
            "FROM generate_series(1, 25) AS g"
        )
        await conn.execute(
            "INSERT INTO summarize_usage (user_id, day, used) VALUES "
            "(100, (now() AT TIME ZONE 'utc')::date, 1), "
            "(101, (now() AT TIME ZONE 'utc')::date - 7, 1)"  # the last day that is kept
        )

    assert await usage.sweep(10) == 10
    assert await usage.sweep(10) == 10
    assert await usage.sweep(10) == 5
    assert await usage.sweep(10) == 0

    async with store._db.acquire() as conn:
        rows = await conn.fetch("SELECT user_id FROM summarize_usage ORDER BY user_id")
    assert [r["user_id"] for r in rows] == [100, 101]


async def test_the_summaries_switch_defaults_off_and_is_stored_per_guild(
    settings_store: GuildSettingsStore,
) -> None:
    assert await settings_store.get(5) is None
    await settings_store.set_summaries(5, True, by=1)
    assert (await settings_store.get(5)) == GuildSettings(5, summaries_enabled=True)
    await settings_store.set_summaries(5, False, by=1)
    assert (await settings_store.get(5)) == GuildSettings(5)
    assert await settings_store.get(6) is None


# ----------------------------------------------------------------------------- show reminders


def _shows(store: JobStore) -> ShowStore:
    return ShowStore(store._db)


async def _follow(
    shows: ShowStore,
    *,
    user_id: int = 7,
    show_id: int = 100,
    guild_id: int | None = None,
    channel_id: int | None = None,
    name: str = "Severance",
    run_at: datetime | None = None,
    limit: int = 25,
) -> int | None:
    return await shows.add(
        user_id=user_id,
        guild_id=guild_id,
        channel_id=channel_id,
        show_id=show_id,
        show_name=name,
        lead_seconds=3600,
        locale="de",
        run_at=run_at or datetime.now(UTC) + timedelta(days=1),
        payload={"ep": {"id": 1}},
        limit=limit,
    )


async def test_following_a_show_creates_the_subscription_and_its_job_together(
    store: JobStore,
) -> None:
    shows = _shows(store)
    when = datetime.now(UTC) + timedelta(days=1)

    sub_id = await _follow(shows, run_at=when)

    assert sub_id is not None
    sub = await shows.get(sub_id)
    assert sub is not None
    assert (sub.user_id, sub.show_id, sub.show_name, sub.lead_seconds, sub.locale) == (
        7,
        100,
        "Severance",
        3600,
        "de",
    )
    assert (sub.guild_id, sub.channel_id) == (None, None)
    (item,) = await shows.list_for_user(7, 10)
    assert item.subscription == sub
    assert item.run_at == when
    assert item.payload == {"ep": {"id": 1}, "sub": sub_id}
    (job,) = await store.list_for_user("show", 7, 10)
    assert job.id == sub.job_id


async def test_following_the_same_show_twice_changes_nothing(store: JobStore) -> None:
    shows = _shows(store)
    await _follow(shows)

    assert await _follow(shows) is None

    assert await shows.count(7) == 1
    assert await store.count("show", 7) == 1  # no orphaned second job


async def test_a_different_user_may_follow_the_same_show(store: JobStore) -> None:
    shows = _shows(store)

    assert await _follow(shows, user_id=7) is not None
    assert await _follow(shows, user_id=8) is not None
    assert (await shows.count(7), await shows.count(8)) == (1, 1)


async def test_the_list_is_sorted_by_name_ignoring_case_and_limited(store: JobStore) -> None:
    shows = _shows(store)
    await _follow(shows, show_id=1, name="zeta")
    await _follow(shows, show_id=2, name="Alpha")
    await _follow(shows, show_id=3, name="beta")

    names = [item.subscription.show_name for item in await shows.list_for_user(7, 10)]
    assert names == ["Alpha", "beta", "zeta"]
    assert len(await shows.list_for_user(7, 2)) == 2
    assert await shows.list_for_user(99, 10) == []


async def test_a_subscription_without_a_live_job_lists_with_nothing_scheduled(
    store: JobStore,
) -> None:
    shows = _shows(store)
    sub_id = await _follow(shows)
    sub = await shows.get(sub_id or 0)
    assert sub is not None and sub.job_id is not None
    await store.complete(sub.job_id)  # the job is gone (for instance purged after dying)

    (item,) = await shows.list_for_user(7, 10)

    assert (item.run_at, item.payload) == (None, {})


async def test_a_cancelled_or_unknown_subscription_is_none(store: JobStore) -> None:
    assert await _shows(store).get(123456) is None


async def test_unfollowing_deletes_the_subscription_and_its_job(store: JobStore) -> None:
    shows = _shows(store)
    sub_id = await _follow(shows)

    assert await shows.remove(7, sub_id or 0) is True

    assert await shows.get(sub_id or 0) is None
    assert await store.count("show", 7) == 0
    assert await shows.remove(7, sub_id or 0) is False


async def test_unfollowing_works_when_the_job_is_already_gone(store: JobStore) -> None:
    shows = _shows(store)
    sub_id = await _follow(shows)
    sub = await shows.get(sub_id or 0)
    assert sub is not None and sub.job_id is not None
    async with store._db.acquire() as conn:
        await conn.execute("UPDATE show_subscriptions SET job_id = NULL WHERE id = $1", sub_id)

    assert await shows.remove(7, sub_id or 0) is True
    assert await shows.get(sub_id or 0) is None


async def test_nobody_can_unfollow_for_someone_else(store: JobStore) -> None:
    shows = _shows(store)
    sub_id = await _follow(shows, user_id=7)

    assert await shows.remove(8, sub_id or 0) is False

    assert await shows.count(7) == 1
    assert await store.count("show", 7) == 1


async def test_advancing_swaps_the_job_exactly_once(store: JobStore) -> None:
    shows = _shows(store)
    sub_id = await _follow(shows, guild_id=1, channel_id=2)
    first = await shows.get(sub_id or 0)
    assert first is not None and first.job_id is not None
    later = datetime.now(UTC) + timedelta(days=8)

    assert await shows.advance(sub_id or 0, first.job_id, later, {"ep": {"id": 2}}) is True
    # A redelivery of the old job must not start a second chain.
    assert await shows.advance(sub_id or 0, first.job_id, later, {"ep": {"id": 3}}) is False

    moved = await shows.get(sub_id or 0)
    assert moved is not None and moved.job_id not in (None, first.job_id)
    (item,) = await shows.list_for_user(7, 10)
    assert item.run_at == later
    assert item.payload == {"ep": {"id": 2}, "sub": sub_id}
    new_job = [job for job in await store.list_for_user("show", 7, 10) if job.id == moved.job_id]
    assert [(job.user_id, job.guild_id) for job in new_job] == [
        (7, 1)
    ]  # still erasable by user and guild


async def test_advancing_a_cancelled_subscription_does_nothing(store: JobStore) -> None:
    shows = _shows(store)
    sub_id = await _follow(shows)
    sub = await shows.get(sub_id or 0)
    assert sub is not None and sub.job_id is not None
    await shows.remove(7, sub_id or 0)

    assert await shows.advance(sub_id or 0, sub.job_id, datetime.now(UTC), {}) is False

    assert await store.count("show", 7) == 0


async def test_dropping_needs_the_live_job_id(store: JobStore) -> None:
    shows = _shows(store)
    sub_id = await _follow(shows)
    sub = await shows.get(sub_id or 0)
    assert sub is not None and sub.job_id is not None

    assert await shows.drop(sub_id or 0, sub.job_id + 999) is False
    assert await shows.count(7) == 1
    assert await shows.drop(sub_id or 0, sub.job_id) is True
    assert await shows.count(7) == 0


async def test_a_channel_delivery_needs_its_server(store: JobStore) -> None:
    with pytest.raises(asyncpg.CheckViolationError):
        await _follow(_shows(store), channel_id=5)  # a channel with no guild


async def test_a_lead_beyond_a_week_is_rejected_by_the_database(store: JobStore) -> None:
    with pytest.raises(asyncpg.CheckViolationError):
        await _shows(store).add(
            user_id=7,
            guild_id=None,
            channel_id=None,
            show_id=1,
            show_name="x",
            lead_seconds=604801,
            locale="en-US",
            run_at=datetime.now(UTC),
            payload={},
            limit=25,
        )


async def test_forgetting_a_user_removes_their_subscriptions_and_jobs_only(
    store: JobStore,
) -> None:
    shows = _shows(store)
    await _follow(shows, user_id=7, show_id=1)
    await _follow(shows, user_id=7, show_id=2)
    await _follow(shows, user_id=8, show_id=1)

    assert await shows.purge_user(7) == 2

    assert (await shows.count(7), await shows.count(8)) == (0, 1)
    assert (await store.count("show", 7), await store.count("show", 8)) == (0, 1)


async def test_a_departed_server_takes_its_channel_subscriptions_with_it(
    store: JobStore,
) -> None:
    shows = _shows(store)
    await _follow(shows, user_id=7, show_id=1, guild_id=1, channel_id=2)
    await _follow(shows, user_id=7, show_id=2, guild_id=3, channel_id=4)
    await _follow(shows, user_id=7, show_id=3)  # a DM subscription belongs to no server

    assert await shows.purge_guild(1) == 1

    assert await shows.count(7) == 2
    assert await store.count("show", 7) == 2


async def test_the_follow_limit_holds_even_when_requests_race(store: JobStore) -> None:
    shows = _shows(store)
    results = await asyncio.gather(
        *(_follow(shows, show_id=n, limit=3) for n in range(10)), return_exceptions=True
    )

    assert sum(isinstance(r, int) for r in results) == 3
    assert sum(isinstance(r, ShowLimitError) for r in results) == 7
    assert await shows.count(7) == 3
    assert await store.count("show", 7) == 3  # the rejected ones left no job behind


async def test_following_the_same_show_at_the_limit_says_already_following(store: JobStore) -> None:
    shows = _shows(store)
    await _follow(shows, show_id=1, limit=1)

    assert await _follow(shows, show_id=1, limit=1) is None
    with pytest.raises(ShowLimitError):
        await _follow(shows, show_id=2, limit=1)


async def test_the_job_purge_leaves_subscription_jobs_but_deletes_orphans(
    store: JobStore,
) -> None:
    shows = _shows(store)
    sub_id = await _follow(shows)
    sub = await shows.get(sub_id or 0)
    assert sub is not None
    await store.enqueue("reminder", datetime.now(UTC), user_id=7)
    orphan = await store.enqueue("show", datetime.now(UTC), user_id=7)  # no subscription owns it

    assert await store.purge_user(7) == 2  # the reminder and the orphan, not the owned job

    assert [job.id for job in await store.list_for_user("show", 7, 10)] == [sub.job_id]
    assert orphan != sub.job_id


async def test_a_purge_does_not_leave_the_replacement_job_of_a_racing_delivery(
    store: JobStore,
) -> None:
    shows = _shows(store)
    sub_id = await _follow(shows)
    sub = await shows.get(sub_id or 0)
    assert sub is not None and sub.job_id is not None
    when = datetime.now(UTC) + timedelta(days=3)

    async with store._db.acquire() as conn, conn.transaction():
        # A delivery is half-way through advancing: it holds the subscription row.
        await conn.fetchrow("SELECT id FROM show_subscriptions WHERE id = $1 FOR UPDATE", sub_id)
        purge = asyncio.create_task(shows.purge_user(7))
        await asyncio.sleep(0.3)  # the purge is now waiting for the row
        new_job = await conn.fetchval(
            "INSERT INTO scheduled_jobs (kind, run_at, user_id, payload) "
            "VALUES ('show', $1, 7, '{}') RETURNING id",
            when,
        )
        await conn.execute(
            "UPDATE show_subscriptions SET job_id = $2 WHERE id = $1", sub_id, new_job
        )
    assert await purge == 1

    # The replacement job is gone. The old one is deleted by the scheduler when the handler
    # returns, so it is still here until then.
    assert [job.id for job in await store.list_for_user("show", 7, 10)] == [sub.job_id]
    await store.complete(sub.job_id)
    assert await store.count("show", 7) == 0
    assert await shows.count(7) == 0


# ----------------------------------------------------------------------------- voice queue


def _queue(store: JobStore) -> QueueStore:
    return QueueStore(store._db)


async def _enqueue(
    queue: QueueStore,
    guild_id: int = 1,
    *,
    video: str = "dQw4w9WgXcQ",
    title: str = "A song",
    requester: int = 7,
    limit: int = 50,
) -> Any:
    return await queue.add(
        guild_id, video_id=video, title=title, length_ms=213000, requester_id=requester, limit=limit
    )


async def test_tracks_are_queued_in_order_and_the_first_is_the_head(store: JobStore) -> None:
    queue = _queue(store)
    first = await _enqueue(queue, title="one")
    second = await _enqueue(queue, title="two", requester=8)

    entries = await queue.entries(1, 10)

    assert [e.title for e in entries] == ["one", "two"]
    assert entries[0] == first and entries[1] == second
    assert (first.guild_id, first.video_id, first.length_ms, first.requester_id) == (
        1,
        "dQw4w9WgXcQ",
        213000,
        7,
    )
    assert await queue.head(1) == first
    assert await queue.count(1) == 2
    assert await queue.head(2) is None and await queue.entries(2, 10) == []


async def test_the_entries_listing_is_limited(store: JobStore) -> None:
    queue = _queue(store)
    for n in range(5):
        await _enqueue(queue, title=str(n))

    assert [e.title for e in await queue.entries(1, 3)] == ["0", "1", "2"]


async def test_the_queue_limit_holds_even_when_requests_race(store: JobStore) -> None:
    queue = _queue(store)

    results = await asyncio.gather(
        *(_enqueue(queue, title=str(n), limit=3) for n in range(10)), return_exceptions=True
    )

    assert sum(isinstance(r, QueueFullError) for r in results) == 7
    assert await queue.count(1) == 3


async def test_each_guild_has_its_own_limit(store: JobStore) -> None:
    queue = _queue(store)
    await _enqueue(queue, 1, limit=1)

    await _enqueue(queue, 2, limit=1)  # another guild: fine
    with pytest.raises(QueueFullError):
        await _enqueue(queue, 1, limit=1)


async def test_finishing_a_track_deletes_it_and_a_repeat_is_harmless(store: JobStore) -> None:
    queue = _queue(store)
    first = await _enqueue(queue, title="one")
    second = await _enqueue(queue, title="two")

    assert await queue.finish(1, first.id) is True
    assert await queue.finish(1, first.id) is False  # a duplicate end event
    assert await queue.head(1) == second
    assert await queue.finish(2, second.id) is False  # not that guild's track
    assert await queue.count(1) == 1


async def test_removing_by_id_returns_the_track_and_closes_the_gap(store: JobStore) -> None:
    queue = _queue(store)
    one = await _enqueue(queue, title="one")
    two = await _enqueue(queue, title="two")
    three = await _enqueue(queue, title="three")

    assert await queue.remove(1, two.id) == two

    assert await queue.entries(1, 10) == [one, three]
    assert await queue.remove(1, two.id) is None  # already gone
    assert await queue.remove(2, one.id) is None  # not that guild's track
    assert await queue.count(1) == 2


async def test_clearing_removes_only_that_guilds_tracks(store: JobStore) -> None:
    queue = _queue(store)
    await _enqueue(queue, 1)
    await _enqueue(queue, 1)
    await _enqueue(queue, 2)

    assert await queue.clear(1) == 2

    assert (await queue.count(1), await queue.count(2)) == (0, 1)


async def test_forgetting_a_user_removes_the_tracks_they_queued_only(store: JobStore) -> None:
    queue = _queue(store)
    await _enqueue(queue, requester=7)
    await _enqueue(queue, requester=8)
    await _enqueue(queue, 2, requester=7)

    assert await queue.purge_user(7) == 2

    assert [e.requester_id for e in await queue.entries(1, 10)] == [8]


async def test_a_departed_servers_queue_is_deleted(store: JobStore) -> None:
    queue = _queue(store)
    await _enqueue(queue, 1)
    await _enqueue(queue, 2)

    assert await queue.purge_guild(1) == 1

    assert (await queue.count(1), await queue.count(2)) == (0, 1)


async def test_the_database_rejects_anything_that_is_not_a_video_id(store: JobStore) -> None:
    for bad in ("not a video", "dQw4w9WgXcQx", "dQw4w9WgXc", "https://evil.example/"):
        with pytest.raises(asyncpg.CheckViolationError):
            await _enqueue(_queue(store), video=bad)
    await _enqueue(_queue(store), video="a-b_C-d_E-f")  # hyphens and underscores are fine


# ----------------------------------------------------------------------------- events


def _events(store: JobStore) -> EventStore:
    return EventStore(store._db)


class _JobRow:
    def __init__(self, job_id: int, payload: str) -> None:
        self.id = job_id
        self.payload: dict[str, Any] = json.loads(payload)


async def _event_jobs(store: JobStore, guild_id: int) -> list[_JobRow]:
    """The scheduled jobs of kind ``event`` that belong to a guild."""
    async with store._db.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, payload FROM scheduled_jobs WHERE kind = 'event' AND guild_id = $1 "
            "ORDER BY id",
            guild_id,
        )
    return [_JobRow(row["id"], row["payload"]) for row in rows]


async def _event(
    events: EventStore,
    *,
    guild_id: int = 1,
    host_id: int = 7,
    title: str = "Game night",
    zone: str = "UTC",
    guild_limit: int = 25,
    host_limit: int = 10,
    ping_role_id: int | None = None,
    ping_mode: str = "attendees",
) -> int:
    return await events.create(
        guild_id=guild_id,
        channel_id=2,
        host_id=host_id,
        title=title,
        description="Bring snacks",
        starts_at=_later(86400),
        lead_seconds=3600,
        locale="de",
        zone=zone,
        ping_role_id=ping_role_id,
        ping_mode=ping_mode,
        run_at=_later(82800),
        payload={"stage": "remind"},
        guild_limit=guild_limit,
        host_limit=host_limit,
    )


async def test_creating_an_event_schedules_its_first_step(store: JobStore) -> None:
    events = _events(store)

    event_id = await _event(events)

    event = await events.get(event_id)
    assert event is not None
    assert (event.guild_id, event.host_id, event.title, event.status) == (
        1,
        7,
        "Game night",
        "open",
    )
    assert event.message_id is None and event.job_id is not None
    jobs = await _event_jobs(store, 1)
    assert [(j.id, j.payload) for j in jobs] == [
        (event.job_id, {"stage": "remind", "event_id": event_id})
    ]

    await events.set_message(event_id, 555)
    reread = await events.get(event_id)
    assert reread is not None and reread.message_id == 555


async def test_the_open_event_limits_hold_per_guild_and_per_host(store: JobStore) -> None:
    events = _events(store)
    await _event(events, host_limit=2, guild_limit=3)
    await _event(events, host_limit=2, guild_limit=3)

    with pytest.raises(EventLimitError) as host:
        await _event(events, host_limit=2, guild_limit=3)
    assert (host.value.scope, host.value.limit) == ("host", 2)

    await _event(events, host_id=8, host_limit=2, guild_limit=3)
    with pytest.raises(EventLimitError) as guild:
        await _event(events, host_id=9, host_limit=2, guild_limit=3)
    assert guild.value.scope == "guild"

    await _event(events, guild_id=2, host_limit=2, guild_limit=3)  # another server is unaffected
    assert len(await events.list_upcoming(1, 10)) == 3


async def test_concurrent_creates_cannot_all_slip_under_the_limit(store: JobStore) -> None:
    events = _events(store)

    results = await asyncio.gather(
        *[_event(events, host_id=h, host_limit=10, guild_limit=3) for h in range(8)],
        return_exceptions=True,
    )

    assert sum(isinstance(r, int) for r in results) == 3
    assert sum(isinstance(r, EventLimitError) for r in results) == 5
    assert len(await events.list_upcoming(1, 10)) == 3


async def test_answers_are_upserted_and_summarised(store: JobStore) -> None:
    events = _events(store)
    event_id = await _event(events)

    assert await events.set_rsvp(event_id, 10, "going", guests=2, note="late")
    assert await events.set_rsvp(event_id, 11, "maybe", guests=5, note="ignored")
    assert await events.set_rsvp(event_id, 12, "no")
    assert await events.set_rsvp(event_id, 10, "going", guests=1)  # changes the first answer

    summary = await events.summary(event_id)
    assert [(r.user_id, r.guests, r.note) for r in summary.going] == [(10, 1, "")]
    assert [(r.user_id, r.guests, r.note) for r in summary.maybe] == [(11, 0, "")]
    assert [r.user_id for r in summary.no] == [12]
    assert summary.headcount == 2
    await events.set_rsvp(event_id, 10, "no")
    assert (await events.summary(event_id)).going == []
    answer = await events.get_rsvp(event_id, 11)
    assert answer is not None and answer.response == "maybe"
    assert await events.get_rsvp(event_id, 99) is None
    with pytest.raises(ValueError, match="unknown"):
        await events.set_rsvp(event_id, 10, "perhaps")


async def test_the_summary_skips_an_answer_a_newer_revision_knows(
    store: JobStore, caplog: pytest.LogCaptureFixture
) -> None:
    events = _events(store)
    event_id = await _event(events)

    assert await events.set_rsvp(event_id, 10, "going", guests=2)
    async with store._db.acquire() as conn:
        # The waitlist value ships with #202's migration; until then, loosen the check so the
        # test can write what a newer revision would.
        await conn.execute("ALTER TABLE event_rsvps DROP CONSTRAINT event_rsvps_response_check")
        await conn.execute(
            "INSERT INTO event_rsvps (event_id, user_id, response, guests, note) "
            "VALUES ($1, $2, 'waitlist', 1, '')",
            event_id,
            11,
        )

    with caplog.at_level(logging.DEBUG):
        summary = await events.summary(event_id)

    assert [r.getMessage() for r in caplog.records] == [
        f"Event {event_id}: skipping answer 'waitlist' from a newer revision"
    ]
    assert [(r.user_id, r.guests) for r in summary.going] == [(10, 2)]
    assert summary.maybe == [] and summary.no == []
    async with store._db.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT response FROM event_rsvps WHERE event_id = $1 AND user_id = $2",
            event_id,
            11,
        )
    assert row is not None and row["response"] == "waitlist"  # untouched, for a newer pod


async def test_nobody_can_answer_a_closed_or_missing_event(store: JobStore) -> None:
    events = _events(store)
    event_id = await _event(events)

    cancelled = await events.cancel(event_id, _later(86400 * 7))

    assert (
        cancelled is not None and cancelled.status == "cancelled" and cancelled.job_id is not None
    )
    assert await events.set_rsvp(event_id, 10, "going") is False
    assert await events.set_rsvp(999, 10, "going") is False
    assert await events.cancel(event_id, _later(100)) is None  # already cancelled
    assert await events.list_upcoming(1, 10) == []
    # The reminder job is gone; a purge job stands in its place and deletes the event later.
    (job,) = await _event_jobs(store, 1)
    assert job.id == cancelled.job_id and job.payload == {"stage": "purge", "event_id": event_id}
    assert await events.drop(event_id, job.id)
    assert await events.get(event_id) is None


async def test_a_started_event_takes_no_more_answers(store: JobStore) -> None:
    events = _events(store)
    event_id = await _event(events)
    event = await events.get(event_id)
    assert event is not None and event.job_id is not None

    assert await events.advance(
        event_id, event.job_id, _later(86400 * 8), {"stage": "purge"}, status="started"
    )

    started = await events.get(event_id)
    assert started is not None and started.status == "started"
    assert await events.set_rsvp(event_id, 10, "going") is False


async def test_advancing_an_event_swaps_the_job_exactly_once(store: JobStore) -> None:
    events = _events(store)
    event_id = await _event(events)
    first = await events.get(event_id)
    assert first is not None and first.job_id is not None

    assert await events.advance(event_id, first.job_id, _later(100), {"stage": "start"})
    assert not await events.advance(event_id, first.job_id, _later(100), {"stage": "start"})

    second = await events.get(event_id)
    assert second is not None and second.job_id not in (None, first.job_id)
    assert second.status == "open"  # no status given: unchanged
    # The old job is deleted by the scheduler when its handler returns; here it still exists.
    ids = {job.id for job in await _event_jobs(store, 1)}
    assert ids == {first.job_id, second.job_id}


async def test_dropping_deletes_the_event_and_its_answers_only_for_the_live_job(
    store: JobStore,
) -> None:
    events = _events(store)
    event_id = await _event(events)
    event = await events.get(event_id)
    assert event is not None and event.job_id is not None
    await events.set_rsvp(event_id, 10, "going")

    assert not await events.drop(event_id, event.job_id + 1000)
    assert await events.get(event_id) is not None
    assert await events.drop(event_id, event.job_id)

    assert await events.get(event_id) is None
    assert (await events.summary(event_id)).going == []  # the answers went with it


async def test_a_user_sees_their_own_open_events(store: JobStore) -> None:
    events = _events(store)
    one = await _event(events, title="One")
    two = await _event(events, title="Two", guild_id=2)
    await events.set_rsvp(one, 10, "going", guests=3, note="hi")
    await events.set_rsvp(two, 10, "maybe")

    mine = await events.list_for_user(10, 1, 10)

    assert [(e.title, r.response, r.guests, r.note) for e, r in mine] == [("One", "going", 3, "hi")]
    assert await events.list_for_user(99, 1, 10) == []


async def test_forgetting_a_user_removes_their_answers_and_the_events_they_host(
    store: JobStore,
) -> None:
    events = _events(store)
    hosted = await _event(events, host_id=7)
    other = await _event(events, host_id=8)
    await events.set_rsvp(hosted, 7, "going")
    await events.set_rsvp(other, 7, "maybe")
    await events.set_rsvp(other, 9, "going")

    removed = await events.purge_user(7)

    assert removed == 3  # their two answers (one cascades with the event) and the hosted event
    assert await events.get(hosted) is None
    assert await events.get_rsvp(other, 7) is None
    assert [r.user_id for r in (await events.summary(other)).going] == [9]
    remaining = {job.payload["event_id"] for job in await _event_jobs(store, 1)}
    assert remaining == {other}  # the hosted event's job is gone too


async def test_a_departed_guild_loses_its_events_answers_and_jobs(store: JobStore) -> None:
    events = _events(store)
    gone = await _event(events, guild_id=1)
    kept = await _event(events, guild_id=2)
    await events.set_rsvp(gone, 10, "going")

    assert await events.purge_guild(1) == 1

    assert await events.get(gone) is None and await events.get(kept) is not None
    assert await _event_jobs(store, 1) == []
    assert len(await _event_jobs(store, 2)) == 1


async def test_an_open_event_whose_job_is_gone_can_still_be_cancelled_and_purged(
    store: JobStore,
) -> None:
    events = _events(store)
    lost = await _event(events)
    other = await _event(events, guild_id=2, host_id=8)
    async with store._db.acquire() as conn:
        await conn.execute("DELETE FROM scheduled_jobs")
        await conn.execute("UPDATE events SET job_id = NULL")

    cancelled = await events.cancel(lost, _later(100))

    assert cancelled is not None and cancelled.status == "cancelled"
    assert await events.purge_guild(2) == 1  # no job to delete, the event still goes
    assert await events.get(other) is None


async def test_creating_an_event_stores_the_zone_and_starts_at_version_zero(
    store: JobStore,
) -> None:
    events = _events(store)

    event_id = await _event(events, zone="Europe/Berlin")

    event = await events.get(event_id)
    assert event is not None
    assert (event.zone, event.version) == ("Europe/Berlin", 0)


async def test_an_event_can_store_a_role_to_ping(store: JobStore) -> None:
    events = _events(store)

    default_id = await _event(events)
    default = await events.get(default_id)
    assert default is not None
    assert (default.ping_role_id, default.ping_mode) == (None, "attendees")

    pinged_id = await _event(events, ping_role_id=4242, ping_mode="both")
    pinged = await events.get(pinged_id)
    assert pinged is not None
    assert (pinged.ping_role_id, pinged.ping_mode) == (4242, "both")


async def test_an_edit_can_change_and_clear_the_role_to_ping(store: JobStore) -> None:
    events = _events(store)
    event_id = await _event(events, ping_role_id=4242, ping_mode="role")
    first = await events.get(event_id)
    assert first is not None

    def changes(ping_role_id: int | None, ping_mode: str) -> EventChanges:
        return EventChanges(
            title="Game night",
            description="Bring snacks",
            starts_at=first.starts_at,
            lead_seconds=3600,
            zone="UTC",
            ping_role_id=ping_role_id,
            ping_mode=ping_mode,
        )

    edited = await events.edit(event_id, first.version, changes(7777, "role"), reschedule=False)
    assert edited is not None and (edited.ping_role_id, edited.ping_mode) == (7777, "role")

    cleared = await events.edit(
        event_id, edited.version, changes(None, "attendees"), reschedule=False
    )
    assert cleared is not None and (cleared.ping_role_id, cleared.ping_mode) == (None, "attendees")
    reread = await events.get(event_id)
    assert reread is not None
    assert (reread.ping_role_id, reread.ping_mode) == (None, "attendees")


async def test_editing_an_event_bumps_its_version_and_a_stale_edit_is_refused(
    store: JobStore,
) -> None:
    events = _events(store)
    event_id = await _event(events)
    original = await events.get(event_id)
    assert original is not None and original.job_id is not None
    changes = EventChanges(
        title="Movie night",
        description="Bring popcorn",
        starts_at=original.starts_at,
        lead_seconds=3600,
        zone="Europe/Berlin",
    )

    edited = await events.edit(event_id, 0, changes, reschedule=False)

    assert edited is not None
    assert (edited.title, edited.description, edited.zone) == (
        "Movie night",
        "Bring popcorn",
        "Europe/Berlin",
    )
    assert edited.version == 1 and edited.starts_at == original.starts_at
    assert edited.job_id == original.job_id  # nothing moved: the job stays
    reread = await events.get(event_id)
    assert reread is not None and (reread.title, reread.version) == ("Movie night", 1)

    with pytest.raises(EventConflictError):
        await events.edit(event_id, 0, changes, reschedule=False)  # a stale form

    again = await events.edit(event_id, 1, changes, reschedule=False)
    assert again is not None and again.version == 2
    assert await events.edit(999, 0, changes, reschedule=False) is None


async def test_rescheduling_an_edit_replaces_exactly_one_job(store: JobStore) -> None:
    events = _events(store)
    event_id = await _event(events)
    first = await events.get(event_id)
    assert first is not None and first.job_id is not None
    new_start = _later(86400 * 2)
    changes = EventChanges(
        title="Game night",
        description="Bring snacks",
        starts_at=new_start,
        lead_seconds=7200,
        zone="UTC",
    )

    edited = await events.edit(event_id, first.version, changes, reschedule=True)

    assert edited is not None and edited.job_id is not None
    assert edited.job_id != first.job_id and edited.version == first.version + 1
    jobs = await _event_jobs(store, 1)
    assert [(j.id, j.payload) for j in jobs] == [
        (edited.job_id, {"stage": "remind", "event_id": event_id})
    ]  # the old job is gone, the new one takes its place
    async with store._db.acquire() as conn:
        row = await conn.fetchrow("SELECT run_at FROM scheduled_jobs WHERE id = $1", edited.job_id)
    assert row is not None and row["run_at"] == new_start - timedelta(seconds=7200)


async def test_an_edit_moving_inside_a_minute_stages_the_start_not_a_reminder(
    store: JobStore,
) -> None:
    events = _events(store)
    event_id = await _event(events)
    first = await events.get(event_id)
    assert first is not None
    new_start = _later(120)  # two minutes out, with an hour of lead: the reminder would be past
    changes = EventChanges(
        title="Game night",
        description="Bring snacks",
        starts_at=new_start,
        lead_seconds=3600,
        zone=None,
    )

    edited = await events.edit(event_id, first.version, changes, reschedule=True)

    assert edited is not None and edited.zone is None
    (job,) = await _event_jobs(store, 1)
    assert job.payload == {"stage": "start", "event_id": event_id}
    async with store._db.acquire() as conn:
        row = await conn.fetchrow("SELECT run_at FROM scheduled_jobs WHERE id = $1", job.id)
    assert row is not None and row["run_at"] == new_start


async def test_a_cancelled_or_started_event_cannot_be_edited(store: JobStore) -> None:
    events = _events(store)
    event_id = await _event(events)
    first = await events.get(event_id)
    assert first is not None
    changes = EventChanges(
        title="Movie night",
        description="Bring snacks",
        starts_at=first.starts_at,
        lead_seconds=3600,
        zone="UTC",
    )
    await events.cancel(event_id, _later(86400 * 7))

    assert await events.edit(event_id, first.version, changes, reschedule=False) is None

    other = await _event(events, host_id=8)
    started = await events.get(other)
    assert started is not None and started.job_id is not None
    assert await events.advance(
        other, started.job_id, _later(10), {"stage": "purge"}, status="started"
    )
    assert await events.edit(other, started.version, changes, reschedule=False) is None


async def test_two_edits_at_the_same_version_exactly_one_wins(store: JobStore) -> None:
    events = _events(store)
    event_id = await _event(events)
    first = await events.get(event_id)
    assert first is not None
    a = EventChanges(
        title="A night", description="", starts_at=first.starts_at, lead_seconds=3600, zone=None
    )
    b = EventChanges(
        title="B night", description="", starts_at=first.starts_at, lead_seconds=3600, zone=None
    )

    results = await asyncio.gather(
        events.edit(event_id, first.version, a, reschedule=False),
        events.edit(event_id, first.version, b, reschedule=False),
        return_exceptions=True,
    )

    wins = [r for r in results if isinstance(r, Event)]
    losses = [r for r in results if isinstance(r, EventConflictError)]
    assert len(wins) == 1 and len(losses) == 1
    reread = await events.get(event_id)
    assert reread is not None and reread.title == wins[0].title


async def test_the_export_slot_is_granted_once_per_interval_even_when_pods_race(
    store: JobStore,
) -> None:
    exports = ExportStore(store._db)

    results = await asyncio.gather(*(exports.claim(7, 3600) for _ in range(8)))

    assert results.count(None) == 1  # exactly one pod got the slot
    waits = [r for r in results if r is not None]
    assert len(waits) == 7 and all(3590 <= wait <= 3600 for wait in waits)
    assert await exports.claim(8, 3600) is None  # another user has their own slot


async def test_the_export_slot_can_be_released_expires_and_is_forgotten(store: JobStore) -> None:
    exports = ExportStore(store._db)
    assert await exports.claim(7, 3600) is None

    await exports.release(7)
    assert await exports.claim(7, 3600) is None  # released: free again

    async with store._db.acquire() as conn:
        await conn.execute("UPDATE data_exports SET last_at = now() - interval '2 hours'")
    assert await exports.claim(7, 3600) is None  # expired: free again
    assert await exports.purge_user(7) == 1
    assert await exports.purge_user(7) == 0


async def test_the_sweep_deletes_export_records_older_than_a_day(store: JobStore) -> None:
    exports = ExportStore(store._db)
    async with store._db.acquire() as conn:
        await conn.execute(
            "INSERT INTO data_exports (user_id, last_at) VALUES "
            "(1, now() - interval '25 hours'), (2, now() - interval '25 hours'), "
            "(3, now() - interval '23 hours')"
        )

    assert await exports.sweep(1) == 1
    assert await exports.sweep(10) == 1
    assert await exports.sweep(10) == 0
    async with store._db.acquire() as conn:
        rows = await conn.fetch("SELECT user_id FROM data_exports")
    assert [r["user_id"] for r in rows] == [3]


async def test_mydata_exports_every_user_table_for_that_user_and_nobody_else(
    store: JobStore, settings_store: GuildSettingsStore
) -> None:
    from aha.privacy import USER_TABLES

    soon = datetime.now(UTC) + timedelta(hours=1)
    db = store._db
    await store.enqueue("reminder", soon, user_id=7, guild_id=1, payload={"text": "tea"})
    await store.enqueue("reminder", soon, user_id=8, payload={"text": "not yours"})
    await settings_store.set_log_channel(1, 5, by=7)
    await settings_store.disable(3, "roll", by=8)
    usage = UsageStore(db)
    await usage.consume(7, 10)
    await usage.consume(8, 10)
    shows = ShowStore(db)
    for user in (7, 8):
        await shows.add(
            user_id=user,
            guild_id=None,
            channel_id=None,
            show_id=1,
            show_name="Show",
            lead_seconds=0,
            locale="en-US",
            run_at=soon,
            payload={},
            limit=5,
        )
    queue = QueueStore(db)
    for user in (7, 8):
        await queue.add(
            1, video_id="dQw4w9WgXcQ", title="song", length_ms=1, requester_id=user, limit=5
        )
    events = EventStore(db)
    mine = await _event(events, host_id=7, title="Mine")
    theirs = await _event(events, guild_id=2, host_id=8, title="Theirs")
    await events.set_rsvp(mine, 8, "going", note="a stranger's answer")
    await events.set_rsvp(theirs, 7, "going", note="perhaps")
    exports = ExportStore(db)
    await exports.claim(7, 3600)

    export = await collect([cls(db) for cls in EXPORTERS], 7)

    assert set(export.tables) == USER_TABLES  # a table with no exporter would fail here
    assert [(r["kind"], r["guild_id"], r["payload"]) for r in export.tables["scheduled_jobs"]] == [
        ("reminder", 1, {"text": "tea"})
    ]
    assert [r["guild_id"] for r in export.tables["guild_settings"]] == [1]
    assert [r["used"] for r in export.tables["summarize_usage"]] == [1]
    assert [r["show_name"] for r in export.tables["show_subscriptions"]] == ["Show"]
    assert [r["title"] for r in export.tables["voice_queue"]] == ["song"]
    assert [r["title"] for r in export.tables["events"]] == ["Mine"]
    assert [(r["guild_id"], r["response"], r["note"]) for r in export.tables["event_rsvps"]] == [
        (2, "going", "perhaps")
    ]  # not the stranger's answer to the event they host
    assert len(export.tables["data_exports"]) == 1
    assert (export.rows, export.servers) == (8, 2)
    (document,) = render(export, datetime(2030, 1, 1, tzinfo=UTC), 10_000_000, user_id=7)
    parsed = json.loads(document)
    assert parsed["user_id"] == "7" and parsed["schema"] == 1
    assert set(parsed["tables"]["show_subscriptions"]) == {"none"}
    assert "not yours" not in document.decode() and "stranger" not in document.decode()


async def _populate_guild(store: JobStore, settings_store: GuildSettingsStore, guild: int) -> None:
    """One row of everything a guild can own, plus a user's reminder there."""
    soon = datetime.now(UTC) + timedelta(hours=1)
    db = store._db
    await settings_store.set_log_channel(guild, 5, by=7)
    await store.enqueue("reminder", soon, user_id=7, guild_id=guild, payload={"text": "private"})
    await ShowStore(db).add(
        user_id=7,
        guild_id=guild,
        channel_id=3,
        show_id=1,
        show_name="Show",
        lead_seconds=0,
        locale="en-US",
        run_at=soon,
        payload={},
        limit=5,
    )
    await QueueStore(db).add(
        guild, video_id="dQw4w9WgXcQ", title="song", length_ms=1, requester_id=7, limit=5
    )
    events = EventStore(db)
    event = await _event(events, guild_id=guild, host_id=7)
    await events.set_rsvp(event, 8, "going", note="hi")


def _guild_stores(store: JobStore, settings_store: GuildSettingsStore) -> GuildStores:
    db = store._db
    return GuildStores(
        settings=settings_store,
        shows=ShowStore(db),
        queue=QueueStore(db),
        events=EventStore(db),
        jobs=store,
        cases=ModCaseStore(db),
    )


async def _rows_for_guild(store: JobStore, guild: int) -> dict[str, int]:
    """How many rows each guild table holds for ``guild``, straight from the database."""
    async with store._db.acquire() as conn:
        return {
            table: int(
                await conn.fetchval(f"SELECT count(*) FROM {table} WHERE guild_id = $1", guild)
            )
            for table in sorted(GUILD_TABLES)
        }


async def test_serverdata_counts_exports_and_deletes_only_the_chosen_guild_and_scope(
    store: JobStore, settings_store: GuildSettingsStore
) -> None:
    await _populate_guild(store, settings_store, 1)
    await _populate_guild(store, settings_store, 2)
    stores = _guild_stores(store, settings_store)

    counts = await guilddata.count(stores, 1, "all")

    assert counts == {
        "guild_settings": 1,
        "events": 1,
        "event_rsvps": 1,
        "voice_queue": 1,
        "show_subscriptions": 1,
        "scheduled_jobs": 3,  # the reminder, the show's next episode and the event's next step
    }
    assert await guilddata.count(stores, 1, "reminders") == {"scheduled_jobs": 1}

    exported = await guilddata.export(stores, 1)
    assert set(exported.tables) == {
        "guild_settings",
        "events",
        "event_rsvps",
        "voice_queue",
        "show_subscriptions",
        "scheduled_jobs",
        "mod_cases",  # present but empty: nothing moderated in the fixture
        "mod_case_counters",
        "mod_pending",
        "mod_escalation_rules",
    }
    assert "private" not in json.dumps(exported.tables, default=str)  # no reminder text
    assert [r["user_id"] for r in exported.tables["event_rsvps"]] == [8]
    assert all("user_id" not in row for row in exported.tables["scheduled_jobs"])
    assert {r["guild_id"] for rows in exported.tables.values() for r in rows} == {1}

    # one scope leaves everything else, and the other guild, alone
    assert await guilddata.purge(stores, 1, "music") == 1
    after_music = await _rows_for_guild(store, 1)
    assert after_music["voice_queue"] == 0 and after_music["guild_settings"] == 1
    assert await guilddata.purge(stores, 1, "reminders") == 1
    assert (await _rows_for_guild(store, 1))["events"] == 1
    assert (await _rows_for_guild(store, 2))["voice_queue"] == 1

    # events and shows take their own jobs with them, and nobody else's
    jobs_before = (await _rows_for_guild(store, 1))["scheduled_jobs"]
    assert await guilddata.purge(stores, 1, "events") == 1  # one event (its answer cascades)
    assert (await _rows_for_guild(store, 1))["events"] == 0
    assert (await _rows_for_guild(store, 1))["scheduled_jobs"] == jobs_before - 1  # the event's
    assert await guilddata.purge(stores, 1, "shows") == 1
    assert (await _rows_for_guild(store, 1))["show_subscriptions"] == 0
    assert (await _rows_for_guild(store, 1))["scheduled_jobs"] == jobs_before - 2  # the show's
    assert (await _rows_for_guild(store, 2))["events"] == 1  # the other server is untouched


async def test_serverdata_all_leaves_no_row_of_any_guild_table_for_that_guild_only(
    store: JobStore, settings_store: GuildSettingsStore
) -> None:
    await _populate_guild(store, settings_store, 1)
    await _populate_guild(store, settings_store, 2)
    stores = _guild_stores(store, settings_store)
    before = await _rows_for_guild(store, 2)

    await guilddata.purge(stores, 1, "all")
    await guilddata.purge(stores, 1, "all")  # a retried job finds nothing and changes nothing

    assert all(rows == 0 for rows in (await _rows_for_guild(store, 1)).values())
    assert await _rows_for_guild(store, 2) == before
    async with store._db.acquire() as conn:
        orphans = await conn.fetchval("SELECT count(*) FROM event_rsvps")
    assert orphans == 1  # only guild 2's answer is left: the cascade took guild 1's


# ----------------------------------------------------------------------- moderation cases (#231)


async def _job(store: JobStore, job_id: int) -> Any:
    async with store._db.acquire() as conn:
        return await conn.fetchrow("SELECT * FROM scheduled_jobs WHERE id = $1", job_id)


@pytest_asyncio.fixture
async def cases(store: JobStore) -> ModCaseStore:
    return ModCaseStore(store._db)


async def _case(cases: ModCaseStore, guild: int = 1, **kwargs: Any) -> Any:
    args: dict[str, Any] = {"target_id": 50, "moderator_id": 60, "reason": "spam"}
    args.update(kwargs)
    action = args.pop("action", "warn")
    return await cases.open_case(guild, action, **args)


async def test_case_numbers_are_per_server_and_gapless_under_concurrency(
    cases: ModCaseStore,
) -> None:
    opened = await asyncio.gather(*(_case(cases, 1) for _ in range(20)))
    other = await _case(cases, 2)

    assert sorted(case.case_no for case in opened) == list(range(1, 21))
    assert other.case_no == 1


async def test_a_redelivered_audit_entry_is_a_no_op_and_takes_no_number(
    cases: ModCaseStore,
) -> None:
    first = await _case(cases, source="native", audit_entry_id=999)
    again = await _case(cases, source="native", audit_entry_id=999)
    racing = await asyncio.gather(
        *(_case(cases, source="native", audit_entry_id=1000) for _ in range(5))
    )
    after = await _case(cases)

    assert first.case_no == 1 and again is None
    assert [case for case in racing if case is not None] != []
    assert len([case for case in racing if case is not None]) == 1
    assert after.case_no == 3  # no number was burnt by the duplicates


async def test_a_case_is_read_back_and_its_reason_edited_without_changing_the_moderator(
    cases: ModCaseStore,
) -> None:
    opened = await _case(cases, action="timeout", duration_s=600, channel_id=9)

    got = await cases.get(1, opened.case_no)
    edited = await cases.edit_reason(1, opened.case_no, "better reason")

    assert got is not None and got == opened
    assert (got.action, got.duration_s, got.channel_id, got.status) == ("timeout", 600, 9, "active")
    assert edited is not None and edited.reason == "better reason"
    assert edited.moderator_id == 60 and edited.created_at == opened.created_at
    assert await cases.edit_reason(1, 99, "x") is None
    assert await cases.get(1, 99) is None and await cases.get(2, 1) is None


async def test_the_database_refuses_an_unknown_action_and_an_overlong_reason(
    cases: ModCaseStore,
) -> None:
    with pytest.raises(asyncpg.CheckViolationError):
        await _case(cases, action="smite")
    with pytest.raises(asyncpg.CheckViolationError):
        await _case(cases, reason="x" * 513)
    with pytest.raises(asyncpg.CheckViolationError):
        await _case(cases, duration_s=0)
    assert (await _case(cases, reason="x" * 512)).case_no == 1  # the failed ones took no number


async def test_listing_a_members_cases_pages_newest_first(cases: ModCaseStore) -> None:
    for _ in range(5):
        await _case(cases)
    await _case(cases, target_id=51)
    await _case(cases, 2)

    first = await cases.list_for_target(1, 50, 2)
    second = await cases.list_for_target(1, 50, 2, before=first[-1].case_no)
    rest = await cases.list_for_target(1, 50, 10, before=second[-1].case_no)

    assert [c.case_no for c in first] == [5, 4]
    assert [c.case_no for c in second] == [3, 2]
    assert [c.case_no for c in rest] == [1]
    assert await cases.list_for_target(1, 99, 5) == []


async def test_status_and_log_message_are_recorded(cases: ModCaseStore) -> None:
    opened = await _case(cases)

    assert await cases.set_status(1, opened.case_no, "revoked") is True
    assert await cases.set_status(1, 99, "revoked") is False
    await cases.set_log_message(1, opened.case_no, 777)

    got = await cases.get(1, opened.case_no)
    assert got is not None and (got.status, got.log_message_id) == ("revoked", 777)


async def test_a_case_with_a_job_owns_it_and_advancing_is_a_compare_and_swap(
    store: JobStore, cases: ModCaseStore
) -> None:
    opened = await _case(
        cases, action="ban", expires_at=_later(3600), job_kind="mod_expire", job_run_at=_later(3600)
    )
    assert opened.job_id is not None
    job = await _job(store, opened.job_id)
    assert job is not None and job["kind"] == "mod_expire"
    assert (job["guild_id"], job["user_id"], json.loads(job["payload"])) == (
        1,
        None,
        {"case_no": 1},
    )

    assert await cases.advance_job(1, 1, opened.job_id + 1000) is False  # a stale delivery
    assert await cases.advance_job(1, 1, opened.job_id, next_job=("mod_expire", _later(60)))
    moved = await cases.get(1, 1)
    assert moved is not None and moved.job_id not in (None, opened.job_id)
    assert await cases.advance_job(1, 1, opened.job_id) is False  # redelivery of the old one
    assert await cases.advance_job(1, 1, moved.job_id)
    ended = await cases.get(1, 1)
    assert ended is not None and ended.job_id is None


async def test_forgetting_a_person_deletes_cases_about_them_and_anonymises_their_work(
    store: JobStore, cases: ModCaseStore
) -> None:
    about = await _case(
        cases, target_id=7, expires_at=_later(3600), job_kind="mod_expire", job_run_at=_later(3600)
    )
    handled = await _case(cases, target_id=8, moderator_id=7)
    untouched = await _case(cases, target_id=8, moderator_id=9)

    changed = await cases.purge_user(7)

    assert changed == 2
    assert await cases.get(1, about.case_no) is None
    assert about.job_id is not None and await _job(store, about.job_id) is None  # the job went too
    kept = await cases.get(1, handled.case_no)
    assert kept is not None and kept.moderator_id is None and kept.target_id == 8
    assert (await cases.get(1, untouched.case_no)) == untouched
    assert await cases.purge_user(7) == 0
    assert (await _case(cases)).case_no == 4  # numbering carries on


async def test_active_temporary_bans_are_listed_for_the_forget_warning(
    cases: ModCaseStore,
) -> None:
    now = datetime.now(UTC)
    soon, later = _later(3600), _later(7200)
    await _case(cases, 2, action="ban", target_id=7, expires_at=later)
    await _case(cases, 1, action="ban", target_id=7, expires_at=soon)
    await _case(cases, 1, action="ban", target_id=7)  # permanent: no end to cancel
    await _case(cases, 1, action="ban", target_id=7, expires_at=_later(-60))  # already over
    revoked = await _case(cases, 1, action="ban", target_id=7, expires_at=soon)
    await cases.set_status(1, revoked.case_no, "revoked")
    await _case(cases, 1, action="timeout", target_id=7, expires_at=soon)  # Discord ends those
    await _case(cases, 1, action="ban", target_id=8, expires_at=soon)

    bans = await cases.active_temporary_bans(7, now)

    assert [guild for guild, _ in bans] == [1, 2]
    assert bans[0][1] == soon and bans[1][1] == later


async def test_a_guild_purge_deletes_its_cases_jobs_and_counter_and_only_its(
    store: JobStore, cases: ModCaseStore
) -> None:
    mine = await _case(
        cases, 1, expires_at=_later(60), job_kind="mod_expire", job_run_at=_later(60)
    )
    await _case(cases, 2)
    assert await cases.count_guild(1) == {
        "mod_cases": 1,
        "mod_case_counters": 1,
        "mod_pending": 0,
        "mod_escalation_rules": 0,
    }

    assert await cases.purge_guild(1) == 1

    assert await cases.count_guild(1) == {
        "mod_cases": 0,
        "mod_case_counters": 0,
        "mod_pending": 0,
        "mod_escalation_rules": 0,
    }
    assert await cases.count_guild(2) == {
        "mod_cases": 1,
        "mod_case_counters": 1,
        "mod_pending": 0,
        "mod_escalation_rules": 0,
    }
    assert mine.job_id is not None and await _job(store, mine.job_id) is None
    assert (await _case(cases, 1)).case_no == 1  # a re-invited server starts again


async def test_the_exports_show_the_target_everything_but_the_moderator(
    cases: ModCaseStore,
) -> None:
    await _case(cases, target_id=7, moderator_id=60, reason="about me")
    await _case(cases, target_id=50, moderator_id=7, reason="what I did")

    export = (await cases.export_user(7))["mod_cases"]
    guild = await cases.export_guild(1)

    by_role = {row["as"]: row for row in export}
    assert by_role["target"]["reason"] == "about me"
    assert "moderator_id" not in by_role["target"]
    assert by_role["moderator"]["reason"] == "what I did"
    assert "target_id" not in by_role["moderator"]
    assert {row["case_no"] for row in guild["mod_cases"]} == {1, 2}
    assert guild["mod_case_counters"] == [{"guild_id": 1, "last_case": 2}]
    assert {"mod_cases", "mod_pending"} == ModCaseStore.EXPORTS


async def test_the_sweep_uses_each_servers_retention_and_keeps_running_sanctions(
    store: JobStore, cases: ModCaseStore, settings_store: GuildSettingsStore
) -> None:
    async def age(guild: int, number: int, days: int) -> None:
        async with store._db.acquire() as conn:
            await conn.execute(
                "UPDATE mod_cases SET created_at = now() - make_interval(days => $3) "
                "WHERE guild_id = $1 AND case_no = $2",
                guild,
                number,
                days,
            )

    await settings_store.set_mod_retention(2, 30, by=1)  # guild 2 keeps cases 30 days
    for guild in (1, 2):
        await _case(cases, guild)  # case 1: 60 days old
        await _case(cases, guild)  # case 2: 10 days old
        await age(guild, 1, 60)
        await age(guild, 2, 10)
    old_ban = await _case(cases, 1, action="ban", expires_at=_later(86400 * 400))
    await age(1, old_ban.case_no, 500)  # a long ban made long ago: still running, so kept
    ended = await _case(cases, 1, action="ban", expires_at=_later(-86400 * 400))
    await age(1, ended.case_no, 500)  # a ban that ended more than a year ago
    expiring = await _case(
        cases, 1, action="ban", expires_at=_later(-1), job_kind="mod_expire", job_run_at=_later(60)
    )
    await age(1, expiring.case_no, 400)  # ended just now: kept for the retention period after it

    deleted = await cases.sweep(100)

    assert deleted == 2  # guild 2's 60-day-old case and guild 1's long-ended ban
    assert {c for c in range(1, 6) if await cases.get(1, c)} == {1, 2, 3, 5}
    assert await cases.get(2, 1) is None and await cases.get(2, 2) is not None
    assert await cases.sweep(100) == 0


async def test_the_sweep_stops_at_its_limit_and_removes_the_jobs_of_what_it_deletes(
    store: JobStore, cases: ModCaseStore
) -> None:
    for _ in range(3):
        opened = await _case(
            cases, expires_at=_later(-86400 * 800), job_kind="mod_expire", job_run_at=_later(60)
        )
    async with store._db.acquire() as conn:
        await conn.execute("UPDATE mod_cases SET created_at = now() - interval '900 days'")
    assert opened.job_id is not None

    assert await cases.sweep(2) == 2
    assert await cases.sweep(2) == 1
    assert await _job(store, opened.job_id) is None
    async with store._db.acquire() as conn:
        left = await conn.fetchval("SELECT count(*) FROM scheduled_jobs WHERE kind = 'mod_expire'")
    assert left == 0


async def test_a_server_can_choose_how_long_it_keeps_cases(
    settings_store: GuildSettingsStore,
) -> None:
    assert await settings_store.get(5) is None
    await settings_store.set_mod_retention(5, 90, by=7)

    row = await settings_store.get(5)
    assert row is not None and row.mod_retention_days == 90
    with pytest.raises(asyncpg.CheckViolationError):
        await settings_store.set_mod_retention(5, 29, by=7)
    with pytest.raises(asyncpg.CheckViolationError):
        await settings_store.set_mod_retention(5, 731, by=7)
    assert (await settings_store.export_guild(5))["guild_settings"][0]["mod_retention_days"] == 90


async def test_a_revoked_or_expired_case_is_kept_only_for_its_age_not_its_old_end_date(
    store: JobStore, cases: ModCaseStore
) -> None:
    revoked = await _case(cases, action="ban", expires_at=_later(86400 * 700))
    expired = await _case(cases, action="ban", expires_at=_later(86400 * 700))
    running = await _case(cases, action="ban", expires_at=_later(86400 * 700))
    await cases.set_status(1, revoked.case_no, "revoked")
    await cases.set_status(1, expired.case_no, "expired")
    async with store._db.acquire() as conn:
        await conn.execute("UPDATE mod_cases SET created_at = now() - interval '400 days'")

    assert await cases.sweep(10) == 2

    assert await cases.get(1, running.case_no) is not None
    assert (
        await cases.get(1, revoked.case_no) is None and await cases.get(1, expired.case_no) is None
    )


async def _park(cases: ModCaseStore, **kwargs: Any) -> str:
    args: dict[str, Any] = {
        "guild_id": 1,
        "actor_id": 60,
        "target_id": 50,
        "action": "ban",
        "reason": "raid",
        "duration_s": 3600,
        "delete_seconds": 86400,
        "expires_at": _later(120),
    }
    args.update(kwargs)
    return await cases.create_pending(
        args.pop("guild_id"),
        args.pop("actor_id"),
        args.pop("target_id"),
        args.pop("action"),
        **args,
    )


async def test_a_confirmation_is_used_exactly_once_by_the_right_person_in_time(
    cases: ModCaseStore,
) -> None:
    nonce = await _park(cases)
    now = datetime.now(UTC)

    assert len(nonce) == 16 and nonce != await _park(cases)
    assert await cases.take_pending(nonce, 2, 60, now) is None  # another server
    assert await cases.take_pending(nonce, 1, 61, now) is None  # another person
    assert await cases.take_pending(nonce, 1, 60, _later(600)) is None  # expired, and gone
    again = await _park(cases)

    taken = await cases.take_pending(again, 1, 60, now)

    assert taken is not None
    assert (taken.action, taken.target_id, taken.reason, taken.duration_s) == (
        "ban",
        50,
        "raid",
        3600,
    )
    assert taken.delete_seconds == 86400 and taken.guild_id == 1 and taken.actor_id == 60
    assert await cases.take_pending(again, 1, 60, now) is None  # a double click acts once


async def test_a_double_click_races_to_exactly_one_winner(cases: ModCaseStore) -> None:
    nonce = await _park(cases)
    now = datetime.now(UTC)

    results = await asyncio.gather(*(cases.take_pending(nonce, 1, 60, now) for _ in range(8)))

    assert len([r for r in results if r is not None]) == 1


async def test_the_database_refuses_a_confirmation_for_an_action_that_needs_none(
    cases: ModCaseStore,
) -> None:
    with pytest.raises(asyncpg.CheckViolationError):
        await _park(cases, action="warn")
    with pytest.raises(asyncpg.CheckViolationError):
        await _park(cases, delete_seconds=604801)
    with pytest.raises(asyncpg.CheckViolationError):
        await _park(cases, reason="x" * 513)


async def test_the_sweep_deletes_only_expired_confirmations(cases: ModCaseStore) -> None:
    live = await _park(cases)
    dead = [await _park(cases, expires_at=_later(-60)) for _ in range(3)]
    now = datetime.now(UTC)

    assert await cases.sweep_pending(2) == 2
    assert await cases.sweep_pending(2) == 1
    assert await cases.sweep_pending(2) == 0

    assert await cases.take_pending(live, 1, 60, now) is not None
    assert dead  # all gone


async def test_forgetting_a_person_also_deletes_confirmations_they_are_part_of(
    cases: ModCaseStore,
) -> None:
    as_actor = await _park(cases, actor_id=7, target_id=50)
    as_target = await _park(cases, actor_id=60, target_id=7)
    other = await _park(cases, actor_id=60, target_id=50)

    assert await cases.purge_user(7) == 2

    now = datetime.now(UTC)
    assert await cases.take_pending(as_actor, 1, 7, now) is None
    assert await cases.take_pending(as_target, 1, 60, now) is None
    assert await cases.take_pending(other, 1, 60, now) is not None


async def test_a_servers_confirmations_are_counted_exported_and_deleted_with_it(
    cases: ModCaseStore,
) -> None:
    await _park(cases, guild_id=1)
    await _park(cases, guild_id=2)

    assert (await cases.count_guild(1))["mod_pending"] == 1
    exported = (await cases.export_guild(1))["mod_pending"]
    assert [(row["actor_id"], row["target_id"], row["action"]) for row in exported] == [
        (60, 50, "ban")
    ]
    await cases.purge_guild(1)
    assert (await cases.count_guild(1))["mod_pending"] == 0
    assert (await cases.count_guild(2))["mod_pending"] == 1


async def test_the_export_shows_a_moderator_their_own_waiting_confirmations_only(
    cases: ModCaseStore,
) -> None:
    await _park(cases, actor_id=7, target_id=50, reason="mine")
    await _park(cases, actor_id=60, target_id=7, reason="about me")

    waiting = (await cases.export_user(7))["mod_pending"]

    assert [row["reason"] for row in waiting] == ["mine"]
    assert "target_id" not in waiting[0] and "actor_id" not in waiting[0]


async def test_a_temporary_ban_job_carries_the_banned_persons_id(
    store: JobStore, cases: ModCaseStore
) -> None:
    opened = await _case(
        cases,
        action="ban",
        expires_at=_later(3600),
        job_kind="mod_unban",
        job_run_at=_later(3600),
        job_user_id=50,
    )

    assert opened.job_id is not None
    job = await _job(store, opened.job_id)
    assert (job["guild_id"], job["user_id"], job["kind"]) == (1, 50, "mod_unban")
    assert await store.purge_user(50) == 1  # /forgetme's job purge finds it


async def test_unbanning_closes_every_active_ban_case_of_that_person_and_their_jobs(
    store: JobStore, cases: ModCaseStore
) -> None:
    temp = await _case(
        cases,
        action="ban",
        expires_at=_later(3600),
        job_kind="mod_unban",
        job_run_at=_later(3600),
        job_user_id=50,
    )
    permanent = await _case(cases, action="ban")
    done = await _case(cases, action="ban")
    await cases.set_status(1, done.case_no, "expired")
    warn = await _case(cases, action="warn")
    other_person = await _case(cases, action="ban", target_id=51)
    other_guild = await _case(cases, 2, action="ban")

    assert await cases.revoke_bans(1, 50) == 2

    for number in (temp.case_no, permanent.case_no):
        got = await cases.get(1, number)
        assert got is not None and (got.status, got.job_id) == ("revoked", None)
    assert await _status(cases, 1, done.case_no) == "expired"
    assert await _status(cases, 1, warn.case_no) == "active"
    assert await _status(cases, 1, other_person.case_no) == "active"
    assert await _status(cases, 2, other_guild.case_no) == "active"
    assert temp.job_id is not None and await _job(store, temp.job_id) is None
    assert await cases.revoke_bans(1, 50) == 0


async def test_the_new_moderation_settings_default_on_and_can_be_switched(
    settings_store: GuildSettingsStore,
) -> None:
    await settings_store.set_mod_retention(5, 90, by=7)
    row = await settings_store.get(5)
    assert row is not None and (row.mod_dm, row.mod_require_reason) == (True, True)

    await settings_store.set_mod_flag(5, "mod_dm", False, by=7)
    await settings_store.set_mod_flag(5, "mod_require_reason", False, by=7)
    await settings_store.set_mod_flag(6, "mod_dm", False, by=7)  # creates the row

    row = await settings_store.get(5)
    assert row is not None and (row.mod_dm, row.mod_require_reason) == (False, False)
    other = await settings_store.get(6)
    assert other is not None and (other.mod_dm, other.mod_require_reason) == (False, True)
    with pytest.raises(ValueError, match="log_channel_id"):
        await settings_store.set_mod_flag(5, "log_channel_id", True, by=7)


async def _status(cases: ModCaseStore, guild: int, number: int) -> str:
    got = await cases.get(guild, number)
    assert got is not None
    return got.status


async def test_a_new_ban_supersedes_the_earlier_ones_and_their_end_jobs_atomically(
    store: JobStore, cases: ModCaseStore
) -> None:
    first = await _case(
        cases,
        action="ban",
        expires_at=_later(3600),
        job_kind="mod_unban",
        job_run_at=_later(3600),
        job_user_id=50,
    )
    assert first.job_id is not None

    second = await _case(cases, action="ban", close_bans=True)  # permanent, a week later

    assert await _status(cases, 1, first.case_no) == "revoked"
    assert await _job(store, first.job_id) is None  # the stale job can no longer lift it
    assert second.status == "active"
    other = await _case(cases, action="ban", target_id=51, close_bans=True)
    assert await _status(cases, 1, second.case_no) == "active"  # other people are untouched
    assert other.case_no == 3


async def test_an_unban_case_closes_the_ban_cases_in_its_own_transaction(
    cases: ModCaseStore,
) -> None:
    ban = await _case(cases, action="ban")

    unban = await _case(cases, action="unban", close_bans=True)

    assert await _status(cases, 1, ban.case_no) == "revoked"
    assert await _status(cases, 1, unban.case_no) == "active"


async def test_without_close_bans_earlier_bans_are_left_alone(cases: ModCaseStore) -> None:
    ban = await _case(cases, action="ban")

    await _case(cases, action="warn")
    await _case(cases, action="kick")

    assert await _status(cases, 1, ban.case_no) == "active"


# ------------------------------------------------------------------- the mod log (#234)


async def _log_jobs(store: JobStore, guild: int) -> list[Any]:
    async with store._db.acquire() as conn:
        return list(
            await conn.fetch(
                "SELECT id, user_id, payload, run_at <= now() AS due FROM scheduled_jobs "
                "WHERE kind = 'mod_log_post' AND guild_id = $1 ORDER BY id",
                guild,
            )
        )


async def test_a_case_creates_its_log_post_job_in_the_same_transaction_only_with_a_mod_log(
    store: JobStore, cases: ModCaseStore, settings_store: GuildSettingsStore
) -> None:
    await _case(cases, 1)  # no mod log configured yet
    assert await _log_jobs(store, 1) == []

    await settings_store.set_mod_log_channel(1, 555, by=7)
    second = await _case(cases, 1)
    third = await _case(
        cases,
        1,
        action="ban",
        expires_at=_later(60),
        job_kind="mod_unban",
        job_run_at=_later(60),
        job_user_id=50,
    )

    jobs = await _log_jobs(store, 1)
    assert [json.loads(job["payload"])["case_no"] for job in jobs] == [
        second.case_no,
        third.case_no,
    ]
    assert all(job["user_id"] is None and job["due"] for job in jobs)
    assert await _log_jobs(store, 2) == []  # another server is untouched


async def test_a_rolled_back_case_leaves_no_log_job(
    store: JobStore, cases: ModCaseStore, settings_store: GuildSettingsStore
) -> None:
    await settings_store.set_mod_log_channel(1, 555, by=7)
    await _case(cases, 1, source="native", audit_entry_id=77)

    assert await _case(cases, 1, source="native", audit_entry_id=77) is None  # replayed

    assert len(await _log_jobs(store, 1)) == 1


async def test_the_mod_log_settings_round_trip(settings_store: GuildSettingsStore) -> None:
    await settings_store.set_mod_log_channel(5, 555, by=7)
    row = await settings_store.get(5)
    assert row is not None and (row.mod_log_channel_id, row.mod_capture) == (555, True)

    await settings_store.set_mod_flag(5, "mod_capture", False, by=7)
    await settings_store.set_mod_log_channel(5, None, by=8)

    row = await settings_store.get(5)
    assert row is not None and (row.mod_log_channel_id, row.mod_capture) == (None, False)
    exported = (await settings_store.export_guild(5))["guild_settings"][0]
    assert (exported["mod_log_channel_id"], exported["mod_capture"]) == (None, False)


async def test_a_case_can_be_recorded_from_a_native_entry_and_its_post_marked_done(
    cases: ModCaseStore,
) -> None:
    opened = await _case(cases, source="native", audit_entry_id=1234, action="kick")
    await cases.set_log_message(1, opened.case_no, 4242)

    got = await cases.get(1, opened.case_no)

    assert got is not None and (got.source, got.audit_entry_id, got.log_message_id) == (
        "native",
        1234,
        4242,
    )


# --------------------------------------------------------------------- case views (#233)


async def test_a_members_cases_can_be_filtered_by_kind_and_hide_revoked(
    cases: ModCaseStore,
) -> None:
    warn1 = await _case(cases, action="warn")
    await _case(cases, action="kick")
    warn2 = await _case(cases, action="warn")
    await cases.set_status(1, warn1.case_no, "revoked")

    everything = await cases.list_for_target(1, 50, 10)
    visible = await cases.list_for_target(1, 50, 10, include_revoked=False)
    warns = await cases.list_for_target(1, 50, 10, action="warn")
    visible_warns = await cases.list_for_target(
        1, 50, 10, before=warn2.case_no + 1, action="warn", include_revoked=False
    )

    assert [c.case_no for c in everything] == [3, 2, 1]
    assert [c.case_no for c in visible] == [3, 2]
    assert [c.case_no for c in warns] == [3, 1]
    assert [c.case_no for c in visible_warns] == [3]


async def test_the_summary_counts_each_kind_and_how_many_are_active(cases: ModCaseStore) -> None:
    first = await _case(cases, action="warn")
    await _case(cases, action="warn")
    await _case(cases, action="ban")
    await _case(cases, action="warn", target_id=51)
    await _case(cases, 2, action="warn")
    await cases.set_status(1, first.case_no, "revoked")

    assert await cases.summary_for_target(1, 50) == {"warn": (2, 1), "ban": (1, 1)}
    assert await cases.summary_for_target(1, 99) == {}


async def test_revoking_a_case_closes_it_and_drops_its_end_job(
    store: JobStore, cases: ModCaseStore
) -> None:
    ban = await _case(
        cases,
        action="ban",
        expires_at=_later(3600),
        job_kind="mod_unban",
        job_run_at=_later(3600),
        job_user_id=50,
    )
    warn = await _case(cases, action="warn")

    revoked = await cases.revoke_case(1, ban.case_no)
    again = await cases.revoke_case(1, warn.case_no)

    assert revoked is not None and (revoked.status, revoked.job_id) == ("revoked", None)
    assert ban.job_id is not None and await _job(store, ban.job_id) is None
    assert again is not None and again.status == "revoked"
    assert await cases.revoke_case(1, 99) is None
    assert await cases.revoke_case(2, ban.case_no) is None  # another server's number


async def test_only_an_active_case_can_be_revoked_so_nothing_is_overwritten_or_revoked_twice(
    cases: ModCaseStore,
) -> None:
    ended = await _case(cases, action="ban", expires_at=_later(-60))
    await cases.set_status(1, ended.case_no, "expired")
    active = await _case(cases, action="warn")

    assert await cases.revoke_case(1, ended.case_no) is None  # an ended ban stays "expired"
    assert await _status(cases, 1, ended.case_no) == "expired"
    results = await asyncio.gather(*(cases.revoke_case(1, active.case_no) for _ in range(5)))

    assert len([r for r in results if r is not None]) == 1  # exactly one revoke wins the race
    assert await cases.revoke_case(1, active.case_no) is None


# ------------------------------------------------------- warnings and escalation (#235)


async def _warn(
    cases: ModCaseStore, *, guild: int = 1, target: int = 50, days: int | None = 90
) -> Any:
    return await cases.open_warning(
        guild, target, 60, "spam", _later(86400 * days) if days is not None else None
    )


async def test_a_warning_reports_how_many_active_warnings_that_makes_and_the_rule_it_reached(
    cases: ModCaseStore,
) -> None:
    await cases.set_escalation(
        1, [EscalationRule(2, "timeout", 3600), EscalationRule(3, "kick", None)]
    )

    first = await _warn(cases)
    second = await _warn(cases)
    third = await _warn(cases)
    fourth = await _warn(cases)

    assert [(c, r) for _, c, r in (first, second, third, fourth)] == [
        (1, None),
        (2, EscalationRule(2, "timeout", 3600)),
        (3, EscalationRule(3, "kick", None)),
        (4, None),
    ]
    assert [case.action for case, _, _ in (first, second)] == ["warn", "warn"]
    assert await cases.active_warnings(1, 50) == 4


async def test_a_server_without_rules_never_escalates(cases: ModCaseStore) -> None:
    for _ in range(4):
        _, _, rule = await _warn(cases)
        assert rule is None


async def test_concurrent_warnings_cross_a_threshold_exactly_once(cases: ModCaseStore) -> None:
    await cases.set_escalation(1, [EscalationRule(3, "ban", None)])

    results = await asyncio.gather(*(_warn(cases) for _ in range(8)))

    counts = sorted(count for _, count, _ in results)
    fired = [count for _, count, rule in results if rule is not None]
    assert counts == list(range(1, 9))  # two moderators never see the same count
    assert fired == [3]  # the crossing fires once


async def test_expired_and_revoked_warnings_do_not_count(
    store: JobStore, cases: ModCaseStore
) -> None:
    await cases.set_escalation(1, [EscalationRule(2, "kick", None)])
    old, _, _ = await _warn(cases, days=-1)  # already past its end
    revoked, _, _ = await _warn(cases)
    await cases.set_status(1, revoked.case_no, "revoked")
    _, count, rule = await _warn(cases)  # only this one counts: 1
    assert (count, rule) == (1, None)

    _, count, rule = await _warn(cases, days=None)  # a warning that never ends counts too
    assert (count, rule) == (2, EscalationRule(2, "kick", None))
    assert old.status == "active" and await cases.active_warnings(1, 50) == 2


async def test_another_member_or_server_has_its_own_count(cases: ModCaseStore) -> None:
    await cases.set_escalation(1, [EscalationRule(2, "kick", None)])
    await _warn(cases)

    assert (await _warn(cases, target=51))[1] == 1
    assert (await _warn(cases, guild=2))[1] == 1
    assert (await _warn(cases))[1:] == (2, EscalationRule(2, "kick", None))


async def test_a_warning_is_recorded_like_any_case_including_its_log_job(
    store: JobStore, cases: ModCaseStore, settings_store: GuildSettingsStore
) -> None:
    await settings_store.set_mod_log_channel(1, 555, by=7)

    case, _, _ = await _warn(cases)

    assert (case.action, case.status, case.source, case.target_id) == (
        "warn",
        "active",
        "command",
        50,
    )
    assert case.expires_at is not None
    assert len(await _log_jobs(store, 1)) == 1


async def test_the_daily_sweep_marks_ended_warnings_expired_but_keeps_them(
    cases: ModCaseStore, store: JobStore
) -> None:
    ended, _, _ = await _warn(cases, days=-1)
    running, _, _ = await _warn(cases)
    kick = await _case(cases, action="kick", expires_at=_later(-60))
    async with store._db.acquire() as conn:
        await conn.execute(
            "UPDATE mod_cases SET expires_at = now() - interval '1 day' WHERE case_no = $1",
            ended.case_no,
        )

    deleted = await cases.sweep(100)

    assert deleted == 0  # nothing is old enough to delete
    assert await _status(cases, 1, ended.case_no) == "expired"
    assert await _status(cases, 1, running.case_no) == "active"
    assert await _status(cases, 1, kick.case_no) == "active"  # only warnings are flipped


async def test_the_escalation_rules_are_replaced_read_in_order_and_cleared(
    cases: ModCaseStore,
) -> None:
    assert await cases.get_escalation(1) == []
    await cases.set_escalation(
        1, [EscalationRule(5, "ban", 86400), EscalationRule(2, "timeout", 600)]
    )
    await cases.set_escalation(2, [EscalationRule(1, "kick", None)])

    assert await cases.get_escalation(1) == [
        EscalationRule(2, "timeout", 600),
        EscalationRule(5, "ban", 86400),
    ]
    await cases.set_escalation(1, [EscalationRule(4, "kick", None)])
    assert await cases.get_escalation(1) == [EscalationRule(4, "kick", None)]
    await cases.set_escalation(1, [])
    assert await cases.get_escalation(1) == []
    assert await cases.get_escalation(2) == [EscalationRule(1, "kick", None)]


@pytest.mark.parametrize(
    "rule",
    [
        EscalationRule(0, "kick", None),
        EscalationRule(100, "kick", None),
        EscalationRule(3, "timeout", None),
        EscalationRule(3, "kick", 60),
        EscalationRule(3, "warn", None),
        EscalationRule(3, "ban", 0),
    ],
    ids=["zero", "hundred", "timeout-no-length", "kick-with-length", "bad-action", "zero-length"],
)
async def test_the_database_refuses_a_rule_that_makes_no_sense(
    cases: ModCaseStore, rule: EscalationRule
) -> None:
    with pytest.raises(asyncpg.CheckViolationError):
        await cases.set_escalation(1, [rule])
    assert await cases.get_escalation(1) == []  # the replace rolled back


async def test_a_servers_rules_are_counted_exported_and_deleted_with_its_data(
    cases: ModCaseStore,
) -> None:
    await cases.set_escalation(1, [EscalationRule(3, "kick", None)])
    await cases.set_escalation(2, [EscalationRule(3, "kick", None)])

    assert (await cases.count_guild(1))["mod_escalation_rules"] == 1
    exported = (await cases.export_guild(1))["mod_escalation_rules"]
    assert exported == [{"guild_id": 1, "threshold": 3, "action": "kick", "duration_s": None}]
    await cases.purge_guild(1)
    assert await cases.get_escalation(1) == []
    assert await cases.get_escalation(2) == [EscalationRule(3, "kick", None)]


async def test_the_warning_time_setting_round_trips_within_its_range(
    settings_store: GuildSettingsStore,
) -> None:
    await settings_store.set_warn_expiry(5, 30, by=7)
    row = await settings_store.get(5)
    assert row is not None and row.warn_expiry_days == 30
    assert (await settings_store.export_guild(5))["guild_settings"][0]["warn_expiry_days"] == 30
    for bad in (6, 366):
        with pytest.raises(asyncpg.CheckViolationError):
            await settings_store.set_warn_expiry(5, bad, by=7)
    await settings_store.set_mod_log_channel(6, 1, by=7)
    other = await settings_store.get(6)
    assert other is not None and other.warn_expiry_days == 90
