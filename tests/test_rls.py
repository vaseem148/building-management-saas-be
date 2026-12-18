"""Tenant isolation is enforced by PostgreSQL row-level security, not by WHERE clauses in Python.

These tests run raw SQL with no filters at all and still only see the current tenant's rows.
"""

from collections.abc import Awaitable, Callable

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.core.services import Services
from app.core.tenancy import Principal


async def _org_ids(services: Services) -> dict[str, str]:
    async with services.db.system_session() as session:
        rows = (await session.execute(text("SELECT name, id::text FROM organizations"))).all()
    return {str(name): str(org_id) for name, org_id in rows}


async def test_raw_select_only_returns_the_current_org(
    services: Services, principal_of: Callable[[str], Awaitable[Principal]]
) -> None:
    admin = await principal_of("admin")
    async with services.db.system_session() as session:
        expected = (
            await session.execute(text("SELECT count(*) FROM tickets WHERE org_id = :org"), {"org": admin.org_id})
        ).scalar_one()
        total = (await session.execute(text("SELECT count(*) FROM tickets"))).scalar_one()
    async with services.db.tenant_session(admin) as session:
        rows = (await session.execute(text("SELECT * FROM tickets"))).mappings().all()
    assert total > len(rows) == expected > 0
    assert {row["org_id"] for row in rows} == {admin.org_id}


async def test_tower_scope_limits_a_property_manager(
    services: Services, principal_of: Callable[[str], Awaitable[Principal]]
) -> None:
    manager = await principal_of("manager")
    assert not manager.all_towers
    assert len(manager.tower_ids) == 2
    async with services.db.tenant_session(manager) as session:
        towers = set((await session.execute(text("SELECT DISTINCT tower_id FROM tickets"))).scalars())
        visible_towers = set((await session.execute(text("SELECT id FROM towers"))).scalars())
    assert towers == set(manager.tower_ids)
    assert visible_towers == set(manager.tower_ids)


async def test_no_tenant_context_means_no_rows(services: Services) -> None:
    async with services.db.system_session() as session:
        await session.execute(text("SET LOCAL ROLE binaya_app"))
        assert (await session.execute(text("SELECT count(*) FROM tickets"))).scalar_one() == 0
        assert (await session.execute(text("SELECT count(*) FROM users"))).scalar_one() == 0


async def test_cross_tenant_writes_are_impossible(
    services: Services, principal_of: Callable[[str], Awaitable[Principal]]
) -> None:
    admin = await principal_of("admin")
    other_org = next(org for name, org in (await _org_ids(services)).items() if name.startswith("Oasis"))
    async with services.db.tenant_session(admin) as session:
        updated = await session.execute(
            text("UPDATE tickets SET title = 'pwned' WHERE org_id = :org"), {"org": other_org}
        )
        assert updated.rowcount == 0  # type: ignore[attr-defined]
        await session.rollback()
    with pytest.raises(DBAPIError, match="row-level security"):
        async with services.db.tenant_session(admin) as session:
            await session.execute(
                text(
                    "INSERT INTO blacklist_entries (id, org_id, name, reason, created_at)"
                    " VALUES (gen_random_uuid(), :org, 'X', 'cross-tenant write', now())"
                ),
                {"org": other_org},
            )


async def test_tenants_cannot_read_auth_secrets(
    services: Services, principal_of: Callable[[str], Awaitable[Principal]]
) -> None:
    admin = await principal_of("admin")
    with pytest.raises(DBAPIError, match="permission denied"):
        async with services.db.tenant_session(admin) as session:
            await session.execute(text("SELECT * FROM refresh_tokens"))


async def test_api_hides_other_orgs_records(
    client: httpx.AsyncClient, auth: Callable[[str], Awaitable[dict[str, str]]]
) -> None:
    org1_tickets = (await client.get("/api/tickets", headers=await auth("manager"))).json()["items"]
    target = org1_tickets[0]["id"]
    assert (await client.get(f"/api/tickets/{target}", headers=await auth("resident2"))).status_code == 404
    assert (await client.post(f"/api/tickets/{target}/join", headers=await auth("resident2"))).status_code == 404
    org2_numbers = {
        t["towerName"] for t in (await client.get("/api/tickets", headers=await auth("resident2"))).json()["items"]
    }
    assert org2_numbers.isdisjoint({"Marina Pearl Tower", "Lakeview Heights", "Canal Crest Residences"})
