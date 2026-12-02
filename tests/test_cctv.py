"""A skipped clock-in hides lateness. Those days wait for a CCTV check, then the real minutes are charged."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pandas as pd

from payroll.attendance.days import merge_days


def _facts(rows):
    return pd.DataFrame([
        {"shop": "S1_Make", "name": "Ada", "date": day, "roster": roster, "late_mins": 0,
         "early_mins": 0, "ot_hours": 0, "wrong_site": 0}
        for day, roster in rows
    ])


def _punches(times):
    punches = {"__names__": {"Ada"}}
    for day, clock_in, clock_out in times:
        punches[("Ada", day)] = {"in": clock_in, "out": clock_out, "place": "", "code": ""}
    return punches


def test_after_lunch_clock_in_and_no_clock_in_are_flagged():
    facts = _facts([
        ("2026-11-02", "07:00-16:30"),
        ("2026-11-03", "07:00-16:30"),
        ("2026-11-04", "07:00-16:30"),
    ])
    punches = _punches([
        ("2026-11-02", "12:34", "16:30"),
        ("2026-11-03", "07:20", "16:30"),
        ("2026-11-04", "", "16:30"),
    ])
    summaries, days = merge_days(facts, punches)
    flagged = summaries["Ada"]["cctv_dates"]
    if flagged != "2/11 334分鐘、4/11 上班缺卡":
        raise SystemExit(flagged)
    if list(days["CCTV"]) != [1, 0, 1]:
        raise SystemExit(list(days["CCTV"]))


def test_cctv_minutes_replace_the_punch_lateness():
    from payroll.pay.payroll import cctv_text, late_charges, parse_cctv
    late = "2/11 334分鐘、3/11 20分鐘"
    flagged = "2/11 334分鐘、4/11 上班缺卡"
    days, pending, worst = late_charges(late, flagged, {})
    if days != [("3/11", 20)] or pending != ["2/11", "4/11"] or worst != 334:
        raise SystemExit((days, pending, worst))
    marks = parse_cctv("2/11:15、4/11：0")
    if marks != {"2/11": 15, "4/11": 0} or cctv_text(marks) != "2/11:15、4/11:0":
        raise SystemExit(marks)
    days, pending, worst = late_charges(late, flagged, marks)
    if days != [("2/11", 15), ("3/11", 20)] or pending or worst != 20:
        raise SystemExit((days, pending, worst))
    days, pending, _worst = late_charges(late, flagged, {"2/11": 0, "4/11": 25})
    if days != [("3/11", 20), ("4/11", 25)] or pending:
        raise SystemExit((days, pending))


def test_the_slip_lists_each_late_day_and_early_leave():
    from payroll.core.money import minute_deduction
    from payroll.documents.breakdown import breakdown_lines
    from payroll.documents.slip_pdf import slip_content
    amount = minute_deduction(19800, 30, 35)
    row = pd.Series({
        "book": "bg",
        "full_salary": 19800,
        "basic_salary": 19800,
        "month_days": 30,
        "salary_deduct_minutes": 0,
        "late_deduct_mins": 35,
        "late_deduct_text": "2/11 15分鐘、3/11 20分鐘",
        "minute_deduct_amount": amount,
        "unpaid_amount": amount,
        "late_text": "2/11 334分鐘、3/11 20分鐘",
        "early_text": "9/11 29分鐘",
        "net": 19800 - amount,
        "mpf_employee": 0,
    })
    content = slip_content(row, {"year": 2026, "month": 11})
    late = [item for item in content["deductions"] if item[0].startswith("遲到")]
    if len(late) != 1 or late[0][0] != "遲到 35 分鐘" or late[0][1] != amount:
        raise SystemExit(content["deductions"])
    if "2/11 15分鐘、3/11 20分鐘" not in late[0][2]:
        raise SystemExit(late[0][2])
    if any(item[0].startswith("早退") for item in content["deductions"]):
        raise SystemExit("early leave is taken off overtime, not charged as money")
    details = " | ".join(content["details"])
    if "早退 Early leave: 9/11 29分鐘" not in details or "遲到 Late" in details:
        raise SystemExit(details)
    shop = " | ".join(breakdown_lines(row, 11, 2026))
    if "遲到 Late: 2/11 15分鐘、3/11 20分鐘（共 35 分鐘" not in shop or "早退 Early leave" not in shop:
        raise SystemExit(shop)
    office = row.copy()
    office["book"] = "admin"
    office["late_deduct_text"] = ""
    if breakdown_lines(office, 11, 2026):
        raise SystemExit(breakdown_lines(office, 11, 2026))


def main():
    test_after_lunch_clock_in_and_no_clock_in_are_flagged()
    test_cctv_minutes_replace_the_punch_lateness()
    test_the_slip_lists_each_late_day_and_early_leave()
    print("cctv checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
