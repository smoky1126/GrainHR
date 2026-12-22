from datetime import date
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from payroll.core.holidays import (
    GENERAL,
    STATUTORY,
    holiday_count,
    statutory_holidays_for,
    unpaid_probation_holidays,
)


def main():
    if len(STATUTORY[2025]) != 14 or len(STATUTORY[2026]) != 15 or len(STATUTORY[2027]) != 15:
        raise SystemExit(f"statutory year totals: {[len(STATUTORY[y]) for y in (2025, 2026, 2027)]}")
    if any(len(GENERAL[year]) != 17 for year in (2025, 2026, 2027)):
        raise SystemExit(f"general year totals: {[len(GENERAL[y]) for y in (2025, 2026, 2027)]}")
    checks = [
        (2026, 10, "bg", 2),
        (2026, 10, "md", 2),
        (2026, 10, "admin", 2),
        (2026, 11, "bg", 0),
        (2026, 11, "admin", 0),
        (2026, 2, "bg", 3),
        (2026, 4, "bg", 2),
        (2026, 4, "admin", 4),
        (2026, 9, "bg", 1),
        (2026, 12, "bg", 2),
        (2027, 2, "bg", 3),
        (2027, 2, "admin", 3),
        (2024, 10, "bg", 0),
    ]
    for year, month, book, expected in checks:
        got = holiday_count({"year": year, "month": month}, book)
        if got != expected:
            raise SystemExit(f"{year}-{month:02d} {book}: {got}, expected {expected}")

    # 3-month probation checks (shop & office from Dec 2026 onwards)
    dec26 = {"year": 2026, "month": 12}
    if statutory_holidays_for(dec26, "admin", date(2026, 11, 1)) != 0:
        raise SystemExit("office probation Dec 2026 should have 0 paid PH")
    if statutory_holidays_for(dec26, "admin", date(2026, 9, 25)) != 2:
        raise SystemExit("office post-probation Dec 2026 should have 2 paid PH")
    unpaid_full = unpaid_probation_holidays(dec26, "admin", date(2026, 11, 1), window=(date(2026, 12, 1), date(2026, 12, 31)))
    if unpaid_full != [date(2026, 12, 25), date(2026, 12, 26)]:
        raise SystemExit(f"expected 2 unpaid probation PH, got {unpaid_full}")
    # Joined Dec 26 -> Dec 25 is outside employed window (already prorated), only Dec 26 deducted
    unpaid_mid = unpaid_probation_holidays(dec26, "admin", date(2026, 12, 26), window=(date(2026, 12, 26), date(2026, 12, 31)))
    if unpaid_mid != [date(2026, 12, 26)]:
        raise SystemExit(f"expected 1 unpaid probation PH for Dec 26 joiner, got {unpaid_mid}")
    # Earlier issued months <= 2026-11 stay untouched
    if unpaid_probation_holidays({"year": 2026, "month": 10}, "admin", date(2026, 10, 1)) != []:
        raise SystemExit("issued Oct 2026 should stay untouched")
    print("holidays ok")


if __name__ == "__main__":
    main()
