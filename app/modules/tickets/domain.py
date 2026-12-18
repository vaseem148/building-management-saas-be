"""Pure ticket rules: categories, priorities, the SLA clock and the workflow state machine.

No I/O here, so the rules are cheap to test exhaustively (see tests/test_ticket_properties.py,
which uses Hypothesis to throw random timelines and action sequences at them).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from app.core.tenancy import MANAGER_ROLES, Role


class Category(StrEnum):
    AC_HVAC = "ac_hvac"
    PLUMBING = "plumbing"
    ELECTRICAL = "electrical"
    LIFT = "lift"
    PEST_CONTROL = "pest_control"
    CLEANING = "cleaning"
    CIVIL = "civil"
    OTHER = "other"


class Priority(StrEnum):
    EMERGENCY = "emergency"
    HIGH = "high"
    NORMAL = "normal"
    LOW = "low"


class Status(StrEnum):
    OPEN = "open"
    ASSIGNED = "assigned"
    IN_PROGRESS = "in_progress"
    ON_HOLD = "on_hold"
    RESOLVED = "resolved"
    CLOSED = "closed"
    REOPENED = "reopened"


class LocationType(StrEnum):
    UNIT = "unit"
    COMMON_AREA = "common_area"


class PreferredWindow(StrEnum):
    MORNING = "morning"
    AFTERNOON = "afternoon"
    EVENING = "evening"
    ANYTIME = "anytime"


ACTIVE_STATUSES = frozenset({Status.OPEN, Status.ASSIGNED, Status.IN_PROGRESS, Status.ON_HOLD, Status.REOPENED})
DONE_STATUSES = frozenset({Status.RESOLVED, Status.CLOSED})

# --------------------------------------------------------------------------------------------
# SLA clock
# --------------------------------------------------------------------------------------------

SLA_TARGETS: dict[Priority, timedelta] = {
    Priority.EMERGENCY: timedelta(hours=4),
    Priority.HIGH: timedelta(hours=24),
    Priority.NORMAL: timedelta(hours=72),
    Priority.LOW: timedelta(days=7),
}
AT_RISK_FRACTION = 0.75


class SlaState(StrEnum):
    ON_TRACK = "on_track"
    AT_RISK = "at_risk"
    BREACHED = "breached"
    MET = "met"
    MISSED = "missed"


def sla_due_at(created_at: datetime, priority: Priority, paused: timedelta = timedelta()) -> datetime:
    """Deadline for resolution. Time spent on hold (waiting on the resident) does not count."""
    return created_at + SLA_TARGETS[priority] + max(paused, timedelta())


def paused_total(paused_before: timedelta, on_hold_since: datetime | None, now: datetime) -> timedelta:
    """Accumulated pause, including a hold that is still running."""
    running = max(now - on_hold_since, timedelta()) if on_hold_since else timedelta()
    return max(paused_before, timedelta()) + running


def sla_state(
    *,
    created_at: datetime,
    priority: Priority,
    now: datetime,
    resolved_at: datetime | None = None,
    paused: timedelta = timedelta(),
) -> SlaState:
    due = sla_due_at(created_at, priority, paused)
    if resolved_at is not None:
        return SlaState.MET if resolved_at <= due else SlaState.MISSED
    if now > due:
        return SlaState.BREACHED
    target = SLA_TARGETS[priority]
    elapsed = now - created_at - max(paused, timedelta())
    if elapsed >= target * AT_RISK_FRACTION:
        return SlaState.AT_RISK
    return SlaState.ON_TRACK


def escalation_level(
    *, created_at: datetime, priority: Priority, now: datetime, paused: timedelta = timedelta()
) -> int:
    """0 = fine, 1 = breached (property manager), 2 = breached by another full SLA (org admin)."""
    due = sla_due_at(created_at, priority, paused)
    if now <= due:
        return 0
    if now <= due + SLA_TARGETS[priority]:
        return 1
    return 2


# --------------------------------------------------------------------------------------------
# Workflow
# --------------------------------------------------------------------------------------------


class Action(StrEnum):
    ASSIGN = "assign"
    UNASSIGN = "unassign"
    START = "start"
    HOLD = "hold"
    RESUME = "resume"
    RESOLVE = "resolve"
    CLOSE = "close"  # resident confirms the fix (with rating)
    REOPEN = "reopen"  # resident says it is not fixed
    CANCEL = "cancel"  # manager closes an invalid / duplicate ticket


@dataclass(frozen=True, slots=True)
class Transition:
    action: Action
    source: frozenset[Status]
    target: Status
    roles: frozenset[Role]


_TECH_OR_MANAGER = frozenset({Role.TECHNICIAN, *MANAGER_ROLES})
_RESIDENT_OR_MANAGER = frozenset({Role.RESIDENT, *MANAGER_ROLES})

TRANSITIONS: tuple[Transition, ...] = (
    Transition(
        Action.ASSIGN, frozenset({Status.OPEN, Status.REOPENED, Status.ASSIGNED}), Status.ASSIGNED, MANAGER_ROLES
    ),
    Transition(Action.UNASSIGN, frozenset({Status.ASSIGNED}), Status.OPEN, MANAGER_ROLES),
    Transition(Action.START, frozenset({Status.ASSIGNED, Status.REOPENED}), Status.IN_PROGRESS, _TECH_OR_MANAGER),
    Transition(Action.HOLD, frozenset({Status.ASSIGNED, Status.IN_PROGRESS}), Status.ON_HOLD, _TECH_OR_MANAGER),
    Transition(Action.RESUME, frozenset({Status.ON_HOLD}), Status.IN_PROGRESS, _TECH_OR_MANAGER),
    Transition(Action.RESOLVE, frozenset({Status.IN_PROGRESS, Status.ON_HOLD}), Status.RESOLVED, _TECH_OR_MANAGER),
    Transition(Action.CLOSE, frozenset({Status.RESOLVED}), Status.CLOSED, _RESIDENT_OR_MANAGER),
    Transition(Action.REOPEN, frozenset({Status.RESOLVED}), Status.REOPENED, _RESIDENT_OR_MANAGER),
    Transition(
        Action.CANCEL,
        frozenset({Status.OPEN, Status.ASSIGNED, Status.REOPENED}),
        Status.CLOSED,
        MANAGER_ROLES,
    ),
)
_BY_ACTION = {transition.action: transition for transition in TRANSITIONS}


class TransitionError(ValueError):
    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


def next_status(current: Status, action: Action, role: Role) -> Status:
    """Returns the status after `action`, or raises TransitionError (illegal move or wrong role)."""
    transition = _BY_ACTION[action]
    if current not in transition.source:
        raise TransitionError(
            f"Cannot {action.value} a ticket that is {current.value.replace('_', ' ')}",
            "INVALID_TRANSITION",
        )
    if role not in transition.roles:
        raise TransitionError(f"A {role.value} cannot {action.value} tickets", "FORBIDDEN_TRANSITION")
    return transition.target


def allowed_actions(current: Status, role: Role) -> list[Action]:
    return [t.action for t in TRANSITIONS if current in t.source and role in t.roles]
