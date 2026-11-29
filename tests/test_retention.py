"""The daily retention sweep and its cog (#224)."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest

from aha.cogs import retention as retention_module
from aha.jobstore import Job
from aha.retention import BATCH, KIND, MAX_BATCHES, SWEEP_INTERVAL, RetentionSweep
from tests.helpers import Named

NOW = datetime(2030, 1, 1, tzinfo=UTC)


class FakeQueue:
    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[tuple[str, datetime, int | None]] = []
        self.fail = fail

    async def enqueue_singleton(
        self, kind: str, run_at: datetime, *, excluding: int | None = None
    ) -> int | None:
        if self.fail:
            raise RuntimeError("database down")
        self.calls.append((kind, run_at, excluding))
        return 1


class FakeStore:
    """Deletes ``rows`` rows in batches, as a real store would."""

    def __init__(self, rows: int = 0, *, fail: bool = False) -> None:
        self.rows = rows
        self.fail = fail
        self.limits: list[int] = []

    async def sweep(self, limit: int) -> int:
        self.limits.append(limit)
        if self.fail:
            raise RuntimeError("boom")
        taken = min(limit, self.rows)
        self.rows -= taken
        return taken


def _job(job_id: int = 7) -> Job:
    return Job(job_id, KIND, NOW, None, None, {}, 1)


def _sweep(
    stores: dict[str, FakeStore], queue: FakeQueue | None = None
) -> tuple[RetentionSweep, FakeQueue, list[tuple[str, int]]]:
    queue = queue or FakeQueue()
    deleted: list[tuple[str, int]] = []
    sweep = RetentionSweep(
        queue,
        cast("Any", stores),
        lambda table, count: deleted.append((table, count)),
        clock=lambda: NOW,
    )
    return sweep, queue, deleted


def test_the_job_kind_and_interval_are_the_documented_ones() -> None:
    assert KIND == "retention_sweep"
    assert timedelta(days=1) == SWEEP_INTERVAL
    assert BATCH == 1000
    assert MAX_BATCHES == 100


def test_ensure_scheduled_queues_a_sweep_now_without_excluding_anything() -> None:
    sweep, queue, _ = _sweep({})

    asyncio.run(sweep.ensure_scheduled())

    assert queue.calls == [(KIND, NOW, None)]


def test_a_run_queues_tomorrows_sweep_excluding_its_own_row() -> None:
    sweep, queue, _ = _sweep({})

    asyncio.run(sweep.run(_job(7)))

    assert queue.calls == [(KIND, NOW + SWEEP_INTERVAL, 7)]


def test_a_run_deletes_in_batches_until_a_short_batch_and_counts_each_table() -> None:
    big, small = FakeStore(2500), FakeStore(3)
    sweep, _, deleted = _sweep({"b_big": big, "a_small": small})

    asyncio.run(sweep.run(_job()))

    assert big.limits == [BATCH, BATCH, BATCH]  # 1000, 1000, 500 (short: stop)
    assert small.limits == [BATCH]
    assert deleted == [("a_small", 3), ("b_big", 1000), ("b_big", 1000), ("b_big", 500)]


def test_a_full_batch_ends_the_loop_at_the_budget_not_forever() -> None:
    class Endless:
        calls = 0

        async def sweep(self, limit: int) -> int:
            Endless.calls += 1
            return limit

    sweep, _, deleted = _sweep({"t": cast("Any", Endless())})

    asyncio.run(sweep.run(_job()))

    assert Endless.calls == MAX_BATCHES
    assert sum(count for _, count in deleted) == MAX_BATCHES * BATCH


def test_a_table_with_nothing_to_delete_is_not_counted_or_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sweep, _, deleted = _sweep({"t": FakeStore(0)})

    with caplog.at_level(logging.INFO, logger="aha.retention"):
        asyncio.run(sweep.run(_job()))

    assert deleted == []
    assert caplog.records == []


def test_a_deletion_is_logged_with_its_table_and_count(caplog: pytest.LogCaptureFixture) -> None:
    sweep, _, _ = _sweep({"summarize_usage": FakeStore(4)})

    with caplog.at_level(logging.INFO, logger="aha.retention"):
        asyncio.run(sweep.run(_job()))

    assert [r.getMessage() for r in caplog.records] == [
        "Retention sweep deleted 4 rows from summarize_usage"
    ]


def test_one_failing_store_does_not_stop_the_others_and_fails_the_job_for_a_retry(
    caplog: pytest.LogCaptureFixture,
) -> None:
    broken, fine = FakeStore(5, fail=True), FakeStore(5)
    sweep, queue, deleted = _sweep({"a": broken, "b": fine})

    with (
        caplog.at_level(logging.ERROR, logger="aha.retention"),
        pytest.raises(RuntimeError) as caught,
    ):
        asyncio.run(sweep.run(_job()))

    assert str(caught.value) == "retention sweep failed for a"
    assert deleted == [("b", 5)]
    assert queue.calls == [(KIND, NOW + SWEEP_INTERVAL, 7)]  # tomorrow is queued before the work
    assert [r.getMessage() for r in caplog.records] == ["Retention sweep of a failed"]


def test_the_sweep_works_without_a_metrics_callback() -> None:
    sweep = RetentionSweep(FakeQueue(), cast("Any", {"t": FakeStore(1)}))

    asyncio.run(sweep.run(_job()))  # no error


def test_the_default_clock_is_timezone_aware() -> None:
    queue = FakeQueue()

    asyncio.run(RetentionSweep(queue, {}).ensure_scheduled())

    ((_, run_at, _),) = queue.calls
    assert run_at.tzinfo is UTC
    assert abs((datetime.now(UTC) - run_at).total_seconds()) < 5


# ---------------------------------------------------------------------------------------- cog


class FakeBot:
    def __init__(self, *, db: Any, scheduler: Any) -> None:
        self.db = db
        self.scheduler = scheduler
        self.cogs: list[Any] = []
        self.metrics = Named(retention_deleted=Named(labels=self._labels))
        self.counted: list[tuple[str, int]] = []

    def _labels(self, *, table: str) -> Any:
        return Named(inc=lambda count: self.counted.append((table, count)))

    async def add_cog(self, cog: Any) -> None:
        self.cogs.append(cog)


def test_setup_registers_the_handler_and_counts_deletions_in_the_metric() -> None:
    registered: list[tuple[str, Any]] = []
    scheduler = Named(register=lambda kind, handler: registered.append((kind, handler)))
    bot = FakeBot(db=Named(), scheduler=scheduler)

    asyncio.run(retention_module.setup(cast("Any", bot)))

    (cog,) = bot.cogs
    assert registered == [(KIND, cog.sweep.run)]
    assert set(cog.sweep.sweepers) == {
        "summarize_usage",
        "data_exports",
        "mod_cases",
        "mod_pending",
    }
    cog.sweep._on_deleted("summarize_usage", 3)
    assert bot.counted == [("summarize_usage", 3)]


def test_setup_without_a_database_or_a_scheduler_adds_nothing() -> None:
    no_db = FakeBot(db=None, scheduler=Named(register=lambda *_: None))
    no_scheduler = FakeBot(db=Named(), scheduler=None)

    asyncio.run(retention_module.setup(cast("Any", no_db)))
    asyncio.run(retention_module.setup(cast("Any", no_scheduler)))

    assert no_db.cogs == [] and no_scheduler.cogs == []


def test_the_sweepers_are_built_over_the_given_database() -> None:
    database = Named()

    stores = retention_module.sweepers(cast("Any", database))

    assert cast("Any", stores["summarize_usage"])._db is database


def test_on_ready_schedules_the_sweep() -> None:
    sweep, queue, _ = _sweep({})
    cog = retention_module.Retention(cast("Any", Named()), sweep)

    asyncio.run(cog.on_ready())

    assert queue.calls == [(KIND, NOW, None)]


def test_on_ready_survives_a_database_error(caplog: pytest.LogCaptureFixture) -> None:
    sweep, _, _ = _sweep({}, FakeQueue(fail=True))
    cog = retention_module.Retention(cast("Any", Named()), sweep)

    with caplog.at_level(logging.ERROR, logger="aha.cogs.retention"):
        asyncio.run(cog.on_ready())

    assert [r.getMessage() for r in caplog.records] == ["Could not schedule the retention sweep"]
