from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from sqlalchemy import text

from app.core.services import Services
from app.modules.tickets import service as tickets_service
from tests.conftest import PASSWORD

Auth = Callable[[str], Awaitable[dict[str, str]]]


async def _resident_home(client: httpx.AsyncClient, auth: Auth) -> dict[str, Any]:
    me = (await client.get("/api/auth/me", headers=await auth("resident"))).json()
    return me["units"][0]


async def _detail(client: httpx.AsyncClient, headers: dict[str, str], ticket_id: str) -> dict[str, Any]:
    response = await client.get(f"/api/tickets/{ticket_id}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def _act(client: httpx.AsyncClient, headers: dict[str, str], ticket_id: str, **body: Any) -> httpx.Response:
    return await client.post(f"/api/tickets/{ticket_id}/transitions", json=body, headers=headers)


async def test_preview_triages_with_rules_and_flags_emergencies(client: httpx.AsyncClient, auth: Auth) -> None:
    unit = await _resident_home(client, auth)
    preview = await client.post(
        "/api/tickets/preview",
        json={"unitId": unit["id"], "description": "Smoke and sparks are coming out of the kitchen socket"},
        headers=await auth("resident"),
    )
    assert preview.status_code == 200
    triage = preview.json()["triage"]
    assert triage == triage | {"category": "electrical", "priority": "emergency", "source": "rules"}
    assert triage["summaryAr"]


async def test_duplicate_suggestions_and_join(client: httpx.AsyncClient, auth: Auth, services: Services) -> None:
    unit = await _resident_home(client, auth)
    first = await client.post(
        "/api/tickets",
        json={
            "locationType": "common_area",
            "towerId": unit["towerId"],
            "areaLabel": "Gym",
            "description": "Water leaking from the ceiling in the gym near the treadmills",
        },
        headers=await auth("resident"),
    )
    assert first.status_code == 201, first.text
    original = first.json()["ticket"]
    assert original["category"] == "plumbing"

    neighbour_email = await _other_resident_email(services, unit["towerId"])
    login = await client.post("/api/auth/login", json={"email": neighbour_email, "password": PASSWORD})
    neighbour = {"Authorization": f"Bearer {login.json()['accessToken']}"}
    duplicate = await client.post(
        "/api/tickets/preview",
        json={
            "locationType": "common_area",
            "towerId": unit["towerId"],
            "areaLabel": "Gym",
            "description": "Ceiling is leaking water in the gym next to the treadmills",
        },
        headers=neighbour,
    )
    similar = duplicate.json()["similar"]
    assert similar
    assert similar[0]["id"] == original["id"]
    assert similar[0]["similarity"] >= services.embedder.duplicate_threshold

    unrelated = await client.post(
        "/api/tickets/preview",
        json={
            "locationType": "common_area",
            "towerId": unit["towerId"],
            "areaLabel": "Lobby",
            "description": "The lobby chandelier lights are flickering all evening",
        },
        headers=neighbour,
    )
    assert original["id"] not in {s["id"] for s in unrelated.json()["similar"]}

    joined = await client.post(f"/api/tickets/{original['id']}/join", headers=neighbour)
    assert joined.status_code == 200
    assert joined.json()["followersCount"] == 1
    assert joined.json()["isFollowing"] is True


async def _other_resident_email(services: Services, tower_id: str) -> str:
    async with services.db.system_session() as session:
        email: str = (
            await session.execute(
                text(
                    "SELECT u.email FROM users u JOIN unit_residents ur ON ur.user_id = u.id"
                    " JOIN units un ON un.id = ur.unit_id"
                    " WHERE un.tower_id = :tower AND u.role = 'resident' AND u.email <> 'resident@binaya.demo'"
                    " ORDER BY u.email LIMIT 1"
                ),
                {"tower": tower_id},
            )
        ).scalar_one()
    return email


async def test_auto_assignment_picks_a_skilled_technician(
    client: httpx.AsyncClient, auth: Auth, services: Services
) -> None:
    unit = await _resident_home(client, auth)
    created = await client.post(
        "/api/tickets",
        json={"unitId": unit["id"], "description": "The bedroom AC is blowing warm air and not cooling at all"},
        headers=await auth("resident"),
    )
    ticket = created.json()["ticket"]
    assert ticket["status"] == "open"
    assert services.jobs is not None
    assert await services.jobs.drain() >= 1

    detail = await _detail(client, await auth("manager"), ticket["id"])
    assert detail["status"] == "assigned"
    assert detail["assignee"]["role"] == "technician"
    auto = [e for e in detail["events"] if e["type"] == "status_changed" and e["data"].get("auto")]
    assert auto
    assert "ac_hvac skill" in auto[0]["data"]["reason"]


async def test_full_workflow_with_roles_and_internal_notes(
    client: httpx.AsyncClient, auth: Auth, services: Services
) -> None:
    resident, manager, tech = await auth("resident"), await auth("manager"), await auth("tech")
    unit = await _resident_home(client, auth)
    created = await client.post(
        "/api/tickets",
        json={"unitId": unit["id"], "description": "Electrical socket in the study room stopped working"},
        headers=resident,
    )
    ticket_id = created.json()["ticket"]["id"]
    tech_id = (await client.get("/api/auth/me", headers=tech)).json()["user"]["id"]

    assert (await _act(client, manager, ticket_id, action="assign", technicianId=tech_id)).status_code == 200
    forbidden = await _act(client, resident, ticket_id, action="start")
    assert forbidden.status_code == 403
    assert forbidden.json()["error"]["code"] == "FORBIDDEN_TRANSITION"
    assert (await _act(client, tech, ticket_id, action="start")).status_code == 200
    assert (
        await _act(client, tech, ticket_id, action="hold", note="Waiting for a replacement part")
    ).status_code == 200
    assert (await _act(client, tech, ticket_id, action="resume")).status_code == 200

    note = await client.post(
        f"/api/tickets/{ticket_id}/comments", json={"body": "Breaker was undersized", "internal": True}, headers=tech
    )
    assert note.status_code == 201
    await client.post(f"/api/tickets/{ticket_id}/comments", json={"body": "On my way"}, headers=tech)

    assert (await _act(client, tech, ticket_id, action="resolve", note="Replaced the socket")).status_code == 200
    closed = await _act(client, resident, ticket_id, action="close", rating=5, ratingComment="Quick and tidy")
    assert closed.status_code == 200
    assert closed.json()["status"] == "closed"

    invalid = await _act(client, tech, ticket_id, action="start")
    assert invalid.status_code == 409
    assert invalid.json()["error"]["code"] == "INVALID_TRANSITION"

    as_resident = await _detail(client, resident, ticket_id)
    as_manager = await _detail(client, manager, ticket_id)
    assert [c["body"] for c in as_resident["comments"]] == ["On my way"]
    assert len(as_manager["comments"]) == 2
    statuses = [e["data"]["to"] for e in as_manager["events"] if e["type"] == "status_changed"]
    assert statuses == ["assigned", "in_progress", "on_hold", "in_progress", "resolved", "closed"]
    assert as_manager["rating"] == 5
    assert as_manager["slaState"] == "met"


async def test_sla_scan_breaches_then_escalates(client: httpx.AsyncClient, auth: Auth, services: Services) -> None:
    unit = await _resident_home(client, auth)
    created = await client.post(
        "/api/tickets",
        json={"unitId": unit["id"], "description": "Kitchen sink drain is blocked and water is backing up"},
        headers=await auth("resident"),
    )
    ticket_id = created.json()["ticket"]["id"]
    async with services.db.system_session() as session:
        await session.execute(
            text(
                "UPDATE tickets SET created_at = now() - interval '10 days',"
                " sla_due_at = now() - interval '10 days' + (sla_due_at - created_at) WHERE id = :id"
            ),
            {"id": ticket_id},
        )
        await session.commit()

    await tickets_service.sla_scan_job(services, {})
    first = await _detail(client, await auth("manager"), ticket_id)
    assert first["slaBreached"] is True
    assert first["slaState"] == "breached"
    assert first["escalationLevel"] == 1

    await tickets_service.sla_scan_job(services, {})
    second = await _detail(client, await auth("manager"), ticket_id)
    assert second["escalationLevel"] == 2
    assert {"sla_breached", "escalated"} <= {e["type"] for e in second["events"]}


async def test_residents_only_see_their_own_tickets(client: httpx.AsyncClient, auth: Auth, services: Services) -> None:
    page = (await client.get("/api/tickets", params={"pageSize": 100}, headers=await auth("resident"))).json()
    me = (await client.get("/api/auth/me", headers=await auth("resident"))).json()
    for item in page["items"]:
        mine = item["reporter"] and item["reporter"]["id"] == me["user"]["id"]
        assert mine or item["locationType"] == "common_area" or item["unitNumber"] == "1204"
