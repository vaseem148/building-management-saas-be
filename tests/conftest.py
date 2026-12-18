"""Test harness: one real PostgreSQL database per test session, the real app, the real seed.

* Locally the database lives on the embedded server (pgserver, `.pgdata/`) as a separate
  `binaya_test` database that is dropped and recreated for every run.
* In CI `TEST_DATABASE_URL` points at a throwaway `pgvector/pgvector:pg16` service.

The app runs in-process through its own lifespan (migrations, seed, LISTEN/NOTIFY listener), so
the tests exercise exactly what production runs. Background workers are off: tests drain the
job queue explicitly, which keeps them deterministic. No test opens a network port.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Awaitable, Callable

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from app.core.config import Settings
from app.core.embedded_pg import drop_database, ensure_database, start_embedded_postgres
from app.core.services import Services, get_services
from app.core.tenancy import Principal
from app.main import create_app, lifespan
from app.modules.auth.models import User
from app.modules.auth.service import build_principal

TEST_DATABASE = "binaya_test"
PASSWORD = "Demo@123"
WEB_ORIGIN = "http://localhost:3003"


@pytest.fixture(scope="session")
async def database_url() -> AsyncIterator[str]:
    configured = os.environ.get("TEST_DATABASE_URL")
    if configured:
        yield configured
        return
    admin_uri = await asyncio.to_thread(start_embedded_postgres, os.environ.get("TEST_PG_DIR", ".pgdata"))
    await drop_database(admin_uri, TEST_DATABASE)
    yield await ensure_database(admin_uri, TEST_DATABASE)
    await drop_database(admin_uri, TEST_DATABASE)


@pytest.fixture(scope="session")
async def app(database_url: str) -> AsyncIterator[FastAPI]:
    settings = Settings(
        env="test",
        database_url=database_url,
        log_level="WARNING",
        web_origin=WEB_ORIGIN,
        ai_triage_enabled=False,
        embeddings_provider="hash",
        jobs_enabled=False,
        scheduler_enabled=False,
        realtime_enabled=True,
        refresh_reuse_grace_seconds=0,
        rate_limit_auth_per_minute=10_000,
        rate_limit_ai_per_minute=10_000,
    )
    application = create_app(settings)
    async with lifespan(application):
        yield application


@pytest.fixture(scope="session")
async def services(app: FastAPI) -> Services:
    return get_services()


@pytest.fixture(scope="session")
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as http:
        yield http


@pytest.fixture
async def fresh_client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    """A client with its own cookie jar (refresh-token tests)."""
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as http:
        yield http


_tokens: dict[str, dict[str, str]] = {}


@pytest.fixture(scope="session")
async def auth(client: httpx.AsyncClient) -> Callable[[str], Awaitable[dict[str, str]]]:
    """`await auth("manager")` -> Authorization header for manager@binaya.demo (cached)."""

    async def headers_for(who: str) -> dict[str, str]:
        if who not in _tokens:
            response = await client.post("/api/auth/login", json={"email": f"{who}@binaya.demo", "password": PASSWORD})
            assert response.status_code == 200, response.text
            _tokens[who] = {"Authorization": f"Bearer {response.json()['accessToken']}"}
        return _tokens[who]

    return headers_for


@pytest.fixture(scope="session")
async def principal_of(services: Services) -> Callable[[str], Awaitable[Principal]]:
    async def load(who: str) -> Principal:
        async with services.db.system_session() as session:
            user = (await session.execute(select(User).where(User.email == f"{who}@binaya.demo"))).scalar_one()
            return await build_principal(session, user)

    return load
