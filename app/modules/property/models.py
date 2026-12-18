"""Towers, units, who lives where, which staff cover which towers, and resident invites."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import Boolean, Float, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.core.models_base import created_at_col, org_fk, str_enum, uuid_pk


class UnitType(StrEnum):
    STUDIO = "studio"
    ONE_BED = "1br"
    TWO_BED = "2br"
    THREE_BED = "3br"
    PENTHOUSE = "penthouse"
    RETAIL = "retail"


class ResidentRelation(StrEnum):
    OWNER = "owner"
    TENANT = "tenant"


class Tower(Base):
    __tablename__ = "towers"

    id: Mapped[uuid.UUID] = uuid_pk()
    org_id: Mapped[uuid.UUID] = org_fk()
    name: Mapped[str] = mapped_column(String(120))
    name_ar: Mapped[str] = mapped_column(String(120))
    code: Mapped[str] = mapped_column(String(8))
    community: Mapped[str] = mapped_column(String(80))
    community_ar: Mapped[str] = mapped_column(String(80))
    floors: Mapped[int] = mapped_column(Integer)
    image_url: Mapped[str | None] = mapped_column(String(500))
    lat: Mapped[float] = mapped_column(Float)
    lng: Mapped[float] = mapped_column(Float)
    created_at: Mapped[datetime] = created_at_col()


class Unit(Base):
    __tablename__ = "units"
    __table_args__ = (UniqueConstraint("tower_id", "number"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    org_id: Mapped[uuid.UUID] = org_fk()
    tower_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("towers.id", ondelete="CASCADE"), index=True)
    number: Mapped[str] = mapped_column(String(12))
    floor: Mapped[int] = mapped_column(Integer)
    unit_type: Mapped[UnitType] = mapped_column(str_enum(UnitType, "unit_type"))
    size_sqft: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = created_at_col()


class UnitResident(Base):
    __tablename__ = "unit_residents"
    __table_args__ = (UniqueConstraint("unit_id", "user_id"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    org_id: Mapped[uuid.UUID] = org_fk()
    unit_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("units.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    relation: Mapped[ResidentRelation] = mapped_column(str_enum(ResidentRelation, "resident_relation"))
    is_primary: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = created_at_col()


class UserTower(Base):
    """Tower coverage for staff: property managers, technicians and security guards."""

    __tablename__ = "user_towers"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    tower_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("towers.id", ondelete="CASCADE"), primary_key=True)
    org_id: Mapped[uuid.UUID] = org_fk()


class Invite(Base):
    __tablename__ = "invites"

    id: Mapped[uuid.UUID] = uuid_pk()
    org_id: Mapped[uuid.UUID] = org_fk()
    unit_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("units.id", ondelete="CASCADE"))
    email: Mapped[str] = mapped_column(String(254))
    name: Mapped[str] = mapped_column(String(120))
    relation: Mapped[ResidentRelation] = mapped_column(str_enum(ResidentRelation, "invite_relation"))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime]
    accepted_at: Mapped[datetime | None]
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = created_at_col()
