from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query

from app.core.deps import ManagerPrincipal, ResidentPrincipal, TechnicianPrincipal, TenantDB
from app.modules.dashboard import service
from app.modules.dashboard.schemas import (
    ForecastOut,
    ManagerDashboard,
    RecurringFault,
    ResidentHome,
    TechnicianDashboard,
)
from app.modules.tickets.domain import Category

router = APIRouter(prefix="/api/dashboard", tags=["dashboard"])

TowerQuery = Annotated[uuid.UUID | None, Query(alias="towerId")]


@router.get("/manager", response_model=ManagerDashboard)
async def manager_dashboard(
    _principal: ManagerPrincipal, db: TenantDB, tower_id: TowerQuery = None
) -> ManagerDashboard:
    """KPIs, SLA compliance, workload, 30-day trend and recurring faults for the caller's towers."""
    return await service.manager_dashboard(db, tower_id)


@router.get("/forecast", response_model=ForecastOut)
async def forecast(
    principal: ManagerPrincipal,
    db: TenantDB,
    tower_id: TowerQuery = None,
    category: Category | None = None,
    horizon: Annotated[int, Query(ge=4, le=26)] = 12,
) -> ForecastOut:
    """Weekly ticket-volume forecast (Holt-Winters, 52-week seasonality) with an 80% band."""
    return await service.forecast(db, principal, tower_id=tower_id, category=category, horizon=horizon)


@router.get("/recurring", response_model=list[RecurringFault])
async def recurring(_principal: ManagerPrincipal, db: TenantDB, tower_id: TowerQuery = None) -> list[RecurringFault]:
    """Units or assets with 3+ tickets of the same category in 60 days: candidates for a root-cause fix."""
    return await service.recurring_faults(db, tower_id)


@router.get("/technician", response_model=TechnicianDashboard)
async def technician_dashboard(principal: TechnicianPrincipal, db: TenantDB) -> TechnicianDashboard:
    return await service.technician_dashboard(db, principal)


@router.get("/resident", response_model=ResidentHome)
async def resident_home(principal: ResidentPrincipal, db: TenantDB) -> ResidentHome:
    return await service.resident_home(db, principal)
