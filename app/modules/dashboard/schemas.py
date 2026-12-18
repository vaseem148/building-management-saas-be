from __future__ import annotations

import uuid
from datetime import date, datetime

from app.core.schemas import ApiModel
from app.modules.tickets.domain import Category


class Kpis(ApiModel):
    open_tickets: int
    breached_open: int
    at_risk_open: int
    sla_compliance_pct: float | None  # tickets resolved in the last 30 days within SLA
    avg_resolution_hours: float | None
    created_7d: int
    resolved_7d: int
    avg_rating: float | None
    visitors_today: int
    on_premises: int
    offline_conflicts_7d: int


class CategoryCount(ApiModel):
    category: Category
    open: int
    last_30d: int


class TechnicianLoad(ApiModel):
    id: uuid.UUID
    name: str
    skills: list[str]
    assigned: int
    in_progress: int
    on_hold: int
    resolved_7d: int


class TrendPoint(ApiModel):
    day: date
    created: int
    resolved: int


class RecurringFault(ApiModel):
    asset_label: str
    tower_id: uuid.UUID
    tower_name: str
    category: Category
    count: int
    ticket_ids: list[uuid.UUID]
    ticket_numbers: list[int]
    first_at: datetime
    last_at: datetime


class ManagerDashboard(ApiModel):
    generated_at: datetime
    kpis: Kpis
    status_counts: dict[str, int]
    by_category: list[CategoryCount]
    technicians: list[TechnicianLoad]
    trend: list[TrendPoint]
    recurring: list[RecurringFault]


class WeekCount(ApiModel):
    week_start: date
    count: int


class ForecastPointOut(ApiModel):
    week_start: date
    mean: float
    lower: float
    upper: float


class ForecastOut(ApiModel):
    tower_id: uuid.UUID | None
    category: Category | None
    method: str
    history: list[WeekCount]
    points: list[ForecastPointOut]
    next_4_weeks: float
    same_period_last_year: int
    peak_week: date | None


class TechnicianDashboard(ApiModel):
    assigned: int
    in_progress: int
    on_hold: int
    due_soon: int
    breached: int
    resolved_today: int
    resolved_7d: int
    avg_rating: float | None


class ResidentHome(ApiModel):
    open_tickets: int
    awaiting_confirmation: int
    active_passes: int
    visitors_today: int
    unread_notices: int
    pending_walk_ins: int
