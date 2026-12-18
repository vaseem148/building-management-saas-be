from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, Response

from app.core.deps import CurrentPrincipal, ManagerPrincipal, TenantDB
from app.core.schemas import Page
from app.core.tenancy import Role
from app.modules.property import service
from app.modules.property.schemas import InviteCreate, InviteOut, StaffOut, TowerOut, UnitOut

router = APIRouter(prefix="/api", tags=["property"])


@router.get("/towers", response_model=list[TowerOut])
async def list_towers(_principal: CurrentPrincipal, db: TenantDB) -> list[TowerOut]:
    """Towers the caller can see (row-level security scopes this to their organisation and towers)."""
    return await service.list_towers(db)


@router.get("/units", response_model=Page[UnitOut])
async def list_units(
    _principal: ManagerPrincipal,
    db: TenantDB,
    tower_id: Annotated[uuid.UUID | None, Query(alias="towerId")] = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
    vacant: bool | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(alias="pageSize", ge=1, le=100)] = 25,
) -> Page[UnitOut]:
    items, total = await service.list_units(db, tower_id=tower_id, q=q, vacant=vacant, page=page, page_size=page_size)
    return Page[UnitOut](items=items, total=total, page=page, page_size=page_size)


@router.get("/units/{unit_id}", response_model=UnitOut)
async def get_unit(unit_id: uuid.UUID, principal: CurrentPrincipal, db: TenantDB) -> UnitOut:
    return await service.get_unit(db, principal, unit_id)


@router.post("/invites", response_model=InviteOut, status_code=201)
async def create_invite(body: InviteCreate, principal: ManagerPrincipal, db: TenantDB) -> InviteOut:
    """Invite a resident to a unit. The email is mocked: the link is logged and returned once."""
    return await service.create_invite(db, principal, body)


@router.get("/invites", response_model=list[InviteOut])
async def list_invites(
    _principal: ManagerPrincipal,
    db: TenantDB,
    unit_id: Annotated[uuid.UUID | None, Query(alias="unitId")] = None,
) -> list[InviteOut]:
    return await service.list_invites(db, unit_id)


@router.delete("/invites/{invite_id}", status_code=204)
async def cancel_invite(invite_id: uuid.UUID, _principal: ManagerPrincipal, db: TenantDB) -> Response:
    await service.cancel_invite(db, invite_id)
    return Response(status_code=204)


@router.get("/staff", response_model=list[StaffOut])
async def list_staff(_principal: ManagerPrincipal, db: TenantDB, role: Role | None = None) -> list[StaffOut]:
    return await service.list_staff(db, role)
