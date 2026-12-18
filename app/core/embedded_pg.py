"""Zero-setup local PostgreSQL for development and tests.

When DATABASE_URL is not set, the API starts a real PostgreSQL 16 server from a data directory
(`.pgdata/`, gitignored) using the `pgserver` package. pgserver is a *dev* dependency and is
imported lazily, so production installs (`uv sync --no-dev`) never need it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import asyncpg

from app.core.logging import get_logger

log = get_logger(__name__)

_servers: dict[Path, Any] = {}


def start_embedded_postgres(data_dir: str | Path) -> str:
    """Starts (or attaches to) the embedded server and returns a superuser URI to `postgres`."""
    try:
        import pgserver
    except ImportError as exc:  # pragma: no cover - only hit in a --no-dev install
        raise RuntimeError(
            "DATABASE_URL is not set and the embedded PostgreSQL (pgserver) is not installed. "
            "Set DATABASE_URL, or install dev dependencies with `uv sync`."
        ) from exc

    path = Path(data_dir).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    server = _servers.get(path)
    if server is None:
        log.info("embedded_postgres_starting", data_dir=str(path))
        _prune_stale_handles(path)
        server = pgserver.get_server(str(path), cleanup_mode="stop")  # type: ignore[attr-defined]
        _servers[path] = server
    uri: str = server.get_uri()
    return uri


def _prune_stale_handles(path: Path) -> None:
    """pgserver stops PostgreSQL when the last process using it exits. A process that was killed
    never deregisters, so its PID would keep the server alive forever: drop PIDs that are gone."""
    handles = path / ".handle_pids.json"
    if not handles.exists():
        return
    try:
        import psutil

        pids = json.loads(handles.read_text())
        alive = [pid for pid in pids if psutil.pid_exists(pid)]
        if alive != pids:
            handles.write_text(json.dumps(alive))
    except (OSError, ValueError, TypeError):
        return


async def ensure_database(admin_uri: str, database: str) -> str:
    """Creates `database` on the embedded server if needed and returns its URI."""
    conn = await asyncpg.connect(admin_uri)
    try:
        exists = await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", database)
        if not exists:
            await conn.execute(f'CREATE DATABASE "{database}"')
    finally:
        await conn.close()
    base, _, _ = admin_uri.rpartition("/")
    return f"{base}/{database}"


async def drop_database(admin_uri: str, database: str) -> None:
    conn = await asyncpg.connect(admin_uri)
    try:
        await conn.execute(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
    finally:
        await conn.close()
