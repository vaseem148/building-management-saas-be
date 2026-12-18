from collections.abc import Awaitable, Callable

import httpx

Auth = Callable[[str], Awaitable[dict[str, str]]]


async def test_notice_read_receipts(client: httpx.AsyncClient, auth: Auth) -> None:
    manager, resident = await auth("manager"), await auth("resident")
    towers = (await client.get("/api/towers", headers=manager)).json()
    marina = next(t for t in towers if t["name"] == "Marina Pearl Tower")
    created = await client.post(
        "/api/notices",
        json={
            "towerId": marina["id"],
            "titleEn": "Water tank cleaning on Friday",
            "titleAr": "تنظيف خزان المياه يوم الجمعة",
            "bodyEn": "Water will be off from 10:00 to 13:00.",
            "bodyAr": "ستنقطع المياه من الساعة 10:00 حتى 13:00.",
            "category": "maintenance",
        },
        headers=manager,
    )
    assert created.status_code == 201, created.text
    notice_id = created.json()["id"]

    feed = (await client.get("/api/notices", headers=resident)).json()
    assert any(n["id"] == notice_id and n["read"] is False for n in feed)
    assert (await client.post(f"/api/notices/{notice_id}/read", headers=resident)).status_code == 204
    assert (await client.post(f"/api/notices/{notice_id}/read", headers=resident)).status_code == 204

    receipts = (await client.get(f"/api/notices/{notice_id}/receipts", headers=manager)).json()
    assert receipts["readCount"] == 1
    assert receipts["audienceCount"] > 100
    assert [r["name"] for r in receipts["readers"]] == ["Sara Khalid"]

    org_wide = await client.post(
        "/api/notices",
        json={"titleEn": "Org wide", "titleAr": "عام", "bodyEn": "Body text", "bodyAr": "نص", "category": "general"},
        headers=manager,
    )
    assert org_wide.status_code == 403  # only the org admin can post to every tower


async def test_manager_dashboard_and_forecast(client: httpx.AsyncClient, auth: Auth) -> None:
    manager = await auth("manager")
    dashboard = (await client.get("/api/dashboard/manager", headers=manager)).json()
    assert dashboard["kpis"]["openTickets"] > 0
    assert 0 <= dashboard["kpis"]["slaCompliancePct"] <= 100
    assert any(r["assetLabel"] == "Lift B" for r in dashboard["recurring"])

    forecast = (await client.get("/api/dashboard/forecast", params={"category": "ac_hvac"}, headers=manager)).json()
    assert forecast["method"] == "holt_winters"
    assert len(forecast["history"]) == 52
    assert all(p["lower"] <= p["mean"] <= p["upper"] for p in forecast["points"])


async def test_technician_and_resident_home(client: httpx.AsyncClient, auth: Auth) -> None:
    tech = (await client.get("/api/dashboard/technician", headers=await auth("tech"))).json()
    assert tech["assigned"] + tech["inProgress"] + tech["onHold"] > 0
    home = await client.get("/api/dashboard/resident", headers=await auth("resident"))
    assert home.status_code == 200


async def test_super_admin_sees_every_org_and_billing(client: httpx.AsyncClient, auth: Auth) -> None:
    orgs = (await client.get("/api/admin/orgs", headers=await auth("superadmin"))).json()
    assert {o["name"] for o in orgs} == {"Seabright Property Management", "Oasis Lane Communities"}
    stats = await client.get("/api/admin/stats", headers=await auth("superadmin"))
    assert stats.status_code == 200
    billing = await client.get("/api/org/billing", headers=await auth("admin"))
    assert billing.status_code == 200
    assert (await client.get("/api/org/billing", headers=await auth("manager"))).status_code == 403
