"""Alembic environment (async). Takes a PostgreSQL advisory lock so concurrent app instances
starting at the same time never apply a migration twice."""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

import app.models  # noqa: F401 - registers every table on Base.metadata
from app.core.config import get_settings
from app.core.db import Base, normalize_database_url

config = context.config
if config.config_file_name is not None and config.attributes.get("configure_logging", True):
    fileConfig(config.config_file_name)

target_metadata = Base.metadata
MIGRATION_LOCK_ID = 73_400_001


async def _database_url() -> str:
    url = config.attributes.get("database_url") or get_settings().database_url
    if url:
        return str(url)
    # Local CLI use (`uv run alembic ...`) without DATABASE_URL: use the embedded server.
    from app.core.embedded_pg import ensure_database, start_embedded_postgres
    from app.main import EMBEDDED_DATABASE

    admin_uri = start_embedded_postgres(get_settings().embedded_pg_dir)
    return await ensure_database(admin_uri, EMBEDDED_DATABASE)


def run_migrations_offline() -> None:
    url, _ = normalize_database_url(asyncio.run(_database_url()))
    context.configure(url=url, target_metadata=target_metadata, literal_binds=True, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


def _run(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    url, connect_args = normalize_database_url(await _database_url())
    engine = create_async_engine(url, poolclass=pool.NullPool, connect_args=connect_args)
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT pg_advisory_lock(:id)"), {"id": MIGRATION_LOCK_ID})
            await connection.commit()
            try:
                await connection.run_sync(_run)
            finally:
                await connection.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": MIGRATION_LOCK_ID})
                await connection.commit()
    finally:
        await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
