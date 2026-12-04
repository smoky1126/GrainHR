"""Lock, past months, slip folders, and the logo fallback. No company files."""

import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
HOME = ROOT / "_tmp" / "product"
if HOME.exists():
    shutil.rmtree(HOME)
HOME.mkdir(parents=True)


def _fail(message):
    raise SystemExit(message)


def test_two_people_can_edit_one_month():
    from app.lock import claim, ensure_owner
    info = {"system": HOME / "two", "key": "2026-12"}
    os.environ["USERNAME"] = "first"
    os.environ["USER"] = "first"
    first_edit, first_owner = claim(info)
    os.environ["USERNAME"] = "second"
    os.environ["USER"] = "second"
    second_edit, second_owner = claim(info)
    if not first_edit or not second_edit or first_owner != "first" or second_owner != "second":
        _fail((first_edit, first_owner, second_edit, second_owner))
    ensure_owner(info)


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
    from payroll.core import settings as company_settings
    company_settings._stat_hold["at"] = 0
    if not is_private():
        _fail("a saved company.toml should be read without restarting")


def test_adding_staff_ignores_another_persons_month_lock():
    from app.lock import claim
    from payroll.staff.staff import clear_staff_cache, load_staff
    from payroll.staff.staff_write import add_staff
    saved = {key: os.environ.get(key) for key in ("PAYROLL_HOME", "PAYROLL_STAFF", "GRAINHR_DB")}
    os.environ["PAYROLL_HOME"] = str(HOME)
    os.environ["GRAINHR_DB"] = str(HOME / "staff.db")
    os.environ["PAYROLL_STAFF"] = str(HOME / "missing.xlsx")
    clear_staff_cache()
    info = {"system": HOME / "staff-lock", "key": "2026-12"}
    os.environ["USERNAME"] = "first"
    os.environ["USER"] = "first"
    claim(info)
    os.environ["USERNAME"] = "second"
    os.environ["USER"] = "second"
    try:
        add_staff("BG & MD", "E001", "甲", {"職位": "店員"}, path=HOME / "missing.xlsx", info=info)
        staff = load_staff()
        if list(staff["employee_no"]) != ["E001"] or str(staff.iloc[0]["position"]) != "店員":
            _fail(list(staff["employee_no"]))
    except SystemExit as error:
        _fail(error)
    finally:
        clear_staff_cache()
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


if __name__ == "__main__":
    test_two_people_can_edit_one_month()
    test_adding_staff_ignores_another_persons_month_lock()
    test_month_punches_uses_the_archive_when_the_month_has_no_copy()
    test_slip_folders_include_the_second_company_without_a_deep_search()
    test_issued_summary_hides_office_rows_from_hr()
    test_logo_uses_the_file_beside_company_toml()
    test_a_broken_workbook_is_skipped()
    test_settings_reload_when_the_file_changes()
    print("product ok")
