"""Cache, safe Excel writes, aliases, the month checklist, and the pay audit."""

import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
HOME = ROOT / "_tmp" / "improvements"
if HOME.exists():
    shutil.rmtree(HOME)
HOME.mkdir(parents=True)
COMPANY = HOME / "company.toml"
example = (ROOT / "company.example.toml").read_text(encoding="utf-8")
COMPANY.write_text(example.replace("private = false", "private = true"), encoding="utf-8")
os.environ["PAYROLL_HOME"] = str(HOME)
os.environ["PAYROLL_COMPANY"] = str(COMPANY)
os.environ["GRAINHR_DB"] = str(HOME / "staff.db")
os.environ.pop("PAYROLL_STAFF", None)
os.environ.pop("PAYROLL_DEMO", None)

import pandas as pd
from openpyxl import Workbook

from payroll.attendance.lateness import link_groups
from payroll.attendance.matching import unmatched_names
from payroll.attendance.today import _alias_punches
from payroll.core.aliases import set_name_alias
from payroll.core.config import parse_month
from payroll.core.excel_io import read_excel, save_excel
from payroll.core.settings import app_version, group_label, load, name_aliases, role_for, shop_label
from payroll.pay.review import apply_review
from payroll.staff.staff import clear_staff_cache, load_staff
from app.state import mark_late_checked, month_progress


def _fail(message):
    raise SystemExit(message)


def test_labels_and_roles():
    load.cache_clear()
    if shop_label("S5_Shop") != "Shop 5 retail":
        _fail(shop_label("S5_Shop"))
    if shop_label("not-a-shop") != "not-a-shop":
        _fail("unknown shop should stay unchanged")
    if group_label("bg_prod") != "Bakery A production":
        _fail(group_label("bg_prod"))
    if role_for("user") != "admin":
        _fail("named admin should stay admin")
    if role_for("someone-else") != "hr":
        _fail("a private company should treat an unknown person as hr")
    if app_version() != (ROOT / "VERSION").read_text(encoding="utf-8-sig").strip():
        _fail(app_version())


def test_alias_links_a_roster_name():
    load.cache_clear()
    set_name_alias("甲", "B001")
    load.cache_clear()
    if name_aliases().get("甲") != "B001":
        _fail(name_aliases())
    set_name_alias("甲", "B002")
    if name_aliases().get("甲") != "B002":
        _fail("alias should replace the previous employee")
    staff = [{
        "employee_no": "B002", "name_zh": "甲", "name_en": "", "roster_hint": "",
        "department": "Bread", "employment": "全職", "position": "Baker", "sheet": "", "active": True,
    }]
    linked = link_groups(["甲"], staff, None, None)
    if linked["甲"]["employee_no"] != "B002":
        _fail(linked)
    roster_left, daka_left = unmatched_names(["甲", "乙"], ["甲", "丙"], linked)
    if roster_left != ["乙"] or daka_left != ["丙"]:
        _fail((roster_left, daka_left))
    punches = {("丙", "2026-10-01"): {"in": "09:12"}, "__names__": {"丙"}}
    set_name_alias("丙", "乙")
    copied = _alias_punches(punches, ["乙"])
    if copied.get(("乙", "2026-10-01"), {}).get("in") != "09:12":
        _fail(copied)


def test_excel_cache_and_replace():
    path = HOME / "book.xlsx"
    frame = pd.DataFrame([{"employee_no": "B001"}])
    save_excel(path, frame)
    if path.with_name(f".{path.name}.tmp").exists():
        _fail("temp workbook was left behind")
    first = read_excel(path)
    second = read_excel(path)
    if list(first["employee_no"]) != ["B001"] or list(second["employee_no"]) != ["B001"]:
        _fail("cached read changed the rows")
    save_excel(path, pd.DataFrame([{"employee_no": "B009"}]))
    third = read_excel(path)
    if list(third["employee_no"]) != ["B009"]:
        _fail("a new save should be read back")


def _staff_book(path, number):
    book = Workbook()
    first = book.active
    first.title = "BG & MD"
    second = book.create_sheet("內地勞工")
    for sheet in (first, second):
        sheet.append(["員工編號", "中文姓名", "僱傭狀況"])
    first.append([number, "甲", "在職"])
    book.save(path)


def test_staff_cache_follows_the_file():
    path = HOME / "Staff_info_test.xlsx"
    _staff_book(path, "B001")
    os.environ["PAYROLL_STAFF"] = str(path)
    clear_staff_cache()
    first = load_staff(path)
    second = load_staff(path)
    if list(first["employee_no"]) != ["B001"] or list(second["employee_no"]) != ["B001"]:
        _fail("staff cache returned the wrong person")
    if second.attrs.get("source") != str(path):
        _fail("staff cache dropped the source path")
    _staff_book(path, "B007")
    third = load_staff(path)
    if list(third["employee_no"]) != ["B007"]:
        _fail("staff cache kept the old file")


def test_month_checklist_and_audit():
    info = parse_month("2026-10")
    info["daka"].parent.mkdir(parents=True, exist_ok=True)
    info["daka"].write_text("name,date\n", encoding="utf-8")
    rows = dict(month_progress(info))
    if rows.get("DAKA 已上傳") is not True or rows.get("遲到已核對") is not False:
        _fail(rows)
    mark_late_checked(info)
    rows = dict(month_progress(info))
    if rows.get("遲到已核對") is not True:
        _fail(rows)
    adjustments = HOME / "adjustments.xlsx"
    save_excel(adjustments, sheets={
        "lines": pd.DataFrame([{"staff_id": "S1", "manual_delta": 0, "note": ""}]),
        "meta": pd.DataFrame([{"pay_date": ""}]),
    })
    from datetime import datetime
    started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    apply_review({"key": "2026-10", "adjustments": adjustments}, [{
        "staff_id": "S1", "manual_delta": 12, "slip_name": "甲",
    }])
    from payroll.ingest.worker import _export_saved
    _export_saved()
    audit = pd.read_excel(HOME / "data" / "payroll_audit.xlsx")
    hit = audit[
        audit["field"].astype(str).eq("manual_delta")
        & audit["staff_id"].astype(str).eq("S1")
        & audit["time"].astype(str).ge(started)
    ]
    if len(hit) != 1 or str(hit.iloc[0]["new"]) not in {"12", "12.0"}:
        _fail(hit.to_dict("records"))
    if str(hit.iloc[0]["old"]) not in {"0", "0.0"}:
        _fail(hit.iloc[0].to_dict())
    apply_review({"key": "2026-10", "adjustments": adjustments}, [{
        "staff_id": "S1", "manual_delta": 12,
    }])
    _export_saved()
    again = pd.read_excel(HOME / "data" / "payroll_audit.xlsx")
    logged = again[
        again["field"].astype(str).eq("manual_delta")
        & again["staff_id"].astype(str).eq("S1")
        & again["time"].astype(str).ge(started)
    ]
    if len(logged) != 1:
        _fail("the same adjustment was logged twice")


def test_export_leave_presence_and_paths():
    import time
    from datetime import date
    from io import BytesIO
    from openpyxl import load_workbook
    from app.presence import active, beat, leave
    from app.state import data_warnings
    from app.views.leave import leave_visible
    from app.views.staff import export_file_name, export_workbook_bytes
    from payroll.core import settings
    from payroll.core.settings import configured_paths, paths_for

    rows = [
        {"employee_no": "A001", "name_zh": "甲", "status": "在職", "pay_basis": "月薪",
         "group": "admin", "group_label": "寫字樓", "salary": 100, "bank_name": "銀行甲"},
        {"employee_no": "B002", "name_zh": "乙", "status": "在職", "pay_basis": "月薪",
         "group": "bg_prod", "group_label": "工場", "salary": 200, "bank_name": "銀行乙"},
        {"employee_no": "P003", "name_zh": "丙", "status": "在職", "pay_basis": "時薪",
         "group": "bg_prod", "group_label": "工場", "salary": 50},
        {"employee_no": "B009", "name_zh": "丁", "status": "已離職", "pay_basis": "月薪",
         "group": "bg_prod", "group_label": "工場", "salary": 80, "leave_date": "2026-01-01"},
        {"employee_no": "P010", "name_zh": "戊", "status": "已離職", "pay_basis": "時薪",
         "group": "bg_prod", "group_label": "工場", "salary": 40, "leave_date": "2026-02-01"},
    ]
    record = Workbook()
    record.active.title = "BG & MD"
    record.active.append(["員工編號", "中文姓名"])
    record.active.append(["B002", "乙"])
    packed = BytesIO()
    record.save(packed)
    book = load_workbook(BytesIO(export_workbook_bytes(rows, "hr", packed.getvalue())))
    if book.sheetnames != ["在職全職", "兼職", "已離職", "已離職兼職", "BG & MD"]:
        _fail(book.sheetnames)
    full = list(book["在職全職"].iter_rows(values_only=True))
    headers = list(full[0])
    salary_at = headers.index("薪金")
    name_at = headers.index("中文姓名")
    bank_at = headers.index("銀行名稱")
    by_name = {row[name_at]: row for row in full[1:]}
    if set(by_name) != {"乙", "甲"}:
        _fail(list(by_name))
    if by_name["甲"][salary_at] not in (None, "") or by_name["甲"][bank_at] not in (None, ""):
        _fail(by_name["甲"])
    if by_name["乙"][salary_at] != 200:
        _fail(by_name["乙"])
    if book["在職全職"].freeze_panes != "A2":
        _fail(book["在職全職"].freeze_panes)
    part = [row[0] for row in book["兼職"].iter_rows(values_only=True)]
    left = [row[0] for row in book["已離職"].iter_rows(values_only=True)]
    left_part = [row[0] for row in book["已離職兼職"].iter_rows(values_only=True)]
    record_names = [row[1] for row in book["BG & MD"].iter_rows(values_only=True)]
    if part != ["員工編號", "P003"] or left != ["員工編號", "B009"] or left_part != ["員工編號", "P010"]:
        _fail((part, left, left_part))
    if record_names != ["中文姓名", "乙"]:
        _fail(record_names)
    if export_file_name(date(2026, 12, 2)) != "員工總表_20261202.xlsx":
        _fail(export_file_name(date(2026, 12, 2)))
    if leave_visible({"status": "已離職", "leave_date": "2026-11-01"}, 2026, 12) != "hide":
        _fail("someone who left before the month was shown")
    if leave_visible({"status": "已離職", "leave_date": "2026-12-05"}, 2026, 12) != "leaving":
        _fail("someone leaving this month was not marked")
    if leave_visible({"status": "在職"}, 2026, 12) != "show":
        _fail("current staff were hidden")
    beat("員工總表", "2026年12月", user="tester")
    if not any(person.get("user") == "tester" and person.get("page") == "員工總表" for person in active()):
        _fail(active())
    leave("tester")
    if any(person.get("user") == "tester" for person in active()):
        _fail("logout left the presence file")
    present = HOME / "rosters_a"
    missing = HOME / "rosters_missing"
    present.mkdir()
    body = COMPANY.read_text(encoding="utf-8").replace(
        'roster_copies = ""',
        "roster_copies = ['" + str(present) + "', '" + str(missing) + "']",
    )
    listed = HOME / "listed.toml"
    listed.write_text(body, encoding="utf-8")
    os.environ["PAYROLL_COMPANY"] = str(listed)
    settings._loaded["path"] = None
    settings._loaded["stamp"] = None
    settings._loaded["data"] = None
    try:
        found = paths_for("roster_copies")
        if found != [present]:
            _fail(found)
        flags = dict((str(path), exists) for path, exists in configured_paths("roster_copies"))
        if flags.get(str(missing)) is not False:
            _fail(flags)
        inbox = HOME / "daka_inbox"
        inbox.mkdir(exist_ok=True)
        stale = inbox / "old.csv"
        stale.write_text("姓名,日期\n", encoding="utf-8")
        old = time.time() - 3 * 60 * 60
        os.utime(stale, (old, old))
        notes = "\n".join(data_warnings())
        if str(missing) not in notes or "old.csv" not in notes:
            _fail(notes)
    finally:
        os.environ["PAYROLL_COMPANY"] = str(COMPANY)
        settings._loaded["path"] = None
        settings._loaded["stamp"] = None
        settings._loaded["data"] = None
        stale = HOME / "daka_inbox" / "old.csv"
        if stale.exists():
            stale.unlink()


def test_a_variant_roster_spelling_links_and_a_chosen_month_stays():
    from app.state import chosen_month
    from payroll.core.names import match_roster_name
    from payroll.pay.payroll import _link_office
    from payroll.staff.staff import pay_table_path
    options = ["2026-11", "2026-12"]
    if chosen_month(options, "2026-12", "2026-11") != "2026-11":
        _fail("November was replaced by the latest month")
    if chosen_month(options, "2026-12", None) != "2026-12":
        _fail(chosen_month(options, "2026-12", None))
    from app.state import remember_month, saved_month
    remember_month("month-tester", "2026-11")
    if saved_month("month-tester") != "2026-11":
        _fail(saved_month("month-tester"))
    if chosen_month(options, "2026-12", saved_month("month-tester")) != "2026-11":
        _fail("a refresh forgot November")
    if match_roster_name("測試羨", "", "", ["測試羡"]) != "測試羡":
        _fail("羨 and 羡 were treated as different people")
    table = pd.DataFrame([
        {"employee_no": "P006", "slip_name": "測試羨", "roster_name": ""},
        {"employee_no": "P001", "slip_name": "另一人", "roster_name": ""},
    ])
    linked = _link_office(table, pd.DataFrame([{"name": "測試羡"}]), "md")
    if linked.iloc[0]["roster_name"] != "測試羡" or str(linked.iloc[1]["roster_name"]):
        _fail(linked[["slip_name", "roster_name"]].to_dict("records"))
    saved = pd.read_excel(pay_table_path("md"), dtype=str)
    if str(saved.iloc[0]["roster_name"]) != "測試羡":
        _fail(saved.to_dict("records"))


def test_log_file():
    from app.errors import log_path, write_log
    write_log("improvement check")
    text = log_path().read_text(encoding="utf-8")
    if "improvement check" not in text or log_path().name != "grainhr.log":
        _fail(text)


if __name__ == "__main__":
    test_labels_and_roles()
    test_alias_links_a_roster_name()
    test_excel_cache_and_replace()
    test_staff_cache_follows_the_file()
    test_month_checklist_and_audit()
    test_export_leave_presence_and_paths()
    test_a_variant_roster_spelling_links_and_a_chosen_month_stays()
    test_log_file()
    print("improvements ok")
