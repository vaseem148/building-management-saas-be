"""Imports every model module so `Base.metadata` is complete (Alembic, tests, seeding)."""

from app.core.jobs import Job
from app.modules.auth.models import RefreshToken, User, WsTicket
from app.modules.notices.models import Notice, NoticeRead
from app.modules.orgs.models import Invoice, Organization
from app.modules.passes.models import BlacklistEntry, GateEvent, Visit, VisitorPass, WalkInRequest
from app.modules.property.models import Invite, Tower, Unit, UnitResident, UserTower
from app.modules.tickets.models import Attachment, Ticket, TicketComment, TicketEvent, TicketFollower

__all__ = [
    "Attachment",
    "BlacklistEntry",
    "GateEvent",
    "Invite",
    "Invoice",
    "Job",
    "Notice",
    "NoticeRead",
    "Organization",
    "RefreshToken",
    "Ticket",
    "TicketComment",
    "TicketEvent",
    "TicketFollower",
    "Tower",
    "Unit",
    "UnitResident",
    "User",
    "UserTower",
    "Visit",
    "VisitorPass",
    "WalkInRequest",
    "WsTicket",
]
