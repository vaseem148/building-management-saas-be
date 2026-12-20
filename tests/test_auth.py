from collections.abc import Awaitable, Callable

import httpx
import pytest

from app.core.ratelimit import SlidingWindowLimiter
from app.core.security import hash_password, password_needs_rehash, verify_password
from app.core.services import Services
from tests.conftest import PASSWORD

REFRESH_COOKIE = "binaya_rt"


@pytest.mark.parametrize(
    ("who", "role"),
    [
        ("admin", "org_admin"),
        ("manager", "property_manager"),
        ("tech", "technician"),
        ("guard", "security_guard"),
        ("resident", "resident"),
        ("resident2", "resident"),
        ("superadmin", "super_admin"),
    ],
)
async def test_every_demo_account_signs_in(client: httpx.AsyncClient, who: str, role: str) -> None:
    response = await client.post("/api/auth/login", json={"email": f"{who}@binaya.demo", "password": PASSWORD})
    assert response.status_code == 200
    assert response.json()["user"]["role"] == role


async def test_wrong_password_is_rejected_without_detail(client: httpx.AsyncClient) -> None:
    response = await client.post("/api/auth/login", json={"email": "manager@binaya.demo", "password": "nope-nope"})
    assert response.status_code == 401
    unknown = await client.post("/api/auth/login", json={"email": "ghost@binaya.demo", "password": "nope-nope"})
    assert unknown.json()["error"]["message"] == response.json()["error"]["message"]


async def test_me_returns_tenant_context(
    client: httpx.AsyncClient, auth: Callable[[str], Awaitable[dict[str, str]]]
) -> None:
    resident = (await client.get("/api/auth/me", headers=await auth("resident"))).json()
    assert [(u["number"], u["towerName"]) for u in resident["units"]] == [("1204", "Marina Pearl Tower")]
    manager = (await client.get("/api/auth/me", headers=await auth("manager"))).json()
    assert sorted(t["name"] for t in manager["towers"]) == ["Lakeview Heights", "Marina Pearl Tower"]


async def test_refresh_rotates_and_reuse_revokes_the_whole_family(fresh_client: httpx.AsyncClient) -> None:
    login = await fresh_client.post("/api/auth/login", json={"email": "admin@binaya.demo", "password": PASSWORD})
    first = login.cookies[REFRESH_COOKIE]
    set_cookie = login.headers["set-cookie"].lower()
    assert "httponly" in set_cookie
    assert "path=/api/auth" in set_cookie

    rotated = await fresh_client.post("/api/auth/refresh")
    assert rotated.status_code == 200
    second = rotated.cookies[REFRESH_COOKIE]
    assert second != first

    # An attacker replays the first (already rotated) token: the whole chain is revoked...
    fresh_client.cookies.clear()
    replay = await fresh_client.post("/api/auth/refresh", headers={"Cookie": f"{REFRESH_COOKIE}={first}"})
    assert replay.status_code == 401
    assert replay.json()["error"]["code"] == "REFRESH_REUSED"
    # ...including the legitimate newest token.
    fresh_client.cookies.clear()
    after = await fresh_client.post("/api/auth/refresh", headers={"Cookie": f"{REFRESH_COOKIE}={second}"})
    assert after.status_code == 401


async def test_a_lost_refresh_answer_keeps_the_session(
    fresh_client: httpx.AsyncClient, services: Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page that is reloaded while it loads never stores the new cookie and sends the old one."""

    async def refresh(token: str) -> httpx.Response:
        fresh_client.cookies.clear()
        return await fresh_client.post("/api/auth/refresh", headers={"Cookie": f"{REFRESH_COOKIE}={token}"})

    monkeypatch.setattr(services.settings, "refresh_reuse_grace_seconds", 30)
    login = await fresh_client.post("/api/auth/login", json={"email": "guard@binaya.demo", "password": PASSWORD})
    old = login.cookies[REFRESH_COOKIE]
    lost, kept = await refresh(old), await refresh(old)
    assert lost.status_code == kept.status_code == 200
    assert len({old, lost.cookies[REFRESH_COOKIE], kept.cookies[REFRESH_COOKIE]}) == 3
    newest = await refresh(kept.cookies[REFRESH_COOKIE])
    assert newest.status_code == 200

    # After the grace period the old token counts as stolen and ends every session of that login.
    monkeypatch.setattr(services.settings, "refresh_reuse_grace_seconds", 0)
    replayed = await refresh(old)
    assert replayed.status_code == 401
    assert replayed.json()["error"]["code"] == "REFRESH_REUSED"
    assert (await refresh(newest.cookies[REFRESH_COOKIE])).status_code == 401


async def test_logout_ends_the_session(fresh_client: httpx.AsyncClient) -> None:
    await fresh_client.post("/api/auth/login", json={"email": "tech@binaya.demo", "password": PASSWORD})
    assert (await fresh_client.post("/api/auth/logout")).status_code == 200
    assert (await fresh_client.post("/api/auth/refresh")).status_code == 401


async def test_role_guards(client: httpx.AsyncClient, auth: Callable[[str], Awaitable[dict[str, str]]]) -> None:
    assert (await client.get("/api/admin/orgs", headers=await auth("manager"))).status_code == 403
    assert (await client.get("/api/admin/orgs", headers=await auth("superadmin"))).status_code == 200
    assert (await client.get("/api/dashboard/manager", headers=await auth("resident"))).status_code == 403
    assert (await client.get("/api/tickets", headers={"Authorization": "Bearer forged.token.value"})).status_code == 401


def test_argon2id_hashing() -> None:
    hashed = hash_password("Correct-Horse-9")
    assert hashed.startswith("$argon2id$")
    assert verify_password(hashed, "Correct-Horse-9")
    assert not verify_password(hashed, "wrong")
    assert not password_needs_rehash(hashed)


def test_sliding_window_limiter() -> None:
    limiter = SlidingWindowLimiter(3)
    assert [limiter.hit("1.2.3.4") for _ in range(4)] == [True, True, True, False]
    assert limiter.hit("5.6.7.8")
