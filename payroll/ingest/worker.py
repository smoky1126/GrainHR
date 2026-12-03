"""Import changed Drive files and rebuild attendance off the page.

A timer runs this every minute. A page runs it only when that timer is not
already keeping the database fresh.
"""

import os
import time
import traceback
from datetime import date, datetime, timedelta

from payroll.core.timing import step
from payroll.ingest import store


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _recent(text, seconds):
    if not text:
        return False
    try:
        when = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return False
    return (datetime.now() - when).total_seconds() < seconds


def active_months(today=None):
    """The open month and the one before it. Older months update when opened."""
    today = today or date.today()
    first = date(today.year, today.month, 1)
    previous = first - timedelta(days=1)
    return [f"{today.year}-{today.month:02d}", f"{previous.year}-{previous.month:02d}"]


def _covered(month):
    return _recent(store.meta_get(f"checked:{month}"), 180)


def ensure(month=None):
    """One pass when the timer is quiet, or when this month has never been checked.

    The website timer keeps worker_at fresh, so a page does not wait. A PC
    without the timer does the pass itself, then reads the database.
    """
    if os.environ.get("PAYROLL_DEMO") == "1" or os.environ.get("GRAINHR_NO_INGEST") == "1":
        return
    fresh = _recent(store.meta_get("worker_at"), 180)
    if fresh and (not month or _covered(month)):
        return
    months = [month] if month else None
    try:
        with store.exclusive(block=False):
            fresh = _recent(store.meta_get("worker_at"), 180)
            if fresh and (not month or _covered(month)):
                return
            run_once(months=months, locked=True)
    except store.Busy:
        return
    except (RuntimeError, OSError, SystemExit):
        return


def run_once(months=None, books=None, force=False, excel=True, locked=False, wait=True):
    """File new exports, import what changed, and rebuild drafts."""
    if locked:
        return _run_body(months, books, force, excel)
    with store.exclusive(block=wait):
        return _run_body(months, books, force, excel)


def _run_body(months, books, force, excel):
    started = time.perf_counter()
    store.meta_set("worker_at", _now())
    store.meta_set("last_error", "")
    changed = False
    try:
        with step("drive"):
            _refresh_drive()
        with step("inbox"):
            _file_inbox()
        chosen = list(months or active_months())
        for key in chosen:
            if _one_month(key, books, force, excel):
                changed = True
        if _staff_changed(chosen):
            changed = True
        if _rebuild_stale():
            changed = True
        _export_saved()
        store.snapshot_if_due()
    except (Exception, SystemExit) as error:
        message = str(error) or "更新中斷"
        store.meta_set("last_error", message)
        store.meta_set("worker_at", _now())
        print(f"GRAINHR_INGEST failed {message}", flush=True)
        if not isinstance(error, SystemExit):
            traceback.print_exc()
        raise RuntimeError(message) from None
    finished = _now()
    store.meta_set("checked_at", finished)
    store.meta_set("worker_at", finished)
    if changed:
        store.meta_set("updated_at", finished)
        store.bump()
    elapsed = time.perf_counter() - started
    print(f"GRAINHR_INGEST {elapsed:.3f}s changed={int(changed)}", flush=True)
    return changed


def _export_saved():
    """Copy saved adjustment lines and the audit log out to Excel. A failed copy is retried."""
    from pathlib import Path

    import pandas as pd

    from payroll.core.config import home
    from payroll.core.excel_io import save_excel

    for path, _month, _book, updated in store.dirty_adjustments():
        loaded = store.load_adjustments(path)
        if loaded is None:
            store.finish_adjustment_export(path, updated)
            continue
        lines, meta, _when = loaded
        try:
            save_excel(Path(path), sheets={"lines": lines, "meta": meta})
        except (OSError, SystemExit):
            continue
        store.finish_adjustment_export(path, updated)
    pending = store.pending_audit()
    if not pending:
        return
    frame = pd.DataFrame([item[1] for item in pending])
    path = home() / "data" / "payroll_audit.xlsx"
    try:
        if path.exists():
            old = pd.read_excel(path, engine="openpyxl")
            frame = pd.concat([old, frame], ignore_index=True)
        save_excel(path, frame)
    except (OSError, SystemExit):
        return
    store.mark_audit([item[0] for item in pending])


def _refresh_drive():
    """Ask rclone to drop its cached roster and punch files. A missing mount is ignored."""
    import shutil
    import subprocess

    if shutil.which("rclone") is None:
        return
    from payroll.core.config import home
    from payroll.core.settings import paths_for, server_settings

    root = str(server_settings().get("linux_root") or "").rstrip("/")
    if not root:
        return
    folders = []
    for name in ("roster_copies", "daka_inbox"):
        folders.extend(paths_for(name))
    base = home()
    folders.extend([base / "roster_inbox", base / "daka_inbox"])
    seen = []
    for path in folders:
        text = str(path).replace("\\", "/").rstrip("/")
        if text != root and not text.startswith(root + "/"):
            continue
        relative = text[len(root):].lstrip("/")
        if relative and relative not in seen:
            seen.append(relative)
    for directory in seen:
        try:
            subprocess.run(
                ["rclone", "rc", "vfs/refresh", "recursive=true", f"dir={directory}"],
                timeout=20, capture_output=True, text=True,
            )
        except (OSError, subprocess.SubprocessError):
            return


def _file_inbox():
    if os.environ.get("PAYROLL_DEMO") == "1":
        return
    import csv
    from payroll.daka.daka_inbox import file_inbox

    try:
        file_inbox()
    except (OSError, csv.Error) as error:
        store.meta_set("last_error", f"DAKA 檔案：{error}")


def _one_month(key, books, force, excel):
    from payroll.core.config import parse_month
    from payroll.core.history import is_issued

    info = parse_month(key)
    if is_issued(key) and not force:
        changed = _copy_saved_files(info)
        store.meta_set(f"checked:{key}", _now())
        return changed
    daka_changed = _import_daka(info, force)
    roster_changed = _import_rosters(info, force)
    pay_changed = _import_pay(info, force)
    leave_changed = _import_leave(info, force)
    changed = daka_changed or roster_changed or pay_changed or leave_changed
    from payroll.core.settings import app_version
    version = app_version()
    inputs = info["daka"].exists() and info["rosters"].exists()
    new_code = inputs and store.meta_get(f"built_with:{key}") != version
    need_attendance = force or new_code or daka_changed or roster_changed or not store.has_frame("facts", key)
    need_drafts = need_attendance or pay_changed or not _drafts_ready(key)
    if need_attendance and inputs:
        _rebuild_attendance(info, books, excel)
        store.meta_set(f"built_with:{key}", version)
        changed = True
    elif need_drafts and store.has_frame("facts", key):
        _rebuild_drafts(info, books, excel=False)
        changed = True
    store.meta_set(f"checked:{key}", _now())
    return changed


def _copy_saved_files(info):
    """Put an already written workbook into the database. Issued months are not rebuilt."""
    from payroll.core.excel_io import read_excel

    changed = False
    for kind, name in (("facts", "daily_facts.xlsx"), ("days", "days.xlsx")):
        path = info["system"] / name
        if not path.exists():
            continue
        if store.has_frame(kind, info["key"]) and not store.file_changed(path):
            continue
        try:
            store.put_frame(kind, info["key"], read_excel(path))
            store.mark_file(path, kind)
        except (OSError, ValueError):
            continue
        changed = True
    return changed


def _drafts_ready(key):
    from payroll.core.labels import BOOKS
    from payroll.staff.staff import pay_table_path

    for book in BOOKS:
        if pay_table_path(book).exists() and not store.has_frame("draft", key, book):
            return False
    return store.has_frame("facts", key)


def _import_daka(info, force):
    path = info["daka"]
    if not path.exists():
        return False
    if not force and not store.file_changed(path) and store.punches_ready(info["key"]):
        if store.punches_include_clocks(info["key"]):
            return False
    from payroll.attendance.daka import _parse_daka

    with step("daka-parse"):
        punches = _parse_daka(path)
    store.save_punches(info["key"], punches)
    store.mark_file(path, "daka")
    return True


def _import_rosters(info, force):
    from datetime import date as date_cls
    from payroll.attendance.today import cells_from_book, roster_files

    day = date_cls(info["year"], info["month"], 1)
    _info, found, missing = roster_files(day)
    changed = force or any(store.file_changed(path) for _shop, path, _sheet in found)
    if not changed and store.roster_ready(info["key"]):
        return False
    if found and (force or changed):
        _copy_rosters(info)
        _info, found, missing = roster_files(day)
    rows = []
    failed = list(missing)
    for shop, path, sheet in found:
        try:
            rows.extend(cells_from_book(path, sheet, shop))
            store.mark_file(path, "roster")
        except (OSError, ValueError, KeyError):
            failed.append(path.name)
    store.save_roster(info["key"], rows)
    _save_roster_report(info, failed)
    return True


def _copy_rosters(info):
    from payroll.attendance.rosters import RosterProblem, copy_rosters

    try:
        with step("roster-copy"):
            copy_rosters(info)
    except (SystemExit, RosterProblem, OSError) as error:
        store.meta_set("last_error", str(error))


def _save_roster_report(info, missing_files):
    from payroll.attendance.rosters import roster_status
    from payroll.core.settings import shop_label

    try:
        copied, rows = roster_status(info)
    except (OSError, SystemExit) as error:
        store.meta_set("last_error", str(error))
        copied, rows = "", []
    missing = []
    for row in rows:
        if row.get("狀態") == "已找到":
            continue
        shop = shop_label(row.get("店鋪")) or row.get("店鋪")
        missing.append(f"{shop}：缺少更表")
    store.save_json(f"roster_report:{info['key']}", {
        "copied": copied,
        "missing": missing,
        "files": [str(name) for name in missing_files],
    })


def _pay_stamp(info):
    from payroll.staff.carry import _stamp
    from payroll.staff.staff import pay_table_path
    from payroll.core.labels import BOOKS

    parts = [store.file_stamp(pay_table_path(book)) for book in BOOKS]
    try:
        carried = _stamp(info)
    except OSError:
        carried = ()
    return repr((tuple(parts), tuple(carried)))


def _import_pay(info, force):
    stamp = _pay_stamp(info)
    if (
        not force
        and store.meta_get(f"pay_stamp:{info['key']}") == stamp
        and store.load_pay(info["key"]) is not None
    ):
        return False
    from payroll.staff.directory import pay_from_files

    try:
        with step("pay-leave"):
            found = pay_from_files(info)
    except SystemExit:
        found = {}
    store.save_pay(info["key"], found)
    store.meta_set(f"pay_stamp:{info['key']}", stamp)
    return True


def _import_leave(info, force):
    from payroll.staff.leave_record import _read_names, holiday_record_path

    path = holiday_record_path(info["year"])
    if path is None:
        return False
    if not force and not store.file_changed(path) and store.has_leave(info["year"], info["month"]):
        return False
    with step("leave-record"):
        totals, through = _read_names(path, int(info["year"]), int(info["month"]))
    store.save_leave(info["year"], info["month"], totals, through)
    store.mark_file(path, "holiday")
    return True


def _rebuild_attendance(info, books, excel):
    from payroll.attendance.attendance import run_attendance
    from payroll.core.excel_io import read_excel
    from payroll.pay.payroll import build_draft
    from payroll.pay.run import _ready

    check_path = info["system"] / f"{info['sheet']}考勤核對表.xlsx"
    facts_path = info["system"] / "daily_facts.xlsx"
    with step("attendance"):
        facts = run_attendance(
            info["daka"], info["rosters"], info["sheet"], check_path, facts_path,
        )
    try:
        _ready(info, facts)
    except SystemExit as error:
        store.meta_set("last_error", str(error))
    store.put_frame("facts", info["key"], facts)
    drafts = _store_drafts(info, facts, books)
    days_path = info["system"] / "days.xlsx"
    if days_path.exists():
        try:
            store.put_frame("days", info["key"], read_excel(days_path))
        except (OSError, ValueError):
            pass
    if excel and drafts:
        _write_excel(info, drafts)


def _store_drafts(info, facts, books):
    from payroll.core.config import book_info
    from payroll.core.labels import BOOKS
    from payroll.pay.payroll import build_draft
    from payroll.staff.staff import pay_table_path

    chosen = list(books or BOOKS)
    drafts = {}
    for book in chosen:
        if not pay_table_path(book).exists():
            continue
        with step(f"draft-{book}"):
            drafted = build_draft(book_info(info, book), facts)
        store.put_frame("draft", info["key"], drafted, book)
        drafts[book] = drafted
    return drafts


def _rebuild_drafts(info, books, excel=False):
    facts = store.get_frame("facts", info["key"])
    if facts is None:
        return {}
    drafts = _store_drafts(info, facts, books)
    if excel and drafts:
        _write_excel(info, drafts)
    return drafts


def _write_excel(info, drafts):
    from payroll.documents.report import write_report

    try:
        with step("excel-write"):
            write_report(info, ready=drafts)
    except (PermissionError, SystemExit, OSError) as error:
        store.meta_set("last_error", str(error))


def _staff_changed(months):
    from payroll.core.config import parse_month
    from payroll.staff.store import revision

    current = str(revision())
    if store.meta_get("staff_rev") == current:
        return False
    changed = False
    for key in months:
        if not store.has_frame("facts", key):
            continue
        _rebuild_drafts(parse_month(key), None, excel=False)
        changed = True
    store.meta_set("staff_rev", current)
    return changed


STALE = "stale:"


def _rebuild_stale():
    """Drafts whose month was saved while an update held the lock. The lock is held here."""
    from payroll.core.config import parse_month

    changed = False
    for flag in store.meta_keys(STALE):
        store.meta_delete(flag)
        key, _sep, book = flag[len(STALE):].partition(":")
        if not key or not store.has_frame("facts", key):
            continue
        try:
            _rebuild_drafts(parse_month(key), [book] if book else None, excel=False)
        except (Exception, SystemExit) as error:
            store.meta_set("last_error", str(error))
            continue
        changed = True
    return changed


def _patch_cctv(key, book, edits):
    """Show saved CCTV answers before the draft is rebuilt. The money follows with the rebuild."""
    from payroll.pay.payroll import cctv_days, parse_cctv

    fields = {"cctv_late", "cctv_early"}
    edits = [edit for edit in edits or [] if fields & set(edit)]
    if not edits:
        return
    draft = store.get_frame("draft", key, book)
    if draft is None or "staff_id" not in draft.columns or "cctv_pending" not in draft.columns:
        return
    ids = draft["staff_id"].astype(str).str.strip()
    for edit in edits:
        for index in draft.index[ids == str(edit.get("staff_id") or "").strip()]:
            for field in fields & set(edit):
                if field in draft.columns:
                    draft[field] = draft[field].astype("object")
                    draft.at[index, field] = edit[field]
            row = draft.loc[index]
            late = parse_cctv(row.get("cctv_late"))
            early = parse_cctv(row.get("cctv_early"))
            draft.at[index, "cctv_pending"] = "、".join(
                [f"{label}上班" for label, _shown in cctv_days(row.get("cctv_dates")) if label not in late]
                + [f"{label}下班" for label, _shown in cctv_days(row.get("cctv_out_dates")) if label not in early]
            )
    store.put_frame("draft", key, draft, book)
    store.bump()


def _reprice_books(info, books, edits):
    """Update the saved people in the stored draft. False when a full rebuild is needed."""
    from payroll.core.config import book_info
    from payroll.pay.payroll import reprice_ids

    staff_ids = []
    for edit in edits or []:
        staff_id = str(edit.get("staff_id") or "").strip()
        if staff_id and staff_id not in staff_ids:
            staff_ids.append(staff_id)
    if not staff_ids:
        return False
    for book in books:
        draft = store.get_frame("draft", info["key"], book)
        updated = reprice_ids(book_info(info, book), draft, staff_ids)
        if updated is None:
            return False
        store.put_frame("draft", info["key"], updated, book)
    return True


def after_edit(info, books=None, edits=None):
    """Rebuild the drafts for a save. Attendance is not read again.

    A save never waits for a running update: the month is marked and that
    update rebuilds it before it lets go. Returns False in that case.
    """
    if os.environ.get("GRAINHR_NO_INGEST") == "1":
        return None
    if not isinstance(info, dict) or not info.get("key"):
        return None
    if not store.has_frame("facts", info["key"]):
        return None
    chosen = list(books or [info.get("book") or "bg"])
    try:
        with store.exclusive(block=False):
            from payroll.core.config import book_info, parse_month
            base = parse_month(info["key"])
            repriced = _reprice_books(base, chosen, edits)
            if not repriced:
                if not store.has_frame("facts", info["key"]):
                    return None
                _rebuild_drafts(base, chosen, excel=False)
            store.meta_set("updated_at", _now())
            store.bump()
    except store.Busy:
        for book in chosen:
            store.meta_set(f"{STALE}{info['key']}:{book}", _now())
            try:
                _patch_cctv(info["key"], book, edits)
            except Exception as error:
                store.meta_set("last_error", str(error))
        return False
    except Exception as error:
        store.meta_set("last_error", str(error))
        return None
    return True


def main():
    try:
        run_once()
    except Exception:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
