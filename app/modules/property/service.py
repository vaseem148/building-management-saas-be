"""Towers, the units directory, resident invites and the staff list."""

from __future__ import annotations

import uuid
from datetime import timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import utcnow
from app.core.errors import ConflictError, ForbiddenError, NotFoundError
from app.core.logging import get_logger
from app.core.security import new_opaque_token, sha256_hex
from app.core.tenancy import Principal, Role
from app.modules.auth.models import User
from app.modules.property.models import Invite, Tower, Unit, UnitResident, UserTower
from app.modules.property.schemas import (
    InviteCreate,
    InviteOut,
    ResidentOut,
    StaffOut,
    StaffTower,
    TowerOut,
    UnitOut,
)
from app.modules.tickets.domain import ACTIVE_STATUSES
from app.modules.tickets.models import Ticket

log = get_logger(__name__)

INVITE_TTL = timedelta(days=7)
_ACTIVE = [status.value for status in ACTIVE_STATUSES]


async def list_towers(db: AsyncSession) -> list[TowerOut]:
    units = select(Unit.tower_id, func.count().label("n")).group_by(Unit.tower_id).subquery()
    residents = (
        select(Unit.tower_id, func.count(func.distinct(UnitResident.user_id)).label("n"))
        .join(UnitResident, UnitResident.unit_id == Unit.id)
        .group_by(Unit.tower_id)
        .subquery()
    )
    tickets = (
        select(Ticket.tower_id, func.count().label("n"))
        .where(Ticket.status.in_(_ACTIVE))
        .group_by(Ticket.tower_id)
        .subquery()
    )
    rows = (
        await db.execute(
            select(
                Tower,
                func.coalesce(units.c.n, 0),
                func.coalesce(residents.c.n, 0),
                func.coalesce(tickets.c.n, 0),
            )
            .outerjoin(units, units.c.tower_id == Tower.id)
            .outerjoin(residents, residents.c.tower_id == Tower.id)
            .outerjoin(tickets, tickets.c.tower_id == Tower.id)
            .order_by(Tower.name)
        )
    ).all()
    return [
        TowerOut(
            id=tower.id,
            name=tower.name,
            name_ar=tower.name_ar,
            code=tower.code,
            community=tower.community,
            community_ar=tower.community_ar,
            floors=tower.floors,
            image_url=tower.image_url,
            lat=tower.lat,
            lng=tower.lng,
            units_count=int(n_units),
            residents_count=int(n_residents),
            open_tickets=int(n_tickets),
        )
        for tower, n_units, n_residents, n_tickets in rows
    ]


async def _units_out(db: AsyncSession, units: list[tuple[Unit, str]]) -> list[UnitOut]:
    ids = [unit.id for unit, _ in units]
    residents: dict[uuid.UUID, list[ResidentOut]] = {unit_id: [] for unit_id in ids}
    open_tickets: dict[uuid.UUID, int] = {}
    invites: dict[uuid.UUID, int] = {}
    if ids:
        rows = await db.execute(
            select(UnitResident, User)
            .join(User, User.id == UnitResident.user_id)
            .where(UnitResident.unit_id.in_(ids))
            .order_by(UnitResident.is_primary.desc(), User.name)
        )
        for link, user in rows.all():
            residents[link.unit_id].append(
                ResidentOut(
                    id=user.id,
                    name=user.name,
                    email=user.email,
                    phone=user.phone,
                    relation=link.relation,
                    is_primary=link.is_primary,
                )
            )
        open_rows = await db.execute(
            select(Ticket.unit_id, func.count())
            .where(Ticket.unit_id.in_(ids), Ticket.status.in_(_ACTIVE))
            .group_by(Ticket.unit_id)
        )
        open_tickets = {unit_id: int(count) for unit_id, count in open_rows if unit_id is not None}
        invites = dict(
            (
                await db.execute(
                    select(Invite.unit_id, func.count())
                    .where(Invite.unit_id.in_(ids), Invite.accepted_at.is_(None), Invite.expires_at > utcnow())
                    .group_by(Invite.unit_id)
                )
            ).all()
        )
    return [
        UnitOut(
            id=unit.id,
            tower_id=unit.tower_id,
            tower_name=tower_name,
            number=unit.number,
            floor=unit.floor,
            unit_type=unit.unit_type,
            size_sqft=unit.size_sqft,
            residents=residents[unit.id],
            open_tickets=int(open_tickets.get(unit.id, 0)),
            pending_invites=int(invites.get(unit.id, 0)),
        )
        for unit, tower_name in units
    ]


async def list_units(
    db: AsyncSession,
    *,
    tower_id: uuid.UUID | None,
    q: str | None,
    vacant: bool | None,
    page: int,
    page_size: int,
) -> tuple[list[UnitOut], int]:
    conditions = []
    if tower_id:
        conditions.append(Unit.tower_id == tower_id)
    if q:
        term = f"%{q.strip()}%"
        resident_match = (
            select(UnitResident.unit_id)
            .join(User, User.id == UnitResident.user_id)
            .where(or_(User.name.ilike(term), User.email.ilike(term)))
        )
        conditions.append(or_(Unit.number.ilike(term), Unit.id.in_(resident_match)))
    if vacant is not None:
        occupied = select(UnitResident.unit_id)
        conditions.append(Unit.id.not_in(occupied) if vacant else Unit.id.in_(occupied))
    total = int(await db.scalar(select(func.count(Unit.id)).where(*conditions)) or 0)
    rows = await db.execute(
        select(Unit, Tower.name)
        .join(Tower, Tower.id == Unit.tower_id)
        .where(*conditions)
        .order_by(Tower.name, Unit.floor, Unit.number)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return await _units_out(db, list(rows)), total


async def get_unit(db: AsyncSession, principal: Principal, unit_id: uuid.UUID) -> UnitOut:
    if principal.role == Role.RESIDENT and unit_id not in principal.unit_ids:
        raise NotFoundError("Unit not found", code="UNIT_NOT_FOUND")
    row = (
        await db.execute(select(Unit, Tower.name).join(Tower, Tower.id == Unit.tower_id).where(Unit.id == unit_id))
    ).first()
    if row is None:
        raise NotFoundError("Unit not found", code="UNIT_NOT_FOUND")
    return (await _units_out(db, [row]))[0]


async def create_invite(db: AsyncSession, principal: Principal, body: InviteCreate) -> InviteOut:
    assert principal.org_id is not None
    row = (
        await db.execute(select(Unit, Tower.name).join(Tower, Tower.id == Unit.tower_id).where(Unit.id == body.unit_id))
    ).first()
    if row is None:
        raise NotFoundError("Unit not found", code="UNIT_NOT_FOUND")
    unit, tower_name = row
    if not principal.can_access_tower(unit.tower_id):
        raise ForbiddenError("You do not manage this tower", code="TOWER_FORBIDDEN")
    email = str(body.email).lower()
    existing = await db.scalar(
        select(func.count())
        .select_from(UnitResident)
        .join(User, User.id == UnitResident.user_id)
        .where(UnitResident.unit_id == unit.id, func.lower(User.email) == email)
    )
    if existing:
        raise ConflictError("This person already lives in the unit", code="ALREADY_RESIDENT")
    token = new_opaque_token(24)
    invite = Invite(
        org_id=principal.org_id,
        unit_id=unit.id,
        email=email,
        name=body.name.strip(),
        relation=body.relation,
        token_hash=sha256_hex(token),
        expires_at=utcnow() + INVITE_TTL,
        created_by=principal.user_id,
    )
    db.add(invite)
    await db.flush()
    await db.refresh(invite)
    await db.commit()
    path = f"/en/invite/{token}"
    # Mock email delivery: the link is written to the log instead of being sent.
    log.info("email_sent", template="resident_invite", to=email, unit=unit.number, tower=tower_name, link=path)
    return InviteOut(
        id=invite.id,
        unit_id=unit.id,
        unit_number=unit.number,
        tower_name=tower_name,
        email=invite.email,
        name=invite.name,
        relation=invite.relation,
        expires_at=invite.expires_at,
        accepted_at=None,
        created_at=invite.created_at,
        invite_path=path,
    )


async def list_invites(db: AsyncSession, unit_id: uuid.UUID | None) -> list[InviteOut]:
    stmt = (
        select(Invite, Unit.number, Tower.name)
        .join(Unit, Unit.id == Invite.unit_id)
        .join(Tower, Tower.id == Unit.tower_id)
        .order_by(Invite.created_at.desc())
        .limit(100)
    )
    if unit_id:
        stmt = stmt.where(Invite.unit_id == unit_id)
    rows = await db.execute(stmt)
    return [
        InviteOut(
            id=invite.id,
            unit_id=invite.unit_id,
            unit_number=number,
            tower_name=tower_name,
            email=invite.email,
            name=invite.name,
            relation=invite.relation,
            expires_at=invite.expires_at,
            accepted_at=invite.accepted_at,
            created_at=invite.created_at,
        )
        for invite, number, tower_name in rows
    ]


async def cancel_invite(db: AsyncSession, invite_id: uuid.UUID) -> None:
    invite = await db.get(Invite, invite_id)
    if invite is None:
        raise NotFoundError("Invite not found", code="INVITE_NOT_FOUND")
    if invite.accepted_at is not None:
        raise ConflictError("This invite was already accepted", code="INVITE_ACCEPTED")
    await db.delete(invite)
    await db.commit()


async def list_staff(db: AsyncSession, role: Role | None) -> list[StaffOut]:
    stmt = select(User).where(
        User.role.in_([Role.ORG_ADMIN, Role.PROPERTY_MANAGER, Role.TECHNICIAN, Role.SECURITY_GUARD]),
        User.is_active.is_(True),
    )
    if role:
        stmt = stmt.where(User.role == role)
    users = (await db.execute(stmt.order_by(User.role, User.name))).scalars().all()
    ids = [user.id for user in users]
    towers: dict[uuid.UUID, list[StaffTower]] = {user_id: [] for user_id in ids}
    jobs: dict[uuid.UUID, int] = {}
    if ids:
        rows = await db.execute(
            select(UserTower.user_id, Tower.id, Tower.name)
            .join(Tower, Tower.id == UserTower.tower_id)
            .where(UserTower.user_id.in_(ids))
            .order_by(Tower.name)
        )
        for user_id, tower_id, name in rows:
            towers[user_id].append(StaffTower(id=tower_id, name=name))
        job_rows = await db.execute(
            select(Ticket.assigned_to, func.count())
            .where(Ticket.assigned_to.in_(ids), Ticket.status.in_(_ACTIVE))
            .group_by(Ticket.assigned_to)
        )
        jobs = {user_id: int(count) for user_id, count in job_rows if user_id is not None}
    return [
        StaffOut(
            id=user.id,
            name=user.name,
            email=user.email,
            phone=user.phone,
            role=user.role,
            skills=list(user.skills or []),
            towers=towers[user.id],
            open_jobs=int(jobs.get(user.id, 0)),
        )
        for user in users
    ]
