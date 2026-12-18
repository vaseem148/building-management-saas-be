"""The Postgres job queue: transactional enqueue, dedupe, SKIP LOCKED claims, retries, dead letters."""

import asyncio
from typing import Any

from sqlalchemy import text

from app.core.jobs import JobRunner, backoff_delay, enqueue
from app.core.services import Services


async def _runner(services: Services, handlers: dict[str, Any]) -> JobRunner:
    assert services.jobs is not None
    await services.jobs.drain()  # leave nothing from other tests in the queue
    return JobRunner(db=services.db, handlers={**services.jobs.handlers, **handlers}, workers=1)


async def _job(services: Services, kind: str) -> dict[str, Any]:
    async with services.db.system_session() as session:
        row = (await session.execute(text("SELECT * FROM jobs WHERE kind = :k"), {"k": kind})).mappings().one()
    return dict(row)


async def test_dedupe_keys_collapse_duplicates(services: Services) -> None:
    async with services.db.system_session() as session:
        for _ in range(3):
            await enqueue(session, "test.dedupe", {"n": 1}, dedupe_key="test-dedupe-key")
        await session.commit()
        count = (await session.execute(text("SELECT count(*) FROM jobs WHERE kind = 'test.dedupe'"))).scalar_one()
    assert count == 1


async def test_rolled_back_transactions_enqueue_nothing(services: Services) -> None:
    async with services.db.system_session() as session:
        await enqueue(session, "test.rolled_back", {})
        await session.rollback()
        count = (await session.execute(text("SELECT count(*) FROM jobs WHERE kind = 'test.rolled_back'"))).scalar_one()
    assert count == 0


async def test_concurrent_workers_never_claim_the_same_job(services: Services) -> None:
    runner = await _runner(services, {})
    async with services.db.system_session() as session:
        for index in range(6):
            await enqueue(session, "test.claim", {"i": index})
        await session.commit()
    claims = await asyncio.gather(*[runner.claim(f"worker-{n}") for n in range(6)])
    ids = [job.id for job in claims if job is not None]
    assert len(ids) == len(set(ids)) == 6
    async with services.db.system_session() as session:
        await session.execute(text("UPDATE jobs SET status = 'done' WHERE kind = 'test.claim'"))
        await session.commit()


async def test_failures_retry_with_backoff_then_park(services: Services) -> None:
    calls: list[dict[str, Any]] = []

    async def flaky(payload: dict[str, Any]) -> None:
        calls.append(payload)
        raise RuntimeError("upstream unavailable")

    runner = await _runner(services, {"test.flaky": flaky})
    async with services.db.system_session() as session:
        await enqueue(session, "test.flaky", {"x": 1}, max_attempts=2)
        await session.commit()

    assert await runner.run_once()
    job = await _job(services, "test.flaky")
    assert (job["status"], job["attempts"]) == ("queued", 1)
    assert "upstream unavailable" in job["last_error"]

    async with services.db.system_session() as session:  # skip the backoff wait
        await session.execute(text("UPDATE jobs SET run_at = now() WHERE kind = 'test.flaky'"))
        await session.commit()
    assert await runner.run_once()
    job = await _job(services, "test.flaky")
    assert (job["status"], job["attempts"]) == ("dead", 2)
    assert len(calls) == 2


async def test_successful_jobs_are_marked_done(services: Services) -> None:
    seen: list[int] = []

    async def ok(payload: dict[str, Any]) -> None:
        seen.append(payload["n"])

    runner = await _runner(services, {"test.ok": ok})
    async with services.db.system_session() as session:
        await enqueue(session, "test.ok", {"n": 42})
        await session.commit()
    assert await runner.drain() >= 1
    assert seen == [42]
    assert (await _job(services, "test.ok"))["status"] == "done"


def test_backoff_is_exponential_with_jitter_and_capped() -> None:
    for attempt in range(1, 12):
        delay = backoff_delay(attempt)
        ceiling = min(600.0, 5.0 * 2 ** (attempt - 1))
        assert ceiling / 2 <= delay <= ceiling
