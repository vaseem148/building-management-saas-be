"""Property-based tests (Hypothesis) for the SLA clock and the ticket state machine."""

from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.core.tenancy import Role
from app.modules.tickets.domain import (
    ACTIVE_STATUSES,
    SLA_TARGETS,
    Action,
    Priority,
    SlaState,
    Status,
    TransitionError,
    allowed_actions,
    escalation_level,
    next_status,
    paused_total,
    sla_due_at,
    sla_state,
)

moments = st.datetimes(min_value=datetime(2024, 1, 1), max_value=datetime(2030, 1, 1), timezones=st.just(UTC))
durations = st.timedeltas(min_value=timedelta(0), max_value=timedelta(days=30))
priorities = st.sampled_from(list(Priority))
roles = st.sampled_from(list(Role))
statuses = st.sampled_from(list(Status))
actions = st.sampled_from(list(Action))


@given(created=moments, priority=priorities, paused=durations, after=durations)
def test_breach_happens_exactly_after_the_deadline(
    created: datetime, priority: Priority, paused: timedelta, after: timedelta
) -> None:
    due = sla_due_at(created, priority, paused)
    assert due == created + SLA_TARGETS[priority] + paused
    now = created + after
    state = sla_state(created_at=created, priority=priority, now=now, paused=paused)
    assert (state == SlaState.BREACHED) == (now > due)


@given(created=moments, priority=priorities, a=durations, b=durations)
def test_sla_state_never_improves_with_time(created: datetime, priority: Priority, a: timedelta, b: timedelta) -> None:
    rank = {SlaState.ON_TRACK: 0, SlaState.AT_RISK: 1, SlaState.BREACHED: 2}
    early, late = sorted((a, b))
    first = sla_state(created_at=created, priority=priority, now=created + early)
    second = sla_state(created_at=created, priority=priority, now=created + late)
    assert rank[first] <= rank[second]


@given(created=moments, priority=priorities, hold=durations, now_after=durations)
def test_time_on_hold_never_counts_against_the_sla(
    created: datetime, priority: Priority, hold: timedelta, now_after: timedelta
) -> None:
    now = created + now_after
    with_hold = sla_state(created_at=created, priority=priority, now=now, paused=hold)
    without = sla_state(created_at=created, priority=priority, now=now)
    rank = {SlaState.ON_TRACK: 0, SlaState.AT_RISK: 1, SlaState.BREACHED: 2}
    assert rank[with_hold] <= rank[without]


@given(before=durations, since=moments, now=moments)
def test_paused_total_is_never_negative(before: timedelta, since: datetime, now: datetime) -> None:
    assert paused_total(before, since, now) >= before
    assert paused_total(before, None, now) == before


@given(created=moments, priority=priorities, after=durations, resolved_after=durations)
def test_resolution_is_met_or_missed(
    created: datetime, priority: Priority, after: timedelta, resolved_after: timedelta
) -> None:
    state = sla_state(created_at=created, priority=priority, now=created + after, resolved_at=created + resolved_after)
    expected = SlaState.MET if resolved_after <= SLA_TARGETS[priority] else SlaState.MISSED
    assert state == expected


@given(created=moments, priority=priorities, after=durations)
def test_escalation_levels_are_ordered(created: datetime, priority: Priority, after: timedelta) -> None:
    level = escalation_level(created_at=created, priority=priority, now=created + after)
    target = SLA_TARGETS[priority]
    assert level == (0 if after <= target else 1 if after <= 2 * target else 2)


@given(status=statuses, role=roles)
def test_allowed_actions_match_the_transition_function(status: Status, role: Role) -> None:
    allowed = set(allowed_actions(status, role))
    for action in Action:
        try:
            next_status(status, action, role)
        except TransitionError:
            assert action not in allowed
        else:
            assert action in allowed


@given(steps=st.lists(st.tuples(actions, roles), max_size=40))
def test_random_walks_stay_inside_the_state_machine(steps: list[tuple[Action, Role]]) -> None:
    status = Status.OPEN
    for action, role in steps:
        if action not in allowed_actions(status, role):
            with pytest.raises(TransitionError):
                next_status(status, action, role)
            continue
        new = next_status(status, action, role)
        assert role not in {Role.SECURITY_GUARD, Role.SUPER_ADMIN}
        assert status != Status.CLOSED  # closed tickets never move
        if new == Status.CLOSED:
            assert action in {Action.CLOSE, Action.CANCEL}
        status = new
    assert status in ACTIVE_STATUSES | {Status.RESOLVED, Status.CLOSED}


def test_residents_cannot_work_tickets() -> None:
    for status in Status:
        assert set(allowed_actions(status, Role.RESIDENT)) <= {Action.CLOSE, Action.REOPEN}
