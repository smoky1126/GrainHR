"""薪金表 follows the staff file, keeps mainland staff apart, and slips show the quarter's bonus."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pandas as pd

from payroll.documents.slip_pdf import bonus_breakdown, render_office_pdf
from payroll.pay.payroll import pay_sheet_rows, staff_scheme


def test_mainland_or_local_follows_the_staff_file():
    cases = [
        ({"sheet": "內地勞工"}, "mpf", "rent"),
        ({"sheet": "BG & MD"}, "rent", "mpf"),
        ({"sheet": "BG & MD"}, "none", "none"),
        ({"sheet": ""}, "rent", "rent"),
        (None, "", "mpf"),
    ]
    for record, stored, expected in cases:
        if staff_scheme(record, stored) != expected:
            raise SystemExit((record, stored, staff_scheme(record, stored)))


def test_salary_sheet_takes_the_name_and_scheme_from_the_staff_file():
    staff = pd.DataFrame([
        {"employee_no": "T001", "name_zh": "陳大文", "name_en": "Chan Tai Man", "sheet": "BG & MD",
         "active": True, "part_time": False},
        {"employee_no": "T002", "name_zh": "黃小明", "name_en": "Wong Siu Ming", "sheet": "內地勞工",
         "active": True, "part_time": False},
    ])
    table = pd.DataFrame([
        {"employee_no": "T001", "staff_id": "9-1", "slip_name": "old name", "roster_name": "",
         "basic_salary": 18000, "scheme": "rent", "water": 5, "electricity": 7, "bonus_eligible": 1,
         "rest_days_month": 4, "allowance_desc": "", "allowance_amount": 0, "allowance_section": "",
         "allowance_note": ""},
        {"employee_no": "T002", "staff_id": "9-2", "slip_name": "Wong", "roster_name": "",
         "basic_salary": 16000, "scheme": "mpf", "water": 5, "electricity": 7, "bonus_eligible": 0,
         "rest_days_month": 4, "allowance_desc": "", "allowance_amount": 0, "allowance_section": "",
         "allowance_note": ""},
    ])
    rows = pay_sheet_rows(staff, table).set_index("employee_no")
    local, mainland = rows.loc["T001"], rows.loc["T002"]
    if local["slip_name"] != "Chan Tai Man 陳大文" or local["scheme"] != "mpf":
        raise SystemExit(local.to_dict())
    if local["water"] or local["electricity"] or local["rent_amount"]:
        raise SystemExit(f"a local person kept mainland charges: {local.to_dict()}")
    if mainland["scheme"] != "rent" or float(mainland["rent_amount"]) != 1600:
        raise SystemExit(mainland.to_dict())


def test_mainland_staff_from_both_shops_share_one_table():
    from app.views.salary_editor import salary_views

    views = salary_views({"bg": "Shop A", "md": "Shop B", "admin": "寫字樓"})
    expected = {
        "Shop A 本地員工": (["bg"], False),
        "Shop B 本地員工": (["md"], False),
        "寫字樓": (["admin"], False),
        "內地勞工（Shop A + Shop B）": (["bg", "md"], True),
    }
    if views != expected:
        raise SystemExit(views)
    if salary_views({"admin": "寫字樓"}) != {"寫字樓": (["admin"], False)}:
        raise SystemExit("an office-only view offered a mainland table")


def test_slip_lists_each_month_of_the_quarter_bonus():
    row = pd.Series({"bonus_ok": True, "bonus": 1000, "bonus_history": "10月 $1000", "book": "bg"})
    lines = bonus_breakdown(row, {"year": 2026, "month": 11})
    expected = [
        ("Attendance Bonus in OCT 10月份勤工獎金", 1000.0),
        ("Attendance Bonus in NOV 11月份勤工獎金", 1000.0),
        ("Attendance Bonus in DEC 12月份勤工獎金", None),
        ("Overall Bonus 本季累積總獎金", 2000.0),
    ]
    if lines != expected:
        raise SystemExit(lines)
    missed = bonus_breakdown(pd.Series({"bonus_ok": True, "bonus": 0, "bonus_history": "10月 $1000"}), {"month": 11})
    if missed[-1] != ("Overall Bonus 本季累積總獎金", 1000.0):
        raise SystemExit(missed)
    for other in (
        pd.Series({"bonus_ok": False, "bonus": 0, "book": "bg"}),
        pd.Series({"book": "admin", "bonus": 0}),
        pd.Series({"book": "bg", "scheme": "rent", "bonus": 0}),
    ):
        if bonus_breakdown(other, {"month": 11}):
            raise SystemExit(f"a slip without the attendance bonus got the box: {other.to_dict()}")
    pdf = render_office_pdf(
        pd.Series({"slip_name": "Test Person", "staff_id": "9-1", "basic_salary": 18000, "net": 18000,
                   "bonus_ok": True, "bonus": 1000, "bonus_history": "10月 $1000", "book": "bg"}),
        {"year": 2026, "month": 11},
    )
    if not pdf.startswith(b"%PDF"):
        raise SystemExit("the slip did not render")


def test_last_month_balance_is_found_by_staff_number_first():
    from payroll.pay.payroll import _lookup_balance

    closing = pd.DataFrame([
        {"staff_id": "243-5", "employee_no": "T001", "opening_rest": -1},
        {"staff_id": "243-6", "employee_no": "T002", "opening_rest": 3},
    ])
    if _lookup_balance(closing, "243-6", "T001")["opening_rest"] != -1:
        raise SystemExit("a shifted slip number picked another person's rest days")
    if _lookup_balance(closing, "243-6", "")["opening_rest"] != 3:
        raise SystemExit("a file without the staff number should still match the slip number")
    october = closing.drop(columns=["employee_no"])
    if _lookup_balance(october, "243-5", "T001")["opening_rest"] != -1:
        raise SystemExit("the October file has no staff numbers")


def test_company_line_stops_at_the_company_name():
    from payroll.documents.slip_pdf import _company_from_text

    if _company_from_text("Shop A Limited 甲有限公司Department 部門：Shop B") != "Shop A Limited 甲有限公司":
        raise SystemExit(_company_from_text("Shop A Limited 甲有限公司Department 部門：Shop B"))
    if _company_from_text("Shop A Limited甲有限公司 Employee 員工：陳大文") != "Shop A Limited甲有限公司":
        raise SystemExit("the employee line was kept")


def test_a_variant_character_still_links_roster_daka_and_pay():
    from payroll.attendance.attendance import _daka_rows, _leave_cell
    from payroll.pay.payroll import _roster_spelling

    punches = pd.DataFrame([{"姓名": "陳大錫", "日期": "2026-11-02"}])
    if _daka_rows({"陳大錫": punches}, "陳大鍚") is not punches:
        raise SystemExit("the roster spelling did not find the DAKA spelling")
    if _daka_rows({"陳大錫": punches}, "陳大文") is not None:
        raise SystemExit("an unrelated name was linked")
    if _daka_rows({"陳大錫": punches, "陳大鍚 ": punches}, "陳大鍚") is not None:
        raise SystemExit("two DAKA spellings were guessed between")
    if _leave_cell("休假") != "休假" or _leave_cell("6:30-16:00") != "":
        raise SystemExit("only leave is kept when DAKA has no one")
    facts = pd.DataFrame([{"name": "陳大鍚"}, {"name": "黃小明"}])
    table = pd.DataFrame([
        {"employee_no": "T001", "roster_name": "陳大錫"},
        {"employee_no": "T002", "roster_name": "黃小明"},
        {"employee_no": "T003", "roster_name": "李四"},
    ])
    linked = list(_roster_spelling(table, facts)["roster_name"])
    if linked != ["陳大鍚", "黃小明", "李四"]:
        raise SystemExit(linked)
    if list(table["roster_name"]) != ["陳大錫", "黃小明", "李四"]:
        raise SystemExit("the saved pay table was changed")


def test_water_and_electricity_stop_after_october_2026():
    from payroll.pay.payroll import utilities_charged

    if not utilities_charged({"year": 2026, "month": 10}) or not utilities_charged({"year": 2025, "month": 12}):
        raise SystemExit("an issued month lost its water and electricity")
    if utilities_charged({"year": 2026, "month": 11}) or utilities_charged({"year": 2027, "month": 1}):
        raise SystemExit("water and electricity are still taken off pay")
    if not utilities_charged(None):
        raise SystemExit("a row without a month should keep the stored charge")


def test_local_staff_get_six_rest_days_from_november_2026():
    from payroll.core.money import rest_days_given, unused_rest
    from payroll.staff.staff import _common_rest_days

    november, october = {"year": 2026, "month": 11}, {"year": 2026, "month": 10}
    cases = [
        (("bg", "mpf", 8, november), 6.0),
        (("md", "mpf", 7, november), 6.0),
        (("bg", "mpf", 8, october), 8.0),
        (("bg", "rent", 4, november), 4.0),
        (("admin", "mpf", 0, november), 0.0),
        (("bg", "mpf", None, {"year": 2027, "month": 1}), 6.0),
    ]
    for args, expected in cases:
        if rest_days_given(*args) != expected:
            raise SystemExit((args, rest_days_given(*args)))
    # Statutory holidays plus the rest days given, plus or minus last month's balance.
    if unused_rest(-1, rest_days_given("bg", "mpf", 8, november), 2, 5) != 2:
        raise SystemExit("total rest days")
    table = pd.DataFrame({"scheme": ["mpf"] * 3 + ["rent"] * 2, "rest_days_month": [8, 8, 8, 4, 4]})
    if _common_rest_days(table, "rent") != 4 or _common_rest_days(table, "mpf") != 8:
        raise SystemExit("a new mainland joiner took the local number")


def test_an_owner_slip_lists_no_rest_days_or_holidays():
    from payroll.documents.slip_pdf import slip_content

    row = pd.Series({"slip_name": "Owner", "staff_id": "9-9", "book": "md", "basic_salary": 30000, "net": 30000,
                     "owner_pay": True, "rest_entitlement": 0, "statutory_days": 0})
    content = slip_content(row, {"year": 2026, "month": 12})
    if not content["owner"] or slip_content(row.drop("owner_pay"), {"year": 2026, "month": 12})["owner"]:
        raise SystemExit("the owner flag did not reach the slip")
    pdf = render_office_pdf(row, {"year": 2026, "month": 12})
    if not pdf.startswith(b"%PDF"):
        raise SystemExit("the owner slip did not render")


def main():
    test_an_owner_slip_lists_no_rest_days_or_holidays()
    test_local_staff_get_six_rest_days_from_november_2026()
    test_water_and_electricity_stop_after_october_2026()
    test_a_variant_character_still_links_roster_daka_and_pay()
    test_mainland_or_local_follows_the_staff_file()
    test_salary_sheet_takes_the_name_and_scheme_from_the_staff_file()
    test_mainland_staff_from_both_shops_share_one_table()
    test_slip_lists_each_month_of_the_quarter_bonus()
    test_last_month_balance_is_found_by_staff_number_first()
    test_company_line_stops_at_the_company_name()
    print("salary sheet ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
