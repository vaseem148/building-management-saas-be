"""Building notices with read receipts. Tower scoping is enforced by row-level security."""

from __future__ import annotations

import uuid

from sqlalchemy import exists, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import utcnow
from app.core.errors import ForbiddenError, NotFoundError
from app.core.realtime import publish
from app.core.tenancy import Principal, Role
from app.modules.auth.models import User
from app.modules.notices.models import Notice, NoticeRead
from app.modules.notices.schemas import NoticeCreate, NoticeOut, NoticeReader, NoticeReceipts
from app.modules.property.models import Tower, Unit, UnitResident


async def _audience(db: AsyncSession) -> tuple[dict[uuid.UUID, int], int]:
    """Residents per tower, and in total, that this caller can see."""
    rows = (
        await db.execute(
            select(Unit.tower_id, func.count(func.distinct(UnitResident.user_id)))
            .join(UnitResident, UnitResident.unit_id == Unit.id)
            .group_by(Unit.tower_id)
        )
    ).all()
    per_tower = {tower_id: int(count) for tower_id, count in rows}
    total = int(await db.scalar(select(func.count(func.distinct(UnitResident.user_id)))) or 0)
    return per_tower, total


async def _read_counts(db: AsyncSession, notice_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    if not notice_ids:
        return {}
    rows = (
        await db.execute(
            select(NoticeRead.notice_id, func.count())
            .join(User, User.id == NoticeRead.user_id)
            .where(NoticeRead.notice_id.in_(notice_ids), User.role == Role.RESIDENT)
            .group_by(NoticeRead.notice_id)
        )
    ).all()
    return {notice_id: int(count) for notice_id, count in rows}


async def list_notices(db: AsyncSession, principal: Principal, tower_id: uuid.UUID | None) -> list[NoticeOut]:
    now = utcnow()
    read_by_me = exists().where(NoticeRead.notice_id == Notice.id, NoticeRead.user_id == principal.user_id)
    stmt = (
        select(Notice, Tower.name, User.name, read_by_me)
        .outerjoin(Tower, Tower.id == Notice.tower_id)
        .outerjoin(User, User.id == Notice.created_by)
        .where(or_(Notice.expires_at.is_(None), Notice.expires_at > now))
    )
    if tower_id:
        stmt = stmt.where(or_(Notice.tower_id.is_(None), Notice.tower_id == tower_id))
    rows = (await db.execute(stmt.order_by(Notice.pinned.desc(), Notice.published_at.desc()).limit(50))).all()
    counts: dict[uuid.UUID, int] = {}
    per_tower: dict[uuid.UUID, int] = {}
    total = 0
    if principal.is_manager:
        counts = await _read_counts(db, [notice.id for notice, *_ in rows])
        per_tower, total = await _audience(db)
    return [
        NoticeOut(
            id=notice.id,
            tower_id=notice.tower_id,
            tower_name=tower_name,
            title_en=notice.title_en,
            title_ar=notice.title_ar,
            body_en=notice.body_en,
            body_ar=notice.body_ar,
            category=notice.category,
            pinned=notice.pinned,
            published_at=notice.published_at,
            expires_at=notice.expires_at,
            author_name=author_name,
            read=bool(read),
            read_count=counts.get(notice.id, 0) if principal.is_manager else None,
            audience_count=(per_tower.get(notice.tower_id, 0) if notice.tower_id else total)
            if principal.is_manager
            else None,
        )
        for notice, tower_name, author_name, read in rows
    ]


async def create_notice(db: AsyncSession, principal: Principal, body: NoticeCreate) -> NoticeOut:
    assert principal.org_id is not None
    if body.tower_id is None and principal.role != Role.ORG_ADMIN:
        raise ForbiddenError("Only an organisation admin can post to every tower", code="ORG_WIDE_FORBIDDEN")
    if body.tower_id is not None and not principal.can_access_tower(body.tower_id):
        raise ForbiddenError("You do not manage this tower", code="TOWER_FORBIDDEN")
    tower = await db.get(Tower, body.tower_id) if body.tower_id else None
    if body.tower_id and tower is None:
        raise NotFoundError("Tower not found", code="TOWER_NOT_FOUND")
    notice = Notice(
        org_id=principal.org_id,
        tower_id=body.tower_id,
        title_en=body.title_en.strip(),
        title_ar=body.title_ar.strip(),
        body_en=body.body_en.strip(),
        body_ar=body.body_ar.strip(),
        category=body.category,
        pinned=body.pinned,
        expires_at=body.expires_at,
        created_by=principal.user_id,
    )
    db.add(notice)
    await db.flush()
    await db.refresh(notice)
    await publish(
        db,
        type="notice.published",
        org_id=principal.org_id,
        tower_id=body.tower_id,
        data={
            "id": notice.id,
            "titleEn": notice.title_en,
            "titleAr": notice.title_ar,
            "category": notice.category.value,
        },
    )
    await db.commit()
    return NoticeOut(
        id=notice.id,
        tower_id=notice.tower_id,
        tower_name=tower.name if tower else None,
        title_en=notice.title_en,
        title_ar=notice.title_ar,
        body_en=notice.body_en,
        body_ar=notice.body_ar,
        category=notice.category,
        pinned=notice.pinned,
        published_at=notice.published_at,
        expires_at=notice.expires_at,
        author_name=principal.name or None,
        read=False,
        read_count=0,
        audience_count=0,
    )


async def mark_read(db: AsyncSession, principal: Principal, notice_id: uuid.UUID) -> None:
    assert principal.org_id is not None
    if await db.get(Notice, notice_id) is None:
        raise NotFoundError("Notice not found", code="NOTICE_NOT_FOUND")
    await db.execute(
        pg_insert(NoticeRead)
        .values(notice_id=notice_id, user_id=principal.user_id, org_id=principal.org_id)
        .on_conflict_do_nothing(index_elements=["notice_id", "user_id"])
    )
    await db.commit()


async def receipts(db: AsyncSession, notice_id: uuid.UUID) -> NoticeReceipts:
    notice = await db.get(Notice, notice_id)
    if notice is None:
        raise NotFoundError("Notice not found", code="NOTICE_NOT_FOUND")
    audience = (
        select(User.id, User.name, func.min(Unit.number).label("unit_number"))
        .join(UnitResident, UnitResident.user_id == User.id)
        .join(Unit, Unit.id == UnitResident.unit_id)
        .where(User.role == Role.RESIDENT)
        .group_by(User.id, User.name)
    )
    if notice.tower_id:
        audience = audience.where(Unit.tower_id == notice.tower_id)
    residents = (await db.execute(audience)).all()
    reads = dict(
        (
            await db.execute(select(NoticeRead.user_id, NoticeRead.read_at).where(NoticeRead.notice_id == notice_id))
        ).all()
    )
    readers = sorted(
        (
            NoticeReader(name=name, unit_number=unit_number, read_at=reads[user_id])
            for user_id, name, unit_number in residents
            if user_id in reads
        ),
        key=lambda reader: reader.read_at,
        reverse=True,
    )
    not_read = sorted(name for user_id, name, _ in residents if user_id not in reads)
    return NoticeReceipts(
        notice_id=notice_id,
        read_count=len(readers),
        audience_count=len(residents),
        readers=readers,
        not_read=not_read,
    )


async def delete_notice(db: AsyncSession, principal: Principal, notice_id: uuid.UUID) -> None:
    notice = await db.get(Notice, notice_id)
    if notice is None:
        raise NotFoundError("Notice not found", code="NOTICE_NOT_FOUND")
    if notice.tower_id is None and principal.role != Role.ORG_ADMIN:
        raise ForbiddenError("Only an organisation admin can remove an organisation-wide notice")
    await db.delete(notice)
    await db.commit()
