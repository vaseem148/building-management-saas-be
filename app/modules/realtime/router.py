"""The WebSocket endpoint. Authentication uses a short-lived, single-use ticket obtained over REST
(POST /api/realtime/ticket), because browsers cannot set an Authorization header on a WebSocket
and a long-lived access token should not travel in a URL."""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Annotated

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect

from app.core.logging import get_logger
from app.core.realtime import Connection
from app.core.services import get_services
from app.modules.auth import service as auth_service

router = APIRouter(tags=["realtime"])
log = get_logger(__name__)

PING_INTERVAL = 25.0
POLICY_VIOLATION = 1008
TRY_AGAIN_LATER = 1013


async def _sender(connection: Connection) -> None:
    websocket = connection.websocket
    while True:
        try:
            message = await asyncio.wait_for(connection.queue.get(), timeout=PING_INTERVAL)
        except TimeoutError:
            if connection.dropped:
                await websocket.close(code=TRY_AGAIN_LATER)
                return
            message = {"type": "ping"}
        await websocket.send_text(json.dumps(message, ensure_ascii=False, separators=(",", ":")))


async def _receiver(websocket: WebSocket) -> None:
    while True:
        text = await websocket.receive_text()
        if text in {"ping", '{"type":"ping"}'}:
            await websocket.send_text('{"type":"pong"}')


@router.websocket("/api/ws")
async def websocket_endpoint(websocket: WebSocket, ticket: Annotated[str | None, Query(max_length=128)] = None) -> None:
    services = get_services()
    origin = (websocket.headers.get("origin") or "").rstrip("/")
    if origin not in services.settings.web_origins:
        log.warning("ws_rejected", reason="origin", origin=origin or None)
        await websocket.close(code=POLICY_VIOLATION)
        return
    principal = await auth_service.consume_ws_ticket(services, ticket) if ticket else None
    if principal is None:
        log.info("ws_rejected", reason="ticket")
        await websocket.close(code=POLICY_VIOLATION)
        return

    await websocket.accept()
    connection = Connection(
        websocket=websocket,
        user_id=str(principal.user_id),
        org_id=str(principal.org_id) if principal.org_id else None,
        role=principal.role.value,
        all_towers=principal.all_towers,
        tower_ids=frozenset(str(tower_id) for tower_id in principal.tower_ids),
    )
    services.hub.add(connection)
    log.info("ws_connected", user_id=connection.user_id, role=connection.role, connections=services.hub.size)
    tasks: list[asyncio.Task[None]] = []
    try:
        await websocket.send_text(
            json.dumps({"type": "hello", "data": {"userId": connection.user_id, "role": connection.role}})
        )
        tasks = [asyncio.create_task(_sender(connection)), asyncio.create_task(_receiver(websocket))]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            exc = task.exception()
            if exc is not None and not isinstance(exc, WebSocketDisconnect | RuntimeError):
                log.warning("ws_task_failed", error=str(exc))
    finally:
        for task in tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        services.hub.remove(connection)
        log.info("ws_disconnected", user_id=connection.user_id, connections=services.hub.size)
