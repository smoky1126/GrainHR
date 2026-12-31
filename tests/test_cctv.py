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


def test_cover_beyond_overtime_is_still_deducted():
    from payroll.pay.payroll import CCTV_COVER, cover_outcome, cover_sentence
    early = {"1/11": CCTV_COVER, "2/11": CCTV_COVER, "4/11": CCTV_COVER, "21/11": CCTV_COVER}
    fitted = cover_outcome("", "1/11 29分鐘、2/11 58分鐘、4/11 59分鐘、21/11 56分鐘", {}, early, 300)
    if fitted["short"] or fitted["used"] != 210 or fitted["remaining"] != 90:
        raise SystemExit(fitted)
    if "補完後加班剩" not in cover_sentence(fitted):
        raise SystemExit(cover_sentence(fitted))
    over = cover_outcome("", "1/11 29分鐘、2/11 58分鐘、4/11 59分鐘、21/11 56分鐘", {}, early, 150)
    gap = sum(minutes for _label, minutes, _side, _original in over["short"])
    if over["used"] != 150 or over["remaining"] or gap != 56:
        raise SystemExit(over)
    if "尚欠" not in cover_sentence(over) or "加班費計 0" not in cover_sentence(over):
        raise SystemExit(cover_sentence(over))


def test_overtime_covers_lateness_and_early_leave_and_a_short_remainder_is_waived():
    from payroll.documents.slip_pdf import slip_content
    from payroll.pay.payroll import CCTV_COVER, cover_items, cover_outcome
    if cover_items("", "", {}, {}) or cover_outcome("", "", {}, {}, 120)["items"]:
        raise SystemExit("nothing ticked means nothing covered")
    row = pd.Series({
        "book": "bg", "slip_name": "陳大文", "staff_id": "243-90", "basic_salary": 15000, "full_salary": 15000,
        "month_days": 30, "net": 15000, "mpf_employee": 0, "scheme": "none",
        "ot_pay": 0, "ot_text": "OT (Hours): 0.5\n20/11 : 0.5", "ot_hours_detected": 0.5,
        "early_text": "21/11 31分鐘", "cctv_early": "21/11:c",
        "late_text": "9/11 20分鐘", "cctv_late": "9/11:c",
    })
    content = slip_content(row, {"key": "2026-11", "year": 2026, "month": 11, "book": "bg"})
    if not any(label.startswith("Overtime") for label, _amount, _note in content["payments"]):
        raise SystemExit(content["payments"])
    joined = "\n".join(content["punch_marks"])
    if "9/11 補鐘 20 分鐘" not in joined or "21/11 加班已用完" not in joined or "31 分鐘照扣" not in joined:
        raise SystemExit(content["punch_marks"])
    if cover_outcome("", "21/11 31分鐘", {}, {"21/11": CCTV_COVER}, 30)["short"] != [("21/11", 1, "early", 31)]:
        raise SystemExit("the 1 minute left is still reported, pay drops it under 10 minutes")


def test_the_slip_lists_each_cover_day_under_the_overtime():
    from payroll.pay.payroll import CCTV_COVER, _cover_ot_text, cover_items, cover_slip_lines, slip_ot_lines
    items = cover_items(
        "9/11 57分鐘",
        "1/11 29分鐘、4/11 59分鐘、21/11 56分鐘",
        {"9/11": CCTV_COVER},
        {"1/11": CCTV_COVER, "4/11": CCTV_COVER, "21/11": CCTV_COVER},
    )
    lines = cover_slip_lines(items)
    if lines != [
        "1/11 早退 29 分鐘　補鐘",
        "4/11 早退 59 分鐘　補鐘",
        "9/11 遲到 57 分鐘　補鐘",
        "21/11 早退 56 分鐘　補鐘",
    ]:
        raise SystemExit(lines)
    note = _cover_ot_text("OT (Hours): 5\n10/11 : 0.5\n18/11 : 4.5", 5, 98 / 60, lines)
    printed = slip_ot_lines(note)
    if printed[0].startswith("加班 (小時): 5 –") is False or printed[1:3] != ["10/11 : 0.5", "18/11 : 4.5"]:
        raise SystemExit(printed)
    if printed[3:] != lines:
        raise SystemExit(printed)


def test_three_punches_are_listed_and_a_passed_day_says_forgot_on_the_slip():
    from app.views.cctv import day_facts
    from payroll.documents.breakdown import day_marks
    days = pd.DataFrame([
        {"Date": "2026-11-02", "Roster cell": "07:45-17:15", "DAKA in": "", "DAKA out": "16:17",
         "DAKA count": 3, "DAKA clocks": "下班 13:06、上班 14:01、下班 16:17"},
        {"Date": "2026-11-03", "Roster cell": "07:45-17:15", "DAKA in": "07:34", "DAKA out": "17:16",
         "DAKA count": 4, "DAKA clocks": "上班 07:34、下班 13:00、上班 14:01、下班 17:16"},
    ])
    facts = day_facts(days)
    if "打卡 3 次（下班 13:06、上班 14:01、下班 16:17）" not in facts["2/11"]:
        raise SystemExit(facts["2/11"])
    if "很可能忘記打上班卡" not in facts["2/11"]:
        raise SystemExit(facts["2/11"])
    if "打卡 4 次" not in facts["3/11"] or "忘記" in facts["3/11"]:
        raise SystemExit(facts["3/11"])
    waiting = day_marks(pd.Series({"missing_text": "2/11上班", "cctv_late": ""}), 11)
    passed = day_marks(pd.Series({"missing_text": "2/11上班", "cctv_late": "2/11:0"}), 11)
    if waiting != ["2/11 上班缺卡"] or passed != ["2/11 忘記打上班卡"]:
        raise SystemExit((waiting, passed))


def test_an_unticked_early_leave_on_a_cctv_day_gets_its_own_row():
    from payroll.pay.payroll import CCTV_COVER
    from app.views.cctv import companion_early_rows
    rows = companion_early_rows("2/11 58分鐘、21/11 56分鐘", "2/11 上班缺卡", "", {})
    if rows != [("2/11", "58分鐘")]:
        raise SystemExit(rows)
    covered = companion_early_rows("2/11 58分鐘", "2/11 上班缺卡", "", {"2/11": CCTV_COVER})
    if covered:
        raise SystemExit(covered)


def test_real_punches_follow_clock_in_and_clock_out():
    from app.views.cctv import real_gaps
    days = pd.DataFrame([
        {"Date": "2026-11-05", "Roster cell": "7:00-16:30", "DAKA in": "13:43", "DAKA out": "16:36"},
        {"Date": "2026-11-06", "Roster cell": "7:00-16:30", "DAKA in": "07:10", "DAKA out": "16:00"},
    ])
    gaps = real_gaps(days)
    if gaps.get("5/11") != (403, 0) or gaps.get("6/11") != (10, 30):
        raise SystemExit(gaps)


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


def test_a_missing_or_lunch_clock_out_is_flagged():
    facts = _facts([
        ("2026-11-05", "07:00-16:30"),
        ("2026-11-06", "07:00-16:30"),
        ("2026-11-07", "07:00-16:30"),
    ])
    punches = _punches([
        ("2026-11-05", "07:00", ""),
        ("2026-11-06", "07:00", "11:30"),
        ("2026-11-07", "07:00", "16:30"),
    ])
    summaries, days = merge_days(facts, punches)
    flagged = summaries["Ada"]["cctv_out_dates"]
    if flagged != "5/11 下班缺卡、6/11 下班 11:30":
        raise SystemExit(flagged)
    if list(days["CCTV out"]) != [1, 1, 0]:
        raise SystemExit(list(days["CCTV out"]))
    from datetime import date
    today = date.today().isoformat()
    summaries, _days = merge_days(_facts([(today, "07:00-23:59")]), _punches([(today, "07:00", "")]))
    if summaries["Ada"]["cctv_out_dates"] or summaries["Ada"]["missing_dates"]:
        raise SystemExit("a shift still going today is not a missing clock-out yet")
    # Clocking out for lunch mid-shift today must also say 在工作, NOT 下班缺卡 / missing_dates
    summaries, lunch_days = merge_days(_facts([(today, "05:30-15:00")]), _punches([(today, "05:16", "10:45")]))
    if summaries["Ada"]["cctv_out_dates"] or summaries["Ada"]["missing_dates"] or list(lunch_days["Status"]) != ["在工作"]:
        raise SystemExit(("a lunch punch on today's ongoing shift must not flag missing clock-out", summaries["Ada"], list(lunch_days["Status"])))
    summaries, days = merge_days(_facts([(today, "23:00-23:59")]), _punches([(today, "", "")]))
    if summaries["Ada"]["missing_dates"] or summaries["Ada"]["cctv_dates"] or list(days["Status"]) != ["未上班"]:
        raise SystemExit(("a shift that has not started today is not flagged", summaries["Ada"], list(days["Status"])))


def test_the_last_punch_at_the_roster_end_counts_whichever_button_was_pressed():
    facts = _facts([
        ("2026-11-02", "7:30-17:00"),
        ("2026-11-15", "7:30-17:00"),
        ("2026-11-16", "07:45-17:15"),
    ])
    punches = {"__names__": {"Ada"}}
    for day, clock_in, clock_out, clocks in (
        ("2026-11-02", "7:18", "", [("上班", "7:18"), ("上班", "17:02")]),
        ("2026-11-15", "7:18", "13:46", [("上班", "7:18"), ("上班", "12:47"), ("下班", "13:46"), ("上班", "17:02")]),
        ("2026-11-16", "", "16:17", [("下班", "12:00"), ("上班", "14:01"), ("下班", "16:17")]),
    ):
        punches[("Ada", day)] = {"in": clock_in, "out": clock_out, "place": "", "code": "", "clocks": clocks}
    summaries, days = merge_days(facts, punches)
    if summaries["Ada"]["cctv_out_dates"]:
        raise SystemExit(summaries["Ada"]["cctv_out_dates"])
    if list(days["DAKA out"])[:2] != ["17:02", "17:02"]:
        raise SystemExit(list(days["DAKA out"]))
    if summaries["Ada"]["cctv_dates"] != "16/11 上班缺卡":
        raise SystemExit(("a lunch-time first punch is still a forgotten clock-in", summaries["Ada"]["cctv_dates"]))


def test_cctv_early_leave_is_charged_once_checked():
    from payroll.pay.payroll import early_charges
    flagged = "5/11 下班缺卡、6/11 下班 11:30"
    days, pending = early_charges(flagged, {})
    if days or pending != ["5/11", "6/11"]:
        raise SystemExit((days, pending))
    days, pending = early_charges(flagged, {"5/11": 0, "6/11": 45})
    if days != [("6/11", 45)] or pending:
        raise SystemExit((days, pending))


def test_cctv_minutes_replace_the_punch_lateness():
    from payroll.pay.payroll import CCTV_COVER, CCTV_UNSURE, cctv_text, early_charges, late_charges, parse_cctv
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
    marks = parse_cctv("2/11:?、4/11:0")
    if marks != {"2/11": CCTV_UNSURE, "4/11": 0} or cctv_text(marks) != "2/11:?、4/11:0":
        raise SystemExit(marks)
    days, pending, worst = late_charges(late, flagged, marks)
    if days != [("3/11", 20)] or pending or worst != 20:
        raise SystemExit((days, pending, worst))
    _days, pending = early_charges("7/11 下班缺卡", {"7/11": CCTV_UNSURE})
    if _days or pending:
        raise SystemExit((_days, pending))
    marks = parse_cctv("1/11:c")
    if marks != {"1/11": CCTV_COVER} or cctv_text(marks) != "1/11:c":
        raise SystemExit(marks)
    days, pending, worst = late_charges("1/11 89分鐘", "1/11 89分鐘", marks)
    if days or pending or worst:
        raise SystemExit((days, pending, worst))
    days, pending, worst = late_charges("1/11 89分鐘、3/11 20分鐘", "", {"1/11": CCTV_COVER})
    if days != [("3/11", 20)] or pending or worst != 20:
        raise SystemExit((days, pending, worst))
    days, pending, _worst = late_charges("", "4/11 上班缺卡", {"4/11": CCTV_COVER})
    if days or pending:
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
        "late_text": "2/11 334分鐘",
        "early_text": "9/11 29分鐘",
        "missing_text": "3/11上班、18/11下班、30/10下班",
        "net": 19800 - amount,
        "mpf_employee": 0,
    })
    days = ["3/11 上班缺卡", "9/11 早退29分鐘", "18/11 下班缺卡"]
    content = slip_content(row, {"year": 2026, "month": 11})
    if content["punch_marks"] != days:
        raise SystemExit(content["punch_marks"])
    late = [item for item in content["deductions"] if "遲到" in item[0]]
    if [item[0] for item in late] != ["2/11 遲到 15 分鐘", "3/11 遲到 20 分鐘"]:
        raise SystemExit(content["deductions"])
    if round(sum(item[1] for item in late), 2) != amount:
        raise SystemExit(late)
    if "/30/9.5/60*15" not in late[0][2] or "/30/9.5/60*20" not in late[1][2]:
        raise SystemExit(late)
    if any(item[0].startswith("早退") for item in content["deductions"]):
        raise SystemExit("this row has no charged early leave")
    if content["details"]:
        raise SystemExit(content["details"])
    shop = breakdown_lines(row, 11, 2026)
    if shop != ["考勤 Attendance: 2/11 遲到15分鐘；3/11 上班缺卡，遲到20分鐘；9/11 早退29分鐘；18/11 下班缺卡"]:
        raise SystemExit(shop)
    from payroll.documents.breakdown import day_marks
    cleared_early = pd.Series({
        "book": "bg", "early_text": "19/11 84分鐘", "cctv_early": "19/11:0",
    })
    if day_marks(cleared_early, 11):
        raise SystemExit(f"CCTV-cleared early leave leaked onto slip: {day_marks(cleared_early, 11)}")
    office = row.copy()
    office["book"] = "admin"
    office["late_deduct_text"] = ""
    if breakdown_lines(office, 11, 2026) != ["考勤 Attendance: 3/11 上班缺卡；18/11 下班缺卡"]:
        raise SystemExit(breakdown_lines(office, 11, 2026))
    both = row.copy()
    total = minute_deduction(19800, 30, 80)
    both["late_deduct_mins"] = 80
    both["early_deduct_mins"] = 45
    both["early_deduct_text"] = "6/11 45分鐘"
    both["minute_deduct_amount"] = total
    both["unpaid_amount"] = total
    both["net"] = 19800 - total
    content = slip_content(both, {"year": 2026, "month": 11})
    charged = [item for item in content["deductions"] if "遲到" in item[0] or "早退" in item[0]]
    if [item[0] for item in charged] != ["2/11 遲到 15 分鐘", "3/11 遲到 20 分鐘", "6/11 早退 45 分鐘"]:
        raise SystemExit(charged)
    if round(sum(item[1] for item in charged), 2) != total:
        raise SystemExit(charged)
    if "/30/9.5/60*45" not in charged[2][2]:
        raise SystemExit(charged[2][2])
    if "6/11" in content["punch_marks"]:
        raise SystemExit(content["punch_marks"])
    shop = " | ".join(breakdown_lines(both, 11, 2026))
    if "6/11 早退45分鐘" not in shop or "3/11 上班缺卡，遲到20分鐘" not in shop:
        raise SystemExit(shop)


def test_a_blank_cctv_save_is_refused_and_an_open_card_pauses_the_reload():
    from streamlit.testing.v1 import AppTest

    def script():
        import pandas as pd
        import streamlit as st

        import payroll.pay.review as review
        from app.views.cctv import OPEN_PREFIX, checking_now, editor

        row = pd.Series({"staff_id": "243-1", "cctv_dates": "1/12 10:30"})
        saved = st.session_state.setdefault("saved", [])
        review.save_one = lambda info, staff_id, changes: saved.append((staff_id, changes)) or True
        with st.expander("Ada", key=f"{OPEN_PREFIX}t", on_change="rerun", expanded=True):
            editor({"book": "bg"}, row, "t", False)
        st.session_state["checking"] = checking_now()

    blank = AppTest.from_function(script).run(timeout=60)
    blank.button[0].click().run(timeout=60)
    if blank.exception:
        raise SystemExit(blank.exception)
    if blank.session_state["saved"] or not any("未儲存" in item.value for item in blank.warning):
        raise SystemExit((blank.session_state["saved"], [item.value for item in blank.warning]))

    answered = AppTest.from_function(script).run(timeout=60)
    answered.number_input[0].set_value(0)
    answered.button[0].click().run(timeout=60)
    if answered.session_state["saved"] != [("243-1", {"cctv_late": "1/12:0"})]:
        raise SystemExit(answered.session_state["saved"])
    if answered.session_state["checking"] is not True:
        raise SystemExit("an open CCTV card should pause the reload")


def test_zero_minute_cctv_auto_clears_review_while_deduction_stays():
    from app.state import problem_people
    from payroll.attendance.days import empty_summary
    from payroll.core.config import parse_month
    from payroll.pay.pricing import price_person

    info = parse_month("2026-12")
    person = pd.Series({
        "employee_no": "T001", "staff_id": "243-1", "slip_name": "陳大文", "roster_name": "陳大文",
        "basic_salary": 18000, "scheme": "mpf", "water": 0, "electricity": 0, "bonus_eligible": 1,
        "rest_days_month": 4, "allowance_desc": "", "allowance_amount": 0, "allowance_section": "",
        "allowance_note": "",
    })
    record = pd.Series({
        "employee_no": "T001", "name_zh": "陳大文", "name_en": "Chan Tai Man", "sheet": "BG & MD",
        "department": "S1", "position": "店員", "active": True, "part_time": False,
        "join_date": "2024-01-01", "leave_date": "",
    })
    det = empty_summary()
    det["missing_days"] = 1
    det["missing_dates"] = "1/12上班"
    det["cctv_dates"] = "1/12 上班缺卡"

    # 1. Checked on front page as 0 (on time) -> review is empty, auto-cleared from problem_people
    from payroll.staff.staff import blank_adjustment
    adj_ok = pd.Series({**blank_adjustment(person), "cctv_late": "1/12:0", "cctv_early": ""})
    row_ok, _ = price_person(
        info, "bg", person, {"T001": record}, pd.DataFrame(), {"243-1": adj_ok},
        {"陳大文": det}, 31, set(), set(), set(), set(),
    )
    if row_ok["review"]:
        raise SystemExit(f"zero-minute CCTV-only row should clear review, got: {row_ok['review']!r}")
    if len(problem_people(pd.DataFrame([row_ok]))):
        raise SystemExit("zero-minute CCTV-only row should not appear in problem_people")
    if row_ok["missing_text"] != "1/12上班":
        raise SystemExit(f"payslip missing_text must be preserved: {row_ok['missing_text']!r}")

    # 2. Checked on front page as 45 min late (real deduction) -> stays in review & problem_people
    adj_late = adj_ok.copy()
    adj_late["cctv_late"] = "1/12:45"
    row_late, _ = price_person(
        info, "bg", person, {"T001": record}, pd.DataFrame(), {"243-1": adj_late},
        {"陳大文": det}, 31, set(), set(), set(), set(),
    )
    if "45 分鐘" not in row_late["review"] or len(problem_people(pd.DataFrame([row_late]))) != 1:
        raise SystemExit(f"charged CCTV row must stay in review: {row_late['review']!r}")


def test_dashboard_auto_approve_collapsed_summary_and_new_issue_safety_net():
    from streamlit.testing.v1 import AppTest
    from payroll.attendance.days import empty_summary
    from payroll.core.config import parse_month
    from payroll.pay.pricing import price_person
    from payroll.staff.staff import blank_adjustment

    # 1. Dashboard save (auto_approve=True) with NO remaining decisions -> saves approved='Y'
    def script_auto():
        import pandas as pd
        import streamlit as st
        import payroll.pay.review as review
        from app.views.cctv import editor

        row = pd.Series({"staff_id": "243-1", "cctv_dates": "1/12 10:30"})
        saved = st.session_state.setdefault("saved", [])
        review.save_one = lambda info, staff_id, changes: saved.append((staff_id, changes)) or True
        editor({"book": "bg"}, row, "d1", False, auto_approve=True)

    at1 = AppTest.from_function(script_auto).run(timeout=60)
    at1.number_input[0].set_value(15)
    at1.button[0].click().run(timeout=60)
    if at1.exception:
        raise SystemExit(at1.exception)
    if at1.session_state["saved"] != [("243-1", {"cctv_late": "1/12:15", "approved": "Y"})]:
        raise SystemExit(f"Expected dashboard auto-approve, got: {at1.session_state['saved']}")

    # 2. Dashboard save (auto_approve=True) when person STILL has pending OT -> does NOT auto-approve
    def script_has_ot():
        import pandas as pd
        import streamlit as st
        import payroll.pay.review as review
        from app.views.cctv import editor

        row = pd.Series({
            "staff_id": "243-2",
            "cctv_dates": "1/12 10:30",
            "ot_suggest": "OT (Hours): 2\n2/12 : 2",
            "ot_text": "",
        })
        saved = st.session_state.setdefault("saved", [])
        review.save_one = lambda info, staff_id, changes: saved.append((staff_id, changes)) or True
        editor({"book": "bg"}, row, "d2", False, auto_approve=True)

    at2 = AppTest.from_function(script_has_ot).run(timeout=60)
    at2.number_input[0].set_value(10)
    at2.button[0].click().run(timeout=60)
    if at2.exception:
        raise SystemExit(at2.exception)
    if at2.session_state["saved"] != [("243-2", {"cctv_late": "1/12:10"})]:
        raise SystemExit(f"Pending OT must prevent auto-approve, got: {at2.session_state['saved']}")

    # 3. Already-answered CCTV renders collapsed '修改 CCTV 核對' expander (still editable!)
    def script_done():
        import pandas as pd
        import streamlit as st
        import payroll.pay.review as review
        from app.views.cctv import editor

        row = pd.Series({"staff_id": "243-3", "cctv_dates": "1/12 10:30", "cctv_late": "1/12:15"})
        saved = st.session_state.setdefault("saved", [])
        review.save_one = lambda info, staff_id, changes: saved.append((staff_id, changes)) or True
        editor({"book": "bg"}, row, "d3", False)

    at3 = AppTest.from_function(script_done).run(timeout=60)
    if at3.exception:
        raise SystemExit(at3.exception)
    if not any("修改 CCTV 核對" in exp.label and not exp.proto.expanded for exp in at3.expander):
        raise SystemExit("Answered CCTV should collapse into a closed '修改 CCTV 核對' expander")
    # Modifying inside the collapsed expander still works
    at3.number_input[0].set_value(0)
    at3.button[0].click().run(timeout=60)
    if at3.session_state["saved"] != [("243-3", {"cctv_late": "1/12:0"})]:
        raise SystemExit(f"Expected modification save, got: {at3.session_state['saved']}")

    # 3b. Dashboard Absence save (auto_approve=True) auto-approves, and solved Absence collapses & stays editable
    def script_abs_auto():
        import pandas as pd
        import streamlit as st
        import payroll.pay.review as review
        from app.views.absence import editor as abs_editor

        row = pd.Series({"staff_id": "243-4", "absence_pending": "27/12"})
        saved = st.session_state.setdefault("saved", [])
        review.save_one = lambda info, staff_id, changes: saved.append((staff_id, changes)) or True
        abs_editor({"book": "bg"}, row, "a1", False, auto_approve=True)

    at_a1 = AppTest.from_function(script_abs_auto).run(timeout=60)
    at_a1.checkbox[0].set_value(True)
    at_a1.button[0].click().run(timeout=60)
    if at_a1.exception:
        raise SystemExit(at_a1.exception)
    if at_a1.session_state["saved"] != [("243-4", {"absence_choices": "27/12:worked", "worked_time": "27/12:normal", "approved": "Y"})]:
        raise SystemExit(f"Expected absence dashboard auto-approve, got: {at_a1.session_state['saved']}")

    def script_abs_done():
        import pandas as pd
        import streamlit as st
        import payroll.pay.review as review
        from app.views.absence import editor as abs_editor

        row = pd.Series({
            "staff_id": "243-4",
            "absence_pending": "",
            "absence_choices": "27/12:worked",
            "worked_time": "27/12:normal",
        })
        saved = st.session_state.setdefault("saved", [])
        review.save_one = lambda info, staff_id, changes: saved.append((staff_id, changes)) or True
        abs_editor({"book": "bg"}, row, "a2", False)

    at_a2 = AppTest.from_function(script_abs_done).run(timeout=60)
    if at_a2.exception:
        raise SystemExit(at_a2.exception)
    if not any("修改出勤確認" in exp.label and not exp.proto.expanded for exp in at_a2.expander):
        raise SystemExit("Answered Absence should collapse into a closed '修改出勤確認' expander")

    # 4. Safety net in pricing.py: already-approved person with a NEW late-month missed punch resurfaces!
    info = parse_month("2026-12")
    person = pd.Series({
        "employee_no": "T009", "staff_id": "243-9", "slip_name": "測試員", "roster_name": "測試員",
        "basic_salary": 18000, "scheme": "mpf", "water": 0, "electricity": 0, "bonus_eligible": 1,
        "rest_days_month": 4, "allowance_desc": "", "allowance_amount": 0, "allowance_section": "",
        "allowance_note": "",
    })
    record = pd.Series({
        "employee_no": "T009", "name_zh": "測試員", "name_en": "Test Staff", "sheet": "BG & MD",
        "department": "S1", "position": "店員", "active": True, "part_time": False,
        "join_date": "2024-01-01", "leave_date": "",
    })
    det = empty_summary()
    det["missing_days"] = 2
    det["missing_dates"] = "1/12上班、28/12上班"
    det["cctv_dates"] = "1/12 上班缺卡、28/12 上班缺卡"
    adj = pd.Series({**blank_adjustment(person), "cctv_late": "1/12:15", "approved": "Y"})
    row_resurf, _ = price_person(
        info, "bg", person, {"T009": record}, pd.DataFrame(), {"243-9": adj},
        {"測試員": det}, 31, set(), set(), set(), set(),
    )
    if row_resurf["approved"] != "":
        raise SystemExit(f"New late-month pending CCTV must clear approved, got: {row_resurf['approved']!r}")
    if "28/12上班" not in row_resurf["cctv_pending"]:
        raise SystemExit(f"Expected 28/12上班 pending, got: {row_resurf['cctv_pending']!r}")

    # Once 28/12 is also answered, approved='Y' returns cleanly
    adj2 = adj.copy()
    adj2["cctv_late"] = "1/12:15、28/12:0"
    row_done, _ = price_person(
        info, "bg", person, {"T009": record}, pd.DataFrame(), {"243-9": adj2},
        {"測試員": det}, 31, set(), set(), set(), set(),
    )
    if row_done["approved"] != "Y":
        raise SystemExit(f"Once all CCTV solved, approved='Y' should hold, got: {row_done['approved']!r}")


def test_unified_ot_and_office_late_auto_approve_and_date_aware_resurface():
    from streamlit.testing.v1 import AppTest
    from payroll.attendance.days import empty_summary
    from payroll.core.config import parse_month
    from payroll.pay.notes import has_unconfirmed_ot
    from payroll.pay.pricing import price_person
    from payroll.staff.staff import blank_adjustment

    # 1. Pure unit tests for date-aware has_unconfirmed_ot
    if has_unconfirmed_ot("", "", ""):
        raise SystemExit("empty suggest should be False")
    if not has_unconfirmed_ot("OT (Hours): 2\n7/12 : 2", "", ""):
        raise SystemExit("blank ot_text should be unconfirmed")
    if has_unconfirmed_ot("OT (Hours): 2\n7/12 : 2", "OT (Hours): 2\n7/12 : 2", ""):
        raise SystemExit("exact confirmed date should be False")
    if has_unconfirmed_ot("OT (Hours): 2\n7/12 : 2", "已確認 7/12 加班 2 小時", ""):
        raise SystemExit("reworded memo mentioning 7/12 should be False")
    if not has_unconfirmed_ot("OT (Hours): 4\n7/12 : 2\n28/12 : 2", "OT (Hours): 2\n7/12 : 2", ""):
        raise SystemExit("new date 28/12 must resurface as unconfirmed")
    if has_unconfirmed_ot("OT (Hours): 4\n7/12 : 2\n28/12 : 2", "OT (Hours): 2\n7/12 : 2", "28/12"):
        raise SystemExit("refused date 28/12 must count as resolved")
    if has_unconfirmed_ot("OT (Hours): 2\n28/12 : 2", "", "28/12"):
        raise SystemExit("all-refused date before draft rebuild must count as resolved")

    # 2. pricing.py safety net clears approved='Y' when a NEW OT date appears mid-month
    info = parse_month("2026-12")
    person = pd.Series({
        "employee_no": "T011", "staff_id": "243-11", "slip_name": "甲員工", "roster_name": "甲員工",
        "basic_salary": 18000, "scheme": "mpf", "water": 0, "electricity": 0, "bonus_eligible": 1,
        "rest_days_month": 4, "allowance_desc": "", "allowance_amount": 0, "allowance_section": "",
        "allowance_note": "",
    })
    record = pd.Series({
        "employee_no": "T011", "name_zh": "甲員工", "name_en": "Staff A", "sheet": "BG & MD",
        "department": "S1", "position": "店員", "active": True, "part_time": False,
        "join_date": "2024-01-01", "leave_date": "",
    })
    det = empty_summary()
    det["ot_hours"] = 4.0
    det["ot_dates"] = [("7/12", 2.0), ("28/12", 2.0)]
    adj_old = pd.Series({**blank_adjustment(person), "ot_text": "OT (Hours): 2\n7/12 : 2", "approved": "Y"})
    row_resurf, _ = price_person(
        info, "bg", person, {"T011": record}, pd.DataFrame(), {"243-11": adj_old},
        {"甲員工": det}, 31, set(), set(), set(), set(),
    )
    if row_resurf["approved"] != "":
        raise SystemExit(f"New OT date 28/12 must clear approved, got: {row_resurf['approved']!r}")

    adj_confirmed = adj_old.copy()
    adj_confirmed["ot_text"] = "OT (Hours): 4\n7/12 : 2\n28/12 : 2"
    row_ok, _ = price_person(
        info, "bg", person, {"T011": record}, pd.DataFrame(), {"243-11": adj_confirmed},
        {"甲員工": det}, 31, set(), set(), set(), set(),
    )
    if row_ok["approved"] != "Y":
        raise SystemExit(f"Confirmed OT dates should keep approved='Y', got: {row_ok['approved']!r}")

    adj_refused = adj_old.copy()
    adj_refused["ot_refused"] = "28/12"
    row_ref, _ = price_person(
        info, "bg", person, {"T011": record}, pd.DataFrame(), {"243-11": adj_refused},
        {"甲員工": det}, 31, set(), set(), set(), set(),
    )
    if row_ref["approved"] != "Y":
        raise SystemExit(f"Refused new OT date should keep approved='Y', got: {row_ref['approved']!r}")

    # 3. _unified_ot_panel(auto_approve=True) auto-approves when clear, holds when CCTV pending
    def script_ot_auto():
        import pandas as pd
        import streamlit as st
        import app.views.review_cards as rc

        row = pd.Series({
            "staff_id": "243-12", "ot_suggest": "OT (Hours): 2\n28/12 : 2", "ot_days": "OT (Hours): 2\n28/12 : 2",
            "ot_text": "", "ot_refused": "", "ot_hours_detected": 2.0, "opening_ot_hours": 0.0,
            "ot_choice": "Exchange", "ot_hours_paid": "", "cctv_pending": "", "absence_pending": "",
            "office_late_pending": "", "review": "",
        })
        saved = st.session_state.setdefault("saved", [])
        rc.save_one = lambda info, staff_id, changes: saved.append((staff_id, dict(changes))) or False

        @st.fragment
        def _box():
            rc._unified_ot_panel({"key": "2026-12", "book": "bg"}, None, row, "bg", "243-12", False, None, auto_approve=True, key_prefix="h1")

        _box()

    at_ot = AppTest.from_function(script_ot_auto).run(timeout=60)
    at_ot.button[0].click().run(timeout=60)
    if at_ot.exception:
        raise SystemExit(at_ot.exception)
    if at_ot.session_state["saved"] != [("243-12", {"ot_text": "OT (Hours): 2\n28/12 : 2", "approved": "Y"})]:
        raise SystemExit(f"Expected OT dashboard auto-approve, got: {at_ot.session_state['saved']}")

    def script_ot_blocked():
        import pandas as pd
        import streamlit as st
        import app.views.review_cards as rc

        row = pd.Series({
            "staff_id": "243-13", "ot_suggest": "OT (Hours): 2\n28/12 : 2", "ot_days": "OT (Hours): 2\n28/12 : 2",
            "ot_text": "", "ot_refused": "", "ot_hours_detected": 2.0, "opening_ot_hours": 0.0,
            "ot_choice": "Exchange", "ot_hours_paid": "", "cctv_pending": "27/12上班", "absence_pending": "",
            "office_late_pending": "", "review": "",
        })
        saved = st.session_state.setdefault("saved", [])
        rc.save_one = lambda info, staff_id, changes: saved.append((staff_id, dict(changes))) or False

        @st.fragment
        def _box():
            rc._unified_ot_panel({"key": "2026-12", "book": "bg"}, None, row, "bg", "243-13", False, None, auto_approve=True, key_prefix="h2")

        _box()

    at_ot2 = AppTest.from_function(script_ot_blocked).run(timeout=60)
    at_ot2.button[0].click().run(timeout=60)
    if at_ot2.exception:
        raise SystemExit(at_ot2.exception)
    if at_ot2.session_state["saved"] != [("243-13", {"ot_text": "OT (Hours): 2\n28/12 : 2"})]:
        raise SystemExit(f"Pending CCTV must hold OT auto-approve, got: {at_ot2.session_state['saved']}")

    # 4. _unified_ot_panel(auto_approve=True) refusing all OT days still auto-approves cleanly
    def script_ot_refuse():
        import pandas as pd
        import streamlit as st
        import app.views.review_cards as rc

        row = pd.Series({
            "staff_id": "243-14", "ot_suggest": "OT (Hours): 2\n28/12 : 2", "ot_days": "OT (Hours): 2\n28/12 : 2",
            "ot_text": "", "ot_refused": "", "ot_hours_detected": 2.0, "opening_ot_hours": 0.0,
            "ot_choice": "Exchange", "ot_hours_paid": "", "cctv_pending": "", "absence_pending": "",
            "office_late_pending": "", "review": "",
        })
        saved = st.session_state.setdefault("saved", [])
        rc.save_one = lambda info, staff_id, changes: saved.append((staff_id, dict(changes))) or False

        @st.fragment
        def _box():
            rc._unified_ot_panel({"key": "2026-12", "book": "bg"}, None, row, "bg", "243-14", False, None, auto_approve=True, key_prefix="h3")

        _box()

    at_ref = AppTest.from_function(script_ot_refuse).run(timeout=60)
    at_ref.checkbox[0].set_value(False)
    at_ref.button[0].click().run(timeout=60)
    if at_ref.exception:
        raise SystemExit(at_ref.exception)
    if at_ref.session_state["saved"] != [("243-14", {"ot_refused": "28/12", "approved": "Y"})]:
        raise SystemExit(f"Expected OT refusal auto-approve, got: {at_ref.session_state['saved']}")

    # 5. _office_slip_late(auto_approve=True) auto-approves when clear
    def script_office_late():
        import pandas as pd
        import streamlit as st
        import app.views.review_cards as rc

        saved = st.session_state.setdefault("saved", [])
        cur = st.session_state.setdefault("cur_slip_late", "")
        row = pd.Series({
            "staff_id": "243-15", "office_late_days": "29/12 20分鐘", "office_late_pending": "29/12 20分鐘",
            "slip_late": cur, "cctv_pending": "", "absence_pending": "", "ot_suggest": "", "ot_text": "",
            "ot_refused": "", "review": "",
        })

        def _fake_save(info, staff_id, changes):
            saved.append((staff_id, dict(changes)))
            if "slip_late" in changes:
                st.session_state["cur_slip_late"] = changes["slip_late"]
            return False

        rc.save_one = _fake_save

        @st.fragment
        def _box():
            rc._office_slip_late({"key": "2026-12", "book": "admin"}, None, row, "admin", "243-15", False, auto_approve=True, key_prefix="h4")

        _box()

    at_off = AppTest.from_function(script_office_late).run(timeout=60)
    at_off.session_state["slip-late-h4"] = "不印糧單"
    at_off.run(timeout=60)
    if at_off.exception:
        raise SystemExit(at_off.exception)
    if at_off.session_state["saved"] != [("243-15", {"slip_late": "no", "approved": "Y"})]:
        raise SystemExit(f"Expected office-late auto-approve, got: {at_off.session_state['saved']}")


    # 6. Locked OT baseline cutoff (e.g. 2026-12-27) drops <= cutoff OT in Dec, keeps > cutoff OT, leaves Nov untouched
    det_cut = empty_summary()
    det_cut["ot_hours"] = 3.5
    det_cut["ot_dates"] = [("21/12", 3.0), ("29/12", 0.5)]
    bl_map = {"T011": {"as_of_date": "2026-12-27", "balance_hours": 3.25}}
    row_cut, _ = price_person(
        info, "bg", person, {"T011": record}, pd.DataFrame(), {"243-11": pd.Series(blank_adjustment(person))},
        {"甲員工": det_cut}, 31, set(), set(), set(), set(),
        ot_baselines=bl_map,
    )
    if float(row_cut["ot_hours_detected"]) != 0.5 or "21/12" in row_cut["ot_suggest"] or "29/12" not in row_cut["ot_suggest"]:
        raise SystemExit(f"Cutoff 2026-12-27 should drop 21/12 and keep 29/12, got: {row_cut['ot_hours_detected']} {row_cut['ot_suggest']!r}")
    # Historical Nov month must NOT be touched by a Dec 27 cutoff
    nov_info = parse_month("2026-11")
    det_nov = empty_summary()
    det_nov["ot_hours"] = 2.0
    det_nov["ot_dates"] = [("15/11", 2.0)]
    row_nov, _ = price_person(
        nov_info, "bg", person, {"T011": record}, pd.DataFrame(), {"243-11": pd.Series(blank_adjustment(person))},
        {"甲員工": det_nov}, 30, set(), set(), set(), set(),
        ot_baselines=bl_map,
    )
    if float(row_nov["ot_hours_detected"]) != 2.0:
        raise SystemExit(f"Dec cutoff must not affect Nov payroll: {row_nov['ot_hours_detected']}")


def main():
    test_zero_minute_cctv_auto_clears_review_while_deduction_stays()
    test_dashboard_auto_approve_collapsed_summary_and_new_issue_safety_net()
    test_unified_ot_and_office_late_auto_approve_and_date_aware_resurface()
    test_a_blank_cctv_save_is_refused_and_an_open_card_pauses_the_reload()
    test_the_slip_lists_each_cover_day_under_the_overtime()
    test_overtime_covers_lateness_and_early_leave_and_a_short_remainder_is_waived()
    test_three_punches_are_listed_and_a_passed_day_says_forgot_on_the_slip()
    test_cover_beyond_overtime_is_still_deducted()
    test_an_unticked_early_leave_on_a_cctv_day_gets_its_own_row()
    test_real_punches_follow_clock_in_and_clock_out()
    test_after_lunch_clock_in_and_no_clock_in_are_flagged()
    test_a_missing_or_lunch_clock_out_is_flagged()
    test_the_last_punch_at_the_roster_end_counts_whichever_button_was_pressed()
    test_cctv_early_leave_is_charged_once_checked()
    test_cctv_minutes_replace_the_punch_lateness()
    test_the_slip_lists_each_late_day_and_early_leave()
    print("cctv checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
