from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

DUBAI = ZoneInfo("Asia/Dubai")


def utcnow() -> datetime:
    return datetime.now(UTC)


def dubai_day_bounds(moment: datetime | None = None) -> tuple[datetime, datetime]:
    """Start and end (UTC) of the Dubai calendar day containing `moment`."""
    local = (moment or utcnow()).astimezone(DUBAI)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    end = local.replace(hour=23, minute=59, second=59, microsecond=999999)
    return start.astimezone(UTC), end.astimezone(UTC)
