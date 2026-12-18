from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import Field, model_validator

from app.core.schemas import ApiModel
from app.modules.passes.models import EntryType, GateEventKind, GateResult, PassStatus, Purpose, WalkInStatus


class PassCreate(ApiModel):
    unit_id: uuid.UUID
    visitor_name: str = Field(min_length=2, max_length=120)
    visitor_phone: str | None = Field(default=None, max_length=32)
    purpose: Purpose = Purpose.GUEST
    plate: str | None = Field(default=None, max_length=16)
    valid_from: datetime
    valid_until: datetime
    entry_type: EntryType = EntryType.SINGLE

    @model_validator(mode="after")
    def _window(self) -> PassCreate:
        if self.valid_until <= self.valid_from:
            raise ValueError("validUntil must be after validFrom")
        if (self.valid_until - self.valid_from).days > 30:
            raise ValueError("A pass can be valid for at most 30 days")
        return self


class PassOut(ApiModel):
    id: uuid.UUID
    tower_id: uuid.UUID
    tower_name: str
    unit_id: uuid.UUID
    unit_number: str
    host_name: str | None
    visitor_name: str
    visitor_phone: str | None
    purpose: Purpose
    plate: str | None
    valid_from: datetime
    valid_until: datetime
    entry_type: EntryType
    status: PassStatus
    code: str
    token: str
    share_path: str
    used_count: int
    first_entry_at: datetime | None
    last_entry_at: datetime | None
    created_at: datetime


class PublicPassOut(ApiModel):
    """What anyone holding the share link may see: no phone number, no full unit number."""

    visitor_name: str
    host_first_name: str
    tower_name: str
    tower_name_ar: str
    community: str
    community_ar: str
    tower_image_url: str | None
    unit_masked: str
    purpose: Purpose
    entry_type: EntryType
    valid_from: datetime
    valid_until: datetime
    status: PassStatus
    code: str
    token: str


class PublicKeyOut(ApiModel):
    kid: str
    algorithm: str = "Ed25519"
    public_key: str  # base64url, raw 32 bytes


class BundlePass(ApiModel):
    id: uuid.UUID
    code: str
    visitor_name: str
    unit_number: str
    host_name: str | None
    purpose: Purpose
    plate: str | None
    valid_from: datetime
    valid_until: datetime
    entry_type: EntryType
    status: PassStatus
    used_count: int


class BlacklistOut(ApiModel):
    id: uuid.UUID
    tower_id: uuid.UUID | None
    name: str
    phone: str | None
    plate: str | None
    reason: str
    created_at: datetime


class BlacklistCreate(ApiModel):
    tower_id: uuid.UUID | None = None
    name: str = Field(min_length=2, max_length=120)
    phone: str | None = Field(default=None, max_length=32)
    plate: str | None = Field(default=None, max_length=16)
    reason: str = Field(min_length=3, max_length=300)


class GateBundle(ApiModel):
    """Everything the gate app needs to keep working offline for the rest of the day."""

    tower_id: uuid.UUID
    tower_name: str
    tower_name_ar: str
    generated_at: datetime
    valid_until: datetime
    public_keys: list[PublicKeyOut]
    passes: list[BundlePass]
    revoked_pass_ids: list[uuid.UUID]
    blacklist: list[BlacklistOut]


class CheckInIn(ApiModel):
    tower_id: uuid.UUID
    token: str | None = Field(default=None, max_length=2000)
    code: str | None = Field(default=None, max_length=12)
    client_event_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _one_credential(self) -> CheckInIn:
        if not self.token and not self.code:
            raise ValueError("Send the scanned token or the pass code")
        return self


class CheckInResult(ApiModel):
    result: GateResult
    accepted: bool
    message: str
    pass_id: uuid.UUID | None = None
    visit_id: uuid.UUID | None = None
    visitor_name: str | None = None
    unit_number: str | None = None
    host_name: str | None = None
    entry_type: EntryType | None = None
    client_event_id: uuid.UUID | None = None
    flagged: bool = False
    offline: bool = False


class OfflineEvent(ApiModel):
    client_event_id: uuid.UUID
    token: str | None = Field(default=None, max_length=2000)
    code: str | None = Field(default=None, max_length=12)
    scanned_at: datetime
    offline_result: GateResult = GateResult.ACCEPTED


class SyncIn(ApiModel):
    tower_id: uuid.UUID
    events: list[OfflineEvent] = Field(max_length=500)


class SyncOut(ApiModel):
    results: list[CheckInResult]
    accepted: int
    conflicts: int
    rejected: int


class VisitOut(ApiModel):
    id: uuid.UUID
    visitor_name: str
    purpose: Purpose
    unit_number: str | None
    entered_at: datetime
    exited_at: datetime | None
    offline: bool
    pass_id: uuid.UUID | None


class GateEventOut(ApiModel):
    id: uuid.UUID
    kind: GateEventKind
    result: GateResult
    visitor_name: str | None
    offline: bool
    flagged: bool
    scanned_at: datetime
    received_at: datetime
    note: str | None
    guard_name: str | None


class GateUnitOut(ApiModel):
    id: uuid.UUID
    number: str
    floor: int
    resident_names: list[str]


class WalkInCreate(ApiModel):
    tower_id: uuid.UUID
    unit_id: uuid.UUID
    visitor_name: str = Field(min_length=2, max_length=120)
    visitor_phone: str | None = Field(default=None, max_length=32)
    purpose: Purpose = Purpose.GUEST


class WalkInOut(ApiModel):
    id: uuid.UUID
    tower_id: uuid.UUID
    unit_id: uuid.UUID
    unit_number: str
    visitor_name: str
    visitor_phone: str | None
    purpose: Purpose
    status: WalkInStatus
    expires_at: datetime
    decided_at: datetime | None
    created_at: datetime


class WalkInDecision(ApiModel):
    approve: bool
