from __future__ import annotations

import uuid
from datetime import date, datetime
from enum import StrEnum

from sqlalchemy import Date, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.core.models_base import created_at_col, str_enum, uuid_pk


class Plan(StrEnum):
    STARTER = "starter"
    GROWTH = "growth"
    ENTERPRISE = "enterprise"


class OrgStatus(StrEnum):
    ACTIVE = "active"
    TRIAL = "trial"
    SUSPENDED = "suspended"


class InvoiceStatus(StrEnum):
    DUE = "due"
    PAID = "paid"
    OVERDUE = "overdue"


class Organization(Base):
    """A property management company: the tenant boundary."""

    __tablename__ = "organizations"

    id: Mapped[uuid.UUID] = uuid_pk()
    name: Mapped[str] = mapped_column(String(120))
    slug: Mapped[str] = mapped_column(String(60), unique=True)
    plan: Mapped[Plan] = mapped_column(str_enum(Plan, "org_plan"), default=Plan.STARTER)
    status: Mapped[OrgStatus] = mapped_column(str_enum(OrgStatus, "org_status"), default=OrgStatus.ACTIVE)
    billing_email: Mapped[str] = mapped_column(String(254))
    created_at: Mapped[datetime] = created_at_col()


class Invoice(Base):
    """Mock subscription billing, managed by the platform super-admin."""

    __tablename__ = "invoices"
    __table_args__ = (UniqueConstraint("org_id", "period_start"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    number: Mapped[str] = mapped_column(String(32), unique=True)
    period_start: Mapped[date] = mapped_column(Date)
    plan: Mapped[Plan] = mapped_column(str_enum(Plan, "invoice_plan"))
    amount_aed: Mapped[int] = mapped_column(Integer)
    status: Mapped[InvoiceStatus] = mapped_column(str_enum(InvoiceStatus, "invoice_status"), default=InvoiceStatus.DUE)
    paid_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = created_at_col()
