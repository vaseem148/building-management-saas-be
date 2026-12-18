from __future__ import annotations

import uuid

from fastapi import APIRouter

from app.core.deps import AppServices, OrgAdminPrincipal, SuperAdminPrincipal, TenantDB
from app.modules.orgs import service
from app.modules.orgs.schemas import BillingOut, InvoiceOut, OrgCreate, OrgCreated, OrgOut, OrgUpdate, PlatformStats

router = APIRouter(prefix="/api/admin", tags=["platform admin"])
billing_router = APIRouter(prefix="/api/org", tags=["platform admin"])


@router.get("/orgs", response_model=list[OrgOut])
async def list_orgs(_principal: SuperAdminPrincipal, services: AppServices) -> list[OrgOut]:
    return await service.list_orgs(services)


@router.get("/stats", response_model=PlatformStats)
async def platform_stats(_principal: SuperAdminPrincipal, services: AppServices) -> PlatformStats:
    return await service.platform_stats(services)


@router.post("/orgs", response_model=OrgCreated, status_code=201)
async def create_org(body: OrgCreate, _principal: SuperAdminPrincipal, services: AppServices) -> OrgCreated:
    """Onboard a management company on a 14-day trial, with its first admin account."""
    return await service.create_org(services, body)


@router.patch("/orgs/{org_id}", response_model=OrgOut)
async def update_org(
    org_id: uuid.UUID, body: OrgUpdate, _principal: SuperAdminPrincipal, services: AppServices
) -> OrgOut:
    """Change plan or status. A suspended organisation's users can no longer sign in."""
    return await service.update_org(services, org_id, body)


@router.get("/orgs/{org_id}/invoices", response_model=list[InvoiceOut])
async def list_invoices(org_id: uuid.UUID, _principal: SuperAdminPrincipal, services: AppServices) -> list[InvoiceOut]:
    return await service.list_invoices(services, org_id)


@router.post("/orgs/{org_id}/invoices", response_model=InvoiceOut, status_code=201)
async def generate_invoice(org_id: uuid.UUID, _principal: SuperAdminPrincipal, services: AppServices) -> InvoiceOut:
    return await service.generate_invoice(services, org_id)


@router.post("/invoices/{invoice_id}/pay", response_model=InvoiceOut)
async def pay_invoice(invoice_id: uuid.UUID, _principal: SuperAdminPrincipal, services: AppServices) -> InvoiceOut:
    return await service.pay_invoice(services, invoice_id)


@billing_router.get("/billing", response_model=BillingOut)
async def org_billing(principal: OrgAdminPrincipal, db: TenantDB) -> BillingOut:
    return await service.org_billing(db, principal)
