"""Early pay for someone who resigns before month-end."""

from datetime import date, datetime
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pandas as pd

from payroll.documents.slip_pdf import _saved_pay_date
from payroll.pay.early import (
    early_keys, include_in_month_pay, leaving_this_month, needs_approval, record_early,
)
from payroll.pay.part_time import build_pt, clip_days


def test_leave_date_must_fall_in_this_month():
    info = {"year": 2026, "month": 11, "days": 30}
    left = {"status": "已離職", "leave_date": date(2026, 11, 21)}
    if not leaving_this_month(left, info):
        raise SystemExit("a leave date in this month was skipped")
    earlier = {"status": "已離職", "leave_date": date(2026, 10, 31)}
    if leaving_this_month(earlier, info):
        raise SystemExit("last month was treated as this month")
    still_employed = {"status": "在職", "leave_date": date(2026, 11, 21)}
    if leaving_this_month(still_employed, info):
        raise SystemExit("someone still employed was listed")


def test_approval_blocks_early_pay():
    pending = {"review": "本月離職：只計 1/11–21/11 基本薪金", "approved": ""}
    if needs_approval(pending) != "請先在審核批准這個人。":
        raise SystemExit(needs_approval(pending))
    approved = {"review": "本月離職", "approved": "Y"}
    if needs_approval(approved):
        raise SystemExit(needs_approval(approved))
    bonus = {"review": "10月 $300 已累積，未發放。請選擇發放或不發放。", "approved": "Y"}
    if "勤工獎" not in needs_approval(bonus):
        raise SystemExit(needs_approval(bonus))
    absence = {"review": "", "approved": "Y", "absence_pending": "11/5"}
    if "缺勤" not in needs_approval(absence):
        raise SystemExit(needs_approval(absence))


def test_month_end_skips_someone_already_paid():
    if include_in_month_pay(True, "BG-1", "A001", set(), set()) is not True:
        raise SystemExit("an unpaid person was skipped")
    if include_in_month_pay(True, "BG-1", "A001", {"BG-1"}, set()):
        raise SystemExit("a paid staff id was included")
    if include_in_month_pay(True, "", "A001", set(), {"A001"}):
        raise SystemExit("a paid employee number was included")
    if include_in_month_pay(False, "BG-1", "A001", set(), set()):
        raise SystemExit("someone already off payroll was included")


def test_pay_date_override_does_not_read_the_month_file():
    info = {"pay_date_override": "22 Nov 2026"}
    if _saved_pay_date(info) != "22 Nov 2026":
        raise SystemExit(_saved_pay_date(info))


def test_part_time_hours_stop_on_the_leave_date():
    row = {
        "days": {1: 8, 22: 8},
        "extra_hours": 0,
        "rate": 60,
        "scheme": "none",
        "join_date": date(2020, 1, 1),
    }
    info = {"year": 2026, "month": 11, "days": 30}
    clipped = clip_days(row, 21, row, info)
    if abs(clipped["hours"] - 8) > 0.001 or abs(clipped["salary"] - 480) > 0.001:
        raise SystemExit(clipped)
    if 22 in clipped["days"]:
        raise SystemExit(clipped["days"])


def test_employee_mpf_uses_the_leave_date():
    row = {
        "days": {},
        "extra_hours": 80,
        "rate": 100,
        "scheme": "mpf",
        "join_date": date(2026, 9, 20),
    }
    info = {"year": 2026, "month": 11, "days": 30}
    clipped = clip_days(row, 10, row, info)
    if clipped["employee_mpf"] != 0 or abs(clipped["employer_mpf"] - 400) > 0.001:
        raise SystemExit(clipped)


def test_record_is_kept_and_a_second_pay_is_refused():
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        system = root / "system"
        system.mkdir()
        info = {
            "system": system, "year": 2026, "month": 11, "days": 30,
            "key": "2026-11", "output": root,
        }
        person = {
            "kind": "part", "book": "bg", "employee_no": "P1", "staff_id": "",
            "name": "甲", "leave_date": date(2026, 11, 21),
        }
        record_early(info, person, date(2026, 11, 22), 480, root / "slip.xlsx")
        from payroll.pay.early import latest_early, update_early_reference
        update_early_reference(info, "P1", "REF-PT-001")
        if latest_early(info)["P1"].get("reference") != "REF-PT-001":
            raise SystemExit(f"reference was not saved: {latest_early(info)['P1']}")
        ids, numbers = early_keys(info)
        if numbers != {"P1"} or ids:
            raise SystemExit((ids, numbers))
        try:
            record_early(info, person, date(2026, 11, 22), 480, root / "slip.xlsx")
        except SystemExit as error:
            if "不會再發一次" not in str(error):
                raise
        else:
            raise SystemExit("a second early pay was accepted")


def test_recorded_part_time_is_left_out_of_the_summary():
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        system = root / "system"
        system.mkdir()
        info = {
            "system": system, "year": 2026, "month": 11, "days": 30,
            "key": "2026-11", "output": root,
        }
        staff = pd.DataFrame([{
            "employee_no": "P1",
            "name_zh": "甲",
            "name_en": "Ada",
            "roster_hint": "Ada",
            "department": "Shop",
            "position": "",
            "join_date": datetime(2020, 1, 1).date(),
            "leave_date": None,
            "status": "在職",
            "employment": "兼職",
            "part_time": True,
        }])
        facts = pd.DataFrame([
            {"name": "Ada (PT)", "date": datetime(2026, 11, 2), "roster": "09:00-17:00"},
        ])
        lines = pd.DataFrame([{
            "employee_no": "P1", "rate": 60, "scheme": "none", "extra_hours": 0,
            "extra_note": "", "bank": "", "account": "", "pay_this": "Y",
        }])
        record_early(info, {
            "kind": "part", "book": "bg", "employee_no": "P1", "staff_id": "",
            "name": "甲", "leave_date": date(2026, 11, 21),
        }, date(2026, 11, 22), 480, root / "slip.xlsx")
        rows = build_pt(info, staff, facts, lines)
        if len(rows) != 1 or rows[0]["pay_this"] != "N" or rows[0]["salary"] != 0:
            raise SystemExit(rows)


def test_future_shifts_are_counted_before_the_last_day():
    from datetime import timedelta
    from payroll.attendance.days import merge_days
    today = date.today()
    yesterday = today - timedelta(days=1)
    tomorrow = today + timedelta(days=1)

    def row(day):
        return {
            "shop": "S1", "name": "Ada", "date": day.isoformat(),
            "roster": "09:00-17:00", "wrong_site": 0,
        }

    facts = pd.DataFrame([row(yesterday), row(today), row(tomorrow)])
    punches = {"__names__": {"Ada"}}
    summaries, _rows = merge_days(facts, punches, assume_until={"Ada": tomorrow})
    summary = summaries["Ada"]
    if summary["missing_days"] != 1 or summary["days_worked"] != 2:
        raise SystemExit(summary)
    punched = {"__names__": {"Ada"}, ( "Ada", today.isoformat()): {
        "in": "09:00", "out": "17:00", "place": "", "code": "",
        "in_place": "", "out_place": "", "in_code": "", "out_code": "",
    }}
    summaries, _rows = merge_days(facts, punched, assume_until={"Ada": tomorrow})
    summary = summaries["Ada"]
    if summary["days_worked"] != 2 or summary["missing_days"] != 1:
        raise SystemExit(summary)


def test_last_payment_includes_unused_leave_and_overtime():
    from payroll.core.money import annual_leave_pay, pay_detected_overtime, rest_day_pay
    if annual_leave_pay(19800, 2.39) != 1555.79:
        raise SystemExit(annual_leave_pay(19800, 2.39))
    if annual_leave_pay(20000, 14) != 9205.48:
        raise SystemExit(annual_leave_pay(20000, 14))
    if rest_day_pay(20000, 3) != 2000.0:
        raise SystemExit(rest_day_pay(20000, 3))
    if annual_leave_pay(30000, 0) != 0 or rest_day_pay(30000, 0) != 0:
        raise SystemExit("zero unused leave was paid")
    if not pay_detected_overtime("", True):
        raise SystemExit("a last payment skipped detected overtime")
    if pay_detected_overtime("exchange", True):
        raise SystemExit("time off was paid as overtime")
    if pay_detected_overtime("", False):
        raise SystemExit("a normal month paid overtime that was not chosen")
    if not pay_detected_overtime("pay", False):
        raise SystemExit("chosen overtime was skipped")
    if pay_detected_overtime("pay", True, office=True):
        raise SystemExit("office staff were paid overtime")
    from payroll.core.money import serious_late
    if serious_late("3/11 10分鐘、4/11 16分鐘、5/11 15分鐘") != [("4/11", 16)]:
        raise SystemExit(serious_late("3/11 10分鐘、4/11 16分鐘、5/11 15分鐘"))
    if serious_late("3/11 200分鐘、4/11 300分鐘", 240) != [("4/11", 300)]:
        raise SystemExit(serious_late("3/11 200分鐘、4/11 300分鐘", 240))
    from payroll.core.money import employee_mpf
    if employee_mpf(12540, "rent") != 0:
        raise SystemExit("mainland staff were charged MPF")
    if employee_mpf(12540 + 1972.60 + 500, "mpf") != round((12540 + 1972.60 + 500) * 0.05, 2):
        raise SystemExit("income column was not the MPF base")
    from payroll.pay.early import early_hold
    note = "本月離職：只計 1/11–19/11 基本薪金（19 天）。"
    if early_hold({"review": note, "approved": ""}):
        raise SystemExit(early_hold({"review": note, "approved": ""}))
    if "勤工獎" not in early_hold({"review": "10月 $300 已累積，未發放。請選擇發放或不發放。", "approved": "Y"}):
        raise SystemExit("bonus choice was ignored")
    if "缺勤" not in early_hold({"review": "", "absence_pending": "11/5", "approved": "Y"}):
        raise SystemExit("an open absence was ignored")
    note = "本月離職：只計 1/11–21/11 基本薪金；未到最後工作日的更表，先按更表計算，不當作缺卡。"
    if needs_approval({"review": note, "approved": ""}, prior=True):
        raise SystemExit(needs_approval({"review": note, "approved": ""}, prior=True))
    if not needs_approval({"review": "缺卡 1/11", "approved": ""}, prior=True):
        raise SystemExit("a real missing punch was ignored")


def test_office_slip_pdf_shows_partial_pay_and_unused_leave():
    from payroll.documents.slip_pdf import slip_content, write_office_pdf
    row = pd.Series({
        "slip_name": "Yeung Yuen Ting 楊宛婷",
        "name_en": "Yeung Yuen Ting Alice",
        "staff_id": "197-4",
        "department": "Administration 行政部",
        "position": "Admin Officer",
        "join_date": date(2023, 1, 3),
        "period": "1/11/2026-19/11/2026 (19 Days)",
        "full_salary": 19800,
        "basic_salary": 12540,
        "month_days": 30,
        "counted_days": 19,
        "leave_pay": 1555.79,
        "unused_annual_days": 2.39,
        "other_income": 1555.79,
        "mpf_employee": 704.79,
        "mpf_employer": 704.79,
        "net": 13391,
        "final_transport": 316.67,
        "final_health": 0,
        "allowance_amount": 316.67,
        "standing_transport": 500,
        "standing_health": 150,
    })
    content = slip_content(row, {"year": 2026, "month": 11})
    amounts = [item[1] for item in content["payments"]]
    if 19800 not in amounts or 12540 not in amounts or 1555.79 not in amounts:
        raise SystemExit(f"payment lines: {content['payments']}")
    notes = [item[2] for item in content["payments"]]
    if "($19,800/30*19)" not in notes or "($237,600/365*2.39)" not in notes:
        raise SystemExit(f"formulas missing: {notes}")
    if content["subtotal"] != 14095.79 or content["total"] != 13391:
        raise SystemExit(f"totals {content['subtotal']} {content['total']}")
    if content["transport_note"] != "($500/30*19)":
        raise SystemExit(content["transport_note"])
    if content["nickname"] != "Alice" or content["file_no"] != "#197- 4":
        raise SystemExit((content["nickname"], content["file_no"]))
    folder = Path(tempfile.mkdtemp())
    path = write_office_pdf(folder / "slip.pdf", row, {"year": 2026, "month": 11})
    if path.suffix != ".pdf" or not path.read_bytes().startswith(b"%PDF"):
        raise SystemExit("office slip was not a pdf")


def test_slip_keeps_the_transfer_reference():
    from payroll.documents.slip_pdf import slip_content
    content = slip_content(pd.Series({
        "slip_name": "Ada",
        "staff_id": "1-1",
        "basic_salary": 10000,
        "full_salary": 10000,
        "net": 9500,
        "mpf_employee": 500,
        "salary_reference": "NB-SAL",
        "allowance_reference": "NB-ALL",
    }), {"pay_date_override": "23 Nov 2026", "month": 11})
    if content["salary_reference"] != "NB-SAL" or content["allowance_reference"] != "NB-ALL":
        raise SystemExit(content)
    if content["pay_date"] != "23 Nov 2026":
        raise SystemExit(content["pay_date"])


def test_mainland_contract_ends_the_day_before_until_renewed():
    from payroll.staff.staff import employed_window
    info = {"year": 2026, "month": 11, "days": 30}
    record = {
        "sheet": "內地勞工", "status": "在職",
        "join_date": date(2024, 11, 28), "leave_date": None,
        "contract_end": date(2026, 11, 28),
    }
    if employed_window(record, info) != (date(2026, 11, 1), date(2026, 11, 27)):
        raise SystemExit(employed_window(record, info))
    record["contract_end"] = date(2027, 11, 28)
    if employed_window(record, info) != (date(2026, 11, 1), date(2026, 11, 30)):
        raise SystemExit(employed_window(record, info))
    record["contract_end"] = date(2026, 12, 1)
    if employed_window(record, info) != (date(2026, 11, 1), date(2026, 11, 30)):
        raise SystemExit(employed_window(record, info))
    record["contract_end"] = date(2026, 11, 1)
    if employed_window(record, info) is not None:
        raise SystemExit("an ended mainland contract was still paid")
    office = {
        "sheet": "BG & MD", "status": "在職",
        "join_date": date(2024, 1, 1), "leave_date": None,
        "contract_end": date(2026, 11, 28),
    }
    if employed_window(office, info) != (date(2026, 11, 1), date(2026, 11, 30)):
        raise SystemExit(employed_window(office, info))


def test_breakdown_is_this_month_and_shows_the_formula():
    from payroll.documents.breakdown import breakdown_lines, dates_in_month
    if dates_in_month("12/10(AM)、3/11(PM)", 11) != "3/11(PM)":
        raise SystemExit(dates_in_month("12/10(AM)、3/11(PM)", 11))
    row = pd.Series({
        "annual_dates": "12/10(AM)",
        "annual_taken": 0,
        "full_salary": 19800,
        "basic_salary": 12540,
        "month_days": 30,
        "counted_days": 19,
        "leave_pay": 1555.79,
        "unused_annual_days": 2.39,
        "late_text": "2/11 15分鐘、3/11 16分鐘",
        "salary_deduct_days": 0.5,
        "book": "admin",
    })
    text = " | ".join(breakdown_lines(row, 11, 2026))
    if "12/10" in text or "本月年假" in text or "扣薪" in text or "無薪假" in text:
        raise SystemExit(text)


def test_late_minutes_deduct_at_the_hourly_rate():
    from payroll.core.money import minute_deduction, minutes_for_pay
    from payroll.documents.breakdown import breakdown_lines
    from payroll.documents.slip_pdf import slip_content
    expected = round(19800 * (16 / 60) / (30 * 9.5), 2)
    if minute_deduction(19800, 30, 16) != expected or minute_deduction(19800, 30, 0) != 0:
        raise SystemExit(minute_deduction(19800, 30, 16))
    if minutes_for_pay("admin", 16) != 0 or minutes_for_pay("bg", 16) != 16:
        raise SystemExit((minutes_for_pay("admin", 16), minutes_for_pay("bg", 16)))
    row = pd.Series({
        "full_salary": 19800,
        "basic_salary": 19800,
        "month_days": 30,
        "salary_deduct_minutes": 16,
        "minute_deduct_amount": expected,
        "unpaid_amount": expected,
        "late_text": "3/11 16分鐘",
        "net": 19800 - expected,
        "mpf_employee": 0,
    })
    content = slip_content(row, {"year": 2026, "month": 11})
    labels = [item[0] for item in content["deductions"]]
    if labels != ["遲到 16 分鐘"] or content["deductions"][0][1] != expected:
        raise SystemExit(content["deductions"])
    if content["absent_mins"] != 16:
        raise SystemExit(content["absent_mins"])
    from payroll.documents.slip_pdf import _company_from_text, render_office_pdf
    if _company_from_text("Sample Limited有限公司Employee name") != "Sample Limited有限公司":
        raise SystemExit(_company_from_text("Sample Limited有限公司Employee name"))
    pdf = render_office_pdf(row, {"year": 2026, "month": 11, "book": "bg"})
    if not pdf.startswith(b"%PDF"):
        raise SystemExit("shop slip was not a pdf")


def test_a_forgotten_punch_is_marked_in_the_deduction_column():
    from payroll.documents.breakdown import missing_punch_marks
    from payroll.documents.slip_pdf import slip_content
    marks = missing_punch_marks("12/10下班、8/11上班、19/11下班、3/11", 11)
    if marks != ["8/11 上班缺卡", "19/11 下班缺卡", "3/11 全天缺卡"]:
        raise SystemExit(marks)
    row = pd.Series({
        "punch_missing": "8/11上班、19/11下班",
        "basic_salary": 10000,
        "net": 10000,
        "mpf_employee": 0,
    })
    content = slip_content(row, {"year": 2026, "month": 11})
    if content["punch_marks"] != ["8/11 上班缺卡", "19/11 下班缺卡"]:
        raise SystemExit(content["punch_marks"])
    if any("缺卡" in line for line in content["details"]):
        raise SystemExit(content["details"])
    if any(item[0].startswith("8/11") for item in content["deductions"]):
        raise SystemExit(content["deductions"])


def test_a_typed_water_or_electricity_charge_replaces_the_standing_one():
    from payroll.pay.payroll import chosen_charge
    if chosen_charge("", 4.3) != 4.3 or chosen_charge(None, 4.3) != 4.3:
        raise SystemExit(chosen_charge("", 4.3))
    if chosen_charge(0, 4.3) != 0 or chosen_charge(8.5, 4.3) != 8.5:
        raise SystemExit((chosen_charge(0, 4.3), chosen_charge(8.5, 4.3)))


def test_mainland_rent_is_ten_percent_after_deductions():
    from payroll.core.money import mainland_rent
    # Water and electricity are not taken off before the 10%.
    if mainland_rent(16680, 556) != round((16680 - 556) * 0.1, 2):
        raise SystemExit(mainland_rent(16680, 556))
    if mainland_rent(15012, 593.07) != round((15012 - 593.07) * 0.1, 2):
        raise SystemExit(mainland_rent(15012, 593.07))


def test_lateness_and_early_leave_are_separate_deductions():
    from payroll.core.money import split_charged_minutes
    from payroll.documents.slip_pdf import slip_content
    if split_charged_minutes(38, 18, 24) != (14, 24):
        raise SystemExit(split_charged_minutes(38, 18, 24))
    if split_charged_minutes(16, 16, 0) != (16, 0):
        raise SystemExit(split_charged_minutes(16, 16, 0))
    content = slip_content(pd.Series({
        "basic_salary": 16680,
        "full_salary": 16680,
        "month_days": 30,
        "salary_deduct_minutes": 38,
        "minute_deduct_amount": 37.07,
        "unpaid_amount": 37.07,
        "late_text": "15/11 4分鐘、19/11 14分鐘",
        "early_text": "24/11 24分鐘",
        "net": 16680 - 37.07,
        "mpf_employee": 0,
    }), {"year": 2026, "month": 11})
    labels = [item[0] for item in content["deductions"]]
    if labels != ["遲到 14 分鐘", "早退 24 分鐘"]:
        raise SystemExit(labels)
    notes = [item[2] for item in content["deductions"]]
    if notes != [
        "15/11 4分鐘、19/11 14分鐘\n($16,680/30/9.5/60*14)",
        "24/11 24分鐘\n($16,680/30/9.5/60*24)",
    ]:
        raise SystemExit(notes)
    npl = slip_content(pd.Series({
        "basic_salary": 16680,
        "full_salary": 16680,
        "month_days": 30,
        "unpaid_days": 1,
        "unpaid_amount": 556,
        "net": 16124,
        "mpf_employee": 0,
    }), {"year": 2026, "month": 11})
    if npl["deductions"][0][2] != "($16,680/30*1)":
        raise SystemExit(npl["deductions"])


def test_slip_shows_the_staff_number_and_puts_a_missing_punch_under_npl():
    from payroll.documents.slip_pdf import allowance_rows, deduction_sequence, slip_content
    order = [item[1] for item in deduction_sequence(
        [("NPL 無薪假", 556), ("遲到 38 分鐘", 37.07), ("Rent 租金", 1497.49), ("Water 水費", 4.3)],
        ["8/11 全天缺卡"],
    )]
    if order != ["NPL 無薪假", "遲到 38 分鐘", "8/11 全天缺卡", "Rent 租金", "Water 水費"]:
        raise SystemExit(order)
    content = slip_content(pd.Series({
        "employee_no": "ESL004",
        "slip_name": "Tu",
        "basic_salary": 10000,
        "net": 10000,
        "mpf_employee": 0,
        "final_health": 0,
        "final_transport": 0,
        "allowance_amount": 0,
    }), {"year": 2026, "month": 11})
    if content["employee_no"] != "ESL004":
        raise SystemExit(content["employee_no"])
    if allowance_rows(content):
        raise SystemExit(allowance_rows(content))


def test_breakdown_lists_rest_days_and_statutory_holidays():
    from payroll.core.holidays import holiday_dates
    from payroll.documents.breakdown import breakdown_lines
    if holiday_dates(2026, 12, "bg") != "25/12、26/12":
        raise SystemExit(holiday_dates(2026, 12, "bg"))
    if holiday_dates(2026, 10, "admin") != "1/10、19/10":
        raise SystemExit(holiday_dates(2026, 10, "admin"))
    from payroll.documents.slip_pdf import slip_content
    row = pd.Series({
        "book": "bg", "taken_dates": "12/10、2/11、8/11", "basic_salary": 1000, "net": 1000,
        "opening_rest": 2,
    })
    content = slip_content(row, {"year": 2026, "month": 11})
    if content["rest_taken"] != "2/11、8/11":
        raise SystemExit(content["rest_taken"])
    if content["opening_rest"] != "2":
        raise SystemExit(content["opening_rest"])
    empty = slip_content(pd.Series({"book": "bg", "basic_salary": 1, "net": 1, "taken_rest": 0}), {"year": 2026, "month": 11})
    if empty["rest_taken"] != "":
        raise SystemExit(empty["rest_taken"])
    from payroll.documents.slip_pdf import blank_rest_note, rest_taken_blank
    if not rest_taken_blank(pd.Series({"taken_rest": 0, "taken_dates": ""})):
        raise SystemExit("a zero rest day was not left blank")
    note = blank_rest_note(pd.DataFrame([
        {"pay_this": True, "taken_rest": 0, "taken_dates": "", "slip_name": "甲"},
        {"pay_this": True, "taken_rest": 2, "taken_dates": "2/11", "slip_name": "乙"},
    ]))
    if note != "沒有放假，糧單上的「已放假」留空：甲。":
        raise SystemExit(note)
    if content["holiday_dates"] != "無":
        raise SystemExit(content["holiday_dates"])
    december = slip_content(
        pd.Series({"book": "bg", "basic_salary": 1, "net": 1, "rest_entitlement": 4}),
        {"year": 2026, "month": 12},
    )
    if december["rest_month"] != "4" or december["holiday_dates"] != "25/12、26/12":
        raise SystemExit((december["rest_month"], december["holiday_dates"]))


def test_editing_an_issued_slip_updates_the_amount_and_does_not_add_another_pay():
    from payroll.core.config import scratch_dir
    from payroll.core.excel_io import save_excel
    from payroll.pay.early import COLUMNS, load_early, revise_issued_net
    folder = scratch_dir("early-revise")
    system = folder / "system"
    system.mkdir()
    info = {"system": system}
    frame = pd.DataFrame([{
        "employee_no": "ESL004",
        "staff_id": "243-13",
        "name": "Tu",
        "kind": "full",
        "book": "bg",
        "leave_date": "2026-11-28",
        "pay_date": "27 Nov 2026",
        "net": 100,
        "slip": "slip.pdf",
        "time": "",
        "user": "",
    }])
    save_excel(system / "early_paid.xlsx", frame.reindex(columns=COLUMNS))
    revise_issued_net(info, "ESL004", 80)
    saved = load_early(info)
    if len(saved) != 1 or float(saved.iloc[0]["net"]) != 80:
        raise SystemExit(saved.to_dict("records"))


def test_a_compiled_slip_stays_on_the_leaver_list():
    from payroll.core.config import scratch_dir
    from payroll.core.excel_io import save_excel
    from payroll.pay.early import COLUMNS, issued_people
    folder = scratch_dir("early-list")
    system = folder / "system"
    system.mkdir()
    frame = pd.DataFrame([{
        "employee_no": "ESL004",
        "staff_id": "243-13",
        "name": "Tu",
        "kind": "full",
        "book": "bg",
        "leave_date": "2026-11-28",
        "pay_date": "27 Nov 2026",
        "net": 1,
        "slip": "slip.docx",
        "time": "",
        "user": "",
    }])
    save_excel(system / "early_paid.xlsx", frame.reindex(columns=COLUMNS))
    people = issued_people({"system": system})
    if len(people) != 1 or people[0]["employee_no"] != "ESL004":
        raise SystemExit(people)
    if people[0]["leave_date"] != date(2026, 11, 28) or people[0]["name"] != "Tu":
        raise SystemExit(people)


def test_salary_sheet_leaves_out_people_paid_early():
    from payroll.core.config import scratch_dir
    from payroll.core.excel_io import save_excel
    from payroll.pay.early import COLUMNS, without_paid_early
    folder = scratch_dir("early-sheet")
    system = folder / "system"
    system.mkdir()
    rows = pd.DataFrame([
        {"employee_no": "ESL010", "slip_name": "Ann"},
        {"employee_no": "ESL011", "slip_name": "Ben"},
        {"employee_no": "ESL012", "slip_name": "Cy"},
    ])
    table = pd.DataFrame([
        {"employee_no": "ESL010", "staff_id": "243-30"},
        {"employee_no": "ESL011", "staff_id": "243-31"},
        {"employee_no": "ESL012", "staff_id": "243-32"},
    ])
    kept, names = without_paid_early(rows, table, {"system": system})
    if len(kept) != 3 or names:
        raise SystemExit((kept, names))
    save_excel(system / "early_paid.xlsx", pd.DataFrame([
        {"employee_no": "ESL010", "staff_id": "", "name": "Ann", "kind": "full", "book": "bg"},
        {"employee_no": "", "staff_id": "243-32", "name": "Cy", "kind": "full", "book": "bg"},
    ]).reindex(columns=COLUMNS))
    kept, names = without_paid_early(rows, table, {"system": system})
    if list(kept["employee_no"]) != ["ESL011"] or names != ["Ann", "Cy"]:
        raise SystemExit((kept, names))


def test_a_later_contract_does_not_pay_the_gap_month():
    import os
    from payroll.core.config import scratch_dir
    from payroll.staff.contracts import apply_renewal, clear_contract_cache
    from payroll.staff.staff import employed_window
    home = scratch_dir("contract-gap")
    os.environ["PAYROLL_HOME"] = str(home)
    clear_contract_cache()
    try:
        record = {
            "sheet": "內地勞工", "status": "在職", "employee_no": "E001",
            "join_date": date(2024, 11, 28), "leave_date": None,
            "contract_end": date(2026, 11, 28),
        }
        november = {"year": 2026, "month": 11, "days": 30}
        december = {"year": 2026, "month": 12, "days": 31}
        january = {"year": 2027, "month": 1, "days": 31}
        if employed_window(record, december) is not None:
            raise SystemExit("十二月在續約前已被出糧")
        apply_renewal("E001", date(2024, 11, 28), date(2026, 11, 28), date(2027, 1, 1), date(2028, 1, 1))
        record["contract_end"] = date(2028, 1, 1)
        if employed_window(record, november) != (date(2026, 11, 1), date(2026, 11, 27)):
            raise SystemExit(employed_window(record, november))
        if employed_window(record, december) is not None:
            raise SystemExit("中間的月份被出糧")
        if employed_window(record, january) != (date(2027, 1, 1), date(2027, 1, 31)):
            raise SystemExit(employed_window(record, january))
    finally:
        os.environ.pop("PAYROLL_HOME", None)
        clear_contract_cache()


def test_someone_outside_monthly_pay_is_not_a_new_joiner():
    import os
    import pandas as pd
    from payroll.core.config import scratch_dir
    from payroll.core.settings import frozen_status, load, no_monthly_pay
    home = scratch_dir("no-monthly")
    (home / "company.toml").write_text(
        "[people.frozen_status]\nE009 = \"hold\"\n",
        encoding="utf-8",
    )
    os.environ["PAYROLL_COMPANY"] = str(home / "company.toml")
    load.cache_clear()
    try:
        if no_monthly_pay() != {"E009"} or frozen_status().get("E009") != "hold":
            raise SystemExit((no_monthly_pay(), frozen_status()))
        from app.state import new_joiners
        staff = pd.DataFrame([
            {"employee_no": "E009", "active": True, "part_time": False, "status": "在職", "leave_date": None},
            {"employee_no": "E010", "active": True, "part_time": False, "status": "在職", "leave_date": None},
        ])
        found = [_text_no(row.employee_no) for row in new_joiners(staff, pd.DataFrame(columns=["employee_no"]))]
        if found != ["E010"]:
            raise SystemExit(found)
    finally:
        os.environ.pop("PAYROLL_COMPANY", None)
        load.cache_clear()


def _text_no(value):
    return str(value).strip()


def test_unmatched_name_shows_its_roster_and_can_be_ignored():
    import pandas as pd
    from app.views.names import name_sources, where_found
    from payroll.attendance.matching import unmatched_names
    days = pd.DataFrame([
        {"Name": "甲", "Chosen shop": "S1"},
        {"Name": "甲", "Chosen shop": "S2"},
        {"Name": "乙", "Chosen shop": ""},
    ])
    punches = {("丙", "2026-11-02"): {"in_place": "中環", "place": "中環"}}
    roster, daka = name_sources(days, punches)
    roster["甲"] = {"生產", "零售"}
    if where_found("甲", roster, daka) != "更表：生產、零售":
        raise SystemExit(where_found("甲", roster, daka))
    if where_found("丙", roster, daka) != "DAKA：中環":
        raise SystemExit(where_found("丙", roster, daka))
    roster_left, daka_left = unmatched_names(["甲", "乙"], ["丙"], {}, aliases={"乙": "已離職"})
    if roster_left != ["甲"] or daka_left != ["丙"]:
        raise SystemExit((roster_left, daka_left))


def test_name_match_includes_people_who_left_this_month():
    import pandas as pd
    from app.views.names import _people
    staff = pd.DataFrame([
        {"employee_no": "E001", "status": "在職", "name_zh": "甲", "name_en": "", "leave_date": None},
        {"employee_no": "E002", "status": "已離職", "name_zh": "乙", "name_en": "", "leave_date": date(2026, 11, 21)},
        {"employee_no": "E003", "status": "已離職", "name_zh": "丙", "name_en": "", "leave_date": date(2026, 10, 31)},
    ])
    labels = [label for _number, label in _people(staff, {"year": 2026, "month": 11, "days": 30})]
    if not any(label.startswith("E001") for label in labels):
        raise SystemExit(labels)
    if not any("E002" in label and "本月離職" in label for label in labels):
        raise SystemExit(labels)
    if any("E003" in label for label in labels):
        raise SystemExit(labels)


def test_review_does_not_wait_only_because_the_draft_is_absent():
    import os
    from payroll.core.config import scratch_dir
    from app.state import step_status
    home = scratch_dir("review-status")
    os.environ["PAYROLL_HOME"] = str(home)
    os.environ["PAYROLL_COMPANY"] = str(home / "company.toml")
    (home / "company.toml").write_text("[people]\nno_monthly_pay = []\n", encoding="utf-8")
    from payroll.core.settings import load
    load.cache_clear()
    system = home / "_system"
    system.mkdir()
    daka = home / "daka.csv"
    facts = system / "daily_facts.xlsx"
    daka.write_text("a", encoding="utf-8")
    facts.write_text("b", encoding="utf-8")
    os.utime(facts, None)
    info = {"key": "2026-11", "year": 2026, "month": 11, "days": 30, "daka": daka, "system": system}
    staff = pd.DataFrame(columns=["employee_no", "active", "part_time", "status", "leave_date"])
    table = pd.DataFrame(columns=["employee_no"])
    try:
        status = step_status(info, None, staff, table)
        if status["joiners"] != "done" or status["problems"] != "todo" or status["problems_reason"] != "draft":
            raise SystemExit(status)
        if status["pay"] != "todo" or status["pay_reason"] != "":
            raise SystemExit(status)
        os.utime(daka, None)
        waiting = step_status(info, None, staff, table)
        if waiting["pay"] != "wait" or waiting["pay_reason"] != "daka":
            raise SystemExit(waiting)
    finally:
        os.environ.pop("PAYROLL_HOME", None)
        os.environ.pop("PAYROLL_COMPANY", None)
        load.cache_clear()


def test_a_typed_bonus_is_paid_once_on_the_last_slip():
    from payroll.pay.payroll import final_bonus_paid
    from payroll.documents.slip_pdf import slip_content
    if final_bonus_paid(True, False, 300, "skip", 500, 500, True) != 500:
        raise SystemExit("a typed bonus was dropped")
    if final_bonus_paid(True, False, 300, "pay", 500, 500, True) != 800:
        raise SystemExit("the saved quarter bonus was dropped")
    if final_bonus_paid(True, True, 300, "pay", 500, 500, True) != 800:
        raise SystemExit("the typed bonus was added twice")
    if final_bonus_paid(False, True, 2000, "", 1000, 0, False) != 3000:
        raise SystemExit("a normal quarter payout changed")
    if final_bonus_paid(False, False, 0, "", 0, 400, False) != 0:
        raise SystemExit("a bonus was paid to someone still employed")
    if final_bonus_paid(False, False, 0, "", 0, 400, True) != 400:
        raise SystemExit("a full-month leaver lost the typed bonus")
    content = slip_content(pd.Series({
        "bonus_paid": 800, "bonus_override": 500, "manual_delta": 0,
        "basic_salary": 1000, "full_salary": 1000, "net": 1800, "mpf_employee": 0,
    }), {"year": 2026, "month": 11})
    labels = [item[0] for item in content["payments"]]
    if "獎金" not in labels or "其他調整" in labels:
        raise SystemExit(content["payments"])
    amounts = {item[0]: item[1] for item in content["payments"]}
    if amounts["獎金"] != 500 or amounts.get("Attendance bonus 勤工獎") != 300:
        raise SystemExit(amounts)


def test_chosen_last_day_ends_the_pay_window():
    from payroll.pay.payroll import _window_until
    info = {"year": 2026, "month": 11, "days": 30}
    record = {"join_date": date(2020, 1, 1), "leave_date": None, "status": "在職"}
    window = _window_until(record, info, date(2026, 11, 21))
    if window != (date(2026, 11, 1), date(2026, 11, 21)):
        raise SystemExit(window)


def test_leaving_on_the_last_day_of_the_month_is_a_last_payment():
    from payroll.pay.payroll import _leaves_in
    month = (date(2026, 11, 1), date(2026, 11, 30))
    on_last_day = {"join_date": date(2020, 1, 1), "leave_date": date(2026, 11, 30), "status": "已離職"}
    if not _leaves_in(month, on_last_day, None, False):
        raise SystemExit("a 30/11 last day was not treated as leaving")
    if not _leaves_in(month, {"leave_date": None}, date(2026, 11, 30), False):
        raise SystemExit("a chosen 30/11 last day was not treated as leaving")
    next_month = {"join_date": date(2026, 11, 10), "leave_date": date(2026, 12, 15), "status": "在職"}
    if _leaves_in((date(2026, 11, 10), date(2026, 11, 30)), next_month, None, False):
        raise SystemExit("a joiner leaving next month was paid out this month")
    if _leaves_in(month, {"leave_date": None}, None, False):
        raise SystemExit("someone staying was treated as leaving")


def test_unused_rest_days_are_paid_on_the_last_slip_from_november():
    from payroll.core.money import annual_leave_pay, rest_day_pay, rest_payout_applies
    from payroll.documents.slip_pdf import slip_content
    if rest_payout_applies({"year": 2026, "month": 10}) or not rest_payout_applies({"year": 2026, "month": 11}):
        raise SystemExit("unused rest days must be paid from November 2026 only")
    amount = rest_day_pay(20000, 3)
    if amount != 2000.0:
        raise SystemExit(amount)
    leave_amount = annual_leave_pay(20000, 14)
    if leave_amount != 9205.48:
        raise SystemExit(leave_amount)
    row = pd.Series({
        "book": "bg", "slip_name": "陳大文", "staff_id": "243-90", "basic_salary": 20000, "full_salary": 20000,
        "month_days": 31, "leave_pay": leave_amount, "unused_annual_days": 14,
        "rest_pay": amount, "rest_pay_days": 3, "other_income": leave_amount + amount + 100,
        "net": 20000 + leave_amount + amount + 100, "mpf_employee": 0, "scheme": "none",
    })
    payments = slip_content(row, {"key": "2026-12", "year": 2026, "month": 12, "book": "bg"})["payments"]
    al = [item for item in payments if item[0] == "Unused Annual Leave 未使用年假"]
    if not al or al[0][1] != leave_amount or al[0][2] != "($240,000/365*14)":
        raise SystemExit(payments)
    rest = [item for item in payments if item[0] == "Unused Rest Day 未使用例假"]
    if not rest or rest[0][1] != amount or rest[0][2] != "($20,000/30*3)":
        raise SystemExit(payments)
    other = [item for item in payments if item[0] == "其他收入"]
    if not other or abs(other[0][1] - 100) > 0.01:
        raise SystemExit(payments)


def test_local_mpf_is_five_percent_of_subtotal_from_november():
    import os

    from payroll.attendance.days import empty_summary
    from payroll.core.config import scratch_dir
    from payroll.pay.pricing import blank_adjustment, price_person

    home = scratch_dir("local-mpf-subtotal")
    info = {
        "key": "2026-11", "year": 2026, "month": 11, "days": 30, "book": "bg",
        "period_text": "1/11/2026-30/11/2026",
        "output": home, "system": home, "adjustments": home / "adjustments.xlsx",
    }
    person = pd.Series({
        "employee_no": "B500", "staff_id": "243-50", "slip_name": "陳大文", "roster_name": "陳大文",
        "basic_salary": 20000, "scheme": "mpf", "rent_rate": 0, "rent_base": "basic",
        "water": 0, "electricity": 0, "bonus_eligible": 0, "rest_days_month": 6,
        "allowance_desc": "", "allowance_amount": 0, "transport_amount": 0, "health_amount": 0,
        "allowance_note": "", "allowance_section": "",
    })
    record = {"employee_no": "B500", "join_date": date(2024, 1, 1), "leave_date": None, "status": "在職", "sheet": "BG"}
    adj_dict = blank_adjustment(person)
    adj_dict.update({
        "unpaid_days": 1, "taken_rest": 6, "other_income": 500,
        "ot_choice": "pay", "ot_hours_paid": 2, "manual_delta": 100,
    })
    adj = pd.Series(adj_dict)
    old_home = os.environ.get("PAYROLL_HOME")
    os.environ["PAYROLL_HOME"] = str(home)
    try:
        row, _name = price_person(
            info, "bg", person, {"B500": record}, pd.DataFrame(), {"243-50": adj},
            {"陳大文": empty_summary()}, 30, set(), set(), set(), set(),
        )
    finally:
        if old_home is None:
            os.environ.pop("PAYROLL_HOME", None)
        else:
            os.environ["PAYROLL_HOME"] = old_home
    expected_unpaid = round(20000 / 30, 2)
    expected_ot = round(20000 * 2 / (30 * 9.5), 2)
    expected_subtotal = round(20000 + 500 + expected_ot + 100 - expected_unpaid, 2)
    expected_mpf = round(expected_subtotal * 0.05, 2)
    expected_net = round(expected_subtotal - expected_mpf, 2)
    if (row["subtotal"], row["mpf_employee"], row["mpf_employer"], row["net"]) != (
        expected_subtotal, expected_mpf, expected_mpf, expected_net,
    ):
        raise SystemExit((
            (row["subtotal"], row["mpf_employee"], row["mpf_employer"], row["net"]),
            (expected_subtotal, expected_mpf, expected_mpf, expected_net),
        ))


def test_hk_mpf_contribution_holiday_and_60_day_rule():
    import os

    from payroll.attendance.days import empty_summary
    from payroll.core.config import scratch_dir
    from payroll.core.money import employee_mpf, employee_mpf_exempt, employer_mpf, short_employment_mpf_exempt
    from payroll.pay.pricing import blank_adjustment, price_person

    # Official MPFA calendar examples
    if not employee_mpf_exempt(date(2026, 11, 2), date(2026, 11, 1)):
        raise SystemExit("Nov 2 joiner must be exempt in Nov")
    if not employee_mpf_exempt(date(2026, 11, 2), date(2026, 12, 1)):
        raise SystemExit("Nov 2 joiner day 30 is Dec 1, so Dec is an incomplete period and still exempt")
    if employee_mpf_exempt(date(2026, 11, 2), date(2027, 1, 1)):
        raise SystemExit("Nov 2 joiner must start employee MPF in Jan")
    if not employee_mpf_exempt(date(2026, 11, 1), date(2026, 11, 1)):
        raise SystemExit("Nov 1 joiner must be exempt in Nov")
    if employee_mpf_exempt(date(2026, 11, 1), date(2026, 12, 1)):
        raise SystemExit("Nov 1 joiner day 30 is Nov 30, so Dec is a complete month and not exempt")
    if not employee_mpf_exempt(date(2026, 1, 16), date(2026, 2, 1)) or employee_mpf_exempt(date(2026, 1, 16), date(2026, 3, 1)):
        raise SystemExit("Jan 16 joiner must be exempt in Feb and start in Mar")
    if not short_employment_mpf_exempt(date(2026, 11, 18), date(2026, 11, 21)):
        raise SystemExit("4-day employment must be exempt under 60-day rule")
    if short_employment_mpf_exempt(date(2026, 11, 1), date(2026, 12, 30)):
        raise SystemExit("60-day employment must not be exempt")
    if employee_mpf(6000, "mpf") != 0.0 or employer_mpf(6000, "mpf") != 300.0:
        raise SystemExit("under $7,100: employee MPF is 0, employer MPF is 5%")
    if employee_mpf(35000, "mpf") != 1500.0 or employer_mpf(35000, "mpf") != 1500.0:
        raise SystemExit("over $30,000: both employee and employer MPF cap at $1,500")

    home = scratch_dir("hk-mpf-holiday")
    info = {
        "key": "2026-11", "year": 2026, "month": 11, "days": 30, "book": "bg",
        "period_text": "1/11/2026-30/11/2026",
        "output": home, "system": home, "adjustments": home / "adjustments.xlsx",
    }
    person = pd.Series({
        "employee_no": "B501", "staff_id": "243-51", "slip_name": "新入職", "roster_name": "新入職",
        "basic_salary": 15000, "scheme": "mpf", "rent_rate": 0, "rent_base": "basic",
        "water": 0, "electricity": 0, "bonus_eligible": 0, "rest_days_month": 6,
        "allowance_desc": "", "allowance_amount": 0, "transport_amount": 0, "health_amount": 0,
        "allowance_note": "", "allowance_section": "",
    })
    record = {"employee_no": "B501", "join_date": date(2026, 11, 2), "leave_date": None, "status": "在職", "sheet": "BG"}
    adj = pd.Series(blank_adjustment(person))
    old_home = os.environ.get("PAYROLL_HOME")
    os.environ["PAYROLL_HOME"] = str(home)
    try:
        row, _ = price_person(
            info, "bg", person, {"B501": record}, pd.DataFrame(), {"243-51": adj},
            {"新入職": empty_summary()}, 30, set(), set(), set(), set(),
        )
        short_rec = dict(record, leave_date=date(2026, 11, 20))
        short_row, _ = price_person(
            info, "bg", person, {"B501": short_rec}, pd.DataFrame(), {"243-51": adj},
            {"新入職": empty_summary()}, 30, set(), set(), set(), set(),
        )
    finally:
        if old_home is None:
            os.environ.pop("PAYROLL_HOME", None)
        else:
            os.environ["PAYROLL_HOME"] = old_home
    if row["basic_salary"] != 14500.0 or row["mpf_employee"] != 0.0 or row["mpf_employer"] != 725.0 or row["net"] != 14500.0:
        raise SystemExit((row["basic_salary"], row["mpf_employee"], row["mpf_employer"], row["net"]))
    if row["rest_entitlement"] != 5.0:
        raise SystemExit(f"29 employed days should grant floor(29/5)=5 rest days: {row['rest_entitlement']}")
    if short_row["mpf_employee"] != 0.0 or short_row["mpf_employer"] != 0.0:
        raise SystemExit((short_row["mpf_employee"], short_row["mpf_employer"]))


def test_opening_ot_hours_cover_late_and_carry_forward():
    import os

    from payroll.attendance.days import empty_summary
    from payroll.core.config import scratch_dir
    from payroll.documents.slip_model import _cover_outcome
    from payroll.pay.draft import write_closing
    from payroll.pay.pricing import blank_adjustment, price_person

    home = scratch_dir("ot-carry-forward")
    info = {
        "key": "2026-11", "year": 2026, "month": 11, "days": 30, "book": "bg",
        "period_text": "1/11/2026-30/11/2026",
        "output": home, "system": home, "adjustments": home / "adjustments.xlsx",
    }
    person = pd.Series({
        "employee_no": "R500", "staff_id": "243-52", "slip_name": "補鐘測試", "roster_name": "補鐘測試",
        "basic_salary": 17200, "scheme": "mpf", "rent_rate": 0, "rent_base": "basic",
        "water": 0, "electricity": 0, "bonus_eligible": 0, "rest_days_month": 6,
        "allowance_desc": "", "allowance_amount": 0, "transport_amount": 0, "health_amount": 0,
        "allowance_note": "", "allowance_section": "",
    })
    record = {"employee_no": "R500", "join_date": date(2024, 1, 1), "leave_date": None, "status": "在職", "sheet": "BG"}
    opening = pd.DataFrame([{
        "staff_id": "243-52", "employee_no": "R500", "opening_rest": 1,
        "opening_ot_hours": 4.0, "al_1_label": "", "al_1_opening": 0,
    }])
    detected = empty_summary()
    detected.update({
        "ot_hours": 5.0,
        "ot_dates": [("10/11", 0.5, "09:00", "19:00"), ("18/11", 4.5, "09:00", "23:00")],
        "late_mins": 90,
        "late_text": "25/11 90分鐘",
        "late_dates": "25/11 90分鐘",
        "early_mins": 270,
        "early_text": "1/11 270分鐘",
        "early_dates": "1/11 270分鐘",
    })
    adj_dict = blank_adjustment(person)
    adj_dict.update({"cctv_late": "25/11:c", "cctv_early": "1/11:c", "taken_rest": 6})
    adj = pd.Series(adj_dict)
    old_home = os.environ.get("PAYROLL_HOME")
    os.environ["PAYROLL_HOME"] = str(home)
    try:
        row, _ = price_person(
            info, "bg", person, {"R500": record}, opening, {"243-52": adj},
            {"補鐘測試": detected}, 30, set(), set(), set(), set(),
        )
        close_path = write_closing(info, pd.DataFrame([row]))
        closed = pd.read_excel(close_path)
    finally:
        if old_home is None:
            os.environ.pop("PAYROLL_HOME", None)
        else:
            os.environ["PAYROLL_HOME"] = old_home
    # 4h opening + 5h this month = 9h (540 min) covers 360 min (6h) -> 0 deduction, 3h left
    if row["unpaid_amount"] != 0.0 or row["opening_ot_hours"] != 4.0 or row["closing_ot_hours"] != 3.0:
        raise SystemExit((row["unpaid_amount"], row["opening_ot_hours"], row["closing_ot_hours"]))
    if not str(row["ot_suggest"]).startswith("OT (Hours): 4 + 5 – 6 = 3"):
        raise SystemExit(row["ot_suggest"])
    if float(closed.iloc[0]["opening_ot_hours"]) != 3.0:
        raise SystemExit(closed.to_dict("records"))
    slip_cover = _cover_outcome(pd.Series(row))
    if not slip_cover or slip_cover["short"] or slip_cover["remaining"] != 180:
        raise SystemExit(slip_cover)


def test_mainland_staff_keep_four_rest_days_after_sick_leave():
    import os

    from payroll.attendance.days import empty_summary
    from payroll.core.config import scratch_dir
    from payroll.pay.pricing import blank_adjustment, price_person

    home = scratch_dir("mainland-sick-rest")
    info = {
        "key": "2026-11", "year": 2026, "month": 11, "days": 30, "book": "bg",
        "period_text": "1/11/2026-30/11/2026",
        "output": home, "system": home, "adjustments": home / "adjustments.xlsx",
    }
    person = pd.Series({
        "employee_no": "M500", "staff_id": "243-55", "slip_name": "內地測試", "roster_name": "內地測試",
        "basic_salary": 15609, "scheme": "rent", "rent_rate": 0.1, "rent_base": "after_unpaid",
        "water": 0, "electricity": 0, "bonus_eligible": 0, "rest_days_month": 4,
        "allowance_desc": "", "allowance_amount": 0, "transport_amount": 0, "health_amount": 0,
        "allowance_note": "", "allowance_section": "",
    })
    record = {"employee_no": "M500", "join_date": date(2025, 7, 29), "leave_date": None, "status": "在職", "sheet": "內地勞工"}
    opening = pd.DataFrame([{
        "staff_id": "243-55", "employee_no": "M500", "opening_rest": 0, "had_sick": 1,
        "al_1_label": "第2年合約未使用年假:", "al_1_opening": 4.0,
    }])
    adj = pd.Series(blank_adjustment(person))
    old_home = os.environ.get("PAYROLL_HOME")
    os.environ["PAYROLL_HOME"] = str(home)
    try:
        row, _ = price_person(
            info, "bg", person, {"M500": record}, opening, {"243-55": adj},
            {"內地測試": empty_summary()}, 30, set(), set(), set(), set(),
        )
    finally:
        if old_home is None:
            os.environ.pop("PAYROLL_HOME", None)
        else:
            os.environ["PAYROLL_HOME"] = old_home
    if row["rest_entitlement"] != 4.0 or "本月休假少一天" in str(row["review"]):
        raise SystemExit((row["rest_entitlement"], row["review"]))


def test_covered_early_leave_keeps_bonus_and_small_lates_show_on_slip():
    import os

    from payroll.attendance.days import empty_summary
    from payroll.core.config import scratch_dir
    from payroll.documents.breakdown import day_marks
    from payroll.pay.pricing import blank_adjustment, price_person

    home = scratch_dir("bonus-cover-and-small-late")
    info = {
        "key": "2026-11", "year": 2026, "month": 11, "days": 30, "book": "bg",
        "period_text": "1/11/2026-30/11/2026",
        "output": home, "system": home, "adjustments": home / "adjustments.xlsx",
    }
    person = pd.Series({
        "employee_no": "R501", "staff_id": "243-56", "slip_name": "勤工測試", "roster_name": "勤工測試",
        "basic_salary": 19800, "scheme": "mpf", "rent_rate": 0, "rent_base": "basic",
        "water": 0, "electricity": 0, "bonus_eligible": 1, "rest_days_month": 6,
        "allowance_desc": "", "allowance_amount": 0, "transport_amount": 0, "health_amount": 0,
        "allowance_note": "", "allowance_section": "",
    })
    record = {"employee_no": "R501", "join_date": date(2024, 1, 1), "leave_date": None, "status": "在職", "sheet": "BG"}
    opening = pd.DataFrame([{
        "staff_id": "243-56", "employee_no": "R501", "opening_rest": 0,
        "opening_ot_hours": 4.0, "al_1_label": "", "al_1_opening": 0,
    }])
    detected = empty_summary()
    detected.update({
        "ot_hours": 5.0,
        "ot_dates": [("18/11", 5.0, "09:00", "23:30")],
        "late_mins": 2,
        "late_text": "11/11 1分鐘、17/11 1分鐘",
        "late_dates": "11/11 1分鐘、17/11 1分鐘",
        "early_mins": 58,
        "early_text": "2/11 58分鐘",
        "early_dates": "2/11 58分鐘",
    })
    adj_dict = blank_adjustment(person)
    adj_dict.update({"cctv_early": "2/11:c", "taken_rest": 6})
    adj = pd.Series(adj_dict)
    old_home = os.environ.get("PAYROLL_HOME")
    os.environ["PAYROLL_HOME"] = str(home)
    try:
        row, _ = price_person(
            info, "bg", person, {"R501": record}, opening, {"243-56": adj},
            {"勤工測試": detected}, 30, set(), set(), set(), set(),
        )
    finally:
        if old_home is None:
            os.environ.pop("PAYROLL_HOME", None)
        else:
            os.environ["PAYROLL_HOME"] = old_home
    if row["bonus"] != 1000.0 or row["unpaid_amount"] != 0.0:
        raise SystemExit((row["bonus"], row["unpaid_amount"], row["review"]))
    if row["late_buffer_text"] != "11/11 1分鐘、17/11 1分鐘":
        raise SystemExit(row["late_buffer_text"])
    marks = day_marks(pd.Series(row), 11, deducted=False)
    if "11/11 遲到1分鐘" not in marks or "17/11 遲到1分鐘" not in marks:
        raise SystemExit(marks)


def main():
    test_covered_early_leave_keeps_bonus_and_small_lates_show_on_slip()
    test_mainland_staff_keep_four_rest_days_after_sick_leave()
    test_opening_ot_hours_cover_late_and_carry_forward()
    test_hk_mpf_contribution_holiday_and_60_day_rule()
    test_local_mpf_is_five_percent_of_subtotal_from_november()
    test_unused_rest_days_are_paid_on_the_last_slip_from_november()
    test_leave_date_must_fall_in_this_month()
    test_approval_blocks_early_pay()
    test_month_end_skips_someone_already_paid()
    test_pay_date_override_does_not_read_the_month_file()
    test_part_time_hours_stop_on_the_leave_date()
    test_employee_mpf_uses_the_leave_date()
    test_record_is_kept_and_a_second_pay_is_refused()
    test_recorded_part_time_is_left_out_of_the_summary()
    test_future_shifts_are_counted_before_the_last_day()
    test_last_payment_includes_unused_leave_and_overtime()
    test_office_slip_pdf_shows_partial_pay_and_unused_leave()
    test_breakdown_is_this_month_and_shows_the_formula()
    test_mainland_contract_ends_the_day_before_until_renewed()
    test_a_later_contract_does_not_pay_the_gap_month()
    test_someone_outside_monthly_pay_is_not_a_new_joiner()
    test_unmatched_name_shows_its_roster_and_can_be_ignored()
    test_name_match_includes_people_who_left_this_month()
    test_review_does_not_wait_only_because_the_draft_is_absent()
    test_slip_keeps_the_transfer_reference()
    test_late_minutes_deduct_at_the_hourly_rate()
    test_a_forgotten_punch_is_marked_in_the_deduction_column()
    test_a_typed_water_or_electricity_charge_replaces_the_standing_one()
    test_mainland_rent_is_ten_percent_after_deductions()
    test_lateness_and_early_leave_are_separate_deductions()
    test_slip_shows_the_staff_number_and_puts_a_missing_punch_under_npl()
    test_breakdown_lists_rest_days_and_statutory_holidays()
    test_editing_an_issued_slip_updates_the_amount_and_does_not_add_another_pay()
    test_a_compiled_slip_stays_on_the_leaver_list()
    test_salary_sheet_leaves_out_people_paid_early()
    test_a_typed_bonus_is_paid_once_on_the_last_slip()
    test_chosen_last_day_ends_the_pay_window()
    test_leaving_on_the_last_day_of_the_month_is_a_last_payment()
    print("early pay checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
