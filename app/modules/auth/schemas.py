from __future__ import annotations

import uuid

from pydantic import EmailStr, Field

from app.core.schemas import ApiModel
from app.core.tenancy import Role


class LoginRequest(ApiModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=200)


class UserOut(ApiModel):
    id: uuid.UUID
    email: str
    name: str
    role: Role
    org_id: uuid.UUID | None
    locale: str
    phone: str | None = None


class AuthSession(ApiModel):
    access_token: str
    token_type: str = "Bearer"  # noqa: S105 - OAuth token type, not a secret
    expires_in: int
    user: UserOut


class OrgBrief(ApiModel):
    id: uuid.UUID
    name: str
    plan: str


class TowerBrief(ApiModel):
    id: uuid.UUID
    name: str
    name_ar: str
    code: str
    community: str
    community_ar: str
    image_url: str | None


class UnitBrief(ApiModel):
    id: uuid.UUID
    number: str
    floor: int
    tower_id: uuid.UUID
    tower_name: str
    tower_name_ar: str
    relation: str


class MeOut(ApiModel):
    user: UserOut
    organization: OrgBrief | None
    towers: list[TowerBrief]
    units: list[UnitBrief]
    skills: list[str]


class WsTicketOut(ApiModel):
    ticket: str
    expires_in: int


class InviteInfo(ApiModel):
    email: str
    name: str
    organization: str
    tower_name: str
    tower_name_ar: str
    unit_number: str
    relation: str
    expired: bool


class AcceptInviteRequest(ApiModel):
    password: str = Field(min_length=8, max_length=200)
    name: str | None = Field(default=None, min_length=2, max_length=120)
    phone: str | None = Field(default=None, max_length=32)
