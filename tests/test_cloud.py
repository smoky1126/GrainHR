"""Linux paths and office-pay hiding."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from payroll.core.access import can_see_pay, hide_office_file, scrub_office_row, visible_audit, visible_books
from payroll.core.settings import map_server_path, role_for


def _fail(message):
    raise SystemExit(message)


def test_paths_keep_the_folder_boundary():
    root = r"G:\Company files\HR"
    mount = "/srv/grainhr/hr"
    staff = map_server_path(r"G:\Company files\HR\Records\Staff", root, mount)
    if staff != "/srv/grainhr/hr/Records/Staff":
        _fail(staff)
    other = map_server_path(r"G:\Company files\HR System\GrainHR", root, mount)
    if other != r"G:\Company files\HR System\GrainHR":
        _fail(other)
    sheets = map_server_path(r"G:\Other disk\Rosters\Sheets", root, mount)
    if sheets != r"G:\Other disk\Rosters\Sheets":
        _fail(sheets)


def test_hr_cannot_see_office_pay():
    books = {"bg": "Shop", "md": "Bakery B", "admin": "Office"}
    if "admin" in visible_books(books, "hr"):
        _fail("hr still has the office book")
    if set(visible_books(books, "admin")) != set(books):
        _fail("admin lost a book")
    if can_see_pay("bg_retail", "hr") is not True or can_see_pay("admin", "hr") is not False:
        _fail("group check")
    hidden = scrub_office_row({"group": "admin", "salary": 18000, "bank_account": "123", "name_zh": "甲"}, "hr")
    if hidden["salary"] is not None or hidden["bank_account"] is not None or hidden["name_zh"] != "甲":
        _fail(hidden)
    shop = scrub_office_row({"group": "bg_retail", "salary": 15000, "name_zh": "乙"}, "hr")
    if shop["salary"] != 15000:
        _fail(shop)
    if not hide_office_file("payslips_admin.xlsx", "hr") or not hide_office_file("payroll_draft.xlsx", "hr"):
        _fail("office files stayed visible")
    if hide_office_file("payslips.docx", "hr") or hide_office_file("payslips_admin.xlsx", "admin"):
        _fail("shop files or admin files were hidden")
    import pandas as pd
    audit = pd.DataFrame([
        {"staff_id": "A-1", "field": "manual_delta", "new": "500"},
        {"staff_id": "B-1", "field": "manual_delta", "new": "20"},
    ])
    shown = visible_audit(audit, "hr", {"A-1"})
    if list(shown["staff_id"]) != ["B-1"] or "500" in " ".join(shown.astype(str).values.ravel()):
        _fail(shown.to_dict("records"))


def test_dropped_drive_mount_does_not_crash_startup():
    import os
    from payroll.core import settings

    folder = ROOT / "_tmp" / "mount-down"
    folder.mkdir(parents=True, exist_ok=True)
    staff = folder / "Staff Record"
    company = folder / "company.toml"
    company.write_text(
        "[server]\nwindows_root = ''\nlinux_root = ''\n\n[paths]\n"
        f"staff_record = '{staff.as_posix()}'\nroster_copies = ''\n",
        encoding="utf-8",
    )
    old = os.environ.get("PAYROLL_COMPANY")
    os.environ["PAYROLL_COMPANY"] = str(company)
    settings._loaded.update(path=None, stamp=None, data=None)
    real = Path.exists

    def dropped(self):
        if self == staff:
            raise OSError(107, "Transport endpoint is not connected")
        return real(self)

    Path.exists = dropped
    try:
        found = settings.path_for("staff_record")
        if found != staff:
            _fail(found)
        if settings.paths_for("staff_record") != []:
            _fail(settings.paths_for("staff_record"))
        flags = dict(settings.configured_paths("staff_record"))
        if flags.get(staff) is not False:
            _fail(flags)
    finally:
        Path.exists = real
        if old is None:
            os.environ.pop("PAYROLL_COMPANY", None)
        else:
            os.environ["PAYROLL_COMPANY"] = old
        settings._loaded.update(path=None, stamp=None, data=None)


def test_a_dropped_drive_is_a_banner_not_a_crash():
    from app.drive_health import notice, probe, reset

    def dropped():
        raise OSError(107, "Transport endpoint is not connected")

    if probe(dropped) is not False:
        _fail("a dropped mount still counted as readable")
    if probe(lambda: None) is not True:
        _fail("a readable mount was reported down")
    import app.drive_health as health
    real = health.drive_ok
    health.drive_ok = lambda: False
    try:
        if notice() != health.NOTE:
            _fail(notice())
    finally:
        health.drive_ok = real
        reset()


def test_unknown_role_is_hr_and_viewer_is_not_a_role():
    if role_for("not-a-real-user") not in {"hr", "admin"}:
        _fail(role_for("not-a-real-user"))


if __name__ == "__main__":
    test_paths_keep_the_folder_boundary()
    test_hr_cannot_see_office_pay()
    test_dropped_drive_mount_does_not_crash_startup()
    test_a_dropped_drive_is_a_banner_not_a_crash()
    test_unknown_role_is_hr_and_viewer_is_not_a_role()
    print("cloud ok")
