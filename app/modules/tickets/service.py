"""Maintenance tickets: triage, duplicate detection, workflow, SLA and the audit timeline.

Request-path functions take a tenant session (RLS-scoped to the caller). Background jobs at the
bottom use the system role because they work across the whole organisation (e.g. technician load
must count tickets in every tower, not only the towers the reporting resident can see).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, Select, and_, exists, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.ai.triage import Triage
from app.core.clock import utcnow
from app.core.errors import AppError, ConflictError, ForbiddenError, NotFoundError, ValidationFailed
from app.core.jobs import enqueue
from app.core.logging import get_logger
from app.core.realtime import publish
from app.core.security import hmac_sign
from app.core.services import Services
from app.core.tenancy import MANAGER_ROLES, Principal, Role
from app.ml.recurring import RECURRING_WINDOW, is_recurring
from app.modules.auth.models import User
from app.modules.property.models import Tower, Unit, UserTower
from app.modules.tickets import domain
from app.modules.tickets.domain import ACTIVE_STATUSES, Action, Category, LocationType, Priority, Status
from app.modules.tickets.models import Attachment, Ticket, TicketComment, TicketEvent, TicketFollower
from app.modules.tickets.schemas import (
    AttachmentOut,
    CommentIn,
    CommentOut,
    SimilarTicket,
    TechnicianOption,
    TicketCreate,
    TicketCreated,
    TicketDetail,
    TicketEventOut,
    TicketFilters,
    TicketOut,
    TicketPreviewIn,
    TicketPreviewOut,
    TransitionIn,
    TriageOut,
    TriageOverrideIn,
    UserRef,
)

log = get_logger(__name__)

Assignee = aliased(User, name="assignee")
Reporter = aliased(User, name="reporter")
_ACTIVE_VALUES = [status.value for status in ACTIVE_STATUSES]
MAX_ATTACHMENT_BYTES = 3 * 1024 * 1024
ALLOWED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp"}


# ---------------------------------------------------------------------------------------------
# Locations
# ---------------------------------------------------------------------------------------------


class ResolvedLocation:
    def __init__(self, tower: Tower, unit: Unit | None, location_type: LocationType, area_label: str | None) -> None:
        self.tower = tower
        self.unit = unit
        self.location_type = location_type
        self.area_label = area_label

    @property
    def label_en(self) -> str:
        if self.unit is not None:
            return f"Unit {self.unit.number}, {self.tower.name}"
        return f"{self.area_label}, {self.tower.name}"

    @property
    def label_ar(self) -> str:
        if self.unit is not None:
            return f"الوحدة {self.unit.number}، {self.tower.name_ar}"
        return f"{self.area_label}، {self.tower.name_ar}"


def location_label(location_type: LocationType, unit_number: str | None, area_label: str | None) -> str:
    if location_type == LocationType.UNIT and unit_number:
        return f"Unit {unit_number}"
    return area_label or "Common area"


async def resolve_location(
    db: AsyncSession,
    principal: Principal,
    *,
    location_type: LocationType,
    unit_id: uuid.UUID | None,
    tower_id: uuid.UUID | None,
    area_label: str | None,
) -> ResolvedLocation:
    if location_type == LocationType.UNIT:
        assert unit_id is not None
        unit = await db.get(Unit, unit_id)  # RLS: invisible if outside the caller's org / towers
        if unit is None:
            raise NotFoundError("Unit not found", code="UNIT_NOT_FOUND")
        if principal.role == Role.RESIDENT and unit.id not in principal.unit_ids:
            raise ForbiddenError("You can only report issues for your own unit", code="NOT_YOUR_UNIT")
        tower = await db.get(Tower, unit.tower_id)
        if tower is None:
            raise NotFoundError("Tower not found", code="TOWER_NOT_FOUND")
        return ResolvedLocation(tower, unit, location_type, None)
    assert tower_id is not None
    tower = await db.get(Tower, tower_id)
    if tower is None:
        raise NotFoundError("Tower not found", code="TOWER_NOT_FOUND")
    return ResolvedLocation(tower, None, location_type, (area_label or "").strip() or "Common area")


# ---------------------------------------------------------------------------------------------
# Similarity search (pgvector)
# ---------------------------------------------------------------------------------------------


def _vector_literal(vector: Sequence[float]) -> str:
    return "[" + ",".join(f"{value:.6f}" for value in vector) + "]"


_SIMILAR_SQL = text(
    """
    SELECT t.id, t.number, t.title, t.summary_en, t.summary_ar, t.status, t.category, t.priority,
           t.created_at, t.location_type, t.area_label, u.number AS unit_number,
           1 - (t.embedding <=> CAST(:vec AS vector)) AS similarity,
           (SELECT count(*) FROM ticket_followers f WHERE f.ticket_id = t.id) AS followers
      FROM tickets t
      LEFT JOIN units u ON u.id = t.unit_id
     WHERE t.tower_id = :tower
       AND t.status = ANY(:statuses)
       AND t.embedding IS NOT NULL
       AND t.embedding_model = :model
       AND t.created_at > now() - interval '14 days'
       AND (t.location_type = 'common_area'
            OR t.unit_id = :unit
            OR (t.category = :category AND t.created_at > now() - interval '6 hours'))
       AND (CAST(:exclude AS uuid) IS NULL OR t.id <> CAST(:exclude AS uuid))
     ORDER BY t.embedding <=> CAST(:vec AS vector)
     LIMIT 5
    """
)


async def find_similar(
    services: Services,
    db: AsyncSession,
    *,
    vector: Sequence[float],
    tower_id: uuid.UUID,
    unit_id: uuid.UUID | None,
    category: Category,
    exclude: uuid.UUID | None = None,
) -> list[SimilarTicket]:
    rows = (
        await db.execute(
            _SIMILAR_SQL,
            {
                "vec": _vector_literal(vector),
                "tower": tower_id,
                "statuses": _ACTIVE_VALUES,
                "model": services.embedder.model_name,
                "unit": unit_id,
                "category": category.value,
                "exclude": str(exclude) if exclude else None,
            },
        )
    ).mappings()
    threshold = services.embedder.duplicate_threshold
    similar = []
    for row in rows:
        if float(row["similarity"]) < threshold:
            continue
        similar.append(
            SimilarTicket(
                id=row["id"],
                number=row["number"],
                title=row["title"],
                summary_en=row["summary_en"],
                summary_ar=row["summary_ar"],
                status=Status(row["status"]),
                category=Category(row["category"]),
                priority=Priority(row["priority"]),
                location_label=location_label(
                    LocationType(row["location_type"]), row["unit_number"], row["area_label"]
                ),
                created_at=row["created_at"],
                similarity=round(float(row["similarity"]), 3),
                followers=int(row["followers"]),
            )
        )
    return similar[:3]


async def _embed(services: Services, text_value: str) -> list[float] | None:
    if not services.embedder.ready:
        # The model is still loading (first start downloads it). Never make a resident wait for it:
        # the ticket is saved without a vector and the backfill job embeds it once the model is up.
        return None
    try:
        return (await services.embedder.embed([text_value]))[0]
    except Exception:
        log.exception("embedding_failed", model=services.embedder.model_name)
        return None


def _embedding_text(description: str, category: Category, location: ResolvedLocation) -> str:
    where = location.area_label if location.location_type == LocationType.COMMON_AREA else "apartment"
    return f"{category.value.replace('_', ' ')} {where}: {description}"


def _triage_out(triage: Triage) -> TriageOut:
    return TriageOut(
        category=triage.category,
        priority=triage.priority,
        summary_en=triage.summary_en,
        summary_ar=triage.summary_ar,
        confidence=triage.confidence,
        source=triage.source,
    )


async def _triage(services: Services, description: str, location: ResolvedLocation, hint: Category | None) -> Triage:
    return await services.triage.triage(
        description,
        location_en=location.label_en,
        location_ar=location.label_ar,
        month=utcnow().month,
        context=f"{location.location_type.value}: {location.area_label or 'apartment'}",
        hint=hint,
    )


# ---------------------------------------------------------------------------------------------
# Create & preview
# ---------------------------------------------------------------------------------------------


async def preview(
    services: Services, db: AsyncSession, principal: Principal, body: TicketPreviewIn
) -> TicketPreviewOut:
    """Live help while the resident types: suggested category/priority and possible duplicates."""
    location = await resolve_location(
        db,
        principal,
        location_type=body.location_type,
        unit_id=body.unit_id,
        tower_id=body.tower_id,
        area_label=body.area_label,
    )
    triage = await _triage(services, body.description, location, body.category)
    category = body.category or triage.category
    vector = await _embed(services, _embedding_text(body.description, category, location))
    similar = (
        await find_similar(
            services,
            db,
            vector=vector,
            tower_id=location.tower.id,
            unit_id=location.unit.id if location.unit else None,
            category=category,
        )
        if vector is not None
        else []
    )
    return TicketPreviewOut(triage=_triage_out(triage), similar=similar)


async def create_ticket(
    services: Services, db: AsyncSession, principal: Principal, body: TicketCreate
) -> TicketCreated:
    if principal.role == Role.TECHNICIAN:
        raise ForbiddenError("Technicians update tickets; ask a manager to log new ones", code="ROLE_FORBIDDEN")
    location = await resolve_location(
        db,
        principal,
        location_type=body.location_type,
        unit_id=body.unit_id,
        tower_id=body.tower_id,
        area_label=body.area_label,
    )
    triage = await _triage(services, body.description, location, body.category)
    category = body.category or triage.category
    vector = await _embed(services, _embedding_text(body.description, category, location))
    now = utcnow()

    ticket = Ticket(
        org_id=location.tower.org_id,
        tower_id=location.tower.id,
        unit_id=location.unit.id if location.unit else None,
        title=triage.summary_en[:160],
        description=body.description.strip(),
        category=category,
        priority=triage.priority,
        status=Status.OPEN,
        location_type=body.location_type,
        area_label=location.area_label,
        preferred_date=body.preferred_date,
        preferred_window=body.preferred_window,
        created_by=principal.user_id,
        sla_due_at=domain.sla_due_at(now, triage.priority),
        triage_source=triage.source,
        ai_category=triage.category,
        ai_priority=triage.priority,
        ai_confidence=triage.confidence,
        summary_en=triage.summary_en,
        summary_ar=triage.summary_ar,
    )
    if vector is not None:
        ticket.embedding = vector
        ticket.embedding_model = services.embedder.model_name
    db.add(ticket)
    await db.flush()

    similar = (
        await find_similar(
            services,
            db,
            vector=vector,
            tower_id=ticket.tower_id,
            unit_id=ticket.unit_id,
            category=category,
            exclude=ticket.id,
        )
        if vector is not None
        else []
    )

    _add_event(db, ticket, principal.user_id, "created", {"location": location.label_en, "category": category.value})
    _add_event(
        db,
        ticket,
        None,
        "triaged",
        {
            "source": triage.source,
            "category": triage.category.value,
            "priority": triage.priority.value,
            "confidence": triage.confidence,
            "slaHours": int(domain.SLA_TARGETS[triage.priority].total_seconds() // 3600),
        },
    )
    if similar:
        _add_event(db, ticket, None, "possible_duplicates", {"numbers": [s.number for s in similar]})

    previous = await _count_recent_same_fault(db, ticket)
    if is_recurring(previous):
        ticket.recurring_flag = True
        _add_event(db, ticket, None, "recurring_fault", {"count": previous + 1, "windowDays": RECURRING_WINDOW.days})

    await enqueue(db, "ticket.auto_assign", {"ticket_id": str(ticket.id)}, dedupe_key=f"auto_assign:{ticket.id}")
    await publish(
        db,
        type="ticket.created",
        org_id=ticket.org_id,
        tower_id=ticket.tower_id,
        roles=MANAGER_ROLES,
        data={"id": ticket.id, "number": ticket.number, "title": ticket.title, "priority": ticket.priority.value},
    )
    await db.commit()
    detail = await get_ticket_detail(services, db, principal, ticket.id)
    return TicketCreated(ticket=detail, similar=similar)


async def _count_recent_same_fault(db: AsyncSession, ticket: Ticket) -> int:
    same_asset = (
        Ticket.unit_id == ticket.unit_id
        if ticket.unit_id is not None
        else and_(
            Ticket.tower_id == ticket.tower_id, func.lower(Ticket.area_label) == (ticket.area_label or "").lower()
        )
    )
    count = await db.scalar(
        select(func.count())
        .select_from(Ticket)
        .where(
            same_asset,
            Ticket.category == ticket.category,
            Ticket.id != ticket.id,
            Ticket.created_at > utcnow() - RECURRING_WINDOW,
            Ticket.duplicate_of.is_(None),
        )
    )
    return int(count or 0)


def _add_event(db: AsyncSession, ticket: Ticket, actor_id: uuid.UUID | None, type_: str, data: dict[str, Any]) -> None:
    db.add(TicketEvent(org_id=ticket.org_id, ticket_id=ticket.id, actor_id=actor_id, type=type_, data=data))


# ---------------------------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------------------------


def _ticket_select() -> Select[Ticket, str, str, User, User, Any]:
    followers = (
        select(func.count()).select_from(TicketFollower).where(TicketFollower.ticket_id == Ticket.id).scalar_subquery()
    )
    return (
        select(Ticket, Tower.name, Unit.number, Assignee, Reporter, followers.label("followers"))
        .join(Tower, Tower.id == Ticket.tower_id)
        .outerjoin(Unit, Unit.id == Ticket.unit_id)
        .outerjoin(Assignee, Assignee.id == Ticket.assigned_to)
        .outerjoin(Reporter, Reporter.id == Ticket.created_by)
    )


def _user_ref(user: User | None) -> UserRef | None:
    return UserRef(id=user.id, name=user.name, role=user.role) if user is not None else None


def _sla_fields(ticket: Ticket, now: datetime) -> tuple[datetime, domain.SlaState]:
    paused = domain.paused_total(timedelta(seconds=ticket.sla_paused_seconds), ticket.on_hold_since, now)
    due = ticket.sla_due_at + paused
    state = domain.sla_state(
        created_at=ticket.created_at,
        priority=ticket.priority,
        now=now,
        resolved_at=ticket.resolved_at,
        paused=paused,
    )
    return due, state


def _to_out(row: Any, now: datetime) -> dict[str, Any]:
    ticket: Ticket = row[0]
    due, state = _sla_fields(ticket, now)
    return {
        "id": ticket.id,
        "number": ticket.number,
        "title": ticket.title,
        "category": ticket.category,
        "priority": ticket.priority,
        "status": ticket.status,
        "tower_id": ticket.tower_id,
        "tower_name": row[1],
        "unit_id": ticket.unit_id,
        "unit_number": row[2],
        "location_type": ticket.location_type,
        "area_label": ticket.area_label,
        "location_label": location_label(ticket.location_type, row[2], ticket.area_label),
        "summary_en": ticket.summary_en,
        "summary_ar": ticket.summary_ar,
        "triage_source": ticket.triage_source,
        "assignee": _user_ref(row[3]),
        "reporter": _user_ref(row[4]),
        "created_at": ticket.created_at,
        "updated_at": ticket.updated_at,
        "sla_due_at": due,
        "sla_state": state,
        "sla_breached": ticket.sla_breached,
        "escalation_level": ticket.escalation_level,
        "recurring_flag": ticket.recurring_flag,
        "followers_count": int(row[5] or 0),
        "rating": ticket.rating,
    }


def _visibility_clause(principal: Principal) -> Any:
    """Row-level security already limits rows to the caller's org and towers; this narrows further
    for roles that should only see their own tickets."""
    if principal.role in MANAGER_ROLES or principal.role == Role.TECHNICIAN:
        return None
    followed = exists().where(TicketFollower.ticket_id == Ticket.id, TicketFollower.user_id == principal.user_id)
    if principal.role == Role.RESIDENT:
        return or_(
            Ticket.created_by == principal.user_id, Ticket.unit_id.in_(principal.unit_ids or [uuid.uuid4()]), followed
        )
    return Ticket.created_by == principal.user_id


async def list_tickets(db: AsyncSession, principal: Principal, filters: TicketFilters) -> tuple[list[TicketOut], int]:
    stmt = _ticket_select()
    conditions: list[Any] = []
    visibility = _visibility_clause(principal)
    if visibility is not None:
        conditions.append(visibility)
    if filters.assigned_to_me:
        conditions.append(Ticket.assigned_to == principal.user_id)
    if filters.status is not None:
        conditions.append(Ticket.status == filters.status)
    if filters.active is True:
        conditions.append(Ticket.status.in_(list(ACTIVE_STATUSES)))
    elif filters.active is False:
        conditions.append(Ticket.status.notin_(list(ACTIVE_STATUSES)))
    if filters.tower_id is not None:
        conditions.append(Ticket.tower_id == filters.tower_id)
    if filters.category is not None:
        conditions.append(Ticket.category == filters.category)
    if filters.priority is not None:
        conditions.append(Ticket.priority == filters.priority)
    if filters.breached is not None:
        conditions.append(Ticket.sla_breached.is_(filters.breached))
    if filters.q:
        term = f"%{filters.q.strip()}%"
        number = filters.q.strip().lstrip("#").removeprefix("T-")
        search: list[ColumnElement[bool]] = [
            Ticket.title.ilike(term),
            Ticket.description.ilike(term),
            Ticket.area_label.ilike(term),
            Unit.number.ilike(term),
        ]
        if number.isdigit():
            search.append(Ticket.number == int(number))
        conditions.append(or_(*search))
    count_stmt = select(func.count(Ticket.id)).select_from(Ticket).outerjoin(Unit, Unit.id == Ticket.unit_id)
    if conditions:
        stmt = stmt.where(*conditions)
        count_stmt = count_stmt.where(*conditions)
    total = int(await db.scalar(count_stmt) or 0)
    priority_rank = func.array_position(text("ARRAY['emergency','high','normal','low']::varchar[]"), Ticket.priority)
    stmt = stmt.order_by(
        Ticket.status.in_(list(ACTIVE_STATUSES)).desc(),
        priority_rank,
        Ticket.created_at.desc(),
    )
    stmt = stmt.limit(filters.page_size).offset((filters.page - 1) * filters.page_size)
    now = utcnow()
    rows = (await db.execute(stmt)).all()
    return [TicketOut(**_to_out(row, now)) for row in rows], total


async def _load_ticket(
    db: AsyncSession, principal: Principal, ticket_id: uuid.UUID, *, for_update: bool = False
) -> Ticket:
    stmt = select(Ticket).where(Ticket.id == ticket_id)
    visibility = _visibility_clause(principal)
    if visibility is not None:
        stmt = stmt.where(visibility)
    if for_update:
        stmt = stmt.with_for_update(of=Ticket)
    ticket = (await db.execute(stmt)).scalar_one_or_none()
    if ticket is None:
        raise NotFoundError("Ticket not found", code="TICKET_NOT_FOUND")
    return ticket


def attachment_url(services: Services, attachment_id: uuid.UUID) -> str:
    """A relative, time-limited, HMAC-signed URL (the browser loads it through the web proxy)."""
    expires = int(utcnow().timestamp()) + services.settings.attachment_url_ttl_seconds
    signature = hmac_sign(services.settings.jwt_secret, f"att:{attachment_id}:{expires}")
    return f"/api/attachments/{attachment_id}?exp={expires}&sig={signature}"


async def get_ticket_detail(
    services: Services, db: AsyncSession, principal: Principal, ticket_id: uuid.UUID
) -> TicketDetail:
    stmt = _ticket_select().where(Ticket.id == ticket_id)
    visibility = _visibility_clause(principal)
    if visibility is not None:
        stmt = stmt.where(visibility)
    row = (await db.execute(stmt)).first()
    if row is None:
        raise NotFoundError("Ticket not found", code="TICKET_NOT_FOUND")
    ticket: Ticket = row[0]
    base = _to_out(row, utcnow())

    actor = aliased(User, name="actor")
    events = (
        await db.execute(
            select(TicketEvent, actor)
            .outerjoin(actor, actor.id == TicketEvent.actor_id)
            .where(TicketEvent.ticket_id == ticket.id)
            .order_by(TicketEvent.created_at, TicketEvent.id)
        )
    ).all()
    is_staff = principal.role != Role.RESIDENT
    comment_stmt = (
        select(TicketComment, actor)
        .outerjoin(actor, actor.id == TicketComment.author_id)
        .where(TicketComment.ticket_id == ticket.id)
        .order_by(TicketComment.created_at)
    )
    if not is_staff:
        comment_stmt = comment_stmt.where(TicketComment.internal.is_(False))
    comments = (await db.execute(comment_stmt)).all()
    attachments = (
        (await db.execute(select(Attachment).where(Attachment.ticket_id == ticket.id).order_by(Attachment.created_at)))
        .scalars()
        .all()
    )
    following = bool(
        await db.scalar(
            select(func.count())
            .select_from(TicketFollower)
            .where(TicketFollower.ticket_id == ticket.id, TicketFollower.user_id == principal.user_id)
        )
    )
    return TicketDetail(
        **base,
        description=ticket.description,
        preferred_date=ticket.preferred_date,
        preferred_window=ticket.preferred_window,
        ai_category=ticket.ai_category,
        ai_priority=ticket.ai_priority,
        ai_confidence=ticket.ai_confidence,
        triage_overridden=ticket.triage_overridden,
        duplicate_of=ticket.duplicate_of,
        rating_comment=ticket.rating_comment,
        first_response_at=ticket.first_response_at,
        resolved_at=ticket.resolved_at,
        closed_at=ticket.closed_at,
        on_hold_since=ticket.on_hold_since,
        events=[
            TicketEventOut(
                id=event.id, type=event.type, actor=_user_ref(actor), data=event.data or {}, created_at=event.created_at
            )
            for event, actor in events
            if is_staff or event.type not in {"possible_duplicates"}
        ],
        comments=[
            CommentOut(
                id=comment.id,
                author=_user_ref(author),
                body=comment.body,
                internal=comment.internal,
                created_at=comment.created_at,
            )
            for comment, author in comments
        ],
        attachments=[
            AttachmentOut(
                id=attachment.id,
                filename=attachment.filename,
                content_type=attachment.content_type,
                size_bytes=attachment.size_bytes,
                url=attachment_url(services, attachment.id),
                comment_id=attachment.comment_id,
                created_at=attachment.created_at,
            )
            for attachment in attachments
        ],
        allowed_actions=_allowed_actions(ticket, principal),
        is_following=following,
    )


def _allowed_actions(ticket: Ticket, principal: Principal) -> list[Action]:
    actions = domain.allowed_actions(ticket.status, principal.role)
    if principal.role == Role.TECHNICIAN and ticket.assigned_to != principal.user_id:
        return []
    if principal.role == Role.RESIDENT and ticket.created_by != principal.user_id:
        return []
    return actions


# ---------------------------------------------------------------------------------------------
# Workflow
# ---------------------------------------------------------------------------------------------


async def transition(
    services: Services, db: AsyncSession, principal: Principal, ticket_id: uuid.UUID, body: TransitionIn
) -> TicketDetail:
    ticket = await _load_ticket(db, principal, ticket_id, for_update=True)
    if principal.role == Role.TECHNICIAN and ticket.assigned_to != principal.user_id:
        raise ForbiddenError("This job is assigned to another technician", code="NOT_ASSIGNEE")
    if principal.role == Role.RESIDENT and ticket.created_by != principal.user_id:
        raise ForbiddenError("Only the resident who reported this can confirm or reopen it", code="NOT_REPORTER")
    try:
        target = domain.next_status(ticket.status, body.action, principal.role)
    except domain.TransitionError as exc:
        status = 403 if exc.code == "FORBIDDEN_TRANSITION" else 409
        raise AppError(str(exc), code=exc.code, status_code=status) from exc

    now = utcnow()
    previous = ticket.status
    data: dict[str, Any] = {"from": previous.value, "to": target.value, "action": body.action.value}
    if body.note:
        data["note"] = body.note
    extra_users: set[uuid.UUID] = set()

    if body.action == Action.ASSIGN:
        if body.technician_id is None:
            raise ValidationFailed("technicianId is required to assign", code="TECHNICIAN_REQUIRED")
        technician = await _eligible_technician(db, ticket, body.technician_id)
        if ticket.assigned_to and ticket.assigned_to != technician.id:
            extra_users.add(ticket.assigned_to)
        ticket.assigned_to = technician.id
        ticket.first_response_at = ticket.first_response_at or now
        data["technician"] = {"id": str(technician.id), "name": technician.name}
        data["auto"] = False
        extra_users.add(technician.id)
    elif body.action == Action.UNASSIGN:
        if ticket.assigned_to:
            extra_users.add(ticket.assigned_to)
        ticket.assigned_to = None
    elif body.action == Action.HOLD:
        if not body.note:
            raise ValidationFailed("Add a note saying what the ticket is waiting for", code="NOTE_REQUIRED")
        ticket.on_hold_since = now
    elif body.action == Action.RESUME:
        _end_hold(ticket, now)
    elif body.action == Action.RESOLVE:
        _end_hold(ticket, now)
        ticket.resolved_at = now
    elif body.action == Action.CLOSE:
        if principal.role == Role.RESIDENT and body.rating is None:
            raise ValidationFailed("Please rate the repair (1-5) to close the ticket", code="RATING_REQUIRED")
        ticket.closed_at = now
        if body.rating is not None:
            ticket.rating = body.rating
            ticket.rating_comment = body.rating_comment
            data["rating"] = body.rating
    elif body.action == Action.REOPEN:
        ticket.reopen_count += 1
        ticket.resolved_at = None
        # The SLA restarts from the reopen at the same priority: the fix did not hold.
        ticket.sla_due_at = domain.sla_due_at(now, ticket.priority)
        ticket.sla_paused_seconds = 0
        ticket.sla_breached = False
        ticket.escalation_level = 0
    elif body.action == Action.CANCEL:
        ticket.closed_at = now
    elif body.action == Action.START:
        ticket.first_response_at = ticket.first_response_at or now

    ticket.status = target
    _add_event(db, ticket, principal.user_id, "status_changed", data)
    if body.action == Action.REOPEN and ticket.assigned_to:
        await enqueue(db, "ticket.auto_assign", {"ticket_id": str(ticket.id), "prefer": str(ticket.assigned_to)})
    await _notify_ticket(
        db, ticket, "ticket.updated", {"action": body.action.value, "status": target.value}, extra_users
    )
    await db.commit()
    return await get_ticket_detail(services, db, principal, ticket.id)


def _end_hold(ticket: Ticket, now: datetime) -> None:
    if ticket.on_hold_since is not None:
        ticket.sla_paused_seconds += max(int((now - ticket.on_hold_since).total_seconds()), 0)
        ticket.on_hold_since = None


async def _eligible_technician(db: AsyncSession, ticket: Ticket, technician_id: uuid.UUID) -> User:
    technician = await db.get(User, technician_id)
    if technician is None or technician.role != Role.TECHNICIAN or not technician.is_active:
        raise NotFoundError("Technician not found", code="TECHNICIAN_NOT_FOUND")
    covers = await db.scalar(
        select(func.count())
        .select_from(UserTower)
        .where(UserTower.user_id == technician.id, UserTower.tower_id == ticket.tower_id)
    )
    if not covers:
        raise ConflictError(f"{technician.name} does not cover this tower", code="TECHNICIAN_WRONG_TOWER")
    return technician


async def _notify_ticket(
    db: AsyncSession, ticket: Ticket, type_: str, data: dict[str, Any], extra_users: Iterable[uuid.UUID] = ()
) -> None:
    payload = {"id": ticket.id, "number": ticket.number, "status": ticket.status.value, **data}
    await publish(db, type=type_, org_id=ticket.org_id, tower_id=ticket.tower_id, roles=MANAGER_ROLES, data=payload)
    followers = (
        (await db.execute(select(TicketFollower.user_id).where(TicketFollower.ticket_id == ticket.id))).scalars().all()
    )
    users = {*followers, *extra_users}
    if ticket.created_by:
        users.add(ticket.created_by)
    if ticket.assigned_to:
        users.add(ticket.assigned_to)
    if users:
        await publish(db, type=type_, org_id=ticket.org_id, user_ids=users, data=payload)


async def override_triage(
    services: Services, db: AsyncSession, principal: Principal, ticket_id: uuid.UUID, body: TriageOverrideIn
) -> TicketDetail:
    ticket = await _load_ticket(db, principal, ticket_id, for_update=True)
    changes: dict[str, Any] = {}
    if body.category and body.category != ticket.category:
        changes["category"] = {"from": ticket.category.value, "to": body.category.value}
        ticket.category = body.category
    if body.priority and body.priority != ticket.priority:
        changes["priority"] = {"from": ticket.priority.value, "to": body.priority.value}
        ticket.priority = body.priority
        ticket.sla_due_at = domain.sla_due_at(ticket.created_at, body.priority)
        now = utcnow()
        due, _ = _sla_fields(ticket, now)
        if now <= due:
            ticket.sla_breached = False
            ticket.escalation_level = 0
    if not changes:
        return await get_ticket_detail(services, db, principal, ticket.id)
    ticket.triage_overridden = True
    _add_event(db, ticket, principal.user_id, "triage_overridden", changes)
    await _notify_ticket(db, ticket, "ticket.updated", {"action": "triage_overridden"})
    await db.commit()
    return await get_ticket_detail(services, db, principal, ticket.id)


async def add_comment(
    services: Services, db: AsyncSession, principal: Principal, ticket_id: uuid.UUID, body: CommentIn
) -> TicketDetail:
    ticket = await _load_ticket(db, principal, ticket_id)
    internal = body.internal and principal.role != Role.RESIDENT
    comment = TicketComment(
        org_id=ticket.org_id,
        ticket_id=ticket.id,
        author_id=principal.user_id,
        body=body.body.strip(),
        internal=internal,
    )
    db.add(comment)
    await db.flush()
    if principal.role != Role.RESIDENT and ticket.first_response_at is None:
        ticket.first_response_at = utcnow()
    _add_event(db, ticket, principal.user_id, "comment", {"commentId": str(comment.id), "internal": internal})
    await _notify_ticket(db, ticket, "ticket.comment", {"internal": internal})
    await db.commit()
    return await get_ticket_detail(services, db, principal, ticket.id)


async def add_attachment(
    services: Services,
    db: AsyncSession,
    principal: Principal,
    ticket_id: uuid.UUID,
    *,
    filename: str,
    content_type: str,
    data: bytes,
) -> AttachmentOut:
    ticket = await _load_ticket(db, principal, ticket_id)
    if content_type not in ALLOWED_IMAGE_TYPES:
        raise AppError("Only JPEG, PNG or WebP photos can be attached", code="UNSUPPORTED_FILE", status_code=415)
    if len(data) > MAX_ATTACHMENT_BYTES:
        raise AppError("Photos must be 3 MB or smaller", code="FILE_TOO_LARGE", status_code=413)
    count = await db.scalar(select(func.count()).select_from(Attachment).where(Attachment.ticket_id == ticket.id))
    if (count or 0) >= 10:
        raise ConflictError("A ticket can have at most 10 photos", code="TOO_MANY_ATTACHMENTS")
    attachment = Attachment(
        org_id=ticket.org_id,
        ticket_id=ticket.id,
        uploaded_by=principal.user_id,
        filename=filename[:200] or "photo",
        content_type=content_type,
        size_bytes=len(data),
        data=data,
    )
    db.add(attachment)
    await db.flush()
    _add_event(db, ticket, principal.user_id, "photo_added", {"attachmentId": str(attachment.id)})
    await _notify_ticket(db, ticket, "ticket.updated", {"action": "photo_added"})
    await db.commit()
    return AttachmentOut(
        id=attachment.id,
        filename=attachment.filename,
        content_type=attachment.content_type,
        size_bytes=attachment.size_bytes,
        url=attachment_url(services, attachment.id),
        comment_id=None,
        created_at=attachment.created_at or utcnow(),
    )


async def join_ticket(services: Services, db: AsyncSession, principal: Principal, ticket_id: uuid.UUID) -> TicketDetail:
    """A resident adds themselves to an existing report instead of filing a duplicate."""
    ticket = (await db.execute(select(Ticket).where(Ticket.id == ticket_id))).scalar_one_or_none()
    if ticket is None or ticket.status not in ACTIVE_STATUSES:
        raise NotFoundError("That ticket is no longer open", code="TICKET_NOT_FOUND")
    already = await db.get(TicketFollower, (ticket.id, principal.user_id))
    if already is None and ticket.created_by != principal.user_id:
        db.add(TicketFollower(ticket_id=ticket.id, user_id=principal.user_id, org_id=ticket.org_id))
        _add_event(db, ticket, principal.user_id, "joined", {"name": principal.name})
        await _notify_ticket(db, ticket, "ticket.updated", {"action": "joined"})
        await db.commit()
    return await get_ticket_detail(services, db, principal, ticket.id)


async def technician_options(db: AsyncSession, ticket: Ticket) -> list[TechnicianOption]:
    load = (
        select(func.count())
        .select_from(Ticket)
        .where(Ticket.assigned_to == User.id, Ticket.status.in_(list(ACTIVE_STATUSES)))
        .correlate(User)
        .scalar_subquery()
    )
    rows = (
        await db.execute(
            select(User, load.label("open_jobs"))
            .join(UserTower, UserTower.user_id == User.id)
            .where(UserTower.tower_id == ticket.tower_id, User.role == Role.TECHNICIAN, User.is_active.is_(True))
            .order_by(User.name)
        )
    ).all()
    options = [
        TechnicianOption(
            id=user.id,
            name=user.name,
            skills=list(user.skills or []),
            open_jobs=int(open_jobs or 0),
            matches_category=ticket.category.value in (user.skills or []),
        )
        for user, open_jobs in rows
    ]
    return sorted(options, key=lambda o: (not o.matches_category, o.open_jobs, o.name))


async def load_ticket_for(db: AsyncSession, principal: Principal, ticket_id: uuid.UUID) -> Ticket:
    return await _load_ticket(db, principal, ticket_id)


# ---------------------------------------------------------------------------------------------
# Background jobs (system role)
# ---------------------------------------------------------------------------------------------


_AUTO_ASSIGN_SQL = text(
    """
    SELECT u.id, u.name,
           (SELECT count(*) FROM tickets t
             WHERE t.assigned_to = u.id AND t.status = ANY(:active)) AS open_jobs
      FROM users u
      JOIN user_towers ut ON ut.user_id = u.id AND ut.tower_id = :tower
     WHERE u.org_id = :org AND u.role = 'technician' AND u.is_active AND :category = ANY(u.skills)
     ORDER BY (u.id = CAST(:prefer AS uuid)) DESC NULLS LAST, open_jobs, u.name
     LIMIT 1
    """
)


async def auto_assign_job(services: Services, payload: dict[str, Any]) -> None:
    """Picks the least-loaded technician with the right skill who covers the tower."""
    async with services.db.system_session() as db:
        ticket = await db.get(Ticket, uuid.UUID(payload["ticket_id"]), with_for_update=True)
        if (
            ticket is None
            or ticket.status not in (Status.OPEN, Status.REOPENED)
            or (ticket.status == Status.OPEN and ticket.assigned_to is not None)
        ):
            return
        candidate = (
            (
                await db.execute(
                    _AUTO_ASSIGN_SQL,
                    {
                        "tower": ticket.tower_id,
                        "org": ticket.org_id,
                        "category": ticket.category.value,
                        "active": _ACTIVE_VALUES,
                        "prefer": payload.get("prefer"),
                    },
                )
            )
            .mappings()
            .first()
        )
        if candidate is None:
            _add_event(
                db,
                ticket,
                None,
                "auto_assign_skipped",
                {"reason": f"No technician with {ticket.category.value} skills covers this tower"},
            )
            await _notify_ticket(db, ticket, "ticket.updated", {"action": "needs_assignment"})
            await db.commit()
            return
        previous = ticket.status
        ticket.assigned_to = candidate["id"]
        ticket.status = Status.ASSIGNED
        ticket.first_response_at = ticket.first_response_at or utcnow()
        _add_event(
            db,
            ticket,
            None,
            "status_changed",
            {
                "from": previous.value,
                "to": Status.ASSIGNED.value,
                "action": "assign",
                "auto": True,
                "technician": {"id": str(candidate["id"]), "name": candidate["name"]},
                "openJobs": int(candidate["open_jobs"]),
                "reason": f"{ticket.category.value} skill, covers tower, lowest open jobs ({candidate['open_jobs']})",
            },
        )
        await _notify_ticket(db, ticket, "ticket.updated", {"action": "auto_assigned"}, {candidate["id"]})
        await db.commit()


_BREACH_SQL = text(
    """
    SELECT id FROM tickets
     WHERE status = ANY(:active) AND NOT sla_breached AND on_hold_since IS NULL
       AND sla_due_at + make_interval(secs => sla_paused_seconds) < now()
     ORDER BY sla_due_at
     LIMIT 200
     FOR UPDATE SKIP LOCKED
    """
)
_ESCALATE_SQL = text(
    """
    SELECT id FROM tickets
     WHERE status = ANY(:active) AND sla_breached AND escalation_level = 1 AND on_hold_since IS NULL
       AND sla_due_at + make_interval(secs => sla_paused_seconds)
           + (sla_due_at - created_at) < now()
     LIMIT 200
     FOR UPDATE SKIP LOCKED
    """
)


async def sla_scan_job(services: Services, _payload: dict[str, Any]) -> None:
    """Flags SLA breaches and escalates: level 1 -> property managers, level 2 -> org admins."""
    async with services.db.system_session() as db:
        breached_ids = (await db.execute(_BREACH_SQL, {"active": _ACTIVE_VALUES})).scalars().all()
        escalate_ids = (await db.execute(_ESCALATE_SQL, {"active": _ACTIVE_VALUES})).scalars().all()
        now = utcnow()
        for ticket_id in breached_ids:
            ticket = await db.get(Ticket, ticket_id)
            if ticket is None:
                continue
            ticket.sla_breached = True
            ticket.sla_breached_at = now
            ticket.escalation_level = 1
            _add_event(
                db, ticket, None, "sla_breached", {"priority": ticket.priority.value, "escalatedTo": "property_manager"}
            )
            await _notify_ticket(db, ticket, "ticket.sla_breached", {"priority": ticket.priority.value})
            await enqueue(
                db,
                "notify.escalation",
                {"ticket_id": str(ticket.id), "level": 1},
                dedupe_key=f"escalation:{ticket.id}:1:{ticket.reopen_count}",
            )
        for ticket_id in escalate_ids:
            ticket = await db.get(Ticket, ticket_id)
            if ticket is None:
                continue
            ticket.escalation_level = 2
            _add_event(db, ticket, None, "escalated", {"level": 2, "escalatedTo": "org_admin"})
            await _notify_ticket(db, ticket, "ticket.escalated", {"level": 2})
            await enqueue(
                db,
                "notify.escalation",
                {"ticket_id": str(ticket.id), "level": 2},
                dedupe_key=f"escalation:{ticket.id}:2:{ticket.reopen_count}",
            )
        await db.commit()
    if breached_ids or escalate_ids:
        log.info("sla_scan", breached=len(breached_ids), escalated=len(escalate_ids))


async def escalation_email_job(services: Services, payload: dict[str, Any]) -> None:
    """Mock e-mail: printed to the log instead of sent."""
    async with services.db.system_session() as db:
        ticket = await db.get(Ticket, uuid.UUID(payload["ticket_id"]))
        if ticket is None:
            return
        level = int(payload.get("level", 1))
        role = Role.PROPERTY_MANAGER if level == 1 else Role.ORG_ADMIN
        recipients_stmt = select(User.email).where(
            User.org_id == ticket.org_id, User.role == role, User.is_active.is_(True)
        )
        if role == Role.PROPERTY_MANAGER:
            recipients_stmt = recipients_stmt.join(UserTower, UserTower.user_id == User.id).where(
                UserTower.tower_id == ticket.tower_id
            )
        recipients = (await db.execute(recipients_stmt)).scalars().all()
    log.info(
        "email_sent",
        mock=True,
        to=list(recipients),
        subject=f"[SLA breach L{level}] T-{ticket.number}: {ticket.title}",
        link=f"/en/tickets/{ticket.id}",
    )


async def auto_close_job(services: Services, _payload: dict[str, Any]) -> None:
    """Resolved tickets the resident never confirmed are closed after 72 hours."""
    async with services.db.system_session() as db:
        tickets = (
            (
                await db.execute(
                    select(Ticket)
                    .where(Ticket.status == Status.RESOLVED, Ticket.resolved_at < utcnow() - timedelta(hours=72))
                    .limit(200)
                    .with_for_update(skip_locked=True)
                )
            )
            .scalars()
            .all()
        )
        for ticket in tickets:
            ticket.status = Status.CLOSED
            ticket.closed_at = utcnow()
            _add_event(db, ticket, None, "status_changed", {"from": "resolved", "to": "closed", "action": "auto_close"})
        await db.commit()


async def embeddings_backfill_job(services: Services, _payload: dict[str, Any]) -> None:
    """Embeds recent active tickets that have no vector from the current model (created while the
    model was loading, seeded, or embedded by a different provider before a switch)."""
    if not services.embedder.ready:
        await services.embedder.warm_up()
    model = services.embedder.model_name
    async with services.db.system_session() as db:
        rows = (
            await db.execute(
                select(Ticket, Tower, Unit)
                .join(Tower, Tower.id == Ticket.tower_id)
                .outerjoin(Unit, Unit.id == Ticket.unit_id)
                .where(
                    Ticket.status.in_(_ACTIVE_VALUES),
                    Ticket.created_at > utcnow() - timedelta(days=14),
                    or_(Ticket.embedding_model.is_(None), Ticket.embedding_model != model),
                )
                .limit(256)
                .with_for_update(of=Ticket, skip_locked=True)
            )
        ).all()
        if not rows:
            return
        texts = [
            _embedding_text(
                ticket.description,
                ticket.category,
                ResolvedLocation(tower, unit, ticket.location_type, ticket.area_label),
            )
            for ticket, tower, unit in rows
        ]
        vectors = await services.embedder.embed(texts)
        for (ticket, _, _), vector in zip(rows, vectors, strict=True):
            ticket.embedding = vector
            ticket.embedding_model = model
        await db.commit()
    log.info("embeddings_backfilled", count=len(rows), model=model)


def as_utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)
