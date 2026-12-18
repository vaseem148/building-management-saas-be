"""Runs Alembic migrations programmatically (used at startup and by the test suite)."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config

ROOT = Path(__file__).resolve().parents[2]


def alembic_config(database_url: str) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.attributes["database_url"] = database_url
    config.attributes["configure_logging"] = False
    return config


def run_migrations(database_url: str) -> None:
    """Upgrades to head. Alembic's env.py takes a PostgreSQL advisory lock, so several instances
    starting at once apply each migration exactly once. Blocking: call it via asyncio.to_thread."""
    command.upgrade(alembic_config(database_url), "head")
