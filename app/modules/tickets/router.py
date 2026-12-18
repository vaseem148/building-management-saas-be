from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, File, Query, Request, UploadFile
from fastapi.responses import Response
from sqlalchemy import select

from app.core.clock import utcnow
from app.core.deps import AppServices, CurrentPrincipal, ManagerPrincipal, TenantDB
from app.core.errors import ForbiddenError, NotFoundError, RateLimitedError
from app.core.ratelimit import client_ip
from app.core.schemas import Page
from app.core.security import hmac_verify
from app.core.tenancy import Role
from app.modules.tickets import service
from app.modules.tickets.domain import Category, Priority, Status
from app.modules.tickets.models import Attachment
from app.modules.tickets.schemas import (
    AttachmentOut,
    CommentIn,
    TechnicianOption,
    TicketCreate,
    TicketCreated,
    TicketDetail,
    TicketFilters,
    TicketOut,
    TicketPreviewIn,
    TicketPreviewOut,
    TransitionIn,
    TriageOverrideIn,
)

router = APIRouter(prefix="/api/tickets", tags=["tickets"])
attachments_router = APIRouter(prefix="/api/attachments", tags=["tickets"])


def _ai_rate_limit(request: Request, services: AppServices) -> None:
    if not services.ai_limiter.hit(f"ai:{client_ip(request)}"):
        raise RateLimitedError("Too many requests, please wait a moment")


AiRateLimit = Depends(_ai_rate_limit)


@router.get("", response_model=Page[TicketOut])
async def list_tickets(
    principal: CurrentPrincipal,
    db: TenantDB,
    status: Status | None = None,
    active: bool | None = None,
    tower_id: Annotated[uuid.UUID | None, Query(alias="towerId")] = None,
    category: Category | None = None,
    priority: Priority | None = None,
    assigned_to_me: Annotated[bool, Query(alias="assignedToMe")] = False,
    breached: bool | None = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(alias="pageSize", ge=1, le=100)] = 20,
) -> Page[TicketOut]:
    """Tickets visible to the caller. Managers see their towers; technicians their towers (use
    `assignedToMe` for their job list); residents only their own and the ones they joined."""
    filters = TicketFilters(
        status=status,
        active=active,
        tower_id=tower_id,
        category=category,
        priority=priority,
        assigned_to_me=assigned_to_me,
        breached=breached,
        q=q,
        page=page,
        page_size=page_size,
    )
    items, total = await service.list_tickets(db, principal, filters)
    return Page[TicketOut](items=items, total=total, page=page, page_size=page_size)


@router.post("/preview", response_model=TicketPreviewOut, dependencies=[AiRateLimit])
async def preview(
    body: TicketPreviewIn, principal: CurrentPrincipal, db: TenantDB, services: AppServices
) -> TicketPreviewOut:
    """Triage suggestion + similar open tickets for a draft (nothing is saved)."""
    return await service.preview(services, db, principal, body)


@router.post("", response_model=TicketCreated, status_code=201, dependencies=[AiRateLimit])
async def create(body: TicketCreate, principal: CurrentPrincipal, db: TenantDB, services: AppServices) -> TicketCreated:
    """Files a ticket: AI/rules triage, SLA deadline, duplicate check, then auto-assignment runs
    as a background job and arrives over the WebSocket."""
    return await service.create_ticket(services, db, principal, body)


@router.get("/{ticket_id}", response_model=TicketDetail)
async def detail(
    ticket_id: uuid.UUID, principal: CurrentPrincipal, db: TenantDB, services: AppServices
) -> TicketDetail:
    return await service.get_ticket_detail(services, db, principal, ticket_id)


@router.post("/{ticket_id}/transitions", response_model=TicketDetail)
async def transition(
    ticket_id: uuid.UUID, body: TransitionIn, principal: CurrentPrincipal, db: TenantDB, services: AppServices
) -> TicketDetail:
    """Moves the ticket through its workflow (assign, start, hold, resume, resolve, close, reopen, cancel)."""
    return await service.transition(services, db, principal, ticket_id, body)


@router.patch("/{ticket_id}/triage", response_model=TicketDetail)
async def override_triage(
    ticket_id: uuid.UUID, body: TriageOverrideIn, principal: ManagerPrincipal, db: TenantDB, services: AppServices
) -> TicketDetail:
    """Manager override of the suggested category / priority (the SLA follows the new priority)."""
    return await service.override_triage(services, db, principal, ticket_id, body)


@router.post("/{ticket_id}/comments", response_model=TicketDetail, status_code=201)
async def comment(
    ticket_id: uuid.UUID, body: CommentIn, principal: CurrentPrincipal, db: TenantDB, services: AppServices
) -> TicketDetail:
    return await service.add_comment(services, db, principal, ticket_id, body)


@router.post("/{ticket_id}/attachments", response_model=AttachmentOut, status_code=201)
async def upload(
    ticket_id: uuid.UUID,
    principal: CurrentPrincipal,
    db: TenantDB,
    services: AppServices,
    file: Annotated[UploadFile, File(description="JPEG, PNG or WebP, up to 3 MB")],
) -> AttachmentOut:
    data = await file.read(service.MAX_ATTACHMENT_BYTES + 1)
    return await service.add_attachment(
        services,
        db,
        principal,
        ticket_id,
        filename=file.filename or "photo",
        content_type=file.content_type or "application/octet-stream",
        data=data,
    )


@router.post("/{ticket_id}/join", response_model=TicketDetail)
async def join(ticket_id: uuid.UUID, principal: CurrentPrincipal, db: TenantDB, services: AppServices) -> TicketDetail:
    """'Lift B was already reported: join it?' Adds the resident as a follower instead of a duplicate."""
    if principal.role != Role.RESIDENT:
        raise ForbiddenError("Only residents can join a ticket", code="ROLE_FORBIDDEN")
    return await service.join_ticket(services, db, principal, ticket_id)


@router.get("/{ticket_id}/technicians", response_model=list[TechnicianOption])
async def technicians(ticket_id: uuid.UUID, principal: ManagerPrincipal, db: TenantDB) -> list[TechnicianOption]:
    """Technicians covering the ticket's tower, best match first (skill, then open jobs)."""
    ticket = await service.load_ticket_for(db, principal, ticket_id)
    return await service.technician_options(db, ticket)


@attachments_router.get("/{attachment_id}", response_class=Response, responses={200: {"content": {"image/*": {}}}})
async def attachment(attachment_id: uuid.UUID, exp: int, sig: str, services: AppServices) -> Response:
    """Serves a photo for a signed, time-limited URL (issued with the ticket)."""
    if exp < int(utcnow().timestamp()) or not hmac_verify(
        services.settings.jwt_secret, f"att:{attachment_id}:{exp}", sig
    ):
        raise ForbiddenError("This photo link has expired", code="LINK_EXPIRED")
    async with services.db.system_session() as db:
        row = (
            await db.execute(select(Attachment.content_type, Attachment.data).where(Attachment.id == attachment_id))
        ).first()
    if row is None:
        raise NotFoundError("Photo not found", code="ATTACHMENT_NOT_FOUND")
    return Response(
        content=row.data,
        media_type=row.content_type,
        headers={"Cache-Control": "private, max-age=600", "X-Content-Type-Options": "nosniff"},
    )
