from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, Response

from app.core.deps import CurrentPrincipal, ManagerPrincipal, TenantDB
from app.modules.notices import service
from app.modules.notices.schemas import NoticeCreate, NoticeOut, NoticeReceipts

router = APIRouter(prefix="/api/notices", tags=["notices"])


@router.get("", response_model=list[NoticeOut])
async def list_notices(
    principal: CurrentPrincipal,
    db: TenantDB,
    tower_id: Annotated[uuid.UUID | None, Query(alias="towerId")] = None,
) -> list[NoticeOut]:
    """Notices for the caller's towers plus organisation-wide ones, with their read state."""
    return await service.list_notices(db, principal, tower_id)


@router.post("", response_model=NoticeOut, status_code=201)
async def create_notice(body: NoticeCreate, principal: ManagerPrincipal, db: TenantDB) -> NoticeOut:
    return await service.create_notice(db, principal, body)


@router.post("/{notice_id}/read", status_code=204)
async def mark_read(notice_id: uuid.UUID, principal: CurrentPrincipal, db: TenantDB) -> Response:
    await service.mark_read(db, principal, notice_id)
    return Response(status_code=204)


@router.get("/{notice_id}/receipts", response_model=NoticeReceipts)
async def receipts(notice_id: uuid.UUID, _principal: ManagerPrincipal, db: TenantDB) -> NoticeReceipts:
    """Who has read the notice and who has not (residents in the notice's audience)."""
    return await service.receipts(db, notice_id)


@router.delete("/{notice_id}", status_code=204)
async def delete_notice(notice_id: uuid.UUID, principal: ManagerPrincipal, db: TenantDB) -> Response:
    await service.delete_notice(db, principal, notice_id)
    return Response(status_code=204)
