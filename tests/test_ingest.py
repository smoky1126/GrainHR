"""The background update stores punches and rosters so a page does not read Excel."""

import os
import shutil
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

HOME = ROOT / "_tmp" / "ingest-home"
DATA = ROOT / "_tmp" / "ingest-data"
if HOME.exists():
    shutil.rmtree(HOME)
if DATA.exists():
    shutil.rmtree(DATA)
HOME.mkdir(parents=True)
DATA.mkdir(parents=True)
PIN = ROOT / "_tmp" / "ingest-company.toml"
PIN.write_text(
    "private = false\n[paths]\nroster_copies = \"\"\ndaka_inbox = \"\"\n",
    encoding="utf-8",
)
os.environ["PAYROLL_HOME"] = str(HOME)
os.environ["PAYROLL_COMPANY"] = str(PIN)
os.environ["GRAINHR_DATA"] = str(DATA / "grainhr.db")
os.environ["GRAINHR_DB"] = str(DATA / "staff.db")
os.environ["GRAINHR_NO_INGEST"] = ""
os.environ.pop("GRAINHR_SERVER", None)
os.environ.pop("PAYROLL_DEMO", None)

from payroll.attendance.daka import load_daka
from payroll.attendance.today import load_day
from payroll.core.config import parse_month
from payroll.ingest import store
from payroll.ingest.worker import run_once

HEADER = "姓名,日期,上班,上班位置,下班,下班位置\n"


def _fail(message):
    raise SystemExit(message)


def _punch(clock_in, clock_out, code="S1"):
    return {
        "in": clock_in, "out": clock_out, "place": "", "code": code,
        "in_place": "", "out_place": "", "in_code": code, "out_code": code,
    }


def test_roster_day_comes_from_the_database():
    day = date(2026, 12, 2)
    store.save_roster("2026-12", [{
        "shop": "S1_Shop", "name": "甲", "date": day.isoformat(), "roster": "09:00-18:00",
    }])
    store.save_punches("2026-12", {
        ("甲", day.isoformat()): _punch("9:10", "18:00"),
        "__names__": {"甲"},
    })
    rows, missing = load_day(day)
    if missing:
        _fail(missing)
    found = rows.loc[rows["Name"].astype(str).eq("甲")]
    if not len(found):
        _fail(rows.to_dict("records") if len(rows) else "no rows")
    if int(found.iloc[0]["Late"]) != 10:
        _fail(found.iloc[0].to_dict())


def test_worker_imports_a_daka_file_once():
    today = date.today()
    folder = HOME / "months" / f"{today.year}_{today.month:02d}"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "daka.csv"
    stamp = f"{today.year}-{today.month:02d}-02"
    path.write_text(HEADER + f"甲,{stamp},09:00,Shop,18:00,Shop\n", encoding="utf-8")
    info = parse_month(f"{today.year}-{today.month:02d}")
    if run_once(months=[info["key"]]) is not True:
        _fail("the first import should store the new file")
    first = store.revision()
    punches = load_daka(info["daka"])
    if punches.get(("甲", stamp), {}).get("in") != "9:00":
        _fail(punches.get(("甲", stamp)))
    if run_once(months=[info["key"]]) is not False:
        _fail("an unchanged file should not be imported again")
    if store.revision() != first:
        _fail(store.revision())
    path.write_text(HEADER + f"甲,{stamp},09:12,Shop,18:00,Shop\n", encoding="utf-8")
    if run_once(months=[info["key"]], force=False) is not True:
        _fail("a changed file should be imported")
    if store.revision() == first:
        _fail("revision did not move")
    from payroll.attendance import daka as daka_module
    daka_module._daka_cache["key"] = None
    daka_module._daka_cache["value"] = None
    again = load_daka(info["daka"])
    if again.get(("甲", stamp), {}).get("in") != "9:12":
        _fail(again.get(("甲", stamp)))


def test_frame_round_trip():
    import pandas as pd
    frame = pd.DataFrame([{"name": "甲", "rest_day": 1}])
    store.put_frame("facts", "2026-12", frame)
    loaded = store.get_frame("facts", "2026-12")
    if list(loaded["name"]) != ["甲"] or not store.has_frame("facts", "2026-12"):
        _fail(loaded)


def test_only_a_changed_roster_name_is_recalculated():
    from payroll.ingest.worker import _roster_names_changed

    old = [
        {"name": "甲", "date": "2026-11-01", "shop": "JD", "roster": "11:45-15:00"},
        {"name": "乙", "date": "2026-11-01", "shop": "JD", "roster": "09:00-18:00"},
    ]
    new = [
        {"name": "甲", "date": "2026-11-01", "shop": "JD", "roster": "11:45-21:15"},
        {"name": "乙", "date": "2026-11-01", "shop": "JD", "roster": "09:00-18:00"},
    ]
    if _roster_names_changed(old, new) != {"甲"}:
        _fail(_roster_names_changed(old, new))


def test_every_shop_saved_again_recalculates_only_the_edited_person():
    import time

    from payroll.attendance import today
    from payroll.ingest import worker

    folder = DATA / "rosters-saved-again"
    folder.mkdir(exist_ok=True)
    files = {shop: folder / f"{shop}.xlsx" for shop in ("JD", "TW")}
    cells = {
        "JD": [{"shop": "JD", "name": "甲", "date": "2026-10-01", "roster": "11:45-15:00"}],
        "TW": [{"shop": "TW", "name": "乙", "date": "2026-10-01", "roster": "09:00-18:00"}],
    }

    saves = []

    def save_all():
        saves.append(1)
        stamp = time.time() - 1000 + 10 * len(saves)
        for path in files.values():
            path.write_bytes(b"x")
            os.utime(path, (stamp, stamp))

    real = (today.roster_files, today.cells_from_book, worker._save_roster_report, worker._mirror_roster)
    today.roster_files = lambda day: (None, [(shop, path, "s") for shop, path in files.items()], [])
    today.cells_from_book = lambda path, sheet, shop: [dict(row) for row in cells[shop]]
    worker._save_roster_report = lambda info, failed: None
    worker._mirror_roster = lambda info, shop, path: None
    info = {"key": "2026-10", "year": 2026, "month": 10}
    try:
        save_all()
        first = worker._import_rosters(info, False)
        cells["JD"][0]["roster"] = "11:45-21:15"
        save_all()
        edited = worker._import_rosters(info, False)
        save_all()
        same = worker._import_rosters(info, False)
    finally:
        today.roster_files, today.cells_from_book, worker._save_roster_report, worker._mirror_roster = real
    if first != (True, None) or edited != (True, {"甲"}) or same != (True, set()):
        _fail((first, edited, same))
    if worker.roster_waiting("2026-10"):
        _fail("unchanged roster left roster_wait stuck on")

    real = (today.roster_files, worker._save_roster_report)
    today.roster_files = lambda day: (None, [(shop, path, "s") for shop, path in files.items()], [])
    worker._save_roster_report = lambda info, failed: None
    store.meta_set("roster_built:2026-10", "")
    try:
        nothing = worker._import_rosters(info, False)
    finally:
        today.roster_files, worker._save_roster_report = real
    if nothing != (False, set()) or not store.meta_get("roster_built:2026-10"):
        _fail(("files already read must still count as built", nothing))


def test_a_save_waiting_for_export_is_not_replaced_by_the_workbook():
    import time

    import pandas as pd

    from payroll.core.excel_io import save_excel
    from payroll.pay.lines import load_path

    path = DATA / "adjust-race.xlsx"
    meta = pd.DataFrame([{"pay_date": "", "salary_reference": "", "allowance_reference": ""}])
    save_excel(path, sheets={"lines": pd.DataFrame([{"staff_id": "1", "cctv_late": ""}]), "meta": meta})
    store.save_adjustments(path, "2026-11", "bg", pd.DataFrame([{"staff_id": "1", "cctv_late": "18/11:30"}]), meta)
    later = time.time() + 30
    os.utime(path, (later, later))
    lines, _meta = load_path(path, "2026-11", "bg")
    if str(lines.iloc[0]["cctv_late"]) != "18/11:30":
        _fail(("the CCTV answer was replaced by the older workbook", lines.to_dict("records")))


def test_a_roster_saved_again_with_the_same_shifts_rebuilds_nothing():
    from payroll.core.settings import app_version
    from payroll.ingest import worker

    import pandas as pd

    key = "2026-09"
    store.put_frame("facts", key, pd.DataFrame([{"name": "甲"}]))
    store.meta_set(f"built_with:{key}", app_version())
    rebuilt = []
    names = ("_import_daka", "_import_rosters", "_import_pay", "_import_leave",
             "_rebuild_attendance", "_rebuild_drafts", "_drafts_ready")
    real = {name: getattr(worker, name) for name in names}
    worker._import_daka = lambda info, force: False
    worker._import_rosters = lambda info, force: (True, set())
    worker._import_pay = lambda info, force: False
    worker._import_leave = lambda info, force: False
    worker._rebuild_attendance = lambda *args, **kwargs: rebuilt.append("attendance")
    worker._rebuild_drafts = lambda *args, **kwargs: rebuilt.append("drafts")
    worker._drafts_ready = lambda key: True
    store.meta_set(f"roster_wait:{key}", "1")
    try:
        changed = worker._one_month(key, None, False, False)
    finally:
        for name, value in real.items():
            setattr(worker, name, value)
    if changed or rebuilt or worker.roster_waiting(key):
        _fail((changed, rebuilt, worker.roster_waiting(key)))


def test_a_newer_roster_file_is_waiting_and_this_process_is_not_stopped():
    import os
    from payroll.ingest.worker import release_stuck_update, roster_is_newer

    if roster_is_newer(0, 0) or roster_is_newer(5, 5) or not roster_is_newer(6, 5):
        _fail("roster comparison")
    store.meta_set("ingest_pid", str(os.getpid()))
    store.meta_set("worker_at", "2000-01-01 00:00:00")
    if release_stuck_update():
        _fail("the page process must not be stopped")


def test_a_save_does_not_wait_for_a_running_update():
    import time

    import pandas as pd
    from payroll.ingest import worker

    store.put_frame("facts", "2026-11", pd.DataFrame([{"name": "甲"}]))
    store.put_frame("draft", "2026-11", pd.DataFrame([{
        "staff_id": "243-1", "slip_name": "甲",
        "cctv_dates": "18/11 上班缺卡", "cctv_late": "",
        "cctv_out_dates": "18/11 下班缺卡、24/11 下班缺卡", "cctv_early": "",
        "cctv_pending": "18/11上班、18/11下班、24/11下班",
    }]), "bg")
    with store.exclusive():
        started = time.perf_counter()
        result = worker.after_edit(
            {"key": "2026-11", "book": "bg"}, edits=[{"staff_id": "243-1", "cctv_late": "18/11:30"}],
        )
        waited = time.perf_counter() - started
    if result is not False or waited > 5:
        _fail((result, waited, store.meta_get("last_error")))
    if store.meta_keys("stale:") != ["stale:2026-11:bg"]:
        _fail(store.meta_keys("stale:"))
    row = store.get_frame("draft", "2026-11", "bg").iloc[0]
    if row["cctv_late"] != "18/11:30" or row["cctv_pending"] != "18/11下班、24/11下班":
        _fail(row.to_dict())
    rebuilt = []
    real = worker._rebuild_drafts
    worker._rebuild_drafts = lambda info, books, excel=False: rebuilt.append((info["key"], books))
    try:
        if not worker._rebuild_stale():
            _fail("the marked month was not rebuilt")
    finally:
        worker._rebuild_drafts = real
    if rebuilt != [("2026-11", ["bg"])] or store.meta_keys("stale:"):
        _fail((rebuilt, store.meta_keys("stale:")))


def test_nudge_does_not_wait_when_a_draft_exists():
    import pandas as pd
    from payroll.ingest import worker

    store.put_frame("draft", "2026-07", pd.DataFrame([{"staff_id": "1"}]), "bg")
    called = []
    real = worker.run_attached
    worker.run_attached = lambda **kwargs: called.append(kwargs)
    try:
        started = __import__("time").perf_counter()
        worker.nudge("2026-07")
        waited = __import__("time").perf_counter() - started
    finally:
        worker.run_attached = real
    if called or waited > 1 or not store.meta_get("nudge:2026-07"):
        _fail((called, waited, store.meta_get("nudge:2026-07")))


def test_cached_frame_is_the_same_object_until_the_revision_changes():
    import pandas as pd

    store.put_frame("facts", "2026-08", pd.DataFrame([{"name": "甲"}]))
    store.bump()
    first = store.cached_frame("facts", "2026-08")
    second = store.cached_frame("facts", "2026-08")
    if first is not second:
        _fail("the frame was unpickled again")
    store.bump()
    third = store.cached_frame("facts", "2026-08")
    if third is first or list(third["name"]) != ["甲"]:
        _fail("the revision did not refresh the frame")


def test_stored_carry_matches_a_live_build():
    from payroll.staff import carry

    info = {"key": "2026-06", "year": 2026, "month": 6}
    real = carry._build
    carry._build = lambda _info: ({"T001": {"rest": 1}}, "由2026年5月出糧結餘計起。")
    try:
        from payroll.ingest import worker
        worker._store_page_cache("2026-06", True)
    finally:
        carry._build = real
    store.bump()
    stored = store.cached_frame("carry", "2026-06")
    again = carry._cached(info)
    if (stored["balances"], stored["note"]) != ({"T001": {"rest": 1}}, "由2026年5月出糧結餘計起。"):
        _fail(stored)
    if again != ({"T001": {"rest": 1}}, "由2026年5月出糧結餘計起。"):
        _fail(again)


def test_stored_carry_is_rebuilt_when_a_balance_file_changes():
    from payroll.ingest import worker
    from payroll.staff import carry

    built = []
    real = carry._build
    carry._build = lambda _info: built.append(1) or ({}, "note")
    try:
        worker._store_page_cache("2026-05", True)
        if worker._store_page_cache("2026-05", False) or len(built) != 1:
            _fail(f"an unchanged month was rebuilt {len(built)}")
        folder = HOME / "data" / "balances"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "2026_04_close.xlsx").write_bytes(b"x")
        if not worker._store_page_cache("2026-05", False) or len(built) != 2:
            _fail("a new balance file did not rebuild the stored carry")
    finally:
        carry._build = real
        shutil.rmtree(HOME / "data" / "balances", ignore_errors=True)


def test_an_empty_roster_export_is_not_read():
    from payroll.attendance.rosters import _has_month_sheet, locate_roster

    root = HOME / "roster-empty"
    (root / "S1_Bread").mkdir(parents=True, exist_ok=True)
    empty = root / "S1_Bread" / "S1_Bread_roaster_2026_Dec.xlsx"
    empty.write_bytes(b"")
    if locate_roster("S1_Bread", "S1_Bread_roaster_2026_Dec", [root]) is not None:
        _fail("a 0-byte roster was picked")
    broken = root / "S1_Bread" / "S1_Bread_roaster_2026_Nov.xlsx"
    broken.write_bytes(b"not a workbook")
    if _has_month_sheet(broken, "11月"):
        _fail("a broken roster has no month sheet")


def test_one_failing_month_does_not_stop_the_others():
    import zipfile

    from payroll.ingest import worker

    ran = []

    def one_month(key, *_args):
        ran.append(key)
        if key == "2026-12":
            raise zipfile.BadZipFile("File is not a zip file")
        return False

    names = ("_one_month", "_refresh_drive", "_file_inbox", "_store_page_cache",
             "_staff_changed", "_rebuild_stale", "_export_saved")
    for flag in store.meta_keys("nudge:"):
        store.meta_delete(flag)
    saved = {name: getattr(worker, name) for name in names}
    worker._one_month = one_month
    for name in names[1:]:
        setattr(worker, name, lambda *_args, **_kwargs: False)
    try:
        worker._run_body(["2026-12", "2026-11"], None, False, False)
    finally:
        for name, value in saved.items():
            setattr(worker, name, value)
    error = store.meta_get("last_error")
    if ran != ["2026-12", "2026-11"] or "2026-12：File is not a zip file" not in error:
        _fail((ran, error))
    store.meta_set("last_error", "")


def test_new_punches_alone_rebuild_the_month_at_most_every_ten_minutes():
    import pandas as pd

    from payroll.core.settings import app_version
    from payroll.ingest import worker

    info = parse_month("2026-04")
    info["daka"].parent.mkdir(parents=True, exist_ok=True)
    info["daka"].write_text(HEADER, encoding="utf-8")
    info["rosters"].mkdir(parents=True, exist_ok=True)
    store.put_frame("facts", "2026-04", pd.DataFrame([{"name": "甲"}]))
    store.meta_set("built_with:2026-04", app_version())
    rebuilt = []
    stubs = {
        "_import_daka": lambda *_args: True,
        "_import_rosters": lambda *_args: (False, set()),
        "_import_pay": lambda *_args: False,
        "_import_leave": lambda *_args: False,
        "_drafts_ready": lambda *_args: True,
        "_rebuild_attendance": lambda info, *_args, **_kwargs: rebuilt.append(info["key"]),
    }
    saved = {name: getattr(worker, name) for name in stubs}
    for name, stub in stubs.items():
        setattr(worker, name, stub)
    try:
        store.meta_set("attendance_at:2026-04", worker._now())
        worker._one_month("2026-04", None, False, False)
        if rebuilt or store.meta_get("daka_pending:2026-04") != "1":
            _fail(f"a punch rebuilt the month again within ten minutes {rebuilt}")
        worker._import_daka = lambda *_args: False
        store.meta_set("attendance_at:2026-04", "2000-01-01 00:00:00")
        worker._one_month("2026-04", None, False, False)
        if rebuilt != ["2026-04"] or store.meta_get("daka_pending:2026-04") != "0":
            _fail(f"waiting punches were not built after ten minutes {rebuilt}")
    finally:
        for name, value in saved.items():
            setattr(worker, name, value)


def test_mid_copy_bad_zip_roster_does_not_fail_month():
    import zipfile

    from payroll.attendance import today
    from payroll.ingest import worker

    folder = DATA / "rosters_badzip"
    folder.mkdir(exist_ok=True)
    good = folder / "JD.xlsx"
    half = folder / "WC.xlsx"
    good.write_bytes(b"good-1")
    half.write_bytes(b"half-1")
    real = (today.roster_files, today.cells_from_book, worker._save_roster_report, worker._mirror_roster)
    today.roster_files = lambda day: (None, [("JD", good, "s"), ("WC", half, "s")], [])
    worker._save_roster_report = lambda info, failed: None
    worker._mirror_roster = lambda info, shop, path: None
    calls = {"WC": 0}

    def fake_cells(path, sheet, shop):
        if shop == "WC":
            calls["WC"] += 1
            if calls["WC"] == 1:
                raise zipfile.BadZipFile("File is not a zip file")
        return [{"name": shop, "date": "2026-08-01", "shop": shop, "roster": "09:00-18:00"}]

    today.cells_from_book = fake_cells
    info = {"key": "2026-08", "year": 2026, "month": 8}
    try:
        first = worker._import_rosters(info, False)
        second = worker._import_rosters(info, False)
    finally:
        today.roster_files, today.cells_from_book, worker._save_roster_report, worker._mirror_roster = real
    if first != (True, None) or second != (True, {"WC"}):
        _fail(("mid-copy BadZipFile should skip then retry cleanly", first, second))


def test_cells_from_book_reads_staff_after_blank_row():
    import datetime as _dt
    import openpyxl
    from payroll.attendance.today import cells_from_book

    folder = DATA / "rosters_blank_row"
    folder.mkdir(exist_ok=True)
    path = folder / "S1.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "11月"
    ws.append(["SHOP", "營業時間：09:00-18:00"])
    ws.append([None, _dt.date(2026, 11, 23), None, _dt.date(2026, 11, 25)])
    ws.append(["Name", "Monday", None, "Wednesday"])
    ws.append(["Ada", "09:00-18:00", 9, "09:00-18:00"])
    ws.append([None, None, 0, None])
    ws.append(["Ben", "09:00-18:00", 9, "生日假"])
    ws.append(["SHOP", "營業時間：09:00-18:00"])
    ws.append([None, _dt.date(2026, 11, 30)])
    ws.append(["Name", "Monday"])
    ws.append(["Ben", "09:00-18:00"])
    wb.save(path)
    rows = cells_from_book(path, "11月", "S1")
    found = {(r["name"], r["date"]): r["roster"] for r in rows}
    if found.get(("Ben", "2026-11-25")) != "生日假" or found.get(("Ben", "2026-11-30")) != "09:00-18:00":
        _fail(("staff after a blank row should still be read", found))
    if any(name == "SHOP" for name, _day in found):
        _fail(("shop banner should not be read as a person", found))


def test_ui_only_version_bump_does_not_rebuild_attendance():
    import pandas as pd
    from payroll.core.config import parse_month
    from payroll.ingest import store, worker

    key = "2026-09"
    info = parse_month(key)
    info["rosters"].mkdir(parents=True, exist_ok=True)
    info["daka"].write_text("姓名,日期\n", encoding="utf-8")
    store.put_frame("facts", key, pd.DataFrame([{"name": "Ada", "date": "2026-09-01", "roster": "09:00-18:00"}]))
    store.put_frame("draft", key, pd.DataFrame([{"staff_id": "1"}]), "bg")
    store.meta_set(f"att_code:{key}", worker._code_digest(worker._ATTENDANCE_CODE_PATHS))
    store.meta_set(f"pay_code:{key}", worker._code_digest(worker._PRICING_CODE_PATHS))
    store.meta_set(f"built_with:{key}", "0.0.0-old")
    calls = {"att": 0, "drafts": 0}
    real = (
        worker._import_daka, worker._import_rosters, worker._import_pay, worker._import_leave,
        worker._rebuild_attendance, worker._rebuild_drafts, worker._drafts_ready,
    )
    worker._import_daka = lambda i, f: False
    worker._import_rosters = lambda i, f: (False, set())
    worker._import_pay = lambda i, f: False
    worker._import_leave = lambda i, f: False
    worker._rebuild_attendance = lambda i, b, e, only_names=None: calls.__setitem__("att", calls["att"] + 1)
    worker._rebuild_drafts = lambda i, b, excel=False: calls.__setitem__("drafts", calls["drafts"] + 1)
    worker._drafts_ready = lambda k: True
    try:
        worker._one_month(key, None, False, False)
        if calls["att"] != 0 or calls["drafts"] != 0:
            _fail(("unchanged attendance/pricing code should skip rebuild", calls))
        # Pricing code change rebuilds drafts only, not attendance.
        store.meta_set(f"pay_code:{key}", "different-pay-hash")
        worker._one_month(key, None, False, False)
        if calls["att"] != 0 or calls["drafts"] != 1:
            _fail(("pricing-only code change should rebuild drafts only", calls))
    finally:
        (
            worker._import_daka, worker._import_rosters, worker._import_pay, worker._import_leave,
            worker._rebuild_attendance, worker._rebuild_drafts, worker._drafts_ready,
        ) = real


if __name__ == "__main__":
    test_cells_from_book_reads_staff_after_blank_row()
    test_ui_only_version_bump_does_not_rebuild_attendance()
    test_only_a_changed_roster_name_is_recalculated()
    test_every_shop_saved_again_recalculates_only_the_edited_person()
    test_a_roster_saved_again_with_the_same_shifts_rebuilds_nothing()
    test_mid_copy_bad_zip_roster_does_not_fail_month()
    test_a_save_waiting_for_export_is_not_replaced_by_the_workbook()
    test_a_newer_roster_file_is_waiting_and_this_process_is_not_stopped()
    test_roster_day_comes_from_the_database()
    test_frame_round_trip()
    test_a_save_does_not_wait_for_a_running_update()
    test_worker_imports_a_daka_file_once()
    test_nudge_does_not_wait_when_a_draft_exists()
    test_cached_frame_is_the_same_object_until_the_revision_changes()
    test_stored_carry_matches_a_live_build()
    test_stored_carry_is_rebuilt_when_a_balance_file_changes()
    test_an_empty_roster_export_is_not_read()
    test_one_failing_month_does_not_stop_the_others()
    test_new_punches_alone_rebuild_the_month_at_most_every_ten_minutes()
    print("ingest ok")
