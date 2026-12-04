"""Staff numbers, dropdown lists, and pay-table salary edits."""

import os
import sys
import time
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from openpyxl import Workbook
from openpyxl.worksheet.datavalidation import DataValidation
import pandas as pd

from payroll.core.config import parse_month, scratch_dir
from payroll.pay.part_time import load_pt
from payroll.staff.staff import (
    next_employee_no, pick_staff_file, staff_file_day, staff_options, staff_version_path,
)
from payroll.staff.staff_write import salary_history_path, set_hourly_rate, set_monthly_salary


def _workbook(path):
    book = Workbook()
    sheet = book.active
    sheet.title = "BG & MD"
    headers = [
        "員工編號", "中文姓名", "英文姓名", "職位", "部門", "僱傭狀況", "就業形式",
        "入職日期", "離職日期", "性別", "銀行賬號", "身份證號碼",
    ]
    for column, name in enumerate(headers, start=1):
        sheet.cell(5, column, name)
    sheet.cell(6, 1, "B001")
    sheet.cell(6, 2, "甲")
    sheet.cell(6, 4, "店員")
    sheet.cell(6, 5, "Shop - Retail")
    sheet.cell(6, 6, "在職")
    sheet.cell(6, 7, "全職")
    mainland = book.create_sheet("內地勞工")
    for column, name in enumerate(
        ["員工編號", "中文姓名", "職位", "部門", "僱傭狀況", "就業形式", "到職日期", "性別"], start=1,
    ):
        mainland.cell(5, column, name)
    mainland.cell(6, 1, "ESL001")
    mainland.cell(6, 2, "乙")
    mainland.cell(6, 4, "Shop - Retail")
    mainland.cell(6, 5, "在職")
    mainland.cell(6, 6, "24個月")
    lists = book.create_sheet("Sheet2")
    lists.cell(2, 1, "男")
    lists.cell(3, 1, "女")
    lists.cell(2, 6, "全職")
    lists.cell(2, 7, "在職")
    rule = DataValidation(type="list", formula1="=Sheet2!$A$2:$A$3", allow_blank=True)
    rule.add("J6:J30")
    sheet.add_data_validation(rule)
    book.save(path)


def test_numbers_options_and_salary():
    home = scratch_dir("staff-salary")
    os.environ["PAYROLL_HOME"] = str(home)
    try:
        (home / "data").mkdir(parents=True)
        pd.DataFrame([{
            "employee_no": "B001", "staff_id": "243-1", "slip_name": "甲",
            "roster_name": "", "basic_salary": 1000,
        }]).to_excel(home / "data" / "pay_table.xlsx", index=False)
        info = parse_month("2026-10")
        (info["folder"]).mkdir(parents=True, exist_ok=True)
        set_monthly_salary("bg", "B001", 2500)
        saved = pd.read_excel(home / "data" / "pay_table.xlsx")
        if float(saved.iloc[0]["basic_salary"]) != 2500:
            raise SystemExit(f"salary not saved: {saved.iloc[0]['basic_salary']}")
        set_hourly_rate(info, "RPT009", 65)
        lines, _meta = load_pt(info)
        rate = lines[lines["employee_no"].map(str) == "RPT009"]["rate"]
        if rate.empty or float(rate.iloc[0]) != 65:
            raise SystemExit(f"hourly rate {list(rate)}")
        history = pd.read_excel(salary_history_path())
        if len(history) != 2:
            raise SystemExit(f"salary history {len(history)}")
        from payroll.pay.review import apply_pay
        sheet_row = {
            "employee_no": "B001", "slip_name": "甲", "roster_name": "", "basic_salary": 2800,
            "scheme": "mpf", "rent_base": "basic", "rent_rate": 0, "bonus_eligible": "是", "rest_days_month": 4,
        }
        apply_pay([sheet_row], book="bg")
        apply_pay([{**sheet_row, "rest_days_month": 5}], book="bg")
        history = pd.read_excel(salary_history_path())
        latest = history.iloc[-1]
        if len(history) != 3 or float(latest["old"]) != 2500 or float(latest["new"]) != 2800:
            raise SystemExit(f"薪金表 salary history {history.to_dict('records')}")
        staff = pd.DataFrame({"employee_no": ["A001", "A003", "RPT002", "ESL010"]})
        if next_employee_no(staff, "A") != "A004" or next_employee_no(staff, "ESL") != "ESL011":
            raise SystemExit("next employee number")
        book = home / "lists.xlsx"
        _workbook(book)
        options = staff_options(book)
        if options["性別"] != ["男", "女"] or "全職" not in options["就業形式"]:
            raise SystemExit(f"options {options}")
    finally:
        os.environ.pop("PAYROLL_HOME", None)


def test_staff_list_shows_a_salary_saved_after_the_worker_copy():
    home = scratch_dir("staff-pay-copy")
    os.environ["PAYROLL_HOME"] = str(home)
    os.environ["GRAINHR_DATA"] = str(home / "grainhr.db")
    try:
        from payroll.ingest import store
        from payroll.ingest.worker import _import_pay
        from payroll.staff.directory import _pay_and_leave
        (home / "data").mkdir(parents=True)
        pd.DataFrame([{
            "employee_no": "B001", "staff_id": "243-1", "slip_name": "甲",
            "roster_name": "", "basic_salary": 1000,
        }]).to_excel(home / "data" / "pay_table.xlsx", index=False)
        info = parse_month("2026-10")
        _import_pay(info, force=True)
        if store.load_pay(info["key"]) is None:
            raise SystemExit("the worker copy was not saved")
        if _pay_and_leave(info)["B001"]["salary"] != 1000:
            raise SystemExit(_pay_and_leave(info)["B001"])
        time.sleep(0.05)
        set_monthly_salary("bg", "B001", 2500)
        shown = _pay_and_leave(info)["B001"]["salary"]
        if shown != 2500:
            raise SystemExit(f"員工總表 still shows {shown}")
    finally:
        os.environ.pop("PAYROLL_HOME", None)
        os.environ.pop("GRAINHR_DATA", None)


def test_a_mid_month_raise_splits_the_basic_salary():
    from payroll.documents.slip_pdf import slip_content
    from payroll.pay.payroll import salary_segments, split_basic
    from payroll.staff.staff_write import dated_salary_changes

    home = scratch_dir("staff-raise")
    os.environ["PAYROLL_HOME"] = str(home)
    try:
        (home / "data").mkdir(parents=True)
        pd.DataFrame([{
            "employee_no": "B002", "staff_id": "243-2", "slip_name": "丙",
            "roster_name": "", "basic_salary": 15000,
        }]).to_excel(home / "data" / "pay_table.xlsx", index=False)
        set_monthly_salary("bg", "B002", 16000, effective=date(2026, 11, 16))
        changes = dated_salary_changes().get("B002")
        if changes != [(date(2026, 11, 16), 15000.0, 16000.0)]:
            raise SystemExit(changes)
        month = (date(2026, 11, 1), date(2026, 11, 30))
        segments = salary_segments(16000, changes, month[0], *month)
        basic, split = split_basic(segments, 30)
        if basic != 15500 or split.splitlines() != [
            "1/11\u201315/11: ($15,000/30*15) = $7,500.00",
            "16/11\u201330/11: ($16,000/30*15) = $8,000.00",
        ]:
            raise SystemExit((basic, split))
        december = salary_segments(16000, changes, date(2026, 12, 1), date(2026, 12, 1), date(2026, 12, 31))
        if december != [(date(2026, 12, 1), date(2026, 12, 31), 16000)]:
            raise SystemExit(december)
        later = [(date(2026, 12, 1), 15000.0, 16000.0)]
        if salary_segments(16000, later, month[0], *month) != [(month[0], month[1], 15000.0)]:
            raise SystemExit("a raise from 1/12 changed November")
        row = pd.Series({
            "basic_salary": basic, "full_salary": 16000, "month_days": 30, "counted_days": 30,
            "salary_split": split, "net": basic,
        })
        lines = [item for item in slip_content(row, {"year": 2026, "month": 11})["payments"] if "Basic" in item[0]]
        if lines != [("Basic Salary 基本月薪", 15500, split)]:
            raise SystemExit(lines)
    finally:
        os.environ.pop("PAYROLL_HOME", None)


def test_version_name_beats_a_newer_old_file():
    home = scratch_dir("staff-version")
    older = home / "Staff_info_202502.xlsx"
    newer = home / "Staff_info_20261119.xlsx"
    older.write_bytes(b"a")
    newer.write_bytes(b"b")
    now = time.time()
    os.utime(older, (now, now))
    os.utime(newer, (now - 10000, now - 10000))
    if pick_staff_file([older, newer]) != newer:
        raise SystemExit("舊檔名不應因為較新的修改時間而勝出")
    if staff_file_day(home / "notes.xlsx") is not None:
        raise SystemExit("沒有日期的檔名不應有版本日")
    if staff_version_path(home, date(2026, 11, 20)).name != "Staff_info_20261120.xlsx":
        raise SystemExit("今天的版本檔名不對")
    missing = home / "Staff_info_20261120.xlsx"
    current = home / "Staff_info_20261123.xlsx"
    current.write_bytes(b"c")
    if pick_staff_file([missing, current]) != current:
        raise SystemExit("已經不在的舊員工檔不應被打開")


if __name__ == "__main__":
    test_numbers_options_and_salary()
    test_staff_list_shows_a_salary_saved_after_the_worker_copy()
    test_a_mid_month_raise_splits_the_basic_salary()
    test_version_name_beats_a_newer_old_file()
    print("staff write ok")
