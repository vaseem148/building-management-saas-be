"""A PostgreSQL-backed job queue (no Redis).

* `enqueue()` inserts into `jobs` inside the caller's transaction, so a job exists if and only if
  the business change that produced it committed (a transactional outbox).
* Workers claim jobs with `FOR UPDATE SKIP LOCKED`: any number of workers on any number of API
  instances can poll the same table without ever taking the same job.
* Failures retry with exponential backoff and jitter; after `max_attempts` a job is parked as
  `dead` for inspection. A reaper re-queues jobs whose worker died mid-run.
* `NOTIFY binaya_jobs` wakes idle workers immediately; polling is only the fallback.
* The scheduler enqueues periodic jobs with a time-bucketed dedupe key, so with N instances each
  tick still runs exactly once.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import random
import socket
import traceback
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import BigInteger, Identity, Index, SmallInteger, String, Text, func, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, Database
from app.core.logging import get_logger
from app.core.metrics import JOBS_PROCESSED

log = get_logger(__name__)

JOBS_CHANNEL = "binaya_jobs"


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        Index("ix_jobs_ready", "status", "run_at"),
        Index("uq_jobs_dedupe_key", "dedupe_key", unique=True, postgresql_where=text("dedupe_key IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    kind: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict[str, Any]] = mapped_column(default=dict)
    status: Mapped[str] = mapped_column(String(16), default="queued")
    attempts: Mapped[int] = mapped_column(SmallInteger, default=0)
    max_attempts: Mapped[int] = mapped_column(SmallInteger, default=5)
    run_at: Mapped[datetime] = mapped_column(server_default=func.now())
    locked_at: Mapped[datetime | None]
    locked_by: Mapped[str | None] = mapped_column(String(80))
    last_error: Mapped[str | None] = mapped_column(Text)
    dedupe_key: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    finished_at: Mapped[datetime | None]


async def enqueue(
    session: AsyncSession,
    kind: str,
    payload: dict[str, Any] | None = None,
    *,
    run_at: datetime | None = None,
    dedupe_key: str | None = None,
    max_attempts: int = 5,
) -> None:
    """Adds a job in the current transaction. Duplicate `dedupe_key`s are ignored."""
    values: dict[str, Any] = {
        "kind": kind,
        "payload": payload or {},
        "max_attempts": max_attempts,
        "dedupe_key": dedupe_key,
    }
    if run_at is not None:
        values["run_at"] = run_at
    # inline(): no RETURNING id. Tenant transactions may INSERT jobs but must not read them back.
    stmt = insert(Job).values(**values).inline()
    if dedupe_key is not None:
        stmt = stmt.on_conflict_do_nothing(index_elements=["dedupe_key"], index_where=text("dedupe_key IS NOT NULL"))
    await session.execute(stmt)
    await session.execute(text("SELECT pg_notify(:channel, :kind)"), {"channel": JOBS_CHANNEL, "kind": kind})


@dataclass(slots=True)
class ClaimedJob:
    id: int
    kind: str
    payload: dict[str, Any]
    attempts: int
    max_attempts: int


JobHandler = Callable[[dict[str, Any]], Awaitable[None]]

_CLAIM_SQL = text(
    """
    UPDATE jobs
       SET status = 'running', attempts = attempts + 1, locked_at = now(), locked_by = :worker
     WHERE id = (
           SELECT id FROM jobs
            WHERE status = 'queued' AND run_at <= now()
            ORDER BY run_at, id
            LIMIT 1
            FOR UPDATE SKIP LOCKED)
    RETURNING id, kind, payload, attempts, max_attempts
    """
)


def backoff_delay(attempts: int, *, base: float = 5.0, cap: float = 600.0) -> float:
    """Exponential backoff with full jitter: random(0.5, 1.0) x min(cap, base x 2^(n-1))."""
    ceiling = min(cap, base * (2 ** max(attempts - 1, 0)))
    return ceiling * random.uniform(0.5, 1.0)  # noqa: S311 - jitter, not crypto


@dataclass
class PeriodicTask:
    kind: str
    every_seconds: int


@dataclass
class JobRunner:
    db: Database
    handlers: dict[str, JobHandler]
    workers: int = 2
    poll_seconds: float = 2.0
    periodic: list[PeriodicTask] = field(default_factory=list)
    stale_after: timedelta = timedelta(minutes=5)
    _wake: asyncio.Event = field(default_factory=asyncio.Event)
    _tasks: list[asyncio.Task[None]] = field(default_factory=list)
    _worker_id: str = field(default_factory=lambda: f"{socket.gethostname()}:{os.getpid()}")

    def wake(self) -> None:
        self._wake.set()

    @property
    def running(self) -> bool:
        return any(not task.done() for task in self._tasks)

    async def start(self, *, scheduler: bool = True) -> None:
        for index in range(self.workers):
            self._tasks.append(asyncio.create_task(self._worker_loop(index), name=f"job-worker-{index}"))
        self._tasks.append(asyncio.create_task(self._reaper_loop(), name="job-reaper"))
        if scheduler and self.periodic:
            self._tasks.append(asyncio.create_task(self._scheduler_loop(), name="job-scheduler"))
        log.info("jobs_started", workers=self.workers, periodic=[p.kind for p in self.periodic])

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    async def claim(self, worker: str) -> ClaimedJob | None:
        async with self.db.system_session() as session:
            row = (await session.execute(_CLAIM_SQL, {"worker": worker})).mappings().first()
            await session.commit()
        if row is None:
            return None
        return ClaimedJob(
            id=row["id"],
            kind=row["kind"],
            payload=dict(row["payload"] or {}),
            attempts=row["attempts"],
            max_attempts=row["max_attempts"],
        )

    async def run_once(self, worker: str | None = None) -> bool:
        """Claims and runs one ready job. Returns False when the queue had nothing ready."""
        job = await self.claim(worker or self._worker_id)
        if job is None:
            return False
        await self._execute(job)
        return True

    async def drain(self, max_jobs: int = 500) -> int:
        """Runs ready jobs until none are left (tests and scripts)."""
        count = 0
        while count < max_jobs and await self.run_once("drain"):
            count += 1
        return count

    async def _execute(self, job: ClaimedJob) -> None:
        handler = self.handlers.get(job.kind)
        try:
            if handler is None:
                raise LookupError(f"No handler registered for job kind {job.kind!r}")
            await handler(job.payload)
        except Exception as exc:  # noqa: BLE001 - any failure is retried / parked
            await self._fail(job, exc)
            return
        async with self.db.system_session() as session:
            await session.execute(
                text("UPDATE jobs SET status = 'done', finished_at = now(), last_error = NULL WHERE id = :id"),
                {"id": job.id},
            )
            await session.commit()
        JOBS_PROCESSED.labels(kind=job.kind, outcome="done").inc()

    async def _fail(self, job: ClaimedJob, exc: Exception) -> None:
        error = "".join(traceback.format_exception_only(type(exc), exc)).strip()[:2000]
        dead = job.attempts >= job.max_attempts
        delay = backoff_delay(job.attempts)
        async with self.db.system_session() as session:
            await session.execute(
                text(
                    "UPDATE jobs SET status = :status, last_error = :error, locked_at = NULL,"
                    " locked_by = NULL, run_at = now() + make_interval(secs => :delay),"
                    " finished_at = CASE WHEN :dead THEN now() END WHERE id = :id"
                ),
                {"status": "dead" if dead else "queued", "error": error, "delay": delay, "dead": dead, "id": job.id},
            )
            await session.commit()
        JOBS_PROCESSED.labels(kind=job.kind, outcome="dead" if dead else "retry").inc()
        log.warning("job_failed", kind=job.kind, job_id=job.id, attempts=job.attempts, dead=dead, error=error)

    async def _worker_loop(self, index: int) -> None:
        worker = f"{self._worker_id}#{index}"
        while True:
            try:
                ran = await self.run_once(worker)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("job_worker_error", worker=worker)
                ran = False
                await asyncio.sleep(self.poll_seconds)
            if not ran:
                self._wake.clear()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), timeout=self.poll_seconds)

    async def _reaper_loop(self) -> None:
        while True:
            await asyncio.sleep(60)
            try:
                async with self.db.system_session() as session:
                    result = await session.execute(
                        text(
                            "UPDATE jobs SET status = 'queued', locked_at = NULL, locked_by = NULL"
                            " WHERE status = 'running' AND locked_at < now() - make_interval(secs => :stale)"
                        ),
                        {"stale": self.stale_after.total_seconds()},
                    )
                    await session.commit()
                if getattr(result, "rowcount", 0):
                    log.warning("jobs_requeued_stale", count=getattr(result, "rowcount", 0))
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("job_reaper_error")

    async def tick(self, now: datetime | None = None) -> None:
        """Enqueues every periodic task whose current time bucket has not been enqueued yet."""
        moment = now or datetime.now(UTC)
        async with self.db.system_session() as session:
            for task in self.periodic:
                bucket = int(moment.timestamp()) // task.every_seconds
                await enqueue(session, task.kind, {}, dedupe_key=f"{task.kind}:{bucket}", max_attempts=3)
            await session.commit()

    async def _scheduler_loop(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("job_scheduler_error")
            await asyncio.sleep(15)
