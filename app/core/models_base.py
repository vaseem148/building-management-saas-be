"""Shared column helpers for the ORM models."""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Enum, ForeignKey, func, text
from sqlalchemy.orm import Mapped, mapped_column


def uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()"))


def org_fk() -> Mapped[uuid.UUID]:
    """Every tenant table carries org_id: it is what the RLS policies compare against."""
    return mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), index=True)


def created_at_col() -> Mapped[datetime]:
    return mapped_column(server_default=func.now())


def str_enum(enum_cls: type[enum.StrEnum], name: str) -> Any:
    """VARCHAR + CHECK constraint storing the enum *values* (not a native PG enum: easier to evolve)."""
    return Enum(
        enum_cls,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=32,
        values_callable=lambda members: [member.value for member in members],
        validate_strings=True,
    )
