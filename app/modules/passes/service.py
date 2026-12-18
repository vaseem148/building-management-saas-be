"""Visitor passes, the gate (online and offline), walk-in approvals and the blacklist.

The server is the authority on admissions. A single-entry pass is consumed by one conditional
UPDATE (`... WHERE status = 'active' AND used_count = 0 ...`): under any amount of concurrency,
PostgreSQL's row lock lets exactly one request match and every other one sees the pass as used.
Offline check-ins are replayed through the same path when the gate reconnects; if the pass was
already used, the event is stored as a flagged duplicate for the audit log.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import dubai_day_bounds, utcnow
from app.core.errors import ConflictError, ForbiddenError, NotFoundError
from app.core.logging import get_logger
from app.core.metrics import GATE_CHECKINS
from app.core.realtime import publish
from app.core.security import human_code, new_opaque_token
from app.core.services import Services
from app.core.tenancy import MANAGER_ROLES, Principal, Role
from app.modules.auth.models import User
from app.modules.passes.models import (
    BlacklistEntry,
    GateEvent,
    GateEventKind,
    GateResult,
    PassStatus,
    Purpose,
    Visit,
    VisitorPass,
    WalkInRequest,
    WalkInStatus,
)
from app.modules.passes.schemas import (
    BlacklistCreate,
    BlacklistOut,
    BundlePass,
    CheckInResult,
    GateBundle,
    GateEventOut,
    GateUnitOut,
    OfflineEvent,
    PassCreate,
    PassOut,
    PublicKeyOut,
    PublicPassOut,
    SyncOut,
    VisitOut,
    WalkInOut,
)
from app.modules.passes.signing import InvalidPassToken, sign_pass, verify_pass_token
from app.modules.property.models import Tower, Unit, UnitResident

log = get_logger(__name__)

GATE_ROLES = frozenset({Role.SECURITY_GUARD, *MANAGER_ROLES})
WALK_IN_TTL = timedelta(minutes=5)

_MESSAGES: dict[GateResult, str] = {
    GateResult.ACCEPTED: "Access granted",
    GateResult.DUPLICATE: "Already admitted: this single-entry pass was used before this offline scan",
    GateResult.ALREADY_USED: "This single-entry pass has already been used",
    GateResult.REVOKED: "This pass was revoked by the resident",
    GateResult.EXPIRED: "This pass has expired",
    GateResult.NOT_YET_VALID: "This pass is not valid yet",
    GateResult.WRONG_TOWER: "This pass is for a different tower",
    GateResult.INVALID_SIGNATURE: "Invalid or forged pass",
    GateResult.BLACKLISTED: "Visitor is on the blacklist: deny entry and call the supervisor",
    GateResult.UNKNOWN: "Pass not found",
}


def _normalize_code(code: str) -> str:
    raw = re.sub(r"[^A-Za-z0-9]", "", code).upper()
    return f"{raw[:3]}-{raw[3:]}" if len(raw) > 3 else raw


def _normalize_phone(phone: str | None) -> str | None:
    if not phone:
        return None
    digits = re.sub(r"\D", "", phone)
    return digits[-9:] if digits else None


def _normalize_plate(plate: str | None) -> str | None:
    return re.sub(r"[^A-Za-z0-9]", "", plate).upper() if plate else None


def mask_unit(number: str) -> str:
    return f"{number[:-2]}••" if len(number) >= 3 else "••"


def _ensure_gate_access(principal: Principal, tower_id: uuid.UUID) -> None:
    if principal.role not in GATE_ROLES:
        raise ForbiddenError("Only security staff can operate the gate", code="ROLE_FORBIDDEN")
    if not principal.can_access_tower(tower_id):
        raise ForbiddenError("You are not assigned to this tower's gate", code="TOWER_FORBIDDEN")


# ---------------------------------------------------------------------------------------------
# Passes
# ---------------------------------------------------------------------------------------------


def _pass_out(visitor_pass: VisitorPass, tower: Tower, unit: Unit, host: User | None) -> PassOut:
    return PassOut(
        id=visitor_pass.id,
        tower_id=tower.id,
        tower_name=tower.name,
        unit_id=unit.id,
        unit_number=unit.number,
        host_name=host.name if host else None,
        visitor_name=visitor_pass.visitor_name,
        visitor_phone=visitor_pass.visitor_phone,
        purpose=visitor_pass.purpose,
        plate=visitor_pass.plate,
        valid_from=visitor_pass.valid_from,
        valid_until=visitor_pass.valid_until,
        entry_type=visitor_pass.entry_type,
        status=_effective_status(visitor_pass, utcnow()),
        code=visitor_pass.code,
        token=visitor_pass.token,
        share_path=f"/p/{visitor_pass.share_slug}",
        used_count=visitor_pass.used_count,
        first_entry_at=visitor_pass.first_entry_at,
        last_entry_at=visitor_pass.last_entry_at,
        created_at=visitor_pass.created_at,
    )


def _effective_status(visitor_pass: VisitorPass, now: datetime) -> PassStatus:
    if visitor_pass.status == PassStatus.ACTIVE and visitor_pass.valid_until < now:
        return PassStatus.EXPIRED
    return visitor_pass.status


async def create_pass(services: Services, db: AsyncSession, principal: Principal, body: PassCreate) -> PassOut:
    if principal.role != Role.RESIDENT and principal.role not in MANAGER_ROLES:
        raise ForbiddenError("You cannot create visitor passes", code="ROLE_FORBIDDEN")
    unit = await db.get(Unit, body.unit_id)
    if unit is None:
        raise NotFoundError("Unit not found", code="UNIT_NOT_FOUND")
    if principal.role == Role.RESIDENT and unit.id not in principal.unit_ids:
        raise ForbiddenError("You can only invite visitors to your own unit", code="NOT_YOUR_UNIT")
    if body.valid_until <= utcnow():
        raise ConflictError("The pass would already be expired", code="PASS_IN_PAST")
    tower = await db.get(Tower, unit.tower_id)
    assert tower is not None
    host = await db.get(User, principal.user_id)
    pass_id = uuid.uuid4()
    token = sign_pass(
        services.signing_key,
        pass_id=str(pass_id),
        tower_id=str(tower.id),
        valid_from=body.valid_from,
        valid_until=body.valid_until,
        entry_type=body.entry_type.value,
        visitor=body.visitor_name.strip(),
    )
    visitor_pass = VisitorPass(
        id=pass_id,
        org_id=unit.org_id,
        tower_id=tower.id,
        unit_id=unit.id,
        host_id=principal.user_id,
        visitor_name=body.visitor_name.strip(),
        visitor_phone=body.visitor_phone,
        purpose=body.purpose,
        plate=_normalize_plate(body.plate),
        valid_from=body.valid_from,
        valid_until=body.valid_until,
        entry_type=body.entry_type,
        code=human_code(),
        share_slug=new_opaque_token(12),
        token=token,
        key_id=services.signing_key.kid,
    )
    db.add(visitor_pass)
    await db.flush()
    await publish(
        db,
        type="pass.created",
        org_id=unit.org_id,
        tower_id=tower.id,
        roles=GATE_ROLES,
        data={"id": visitor_pass.id, "visitorName": visitor_pass.visitor_name, "validFrom": visitor_pass.valid_from},
    )
    await db.commit()
    return _pass_out(visitor_pass, tower, unit, host)


async def list_passes(
    db: AsyncSession, principal: Principal, *, tower_id: uuid.UUID | None, status: PassStatus | None, limit: int
) -> list[PassOut]:
    stmt = (
        select(VisitorPass, Tower, Unit, User)
        .join(Tower, Tower.id == VisitorPass.tower_id)
        .join(Unit, Unit.id == VisitorPass.unit_id)
        .outerjoin(User, User.id == VisitorPass.host_id)
    )
    if principal.role == Role.RESIDENT:
        stmt = stmt.where(VisitorPass.unit_id.in_(principal.unit_ids or [uuid.uuid4()]))
    elif principal.role not in GATE_ROLES:
        raise ForbiddenError("You cannot view visitor passes", code="ROLE_FORBIDDEN")
    if tower_id:
        stmt = stmt.where(VisitorPass.tower_id == tower_id)
    now = utcnow()
    if status == PassStatus.EXPIRED:
        stmt = stmt.where(or_(VisitorPass.status == PassStatus.EXPIRED, VisitorPass.valid_until < now))
    elif status == PassStatus.ACTIVE:
        stmt = stmt.where(VisitorPass.status == PassStatus.ACTIVE, VisitorPass.valid_until >= now)
    elif status is not None:
        stmt = stmt.where(VisitorPass.status == status)
    rows = (await db.execute(stmt.order_by(VisitorPass.valid_from.desc()).limit(limit))).all()
    return [_pass_out(p, tower, unit, host) for p, tower, unit, host in rows]


async def revoke_pass(db: AsyncSession, principal: Principal, pass_id: uuid.UUID) -> PassOut:
    row = (
        await db.execute(
            select(VisitorPass, Tower, Unit, User)
            .join(Tower, Tower.id == VisitorPass.tower_id)
            .join(Unit, Unit.id == VisitorPass.unit_id)
            .outerjoin(User, User.id == VisitorPass.host_id)
            .where(VisitorPass.id == pass_id)
            .with_for_update(of=VisitorPass)
        )
    ).first()
    if row is None:
        raise NotFoundError("Pass not found", code="PASS_NOT_FOUND")
    visitor_pass, tower, unit, host = row
    if principal.role == Role.RESIDENT and unit.id not in principal.unit_ids:
        raise NotFoundError("Pass not found", code="PASS_NOT_FOUND")
    if visitor_pass.status == PassStatus.ACTIVE:
        visitor_pass.status = PassStatus.REVOKED
        visitor_pass.revoked_at = utcnow()
        await publish(
            db,
            type="pass.revoked",
            org_id=visitor_pass.org_id,
            tower_id=visitor_pass.tower_id,
            roles=GATE_ROLES,
            data={"id": visitor_pass.id},
        )
        await db.commit()
    return _pass_out(visitor_pass, tower, unit, host)


async def public_pass(services: Services, slug: str) -> PublicPassOut:
    async with services.db.system_session() as db:
        row = (
            await db.execute(
                select(VisitorPass, Tower, Unit, User)
                .join(Tower, Tower.id == VisitorPass.tower_id)
                .join(Unit, Unit.id == VisitorPass.unit_id)
                .outerjoin(User, User.id == VisitorPass.host_id)
                .where(VisitorPass.share_slug == slug)
            )
        ).first()
    if row is None:
        raise NotFoundError("This pass link is not valid", code="PASS_NOT_FOUND")
    visitor_pass, tower, unit, host = row
    return PublicPassOut(
        visitor_name=visitor_pass.visitor_name,
        host_first_name=(host.name.split(" ")[0] if host else "Your host"),
        tower_name=tower.name,
        tower_name_ar=tower.name_ar,
        community=tower.community,
        community_ar=tower.community_ar,
        tower_image_url=tower.image_url,
        unit_masked=mask_unit(unit.number),
        purpose=visitor_pass.purpose,
        entry_type=visitor_pass.entry_type,
        valid_from=visitor_pass.valid_from,
        valid_until=visitor_pass.valid_until,
        status=_effective_status(visitor_pass, utcnow()),
        code=visitor_pass.code,
        token=visitor_pass.token,
    )


def public_keys(services: Services) -> list[PublicKeyOut]:
    key = services.signing_key
    return [PublicKeyOut(kid=key.kid, public_key=key.public_b64u)]


# ---------------------------------------------------------------------------------------------
# Gate
# ---------------------------------------------------------------------------------------------


async def gate_bundle(services: Services, db: AsyncSession, principal: Principal, tower_id: uuid.UUID) -> GateBundle:
    _ensure_gate_access(principal, tower_id)
    tower = await db.get(Tower, tower_id)
    if tower is None:
        raise NotFoundError("Tower not found", code="TOWER_NOT_FOUND")
    now = utcnow()
    horizon = now + timedelta(hours=24)
    rows = (
        await db.execute(
            select(VisitorPass, Unit.number, User.name)
            .join(Unit, Unit.id == VisitorPass.unit_id)
            .outerjoin(User, User.id == VisitorPass.host_id)
            .where(
                VisitorPass.tower_id == tower_id,
                VisitorPass.status == PassStatus.ACTIVE,
                VisitorPass.valid_until >= now,
                VisitorPass.valid_from <= horizon,
            )
            .order_by(VisitorPass.valid_from)
        )
    ).all()
    revoked = (
        (
            await db.execute(
                select(VisitorPass.id).where(
                    VisitorPass.tower_id == tower_id,
                    VisitorPass.status == PassStatus.REVOKED,
                    VisitorPass.valid_until >= now,
                )
            )
        )
        .scalars()
        .all()
    )
    return GateBundle(
        tower_id=tower.id,
        tower_name=tower.name,
        tower_name_ar=tower.name_ar,
        generated_at=now,
        valid_until=horizon,
        public_keys=public_keys(services),
        passes=[
            BundlePass(
                id=p.id,
                code=p.code,
                visitor_name=p.visitor_name,
                unit_number=unit_number,
                host_name=host_name,
                purpose=p.purpose,
                plate=p.plate,
                valid_from=p.valid_from,
                valid_until=p.valid_until,
                entry_type=p.entry_type,
                status=p.status,
                used_count=p.used_count,
            )
            for p, unit_number, host_name in rows
        ],
        revoked_pass_ids=list(revoked),
        blacklist=await list_blacklist(db, principal, tower_id),
    )


async def _is_blacklisted(
    db: AsyncSession, tower_id: uuid.UUID, *, name: str | None, phone: str | None, plate: str | None
) -> bool:
    entries = (
        (
            await db.execute(
                select(BlacklistEntry).where(
                    or_(BlacklistEntry.tower_id.is_(None), BlacklistEntry.tower_id == tower_id)
                )
            )
        )
        .scalars()
        .all()
    )
    phone_n, plate_n = _normalize_phone(phone), _normalize_plate(plate)
    for entry in entries:
        if phone_n and _normalize_phone(entry.phone) == phone_n:
            return True
        if plate_n and _normalize_plate(entry.plate) == plate_n:
            return True
        if name and entry.name.strip().lower() == name.strip().lower():
            return True
    return False


_CONSUME_SQL = text(
    """
    UPDATE visitor_passes
       SET used_count = used_count + 1,
           status = CASE WHEN entry_type = 'single' THEN 'used' ELSE status END,
           first_entry_at = coalesce(first_entry_at, :at),
           last_entry_at = :at
     WHERE id = :id
       AND status = 'active'
       AND valid_from <= :at AND valid_until >= :at
       AND (entry_type = 'multi' OR used_count = 0)
    RETURNING id
    """
)


async def check_in(
    services: Services,
    db: AsyncSession,
    principal: Principal,
    *,
    tower_id: uuid.UUID,
    token: str | None,
    code: str | None,
    client_event_id: uuid.UUID | None = None,
    scanned_at: datetime | None = None,
    offline: bool = False,
    offline_result: GateResult | None = None,
) -> CheckInResult:
    _ensure_gate_access(principal, tower_id)
    if client_event_id is not None:
        replay = await _existing_result(db, client_event_id)
        if replay is not None:
            return replay

    now = utcnow()
    at = min(scanned_at, now) if (offline and scanned_at) else now
    visitor_pass: VisitorPass | None = None
    result: GateResult
    # A scan the offline gate itself turned away is logged as-is: nobody was admitted, so it must
    # not consume the pass now.
    rejected_offline = offline and offline_result not in (None, GateResult.ACCEPTED)

    if token:
        try:
            claims = verify_pass_token(token, services.public_keys)
        except InvalidPassToken as exc:
            log.info("gate_invalid_token", reason=str(exc))
            return await _record(
                db, principal, tower_id, None, GateResult.INVALID_SIGNATURE, at, client_event_id, offline, str(exc)
            )
        visitor_pass = await db.get(VisitorPass, uuid.UUID(claims.pass_id))
        if visitor_pass is None and claims.tower_id != str(tower_id):
            return await _record(db, principal, tower_id, None, GateResult.WRONG_TOWER, at, client_event_id, offline)
    elif code:
        visitor_pass = (
            await db.execute(select(VisitorPass).where(VisitorPass.code == _normalize_code(code)))
        ).scalar_one_or_none()

    if visitor_pass is None:
        return await _record(db, principal, tower_id, None, GateResult.UNKNOWN, at, client_event_id, offline)
    if rejected_offline and offline_result is not None:
        return await _record(db, principal, tower_id, visitor_pass, offline_result, at, client_event_id, offline)
    if visitor_pass.tower_id != tower_id:
        return await _record(
            db, principal, tower_id, visitor_pass, GateResult.WRONG_TOWER, at, client_event_id, offline
        )
    if await _is_blacklisted(
        db, tower_id, name=visitor_pass.visitor_name, phone=visitor_pass.visitor_phone, plate=visitor_pass.plate
    ):
        return await _record(
            db, principal, tower_id, visitor_pass, GateResult.BLACKLISTED, at, client_event_id, offline
        )

    consumed = (await db.execute(_CONSUME_SQL, {"id": visitor_pass.id, "at": at})).scalar_one_or_none()
    if consumed is not None:
        result = GateResult.ACCEPTED
    else:
        await db.refresh(visitor_pass)
        if visitor_pass.status == PassStatus.REVOKED:
            result = GateResult.REVOKED
        elif visitor_pass.valid_from > at:
            result = GateResult.NOT_YET_VALID
        elif visitor_pass.valid_until < at:
            result = GateResult.EXPIRED
        elif offline and offline_result == GateResult.ACCEPTED:
            result = GateResult.DUPLICATE  # the gate let them in while offline; flag for review
        else:
            result = GateResult.ALREADY_USED
    return await _record(db, principal, tower_id, visitor_pass, result, at, client_event_id, offline)


async def _existing_result(db: AsyncSession, client_event_id: uuid.UUID) -> CheckInResult | None:
    event = (
        await db.execute(select(GateEvent).where(GateEvent.client_event_id == client_event_id))
    ).scalar_one_or_none()
    if event is None:
        return None
    return CheckInResult(
        result=event.result,
        accepted=event.result == GateResult.ACCEPTED,
        message=_MESSAGES[event.result],
        pass_id=event.pass_id,
        visitor_name=event.visitor_name,
        client_event_id=client_event_id,
        flagged=event.flagged,
        offline=event.offline,
    )


async def _record(
    db: AsyncSession,
    principal: Principal,
    tower_id: uuid.UUID,
    visitor_pass: VisitorPass | None,
    result: GateResult,
    at: datetime,
    client_event_id: uuid.UUID | None,
    offline: bool,
    note: str | None = None,
) -> CheckInResult:
    org_id = principal.org_id
    assert org_id is not None
    flagged = result == GateResult.DUPLICATE
    visit_id: uuid.UUID | None = None
    unit_number: str | None = None
    host_name: str | None = None
    if visitor_pass is not None:
        unit = await db.get(Unit, visitor_pass.unit_id)
        unit_number = unit.number if unit else None
        host = await db.get(User, visitor_pass.host_id) if visitor_pass.host_id else None
        host_name = host.name if host else None
    if result == GateResult.ACCEPTED and visitor_pass is not None:
        visit = Visit(
            org_id=org_id,
            tower_id=tower_id,
            unit_id=visitor_pass.unit_id,
            pass_id=visitor_pass.id,
            visitor_name=visitor_pass.visitor_name,
            purpose=visitor_pass.purpose,
            entered_at=at,
            offline=offline,
        )
        db.add(visit)
        await db.flush()
        visit_id = visit.id
    if flagged and note is None and visitor_pass is not None:
        note = (
            f"Admitted offline at {at:%H:%M} UTC, but the single-entry pass had already been used"
            f" (first entry {visitor_pass.first_entry_at:%H:%M} UTC)"
            if visitor_pass.first_entry_at
            else None
        )
    db.add(
        GateEvent(
            org_id=org_id,
            tower_id=tower_id,
            pass_id=visitor_pass.id if visitor_pass else None,
            guard_id=principal.user_id,
            kind=GateEventKind.CHECK_IN,
            result=result,
            visitor_name=visitor_pass.visitor_name if visitor_pass else None,
            offline=offline,
            flagged=flagged,
            client_event_id=client_event_id,
            scanned_at=at,
            note=note,
        )
    )
    try:
        await db.flush()
    except IntegrityError:
        # The same offline event arrived twice at once and the other request recorded it first.
        # Rolling back also undoes this request's pass consumption, so nothing is counted twice.
        await db.rollback()
        if client_event_id is not None:
            replay = await _existing_result(db, client_event_id)
            if replay is not None:
                return replay
        raise
    data: dict[str, Any] = {
        "result": result.value,
        "visitorName": visitor_pass.visitor_name if visitor_pass else None,
        "unitNumber": unit_number,
        "offline": offline,
        "flagged": flagged,
    }
    await publish(db, type="gate.check_in", org_id=org_id, tower_id=tower_id, roles=GATE_ROLES, data=data)
    if result == GateResult.ACCEPTED and visitor_pass is not None and visitor_pass.host_id:
        await publish(
            db,
            type="visitor.arrived",
            org_id=org_id,
            user_ids=[visitor_pass.host_id],
            data={"visitorName": visitor_pass.visitor_name, "passId": visitor_pass.id},
        )
    await db.commit()
    GATE_CHECKINS.labels(result=result.value, offline=str(offline).lower()).inc()
    return CheckInResult(
        result=result,
        accepted=result == GateResult.ACCEPTED,
        message=_MESSAGES[result],
        pass_id=visitor_pass.id if visitor_pass else None,
        visit_id=visit_id,
        visitor_name=visitor_pass.visitor_name if visitor_pass else None,
        unit_number=unit_number,
        host_name=host_name,
        entry_type=visitor_pass.entry_type if visitor_pass else None,
        client_event_id=client_event_id,
        flagged=flagged,
        offline=offline,
    )


async def sync_offline(
    services: Services, db: AsyncSession, principal: Principal, tower_id: uuid.UUID, events: list[OfflineEvent]
) -> SyncOut:
    """Replays queued offline scans in the order they happened. Each one commits on its own."""
    _ensure_gate_access(principal, tower_id)
    results = []
    for event in sorted(events, key=lambda e: e.scanned_at):
        results.append(
            await check_in(
                services,
                db,
                principal,
                tower_id=tower_id,
                token=event.token,
                code=event.code,
                client_event_id=event.client_event_id,
                scanned_at=event.scanned_at,
                offline=True,
                offline_result=event.offline_result,
            )
        )
    accepted = sum(1 for r in results if r.accepted)
    conflicts = sum(1 for r in results if r.flagged)
    if conflicts and principal.org_id:
        await publish(
            db,
            type="gate.conflict",
            org_id=principal.org_id,
            tower_id=tower_id,
            roles=MANAGER_ROLES,
            data={"conflicts": conflicts},
        )
        await db.commit()
    return SyncOut(
        results=results, accepted=accepted, conflicts=conflicts, rejected=len(results) - accepted - conflicts
    )


async def on_premises(db: AsyncSession, principal: Principal, tower_id: uuid.UUID) -> list[VisitOut]:
    _ensure_gate_access(principal, tower_id)
    start, _ = dubai_day_bounds()
    rows = (
        await db.execute(
            select(Visit, Unit.number)
            .outerjoin(Unit, Unit.id == Visit.unit_id)
            .where(
                Visit.tower_id == tower_id, Visit.exited_at.is_(None), Visit.entered_at >= start - timedelta(hours=12)
            )
            .order_by(Visit.entered_at.desc())
        )
    ).all()
    return [_visit_out(visit, number) for visit, number in rows]


def _visit_out(visit: Visit, unit_number: str | None) -> VisitOut:
    return VisitOut(
        id=visit.id,
        visitor_name=visit.visitor_name,
        purpose=visit.purpose,
        unit_number=unit_number,
        entered_at=visit.entered_at,
        exited_at=visit.exited_at,
        offline=visit.offline,
        pass_id=visit.pass_id,
    )


async def check_out(db: AsyncSession, principal: Principal, visit_id: uuid.UUID) -> VisitOut:
    visit = await db.get(Visit, visit_id, with_for_update=True)
    if visit is None:
        raise NotFoundError("Visit not found", code="VISIT_NOT_FOUND")
    _ensure_gate_access(principal, visit.tower_id)
    if visit.exited_at is None:
        visit.exited_at = utcnow()
        assert principal.org_id is not None
        db.add(
            GateEvent(
                org_id=principal.org_id,
                tower_id=visit.tower_id,
                pass_id=visit.pass_id,
                guard_id=principal.user_id,
                kind=GateEventKind.CHECK_OUT,
                result=GateResult.ACCEPTED,
                visitor_name=visit.visitor_name,
                scanned_at=visit.exited_at,
            )
        )
        await publish(
            db,
            type="gate.check_out",
            org_id=principal.org_id,
            tower_id=visit.tower_id,
            roles=GATE_ROLES,
            data={"visitId": visit.id},
        )
        await db.commit()
    unit = await db.get(Unit, visit.unit_id) if visit.unit_id else None
    return _visit_out(visit, unit.number if unit else None)


async def gate_events(db: AsyncSession, principal: Principal, tower_id: uuid.UUID, limit: int) -> list[GateEventOut]:
    _ensure_gate_access(principal, tower_id)
    rows = (
        await db.execute(
            select(GateEvent, User.name)
            .outerjoin(User, User.id == GateEvent.guard_id)
            .where(GateEvent.tower_id == tower_id)
            .order_by(GateEvent.received_at.desc())
            .limit(limit)
        )
    ).all()
    return [
        GateEventOut(
            id=event.id,
            kind=event.kind,
            result=event.result,
            visitor_name=event.visitor_name,
            offline=event.offline,
            flagged=event.flagged,
            scanned_at=event.scanned_at,
            received_at=event.received_at,
            note=event.note,
            guard_name=guard_name,
        )
        for event, guard_name in rows
    ]


async def gate_units(db: AsyncSession, principal: Principal, tower_id: uuid.UUID, q: str | None) -> list[GateUnitOut]:
    _ensure_gate_access(principal, tower_id)
    stmt = select(Unit).where(Unit.tower_id == tower_id)
    if q:
        stmt = stmt.where(Unit.number.ilike(f"{q.strip()}%"))
    units = (await db.execute(stmt.order_by(Unit.number).limit(20))).scalars().all()
    names: dict[uuid.UUID, list[str]] = {unit.id: [] for unit in units}
    if units:
        rows = await db.execute(
            select(UnitResident.unit_id, User.name)
            .join(User, User.id == UnitResident.user_id)
            .where(UnitResident.unit_id.in_(list(names)))
        )
        for unit_id, name in rows.all():
            names[unit_id].append(name)
    return [GateUnitOut(id=u.id, number=u.number, floor=u.floor, resident_names=names[u.id]) for u in units]


# ---------------------------------------------------------------------------------------------
# Walk-in approvals
# ---------------------------------------------------------------------------------------------


def _walk_in_out(request: WalkInRequest, unit_number: str) -> WalkInOut:
    return WalkInOut(
        id=request.id,
        tower_id=request.tower_id,
        unit_id=request.unit_id,
        unit_number=unit_number,
        visitor_name=request.visitor_name,
        visitor_phone=request.visitor_phone,
        purpose=request.purpose,
        status=request.status,
        expires_at=request.expires_at,
        decided_at=request.decided_at,
        created_at=request.created_at,
    )


async def create_walk_in(
    db: AsyncSession,
    principal: Principal,
    *,
    tower_id: uuid.UUID,
    unit_id: uuid.UUID,
    visitor_name: str,
    visitor_phone: str | None,
    purpose: Purpose,
) -> WalkInOut:
    _ensure_gate_access(principal, tower_id)
    unit = await db.get(Unit, unit_id)
    if unit is None or unit.tower_id != tower_id:
        raise NotFoundError("Unit not found in this tower", code="UNIT_NOT_FOUND")
    if await _is_blacklisted(db, tower_id, name=visitor_name, phone=visitor_phone, plate=None):
        raise ForbiddenError(_MESSAGES[GateResult.BLACKLISTED], code="BLACKLISTED")
    request = WalkInRequest(
        org_id=unit.org_id,
        tower_id=tower_id,
        unit_id=unit.id,
        guard_id=principal.user_id,
        visitor_name=visitor_name.strip(),
        visitor_phone=visitor_phone,
        purpose=purpose,
        expires_at=utcnow() + WALK_IN_TTL,
    )
    db.add(request)
    await db.flush()
    residents = (await db.execute(select(UnitResident.user_id).where(UnitResident.unit_id == unit.id))).scalars().all()
    if residents:
        await publish(
            db,
            type="walkin.requested",
            org_id=unit.org_id,
            user_ids=residents,
            data={
                "id": request.id,
                "visitorName": request.visitor_name,
                "purpose": request.purpose.value,
                "unitNumber": unit.number,
                "expiresAt": request.expires_at,
            },
        )
    await db.commit()
    return _walk_in_out(request, unit.number)


async def list_walk_ins(db: AsyncSession, principal: Principal, tower_id: uuid.UUID | None) -> list[WalkInOut]:
    stmt = select(WalkInRequest, Unit.number).join(Unit, Unit.id == WalkInRequest.unit_id)
    if principal.role == Role.RESIDENT:
        stmt = stmt.where(
            WalkInRequest.unit_id.in_(principal.unit_ids or [uuid.uuid4()]),
            WalkInRequest.status == WalkInStatus.PENDING,
            WalkInRequest.expires_at > utcnow(),
        )
    else:
        if tower_id is None:
            raise NotFoundError("towerId is required", code="TOWER_REQUIRED")
        _ensure_gate_access(principal, tower_id)
        stmt = stmt.where(WalkInRequest.tower_id == tower_id, WalkInRequest.created_at > utcnow() - timedelta(hours=12))
    rows = (await db.execute(stmt.order_by(WalkInRequest.created_at.desc()).limit(30))).all()
    return [_walk_in_out(request, number) for request, number in rows]


async def decide_walk_in(db: AsyncSession, principal: Principal, request_id: uuid.UUID, approve: bool) -> WalkInOut:
    request = await db.get(WalkInRequest, request_id, with_for_update=True)
    if request is None or request.unit_id not in principal.unit_ids:
        raise NotFoundError("Request not found", code="WALK_IN_NOT_FOUND")
    unit = await db.get(Unit, request.unit_id)
    assert unit is not None
    now = utcnow()
    if request.status != WalkInStatus.PENDING:
        raise ConflictError("This request was already answered", code="WALK_IN_DECIDED")
    if request.expires_at <= now:
        request.status = WalkInStatus.EXPIRED
        await db.commit()
        raise ConflictError("This request expired, the guard will ask again", code="WALK_IN_EXPIRED")
    request.status = WalkInStatus.APPROVED if approve else WalkInStatus.DENIED
    request.decided_by = principal.user_id
    request.decided_at = now
    if approve:
        db.add(
            Visit(
                org_id=request.org_id,
                tower_id=request.tower_id,
                unit_id=request.unit_id,
                walk_in_id=request.id,
                visitor_name=request.visitor_name,
                purpose=request.purpose,
                entered_at=now,
            )
        )
    db.add(
        GateEvent(
            org_id=request.org_id,
            tower_id=request.tower_id,
            guard_id=request.guard_id,
            kind=GateEventKind.WALK_IN,
            result=GateResult.ACCEPTED if approve else GateResult.REVOKED,
            visitor_name=request.visitor_name,
            scanned_at=now,
            note=f"{'Approved' if approve else 'Denied'} by resident of unit {unit.number}",
        )
    )
    payload = {
        "id": request.id,
        "status": request.status.value,
        "visitorName": request.visitor_name,
        "unitNumber": unit.number,
    }
    if request.guard_id:
        await publish(db, type="walkin.decided", org_id=request.org_id, user_ids=[request.guard_id], data=payload)
    await publish(
        db, type="walkin.decided", org_id=request.org_id, tower_id=request.tower_id, roles=MANAGER_ROLES, data=payload
    )
    await db.commit()
    return _walk_in_out(request, unit.number)


# ---------------------------------------------------------------------------------------------
# Blacklist
# ---------------------------------------------------------------------------------------------


async def list_blacklist(db: AsyncSession, principal: Principal, tower_id: uuid.UUID | None) -> list[BlacklistOut]:
    if principal.role not in GATE_ROLES:
        raise ForbiddenError("You cannot view the blacklist", code="ROLE_FORBIDDEN")
    stmt = select(BlacklistEntry)
    if tower_id:
        stmt = stmt.where(or_(BlacklistEntry.tower_id.is_(None), BlacklistEntry.tower_id == tower_id))
    entries = (await db.execute(stmt.order_by(BlacklistEntry.created_at.desc()))).scalars().all()
    return [BlacklistOut.model_validate(entry) for entry in entries]


async def add_blacklist(db: AsyncSession, principal: Principal, body: BlacklistCreate) -> BlacklistOut:
    assert principal.org_id is not None
    if body.tower_id and not principal.can_access_tower(body.tower_id):
        raise ForbiddenError("You do not manage this tower", code="TOWER_FORBIDDEN")
    entry = BlacklistEntry(
        org_id=principal.org_id,
        tower_id=body.tower_id,
        name=body.name.strip(),
        phone=body.phone,
        plate=_normalize_plate(body.plate),
        reason=body.reason,
        created_by=principal.user_id,
    )
    db.add(entry)
    await db.flush()
    await db.commit()
    return BlacklistOut.model_validate(entry)


async def remove_blacklist(db: AsyncSession, principal: Principal, entry_id: uuid.UUID) -> None:
    entry = await db.get(BlacklistEntry, entry_id)
    if entry is None:
        raise NotFoundError("Entry not found", code="BLACKLIST_NOT_FOUND")
    if entry.tower_id and not principal.can_access_tower(entry.tower_id):
        raise ForbiddenError("You do not manage this tower", code="TOWER_FORBIDDEN")
    await db.delete(entry)
    await db.commit()


# ---------------------------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------------------------


async def expire_passes_job(services: Services, _payload: dict[str, Any]) -> None:
    async with services.db.system_session() as db:
        await db.execute(
            update(VisitorPass)
            .where(VisitorPass.status == PassStatus.ACTIVE, VisitorPass.valid_until < utcnow())
            .values(status=PassStatus.EXPIRED)
        )
        await db.commit()


async def expire_walk_ins_job(services: Services, _payload: dict[str, Any]) -> None:
    async with services.db.system_session() as db:
        rows = (
            await db.execute(
                update(WalkInRequest)
                .where(WalkInRequest.status == WalkInStatus.PENDING, WalkInRequest.expires_at < utcnow())
                .values(status=WalkInStatus.EXPIRED)
                .returning(WalkInRequest.id, WalkInRequest.org_id, WalkInRequest.guard_id)
            )
        ).all()
        for request_id, org_id, guard_id in rows:
            if guard_id:
                await publish(
                    db,
                    type="walkin.decided",
                    org_id=org_id,
                    user_ids=[guard_id],
                    data={"id": request_id, "status": "expired"},
                )
        await db.commit()


async def count_today(db: AsyncSession, tower_ids: list[uuid.UUID] | None) -> tuple[int, int]:
    """(accepted check-ins today, visitors on premises now) for the dashboard."""
    start, end = dubai_day_bounds()
    visits_today = select(func.count()).select_from(Visit).where(Visit.entered_at.between(start, end))
    on_site = (
        select(func.count())
        .select_from(Visit)
        .where(Visit.exited_at.is_(None), Visit.entered_at >= start - timedelta(hours=12))
    )
    if tower_ids:
        visits_today = visits_today.where(Visit.tower_id.in_(tower_ids))
        on_site = on_site.where(Visit.tower_id.in_(tower_ids))
    return int(await db.scalar(visits_today) or 0), int(await db.scalar(on_site) or 0)
