"""Real-time fan-out: PostgreSQL LISTEN/NOTIFY -> WebSocket hub.

Services call `publish()` inside their transaction. PostgreSQL only delivers a NOTIFY when the
transaction commits, so clients never hear about changes that were rolled back. Every API instance
keeps one dedicated LISTEN connection and forwards each event to the sockets it holds, filtered by
organisation, tower scope, role and/or explicit user ids. No Redis, no sticky sessions.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import asyncpg
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.websockets import WebSocket

from app.core.db import asyncpg_connect_kwargs
from app.core.logging import get_logger
from app.core.metrics import REALTIME_EVENTS, WS_CONNECTIONS
from app.core.tenancy import Role

log = get_logger(__name__)

EVENTS_CHANNEL = "binaya_events"
_MAX_NOTIFY_BYTES = 7500  # PostgreSQL's NOTIFY payload limit is 8000 bytes


def _jsonable(value: Any) -> Any:
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"Not JSON serialisable: {type(value).__name__}")


async def publish(
    session: AsyncSession,
    *,
    type: str,  # noqa: A002 - mirrors the wire format
    org_id: uuid.UUID | None,
    data: dict[str, Any],
    tower_id: uuid.UUID | None = None,
    user_ids: Iterable[uuid.UUID] | None = None,
    roles: Iterable[Role] | None = None,
) -> None:
    """Queues an event for delivery when the current transaction commits."""
    envelope: dict[str, Any] = {
        "type": type,
        "org": str(org_id) if org_id else None,
        "tower": str(tower_id) if tower_id else None,
        "users": sorted({str(user_id) for user_id in user_ids}) if user_ids else None,
        "roles": sorted({role.value for role in roles}) if roles else None,
        "data": data,
        "at": datetime.now(UTC).isoformat(),
    }
    payload = json.dumps(envelope, default=_jsonable, ensure_ascii=False, separators=(",", ":"))
    if len(payload.encode()) > _MAX_NOTIFY_BYTES:
        envelope["data"] = {"id": data.get("id"), "truncated": True}
        payload = json.dumps(envelope, default=_jsonable, separators=(",", ":"))
    await session.execute(text("SELECT pg_notify(:channel, :payload)"), {"channel": EVENTS_CHANNEL, "payload": payload})


@dataclass(eq=False)
class Connection:
    websocket: WebSocket
    user_id: str
    org_id: str | None
    role: str
    all_towers: bool
    tower_ids: frozenset[str]
    queue: asyncio.Queue[dict[str, Any]] = field(default_factory=lambda: asyncio.Queue(maxsize=200))
    dropped: bool = False  # set when the hub gave up on a slow consumer

    def wants(self, event: dict[str, Any]) -> bool:
        if event.get("org") != self.org_id:
            return False
        users = event.get("users")
        if users:
            return self.user_id in users
        roles = event.get("roles")
        if roles and self.role not in roles:
            return False
        tower = event.get("tower")
        return not (tower and not self.all_towers and tower not in self.tower_ids)


class Hub:
    """The sockets held by this instance."""

    def __init__(self) -> None:
        self._by_org: dict[str | None, set[Connection]] = {}

    def add(self, connection: Connection) -> None:
        self._by_org.setdefault(connection.org_id, set()).add(connection)
        WS_CONNECTIONS.inc()

    def remove(self, connection: Connection) -> None:
        bucket = self._by_org.get(connection.org_id)
        if bucket and connection in bucket:
            bucket.discard(connection)
            WS_CONNECTIONS.dec()

    @property
    def size(self) -> int:
        return sum(len(bucket) for bucket in self._by_org.values())

    def dispatch(self, event: dict[str, Any]) -> int:
        delivered = 0
        for connection in list(self._by_org.get(event.get("org"), ())):
            if not connection.wants(event):
                continue
            message = {"type": event["type"], "data": event.get("data", {}), "at": event.get("at")}
            try:
                connection.queue.put_nowait(message)
                delivered += 1
            except asyncio.QueueFull:
                log.warning("ws_slow_consumer_dropped", user_id=connection.user_id)
                connection.dropped = True
                self.remove(connection)
        if delivered:
            REALTIME_EVENTS.labels(type=event["type"]).inc(delivered)
        return delivered

    def dispatch_raw(self, payload: str) -> None:
        try:
            event = json.loads(payload)
        except json.JSONDecodeError:
            log.warning("realtime_bad_payload")
            return
        self.dispatch(event)


class PgListener:
    """One LISTEN connection per instance, reconnecting with backoff if it drops."""

    def __init__(self, raw_url: str, handlers: dict[str, Callable[[str], None]]) -> None:
        self._connect_kwargs = asyncpg_connect_kwargs(raw_url)
        self._handlers = handlers
        self._task: asyncio.Task[None] | None = None
        self._connected = asyncio.Event()
        self.listening = False

    async def start(self, wait: float = 10.0) -> None:
        self._task = asyncio.create_task(self._run(), name="pg-listener")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._connected.wait(), timeout=wait)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        self.listening = False

    async def _run(self) -> None:
        delay = 1.0
        while True:
            connection: asyncpg.Connection | None = None
            try:
                connection = await asyncpg.connect(**self._connect_kwargs)
                closed = asyncio.Event()
                connection.add_termination_listener(lambda _conn, done=closed: done.set())
                for channel, handler in self._handlers.items():
                    await connection.add_listener(channel, self._make_callback(handler))
                self.listening = True
                self._connected.set()
                delay = 1.0
                log.info("pg_listener_ready", channels=list(self._handlers))
                while not closed.is_set():
                    # Ping so a silently dropped connection (e.g. a suspended Neon compute) is noticed.
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(closed.wait(), timeout=30)
                    if not closed.is_set():
                        await connection.execute("SELECT 1")
            except asyncio.CancelledError:
                if connection is not None and not connection.is_closed():
                    await connection.close()
                raise
            except Exception as exc:  # noqa: BLE001 - reconnect on any failure
                log.warning("pg_listener_disconnected", error=str(exc), retry_in=delay)
            self.listening = False
            if connection is not None and not connection.is_closed():
                with contextlib.suppress(Exception):
                    await connection.close()
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30.0)

    @staticmethod
    def _make_callback(handler: Callable[[str], None]) -> Callable[[Any, int, str, str], None]:
        def _callback(_connection: Any, _pid: int, _channel: str, payload: str) -> None:
            handler(payload)

        return _callback
