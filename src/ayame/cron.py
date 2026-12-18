"""Cron schedules: when the next run is."""

from datetime import datetime
from zoneinfo import ZoneInfo

from croniter import croniter


def next_run(schedule: str, timezone: str, now: datetime | None = None) -> datetime:
    tz = ZoneInfo(timezone)
    base = (now or datetime.now(tz)).astimezone(tz)
    return croniter(schedule, base).get_next(datetime)
