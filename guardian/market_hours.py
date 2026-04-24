"""
NYSE market hours and calendar utilities for EOD flatten scheduling.

Provides market open/close detection, half-day awareness, and flatten time
computation without external calendar dependencies. Uses a hardcoded holiday
table that should be updated annually (typically in December for the following year).

Sources for NYSE holiday schedule: https://www.nyse.com/markets/hours-calendars
"""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

NORMAL_CLOSE = time(16, 0)
HALF_DAY_CLOSE = time(13, 0)

# NYSE full-closure holidays through 2027.
# Update this set each December from the official NYSE calendar.
NYSE_HOLIDAYS: frozenset[date] = frozenset({
    # 2026
    date(2026, 1, 1),     # New Year's Day
    date(2026, 1, 19),    # MLK Jr Day
    date(2026, 2, 16),    # Presidents' Day
    date(2026, 4, 3),     # Good Friday
    date(2026, 5, 25),    # Memorial Day
    date(2026, 6, 19),    # Juneteenth
    date(2026, 7, 3),     # Independence Day observed (Jul 4 is Saturday)
    date(2026, 9, 7),     # Labor Day
    date(2026, 11, 26),   # Thanksgiving
    date(2026, 12, 25),   # Christmas
    # 2027
    date(2027, 1, 1),     # New Year's Day
    date(2027, 1, 18),    # MLK Jr Day
    date(2027, 2, 15),    # Presidents' Day
    date(2027, 3, 26),    # Good Friday
    date(2027, 5, 31),    # Memorial Day
    date(2027, 6, 18),    # Juneteenth observed (Jun 19 is Saturday)
    date(2027, 7, 5),     # Independence Day observed (Jul 4 is Sunday)
    date(2027, 9, 6),     # Labor Day
    date(2027, 11, 25),   # Thanksgiving
    date(2027, 12, 24),   # Christmas observed (Dec 25 is Saturday)
})

# NYSE early-close days (market closes at 13:00 ET) through 2027.
NYSE_HALF_DAYS: frozenset[date] = frozenset({
    # 2026
    date(2026, 7, 2),     # Day before Independence Day observed
    date(2026, 11, 27),   # Day after Thanksgiving
    date(2026, 12, 24),   # Christmas Eve
    # 2027
    date(2027, 7, 2),     # Day before Independence Day weekend
    date(2027, 11, 26),   # Day after Thanksgiving
    date(2027, 12, 23),   # Day before Christmas observed
})


def is_market_open(today: date | None = None) -> bool:
    """Return True if NYSE is open for regular trading on the given date."""
    if today is None:
        today = datetime.now(ET).date()
    if today.weekday() >= 5:
        return False
    return today not in NYSE_HOLIDAYS


def get_market_close(today: date | None = None) -> time:
    """Return NYSE close time (ET) for the given date. Assumes market is open."""
    if today is None:
        today = datetime.now(ET).date()
    if today in NYSE_HALF_DAYS:
        return HALF_DAY_CLOSE
    return NORMAL_CLOSE


def compute_flatten_time(eod_flatten_time: str, today: date | None = None) -> datetime | None:
    """Compute the absolute ET datetime at which EOD flatten should fire.

    On half-days, the offset from close is preserved. For example, if the
    configured time is 15:50 (10 minutes before normal 16:00 close), the
    effective time on a half-day becomes 12:50 (10 minutes before 13:00 close).

    Returns None if the market is closed on the given date.
    """
    if today is None:
        today = datetime.now(ET).date()

    if not is_market_open(today):
        return None

    hh, mm = (int(x) for x in eod_flatten_time.split(":"))
    configured_minutes = hh * 60 + mm

    close = get_market_close(today)
    normal_close_minutes = NORMAL_CLOSE.hour * 60 + NORMAL_CLOSE.minute

    if close == HALF_DAY_CLOSE:
        offset_from_close = normal_close_minutes - configured_minutes
        half_close_minutes = HALF_DAY_CLOSE.hour * 60 + HALF_DAY_CLOSE.minute
        effective_minutes = half_close_minutes - offset_from_close
    else:
        effective_minutes = configured_minutes

    effective = time(effective_minutes // 60, effective_minutes % 60)
    return datetime.combine(today, effective, tzinfo=ET)
