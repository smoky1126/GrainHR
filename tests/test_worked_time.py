"""A roster day with no punches can be confirmed as normal hours, or as late and early minutes."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pandas as pd

from payroll.pay.payroll import charge_worked, parse_worked_time, update_worked_time


def test_minutes_are_charged_and_a_normal_day_is_not():
    from payroll.documents.breakdown import day_marks

    absence = {"18/11": "worked", "19/11": "worked", "20/11": "unpaid"}
    text = "18/11:normal、19/11:30/15、20/11:40/10"
    if parse_worked_time(text)["18/11"] != (0, 0):
        raise SystemExit(parse_worked_time(text))
    late, early, worst = charge_worked(True, absence, text, [], [], 0)
    if late != [("19/11", 30)] or early != [("19/11", 15)] or worst != 30:
        raise SystemExit((late, early, worst))
    kept = charge_worked(False, {"19/11": "worked"}, "19/11:30/15", [("2/11", 5)], [], 5)
    if kept != ([("2/11", 5)], [], 5):
        raise SystemExit(kept)
    row = pd.Series({
        "book": "bg",
        "missing_text": "21/11",
        "late_deduct_text": "19/11 30分鐘",
        "early_deduct_text": "19/11 15分鐘",
        "early_text": "",
        "salary_deduct_minutes": 0,
    })
    marks = day_marks(row, 11)
    if marks != ["19/11 遲到30分鐘，早退15分鐘", "21/11 全天缺卡"]:
        raise SystemExit(marks)
    if "18/11" in " ".join(marks):
        raise SystemExit(marks)
    from payroll.pay.payroll import worked_hour_summary
    hours = worked_hour_summary(absence, text)
    if hours != "18/11 9.5小時、19/11 8.75小時":
        raise SystemExit(hours)
    leaver = row.copy()
    leaver["hours_only"] = "Y"
    leaver["worked_hours"] = "18/11 9.5小時"
    leaver["late_deduct_text"] = ""
    leaver["early_deduct_text"] = ""
    leaver["missing_text"] = ""
    if day_marks(leaver, 11) != ["18/11 9.5小時"]:
        raise SystemExit(day_marks(leaver, 11))


def test_a_partial_save_keeps_earlier_days():
    text = update_worked_time("2/11:normal、20/11:5/0", {"18/11": "normal", "20/11": ""})
    if text != "2/11:normal、18/11:normal":
        raise SystemExit(text)


def test_the_form_saves_normal_minutes_or_leave_and_skips_a_blank_day():
    from streamlit.testing.v1 import AppTest

    def script():
        import pandas as pd
        import streamlit as st

        import payroll.pay.review as review
        from app.views.absence import editor

        row = pd.Series({
            "staff_id": "243-1",
            "absence_pending": "18/11、19/11、20/11、21/11",
            "absence_choices": "1/11:unpaid",
            "worked_time": "2/11:normal",
        })
        saved = st.session_state.setdefault("saved", [])
        review.save_one = lambda info, staff_id, changes: saved.append((staff_id, changes)) or True
        editor({"book": "bg"}, row, "t", False)
        st.write(repr(saved))

    app = AppTest.from_function(script).run(timeout=60)
    if app.exception:
        raise SystemExit(app.exception)
    app.checkbox[0].set_value(True)
    app.number_input[2].set_value(30)
    app.number_input[3].set_value(15)
    app.segmented_control[2].set_value("無薪假")
    app.button[0].click().run(timeout=60)
    if app.exception:
        raise SystemExit(app.exception)
    saved = app.session_state["saved"]
    if len(saved) != 1:
        raise SystemExit(saved)
    changes = saved[0][1]
    if changes["absence_choices"] != "1/11:unpaid、18/11:worked、19/11:worked、20/11:unpaid":
        raise SystemExit(changes)
    if changes["worked_time"] != "2/11:normal、18/11:normal、19/11:30/15":
        raise SystemExit(changes)

    blank = AppTest.from_function(script).run(timeout=60)
    blank.button[0].click().run(timeout=60)
    if blank.exception:
        raise SystemExit(blank.exception)
    if blank.session_state["saved"]:
        raise SystemExit(blank.session_state["saved"])


def test_under_ten_minutes_is_neither_listed_nor_deducted():
    from payroll.documents.breakdown import day_marks
    from payroll.pay.payroll import payable_late
    # <= 2 lates (>5 min): only above 15 min is deducted
    kept_few = payable_late([("2/11", 2), ("4/11", 13), ("5/11", 16)])
    if kept_few != [("5/11", 16)]:
        raise SystemExit(kept_few)
    # > 2 lates (>5 min), e.g. Sally (13m, 17m, 7m): >= 10 min is deducted (twice)
    kept_many = payable_late([("24/11", 13), ("26/11", 17), ("30/11", 7)])
    if kept_many != [("24/11", 13), ("26/11", 17)]:
        raise SystemExit(kept_many)
    row = pd.Series({
        "book": "bg",
        "missing_text": "",
        "late_deduct_text": "24/11 13分鐘、26/11 17分鐘",
        "early_deduct_text": "9/11 29分鐘",
        "early_text": "3/11 2分鐘、9/11 29分鐘",
        "salary_deduct_minutes": 0,
        "hours_only": "",
        "worked_hours": "",
    })
    marks = day_marks(row, 11)
    if marks != ["9/11 早退29分鐘", "24/11 遲到13分鐘", "26/11 遲到17分鐘"]:
        raise SystemExit(marks)


def test_an_unpaid_day_is_dated_and_not_a_missing_punch():
    from payroll.pay.payroll import _unpaid_dates
    absence = {"1/11": "unpaid", "6/11": "worked"}
    found = _unpaid_dates("12/11(AM)", ["1/11", "6/11"], absence)
    if found != "1/11、12/11(AM)":
        raise SystemExit(found)
    from payroll.documents.slip_pdf import slip_content
    row = pd.Series({
        "book": "bg", "slip_name": "陳大文", "staff_id": "243-90", "basic_salary": 15000, "full_salary": 15000,
        "month_days": 30, "unpaid_days": 1, "unpaid_amount": 500, "unpaid_dates": "1/11",
        "punch_missing": "6/11", "net": 14500, "mpf_employee": 0, "scheme": "none",
    })
    content = slip_content(row, {"key": "2026-11", "year": 2026, "month": 11, "book": "bg"})
    npl = [item for item in content["deductions"] if item[0].startswith("NPL")]
    if not npl or "1/11" not in npl[0][2]:
        raise SystemExit(content["deductions"])
    if content["punch_marks"] != ["6/11 全天缺卡"]:
        raise SystemExit(content["punch_marks"])


def test_the_overtime_note_includes_the_clock_times():
    import pandas as pd
    from payroll.pay.payroll import ot_clock_notes, slip_ot_lines, suggest_ot
    text = suggest_ot({"ot_dates": [("2/11", 1.5, "09:00", "19:30"), ("4/11", 0.5)]})
    if text != "OT (Hours): 2\n2/11 : 1.5\n4/11 : 0.5":
        raise SystemExit(text)
    days = pd.DataFrame([
        {"Date": "2026-11-02", "DAKA in": "9:00", "DAKA out": "19:30"},
        {"Date": "2026-11-04", "DAKA in": "", "DAKA out": ""},
    ])
    notes = ot_clock_notes(days, text)
    if notes != ["2/11 上班 09:00 下班 19:30 1.5小時"]:
        raise SystemExit(notes)
    printed = slip_ot_lines("加班備註 2/11 上班 09:00 下班 19:30\n" + text)
    if printed != ["加班 (小時): 2", "2/11 : 1.5", "4/11 : 0.5"]:
        raise SystemExit(printed)
    kept = slip_ot_lines("OT (Hours): 0.5 – 0.5 = 0\n12/10 : 0.5\n8/10 已補0.5")
    if kept != ["加班 (小時): 0.5 – 0.5 = 0", "12/10 : 0.5", "8/10 已補0.5"]:
        raise SystemExit(kept)


def main():
    test_minutes_are_charged_and_a_normal_day_is_not()
    test_a_partial_save_keeps_earlier_days()
    test_under_ten_minutes_is_neither_listed_nor_deducted()
    test_an_unpaid_day_is_dated_and_not_a_missing_punch()
    test_the_overtime_note_includes_the_clock_times()
    test_the_form_saves_normal_minutes_or_leave_and_skips_a_blank_day()
    print("worked time ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
