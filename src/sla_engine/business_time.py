"""Business-hours arithmetic.

Pure functions over aware datetimes: no I/O and no global clock. Every result is
in whole seconds so that "has the ticket crossed 75%?" never depends on float
rounding.

DST rule: a working window is defined in local wall-clock time and converted to
UTC for the specific date, so the engine counts the real time that elapsed
inside the window. A window of 00:00-04:00 is 3 real hours on the spring-forward
day and 5 on the fall-back day; a 08:00-18:00 window is 10 hours every day but
starts at a different UTC instant before and after the change.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
MAX_SEARCH_DAYS = 3700  # ten years; a calendar with no working time fails loudly instead of looping


class NaiveDatetimeError(ValueError):
    pass


@dataclass(frozen=True)
class Calendar:
    """Working hours in one time zone, or round the clock.

    `hours` maps weekday (0 = Monday) to (open, close). A close of None means
    midnight at the end of that day. Windows never span midnight.
    """

    name: str
    timezone: str = "UTC"
    hours: dict[int, tuple[time, time | None]] = field(default_factory=dict)
    holidays: frozenset[date] = frozenset()
    always_on: bool = False

    def window(self, day: date) -> tuple[datetime, datetime] | None:
        """The UTC interval that is working time on a local date, if any."""
        if day in self.holidays or day.weekday() not in self.hours:
            return None
        tz = ZoneInfo(self.timezone)
        open_t, close_t = self.hours[day.weekday()]
        start = datetime.combine(day, open_t, tzinfo=tz).astimezone(UTC)
        if close_t is None:
            end = datetime.combine(day + timedelta(days=1), time(0), tzinfo=tz).astimezone(UTC)
        else:
            end = datetime.combine(day, close_t, tzinfo=tz).astimezone(UTC)
        return (start, end) if end > start else None


def _require_aware(*values: datetime) -> None:
    for v in values:
        if v.tzinfo is None or v.utcoffset() is None:
            raise NaiveDatetimeError(f"naive datetime {v!r}; pass an aware datetime")


def business_seconds(cal: Calendar, start: datetime, end: datetime) -> int:
    """Working seconds in [start, end). Zero if end <= start."""
    _require_aware(start, end)
    # Normalise to UTC: Python subtracts two datetimes that share a tzinfo in
    # wall-clock time, which is wrong by an hour across a DST change.
    start, end = start.astimezone(UTC), end.astimezone(UTC)
    if end <= start:
        return 0
    if cal.always_on:
        return int((end - start).total_seconds())
    tz = ZoneInfo(cal.timezone)
    day = start.astimezone(tz).date() - timedelta(days=1)
    last = end.astimezone(tz).date()
    total = 0
    while day <= last:
        w = cal.window(day)
        if w:
            lo, hi = max(w[0], start), min(w[1], end)
            if hi > lo:
                total += int((hi - lo).total_seconds())
        day += timedelta(days=1)
    return total


def add_business_seconds(cal: Calendar, start: datetime, seconds: int) -> datetime:
    """The earliest instant at which `seconds` of working time have elapsed since `start`."""
    _require_aware(start)
    start = start.astimezone(UTC)
    seconds = int(seconds)
    if seconds <= 0:
        return start
    if cal.always_on:
        return start + timedelta(seconds=seconds)
    tz = ZoneInfo(cal.timezone)
    day = start.astimezone(tz).date() - timedelta(days=1)
    remaining = seconds
    for _ in range(MAX_SEARCH_DAYS):
        w = cal.window(day)
        if w:
            lo, hi = max(w[0], start), w[1]
            if hi > lo:
                available = int((hi - lo).total_seconds())
                if available >= remaining:
                    return (lo + timedelta(seconds=remaining)).astimezone(UTC)
                remaining -= available
        day += timedelta(days=1)
    raise ValueError(f"calendar {cal.name!r} has no working time in the next {MAX_SEARCH_DAYS} days")
