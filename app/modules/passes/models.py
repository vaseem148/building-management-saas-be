from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import Boolean, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.core.models_base import created_at_col, org_fk, str_enum, uuid_pk


class EntryType(StrEnum):
    SINGLE = "single"
    MULTI = "multi"


class PassStatus(StrEnum):
    ACTIVE = "active"
    USED = "used"
    REVOKED = "revoked"
    EXPIRED = "expired"


class Purpose(StrEnum):
    GUEST = "guest"
    FAMILY = "family"
    DELIVERY = "delivery"
    CONTRACTOR = "contractor"
    RIDE = "ride"
    OTHER = "other"


class GateResult(StrEnum):
    ACCEPTED = "accepted"
    DUPLICATE = "duplicate"
    ALREADY_USED = "already_used"
    REVOKED = "revoked"
    EXPIRED = "expired"
    NOT_YET_VALID = "not_yet_valid"
    WRONG_TOWER = "wrong_tower"
    INVALID_SIGNATURE = "invalid_signature"
    BLACKLISTED = "blacklisted"
    UNKNOWN = "unknown"


class GateEventKind(StrEnum):
    CHECK_IN = "check_in"
    CHECK_OUT = "check_out"
    WALK_IN = "walk_in"


class WalkInStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    EXPIRED = "expired"


class VisitorPass(Base):
    __tablename__ = "visitor_passes"
    __table_args__ = (Index("ix_visitor_passes_tower_validity", "tower_id", "valid_from", "valid_until"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    org_id: Mapped[uuid.UUID] = org_fk()
    tower_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("towers.id", ondelete="CASCADE"))
    unit_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("units.id", ondelete="CASCADE"))
    host_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    visitor_name: Mapped[str] = mapped_column(String(120))
    visitor_phone: Mapped[str | None] = mapped_column(String(32))
    purpose: Mapped[Purpose] = mapped_column(str_enum(Purpose, "pass_purpose"))
    plate: Mapped[str | None] = mapped_column(String(16))
    valid_from: Mapped[datetime]
    valid_until: Mapped[datetime]
    entry_type: Mapped[EntryType] = mapped_column(str_enum(EntryType, "pass_entry_type"))
    status: Mapped[PassStatus] = mapped_column(str_enum(PassStatus, "pass_status"), default=PassStatus.ACTIVE)
    # Short code for manual entry at the gate, and an unguessable slug for the public share page.
    code: Mapped[str] = mapped_column(String(12), unique=True)
    share_slug: Mapped[str] = mapped_column(String(32), unique=True)
    token: Mapped[str] = mapped_column(Text)  # signed QR payload (Ed25519)
    key_id: Mapped[str] = mapped_column(String(16))
    used_count: Mapped[int] = mapped_column(Integer, default=0)
    first_entry_at: Mapped[datetime | None]
    last_entry_at: Mapped[datetime | None]
    revoked_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = created_at_col()


class Visit(Base):
    """A person on the premises: opened by an accepted check-in, closed by a check-out."""

    __tablename__ = "visits"

    id: Mapped[uuid.UUID] = uuid_pk()
    org_id: Mapped[uuid.UUID] = org_fk()
    tower_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("towers.id", ondelete="CASCADE"), index=True)
    unit_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("units.id", ondelete="SET NULL"))
    pass_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("visitor_passes.id", ondelete="SET NULL"))
    walk_in_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("walk_in_requests.id", ondelete="SET NULL"))
    visitor_name: Mapped[str] = mapped_column(String(120))
    purpose: Mapped[Purpose] = mapped_column(str_enum(Purpose, "visit_purpose"))
    entered_at: Mapped[datetime]
    exited_at: Mapped[datetime | None]
    offline: Mapped[bool] = mapped_column(Boolean, default=False)


class GateEvent(Base):
    """Every scan at a gate, accepted or not. `client_event_id` makes offline sync idempotent."""

    __tablename__ = "gate_events"
    __table_args__ = (Index("ix_gate_events_tower_received", "tower_id", "received_at"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    org_id: Mapped[uuid.UUID] = org_fk()
    tower_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("towers.id", ondelete="CASCADE"))
    pass_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("visitor_passes.id", ondelete="SET NULL"))
    guard_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    kind: Mapped[GateEventKind] = mapped_column(str_enum(GateEventKind, "gate_event_kind"))
    result: Mapped[GateResult] = mapped_column(str_enum(GateResult, "gate_result"))
    visitor_name: Mapped[str | None] = mapped_column(String(120))
    offline: Mapped[bool] = mapped_column(Boolean, default=False)
    # A pass admitted offline that the server later rejected (e.g. single-entry used twice).
    flagged: Mapped[bool] = mapped_column(Boolean, default=False)
    client_event_id: Mapped[uuid.UUID | None] = mapped_column(unique=True)
    scanned_at: Mapped[datetime]
    received_at: Mapped[datetime] = created_at_col()
    note: Mapped[str | None] = mapped_column(Text)


class WalkInRequest(Base):
    __tablename__ = "walk_in_requests"

    id: Mapped[uuid.UUID] = uuid_pk()
    org_id: Mapped[uuid.UUID] = org_fk()
    tower_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("towers.id", ondelete="CASCADE"), index=True)
    unit_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("units.id", ondelete="CASCADE"))
    guard_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    visitor_name: Mapped[str] = mapped_column(String(120))
    visitor_phone: Mapped[str | None] = mapped_column(String(32))
    purpose: Mapped[Purpose] = mapped_column(str_enum(Purpose, "walk_in_purpose"))
    status: Mapped[WalkInStatus] = mapped_column(str_enum(WalkInStatus, "walk_in_status"), default=WalkInStatus.PENDING)
    decided_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    decided_at: Mapped[datetime | None]
    expires_at: Mapped[datetime]
    created_at: Mapped[datetime] = created_at_col()


class BlacklistEntry(Base):
    __tablename__ = "blacklist_entries"

    id: Mapped[uuid.UUID] = uuid_pk()
    org_id: Mapped[uuid.UUID] = org_fk()
    tower_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("towers.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(120))
    phone: Mapped[str | None] = mapped_column(String(32))
    plate: Mapped[str | None] = mapped_column(String(16))
    reason: Mapped[str] = mapped_column(String(300))
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = created_at_col()
