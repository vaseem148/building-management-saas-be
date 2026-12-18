"""Application factory and lifespan: database, migrations, seed data, jobs and real-time fan-out."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from functools import partial
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app import __version__
from app.ai.embeddings import HashEmbedder, build_embedder
from app.ai.triage import TriageService
from app.core.config import Settings, get_settings
from app.core.db import Database
from app.core.embedded_pg import ensure_database, start_embedded_postgres
from app.core.errors import install_error_handlers
from app.core.jobs import JOBS_CHANNEL, JobHandler, JobRunner, PeriodicTask, enqueue
from app.core.logging import configure_logging, get_logger
from app.core.middleware import RequestContextMiddleware
from app.core.migrate import run_migrations
from app.core.realtime import EVENTS_CHANNEL, Hub, PgListener
from app.core.services import Services, set_services
from app.modules.auth.router import realtime_router
from app.modules.auth.router import router as auth_router
from app.modules.dashboard.router import router as dashboard_router
from app.modules.notices.router import router as notices_router
from app.modules.orgs.router import billing_router
from app.modules.orgs.router import router as admin_router
from app.modules.passes import service as passes_service
from app.modules.passes.router import blacklist_router, gate_router, public_router, walk_ins_router
from app.modules.passes.router import router as passes_router
from app.modules.passes.signing import derive_signing_key
from app.modules.property.router import router as property_router
from app.modules.realtime.router import router as ws_router
from app.modules.system.jobs import cleanup_job
from app.modules.system.router import router as system_router
from app.modules.tickets import service as tickets_service
from app.modules.tickets.router import attachments_router
from app.modules.tickets.router import router as tickets_router
from app.seed import seed_if_empty

log = get_logger(__name__)

EMBEDDED_DATABASE = "binaya"

PERIODIC_TASKS = [
    PeriodicTask("sla.scan", every_seconds=60),
    PeriodicTask("walkins.expire", every_seconds=60),
    PeriodicTask("passes.expire", every_seconds=300),
    PeriodicTask("embeddings.backfill", every_seconds=600),
    PeriodicTask("tickets.auto_close", every_seconds=3600),
    PeriodicTask("maintenance.cleanup", every_seconds=3600),
]

ServiceJob = Callable[[Services, dict[str, Any]], Awaitable[None]]


def job_handlers(services: Services) -> dict[str, JobHandler]:
    registry: dict[str, ServiceJob] = {
        "ticket.auto_assign": tickets_service.auto_assign_job,
        "sla.scan": tickets_service.sla_scan_job,
        "notify.escalation": tickets_service.escalation_email_job,
        "tickets.auto_close": tickets_service.auto_close_job,
        "embeddings.backfill": tickets_service.embeddings_backfill_job,
        "passes.expire": passes_service.expire_passes_job,
        "walkins.expire": passes_service.expire_walk_ins_job,
        "maintenance.cleanup": cleanup_job,
    }
    return {kind: partial(handler, services) for kind, handler in registry.items()}


async def resolve_database_url(settings: Settings) -> str:
    if settings.database_url:
        return settings.database_url
    admin_uri = await asyncio.to_thread(start_embedded_postgres, settings.embedded_pg_dir)
    return await ensure_database(admin_uri, EMBEDDED_DATABASE)


async def _warm_up_embeddings(services: Services) -> None:
    """Loads the embedding model off the startup path; falls back to hashing if it cannot load."""
    try:
        await services.embedder.warm_up()
    except Exception as exc:  # noqa: BLE001 - e.g. no network for the first model download
        log.warning("embeddings_fallback_hash", error=str(exc), model=services.embedder.model_name)
        services.embedder = HashEmbedder()
    async with services.db.system_session() as session:
        await enqueue(session, "embeddings.backfill", {}, dedupe_key=f"embeddings.backfill:boot:{services.started_at}")
        await session.commit()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings
    configure_logging(settings.log_level, settings.json_logs)
    database_url = await resolve_database_url(settings)
    if settings.run_migrations_on_startup:
        await asyncio.to_thread(run_migrations, database_url)
        log.info("migrations_applied")

    db = Database(database_url, pool_size=settings.db_pool_size, max_overflow=settings.db_max_overflow)
    services = Services(
        settings=settings,
        db=db,
        triage=TriageService(settings),
        embedder=build_embedder(settings.embeddings_provider, settings.embeddings_model, settings.embeddings_cache_dir),
        signing_key=derive_signing_key(settings.pass_signing_secret),
        hub=Hub(),
    )
    services.auth_limiter.limit = settings.rate_limit_auth_per_minute
    services.ai_limiter.limit = settings.rate_limit_ai_per_minute
    set_services(services)

    if settings.seed_on_startup:
        await seed_if_empty(services)

    runner = JobRunner(
        db=db,
        handlers=job_handlers(services),
        workers=settings.job_workers,
        poll_seconds=settings.job_poll_seconds,
        periodic=PERIODIC_TASKS,
    )
    services.jobs = runner
    if settings.realtime_enabled:
        services.listener = PgListener(
            database_url,
            {EVENTS_CHANNEL: services.hub.dispatch_raw, JOBS_CHANNEL: lambda _payload: runner.wake()},
        )
        await services.listener.start()
    if settings.jobs_enabled:
        await runner.start(scheduler=settings.scheduler_enabled)
    warm_up = asyncio.create_task(_warm_up_embeddings(services), name="embeddings-warm-up")
    log.info("api_ready", version=__version__, env=settings.env, port=settings.port)
    try:
        yield
    finally:
        warm_up.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await warm_up
        await runner.stop()
        if services.listener is not None:
            await services.listener.stop()
        await db.dispose()
        set_services(None)
        log.info("api_stopped")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    app = FastAPI(
        title="Binaya API",
        version=__version__,
        summary="Multi-tenant building management: AI-triaged maintenance, signed visitor passes, "
        "offline-first gate, predictive maintenance.",
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
        lifespan=lifespan,
    )
    app.state.settings = settings
    install_error_handlers(app)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.web_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
        expose_headers=["X-Request-ID", "Retry-After"],
        max_age=600,
    )
    app.add_middleware(RequestContextMiddleware)
    for router in (
        system_router,
        auth_router,
        realtime_router,
        ws_router,
        tickets_router,
        attachments_router,
        passes_router,
        public_router,
        gate_router,
        walk_ins_router,
        blacklist_router,
        notices_router,
        property_router,
        dashboard_router,
        admin_router,
        billing_router,
    ):
        app.include_router(router)
    return app


app = create_app()
