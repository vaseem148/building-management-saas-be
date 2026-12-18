from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any, Literal

from pydantic import Field, model_validator

from app.core.schemas import ApiModel
from app.core.tenancy import Role
from app.modules.tickets.domain import (
    Action,
    Category,
    LocationType,
    PreferredWindow,
    Priority,
    SlaState,
    Status,
)


class TriageOut(ApiModel):
    category: Category
    priority: Priority
    summary_en: str
    summary_ar: str
    confidence: float
    source: Literal["ai", "rules"]


class SimilarTicket(ApiModel):
    id: uuid.UUID
    number: int
    title: str
    summary_en: str | None
    summary_ar: str | None
    status: Status
    category: Category
    priority: Priority
    location_label: str
    created_at: datetime
    similarity: float
    followers: int


class _LocationIn(ApiModel):
    location_type: LocationType = LocationType.UNIT
    unit_id: uuid.UUID | None = None
    tower_id: uuid.UUID | None = None
    area_label: str | None = Field(default=None, max_length=80)

    @model_validator(mode="after")
    def _check_location(self) -> _LocationIn:
        if self.location_type == LocationType.UNIT and self.unit_id is None:
            raise ValueError("unitId is required for a unit ticket")
        if self.location_type == LocationType.COMMON_AREA and (self.tower_id is None or not self.area_label):
            raise ValueError("towerId and areaLabel are required for a common-area ticket")
        return self


class TicketPreviewIn(_LocationIn):
    description: str = Field(min_length=8, max_length=4000)
    category: Category | None = None


class TicketPreviewOut(ApiModel):
    triage: TriageOut
    similar: list[SimilarTicket]


class TicketCreate(_LocationIn):
    description: str = Field(min_length=10, max_length=4000)
    category: Category | None = None
    preferred_date: date | None = None
    preferred_window: PreferredWindow | None = None


class UserRef(ApiModel):
    id: uuid.UUID
    name: str
    role: Role


class TicketOut(ApiModel):
    id: uuid.UUID
    number: int
    title: str
    category: Category
    priority: Priority
    status: Status
    tower_id: uuid.UUID
    tower_name: str
    unit_id: uuid.UUID | None
    unit_number: str | None
    location_type: LocationType
    area_label: str | None
    location_label: str
    summary_en: str | None
    summary_ar: str | None
    triage_source: str
    assignee: UserRef | None
    reporter: UserRef | None
    created_at: datetime
    updated_at: datetime
    sla_due_at: datetime
    sla_state: SlaState
    sla_breached: bool
    escalation_level: int
    recurring_flag: bool
    followers_count: int
    rating: int | None


class AttachmentOut(ApiModel):
    id: uuid.UUID
    filename: str
    content_type: str
    size_bytes: int
    url: str
    comment_id: uuid.UUID | None
    created_at: datetime


class CommentOut(ApiModel):
    id: uuid.UUID
    author: UserRef | None
    body: str
    internal: bool
    created_at: datetime


class TicketEventOut(ApiModel):
    id: uuid.UUID
    type: str
    actor: UserRef | None
    data: dict[str, Any]
    created_at: datetime


class TicketDetail(TicketOut):
    description: str
    preferred_date: date | None
    preferred_window: PreferredWindow | None
    ai_category: Category | None
    ai_priority: Priority | None
    ai_confidence: float | None
    triage_overridden: bool
    duplicate_of: uuid.UUID | None
    rating_comment: str | None
    first_response_at: datetime | None
    resolved_at: datetime | None
    closed_at: datetime | None
    on_hold_since: datetime | None
    events: list[TicketEventOut]
    comments: list[CommentOut]
    attachments: list[AttachmentOut]
    allowed_actions: list[Action]
    is_following: bool


class TicketCreated(ApiModel):
    ticket: TicketDetail
    similar: list[SimilarTicket]


class TransitionIn(ApiModel):
    action: Action
    note: str | None = Field(default=None, max_length=2000)
    rating: int | None = Field(default=None, ge=1, le=5)
    rating_comment: str | None = Field(default=None, max_length=2000)
    technician_id: uuid.UUID | None = None


class TriageOverrideIn(ApiModel):
    category: Category | None = None
    priority: Priority | None = None


class CommentIn(ApiModel):
    body: str = Field(min_length=1, max_length=4000)
    internal: bool = False


class TechnicianOption(ApiModel):
    id: uuid.UUID
    name: str
    skills: list[str]
    open_jobs: int
    matches_category: bool


class TicketFilters(ApiModel):
    status: Status | None = None
    active: bool | None = None
    tower_id: uuid.UUID | None = None
    category: Category | None = None
    priority: Priority | None = None
    assigned_to_me: bool = False
    breached: bool | None = None
    q: str | None = None
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=100)
