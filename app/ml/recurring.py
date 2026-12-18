"""Recurring-fault detection: the same kind of fault coming back to the same unit or asset.

Three or more tickets of one category on one unit (or one common-area asset such as "Lift B")
within 60 days usually means the fixes are treating symptoms, so the group is flagged for a
root-cause inspection instead of another quick repair.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

RECURRING_MIN_TICKETS = 3
RECURRING_WINDOW = timedelta(days=60)


@dataclass(frozen=True, slots=True)
class FaultRecord:
    ticket_id: str
    asset_key: str  # unit id, or "<tower id>:<area label>" for common areas
    category: str
    created_at: datetime


@dataclass(slots=True)
class RecurringGroup:
    asset_key: str
    category: str
    ticket_ids: list[str] = field(default_factory=list)
    first_at: datetime | None = None
    last_at: datetime | None = None

    @property
    def count(self) -> int:
        return len(self.ticket_ids)


def detect_recurring(
    records: Iterable[FaultRecord],
    *,
    now: datetime,
    min_tickets: int = RECURRING_MIN_TICKETS,
    window: timedelta = RECURRING_WINDOW,
) -> list[RecurringGroup]:
    """Groups with at least `min_tickets` tickets created in the `window` ending at `now`."""
    groups: dict[tuple[str, str], RecurringGroup] = defaultdict(lambda: RecurringGroup("", ""))
    for record in sorted(records, key=lambda r: r.created_at):
        if not (now - window <= record.created_at <= now):
            continue
        group = groups[(record.asset_key, record.category)]
        group.asset_key, group.category = record.asset_key, record.category
        group.ticket_ids.append(record.ticket_id)
        group.first_at = group.first_at or record.created_at
        group.last_at = record.created_at
    flagged = [group for group in groups.values() if group.count >= min_tickets]
    return sorted(flagged, key=lambda g: (-g.count, g.last_at or now), reverse=False)


def is_recurring(previous_in_window: int, min_tickets: int = RECURRING_MIN_TICKETS) -> bool:
    """True when a new ticket makes it the `min_tickets`-th (or later) in the window."""
    return previous_in_window + 1 >= min_tickets
