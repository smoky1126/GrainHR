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


if __name__ == "__main__":
    test_roster_day_comes_from_the_database()
    test_frame_round_trip()
    test_a_save_does_not_wait_for_a_running_update()
    test_worker_imports_a_daka_file_once()
    print("ingest ok")
