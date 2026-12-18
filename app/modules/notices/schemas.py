from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import Field

from app.core.schemas import ApiModel
from app.modules.notices.models import NoticeCategory


class NoticeCreate(ApiModel):
    tower_id: uuid.UUID | None = None  # None = every tower in the organisation
    title_en: str = Field(min_length=3, max_length=160)
    title_ar: str = Field(min_length=2, max_length=160)
    body_en: str = Field(min_length=3, max_length=4000)
    body_ar: str = Field(min_length=2, max_length=4000)
    category: NoticeCategory = NoticeCategory.GENERAL
    pinned: bool = False
    expires_at: datetime | None = None


class NoticeOut(ApiModel):
    id: uuid.UUID
    tower_id: uuid.UUID | None
    tower_name: str | None
    title_en: str
    title_ar: str
    body_en: str
    body_ar: str
    category: NoticeCategory
    pinned: bool
    published_at: datetime
    expires_at: datetime | None
    author_name: str | None
    read: bool
    read_count: int | None = None  # managers only
    audience_count: int | None = None  # managers only


class NoticeReader(ApiModel):
    name: str
    unit_number: str | None
    read_at: datetime


class NoticeReceipts(ApiModel):
    notice_id: uuid.UUID
    read_count: int
    audience_count: int
    readers: list[NoticeReader]
    not_read: list[str]
