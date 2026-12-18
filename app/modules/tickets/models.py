from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Sequence,
    SmallInteger,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, deferred, mapped_column

from app.ai.embeddings import EMBEDDING_DIM
from app.core.db import Base
from app.core.models_base import created_at_col, org_fk, str_enum, uuid_pk
from app.modules.tickets.domain import Category, LocationType, PreferredWindow, Priority, Status

ticket_number_seq = Sequence("ticket_number_seq", start=1001)


class Ticket(Base):
    __tablename__ = "tickets"
    __table_args__ = (
        Index("ix_tickets_tower_status", "tower_id", "status"),
        Index("ix_tickets_assignee_status", "assigned_to", "status"),
        Index("ix_tickets_unit_category_created", "unit_id", "category", "created_at"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    org_id: Mapped[uuid.UUID] = org_fk()
    tower_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("towers.id", ondelete="CASCADE"))
    unit_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("units.id", ondelete="SET NULL"))
    number: Mapped[int] = mapped_column(
        BigInteger, ticket_number_seq, server_default=ticket_number_seq.next_value(), unique=True
    )
    title: Mapped[str] = mapped_column(String(160))
    description: Mapped[str] = mapped_column(Text)
    category: Mapped[Category] = mapped_column(str_enum(Category, "ticket_category"))
    priority: Mapped[Priority] = mapped_column(str_enum(Priority, "ticket_priority"))
    status: Mapped[Status] = mapped_column(str_enum(Status, "ticket_status"), default=Status.OPEN)
    location_type: Mapped[LocationType] = mapped_column(
        str_enum(LocationType, "ticket_location"), default=LocationType.UNIT
    )
    area_label: Mapped[str | None] = mapped_column(String(80))
    preferred_date: Mapped[date | None] = mapped_column(Date)
    preferred_window: Mapped[PreferredWindow | None] = mapped_column(str_enum(PreferredWindow, "ticket_window"))
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    assigned_to: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))

    created_at: Mapped[datetime] = created_at_col()
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())
    first_response_at: Mapped[datetime | None]
    resolved_at: Mapped[datetime | None]
    closed_at: Mapped[datetime | None]

    # SLA clock. sla_due_at is the base deadline; time on hold is added on top.
    sla_due_at: Mapped[datetime]
    sla_paused_seconds: Mapped[int] = mapped_column(Integer, default=0)
    on_hold_since: Mapped[datetime | None]
    sla_breached: Mapped[bool] = mapped_column(Boolean, default=False)
    sla_breached_at: Mapped[datetime | None]
    escalation_level: Mapped[int] = mapped_column(SmallInteger, default=0)

    # AI / rules triage. The suggestion is kept even when a manager overrides it.
    triage_source: Mapped[str] = mapped_column(String(8), default="rules")
    ai_category: Mapped[Category | None] = mapped_column(str_enum(Category, "ticket_ai_category"))
    ai_priority: Mapped[Priority | None] = mapped_column(str_enum(Priority, "ticket_ai_priority"))
    ai_confidence: Mapped[float | None] = mapped_column(Float)
    summary_en: Mapped[str | None] = mapped_column(String(200))
    summary_ar: Mapped[str | None] = mapped_column(String(200))
    triage_overridden: Mapped[bool] = mapped_column(Boolean, default=False)

    # Duplicate detection (pgvector). Only vectors from the same model are ever compared.
    embedding: Mapped[Any] = deferred(mapped_column(Vector(EMBEDDING_DIM), nullable=True))
    embedding_model: Mapped[str | None] = mapped_column(String(120))
    duplicate_of: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("tickets.id", ondelete="SET NULL"))

    rating: Mapped[int | None] = mapped_column(SmallInteger)
    rating_comment: Mapped[str | None] = mapped_column(Text)
    recurring_flag: Mapped[bool] = mapped_column(Boolean, default=False)
    reopen_count: Mapped[int] = mapped_column(SmallInteger, default=0)


class TicketFollower(Base):
    """Residents who joined an existing ticket instead of filing a duplicate."""

    __tablename__ = "ticket_followers"

    ticket_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tickets.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    org_id: Mapped[uuid.UUID] = org_fk()
    created_at: Mapped[datetime] = created_at_col()


class TicketEvent(Base):
    """Append-only audit timeline."""

    __tablename__ = "ticket_events"

    id: Mapped[uuid.UUID] = uuid_pk()
    org_id: Mapped[uuid.UUID] = org_fk()
    ticket_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tickets.id", ondelete="CASCADE"), index=True)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    type: Mapped[str] = mapped_column(String(32))
    data: Mapped[dict[str, Any]] = mapped_column(default=dict)
    created_at: Mapped[datetime] = created_at_col()


class TicketComment(Base):
    __tablename__ = "ticket_comments"

    id: Mapped[uuid.UUID] = uuid_pk()
    org_id: Mapped[uuid.UUID] = org_fk()
    ticket_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tickets.id", ondelete="CASCADE"), index=True)
    author_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    body: Mapped[str] = mapped_column(Text)
    internal: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = created_at_col()


class Attachment(Base):
    """Ticket and comment photos. Stored in PostgreSQL so they sit under the same RLS policies;
    served through short-lived HMAC-signed URLs (swap for S3 presigned URLs at scale)."""

    __tablename__ = "attachments"

    id: Mapped[uuid.UUID] = uuid_pk()
    org_id: Mapped[uuid.UUID] = org_fk()
    ticket_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tickets.id", ondelete="CASCADE"), index=True)
    comment_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("ticket_comments.id", ondelete="CASCADE"))
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    filename: Mapped[str] = mapped_column(String(200))
    content_type: Mapped[str] = mapped_column(String(64))
    size_bytes: Mapped[int] = mapped_column(Integer)
    data: Mapped[bytes] = deferred(mapped_column(LargeBinary))
    created_at: Mapped[datetime] = created_at_col()
