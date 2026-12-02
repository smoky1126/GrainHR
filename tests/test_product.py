"""Lock, past months, slip folders, and the logo fallback. No company files."""

import os
import shutil
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
HOME = ROOT / "_tmp" / "product"
if HOME.exists():
    shutil.rmtree(HOME)
HOME.mkdir(parents=True)


def _fail(message):
    raise SystemExit(message)


def test_lock_is_not_rewritten_within_ten_minutes():
    from app.lock import claim

    os.environ["USERNAME"] = "tester"
    os.environ["USER"] = "tester"
    info = {"system": HOME / "lock"}
    claim(info)
    path = info["system"] / "使用中.txt"
    first = path.stat().st_mtime_ns
    claim(info)
    if path.stat().st_mtime_ns != first:
        _fail("the lock file was rewritten on the second click")
    old = (datetime.now() - timedelta(minutes=11)).isoformat(timespec="minutes")
    path.write_text(f"tester\n{old}\n", encoding="utf-8")
    claim(info)
    lines = path.read_text(encoding="utf-8").splitlines()
    if len(lines) < 2 or lines[1] == old:
        _fail("a stamp older than 10 minutes should be refreshed")


def test_someone_else_cannot_save_over_a_fresh_lock():
    from app.lock import claim, ensure_owner, release
    info = {"system": HOME / "two"}
    os.environ["USERNAME"] = "first"
    os.environ["USER"] = "first"
    can_edit, owner = claim(info)
    if not can_edit or owner != "first":
        _fail((can_edit, owner))
    os.environ["USERNAME"] = "second"
    os.environ["USER"] = "second"
    can_edit, owner = claim(info)
    if can_edit or owner != "first":
        _fail((can_edit, owner))
    try:
        ensure_owner(info)
    except SystemExit as error:
        if "已接手" not in str(error):
            _fail(error)
    else:
        _fail("the second person was allowed to save")
    release(info, user="second")
    if not (info["system"] / "使用中.txt").exists():
        _fail("the second person removed the first person's lock")
    release(info, user="first")
    if (info["system"] / "使用中.txt").exists():
        _fail("the owner could not release the lock")


def test_month_punches_uses_the_archive_when_the_month_has_no_copy():
    archive = HOME / "archive"
    data = archive / "Time_in_data"
    data.mkdir(parents=True)
    (data / "7月Example Bakery內勤報表.csv").write_text("姓名,日期\n", encoding="utf-8")
    nested = data / "2025"
    nested.mkdir()
    (nested / "3月Example Bakery內勤報表.csv").write_text("姓名,日期\n", encoding="utf-8")
    company = HOME / "company.toml"
    company.write_text(
        "[paths]\nattendance_archive = '" + archive.as_posix() + "'\n\n"
        "[daka]\ncompany = \"Example Bakery\"\n",
        encoding="utf-8",
    )
    os.environ["PAYROLL_COMPANY"] = str(company)
    from payroll.core.listings import clear_listings
    from payroll.core.settings import load
    load.cache_clear()
    clear_listings()
    from payroll.core.history import month_punches

    july = month_punches({"daka": HOME / "missing.csv", "month": 7, "year": 2026})
    if july is None or july.name != "7月Example Bakery內勤報表.csv":
        _fail(july)
    march = month_punches({"daka": HOME / "missing.csv", "month": 3, "year": 2025})
    if march is None or march.parent.name != "2025":
        _fail(march)
    own = HOME / "own.csv"
    own.write_text("姓名,日期\n", encoding="utf-8")
    if month_punches({"daka": own, "month": 7, "year": 2026}) != own:
        _fail("the month copy should be used when it exists")


def test_slip_folders_include_the_second_company_without_a_deep_search():
    from payroll.core.history import classify_slip_dirs
    from payroll.core.settings import load

    company = HOME / "slip-company.toml"
    company.write_text("[match]\nsecond_folder = \"B2\"\n", encoding="utf-8")
    os.environ["PAYROLL_COMPANY"] = str(company)
    load.cache_clear()
    root = HOME / "slips"
    full_time = root / "#241 (Sep FT)"
    douce = full_time / "B2"
    part_time = root / "#242 (Sep PT)"
    office = root / "2026 Admin Payslip" / "#196_Admin (Sep)"
    for folder in (douce, part_time, office):
        folder.mkdir(parents=True)
    labels = dict(classify_slip_dirs(
        [full_time, douce, part_time, office.parent, office], "Sep",
    ))
    if set(labels) != {"全職", "md", "兼職", "寫字樓"}:
        _fail(sorted(labels))
    if labels["md"] != douce:
        _fail(labels["md"])


def test_issued_summary_hides_office_rows_from_hr():
    import pandas as pd

    from payroll.pay.issued import visible_issued

    frame = pd.DataFrame([
        {"book": "bg", "net": 1},
        {"book": "md", "net": 2},
        {"book": "admin", "net": 99},
    ])
    shown = visible_issued(frame, "hr")
    if set(shown["book"]) != {"bg", "md"}:
        _fail(list(shown["book"]))
    if len(visible_issued(frame, "admin")) != 3:
        _fail("admin should see the office book")


def test_logo_uses_the_file_beside_company_toml():
    assets = HOME / "assets"
    assets.mkdir(exist_ok=True)
    logo = assets / "logo.jpg"
    logo.write_bytes(b"not-a-real-jpeg")
    company = HOME / "company.toml"
    if not company.exists():
        company.write_text("private = true\n", encoding="utf-8")
    os.environ["PAYROLL_COMPANY"] = str(company)
    from payroll.core.settings import load
    load.cache_clear()
    from app.components import theme
    original = theme.LOGO
    theme.LOGO = HOME / "no-logo-here.jpg"
    try:
        found = theme.logo_file()
    finally:
        theme.LOGO = original
    if found != logo:
        _fail(found)


def test_a_broken_workbook_is_skipped():
    from payroll.core.excel_io import read_table
    import pandas as pd

    broken = HOME / "broken.xlsx"
    broken.write_bytes(b"this is not a workbook" * 20)
    if read_table(broken) is not None:
        _fail("a non-Excel file should be skipped")
    empty = HOME / "empty.xlsx"
    empty.write_bytes(b"")
    if read_table(empty) is not None:
        _fail("an empty file should be skipped")
    real = HOME / "real.xlsx"
    pd.DataFrame({"Name": ["A"]}).to_excel(real, index=False, engine="openpyxl")
    frame = read_table(real)
    if frame is None or list(frame["Name"]) != ["A"]:
        _fail(frame)


def test_settings_reload_when_the_file_changes():
    company = HOME / "reload.toml"
    company.write_text("private = false\n", encoding="utf-8")
    os.environ["PAYROLL_COMPANY"] = str(company)
    from payroll.core.settings import is_private, load
    load.cache_clear()
    if is_private():
        _fail("expected a public example")
    company.write_text("private = true\n", encoding="utf-8")
    if not is_private():
        _fail("a saved company.toml should be read without restarting")


def test_adding_staff_ignores_another_persons_month_lock():
    from app.lock import claim
    from payroll.staff.staff_write import add_staff
    info = {"system": HOME / "staff-lock", "key": "2026-12"}
    os.environ["USERNAME"] = "first"
    os.environ["USER"] = "first"
    claim(info)
    os.environ["USERNAME"] = "second"
    os.environ["USER"] = "second"
    try:
        add_staff("BG & MD", "E001", "甲", {}, path=HOME / "missing.xlsx", info=info)
    except SystemExit as error:
        if "已接手" in str(error):
            _fail(error)
    else:
        _fail("a missing staff file should stop the save")


if __name__ == "__main__":
    test_lock_is_not_rewritten_within_ten_minutes()
    test_someone_else_cannot_save_over_a_fresh_lock()
    test_adding_staff_ignores_another_persons_month_lock()
    test_month_punches_uses_the_archive_when_the_month_has_no_copy()
    test_slip_folders_include_the_second_company_without_a_deep_search()
    test_issued_summary_hides_office_rows_from_hr()
    test_logo_uses_the_file_beside_company_toml()
    test_a_broken_workbook_is_skipped()
    test_settings_reload_when_the_file_changes()
    print("product ok")
