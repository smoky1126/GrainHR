"""Staff rows live in the database. Excel is only an import and an export."""

import os
import sys
import threading
from datetime import date
from io import BytesIO
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from openpyxl import Workbook, load_workbook

from payroll.core.config import scratch_dir
from payroll.staff.directory import staff_group
from payroll.staff.staff import _as_date, _text, clear_staff_cache, load_staff, staff_options
from payroll.staff.staff_write import add_staff, edit_staff, resign_staff
from payroll.staff.store import (
    change_rows, export_workbook, import_from_excel, list_snapshots, revision,
)


def _fail(message):
    raise SystemExit(message)


def _workbook(path):
    book = Workbook()
    sheet = book.active
    sheet.title = "BG & MD"
    sheet["A1"] = "list"
    headers = ["員工編號", "中文姓名", "職位", "部門", "僱傭狀況", "入職日期", "銀行賬號", "銀行名稱"]
    for column, name in enumerate(headers, start=1):
        sheet.cell(5, column, name)
    sheet.cell(6, 1, "E001")
    sheet.cell(6, 2, "甲")
    sheet.cell(6, 3, "店員")
    sheet.cell(6, 4, "Shop - Retail")
    sheet.cell(6, 5, "在職")
    sheet.cell(6, 6, date(2024, 1, 15))
    sheet.cell(6, 7, "11112222")
    sheet.cell(6, 8, "銀行甲")
    sheet.cell(7, 1, "X009")
    sheet.cell(7, 2, "乙")
    sheet.cell(7, 3, "文員")
    sheet.cell(7, 4, "Office - Administration")
    sheet.cell(7, 5, "在職")
    sheet.cell(7, 6, date(2020, 5, 2))
    sheet.cell(7, 7, "33334444")
    sheet.cell(7, 8, "銀行乙")
    mainland = book.create_sheet("內地勞工")
    for column, name in enumerate(
        ["員工編號", "中文姓名", "職位", "部門", "僱傭狀況", "到職日期"], start=1,
    ):
        mainland.cell(5, column, name)
    mainland.cell(6, 1, "M001")
    mainland.cell(6, 2, "丙")
    mainland.cell(6, 3, "技工")
    mainland.cell(6, 4, "Shop - Retail")
    mainland.cell(6, 5, "在職")
    mainland.cell(6, 6, date(2023, 3, 1))
    lists = book.create_sheet("Sheet2")
    lists.cell(1, 1, "男")
    lists.cell(2, 1, "女")
    lists.cell(1, 6, "全職")
    book.save(path)


def _people(frame):
    return {
        _text(row["employee_no"]): row
        for _, row in frame.iterrows()
    }


def _same(left, right):
    a = _people(left)
    b = _people(right)
    if set(a) != set(b):
        _fail((set(a), set(b)))
    for number in a:
        for column in ("name_zh", "position", "department", "status", "bank_account"):
            if _text(a[number][column]) != _text(b[number][column]):
                _fail((number, column, a[number][column], b[number][column]))
        if _as_date(a[number]["join_date"]) != _as_date(b[number]["join_date"]):
            _fail((number, a[number]["join_date"], b[number]["join_date"]))


def _bank(payload, number):
    book = load_workbook(BytesIO(payload))
    grid = book["BG & MD"]
    headers = [cell.value for cell in grid[1]]
    account = headers.index("銀行賬號")
    for row in grid.iter_rows(min_row=2, values_only=True):
        if _text(row[0]) == number:
            book.close()
            return _text(row[account])
    book.close()
    _fail(number)


def test_import_edit_export_and_two_saves():
    home = scratch_dir("staff-store")
    saved = {key: os.environ.get(key) for key in ("PAYROLL_HOME", "PAYROLL_STAFF", "GRAINHR_DB")}
    os.environ["PAYROLL_HOME"] = str(home)
    os.environ["GRAINHR_DB"] = str(home / "staff.db")
    os.environ["PAYROLL_STAFF"] = str(home / "missing.xlsx")
    clear_staff_cache()
    try:
        path = home / "Staff_info_20260101.xlsx"
        _workbook(path)
        import_from_excel(path)
        try:
            import_from_excel(path)
        except SystemExit as error:
            if "已經在系統裡" not in str(error):
                _fail(error)
        else:
            _fail("a second import should be refused")
        _same(load_staff(path), load_staff())
        options = staff_options()
        if options["性別"] != ["男", "女"] or "全職" not in options["就業形式"]:
            _fail(options)
        if "Shop - Retail" not in options["部門"]:
            _fail(options["部門"])
        before = revision()
        edit_staff("BG & MD", "E001", "甲", {"職位": "店長", "身份證號碼": "Z123456(7)"})
        if revision() != before + 1:
            _fail(revision())
        people = _people(load_staff())
        if _text(people["E001"]["position"]) != "店長" or _text(people["X009"]["position"]) != "文員":
            _fail("one save changed the other person")
        if _text(people["E001"]["hkid"]) != "Z123456(7)":
            _fail("hkid was not stored")
        secret = [row for row in change_rows("E001") if row["field"] == "身份證號碼"]
        if not secret or secret[0]["new"] != "已更改" or "Z123" in secret[0]["new"] or "Z123" in secret[0]["old"]:
            _fail(secret)
        resign_staff("內地勞工", "M001", "丙", "2026-11-21")
        left = _people(load_staff())["M001"]
        if _text(left["status"]) != "已離職" or _as_date(left["leave_date"]) != date(2026, 11, 21):
            _fail((left["status"], left["leave_date"]))
        try:
            add_staff("BG & MD", "E001", "甲", {"職位": "店員", "僱傭狀況": "在職"})
        except SystemExit as error:
            if "已有在職紀錄" not in str(error):
                _fail(error)
        else:
            _fail("an active person was added twice")
        errors = []
        barrier = threading.Barrier(2)

        def _save(number, name, title):
            try:
                barrier.wait(timeout=5)
                edit_staff("BG & MD", number, name, {"職位": title})
            except BaseException as error:
                errors.append(error)

        threads = [
            threading.Thread(target=_save, args=("E001", "甲", "主任")),
            threading.Thread(target=_save, args=("X009", "乙", "會計")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=40)
        if errors or any(thread.is_alive() for thread in threads):
            _fail(errors)
        people = _people(load_staff())
        if _text(people["E001"]["position"]) != "主任" or _text(people["X009"]["position"]) != "會計":
            _fail((people["E001"]["position"], people["X009"]["position"]))
        if len(list_snapshots()) != 1:
            _fail([path.name for path in list_snapshots()])
        exported = export_workbook("admin", staff_group)
        copy = home / "exported.xlsx"
        copy.write_bytes(exported)
        clear_staff_cache()
        _same(load_staff(), load_staff(copy))
        if _bank(exported, "X009") != "33334444" or _bank(exported, "E001") != "11112222":
            _fail("admin export dropped a bank account")
        hidden = export_workbook("hr", staff_group)
        if _bank(hidden, "X009") != "" or _bank(hidden, "E001") != "11112222":
            _fail((_bank(hidden, "X009"), _bank(hidden, "E001")))
        import zipfile
        with zipfile.ZipFile(BytesIO(hidden)) as packed:
            xml = "\n".join(
                packed.read(name).decode("utf-8", errors="ignore") for name in packed.namelist()
            )
        if "33334444" in xml or "銀行乙" in xml:
            _fail("office bank details are still in the HR export")
    finally:
        clear_staff_cache()
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_optional_email_and_mainland_briefing():
    from payroll.staff.staff import briefing_code, clear_staff_cache, load_staff
    from payroll.staff.staff_write import add_staff, edit_staff
    from payroll.staff.store import import_from_excel

    if briefing_code(["簡介會", "", "員工編號"], ["", "ELS2024-1", "ESL001"]) != "ELS2024-1":
        _fail("briefing code was not read from the untitled column")
    home = scratch_dir("staff-briefing")
    saved = {key: os.environ.get(key) for key in ("PAYROLL_HOME", "PAYROLL_STAFF", "GRAINHR_DB")}
    os.environ["PAYROLL_HOME"] = str(home)
    os.environ["GRAINHR_DB"] = str(home / "staff.db")
    os.environ["PAYROLL_STAFF"] = str(home / "missing.xlsx")
    clear_staff_cache()
    try:
        path = home / "Staff_info_20260101.xlsx"
        book = Workbook()
        sheet = book.active
        sheet.title = "BG & MD"
        for column, name in enumerate(["員工編號", "中文姓名", "僱傭狀況", "個人電郵"], start=1):
            sheet.cell(5, column, name)
        sheet.cell(6, 1, "A001")
        sheet.cell(6, 2, "甲")
        sheet.cell(6, 3, "在職")
        mainland = book.create_sheet("內地勞工")
        for column, name in enumerate(["簡介會", None, "員工編號", "中文姓名", "僱傭狀況"], start=1):
            if name:
                mainland.cell(5, column, name)
        mainland.cell(6, 2, "ELS2024-1")
        mainland.cell(6, 3, "ESL001")
        mainland.cell(6, 4, "乙")
        mainland.cell(6, 5, "已離職")
        book.save(path)
        import_from_excel(path)
        clear_staff_cache()
        people = _people(load_staff())
        if _text(people["ESL001"]["briefing"]) != "ELS2024-1":
            _fail(people["ESL001"].get("briefing"))
        if _text(people["A001"].get("email")) != "":
            _fail("a blank email should stay blank")
        add_staff("BG & MD", "A010", "丙", {"僱傭狀況": "在職", "個人電郵": ""})
        clear_staff_cache()
        added = _people(load_staff())["A010"]
        if _text(added.get("email")) != "":
            _fail(added.get("email"))
        from app.views.staff import _same_name
        add_staff("BG & MD", "A011", "甲", {"僱傭狀況": "在職", "英文姓名": "Kam"})
        clear_staff_cache()
        if _same_name(load_staff(), "A012", "甲") != "A001、A011":
            _fail(_same_name(load_staff(), "A012", "甲"))
        edit_staff("BG & MD", "A011", "甲", {"中文姓名": "陳大文", "職位": "店員"})
        clear_staff_cache()
        renamed = load_staff()
        names = renamed.loc[renamed["employee_no"] == "A011", "name_zh"].tolist()
        if names != ["陳大文"] or _same_name(renamed, "A012", "甲") != "A001":
            _fail(names)
        if _text(_people(renamed)["A011"]["position"]) != "店員":
            _fail("the other change was lost when the name changed")
    finally:
        clear_staff_cache()
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


if __name__ == "__main__":
    test_import_edit_export_and_two_saves()
    test_optional_email_and_mainland_briefing()
    print("staff store ok")
