"""Part-time pay is hours x rate, and the two companies stay apart."""

from datetime import datetime
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.pop("PAYROLL_HOME", None)
os.environ.pop("PAYROLL_DEMO", None)

import pandas as pd
from openpyxl import load_workbook

from payroll.core.config import parse_month, scratch_dir
from payroll.pay.part_time import (
    build_pt, pt_reference, save_pt_lines, set_pt_reference, summary_book,
)


def _staff_row(number, zh, en, hint, department, form, joined, status="在職"):
    return {
        "employee_no": number,
        "name_zh": zh,
        "name_en": en,
        "roster_hint": hint,
        "department": department,
        "position": "",
        "join_date": joined,
        "leave_date": None,
        "status": status,
        "employment": form,
        "part_time": form == "兼職",
    }


def _facts(rows):
    return pd.DataFrame(rows, columns=["name", "date", "roster"])


def _by_number(rows):
    return {row["employee_no"]: row for row in rows}


def test_hours_rate_and_mpf():
    from payroll.core.settings import match_tokens
    second = (match_tokens() or ["Bakery B"])[0]
    info = parse_month("2026-10")
    staff = pd.DataFrame([
        _staff_row("R1", "甲", "PERSON A", "Kelly", "Shop - Retail", "兼職", datetime(2020, 1, 5)),
        _staff_row("R2", "乙", "PERSON B", "乙", f"{second} shop", "兼職", datetime(2026, 9, 7)),
        _staff_row("R3", "丙", "PERSON C", "Tiffany", "Shop - Retail", "兼職", datetime(2025, 12, 29)),
        _staff_row("R4", "丁", "PERSON D", "KK", "Make - Bread", "兼職", datetime(2025, 4, 29)),
        _staff_row("R5", "全職", "FULL", "Full", "Shop - Retail", "全職", datetime(2020, 1, 1)),
        _staff_row("R6", "戊", "PERSON E", "Kelly", "", "兼職", datetime(2020, 1, 1)),
    ])
    days = []
    for day in (1, 3, 4, 10, 11, 17, 18, 19, 25):
        days.append({"name": "Kelly (PT)", "date": datetime(2026, 10, day), "roster": "07:30-17:00"})
    days.append({"name": "Kelly (PT)", "date": datetime(2026, 10, 2), "roster": "休假"})
    for day in range(1, 22):
        days.append({"name": "乙 (PT)", "date": datetime(2026, 10, day), "roster": "09:00-17:00"})
    days.append({"name": "Tiffany (PT)", "date": datetime(2026, 10, 8), "roster": "08:30-14:00"})
    days.append({"name": "全職", "date": datetime(2026, 10, 1), "roster": "09:00-18:30"})
    lines = pd.DataFrame([
        {"employee_no": "R1", "rate": 65, "scheme": "mpf", "extra_hours": 0, "pay_this": "Y"},
        {"employee_no": "R2", "rate": 60, "scheme": "mpf", "extra_hours": 0, "pay_this": "Y"},
        {"employee_no": "R3", "rate": 65, "scheme": "mpf", "extra_hours": -0.5, "extra_note": "無薪休息", "pay_this": "Y"},
        {"employee_no": "R4", "rate": 65, "scheme": "none", "extra_hours": 0, "pay_this": "Y"},
        {"employee_no": "R6", "rate": 60, "scheme": "mpf", "extra_hours": 0, "pay_this": "N"},
    ])
    # Give KK one shift so scheme none is visible, and Tiffany only the short day plus the adjustment.
    days.append({"name": "KK (PT)", "date": datetime(2026, 10, 4), "roster": "09:00-18:30"})
    rows = _by_number(build_pt(info, staff, _facts(days), lines))
    if "R5" in rows:
        raise SystemExit("full-time staff was included in part-time pay")
    kelly = rows["R1"]
    if kelly["company"] != "bg" or abs(kelly["hours"] - 85.5) > 0.001:
        raise SystemExit(f"Kelly hours {kelly['hours']} company {kelly['company']}")
    if abs(kelly["salary"] - 5557.5) > 0.001 or abs(kelly["employer_mpf"] - 277.88) > 0.001:
        raise SystemExit(f"Kelly pay {kelly['salary']} employer {kelly['employer_mpf']}")
    if kelly["employee_mpf"] != 0 or abs(kelly["transfer"] - 5557.5) > 0.001:
        raise SystemExit(f"Kelly employee MPF {kelly['employee_mpf']} transfer {kelly['transfer']}")
    qin = rows["R2"]
    if qin["company"] != "md" or abs(qin["hours"] - 168) > 0.001:
        raise SystemExit(f"person B hours {qin['hours']} company {qin['company']}")
    if abs(qin["salary"] - 10080) > 0.001 or abs(qin["employer_mpf"] - 504) > 0.001 or qin["employee_mpf"] != 0:
        raise SystemExit(f"person B MPF employer {qin['employer_mpf']} employee {qin['employee_mpf']}")
    tiffany = rows["R3"]
    if abs(tiffany["total_hours"] - 5) > 0.001 or abs(tiffany["salary"] - 325) > 0.001:
        raise SystemExit(f"extra hours became {tiffany['total_hours']} salary {tiffany['salary']}")
    kk = rows["R4"]
    if kk["employer_mpf"] != 0 or kk["employee_mpf"] != 0 or abs(kk["salary"] - 617.5) > 0.001:
        raise SystemExit(f"scheme none still charged MPF {kk}")
    if rows["R6"]["hours"] != 0 or rows["R6"]["transfer"] != 0:
        raise SystemExit("the second Kelly took the hours, or 不出糧 still paid")
    if 2 in kelly["days"]:
        raise SystemExit("a rest day was counted")


def test_summary_keeps_the_companies_apart():
    info = parse_month("2026-10")
    rows = [
        {"company": "bg", "name_en": "PERSON A", "name_zh": "甲", "hint": "Kelly", "shop": "S2",
         "join_date": datetime(2020, 1, 5).date(), "pay_this": "Y", "days": {1: 9.5}, "extra_hours": 0,
         "extra_note": "", "hours": 9.5, "total_hours": 9.5, "rate": 65, "salary": 617.5,
         "employer_mpf": 30.88, "employee_mpf": 0, "transfer": 617.5, "bank": "HSBC", "account": "1"},
        {"company": "md", "name_en": "PERSON B", "name_zh": "乙", "hint": "", "shop": "B2",
         "join_date": None, "pay_this": "Y", "days": {2: 8}, "extra_hours": 0, "extra_note": "",
         "hours": 8, "total_hours": 8, "rate": 65, "salary": 520, "employer_mpf": 26,
         "employee_mpf": 26, "transfer": 494, "bank": "BOC", "account": "2"},
    ]
    bg = summary_book(info, "bg", rows, "NB-BG")
    md = summary_book(info, "md", rows, "NB-MD")
    bg_book = load_workbook(pd.io.common.BytesIO(bg))
    md_book = load_workbook(pd.io.common.BytesIO(md))
    bg_text = " ".join(str(cell.value) for row in bg_book.active.iter_rows() for cell in row if cell.value)
    md_text = " ".join(str(cell.value) for row in md_book.active.iter_rows() for cell in row if cell.value)
    if "NB-BG" not in bg_text or "PERSON A" not in bg_text or "乙" in bg_text:
        raise SystemExit("BG summary mixed the companies or dropped the transaction number")
    if "NB-MD" not in md_text or "乙" not in md_text or "PERSON A" in md_text:
        raise SystemExit("MD summary mixed the companies or dropped the transaction number")
    bg_book.close()
    md_book.close()


def test_saved_rate_is_kept():
    home = scratch_dir("pt-save")
    os.environ["PAYROLL_HOME"] = str(home)
    try:
        info = parse_month("2026-11")
        info["system"].mkdir(parents=True, exist_ok=True)
        save_pt_lines(info, [{
            "employee_no": "R1", "rate": 65, "scheme": "不扣強積金", "extra_hours": -0.5,
            "extra_note": "休息", "bank": "HSBC", "account": "006", "pay_this": "否",
        }])
        set_pt_reference(info, "bg", "NB-BG-PT")
        set_pt_reference(info, "md", "NB-MD-PT")
        if pt_reference(info, "bg") != "NB-BG-PT" or pt_reference(info, "md") != "NB-MD-PT":
            raise SystemExit("the two transaction numbers were not stored apart")
        staff = pd.DataFrame([
            _staff_row("R1", "甲", "PERSON A", "Kelly", "Shop - Retail", "兼職", datetime(2020, 1, 5)),
        ])
        row = build_pt(info, staff, _facts([]))[0]
        if row["rate"] != 65 or row["scheme"] != "none" or row["pay_this"] != "N" or row["extra_hours"] != -0.5:
            raise SystemExit(f"saved part-time row was not read back: {row}")
        if pt_reference(info, "bg") != "NB-BG-PT":
            raise SystemExit("saving a person wiped the transaction number")
    finally:
        os.environ.pop("PAYROLL_HOME", None)


def test_summary_print_layout_and_totals():
    info = parse_month("2026-11")
    sample = [
        {"company": "bg", "name_en": f"PERSON {i}", "name_zh": f"員{i}", "hint": "", "shop": "S1",
         "join_date": datetime(2025, 1, 5).date(), "pay_this": "Y", "days": {1: 8.5, 30: 4.0},
         "extra_hours": 0, "extra_note": "", "hours": 12.5, "total_hours": 12.5, "rate": 65,
         "salary": 812.5, "employer_mpf": 40.63, "employee_mpf": 0, "transfer": 812.5,
         "bank": "HSBC", "account": f"001-123456-{i:03d}"}
        for i in range(1, 13)
    ]
    book = load_workbook(pd.io.common.BytesIO(summary_book(info, "bg", sample, "NB-NOV")))
    ws = book.active
    if ws.page_setup.orientation != ws.ORIENTATION_LANDSCAPE or not ws.sheet_properties.pageSetUpPr.fitToPage:
        raise SystemExit("PT summary should default to landscape fit-to-page")
    if ws.page_setup.fitToHeight != 1 or ws.page_setup.fitToWidth != 2:
        raise SystemExit(f"12 staff + total should split 2 pages wide x 1 tall: {ws.page_setup.fitToWidth}x{ws.page_setup.fitToHeight}")
    if ws.print_title_cols != "$A:$A" or ws.print_title_rows != "$1:$3":
        raise SystemExit(f"missing print titles: {ws.print_title_cols} / {ws.print_title_rows}")
    # November has 30 days: row 33 is day 30, row 34 is 其他時數, row 41 is 過數金額
    if ws.cell(33, 1).value != 30 or ws.cell(34, 1).value != "其他時數":
        raise SystemExit(f"November should have 30 day rows: R33={ws.cell(33, 1).value}, R34={ws.cell(34, 1).value}")
    total_col = 14
    if ws.cell(41, 1).value != "過數金額" or abs(float(ws.cell(41, total_col).value) - 812.5 * 12) > 0.01:
        raise SystemExit(f"total transfer mismatch: {ws.cell(41, 1).value} / {ws.cell(41, total_col).value}")
    book.close()


def test_duplicate_nickname_links_after_chinese_name_match():
    info = parse_month("2026-11")
    staff = pd.DataFrame([
        _staff_row("RPT001", "甲一", "PERSON ONE", "Kelly", "S1 - Retail", "兼職", datetime(2020, 1, 5)),
        _staff_row("SPKPT030", "甲二", "PERSON TWO", "Kelly", "S2 - Bread", "兼職", datetime(2026, 11, 16)),
    ])
    facts = pd.DataFrame([
        {"shop": "S1_Retail", "name": "Kelly (PT)", "date": datetime(2026, 11, 1), "roster": "07:30-17:00"},
        {"shop": "S1_Retail", "name": "Kelly (PT)", "date": datetime(2026, 11, 7), "roster": "07:30-17:00"},
        {"shop": "S2_Bread", "name": "甲二 (PT)", "date": datetime(2026, 11, 16), "roster": "07:00-16:00"},
    ])
    rows = _by_number(build_pt(info, staff, facts, pd.DataFrame(columns=["employee_no"])))
    if abs(rows["RPT001"]["hours"] - 19.0) > 0.001:
        raise SystemExit(f"first Kelly lost her hours: {rows['RPT001']}")
    if abs(rows["SPKPT030"]["hours"] - 9.0) > 0.001:
        raise SystemExit(f"second Kelly hours wrong: {rows['SPKPT030']}")


def test_pt_actual_punch_quarter_hour_and_verification():
    from payroll.pay.part_time import save_pt_checks

    home = scratch_dir("pt-verify")
    os.environ["PAYROLL_HOME"] = str(home)
    try:
        info = parse_month("2026-11")
        info["system"].mkdir(parents=True, exist_ok=True)
        staff = pd.DataFrame([
            _staff_row("R1", "甲", "PERSON A", "Kelly", "S1 - Retail", "兼職", datetime(2020, 1, 5)),
        ])
        facts = pd.DataFrame([
            {"shop": "S1_Retail", "name": "Kelly (PT)", "date": "2026-11-01", "roster": "08:30-17:00"},
            {"shop": "S1_Retail", "name": "Kelly (PT)", "date": "2026-11-02", "roster": "15:45-21:45"},
            {"shop": "S1_Retail", "name": "Kelly (PT)", "date": "2026-11-03", "roster": "07:30-17:00"},
            {"shop": "S1_Retail", "name": "Kelly (PT)", "date": "2026-11-04", "roster": "07:30-17:00"},
            {"shop": "S1_Retail", "name": "Kelly (PT)", "date": "2026-11-05", "roster": "08:30-21:15"},
        ])
        days = pd.DataFrame([
            # Early arrival + 2m after end -> exact 8.5h, no flag
            {"Name": "Kelly (PT)", "Date": "2026-11-01", "Roster cell": "08:30-17:00",
             "DAKA in": "8:06", "DAKA out": "17:02", "Status": "正常"},
            # Late 37m -> 5h23m -> 5.25h, flagged
            {"Name": "Kelly (PT)", "Date": "2026-11-02", "Roster cell": "15:45-21:45",
             "DAKA in": "16:22", "DAKA out": "21:45", "Status": "遲到 37 分鐘"},
            # Out 17:06 on 17:00 -> 9.5h, no flag
            {"Name": "Kelly (PT)", "Date": "2026-11-03", "Roster cell": "07:30-17:00",
             "DAKA in": "7:30", "DAKA out": "17:06", "Status": "正常"},
            # Out 17:15 on 17:00 -> no OT for PT, capped at roster 9.5h, no flag
            {"Name": "Kelly (PT)", "Date": "2026-11-04", "Roster cell": "07:30-17:00",
             "DAKA in": "7:28", "DAKA out": "17:15", "Status": "正常"},
            # Missing clock-out flagged in status -> incomplete, defaults to roster 12.75h
            {"Name": "Kelly (PT)", "Date": "2026-11-05", "Roster cell": "08:30-21:15",
             "DAKA in": "8:25", "DAKA out": "13:58", "Status": "下班缺卡"},
        ])
        row = build_pt(info, staff, facts, days=days)[0]
        if row["days"] != {1: 8.5, 2: 5.25, 3: 9.5, 4: 9.5, 5: 12.75}:
            raise SystemExit(f"unexpected PT day hours: {row['days']}")
        if row["unverified"] != 2 or [c["day"] for c in row["checks"]] != [2, 5]:
            raise SystemExit(f"unexpected checks: {row['checks']}")
        if row["checks"][1]["complete"] or row["checks"][1]["punch_hours"] is not None:
            raise SystemExit(f"missing clock-out should be incomplete: {row['checks'][1]}")

        save_pt_checks(info, [
            {"employee_no": "R1", "day": 2, "hours": 5.5, "verified": True},
            {"employee_no": "R1", "day": 5, "hours": 12.75, "verified": True},
        ])
        # Saving PT rate/lines must preserve checks!
        save_pt_lines(info, [{"employee_no": "R1", "rate": 70, "scheme": "mpf", "pay_this": "Y"}])
        after = build_pt(info, staff, facts, days=days)[0]
        if after["unverified"] != 0 or after["days"][2] != 5.5 or after["rate"] != 70:
            raise SystemExit(f"checks were not kept after saving lines: {after}")
        wb = load_workbook(pd.io.common.BytesIO(summary_book(info, "bg", [after], "NB-PT")))
        day1_text = str(wb.active.cell(3 + 1, 2).value or "")
        if day1_text != "(8:06-17:02) 8.5":
            raise SystemExit(f"worked day should show (in-out) hours: {day1_text!r}")
        day5_text = str(wb.active.cell(3 + 5, 2).value or "")
        if "(8:25-13:58) 12.75" not in day5_text or "下班缺卡" not in day5_text:
            raise SystemExit(f"missing punch note should print on summary cell: {day5_text!r}")
        wb.close()
    finally:
        os.environ.pop("PAYROLL_HOME", None)


def test_pt_shop_daily_hour_cap():
    from payroll.pay.part_time import shift_hours
    from payroll.pay.pt_verify import pt_days_and_checks

    days = pd.DataFrame([
        # Capped shop: 12:00-21:45 (9.75h) punched on time -> capped at 9.5h, no alert
        {"Name": "Pat (PT)", "Date": "2026-11-21", "Chosen shop": "S1_Retail", "Roster cell": "12:00-21:45",
         "DAKA in": "11:58", "DAKA out": "21:47", "Status": "正常"},
        # Capped shop: 12:00-21:45 punched 15m late -> capped at 9.5h AND still alerts
        {"Name": "Pat (PT)", "Date": "2026-11-22", "Chosen shop": "S1_Retail", "Roster cell": "12:00-21:45",
         "DAKA in": "12:15", "DAKA out": "21:45", "Status": "遲到 15 分鐘"},
        # Other shop: 12:00-21:45 punched on time -> stays 9.75h, no alert
        {"Name": "Pat (PT)", "Date": "2026-11-23", "Chosen shop": "S2_Retail", "Roster cell": "12:00-21:45",
         "DAKA in": "12:00", "DAKA out": "21:45", "Status": "正常"},
    ])
    day_hours, checks, _punches = pt_days_and_checks(
        days, ["Pat (PT)"], 2026, 11, "R9", {}, shift_hours, max_hours={"S1": 9.5},
    )
    if {k: float(v) for k, v in day_hours.items()} != {21: 9.5, 22: 9.5, 23: 9.75}:
        raise SystemExit(f"unexpected capped day hours: {day_hours}")
    if [c["day"] for c in checks] != [22]:
        raise SystemExit(f"only the late day should alert: {checks}")


def test_pt_reference_locks_once_saved():
    from payroll.pay.part_time import pt_reference, save_pt_checks, save_pt_lines, set_pt_reference

    home = scratch_dir("pt-ref-lock")
    os.environ["PAYROLL_HOME"] = str(home)
    try:
        info = parse_month("2026-11")
        info["system"].mkdir(parents=True, exist_ok=True)
        set_pt_reference(info, "bg", "PT-REF-001")
        if pt_reference(info, "bg") != "PT-REF-001":
            raise SystemExit("PT reference was not saved")
        # Must survive subsequent line/check saves
        save_pt_lines(info, [{"employee_no": "R1", "rate": 65, "scheme": "mpf", "pay_this": "Y"}])
        save_pt_checks(info, [{"employee_no": "R1", "day": 1, "hours": 8.0, "verified": True}])
        if pt_reference(info, "bg") != "PT-REF-001":
            raise SystemExit("PT reference was wiped by later saves")
        # Must refuse overwriting once locked
        blocked = False
        try:
            set_pt_reference(info, "bg", "OTHER123")
        except SystemExit:
            blocked = True
        if not blocked:
            raise SystemExit("saved PT reference should be locked against overwrite")
    finally:
        os.environ.pop("PAYROLL_HOME", None)


if __name__ == "__main__":
    test_hours_rate_and_mpf()
    test_summary_keeps_the_companies_apart()
    test_summary_print_layout_and_totals()
    test_duplicate_nickname_links_after_chinese_name_match()
    test_pt_actual_punch_quarter_hour_and_verification()
    test_pt_shop_daily_hour_cap()
    test_pt_reference_locks_once_saved()
    test_saved_rate_is_kept()
    print("part-time ok")
