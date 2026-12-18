"""Dashboards: operational KPIs, technician workload, recurring faults and demand forecasts.

Everything runs in the caller's tenant session, so row-level security scopes each number to the
caller's organisation and towers without any explicit filters here.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections import Counter
from datetime import timedelta
from typing import Any

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import DUBAI, dubai_day_bounds, utcnow
from app.core.tenancy import Principal, Role
from app.ml.forecast import ForecastResult, forecast_weekly, week_start, weekly_counts
from app.ml.recurring import FaultRecord, detect_recurring
from app.modules.auth.models import User
from app.modules.dashboard.schemas import (
    CategoryCount,
    ForecastOut,
    ForecastPointOut,
    Kpis,
    ManagerDashboard,
    RecurringFault,
    ResidentHome,
    TechnicianDashboard,
    TechnicianLoad,
    TrendPoint,
    WeekCount,
)
from app.modules.notices.models import Notice, NoticeRead
from app.modules.passes.models import GateEvent, PassStatus, Visit, VisitorPass, WalkInRequest, WalkInStatus
from app.modules.property.models import Tower, Unit
from app.modules.tickets import domain
from app.modules.tickets.domain import ACTIVE_STATUSES, Category, Status
from app.modules.tickets.models import Ticket

_ACTIVE = [status.value for status in ACTIVE_STATUSES]


def _tower_filter(column: Any, tower_id: uuid.UUID | None) -> list[Any]:
    return [column == tower_id] if tower_id else []


async def manager_dashboard(db: AsyncSession, tower_id: uuid.UUID | None) -> ManagerDashboard:
    now = utcnow()
    day_30, day_7 = now - timedelta(days=30), now - timedelta(days=7)
    tf = _tower_filter(Ticket.tower_id, tower_id)

    active = (
        await db.execute(
            select(
                Ticket.status,
                Ticket.category,
                Ticket.priority,
                Ticket.created_at,
                Ticket.sla_paused_seconds,
                Ticket.on_hold_since,
            ).where(Ticket.status.in_(_ACTIVE), *tf)
        )
    ).all()
    status_counts: Counter[str] = Counter()
    open_by_category: Counter[str] = Counter()
    breached = at_risk = 0
    for status, category, priority, created_at, paused_seconds, on_hold_since in active:
        status_counts[status.value] += 1
        open_by_category[category.value] += 1
        paused = domain.paused_total(timedelta(seconds=paused_seconds), on_hold_since, now)
        state = domain.sla_state(created_at=created_at, priority=priority, now=now, paused=paused)
        breached += state == domain.SlaState.BREACHED
        at_risk += state == domain.SlaState.AT_RISK

    resolved_window = and_(Ticket.resolved_at.is_not(None), Ticket.resolved_at >= day_30, *tf)
    effective_due = Ticket.sla_due_at + func.make_interval(0, 0, 0, 0, 0, 0, Ticket.sla_paused_seconds)
    within = await db.execute(
        select(
            func.count(),
            func.count().filter(Ticket.resolved_at <= effective_due),
            func.avg(func.extract("epoch", Ticket.resolved_at - Ticket.created_at)),
            func.avg(Ticket.rating),
        ).where(resolved_window)
    )
    resolved_total, resolved_in_sla, avg_seconds, avg_rating = within.one()

    recent = (
        await db.execute(
            select(Ticket.created_at, Ticket.resolved_at, Ticket.category).where(
                or_(Ticket.created_at >= day_30, Ticket.resolved_at >= day_30), *tf
            )
        )
    ).all()
    created_days: Counter[Any] = Counter()
    resolved_days: Counter[Any] = Counter()
    last_30_by_category: Counter[str] = Counter()
    created_7d = resolved_7d = 0
    for created_at, resolved_at, category in recent:
        if created_at >= day_30:
            created_days[created_at.astimezone(DUBAI).date()] += 1
            last_30_by_category[category.value] += 1
            created_7d += created_at >= day_7
        if resolved_at is not None and resolved_at >= day_30:
            resolved_days[resolved_at.astimezone(DUBAI).date()] += 1
            resolved_7d += resolved_at >= day_7
    today = now.astimezone(DUBAI).date()
    trend = [
        TrendPoint(day=day, created=created_days[day], resolved=resolved_days[day])
        for day in (today - timedelta(days=offset) for offset in range(29, -1, -1))
    ]

    visit_filter = _tower_filter(Visit.tower_id, tower_id)
    start, end = dubai_day_bounds(now)
    visitors_today = int(
        await db.scalar(
            select(func.count()).select_from(Visit).where(Visit.entered_at.between(start, end), *visit_filter)
        )
        or 0
    )
    on_premises = int(
        await db.scalar(
            select(func.count())
            .select_from(Visit)
            .where(Visit.exited_at.is_(None), Visit.entered_at >= start - timedelta(hours=12), *visit_filter)
        )
        or 0
    )
    conflicts = int(
        await db.scalar(
            select(func.count())
            .select_from(GateEvent)
            .where(
                GateEvent.flagged.is_(True),
                GateEvent.received_at >= day_7,
                *_tower_filter(GateEvent.tower_id, tower_id),
            )
        )
        or 0
    )

    return ManagerDashboard(
        generated_at=now,
        kpis=Kpis(
            open_tickets=len(active),
            breached_open=breached,
            at_risk_open=at_risk,
            sla_compliance_pct=round(100 * resolved_in_sla / resolved_total, 1) if resolved_total else None,
            avg_resolution_hours=round(float(avg_seconds) / 3600, 1) if avg_seconds is not None else None,
            created_7d=created_7d,
            resolved_7d=resolved_7d,
            avg_rating=round(float(avg_rating), 2) if avg_rating is not None else None,
            visitors_today=visitors_today,
            on_premises=on_premises,
            offline_conflicts_7d=conflicts,
        ),
        status_counts=dict(status_counts),
        by_category=[
            CategoryCount(
                category=category, open=open_by_category[category.value], last_30d=last_30_by_category[category.value]
            )
            for category in Category
        ],
        technicians=await technician_workload(db, tower_id),
        trend=trend,
        recurring=await recurring_faults(db, tower_id),
    )


async def technician_workload(db: AsyncSession, tower_id: uuid.UUID | None) -> list[TechnicianLoad]:
    now = utcnow()
    technicians = (
        (
            await db.execute(
                select(User).where(User.role == Role.TECHNICIAN, User.is_active.is_(True)).order_by(User.name)
            )
        )
        .scalars()
        .all()
    )
    if not technicians:
        return []
    ids = [tech.id for tech in technicians]
    rows = (
        await db.execute(
            select(Ticket.assigned_to, Ticket.status, func.count())
            .where(Ticket.assigned_to.in_(ids), Ticket.status.in_(_ACTIVE), *_tower_filter(Ticket.tower_id, tower_id))
            .group_by(Ticket.assigned_to, Ticket.status)
        )
    ).all()
    load: dict[uuid.UUID, Counter[str]] = {tech_id: Counter() for tech_id in ids}
    for assignee, status, count in rows:
        if assignee is not None:
            load[assignee][status.value] += int(count)
    resolved = dict(
        (
            await db.execute(
                select(Ticket.assigned_to, func.count())
                .where(
                    Ticket.assigned_to.in_(ids),
                    Ticket.resolved_at >= now - timedelta(days=7),
                    *_tower_filter(Ticket.tower_id, tower_id),
                )
                .group_by(Ticket.assigned_to)
            )
        ).all()
    )
    result = [
        TechnicianLoad(
            id=tech.id,
            name=tech.name,
            skills=list(tech.skills or []),
            assigned=load[tech.id][Status.ASSIGNED.value] + load[tech.id][Status.REOPENED.value],
            in_progress=load[tech.id][Status.IN_PROGRESS.value],
            on_hold=load[tech.id][Status.ON_HOLD.value],
            resolved_7d=int(resolved.get(tech.id, 0)),
        )
        for tech in technicians
    ]
    return sorted(result, key=lambda t: -(t.assigned + t.in_progress + t.on_hold))


async def recurring_faults(db: AsyncSession, tower_id: uuid.UUID | None) -> list[RecurringFault]:
    now = utcnow()
    rows = (
        await db.execute(
            select(
                Ticket.id,
                Ticket.number,
                Ticket.unit_id,
                Ticket.tower_id,
                Ticket.area_label,
                Ticket.category,
                Ticket.created_at,
                Unit.number,
                Tower.name,
            )
            .join(Tower, Tower.id == Ticket.tower_id)
            .outerjoin(Unit, Unit.id == Ticket.unit_id)
            .where(Ticket.created_at >= now - timedelta(days=60), *_tower_filter(Ticket.tower_id, tower_id))
        )
    ).all()
    labels: dict[str, tuple[str, uuid.UUID, str]] = {}
    numbers: dict[str, int] = {}
    records = []
    for ticket_id, number, unit_id, t_id, area, category, created_at, unit_number, tower_name in rows:
        key = str(unit_id) if unit_id else f"{t_id}:{(area or 'common area').strip().lower()}"
        labels[key] = (f"Unit {unit_number}" if unit_number else (area or "Common area"), t_id, tower_name)
        numbers[str(ticket_id)] = int(number)
        records.append(
            FaultRecord(ticket_id=str(ticket_id), asset_key=key, category=category.value, created_at=created_at)
        )
    faults = []
    for group in detect_recurring(records, now=now):
        label, t_id, tower_name = labels[group.asset_key]
        assert group.first_at is not None
        assert group.last_at is not None
        faults.append(
            RecurringFault(
                asset_label=label,
                tower_id=t_id,
                tower_name=tower_name,
                category=Category(group.category),
                count=group.count,
                ticket_ids=[uuid.UUID(ticket_id) for ticket_id in group.ticket_ids],
                ticket_numbers=[numbers[ticket_id] for ticket_id in group.ticket_ids],
                first_at=group.first_at,
                last_at=group.last_at,
            )
        )
    return faults[:20]


# ---------------------------------------------------------------------------------------------
# Forecast (cached: fitting Holt-Winters takes a few hundred milliseconds)
# ---------------------------------------------------------------------------------------------

_FORECAST_TTL = 600.0
_forecast_cache: dict[tuple[str, ...], tuple[float, ForecastOut]] = {}


async def forecast(
    db: AsyncSession,
    principal: Principal,
    *,
    tower_id: uuid.UUID | None,
    category: Category | None,
    horizon: int,
) -> ForecastOut:
    key = (str(principal.org_id), principal.tower_scope, str(tower_id), str(category), str(horizon))
    cached = _forecast_cache.get(key)
    if cached and time.monotonic() - cached[0] < _FORECAST_TTL:
        return cached[1]

    now = utcnow()
    start = now - timedelta(weeks=156)
    conditions = [Ticket.created_at >= start, *_tower_filter(Ticket.tower_id, tower_id)]
    if category:
        conditions.append(Ticket.category == category)
    timestamps = list((await db.execute(select(Ticket.created_at).where(*conditions))).scalars())
    # Fit on complete weeks only: the current week is still filling up.
    last_complete = week_start(now) - timedelta(days=7)
    first = week_start(min(timestamps)) if timestamps else last_complete
    history = weekly_counts(timestamps, start=first, end=last_complete)
    result: ForecastResult = await asyncio.to_thread(forecast_weekly, history, horizon)

    last_year = dict(history)
    same_period = sum(last_year.get(point.week_start - timedelta(weeks=52), 0) for point in result.points[:4])
    peak = max(result.points, key=lambda p: p.mean) if result.points else None
    out = ForecastOut(
        tower_id=tower_id,
        category=category,
        method=result.method,
        history=[WeekCount(week_start=week, count=count) for week, count in history[-52:]],
        points=[
            ForecastPointOut(week_start=p.week_start, mean=p.mean, lower=p.lower, upper=p.upper) for p in result.points
        ],
        next_4_weeks=round(sum(p.mean for p in result.points[:4]), 1),
        same_period_last_year=same_period,
        peak_week=peak.week_start if peak else None,
    )
    _forecast_cache[key] = (time.monotonic(), out)
    if len(_forecast_cache) > 256:
        _forecast_cache.pop(next(iter(_forecast_cache)))
    return out


def clear_forecast_cache() -> None:
    _forecast_cache.clear()


# ---------------------------------------------------------------------------------------------
# Technician and resident home screens
# ---------------------------------------------------------------------------------------------


async def technician_dashboard(db: AsyncSession, principal: Principal) -> TechnicianDashboard:
    now = utcnow()
    mine = (
        await db.execute(
            select(
                Ticket.status, Ticket.priority, Ticket.created_at, Ticket.sla_paused_seconds, Ticket.on_hold_since
            ).where(Ticket.assigned_to == principal.user_id, Ticket.status.in_(_ACTIVE))
        )
    ).all()
    counts: Counter[str] = Counter()
    due_soon = breached = 0
    for status, priority, created_at, paused_seconds, on_hold_since in mine:
        counts[status.value] += 1
        paused = domain.paused_total(timedelta(seconds=paused_seconds), on_hold_since, now)
        due = domain.sla_due_at(created_at, priority, paused)
        breached += now > due
        due_soon += now <= due <= now + timedelta(hours=4)
    start, _ = dubai_day_bounds(now)
    resolved_today, resolved_7d, avg_rating = (
        await db.execute(
            select(
                func.count().filter(Ticket.resolved_at >= start),
                func.count().filter(Ticket.resolved_at >= now - timedelta(days=7)),
                func.avg(Ticket.rating).filter(Ticket.resolved_at >= now - timedelta(days=90)),
            ).where(Ticket.assigned_to == principal.user_id)
        )
    ).one()
    return TechnicianDashboard(
        assigned=counts[Status.ASSIGNED.value] + counts[Status.REOPENED.value],
        in_progress=counts[Status.IN_PROGRESS.value],
        on_hold=counts[Status.ON_HOLD.value],
        due_soon=due_soon,
        breached=breached,
        resolved_today=int(resolved_today or 0),
        resolved_7d=int(resolved_7d or 0),
        avg_rating=round(float(avg_rating), 2) if avg_rating is not None else None,
    )


async def resident_home(db: AsyncSession, principal: Principal) -> ResidentHome:
    now = utcnow()
    units = list(principal.unit_ids) or [uuid.uuid4()]
    mine = or_(Ticket.created_by == principal.user_id, Ticket.unit_id.in_(units))
    open_tickets = int(
        await db.scalar(select(func.count()).select_from(Ticket).where(mine, Ticket.status.in_(_ACTIVE))) or 0
    )
    awaiting = int(
        await db.scalar(select(func.count()).select_from(Ticket).where(mine, Ticket.status == Status.RESOLVED)) or 0
    )
    active_passes = int(
        await db.scalar(
            select(func.count())
            .select_from(VisitorPass)
            .where(
                VisitorPass.unit_id.in_(units), VisitorPass.status == PassStatus.ACTIVE, VisitorPass.valid_until >= now
            )
        )
        or 0
    )
    start, end = dubai_day_bounds(now)
    visitors_today = int(
        await db.scalar(
            select(func.count())
            .select_from(Visit)
            .where(Visit.unit_id.in_(units), Visit.entered_at.between(start, end))
        )
        or 0
    )
    read = exists().where(NoticeRead.notice_id == Notice.id, NoticeRead.user_id == principal.user_id)
    unread = int(
        await db.scalar(
            select(func.count())
            .select_from(Notice)
            .where(~read, or_(Notice.expires_at.is_(None), Notice.expires_at > now))
        )
        or 0
    )
    pending = int(
        await db.scalar(
            select(func.count())
            .select_from(WalkInRequest)
            .where(
                WalkInRequest.unit_id.in_(units),
                WalkInRequest.status == WalkInStatus.PENDING,
                WalkInRequest.expires_at > now,
            )
        )
        or 0
    )
    return ResidentHome(
        open_tickets=open_tickets,
        awaiting_confirmation=awaiting,
        active_passes=active_passes,
        visitors_today=visitors_today,
        unread_notices=unread,
        pending_walk_ins=pending,
    )
