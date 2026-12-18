"""Seeds a realistic demo dataset when the database is empty.

Two management companies, five towers, ~700 units, ~650 residents, staff for every role, a little
over two years of seasonal ticket history (so the Holt-Winters forecast has two full seasons to
learn from), live tickets in every workflow state, visitor passes with gate logs, notices with
read receipts and mock invoices. Deterministic apart from being anchored to the current time.
"""

from __future__ import annotations

import math
import random
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

import numpy as np
from sqlalchemy import func, insert, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.rules import rules_triage
from app.core.clock import DUBAI, utcnow
from app.core.logging import get_logger
from app.core.security import hash_password, human_code, new_opaque_token, sha256_hex
from app.core.services import Services
from app.core.tenancy import Role
from app.modules.auth.models import User
from app.modules.notices.models import Notice, NoticeCategory, NoticeRead
from app.modules.orgs.models import Invoice, InvoiceStatus, Organization, OrgStatus
from app.modules.orgs.service import PLAN_PRICE_PER_TOWER
from app.modules.passes.models import (
    BlacklistEntry,
    EntryType,
    GateEvent,
    GateEventKind,
    GateResult,
    PassStatus,
    Purpose,
    Visit,
    VisitorPass,
)
from app.modules.passes.signing import sign_pass
from app.modules.property.models import Invite, ResidentRelation, Tower, Unit, UnitResident, UnitType, UserTower
from app.modules.tickets import domain
from app.modules.tickets.domain import Category, LocationType, Priority, Status
from app.modules.tickets.models import Ticket, TicketComment, TicketEvent, TicketFollower
from app.seed import data
from app.seed.data import OrgSpec, TowerSpec

log = get_logger(__name__)

SEED_LOCK_ID = 73_400_002
HISTORY_WEEKS = 112
RECENT_DAYS = 10
# Median hours to resolve, by priority (the SLA targets are 4h / 24h / 72h / 7d).
MEDIAN_RESOLUTION_HOURS = {Priority.EMERGENCY: 2.0, Priority.HIGH: 11.0, Priority.NORMAL: 30.0, Priority.LOW: 72.0}


async def seed_if_empty(services: Services) -> bool:
    """Seeds once. An advisory lock makes concurrent first starts safe."""
    async with services.db.system_session() as db:
        await db.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": SEED_LOCK_ID})
        if await db.scalar(select(func.count()).select_from(Organization)):
            return False
        started = utcnow()
        seeder = Seeder(services, db, now=started)
        await seeder.run()
        await db.commit()
    log.info("seed_complete", seconds=round((utcnow() - started).total_seconds(), 1), **seeder.counts)
    return True


@dataclass
class UnitRow:
    id: uuid.UUID
    org_id: uuid.UUID
    tower_key: str
    number: str
    floor: int
    residents: list[uuid.UUID] = field(default_factory=list)


@dataclass
class TowerRow:
    id: uuid.UUID
    org_id: uuid.UUID
    spec: TowerSpec
    units: list[UnitRow] = field(default_factory=list)

    @property
    def occupied(self) -> list[UnitRow]:
        return [unit for unit in self.units if unit.residents]


@dataclass
class StaffRow:
    id: uuid.UUID
    name: str
    role: Role
    towers: tuple[str, ...]
    skills: tuple[Category, ...]


@dataclass
class OrgRow:
    id: uuid.UUID
    spec: OrgSpec
    towers: dict[str, TowerRow] = field(default_factory=dict)
    staff: list[StaffRow] = field(default_factory=list)

    def technicians_for(self, tower_key: str, category: Category) -> list[StaffRow]:
        covering = [s for s in self.staff if s.role == Role.TECHNICIAN and tower_key in s.towers]
        skilled = [s for s in covering if category in s.skills]
        return skilled or covering

    def manager_for(self, tower_key: str) -> StaffRow:
        managers = [s for s in self.staff if s.role == Role.PROPERTY_MANAGER and tower_key in s.towers]
        return managers[0] if managers else next(s for s in self.staff if s.role == Role.ORG_ADMIN)


class Seeder:
    def __init__(self, services: Services, db: AsyncSession, *, now: datetime) -> None:
        self.services = services
        self.db = db
        self.now = now
        self.rng = random.Random(20261217)
        self.np_rng = np.random.default_rng(1217)
        self.password_hash = hash_password(data.DEMO_PASSWORD)
        self.orgs: dict[str, OrgRow] = {}
        self.users: list[dict[str, Any]] = []
        self.emails: set[str] = set()
        self.tickets: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.comments: list[dict[str, Any]] = []
        self.followers: list[dict[str, Any]] = []
        self.counts: dict[str, int] = {}
        self.demo_users: dict[str, uuid.UUID] = {}

    # -----------------------------------------------------------------------------------------
    async def run(self) -> None:
        await self._organizations_and_people()
        self._ticket_history()
        self._story_tickets()
        await self._write_tickets()
        await self._passes_and_gate()
        await self._notices()
        await self._invoices_and_invites()

    async def _bulk(self, model: Any, rows: Sequence[dict[str, Any]], chunk: int = 2000) -> None:
        for start in range(0, len(rows), chunk):
            await self.db.execute(insert(model), list(rows[start : start + chunk]))
        self.counts[model.__tablename__] = self.counts.get(model.__tablename__, 0) + len(rows)

    def _user(self, *, org_id: uuid.UUID | None, email: str, name: str, role: Role, **extra: Any) -> uuid.UUID:
        user_id = uuid.uuid4()
        self.emails.add(email)
        self.users.append(
            {
                "id": user_id,
                "org_id": org_id,
                "email": email,
                "password_hash": self.password_hash,
                "name": name,
                "role": role,
                "locale": extra.pop("locale", "en"),
                "phone": extra.pop("phone", None),
                "skills": [skill.value for skill in extra.pop("skills", ())],
                "created_at": extra.pop("created_at", self.now - timedelta(days=800)),
                **extra,
            }
        )
        return user_id

    # -----------------------------------------------------------------------------------------
    async def _organizations_and_people(self) -> None:
        org_rows: list[dict[str, Any]] = []
        tower_rows: list[dict[str, Any]] = []
        unit_rows: list[dict[str, Any]] = []
        links: list[dict[str, Any]] = []
        coverage: list[dict[str, Any]] = []
        for spec in data.ORGS:
            org = OrgRow(id=uuid.uuid4(), spec=spec)
            self.orgs[spec.key] = org
            org_rows.append(
                {
                    "id": org.id,
                    "name": spec.name,
                    "slug": spec.slug,
                    "plan": spec.plan,
                    "status": OrgStatus.ACTIVE,
                    "billing_email": spec.billing_email,
                    "created_at": self.now - timedelta(days=820),
                }
            )
            for tower_spec in spec.towers:
                tower = TowerRow(id=uuid.uuid4(), org_id=org.id, spec=tower_spec)
                org.towers[tower_spec.key] = tower
                tower_rows.append(
                    {
                        "id": tower.id,
                        "org_id": org.id,
                        "name": tower_spec.name,
                        "name_ar": tower_spec.name_ar,
                        "code": tower_spec.code,
                        "community": tower_spec.community,
                        "community_ar": tower_spec.community_ar,
                        "floors": tower_spec.floors,
                        "image_url": tower_spec.image,
                        "lat": tower_spec.lat,
                        "lng": tower_spec.lng,
                    }
                )
                for floor in range(1, tower_spec.floors + 1):
                    for index in range(1, tower_spec.units_per_floor + 1):
                        unit = UnitRow(uuid.uuid4(), org.id, tower_spec.key, f"{floor}{index:02d}", floor)
                        tower.units.append(unit)
                        unit_type = self._unit_type(floor, index, tower_spec)
                        unit_rows.append(
                            {
                                "id": unit.id,
                                "org_id": org.id,
                                "tower_id": tower.id,
                                "number": unit.number,
                                "floor": floor,
                                "unit_type": unit_type,
                                "size_sqft": self._unit_size(unit_type),
                            }
                        )
            for staff_spec in spec.staff:
                user_id = self._user(
                    org_id=org.id,
                    email=staff_spec.email,
                    name=staff_spec.name,
                    role=staff_spec.role,
                    phone=staff_spec.phone,
                    skills=staff_spec.skills,
                )
                org.staff.append(
                    StaffRow(user_id, staff_spec.name, staff_spec.role, staff_spec.towers, staff_spec.skills)
                )
                coverage.extend(
                    {"user_id": user_id, "tower_id": org.towers[key].id, "org_id": org.id} for key in staff_spec.towers
                )
                if staff_spec.email.endswith("@binaya.demo"):
                    self.demo_users[staff_spec.email] = user_id

        self._user(org_id=None, email=data.SUPER_ADMIN[0], name=data.SUPER_ADMIN[1], role=Role.SUPER_ADMIN)

        # Named demo residents first, then generated ones (~80% occupancy, some couples).
        reserved: set[tuple[str, str]] = set()
        for email, name, org_key, tower_key, number, relation in data.DEMO_RESIDENTS:
            org = self.orgs[org_key]
            unit = next(u for u in org.towers[tower_key].units if u.number == number)
            user_id = self._user(org_id=org.id, email=email, name=name, role=Role.RESIDENT, phone="+971 50 555 0142")
            unit.residents.append(user_id)
            links.append(self._link(unit, user_id, ResidentRelation(relation), primary=True))
            reserved.add((tower_key, number))
            self.demo_users[email] = user_id
        counter = 0
        for org in self.orgs.values():
            for tower in org.towers.values():
                for unit in tower.units:
                    if (tower.spec.key, unit.number) in reserved or self.rng.random() > 0.8:
                        continue
                    relation = ResidentRelation.OWNER if self.rng.random() < 0.35 else ResidentRelation.TENANT
                    people = 2 if self.rng.random() < 0.2 else 1
                    last = self.rng.choice(data.LAST_NAMES)
                    for person in range(people):
                        counter += 1
                        first = self.rng.choice(data.FIRST_NAMES)
                        email = f"{first}.{last}.{counter}@residents.binaya.demo".lower().replace(" ", "")
                        user_id = self._user(
                            org_id=org.id,
                            email=email,
                            name=f"{first} {last}",
                            role=Role.RESIDENT,
                            phone=self._phone(),
                            created_at=self.now - timedelta(days=self.rng.randint(30, 800)),
                        )
                        unit.residents.append(user_id)
                        links.append(self._link(unit, user_id, relation, primary=person == 0))

        await self._bulk(Organization, org_rows)
        await self._bulk(Tower, tower_rows)
        await self._bulk(Unit, unit_rows)
        await self._bulk(User, self.users)
        await self._bulk(UnitResident, links)
        await self._bulk(UserTower, coverage)

    def _phone(self) -> str:
        return f"+971 5{self.rng.randint(0, 8)} {self.rng.randint(100, 999)} {self.rng.randint(1000, 9999)}"

    def _link(self, unit: UnitRow, user_id: uuid.UUID, relation: ResidentRelation, *, primary: bool) -> dict[str, Any]:
        return {
            "id": uuid.uuid4(),
            "org_id": unit.org_id,
            "unit_id": unit.id,
            "user_id": user_id,
            "relation": relation,
            "is_primary": primary,
        }

    def _unit_type(self, floor: int, index: int, spec: TowerSpec) -> UnitType:
        if floor == spec.floors:
            return UnitType.PENTHOUSE
        if floor == 1 and index == 1 and spec.key in {"bb", "jvc"}:
            return UnitType.RETAIL
        return (UnitType.STUDIO, UnitType.ONE_BED, UnitType.TWO_BED, UnitType.THREE_BED)[(index + floor) % 4]

    def _unit_size(self, unit_type: UnitType) -> int:
        base = {
            UnitType.STUDIO: 450,
            UnitType.ONE_BED: 780,
            UnitType.TWO_BED: 1250,
            UnitType.THREE_BED: 1750,
            UnitType.PENTHOUSE: 3600,
            UnitType.RETAIL: 1400,
        }[unit_type]
        return base + self.rng.randint(-60, 120)

    # -----------------------------------------------------------------------------------------
    # Tickets
    # -----------------------------------------------------------------------------------------

    def _ticket_history(self) -> None:
        # Weeks start at Dubai midnight; times of day follow when residents actually report things.
        start = (
            (self.now - timedelta(weeks=HISTORY_WEEKS))
            .astimezone(DUBAI)
            .replace(hour=0, minute=0, second=0, microsecond=0)
        )
        for org in self.orgs.values():
            for tower in org.towers.values():
                scale = len(tower.occupied) / 100
                for week in range(HISTORY_WEEKS + 1):
                    week_start = start + timedelta(weeks=week)
                    progress = week / HISTORY_WEEKS
                    month = (week_start + timedelta(days=3)).astimezone(DUBAI).month
                    for category, (base, seasonal) in data.CATEGORY_RATES.items():
                        rate = base * seasonal[month - 1] * scale * (0.85 + 0.3 * progress)
                        for _ in range(int(self.np_rng.poisson(rate))):
                            created = week_start + timedelta(
                                days=self.rng.randint(0, 6),
                                hours=self.rng.choice((7, 8, 9, 10, 11, 13, 15, 17, 18, 19, 20, 21, 22)),
                                minutes=self.rng.randint(0, 59),
                            )
                            if created >= self.now - timedelta(minutes=30):
                                continue
                            self._generated_ticket(org, tower, category, created, progress)

    def _resolution_hours(self, priority: Priority, progress: float) -> float:
        median = MEDIAN_RESOLUTION_HOURS[priority] * (1.25 - 0.3 * progress)
        return median * math.exp(self.rng.gauss(0, 0.45))

    def _generated_ticket(
        self, org: OrgRow, tower: TowerRow, category: Category, created: datetime, progress: float
    ) -> None:
        unit, location_type, area = self._location(tower, category)
        reporter = (
            self.rng.choice(unit.residents) if unit else self.rng.choice(self.rng.choice(tower.occupied).residents)
        )
        description = self.rng.choice(data.DESCRIPTIONS[category])
        ticket = self._new_ticket(org, tower, unit, location_type, area, category, description, reporter, created)
        resolution = timedelta(hours=self._resolution_hours(ticket["priority"], progress))
        technician = self.rng.choice(org.technicians_for(tower.spec.key, category))
        assigned_at = created + min(resolution * 0.15, timedelta(minutes=self.rng.randint(5, 120)))
        started_at = assigned_at + min(resolution * 0.2, timedelta(minutes=self.rng.randint(10, 240)))
        resolved_at = created + resolution
        hold = self.rng.random() < 0.05 and resolution > timedelta(hours=6)
        paused = timedelta(hours=self.rng.uniform(2, 20)) if hold else timedelta()
        resolved_at += paused

        if self.rng.random() < 0.025:  # cancelled as a duplicate / invalid
            self._event(
                ticket, None, "status_changed", {"from": "open", "to": "closed", "action": "cancel"}, assigned_at
            )
            ticket.update(status=Status.CLOSED, closed_at=assigned_at, updated_at=assigned_at)
            return

        if assigned_at > self.now:
            return
        self._assign(ticket, technician, assigned_at)
        if started_at > self.now:
            self._mark_breach(ticket, self.now)
            return
        self._transition(ticket, technician.id, "start", Status.ASSIGNED, Status.IN_PROGRESS, started_at)
        if hold:
            hold_at = started_at + (resolved_at - paused - started_at) * 0.4
            if hold_at > self.now:
                self._mark_breach(ticket, self.now)
                return
            self._transition(
                ticket,
                technician.id,
                "hold",
                Status.IN_PROGRESS,
                Status.ON_HOLD,
                hold_at,
                note=self.rng.choice(("Waiting for a spare part from the supplier", "Resident not home, rescheduled")),
            )
            ticket["on_hold_since"] = hold_at
            if hold_at + paused > self.now:
                return
            self._transition(ticket, technician.id, "resume", Status.ON_HOLD, Status.IN_PROGRESS, hold_at + paused)
            ticket["on_hold_since"] = None
            ticket["sla_paused_seconds"] = int(paused.total_seconds())
        if resolved_at > self.now:
            self._mark_breach(ticket, self.now)
            return
        note = self.rng.choice(data.RESOLUTION_NOTES[category])
        self._transition(ticket, technician.id, "resolve", Status.IN_PROGRESS, Status.RESOLVED, resolved_at, note=note)
        ticket["resolved_at"] = resolved_at
        self._mark_breach(ticket, resolved_at)

        confirm = self.rng.random() < 0.82
        closed_at = resolved_at + (timedelta(hours=self.rng.uniform(0.5, 40)) if confirm else timedelta(hours=72))
        if closed_at > self.now:
            return
        rating = self.rng.choices((5, 4, 3, 2, 1), weights=(56, 29, 9, 4, 2))[0] if confirm else None
        if rating is not None and ticket["sla_breached"] and self.rng.random() < 0.5:
            rating = max(1, rating - 2)
        payload: dict[str, Any] = {"from": "resolved", "to": "closed", "action": "close" if confirm else "auto_close"}
        if rating is not None:
            payload["rating"] = rating
            ticket["rating"] = rating
        self._event(ticket, reporter if confirm else None, "status_changed", payload, closed_at)
        ticket.update(status=Status.CLOSED, closed_at=closed_at, updated_at=closed_at)

    def _location(self, tower: TowerRow, category: Category) -> tuple[UnitRow | None, LocationType, str | None]:
        probability, areas = data.COMMON_AREAS[category]
        if self.rng.random() < probability:
            area = self.rng.choice(areas)
            if area == "Corridor lights":
                area = f"Corridor, floor {self.rng.randint(2, tower.spec.floors)}"
            return None, LocationType.COMMON_AREA, area
        return self.rng.choice(tower.occupied), LocationType.UNIT, None

    def _new_ticket(
        self,
        org: OrgRow,
        tower: TowerRow,
        unit: UnitRow | None,
        location_type: LocationType,
        area: str | None,
        category: Category,
        description: str,
        reporter: uuid.UUID,
        created: datetime,
        *,
        priority: Priority | None = None,
    ) -> dict[str, Any]:
        label_en = f"Unit {unit.number}, {tower.spec.name}" if unit else f"{area}, {tower.spec.name}"
        label_ar = f"الوحدة {unit.number}، {tower.spec.name_ar}" if unit else f"{area}، {tower.spec.name_ar}"
        verdict = rules_triage(
            description,
            location_en=label_en,
            location_ar=label_ar,
            month=created.astimezone(DUBAI).month,
            hint=category,
        )
        chosen = priority or verdict.priority
        ticket: dict[str, Any] = {
            "id": uuid.uuid4(),
            "org_id": org.id,
            "tower_id": tower.id,
            "unit_id": unit.id if unit else None,
            "title": verdict.summary_en[:160],
            "description": description,
            "category": category,
            "priority": chosen,
            "status": Status.OPEN,
            "location_type": location_type,
            "area_label": area,
            "created_by": reporter,
            "assigned_to": None,
            "created_at": created,
            "updated_at": created,
            "first_response_at": None,
            "resolved_at": None,
            "closed_at": None,
            "sla_due_at": domain.sla_due_at(created, chosen),
            "sla_paused_seconds": 0,
            "on_hold_since": None,
            "sla_breached": False,
            "sla_breached_at": None,
            "escalation_level": 0,
            "triage_source": "rules",
            "ai_category": verdict.category,
            "ai_priority": verdict.priority,
            "ai_confidence": verdict.confidence,
            "summary_en": verdict.summary_en,
            "summary_ar": verdict.summary_ar,
            "triage_overridden": chosen != verdict.priority,
            "rating": None,
            "recurring_flag": False,
            "reopen_count": 0,
        }
        self.tickets.append(ticket)
        self._event(ticket, reporter, "created", {"location": label_en, "category": category.value}, created)
        self._event(
            ticket,
            None,
            "triaged",
            {
                "source": "rules",
                "category": verdict.category.value,
                "priority": verdict.priority.value,
                "confidence": verdict.confidence,
                "slaHours": int(domain.SLA_TARGETS[verdict.priority].total_seconds() // 3600),
            },
            created + timedelta(seconds=1),
        )
        return ticket

    def _event(
        self, ticket: dict[str, Any], actor: uuid.UUID | None, type_: str, payload: dict[str, Any], at: datetime
    ) -> None:
        self.events.append(
            {
                "id": uuid.uuid4(),
                "org_id": ticket["org_id"],
                "ticket_id": ticket["id"],
                "actor_id": actor,
                "type": type_,
                "data": payload,
                "created_at": at,
            }
        )
        ticket["updated_at"] = max(ticket["updated_at"], at)

    def _assign(self, ticket: dict[str, Any], technician: StaffRow, at: datetime, *, auto: bool = True) -> None:
        self._event(
            ticket,
            None,
            "status_changed",
            {
                "from": ticket["status"].value,
                "to": "assigned",
                "action": "assign",
                "auto": auto,
                "technician": {"id": str(technician.id), "name": technician.name},
            },
            at,
        )
        ticket.update(status=Status.ASSIGNED, assigned_to=technician.id, first_response_at=at)

    def _transition(
        self,
        ticket: dict[str, Any],
        actor: uuid.UUID | None,
        action: str,
        source: Status,
        target: Status,
        at: datetime,
        *,
        note: str | None = None,
    ) -> None:
        payload: dict[str, Any] = {"from": source.value, "to": target.value, "action": action}
        if note:
            payload["note"] = note
        self._event(ticket, actor, "status_changed", payload, at)
        ticket["status"] = target

    def _mark_breach(self, ticket: dict[str, Any], at: datetime) -> None:
        due = ticket["sla_due_at"] + timedelta(seconds=ticket["sla_paused_seconds"])
        if at <= due:
            return
        target = domain.SLA_TARGETS[ticket["priority"]]
        ticket["sla_breached"] = True
        ticket["sla_breached_at"] = due
        ticket["escalation_level"] = 2 if at > due + target else 1
        self._event(
            ticket, None, "sla_breached", {"priority": ticket["priority"].value, "escalatedTo": "property_manager"}, due
        )

    # Hand-written tickets that make the demo tell a story ----------------------------------

    def _story_tickets(self) -> None:
        sea = self.orgs["seabright"]
        marina, jlt = sea.towers["marina"], sea.towers["jlt"]
        sara = self.demo_users["resident@binaya.demo"]
        arjun = next(s for s in sea.staff if s.name == "Arjun Menon")
        joseph = next(s for s in sea.staff if s.name == "Joseph Mathew")
        bilal = next(s for s in sea.staff if s.name == "Bilal Khan")
        manager = self.demo_users["manager@binaya.demo"]
        sara_unit = next(u for u in marina.units if u.number == "1204")

        def hours(n: float) -> datetime:
            return self.now - timedelta(hours=n)

        # 1. Lift B: third fault in 60 days (recurring), reported 20 minutes ago, two neighbours joined.
        for days_ago in (41, 17):
            old = self._new_ticket(
                sea,
                marina,
                None,
                LocationType.COMMON_AREA,
                "Lift B",
                Category.LIFT,
                "Lift B doors are not closing properly.",
                self.rng.choice(marina.occupied).residents[0],
                self.now - timedelta(days=days_ago),
            )
            self._close_quickly(old, joseph, hours_to_fix=5, note="Lift contractor adjusted the door sensors.")
        lift = self._new_ticket(
            sea,
            marina,
            None,
            LocationType.COMMON_AREA,
            "Lift B",
            Category.LIFT,
            "Lift B stopped between the 11th and 12th floor and the alarm is ringing. Nobody inside.",
            self.rng.choice(marina.occupied).residents[0],
            self.now - timedelta(minutes=20),
        )
        lift["recurring_flag"] = True
        self._event(
            lift, None, "recurring_fault", {"count": 3, "windowDays": 60}, lift["created_at"] + timedelta(seconds=2)
        )
        for neighbour in self.rng.sample(marina.occupied, 2):
            user = neighbour.residents[0]
            self.followers.append(
                {"ticket_id": lift["id"], "user_id": user, "org_id": sea.id, "created_at": hours(0.2)}
            )
            self._event(lift, user, "joined", {"name": "A neighbour"}, hours(0.2))

        # 2. Sara's AC: third AC ticket for unit 1204 in 60 days, in progress with Arjun.
        for days_ago in (52, 26):
            old = self._new_ticket(
                sea,
                marina,
                sara_unit,
                LocationType.UNIT,
                None,
                Category.AC_HVAC,
                "AC in the master bedroom is not cooling properly.",
                sara,
                self.now - timedelta(days=days_ago),
            )
            self._close_quickly(
                old, arjun, hours_to_fix=9, note="Cleaned the filters and topped up refrigerant.", rating=4
            )
        ac = self._new_ticket(
            sea,
            marina,
            sara_unit,
            LocationType.UNIT,
            None,
            Category.AC_HVAC,
            "AC in the master bedroom is blowing warm air again, third time in two months.",
            sara,
            hours(26),
        )
        ac["recurring_flag"] = True
        self._event(
            ac, None, "recurring_fault", {"count": 3, "windowDays": 60}, ac["created_at"] + timedelta(seconds=2)
        )
        self._assign(ac, arjun, hours(25.5))
        self._transition(ac, arjun.id, "start", Status.ASSIGNED, Status.IN_PROGRESS, hours(3))
        self.comments.append(
            self._comment(ac, arjun.id, "Compressor capacitor looks weak. Checking the outdoor unit now.", hours(2.5))
        )
        self.comments.append(
            self._comment(
                ac,
                manager,
                "Recurring fault: please check whether the unit needs replacing, not another top-up.",
                hours(2),
                internal=True,
            )
        )

        # 3. Sara's sink: fixed this morning, waiting for her confirmation and rating.
        sink = self._new_ticket(
            sea,
            marina,
            sara_unit,
            LocationType.UNIT,
            None,
            Category.PLUMBING,
            "Kitchen sink is blocked and draining very slowly.",
            sara,
            hours(30),
        )
        self._assign(sink, bilal, hours(29))
        self._transition(sink, bilal.id, "start", Status.ASSIGNED, Status.IN_PROGRESS, hours(8))
        self._transition(
            sink,
            bilal.id,
            "resolve",
            Status.IN_PROGRESS,
            Status.RESOLVED,
            hours(5),
            note="Cleared the blockage in the trap and tested the drain.",
        )
        sink["resolved_at"] = hours(5)

        # 4. Arjun's queue: a breached job, an at-risk emergency, one on hold, one fresh.
        lights = self._new_ticket(
            sea,
            marina,
            None,
            LocationType.COMMON_AREA,
            "Corridor, floor 18",
            Category.ELECTRICAL,
            "Corridor lights on floor 18 are off since last night.",
            self.rng.choice(marina.occupied).residents[0],
            hours(80),
        )
        self._assign(lights, arjun, hours(79))
        self._mark_breach(lights, self.now)
        socket = self._new_ticket(
            sea,
            jlt,
            jlt.occupied[20],
            LocationType.UNIT,
            None,
            Category.ELECTRICAL,
            "Power socket in the kitchen is sparking when the kettle is plugged in.",
            jlt.occupied[20].residents[0],
            hours(3.2),
        )
        self._assign(socket, arjun, hours(3))
        self._transition(socket, arjun.id, "start", Status.ASSIGNED, Status.IN_PROGRESS, hours(1))
        thermostat = self._new_ticket(
            sea,
            marina,
            marina.occupied[70],
            LocationType.UNIT,
            None,
            Category.AC_HVAC,
            "Thermostat is not responding and the AC is stuck on high.",
            marina.occupied[70].residents[0],
            hours(40),
        )
        self._assign(thermostat, arjun, hours(39))
        self._transition(thermostat, arjun.id, "start", Status.ASSIGNED, Status.IN_PROGRESS, hours(30))
        self._transition(
            thermostat,
            arjun.id,
            "hold",
            Status.IN_PROGRESS,
            Status.ON_HOLD,
            hours(28),
            note="Waiting for a replacement thermostat from the supplier",
        )
        thermostat["on_hold_since"] = hours(28)
        leak = self._new_ticket(
            sea,
            jlt,
            jlt.occupied[45],
            LocationType.UNIT,
            None,
            Category.AC_HVAC,
            "Water dripping from the AC duct in the hallway.",
            jlt.occupied[45].residents[0],
            hours(1.5),
        )
        self._assign(leak, arjun, hours(1.4))

        # 5. A reopened repair, and a few fresh tickets waiting for assignment.
        door = self._new_ticket(
            sea,
            jlt,
            jlt.occupied[33],
            LocationType.UNIT,
            None,
            Category.CIVIL,
            "Balcony door is jammed and won't slide.",
            jlt.occupied[33].residents[0],
            hours(70),
        )
        self._assign(door, bilal, hours(69))
        self._transition(door, bilal.id, "start", Status.ASSIGNED, Status.IN_PROGRESS, hours(50))
        self._transition(
            door, bilal.id, "resolve", Status.IN_PROGRESS, Status.RESOLVED, hours(48), note="Re-aligned the door track."
        )
        self._transition(
            door,
            jlt.occupied[33].residents[0],
            "reopen",
            Status.RESOLVED,
            Status.REOPENED,
            hours(20),
            note="Jammed again after one day.",
        )
        door.update(reopen_count=1, sla_due_at=domain.sla_due_at(hours(20), door["priority"]), resolved_at=None)
        for unit_index, category, description, age in (
            (90, Category.PEST_CONTROL, "Cockroaches in the kitchen cabinets.", 0.7),
            (110, Category.PLUMBING, "Water leaking under the bathroom sink.", 1.1),
            (15, Category.OTHER, "Intercom is not working, visitors cannot call the apartment.", 4.0),
        ):
            unit = marina.occupied[unit_index]
            self._new_ticket(
                sea, marina, unit, LocationType.UNIT, None, category, description, unit.residents[0], hours(age)
            )

        # 6. The second company: Mariam's open ticket and a closed one with a rating.
        oasis = self.orgs["oasis"]
        downtown = oasis.towers["downtown"]
        mariam = self.demo_users["resident2@binaya.demo"]
        mariam_unit = next(u for u in downtown.units if u.number == "2304")
        tech = next(s for s in oasis.staff if s.name == "Mark Dela Cruz")
        old = self._new_ticket(
            oasis,
            downtown,
            mariam_unit,
            LocationType.UNIT,
            None,
            Category.PLUMBING,
            "Low water pressure in the shower.",
            mariam,
            self.now - timedelta(days=12),
        )
        self._close_quickly(old, tech, hours_to_fix=20, note="Cleaned the shower mixer cartridge.", rating=5)
        self._new_ticket(
            oasis,
            downtown,
            mariam_unit,
            LocationType.UNIT,
            None,
            Category.PLUMBING,
            "No hot water since this morning.",
            mariam,
            hours(2),
        )

    def _close_quickly(
        self, ticket: dict[str, Any], technician: StaffRow, *, hours_to_fix: float, note: str, rating: int | None = 5
    ) -> None:
        created = ticket["created_at"]
        self._assign(ticket, technician, created + timedelta(minutes=12))
        self._transition(
            ticket, technician.id, "start", Status.ASSIGNED, Status.IN_PROGRESS, created + timedelta(hours=1)
        )
        resolved = created + timedelta(hours=hours_to_fix)
        self._transition(ticket, technician.id, "resolve", Status.IN_PROGRESS, Status.RESOLVED, resolved, note=note)
        ticket["resolved_at"] = resolved
        self._mark_breach(ticket, resolved)
        closed = resolved + timedelta(hours=3)
        payload: dict[str, Any] = {"from": "resolved", "to": "closed", "action": "close"}
        if rating:
            payload["rating"] = rating
            ticket["rating"] = rating
        self._event(ticket, ticket["created_by"], "status_changed", payload, closed)
        ticket.update(status=Status.CLOSED, closed_at=closed)

    def _comment(
        self, ticket: dict[str, Any], author: uuid.UUID, body: str, at: datetime, *, internal: bool = False
    ) -> dict[str, Any]:
        comment_id = uuid.uuid4()
        self._event(ticket, author, "comment", {"commentId": str(comment_id), "internal": internal}, at)
        return {
            "id": comment_id,
            "org_id": ticket["org_id"],
            "ticket_id": ticket["id"],
            "author_id": author,
            "body": body,
            "internal": internal,
            "created_at": at,
        }

    async def _write_tickets(self) -> None:
        # Numbers come from the sequence in insertion order, so insert chronologically.
        self.tickets.sort(key=lambda ticket: ticket["created_at"])
        await self._bulk(Ticket, self.tickets, chunk=1000)
        await self._bulk(TicketEvent, self.events, chunk=3000)
        await self._bulk(TicketComment, self.comments)
        await self._bulk(TicketFollower, self.followers)

    # -----------------------------------------------------------------------------------------
    # Visitor passes, visits and the gate log
    # -----------------------------------------------------------------------------------------

    async def _passes_and_gate(self) -> None:
        passes: list[dict[str, Any]] = []
        visits: list[dict[str, Any]] = []
        gate: list[dict[str, Any]] = []
        key = self.services.signing_key
        today = self.now.astimezone(DUBAI).replace(hour=0, minute=0, second=0, microsecond=0)

        def make_pass(
            org: OrgRow,
            tower: TowerRow,
            unit: UnitRow,
            host: uuid.UUID,
            visitor: str,
            purpose: Purpose,
            valid_from: datetime,
            hours_valid: float,
            entry_type: EntryType = EntryType.SINGLE,
            plate: str | None = None,
        ) -> dict[str, Any]:
            pass_id = uuid.uuid4()
            valid_until = valid_from + timedelta(hours=hours_valid)
            row = {
                "id": pass_id,
                "org_id": org.id,
                "tower_id": tower.id,
                "unit_id": unit.id,
                "host_id": host,
                "visitor_name": visitor,
                "visitor_phone": self._phone(),
                "purpose": purpose,
                "plate": plate,
                "valid_from": valid_from,
                "valid_until": valid_until,
                "entry_type": entry_type,
                "status": PassStatus.ACTIVE if valid_until > self.now else PassStatus.EXPIRED,
                "code": human_code(),
                "share_slug": new_opaque_token(12),
                "token": sign_pass(
                    key,
                    pass_id=str(pass_id),
                    tower_id=str(tower.id),
                    valid_from=valid_from,
                    valid_until=valid_until,
                    entry_type=entry_type.value,
                    visitor=visitor,
                ),
                "key_id": key.kid,
                "used_count": 0,
                "first_entry_at": None,
                "last_entry_at": None,
                "created_at": valid_from - timedelta(hours=self.rng.uniform(2, 30)),
            }
            passes.append(row)
            return row

        def admit(
            row: dict[str, Any],
            guard: uuid.UUID,
            at: datetime,
            *,
            exited: datetime | None = None,
            offline: bool = False,
        ) -> None:
            row["used_count"] += 1
            row["first_entry_at"] = row["first_entry_at"] or at
            row["last_entry_at"] = at
            if row["entry_type"] == EntryType.SINGLE:
                row["status"] = PassStatus.USED
            visits.append(
                {
                    "id": uuid.uuid4(),
                    "org_id": row["org_id"],
                    "tower_id": row["tower_id"],
                    "unit_id": row["unit_id"],
                    "pass_id": row["id"],
                    "visitor_name": row["visitor_name"],
                    "purpose": row["purpose"],
                    "entered_at": at,
                    "exited_at": exited,
                    "offline": offline,
                }
            )
            gate.append(self._gate_event(row, guard, GateResult.ACCEPTED, at, offline=offline))
            if exited:
                gate.append(self._gate_event(row, guard, GateResult.ACCEPTED, exited, kind=GateEventKind.CHECK_OUT))

        for org in self.orgs.values():
            for tower in org.towers.values():
                guards = [s.id for s in org.staff if s.role == Role.SECURITY_GUARD and tower.spec.key in s.towers]
                guard = guards[0]
                # Recent history: about a week of visitors.
                for day in range(7, 0, -1):
                    for _ in range(self.rng.randint(4, 9)):
                        unit = self.rng.choice(tower.occupied)
                        start = today - timedelta(days=day) + timedelta(hours=self.rng.randint(9, 20))
                        row = make_pass(
                            org,
                            tower,
                            unit,
                            unit.residents[0],
                            self.rng.choice(data.VISITOR_NAMES),
                            self.rng.choice(list(Purpose)),
                            start,
                            self.rng.choice((3, 4, 6)),
                        )
                        if self.rng.random() < 0.85:
                            entered = start + timedelta(minutes=self.rng.randint(5, 90))
                            admit(row, guard, entered, exited=entered + timedelta(minutes=self.rng.randint(20, 180)))
                # Today: some visitors already inside, some expected later.
                for _ in range(self.rng.randint(5, 8)):
                    unit = self.rng.choice(tower.occupied)
                    start = today + timedelta(hours=self.rng.randint(8, 21))
                    row = make_pass(
                        org,
                        tower,
                        unit,
                        unit.residents[0],
                        self.rng.choice(data.VISITOR_NAMES),
                        self.rng.choice((Purpose.GUEST, Purpose.DELIVERY, Purpose.FAMILY, Purpose.CONTRACTOR)),
                        start,
                        4,
                    )
                    if start < self.now - timedelta(minutes=30) and self.rng.random() < 0.8:
                        entered = start + timedelta(minutes=self.rng.randint(1, 25))
                        if entered < self.now:
                            inside = self.rng.random() < 0.5
                            exited = (
                                None if inside else min(entered + timedelta(minutes=self.rng.randint(15, 90)), self.now)
                            )
                            admit(row, guard, entered, exited=exited)
                # A few rejected scans for the audit log.
                expired = [p for p in passes if p["tower_id"] == tower.id and p["status"] == PassStatus.EXPIRED]
                if expired:
                    stale = self.rng.choice(expired)
                    gate.append(
                        self._gate_event(stale, guard, GateResult.EXPIRED, today + timedelta(hours=9, minutes=12))
                    )
                gate.append(
                    self._gate_event(
                        None,
                        guard,
                        GateResult.INVALID_SIGNATURE,
                        today + timedelta(hours=8, minutes=3),
                        org_id=org.id,
                        tower_id=tower.id,
                    )
                )

        # Sara (Marina Pearl 1204): a dinner guest tonight, a delivery window and a weekly cleaner.
        sea = self.orgs["seabright"]
        marina = sea.towers["marina"]
        sara = self.demo_users["resident@binaya.demo"]
        unit = next(u for u in marina.units if u.number == "1204")
        guard = self.demo_users["guard@binaya.demo"]
        evening = today + timedelta(hours=19)
        make_pass(sea, marina, unit, sara, "Hannah Lee", Purpose.GUEST, evening, 5, plate="Dubai K 48211")
        make_pass(
            sea,
            marina,
            unit,
            sara,
            "Fresh Basket delivery",
            Purpose.DELIVERY,
            max(self.now, today + timedelta(hours=10)),
            3,
        )
        cleaner = make_pass(
            sea,
            marina,
            unit,
            sara,
            "Joy Santos",
            Purpose.CONTRACTOR,
            today - timedelta(days=1, hours=-8),
            24 * 6,
            entry_type=EntryType.MULTI,
        )
        admit(cleaner, guard, today - timedelta(days=1, hours=-9), exited=today - timedelta(days=1, hours=-12))
        yesterday = make_pass(
            sea, marina, unit, sara, "Rahul Verma", Purpose.GUEST, today - timedelta(days=1, hours=-18), 4
        )
        admit(
            yesterday,
            guard,
            today - timedelta(days=1, hours=-18, minutes=-20),
            exited=today - timedelta(days=1, hours=-21),
        )
        # The offline story: the gate admitted this single-entry pass twice while the network was down;
        # the second scan was flagged when the gate synced.
        twice = make_pass(
            sea,
            marina,
            self.rng.choice(marina.occupied),
            marina.occupied[5].residents[0],
            "Tom Becker",
            Purpose.GUEST,
            today - timedelta(days=2, hours=-17),
            4,
        )
        first = today - timedelta(days=2, hours=-17, minutes=-10)
        admit(twice, guard, first, exited=first + timedelta(hours=1), offline=True)
        flagged = self._gate_event(twice, guard, GateResult.DUPLICATE, first + timedelta(minutes=40), offline=True)
        flagged.update(
            flagged=True,
            note=(
                f"Admitted offline at {first + timedelta(minutes=40):%H:%M} UTC, but the single-entry pass had"
                f" already been used (first entry {first:%H:%M} UTC)"
            ),
            received_at=first + timedelta(hours=2),
        )
        gate.append(flagged)

        await self._bulk(VisitorPass, passes)
        await self._bulk(Visit, visits)
        await self._bulk(GateEvent, gate)
        await self._bulk(
            BlacklistEntry,
            [
                {
                    "id": uuid.uuid4(),
                    "org_id": sea.id,
                    "tower_id": marina.id,
                    "name": "Flyer distribution",
                    "phone": None,
                    "plate": "DUBAIP73190",
                    "reason": "Repeatedly distributing flyers door to door after being asked to stop.",
                    "created_by": self.demo_users["manager@binaya.demo"],
                },
                {
                    "id": uuid.uuid4(),
                    "org_id": sea.id,
                    "tower_id": None,
                    "name": "Karl Jensen",
                    "phone": "+971 55 000 1234",
                    "plate": None,
                    "reason": "Former contractor; access revoked across all towers.",
                    "created_by": self.demo_users["admin@binaya.demo"],
                },
            ],
        )

    def _gate_event(
        self,
        row: dict[str, Any] | None,
        guard: uuid.UUID,
        result: GateResult,
        at: datetime,
        *,
        kind: GateEventKind = GateEventKind.CHECK_IN,
        offline: bool = False,
        org_id: uuid.UUID | None = None,
        tower_id: uuid.UUID | None = None,
    ) -> dict[str, Any]:
        return {
            "id": uuid.uuid4(),
            "org_id": row["org_id"] if row else org_id,
            "tower_id": row["tower_id"] if row else tower_id,
            "pass_id": row["id"] if row else None,
            "guard_id": guard,
            "kind": kind,
            "result": result,
            "visitor_name": row["visitor_name"] if row else None,
            "offline": offline,
            "flagged": False,
            "client_event_id": uuid.uuid4() if offline else None,
            "scanned_at": at,
            "received_at": at + timedelta(seconds=1),
            "note": None,
        }

    # -----------------------------------------------------------------------------------------
    async def _notices(self) -> None:
        notices, reads = [], []
        for org_key, items in data.NOTICES.items():
            org = self.orgs[org_key]
            author = next(s.id for s in org.staff if s.role == Role.ORG_ADMIN)
            for item in items:
                tower_key = item["tower"]
                tower = org.towers[str(tower_key)] if tower_key else None
                notice_id = uuid.uuid4()
                published = self.now - timedelta(days=int(str(item["days_ago"])), hours=self.rng.randint(1, 8))
                notices.append(
                    {
                        "id": notice_id,
                        "org_id": org.id,
                        "tower_id": tower.id if tower else None,
                        "title_en": item["title_en"],
                        "title_ar": item["title_ar"],
                        "body_en": item["body_en"],
                        "body_ar": item["body_ar"],
                        "category": NoticeCategory(str(item["category"])),
                        "pinned": bool(item["pinned"]),
                        "created_by": author,
                        "published_at": published,
                    }
                )
                towers = [tower] if tower else list(org.towers.values())
                audience = [user for t in towers for unit in t.units for user in unit.residents]
                share = self.rng.uniform(0.35, 0.75)
                demo = set(self.demo_users.values())
                for user in audience:
                    if user in demo:
                        continue  # demo residents start with unread notices
                    if self.rng.random() < share:
                        reads.append(
                            {
                                "notice_id": notice_id,
                                "user_id": user,
                                "org_id": org.id,
                                "read_at": published + timedelta(hours=self.rng.uniform(0.2, 30)),
                            }
                        )
        await self._bulk(Notice, notices)
        await self._bulk(NoticeRead, reads)

    async def _invoices_and_invites(self) -> None:
        invoices, invites = [], []
        today = self.now.astimezone(DUBAI).date()
        sequence = 0
        for org in self.orgs.values():
            price = PLAN_PRICE_PER_TOWER[org.spec.plan] * len(org.towers)
            for months_ago in range(org.spec.invoice_months - 1, -1, -1):
                year, month = today.year, today.month - months_ago
                while month <= 0:
                    year, month = year - 1, month + 12
                sequence += 1
                period = date(year, month, 1)
                if months_ago == 0:
                    status, paid = InvoiceStatus.DUE, None
                elif months_ago == 1 and org.spec.key == "oasis":
                    status, paid = InvoiceStatus.OVERDUE, None
                else:
                    status = InvoiceStatus.PAID
                    paid = datetime(year, month, 6, 9, 30, tzinfo=DUBAI)
                invoices.append(
                    {
                        "id": uuid.uuid4(),
                        "org_id": org.id,
                        "number": f"BNY-{period:%Y%m}-{sequence:04d}",
                        "period_start": period,
                        "plan": org.spec.plan,
                        "amount_aed": price,
                        "status": status,
                        "paid_at": paid,
                    }
                )
        sea = self.orgs["seabright"]
        vacant = [unit for unit in sea.towers["marina"].units if not unit.residents]
        for unit, (name, email) in zip(
            vacant[:2],
            (("Ravi Iyer", "ravi.iyer@example.com"), ("Elena Novak", "elena.novak@example.com")),
            strict=False,
        ):
            invites.append(
                {
                    "id": uuid.uuid4(),
                    "org_id": sea.id,
                    "unit_id": unit.id,
                    "email": email,
                    "name": name,
                    "relation": ResidentRelation.TENANT,
                    "token_hash": sha256_hex(new_opaque_token(24)),
                    "expires_at": self.now + timedelta(days=5),
                    "created_by": self.demo_users["manager@binaya.demo"],
                }
            )
        await self._bulk(Invoice, invoices)
        await self._bulk(Invite, invites)
