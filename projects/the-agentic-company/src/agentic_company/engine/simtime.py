"""Calendar helpers for the daily loop.

Everything here is a pure function of a `date` so the engine stays reproducible
and the turn loop can ask cheap questions ("is today a Monday?", "is today the
first sim-Monday of the month?") without keeping calendar state in the DB.
"""

from __future__ import annotations

import calendar
from datetime import date, timedelta

MONDAY = 0
THURSDAY = 3


def week_start(d: date) -> date:
    """Monday of the week containing `d`."""
    return d - timedelta(days=d.weekday())


def month_start(d: date) -> date:
    return d.replace(day=1)


def quarter_start(d: date) -> date:
    return date(d.year, ((d.month - 1) // 3) * 3 + 1, 1)


def fiscal_quarter(d: date) -> str:
    return f"{d.year}-Q{(d.month - 1) // 3 + 1}"


def days_in_month(d: date) -> int:
    return calendar.monthrange(d.year, d.month)[1]


def is_month_start(d: date) -> bool:
    return d.day == 1


def is_month_end(d: date) -> bool:
    return d.day == days_in_month(d)


def is_quarter_start(d: date) -> bool:
    return d.day == 1 and d.month in (1, 4, 7, 10)


def is_monday(d: date) -> bool:
    return d.weekday() == MONDAY


def first_monday_of_month(d: date) -> date:
    first = d.replace(day=1)
    return first + timedelta(days=(MONDAY - first.weekday()) % 7)


def is_first_monday(d: date) -> bool:
    return d == first_monday_of_month(d)


def nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """The n-th `weekday` of a month (n is 1-based)."""
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def thanksgiving(year: int) -> date:
    return nth_weekday(year, 11, THURSDAY, 4)


def black_friday(year: int) -> date:
    return thanksgiving(year) + timedelta(days=1)


def cyber_monday(year: int) -> date:
    return thanksgiving(year) + timedelta(days=4)


def day_of_year_fraction(d: date) -> float:
    total = 366 if calendar.isleap(d.year) else 365
    return (d.timetuple().tm_yday - 1) / total


def date_range(start: date, end: date):
    """Inclusive date iterator."""
    cur = start
    while cur <= end:
        yield cur
        cur += timedelta(days=1)
