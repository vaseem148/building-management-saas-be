"""Database engine, declarative base and the two kinds of sessions the app uses.

Tenant isolation is enforced by PostgreSQL row-level security, not by WHERE clauses:

* `tenant_session(principal)` runs every transaction as the `binaya_app` role with the caller's
  org, user, role and tower scope written into transaction-local settings. RLS policies read them.
* `system_session()` runs as `binaya_system` (policies allow everything) and is reserved for code
  that is not acting for one tenant: login lookups, background jobs, the public pass page, seeding
  and the platform super-admin.

Both use `SET LOCAL`, applied in an `after_begin` hook, so the context is present for every
transaction the session opens (including the next one after a commit) and disappears at COMMIT or
ROLLBACK: a pooled connection can never carry one tenant's context into another request.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, MetaData, event, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import URL, Connection, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Session, SessionTransaction
from sqlalchemy.types import Uuid

from app.core.tenancy import Principal

APP_ROLE = "binaya_app"
SYSTEM_ROLE = "binaya_system"

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)
    type_annotation_map = {  # noqa: RUF012 - SQLAlchemy reads this class attribute
        uuid.UUID: Uuid(as_uuid=True),
        datetime: DateTime(timezone=True),
        dict[str, Any]: JSONB,
    }


_SSL_MODES_REQUIRING_TLS = {"require", "verify-ca", "verify-full", "prefer"}


def normalize_database_url(raw: str) -> tuple[URL, dict[str, Any]]:
    """Turns a libpq-style URL (Neon, Render, CI) into an asyncpg SQLAlchemy URL + connect args.

    asyncpg does not understand libpq query options such as `sslmode` or `channel_binding`, so
    they are translated (sslmode -> ssl) or dropped.
    """
    url = make_url(raw.replace("postgres://", "postgresql://", 1))
    url = url.set(drivername="postgresql+asyncpg")
    query = dict(url.query)
    connect_args: dict[str, Any] = {}
    sslmode = query.pop("sslmode", None)
    if isinstance(sslmode, str) and sslmode in _SSL_MODES_REQUIRING_TLS:
        connect_args["ssl"] = "require" if sslmode == "prefer" else sslmode
    for unsupported in ("channel_binding", "options", "target_session_attrs"):
        query.pop(unsupported, None)
    return url.set(query=query), connect_args


def asyncpg_connect_kwargs(raw: str) -> dict[str, Any]:
    """Keyword arguments for a raw `asyncpg.connect` (used by the LISTEN connection)."""
    url, connect_args = normalize_database_url(raw)
    kwargs: dict[str, Any] = {
        "host": url.host,
        "port": url.port or 5432,
        "user": url.username,
        "password": url.password,
        "database": url.database,
    }
    kwargs.update(connect_args)
    return kwargs


class Database:
    """Holds the engine and session factory for the running app (one per process)."""

    def __init__(self, raw_url: str, *, pool_size: int = 5, max_overflow: int = 5) -> None:
        self.raw_url = raw_url
        url, connect_args = normalize_database_url(raw_url)
        self.engine: AsyncEngine = create_async_engine(
            url,
            connect_args=connect_args,
            pool_size=pool_size,
            max_overflow=max_overflow,
            pool_pre_ping=True,
            pool_recycle=1800,
        )
        self.sessionmaker = async_sessionmaker(self.engine, expire_on_commit=False)

    async def dispose(self) -> None:
        await self.engine.dispose()

    @asynccontextmanager
    async def tenant_session(self, principal: Principal) -> AsyncIterator[AsyncSession]:
        async with self.sessionmaker() as session:
            bind_tenant_context(session, principal)
            yield session

    @asynccontextmanager
    async def system_session(self) -> AsyncIterator[AsyncSession]:
        async with self.sessionmaker() as session:
            bind_role(session, SYSTEM_ROLE)
            yield session


def tenant_settings(principal: Principal) -> dict[str, str]:
    return {
        "org": str(principal.org_id) if principal.org_id else "",
        "user": str(principal.user_id),
        "role": principal.role.value,
        "towers": principal.tower_scope,
    }


def bind_tenant_context(session: AsyncSession, principal: Principal) -> None:
    values = tenant_settings(principal)

    @event.listens_for(session.sync_session, "after_begin")
    def _apply(_session: Session, _tx: SessionTransaction, connection: Connection) -> None:
        connection.exec_driver_sql(f"SET LOCAL ROLE {APP_ROLE}")
        connection.execute(
            text(
                "SELECT set_config('app.org_id', :org, true), set_config('app.user_id', :user, true),"
                " set_config('app.role', :role, true), set_config('app.tower_scope', :towers, true)"
            ),
            values,
        )


def bind_role(session: AsyncSession, role: str) -> None:
    @event.listens_for(session.sync_session, "after_begin")
    def _apply(_session: Session, _tx: SessionTransaction, connection: Connection) -> None:
        connection.exec_driver_sql(f"SET LOCAL ROLE {role}")


_database: Database | None = None


def set_database(database: Database | None) -> None:
    global _database  # noqa: PLW0603 - process-wide singleton set in the app lifespan
    _database = database


def get_database() -> Database:
    if _database is None:
        raise RuntimeError("Database is not initialised (app lifespan has not run)")
    return _database
