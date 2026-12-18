"""Platform administration (super-admin): organisations, plans and mock subscription billing.

The super-admin belongs to no organisation, so these queries run in a `binaya_system` session,
the only role whose row-level-security policies see across tenants.
"""

from __future__ import annotations

import re
import secrets
import uuid
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import DUBAI, utcnow
from app.core.errors import ConflictError, NotFoundError
from app.core.logging import get_logger
from app.core.security import hash_password
from app.core.services import Services
from app.core.tenancy import Principal, Role
from app.modules.auth.models import User
from app.modules.orgs.models import Invoice, InvoiceStatus, Organization, OrgStatus, Plan
from app.modules.orgs.schemas import (
    BillingOut,
    InvoiceOut,
    OrgCreate,
    OrgCreated,
    OrgOut,
    OrgUpdate,
    PlatformStats,
)
from app.modules.property.models import Tower, Unit, UnitResident
from app.modules.tickets.domain import ACTIVE_STATUSES
from app.modules.tickets.models import Ticket

log = get_logger(__name__)

# Monthly price per tower, in AED. Growth and Enterprise include AI triage and forecasting.
PLAN_PRICE_PER_TOWER: dict[Plan, int] = {Plan.STARTER: 900, Plan.GROWTH: 1400, Plan.ENTERPRISE: 2200}
_ACTIVE = [status.value for status in ACTIVE_STATUSES]


def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:50] or "org"


async def _org_rows(db: AsyncSession, org_id: uuid.UUID | None = None) -> list[OrgOut]:
    towers = select(Tower.org_id, func.count().label("n")).group_by(Tower.org_id).subquery()
    units = select(Unit.org_id, func.count().label("n")).group_by(Unit.org_id).subquery()
    residents = (
        select(UnitResident.org_id, func.count(func.distinct(UnitResident.user_id)).label("n"))
        .group_by(UnitResident.org_id)
        .subquery()
    )
    staff = (
        select(User.org_id, func.count().label("n"))
        .where(User.role.in_([Role.ORG_ADMIN, Role.PROPERTY_MANAGER, Role.TECHNICIAN, Role.SECURITY_GUARD]))
        .group_by(User.org_id)
        .subquery()
    )
    tickets = (
        select(Ticket.org_id, func.count().label("n"))
        .where(Ticket.status.in_(_ACTIVE))
        .group_by(Ticket.org_id)
        .subquery()
    )
    outstanding = (
        select(Invoice.org_id, func.sum(Invoice.amount_aed).label("n"))
        .where(Invoice.status != InvoiceStatus.PAID)
        .group_by(Invoice.org_id)
        .subquery()
    )
    stmt = (
        select(
            Organization,
            func.coalesce(towers.c.n, 0),
            func.coalesce(units.c.n, 0),
            func.coalesce(residents.c.n, 0),
            func.coalesce(staff.c.n, 0),
            func.coalesce(tickets.c.n, 0),
            func.coalesce(outstanding.c.n, 0),
        )
        .outerjoin(towers, towers.c.org_id == Organization.id)
        .outerjoin(units, units.c.org_id == Organization.id)
        .outerjoin(residents, residents.c.org_id == Organization.id)
        .outerjoin(staff, staff.c.org_id == Organization.id)
        .outerjoin(tickets, tickets.c.org_id == Organization.id)
        .outerjoin(outstanding, outstanding.c.org_id == Organization.id)
        .order_by(Organization.created_at)
    )
    if org_id:
        stmt = stmt.where(Organization.id == org_id)
    rows = await db.execute(stmt)
    return [
        OrgOut(
            id=org.id,
            name=org.name,
            slug=org.slug,
            plan=org.plan,
            status=org.status,
            billing_email=org.billing_email,
            created_at=org.created_at,
            towers=int(n_towers),
            units=int(n_units),
            residents=int(n_residents),
            staff=int(n_staff),
            open_tickets=int(n_tickets),
            monthly_aed=PLAN_PRICE_PER_TOWER[org.plan] * int(n_towers),
            outstanding_aed=int(n_outstanding),
        )
        for org, n_towers, n_units, n_residents, n_staff, n_tickets, n_outstanding in rows
    ]


async def list_orgs(services: Services) -> list[OrgOut]:
    async with services.db.system_session() as db:
        return await _org_rows(db)


async def platform_stats(services: Services) -> PlatformStats:
    async with services.db.system_session() as db:
        orgs = await _org_rows(db)
        month_start = utcnow().astimezone(DUBAI).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        tickets_this_month = int(
            await db.scalar(select(func.count()).select_from(Ticket).where(Ticket.created_at >= month_start)) or 0
        )
    return PlatformStats(
        organizations=len(orgs),
        active_organizations=sum(1 for org in orgs if org.status != OrgStatus.SUSPENDED),
        towers=sum(org.towers for org in orgs),
        units=sum(org.units for org in orgs),
        residents=sum(org.residents for org in orgs),
        tickets_this_month=tickets_this_month,
        mrr_aed=sum(org.monthly_aed for org in orgs if org.status == OrgStatus.ACTIVE),
        outstanding_aed=sum(org.outstanding_aed for org in orgs),
    )


async def create_org(services: Services, body: OrgCreate) -> OrgCreated:
    password = f"Binaya-{secrets.token_urlsafe(6)}"
    password_hash = hash_password(password)
    async with services.db.system_session() as db:
        email = str(body.admin_email).lower()
        if await db.scalar(select(func.count()).select_from(User).where(func.lower(User.email) == email)):
            raise ConflictError("A user with this email already exists", code="EMAIL_TAKEN")
        slug = _slugify(body.name)
        if await db.scalar(select(func.count()).select_from(Organization).where(Organization.slug == slug)):
            slug = f"{slug}-{secrets.token_hex(2)}"
        org = Organization(
            name=body.name.strip(),
            slug=slug,
            plan=body.plan,
            status=OrgStatus.TRIAL,
            billing_email=str(body.billing_email).lower(),
        )
        db.add(org)
        await db.flush()
        db.add(
            User(
                org_id=org.id,
                email=email,
                password_hash=password_hash,
                name=body.admin_name.strip(),
                role=Role.ORG_ADMIN,
            )
        )
        await db.commit()
        log.info("email_sent", template="org_welcome", to=email, org=org.name)
        out = (await _org_rows(db, org.id))[0]
    return OrgCreated(org=out, admin_email=email, temporary_password=password)


async def update_org(services: Services, org_id: uuid.UUID, body: OrgUpdate) -> OrgOut:
    async with services.db.system_session() as db:
        org = await db.get(Organization, org_id, with_for_update=True)
        if org is None:
            raise NotFoundError("Organisation not found", code="ORG_NOT_FOUND")
        if body.plan is not None:
            org.plan = body.plan
        if body.status is not None:
            org.status = body.status
        await db.commit()
        log.info("org_updated", org_id=str(org_id), plan=org.plan.value, status=org.status.value)
        return (await _org_rows(db, org_id))[0]


def _invoice_out(invoice: Invoice) -> InvoiceOut:
    return InvoiceOut.model_validate(invoice)


async def list_invoices(services: Services, org_id: uuid.UUID) -> list[InvoiceOut]:
    async with services.db.system_session() as db:
        invoices = (
            await db.execute(select(Invoice).where(Invoice.org_id == org_id).order_by(Invoice.period_start.desc()))
        ).scalars()
        return [_invoice_out(invoice) for invoice in invoices]


async def generate_invoice(services: Services, org_id: uuid.UUID) -> InvoiceOut:
    """Bills the current month (idempotent: one invoice per organisation and month)."""
    today = utcnow().astimezone(DUBAI).date()
    period = date(today.year, today.month, 1)
    async with services.db.system_session() as db:
        org = await db.get(Organization, org_id)
        if org is None:
            raise NotFoundError("Organisation not found", code="ORG_NOT_FOUND")
        towers = int(await db.scalar(select(func.count()).select_from(Tower).where(Tower.org_id == org_id)) or 0)
        sequence = int(await db.scalar(select(func.count()).select_from(Invoice)) or 0) + 1
        await db.execute(
            pg_insert(Invoice)
            .values(
                org_id=org_id,
                number=f"BNY-{period:%Y%m}-{sequence:04d}",
                period_start=period,
                plan=org.plan,
                amount_aed=PLAN_PRICE_PER_TOWER[org.plan] * max(towers, 1),
                status=InvoiceStatus.DUE,
            )
            .on_conflict_do_nothing(index_elements=["org_id", "period_start"])
        )
        await db.commit()
        invoice = (
            await db.execute(select(Invoice).where(Invoice.org_id == org_id, Invoice.period_start == period))
        ).scalar_one()
        return _invoice_out(invoice)


async def pay_invoice(services: Services, invoice_id: uuid.UUID) -> InvoiceOut:
    """Mock payment: marks the invoice paid (a real system would take this from a payment webhook)."""
    async with services.db.system_session() as db:
        invoice = await db.get(Invoice, invoice_id, with_for_update=True)
        if invoice is None:
            raise NotFoundError("Invoice not found", code="INVOICE_NOT_FOUND")
        if invoice.status != InvoiceStatus.PAID:
            invoice.status = InvoiceStatus.PAID
            invoice.paid_at = utcnow()
            await db.commit()
            await db.refresh(invoice)
        return _invoice_out(invoice)


async def org_billing(db: AsyncSession, principal: Principal) -> BillingOut:
    """The organisation admin's own plan and invoices (tenant session, RLS-scoped)."""
    assert principal.org_id is not None
    org = await db.get(Organization, principal.org_id)
    if org is None:
        raise NotFoundError("Organisation not found", code="ORG_NOT_FOUND")
    towers = int(await db.scalar(select(func.count()).select_from(Tower)) or 0)
    invoices = (await db.execute(select(Invoice).order_by(Invoice.period_start.desc()))).scalars()
    return BillingOut(
        org_id=org.id,
        name=org.name,
        plan=org.plan,
        status=org.status,
        towers=towers,
        monthly_aed=PLAN_PRICE_PER_TOWER[org.plan] * towers,
        price_per_tower_aed=PLAN_PRICE_PER_TOWER[org.plan],
        invoices=[_invoice_out(invoice) for invoice in invoices],
    )
