"""Visitor passes: Ed25519 tokens, the single-entry guarantee under concurrency, offline sync."""

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from app.modules.passes.signing import InvalidPassToken, derive_signing_key, sign_pass, verify_pass_token

Auth = Callable[[str], Awaitable[dict[str, str]]]


def test_tokens_verify_offline_and_reject_tampering() -> None:
    key = derive_signing_key("test-secret-of-sufficient-length")
    now = datetime.now(UTC)
    token = sign_pass(
        key,
        pass_id=str(uuid.uuid4()),
        tower_id=str(uuid.uuid4()),
        valid_from=now,
        valid_until=now + timedelta(hours=2),
        entry_type="single",
        visitor="Amal Y.",
    )
    claims = verify_pass_token(token, {key.kid: key.public_raw})
    assert claims.visitor == "Amal Y."

    body, signature = token.rsplit(".", 1)
    forged = f"{body}.{'A' if signature[0] != 'A' else 'B'}{signature[1:]}"
    with pytest.raises(InvalidPassToken):
        verify_pass_token(forged, {key.kid: key.public_raw})
    other = derive_signing_key("another-secret-entirely-different")
    with pytest.raises(InvalidPassToken):
        verify_pass_token(token, {other.kid: other.public_raw})


async def _new_pass(client: httpx.AsyncClient, auth: Auth, **extra: Any) -> tuple[dict[str, Any], str]:
    me = (await client.get("/api/auth/me", headers=await auth("resident"))).json()
    unit = me["units"][0]
    now = datetime.now(UTC)
    body = {
        "unitId": unit["id"],
        "visitorName": "Test Visitor",
        "validFrom": (now - timedelta(minutes=5)).isoformat(),
        "validUntil": (now + timedelta(hours=2)).isoformat(),
    } | extra
    created = await client.post("/api/passes", json=body, headers=await auth("resident"))
    assert created.status_code == 201, created.text
    return created.json(), unit["towerId"]


async def test_twenty_parallel_scans_admit_exactly_one(client: httpx.AsyncClient, auth: Auth) -> None:
    visitor_pass, tower_id = await _new_pass(client, auth)
    guard = await auth("guard")
    responses = await asyncio.gather(
        *[
            client.post("/api/gate/check-in", json={"towerId": tower_id, "token": visitor_pass["token"]}, headers=guard)
            for _ in range(20)
        ]
    )
    results = [r.json()["result"] for r in responses]
    assert results.count("accepted") == 1
    assert results.count("already_used") == 19


async def test_offline_admissions_sync_with_server_authority(client: httpx.AsyncClient, auth: Auth) -> None:
    name = f"Offline Visitor {uuid.uuid4().hex[:6]}"
    visitor_pass, tower_id = await _new_pass(client, auth, visitorName=name)
    guard = await auth("guard")
    now = datetime.now(UTC)
    events = [
        {
            "clientEventId": str(uuid.uuid4()),
            "token": visitor_pass["token"],
            "scannedAt": (now - timedelta(minutes=m)).isoformat(),
        }
        for m in (3, 1)
    ]
    synced = (await client.post("/api/gate/sync", json={"towerId": tower_id, "events": events}, headers=guard)).json()
    assert [r["result"] for r in synced["results"]] == ["accepted", "duplicate"]
    assert (synced["accepted"], synced["conflicts"]) == (1, 1)

    replay = (await client.post("/api/gate/sync", json={"towerId": tower_id, "events": events}, headers=guard)).json()
    assert [r["result"] for r in replay["results"]] == ["accepted", "duplicate"]
    log = (await client.get(f"/api/gate/{tower_id}/events", headers=guard)).json()
    assert sum(1 for e in log if e["visitorName"] == name) == 2  # the replay added nothing


async def test_multi_entry_passes_can_be_reused(client: httpx.AsyncClient, auth: Auth) -> None:
    visitor_pass, tower_id = await _new_pass(client, auth, entryType="multi", visitorName="Daily Cleaner")
    guard = await auth("guard")
    for _ in range(2):
        scan = await client.post(
            "/api/gate/check-in", json={"towerId": tower_id, "token": visitor_pass["token"]}, headers=guard
        )
        assert scan.json()["result"] == "accepted"


async def test_revoked_blacklisted_and_wrong_tower(client: httpx.AsyncClient, auth: Auth) -> None:
    guard, manager = await auth("guard"), await auth("manager")
    revoked, tower_id = await _new_pass(client, auth)
    assert (await client.post(f"/api/passes/{revoked['id']}/revoke", headers=await auth("resident"))).status_code == 200
    scan = await client.post("/api/gate/check-in", json={"towerId": tower_id, "token": revoked["token"]}, headers=guard)
    assert scan.json()["result"] == "revoked"

    banned, _ = await _new_pass(client, auth, visitorName="Banned Person", visitorPhone="+971 50 111 2233")
    entry = await client.post(
        "/api/blacklist",
        json={"towerId": tower_id, "name": "Banned Person", "phone": "050 111 2233", "reason": "Repeated trespassing"},
        headers=manager,
    )
    assert entry.status_code == 201
    scan = await client.post("/api/gate/check-in", json={"towerId": tower_id, "token": banned["token"]}, headers=guard)
    assert scan.json()["result"] == "blacklisted"

    towers = (await client.get("/api/towers", headers=manager)).json()
    other_tower = next(t["id"] for t in towers if t["id"] != tower_id)
    fresh, _ = await _new_pass(client, auth)
    scan = await client.post(
        "/api/gate/check-in", json={"towerId": other_tower, "token": fresh["token"]}, headers=manager
    )
    assert scan.json()["result"] == "wrong_tower"


async def test_public_share_page_masks_the_unit(client: httpx.AsyncClient, auth: Auth) -> None:
    visitor_pass, _ = await _new_pass(client, auth)
    slug = visitor_pass["sharePath"].rsplit("/", 1)[-1]
    public = await client.get(f"/api/public/passes/{slug}")
    assert public.status_code == 200
    body = public.json()
    assert "1204" not in str(body)
    assert body["token"] == visitor_pass["token"]
    keys = (await client.get("/api/public/pass-keys")).json()
    assert keys[0]["algorithm"] == "Ed25519"
