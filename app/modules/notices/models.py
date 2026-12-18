from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import Boolean, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.core.models_base import created_at_col, org_fk, str_enum, uuid_pk


class NoticeCategory(StrEnum):
    GENERAL = "general"
    MAINTENANCE = "maintenance"
    SAFETY = "safety"
    EVENT = "event"


class Notice(Base):
    __tablename__ = "notices"

    id: Mapped[uuid.UUID] = uuid_pk()
    org_id: Mapped[uuid.UUID] = org_fk()
    # NULL = organisation-wide notice.
    tower_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("towers.id", ondelete="CASCADE"), index=True)
    title_en: Mapped[str] = mapped_column(String(160))
    title_ar: Mapped[str] = mapped_column(String(160))
    body_en: Mapped[str] = mapped_column(Text)
    body_ar: Mapped[str] = mapped_column(Text)
    category: Mapped[NoticeCategory] = mapped_column(str_enum(NoticeCategory, "notice_category"))
    pinned: Mapped[bool] = mapped_column(Boolean, default=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    published_at: Mapped[datetime] = created_at_col()
    expires_at: Mapped[datetime | None]


class NoticeRead(Base):
    __tablename__ = "notice_reads"

    notice_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("notices.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    org_id: Mapped[uuid.UUID] = org_fk()
    read_at: Mapped[datetime] = created_at_col()
