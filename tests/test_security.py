"""Office-pay leaks, formula text, login failures, and the pay change log."""

import io
import os
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from streamlit.errors import StreamlitSecretNotFoundError

from app.auth import classify_secrets
from app.components.chips import _chip_html
from payroll.core.excel_io import guard_xlsx, safe_cell, safe_frame
from payroll.pay.run import allowed_books


def _fail(message):
    raise SystemExit(message)


def test_zip_keeps_out_files_that_were_not_listed():
    from app.views.records import zip_named
    folder = ROOT / "_tmp" / "security-zip"
    folder.mkdir(parents=True, exist_ok=True)
    shop = folder / "payslips.docx"
    office = folder / "payslips_admin.xlsx"
    shop.write_bytes(b"shop")
    office.write_bytes(b"office")
    packed = zipfile.ZipFile(io.BytesIO(zip_named([shop])))
    names = packed.namelist()
    if names != ["payslips.docx"]:
        _fail(names)


def test_the_server_will_not_make_office_slips_for_hr():
    saved = os.environ.get("GRAINHR_SERVER")
    try:
        os.environ.pop("GRAINHR_SERVER", None)
        if allowed_books(("bg", "admin"), role="hr") != ("bg",):
            _fail("a PC copy made office slips for hr")
        os.environ["GRAINHR_SERVER"] = "1"
        if allowed_books(("bg", "md", "admin"), role="hr") != ("bg", "md"):
            _fail(allowed_books(("bg", "md", "admin"), role="hr"))
        if allowed_books(("bg", "admin"), role="none") != ("bg",):
            _fail("an unlisted server user was allowed to make office slips")
        if allowed_books(None, role="admin") != ("bg", "md", "admin"):
            _fail(allowed_books(None, role="admin"))
    finally:
        if saved is None:
            os.environ.pop("GRAINHR_SERVER", None)
        else:
            os.environ["GRAINHR_SERVER"] = saved


def test_formula_text_is_not_a_formula():
    import pandas as pd
    if safe_cell("=1+1") != "'=1+1" or safe_cell("12") != "12":
        _fail(safe_cell("=1+1"))
    frame = safe_frame(pd.DataFrame([{"name": "+cmd", "amount": 10}]))
    if frame.loc[0, "name"] != "'+cmd" or frame.loc[0, "amount"] != 10:
        _fail(frame.to_dict("records"))
    folder = ROOT / "_tmp" / "security-xlsx"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "cells.xlsx"
    pd.DataFrame([{"name": "=1+1"}]).to_excel(path, index=False)
    guard_xlsx(path)
    from openpyxl import load_workbook
    cell = load_workbook(path).active["A2"]
    if cell.data_type == "f" or not cell.quotePrefix:
        _fail((cell.value, cell.data_type, cell.quotePrefix))


def test_html_cannot_break_out():
    html = _chip_html('<img onerror="x">', "ok")
    if "<img" in html or "&lt;img" not in html:
        _fail(html)


def test_a_broken_secrets_file_is_not_treated_as_no_login():
    if classify_secrets(lambda: True) != "on" or classify_secrets(lambda: False) != "off":
        _fail("a readable secrets file was classified wrongly")

    def missing():
        raise StreamlitSecretNotFoundError("none", error_id="no-secrets-found")

    def broken():
        raise StreamlitSecretNotFoundError("bad", error_id="failed-parsing-secrets-file")

    def unexpected():
        raise RuntimeError("boom")

    if classify_secrets(missing) != "off" or classify_secrets(broken) != "broken":
        _fail("a damaged secrets file would leave the app open")
    if classify_secrets(unexpected) != "broken":
        _fail(classify_secrets(unexpected))


def test_server_unknown_user_is_not_an_admin():
    from payroll.core.settings import role_for
    saved = os.environ.get("GRAINHR_SERVER")
    try:
        os.environ["GRAINHR_SERVER"] = "1"
        if role_for("not-a-real-user") != "none":
            _fail(role_for("not-a-real-user"))
    finally:
        if saved is None:
            os.environ.pop("GRAINHR_SERVER", None)
        else:
            os.environ["GRAINHR_SERVER"] = saved


def test_a_staff_backup_outside_the_folder_is_refused():
    from payroll.staff.staff import clear_staff_cache, load_staff
    from payroll.staff.staff_write import add_staff, edit_staff
    from payroll.staff.store import list_snapshots, restore_snapshot

    home = ROOT / "_tmp" / "restore"
    if home.exists():
        import shutil
        shutil.rmtree(home)
    home.mkdir(parents=True)
    saved = {key: os.environ.get(key) for key in ("PAYROLL_HOME", "PAYROLL_STAFF", "GRAINHR_DB")}
    os.environ["PAYROLL_HOME"] = str(home)
    os.environ["GRAINHR_DB"] = str(home / "staff.db")
    os.environ["PAYROLL_STAFF"] = str(home / "missing.xlsx")
    clear_staff_cache()
    outside = home / "other.db"
    outside.write_bytes(b"nope")
    try:
        try:
            restore_snapshot(outside)
        except SystemExit:
            pass
        else:
            _fail("a file outside the backup folder was restored")
        add_staff("BG & MD", "E001", "甲", {"職位": "店員", "僱傭狀況": "在職"})
        copies = list_snapshots()
        if len(copies) != 1:
            _fail([path.name for path in copies])
        edit_staff("BG & MD", "E001", "甲", {"職位": "店長"})
        restore_snapshot(copies[0])
        person = load_staff()
        row = person[person["employee_no"].map(str) == "E001"].iloc[0]
        if str(row["position"]) != "店員":
            _fail(row["position"])
    finally:
        clear_staff_cache()
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_a_salary_change_records_who_did_it():
    import pandas as pd
    from payroll.core.config import home
    from payroll.pay.review import log_changes
    os.environ["PAYROLL_HOME"] = str(ROOT / "_tmp" / "security-audit")
    home().mkdir(parents=True, exist_ok=True)
    path = home() / "data" / "payroll_audit.xlsx"
    if path.exists():
        path.unlink()
    from datetime import datetime
    started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    log_changes("2026-10", "S1", [("basic_salary", "100", "120")])
    log_changes("2026-10", "S1", [("basic_salary", "120", "120")])
    from payroll.ingest.worker import _export_saved
    _export_saved()
    found = pd.read_excel(path, engine="openpyxl")
    found = found[
        found["field"].astype(str).eq("basic_salary")
        & found["staff_id"].astype(str).eq("S1")
        & found["time"].astype(str).ge(started)
    ]
    row = found.iloc[0]
    if len(found) != 1 or str(row["new"]) != "120" or not str(row["user"]):
        _fail(found.to_dict("records"))


def test_hr_cannot_see_an_office_early_payment():
    from payroll.pay.early import visible_to
    people = [{"book": "bg", "name": "甲"}, {"book": "admin", "name": "乙"}, {"book": "md", "name": "丙"}]
    shown = [person["book"] for person in visible_to(people, "hr")]
    if shown != ["bg", "md"]:
        _fail(shown)
    if len(visible_to(people, "admin")) != 3:
        _fail("an admin lost the office payment")


def test_office_pay_follows_the_pay_table_as_well_as_the_department():
    from payroll.core.access import scrub_office_row
    on_office_table = {"group": "", "book": "寫字樓", "employee_no": "A9", "salary": 18000, "bank_account": "1"}
    hidden = scrub_office_row(on_office_table, "hr", {"A9"})
    if hidden["salary"] is not None or hidden["bank_account"] is not None:
        _fail(f"office pay table person showed pay: {hidden}")
    by_book = scrub_office_row({"group": "bg_retail", "book_key": "admin", "salary": 18000}, "hr", set())
    if by_book["salary"] is not None:
        _fail(f"office book person showed pay: {by_book}")
    shop = scrub_office_row({"group": "bg_retail", "employee_no": "B9", "salary": 15000}, "hr", {"A9"})
    if shop["salary"] != 15000:
        _fail(shop)
    if scrub_office_row(on_office_table, "admin", {"A9"})["salary"] != 18000:
        _fail("an admin lost office pay")


def test_audit_hides_office_lines_logged_by_employee_number():
    import pandas as pd

    from payroll.core.access import visible_audit
    audit = pd.DataFrame([
        {"staff_id": "A9", "field": "early_pay", "new": "2026-12-04"},
        {"staff_id": "197-9", "field": "basic_salary", "new": "18000"},
        {"staff_id": "243-9", "field": "basic_salary", "new": "15000"},
    ])
    shown = visible_audit(audit, "hr", {"197-9", "A9", "nan"})
    if list(shown["staff_id"]) != ["243-9"]:
        _fail(shown.to_dict("records"))


def test_hr_cannot_change_office_pay():
    from payroll.core import access
    from payroll.pay.review import apply_pay, apply_review, set_allowances
    from payroll.staff.staff import add_new_joiner
    from payroll.staff.staff_write import set_monthly_salary

    saved = access.viewer_role
    access.viewer_role = lambda: "hr"
    try:
        attempts = [
            lambda: set_monthly_salary("admin", "A9", 20000),
            lambda: apply_pay([], book="admin"),
            lambda: apply_review({"book": "admin"}, []),
            lambda: set_allowances(None, "admin", "A9", 100, 100),
            lambda: add_new_joiner(None, "A9", "陳大文", 20000, "mpf", "", book="admin"),
        ]
        for attempt in attempts:
            try:
                attempt()
            except SystemExit as error:
                if "管理員" not in str(error):
                    _fail(f"wrong refusal: {error}")
            else:
                _fail("hr changed office pay")
    finally:
        access.viewer_role = saved


if __name__ == "__main__":
    test_office_pay_follows_the_pay_table_as_well_as_the_department()
    test_audit_hides_office_lines_logged_by_employee_number()
    test_hr_cannot_change_office_pay()
    test_zip_keeps_out_files_that_were_not_listed()
    test_the_server_will_not_make_office_slips_for_hr()
    test_formula_text_is_not_a_formula()
    test_html_cannot_break_out()
    test_a_broken_secrets_file_is_not_treated_as_no_login()
    test_server_unknown_user_is_not_an_admin()
    test_a_staff_backup_outside_the_folder_is_refused()
    test_a_salary_change_records_who_did_it()
    test_hr_cannot_see_an_office_early_payment()
    print("security ok")
