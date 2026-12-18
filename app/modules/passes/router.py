from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, Response

from app.core.deps import AppServices, CurrentPrincipal, GuardPrincipal, ManagerPrincipal, ResidentPrincipal, TenantDB
from app.modules.passes import service
from app.modules.passes.models import PassStatus
from app.modules.passes.schemas import (
    BlacklistCreate,
    BlacklistOut,
    CheckInIn,
    CheckInResult,
    GateBundle,
    GateEventOut,
    GateUnitOut,
    PassCreate,
    PassOut,
    PublicKeyOut,
    PublicPassOut,
    SyncIn,
    SyncOut,
    VisitOut,
    WalkInCreate,
    WalkInDecision,
    WalkInOut,
)

router = APIRouter(prefix="/api/passes", tags=["visitor passes"])
public_router = APIRouter(prefix="/api/public", tags=["visitor passes"])
gate_router = APIRouter(prefix="/api/gate", tags=["gate"])
walk_ins_router = APIRouter(prefix="/api/walk-ins", tags=["gate"])
blacklist_router = APIRouter(prefix="/api/blacklist", tags=["gate"])

TowerQuery = Annotated[uuid.UUID | None, Query(alias="towerId")]


@router.post("", response_model=PassOut, status_code=201)
async def create_pass(body: PassCreate, principal: CurrentPrincipal, db: TenantDB, services: AppServices) -> PassOut:
    """Pre-register a visitor. Returns the Ed25519-signed QR token and a share link."""
    return await service.create_pass(services, db, principal, body)


@router.get("", response_model=list[PassOut])
async def list_passes(
    principal: CurrentPrincipal,
    db: TenantDB,
    tower_id: TowerQuery = None,
    status: PassStatus | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[PassOut]:
    return await service.list_passes(db, principal, tower_id=tower_id, status=status, limit=limit)


@router.post("/{pass_id}/revoke", response_model=PassOut)
async def revoke_pass(pass_id: uuid.UUID, principal: CurrentPrincipal, db: TenantDB) -> PassOut:
    return await service.revoke_pass(db, principal, pass_id)


@public_router.get("/passes/{slug}", response_model=PublicPassOut)
async def public_pass(slug: str, services: AppServices, response: Response) -> PublicPassOut:
    """The visitor's share page: no sign-in, masked unit number, host's first name only."""
    response.headers["Cache-Control"] = "no-store"
    return await service.public_pass(services, slug)


@public_router.get("/pass-keys", response_model=list[PublicKeyOut])
async def pass_keys(services: AppServices, response: Response) -> list[PublicKeyOut]:
    """Public keys the offline gate app uses to verify QR signatures without the server."""
    response.headers["Cache-Control"] = "public, max-age=3600"
    return service.public_keys(services)


@gate_router.get("/{tower_id}/bundle", response_model=GateBundle)
async def gate_bundle(
    tower_id: uuid.UUID, principal: GuardPrincipal, db: TenantDB, services: AppServices
) -> GateBundle:
    """Today's passes, revocations, blacklist and public keys, cached by the gate PWA."""
    return await service.gate_bundle(services, db, principal, tower_id)


@gate_router.post("/check-in", response_model=CheckInResult)
async def check_in(body: CheckInIn, principal: GuardPrincipal, db: TenantDB, services: AppServices) -> CheckInResult:
    """Online check-in. A single-entry pass is consumed by one atomic conditional UPDATE."""
    return await service.check_in(
        services,
        db,
        principal,
        tower_id=body.tower_id,
        token=body.token,
        code=body.code,
        client_event_id=body.client_event_id,
    )


@gate_router.post("/sync", response_model=SyncOut)
async def sync(body: SyncIn, principal: GuardPrincipal, db: TenantDB, services: AppServices) -> SyncOut:
    """Replays scans queued while the gate was offline. Idempotent per `clientEventId`."""
    return await service.sync_offline(services, db, principal, body.tower_id, body.events)


@gate_router.get("/{tower_id}/on-premises", response_model=list[VisitOut])
async def on_premises(tower_id: uuid.UUID, principal: GuardPrincipal, db: TenantDB) -> list[VisitOut]:
    return await service.on_premises(db, principal, tower_id)


@gate_router.post("/visits/{visit_id}/check-out", response_model=VisitOut)
async def check_out(visit_id: uuid.UUID, principal: GuardPrincipal, db: TenantDB) -> VisitOut:
    return await service.check_out(db, principal, visit_id)


@gate_router.get("/{tower_id}/events", response_model=list[GateEventOut])
async def gate_events(
    tower_id: uuid.UUID,
    principal: GuardPrincipal,
    db: TenantDB,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[GateEventOut]:
    return await service.gate_events(db, principal, tower_id, limit)


@gate_router.get("/{tower_id}/units", response_model=list[GateUnitOut])
async def gate_units(
    tower_id: uuid.UUID,
    principal: GuardPrincipal,
    db: TenantDB,
    q: Annotated[str | None, Query(max_length=10)] = None,
) -> list[GateUnitOut]:
    return await service.gate_units(db, principal, tower_id, q)


@gate_router.post("/walk-ins", response_model=WalkInOut, status_code=201)
async def create_walk_in(body: WalkInCreate, principal: GuardPrincipal, db: TenantDB) -> WalkInOut:
    """Ask the unit's residents to approve a visitor without a pass, in real time."""
    return await service.create_walk_in(
        db,
        principal,
        tower_id=body.tower_id,
        unit_id=body.unit_id,
        visitor_name=body.visitor_name,
        visitor_phone=body.visitor_phone,
        purpose=body.purpose,
    )


@walk_ins_router.get("", response_model=list[WalkInOut])
async def list_walk_ins(principal: CurrentPrincipal, db: TenantDB, tower_id: TowerQuery = None) -> list[WalkInOut]:
    """Residents: requests waiting for their answer. Gate staff: today's requests for a tower."""
    return await service.list_walk_ins(db, principal, tower_id)


@walk_ins_router.post("/{request_id}/decision", response_model=WalkInOut)
async def decide_walk_in(
    request_id: uuid.UUID, body: WalkInDecision, principal: ResidentPrincipal, db: TenantDB
) -> WalkInOut:
    return await service.decide_walk_in(db, principal, request_id, body.approve)


@blacklist_router.get("", response_model=list[BlacklistOut])
async def list_blacklist(principal: GuardPrincipal, db: TenantDB, tower_id: TowerQuery = None) -> list[BlacklistOut]:
    return await service.list_blacklist(db, principal, tower_id)


@blacklist_router.post("", response_model=BlacklistOut, status_code=201)
async def add_blacklist(body: BlacklistCreate, principal: ManagerPrincipal, db: TenantDB) -> BlacklistOut:
    return await service.add_blacklist(db, principal, body)


@blacklist_router.delete("/{entry_id}", status_code=204)
async def remove_blacklist(entry_id: uuid.UUID, principal: ManagerPrincipal, db: TenantDB) -> Response:
    await service.remove_blacklist(db, principal, entry_id)
    return Response(status_code=204)
