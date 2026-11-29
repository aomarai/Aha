"""Deleting data once it is no longer necessary (Developer Terms 5b), as a daily sweep (#224).

Some rows expire on a clock rather than on an event: a counter older than a week, a moderation
case past its server's retention, a profile unused for two years. Each such store gives
:class:`RetentionSweep` a ``sweep(limit)`` that deletes at most ``limit`` expired rows and returns
how many. The sweep calls it in bounded batches until nothing is left (or a budget runs out),
counts what it removed per table, and schedules the next run.

The job is a singleton owned by no user or server (:meth:`aha.jobstore.JobStore.enqueue_singleton`),
so any pod may run it and exactly one row exists. Deleting is idempotent, so the at-least-once
delivery of :mod:`aha.scheduler` is harmless.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Protocol

from aha.jobstore import Job

__all__ = [
    "BATCH",
    "KIND",
    "MAX_BATCHES",
    "SWEEP_INTERVAL",
    "RetentionSweep",
    "Sweepable",
]

log = logging.getLogger(__name__)

#: ``scheduled_jobs.kind`` of the daily sweep.
KIND = "retention_sweep"

#: Rows deleted per statement, so one pass never holds long locks.
BATCH = 1000

#: Statements per table per run; a backlog bigger than ``BATCH * MAX_BATCHES`` is finished the next
#: day (and the metric shows it).
MAX_BATCHES = 100

#: Time between runs.
SWEEP_INTERVAL = timedelta(days=1)


class Sweepable(Protocol):
    """A store that can delete its own expired rows."""

    async def sweep(self, limit: int) -> int:
        """Delete at most ``limit`` expired rows; return how many."""


class _Queue(Protocol):
    async def enqueue_singleton(
        self, kind: str, run_at: datetime, *, excluding: int | None = None
    ) -> int | None:
        """Add a job of ``kind`` unless another live one exists."""


class RetentionSweep:
    """Runs every registered store's sweep and keeps the daily job alive."""

    def __init__(
        self,
        queue: _Queue,
        sweepers: Mapping[str, Sweepable],
        on_deleted: Callable[[str, int], None] | None = None,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._queue = queue
        #: Table name to the store that sweeps it.
        self.sweepers = dict(sweepers)
        self._on_deleted = on_deleted
        self._clock = clock

    async def ensure_scheduled(self) -> None:
        """Make sure a sweep is queued (every pod may call this at startup)."""
        await self._queue.enqueue_singleton(KIND, self._clock())

    async def run(self, job: Job) -> None:
        """Handler for the ``retention_sweep`` job."""
        # Queue the successor first: if a store fails below, the job is retried (at-least-once)
        # and the successor must already exist, or a failing store would end the daily sweep.
        await self._queue.enqueue_singleton(KIND, self._clock() + SWEEP_INTERVAL, excluding=job.id)
        failed: list[str] = []
        for table, store in sorted(self.sweepers.items()):
            try:
                deleted = await self._sweep_table(table, store)
            except Exception:
                log.exception("Retention sweep of %s failed", table)
                failed.append(table)
                continue
            if deleted:
                log.info("Retention sweep deleted %d rows from %s", deleted, table)
        if failed:
            raise RuntimeError(f"retention sweep failed for {', '.join(failed)}")

    async def _sweep_table(self, table: str, store: Sweepable) -> int:
        total = 0
        for _ in range(MAX_BATCHES):
            deleted = await store.sweep(BATCH)
            total += deleted
            if self._on_deleted is not None and deleted:
                self._on_deleted(table, deleted)
            if deleted < BATCH:
                break
        return total
