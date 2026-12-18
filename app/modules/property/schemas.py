from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import EmailStr, Field

from app.core.schemas import ApiModel
from app.core.tenancy import Role
from app.modules.property.models import ResidentRelation, UnitType


class TowerOut(ApiModel):
    id: uuid.UUID
    name: str
    name_ar: str
    code: str
    community: str
    community_ar: str
    floors: int
    image_url: str | None
    lat: float
    lng: float
    units_count: int
    residents_count: int
    open_tickets: int


class ResidentOut(ApiModel):
    id: uuid.UUID
    name: str
    email: str
    phone: str | None
    relation: ResidentRelation
    is_primary: bool


class UnitOut(ApiModel):
    id: uuid.UUID
    tower_id: uuid.UUID
    tower_name: str
    number: str
    floor: int
    unit_type: UnitType
    size_sqft: int
    residents: list[ResidentOut]
    open_tickets: int
    pending_invites: int


class InviteCreate(ApiModel):
    unit_id: uuid.UUID
    email: EmailStr
    name: str = Field(min_length=2, max_length=120)
    relation: ResidentRelation = ResidentRelation.TENANT


class InviteOut(ApiModel):
    id: uuid.UUID
    unit_id: uuid.UUID
    unit_number: str
    tower_name: str
    email: str
    name: str
    relation: ResidentRelation
    expires_at: datetime
    accepted_at: datetime | None
    created_at: datetime
    # Only returned once, when the invite is created (the server stores a hash of the token).
    invite_path: str | None = None


class StaffTower(ApiModel):
    id: uuid.UUID
    name: str


class StaffOut(ApiModel):
    id: uuid.UUID
    name: str
    email: str
    phone: str | None
    role: Role
    skills: list[str]
    towers: list[StaffTower]
    open_jobs: int
