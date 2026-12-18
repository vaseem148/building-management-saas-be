"""WebSocket fan-out: REST ticket -> /api/ws -> LISTEN/NOTIFY -> the right users only.

The socket is driven through the ASGI interface directly (no network port is opened).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from fastapi import FastAPI

from tests.conftest import WEB_ORIGIN

Auth = Callable[[str], Awaitable[dict[str, str]]]


class AsgiWebSocket:
    def __init__(self, app: FastAPI, ticket: str | None, origin: str = WEB_ORIGIN) -> None:
        query = f"ticket={ticket}" if ticket else ""
        scope: dict[str, Any] = {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "scheme": "ws",
            "http_version": "1.1",
            "path": "/api/ws",
            "raw_path": b"/api/ws",
            "query_string": query.encode(),
            "root_path": "",
            "headers": [(b"host", b"testserver"), (b"origin", origin.encode())],
            "client": ("127.0.0.1", 50000),
            "server": ("testserver", 80),
            "subprotocols": [],
            "state": {},
        }
        self.to_app: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.from_app: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.task = asyncio.create_task(app(scope, self.to_app.get, self.from_app.put))

    async def connect(self) -> dict[str, Any]:
        await self.to_app.put({"type": "websocket.connect"})
        return await asyncio.wait_for(self.from_app.get(), 5)

    async def receive_json(self, timeout: float = 5) -> dict[str, Any]:
        message = await asyncio.wait_for(self.from_app.get(), timeout)
        assert message["type"] == "websocket.send", message
        data: dict[str, Any] = json.loads(message["text"])
        return data

    async def receive_until(self, event_type: str, timeout: float = 5) -> dict[str, Any]:
        async with asyncio.timeout(timeout):
            while True:
                event = await self.receive_json(timeout)
                if event["type"] == event_type:
                    return event

    async def close(self) -> None:
        await self.to_app.put({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(self.task, 5)


async def _ws_ticket(client: httpx.AsyncClient, headers: dict[str, str]) -> str:
    response = await client.post("/api/realtime/ticket", headers=headers)
    assert response.status_code == 200
    ticket: str = response.json()["ticket"]
    return ticket


async def test_bad_origin_and_bad_ticket_are_refused(app: FastAPI, client: httpx.AsyncClient, auth: Auth) -> None:
    ticket = await _ws_ticket(client, await auth("manager"))
    evil = AsgiWebSocket(app, ticket, origin="https://evil.example")
    assert (await evil.connect()) == {"type": "websocket.close", "code": 1008, "reason": ""}
    await evil.task

    forged = AsgiWebSocket(app, "not-a-real-ticket")
    assert (await forged.connect())["type"] == "websocket.close"
    await forged.task


async def test_tickets_are_single_use_and_events_fan_out(app: FastAPI, client: httpx.AsyncClient, auth: Auth) -> None:
    ticket = await _ws_ticket(client, await auth("manager"))
    manager_ws = AsgiWebSocket(app, ticket)
    assert (await manager_ws.connect())["type"] == "websocket.accept"
    hello = await manager_ws.receive_json()
    assert hello["type"] == "hello"
    assert hello["data"]["role"] == "property_manager"

    reused = AsgiWebSocket(app, ticket)
    assert (await reused.connect())["type"] == "websocket.close"
    await reused.task

    other_org_ws = AsgiWebSocket(app, await _ws_ticket(client, await auth("resident2")))
    assert (await other_org_ws.connect())["type"] == "websocket.accept"
    await other_org_ws.receive_json()

    me = (await client.get("/api/auth/me", headers=await auth("resident"))).json()
    created = await client.post(
        "/api/tickets",
        json={"unitId": me["units"][0]["id"], "description": "Bathroom extractor fan is rattling very loudly"},
        headers=await auth("resident"),
    )
    number = created.json()["ticket"]["number"]

    event = await manager_ws.receive_until("ticket.created")
    assert event["data"]["number"] == number
    try:
        leaked = await other_org_ws.receive_until("ticket.created", timeout=1)
    except TimeoutError:
        leaked = None
    assert leaked is None  # another organisation never hears about it

    await manager_ws.close()
    await other_org_ws.close()
