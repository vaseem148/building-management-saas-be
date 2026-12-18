"""Liveness/readiness and Prometheus metrics."""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy import text

from app import __version__
from app.core.deps import AppServices

router = APIRouter(tags=["system"])


@router.get("/api/health")
async def health(services: AppServices) -> JSONResponse:
    """Readiness: database reachable and migrated, plus the state of jobs, realtime, AI and embeddings."""
    body: dict[str, Any] = {
        "status": "ok",
        "version": __version__,
        "env": services.settings.env,
        "uptimeSeconds": round(time.time() - services.started_at),
    }
    try:
        started = time.perf_counter()
        async with services.db.system_session() as session:
            revision = await session.scalar(text("SELECT version_num FROM alembic_version"))
            job_rows = (await session.execute(text("SELECT status, count(*) FROM jobs GROUP BY status"))).all()
        body["database"] = {
            "ok": True,
            "latencyMs": round((time.perf_counter() - started) * 1000, 1),
            "migration": revision,
        }
        jobs = {status: int(count) for status, count in job_rows}
        body["jobs"] = {
            "running": services.jobs is not None and services.jobs.running,
            "queued": jobs.get("queued", 0),
            "failed": jobs.get("dead", 0),
        }
    except Exception as exc:  # noqa: BLE001 - report, don't crash the probe
        body["status"] = "degraded"
        body["database"] = {"ok": False, "error": type(exc).__name__}
    body["realtime"] = {
        "listening": services.listener is not None and services.listener.listening,
        "connections": services.hub.size,
    }
    body["ai"] = services.triage.status
    body["embeddings"] = {
        "provider": services.settings.embeddings_provider,
        "model": services.embedder.model_name,
        "ready": services.embedder.ready,
    }
    return JSONResponse(body, status_code=200 if body["status"] == "ok" else 503)


@router.get("/metrics", include_in_schema=False)
async def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
