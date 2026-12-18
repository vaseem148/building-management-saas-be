"""Gate race-condition demo against a running API (default http://127.0.0.1:4003).

1. Twenty guards scan the same single-entry pass at the same instant: exactly one is admitted.
2. Two gate tablets were offline and both admitted the same visitor; when they reconnect and
   sync at the same time, the server (the authority) keeps one admission and flags the other.
3. A tablet retries its sync batch: nothing is recorded twice (client event ids are idempotent).

Usage:  uv run python scripts/concurrency.py [BASE_URL]
"""

from __future__ import annotations

import asyncio
import sys
import time
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

BASE_URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:4003"
PASSWORD = "Demo@123"


async def login(client: httpx.AsyncClient, email: str) -> dict[str, str]:
    response = await client.post("/api/auth/login", json={"email": email, "password": PASSWORD})
    response.raise_for_status()
    return {"Authorization": f"Bearer {response.json()['accessToken']}"}


async def new_pass(client: httpx.AsyncClient, resident: dict[str, str], name: str) -> tuple[dict[str, Any], str]:
    me = (await client.get("/api/auth/me", headers=resident)).json()
    unit = me["units"][0]
    now = datetime.now(UTC)
    response = await client.post(
        "/api/passes",
        json={
            "unitId": unit["id"],
            "visitorName": name,
            "validFrom": (now - timedelta(minutes=10)).isoformat(),
            "validUntil": (now + timedelta(hours=2)).isoformat(),
            "entryType": "single",
        },
        headers=resident,
    )
    response.raise_for_status()
    return response.json(), unit["towerId"]


async def main() -> int:
    limits = httpx.Limits(max_connections=40, max_keepalive_connections=40)
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=30, limits=limits) as client:
        resident = await login(client, "resident@binaya.demo")
        guard = await login(client, "guard@binaya.demo")

        # 1. Twenty simultaneous online scans
        visitor_pass, tower_id = await new_pass(client, resident, "Race Test Visitor")
        body = {"towerId": tower_id, "token": visitor_pass["token"]}
        started = time.perf_counter()
        responses = await asyncio.gather(
            *[client.post("/api/gate/check-in", json=body, headers=guard) for _ in range(20)]
        )
        elapsed_ms = (time.perf_counter() - started) * 1000
        online = Counter(r.json()["result"] for r in responses)

        # 2. Two offline tablets admitted the same visitor; both sync at once
        offline_pass, _ = await new_pass(client, resident, "Offline Race Visitor")
        now = datetime.now(UTC)
        tablet_a = [
            {
                "clientEventId": str(uuid.uuid4()),
                "token": offline_pass["token"],
                "scannedAt": (now - timedelta(minutes=4)).isoformat(),
                "offlineResult": "accepted",
            }
        ]
        tablet_b = [
            {
                "clientEventId": str(uuid.uuid4()),
                "token": offline_pass["token"],
                "scannedAt": (now - timedelta(minutes=2)).isoformat(),
                "offlineResult": "accepted",
            }
        ]
        synced = await asyncio.gather(
            client.post("/api/gate/sync", json={"towerId": tower_id, "events": tablet_a}, headers=guard),
            client.post("/api/gate/sync", json={"towerId": tower_id, "events": tablet_b}, headers=guard),
        )
        offline = Counter(r.json()["results"][0]["result"] for r in synced)

        # 3. Tablet A retries the same batch
        retry = await client.post("/api/gate/sync", json={"towerId": tower_id, "events": tablet_a}, headers=guard)
        replayed = retry.json()["results"][0]["result"]
        events = (await client.get(f"/api/gate/{tower_id}/events", headers=guard)).json()
        recorded = sum(1 for event in events if event["visitorName"] == "Offline Race Visitor")

    ok_online = online["accepted"] == 1 and online["already_used"] == 19
    ok_offline = offline["accepted"] == 1 and offline["duplicate"] == 1
    ok_replay = replayed == synced[0].json()["results"][0]["result"] and recorded == 2

    print("Binaya gate concurrency check  ->", BASE_URL)
    print(f"  20 parallel scans of one single-entry pass ({elapsed_ms:.0f} ms): {dict(online)}")
    print(f"     exactly one admitted ........................ {'PASS' if ok_online else 'FAIL'}")
    print(f"  2 offline tablets admitted the same visitor: {dict(offline)}")
    print(f"     server keeps one, flags the other ........... {'PASS' if ok_offline else 'FAIL'}")
    print(f"  retried sync batch -> '{replayed}', gate events recorded: {recorded}")
    print(f"     idempotent replay ........................... {'PASS' if ok_replay else 'FAIL'}")
    return 0 if ok_online and ok_offline and ok_replay else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
