"""Housekeeping job: removes expired single-use credentials and old finished jobs."""

from __future__ import annotations

from typing import Any

from sqlalchemy import text

from app.core.logging import get_logger
from app.core.services import Services

log = get_logger(__name__)


async def cleanup_job(services: Services, _payload: dict[str, Any]) -> None:
    async with services.db.system_session() as session:
        tickets = await session.execute(text("DELETE FROM ws_tickets WHERE expires_at < now() - interval '1 hour'"))
        tokens = await session.execute(text("DELETE FROM refresh_tokens WHERE expires_at < now() - interval '1 day'"))
        jobs = await session.execute(
            text("DELETE FROM jobs WHERE status IN ('done', 'dead') AND finished_at < now() - interval '7 days'")
        )
        await session.commit()
    log.info(
        "cleanup_done",
        ws_tickets=getattr(tickets, "rowcount", 0),
        refresh_tokens=getattr(tokens, "rowcount", 0),
        jobs=getattr(jobs, "rowcount", 0),
    )
