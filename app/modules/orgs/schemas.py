from __future__ import annotations

import uuid
from datetime import date, datetime

from pydantic import EmailStr, Field

from app.core.schemas import ApiModel
from app.modules.orgs.models import InvoiceStatus, OrgStatus, Plan


class OrgOut(ApiModel):
    id: uuid.UUID
    name: str
    slug: str
    plan: Plan
    status: OrgStatus
    billing_email: str
    created_at: datetime
    towers: int
    units: int
    residents: int
    staff: int
    open_tickets: int
    monthly_aed: int
    outstanding_aed: int


class OrgCreate(ApiModel):
    name: str = Field(min_length=3, max_length=120)
    plan: Plan = Plan.STARTER
    billing_email: EmailStr
    admin_name: str = Field(min_length=2, max_length=120)
    admin_email: EmailStr


class OrgCreated(ApiModel):
    org: OrgOut
    admin_email: str
    # Shown once so the demo can sign in as the new admin; real systems would email a set-password link.
    temporary_password: str


class OrgUpdate(ApiModel):
    plan: Plan | None = None
    status: OrgStatus | None = None


class InvoiceOut(ApiModel):
    id: uuid.UUID
    org_id: uuid.UUID
    number: str
    period_start: date
    plan: Plan
    amount_aed: int
    status: InvoiceStatus
    paid_at: datetime | None
    created_at: datetime


class PlatformStats(ApiModel):
    organizations: int
    active_organizations: int
    towers: int
    units: int
    residents: int
    tickets_this_month: int
    mrr_aed: int
    outstanding_aed: int


class BillingOut(ApiModel):
    org_id: uuid.UUID
    name: str
    plan: Plan
    status: OrgStatus
    towers: int
    monthly_aed: int
    price_per_tower_aed: int
    invoices: list[InvoiceOut]
