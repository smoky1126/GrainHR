"""Public holiday dates counted for the payroll month.

The dates are not the same every year: lunar festivals and Sunday
substitutes move. These lists were checked on 19 Nov 2026. The payroll
does not fetch them while it runs, so it still works without the internet.

Statutory holidays are used for the shop payrolls. December uses
Christmas Day. Winter Solstice is the other official choice and is also
in December, so the month count is the same.

General holidays are used for the office. Sundays are already the office
weekend, so they are not in this list.
"""
import calendar
from datetime import date


STATUTORY_PROBATION_FROM = (2026, 12)


def probation_end_date(join_date):
    """Exact 3-calendar-month completion date under HK Employment Ordinance (Cap. 57, s.40)."""
    if join_date is None:
        return None
    if not isinstance(join_date, date):
        return None
    y, m, d = join_date.year, join_date.month + 3, join_date.day
    while m > 12:
        m -= 12
        y += 1
    last = calendar.monthrange(y, m)[1]
    return date(y, m, min(d, last))


def statutory_holidays_for(info, book, join_date=None):
    """Paid holiday count for one employee in `info`'s month.

    Under company & HK probation policy, employees (shop, production, and office)
    are only entitled to paid holidays falling on or after completing 3 months of
    continuous employment (applied from 2026-12 onwards so earlier issued slips stay untouched).
    """
    days = holiday_days(info["year"], info["month"], book)
    if (
        join_date is None
        or (int(info["year"]), int(info["month"])) < STATUTORY_PROBATION_FROM
    ):
        return len(days)
    eligible_from = probation_end_date(join_date)
    if eligible_from is None:
        return len(days)
    return sum(1 for day in days if day >= eligible_from)


def unpaid_probation_holidays(info, book, join_date, window=None):
    """Holiday dates in `info`'s month where an employee is still in 3-month probation (unpaid).

    Only counts dates inside `window` (employed window in the month) so pre-join days
    already excluded by pro-rata basic salary are never double-deducted.
    Applied from 2026-12 onwards so earlier issued months stay untouched.
    """
    if (
        join_date is None
        or (int(info["year"]), int(info["month"])) < STATUTORY_PROBATION_FROM
    ):
        return []
    eligible_from = probation_end_date(join_date)
    if eligible_from is None:
        return []
    days = holiday_days(info["year"], info["month"], book)
    out = []
    for day in days:
        if day >= eligible_from:
            continue
        if window is not None and not (window[0] <= day <= window[1]):
            continue
        out.append(day)
    return out


STATUTORY = {
    2025: (
        date(2025, 1, 1),
        date(2025, 1, 29), date(2025, 1, 30), date(2025, 1, 31),
        date(2025, 4, 4),
        date(2025, 5, 1), date(2025, 5, 5), date(2025, 5, 31),
        date(2025, 7, 1),
        date(2025, 10, 1), date(2025, 10, 7), date(2025, 10, 29),
        date(2025, 12, 25), date(2025, 12, 26),
    ),
    2026: (
        date(2026, 1, 1),
        date(2026, 2, 17), date(2026, 2, 18), date(2026, 2, 19),
        date(2026, 4, 5), date(2026, 4, 6),
        date(2026, 5, 1), date(2026, 5, 24),
        date(2026, 6, 19),
        date(2026, 7, 1),
        date(2026, 9, 26),
        date(2026, 10, 1), date(2026, 10, 18),
        date(2026, 12, 25), date(2026, 12, 26),
    ),
    2027: (
        date(2027, 1, 1),
        date(2027, 2, 6), date(2027, 2, 8), date(2027, 2, 9),
        date(2027, 3, 29),
        date(2027, 4, 5),
        date(2027, 5, 1), date(2027, 5, 13),
        date(2027, 6, 9),
        date(2027, 7, 1),
        date(2027, 9, 16),
        date(2027, 10, 1), date(2027, 10, 8),
        date(2027, 12, 25), date(2027, 12, 27),
    ),
}

GENERAL = {
    2025: (
        date(2025, 1, 1),
        date(2025, 1, 29), date(2025, 1, 30), date(2025, 1, 31),
        date(2025, 4, 4),
        date(2025, 4, 18), date(2025, 4, 19), date(2025, 4, 21),
        date(2025, 5, 1), date(2025, 5, 5), date(2025, 5, 31),
        date(2025, 7, 1),
        date(2025, 10, 1), date(2025, 10, 7), date(2025, 10, 29),
        date(2025, 12, 25), date(2025, 12, 26),
    ),
    2026: (
        date(2026, 1, 1),
        date(2026, 2, 17), date(2026, 2, 18), date(2026, 2, 19),
        date(2026, 4, 3), date(2026, 4, 4), date(2026, 4, 6), date(2026, 4, 7),
        date(2026, 5, 1), date(2026, 5, 25),
        date(2026, 6, 19),
        date(2026, 7, 1),
        date(2026, 9, 26),
        date(2026, 10, 1), date(2026, 10, 19),
        date(2026, 12, 25), date(2026, 12, 26),
    ),
    2027: (
        date(2027, 1, 1),
        date(2027, 2, 6), date(2027, 2, 8), date(2027, 2, 9),
        date(2027, 3, 26), date(2027, 3, 27), date(2027, 3, 29),
        date(2027, 4, 5),
        date(2027, 5, 1), date(2027, 5, 13),
        date(2027, 6, 9),
        date(2027, 7, 1),
        date(2027, 9, 16),
        date(2027, 10, 1), date(2027, 10, 8),
        date(2027, 12, 25), date(2027, 12, 27),
    ),
}


def holiday_known(year):
    return int(year) in STATUTORY


def _holiday_table(book):
    return GENERAL if book == "admin" else STATUTORY


def holiday_count(info, book):
    """How many holidays fall in this payroll month. 0 if the year is not listed."""
    return len(holiday_days(info["year"], info["month"], book))


def holiday_days(year, month, book):
    """Holiday dates in this payroll month. Shop uses statutory days, office uses general holidays."""
    return [day for day in _holiday_table(book).get(int(year), ()) if day.month == int(month)]


def holiday_dates(year, month, book):
    """Those dates as 25/12、26/12."""
    return "、".join(f"{day.day}/{day.month}" for day in holiday_days(year, month, book))
