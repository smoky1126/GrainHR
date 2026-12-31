"""Import changed Drive files and rebuild attendance off the page.

A timer runs this every minute. A page only asks for a month. It runs the
update itself only for a month that has never been built.
"""

import os
import sys
import time
import traceback
import zipfile
from datetime import date, datetime, timedelta

from payroll.core.timing import step
from payroll.ingest import store


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def active_months(today=None):
    """The open month and the one before it. Older months update when opened."""
    today = today or date.today()
    first = date(today.year, today.month, 1)
    previous = first - timedelta(days=1)
    return [f"{today.year}-{today.month:02d}", f"{previous.year}-{previous.month:02d}"]


# A Drive read that is still holding the update after this long is stuck.
STUCK_SECONDS = 600
# New punches alone rebuild the month at most this often. The home page reads punches directly.
DAKA_REBUILD_SECONDS = 600


def _recent(text, seconds):
    if not text:
        return False
    try:
        when = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return False
    return (datetime.now() - when).total_seconds() < seconds


def roster_is_newer(newest_ns, saved_ns):
    """True when a roster file is newer than the one this month was built from."""
    try:
        newest = int(newest_ns or 0)
        saved = int(saved_ns or 0)
    except (TypeError, ValueError):
        return False
    return newest > saved


def roster_waiting(month_key):
    """The update has read a changed roster and is still rebuilding the month.

    A page reads this flag. It does not list the Drive folders itself.
    """
    if not month_key:
        return False
    return store.meta_get(f"roster_wait:{month_key}") == "1"


def _month_has_draft(month):
    from payroll.core.labels import BOOKS
    books = list(BOOKS) or ["bg", "md", "admin"]
    return any(store.has_frame("draft", month, book) for book in books)


def nudge(month=None):
    """Ask the timer to refresh this month. Returns at once when a draft already exists.

    The first build of a month still runs here, because the page would otherwise be empty.
    """
    if os.environ.get("PAYROLL_DEMO") == "1" or os.environ.get("GRAINHR_NO_INGEST") == "1":
        return False
    if not month:
        return False
    if _month_has_draft(month):
        store.meta_set(f"nudge:{month}", _now())
        return False
    try:
        run_attached(months=[month], excel=True)
    except (RuntimeError, OSError, SystemExit, store.Busy):
        return False
    return True


def _nudged_months():
    found = []
    for key in store.meta_keys("nudge:"):
        month = key.split(":", 1)[1]
        if month and month not in found:
            found.append(month)
    return found


def _pid_alive(pid):
    if pid <= 0 or pid == os.getpid():
        return False
    if os.name == "nt":
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _command_line(pid):
    if os.name == "nt":
        try:
            return subprocess_command(pid)
        except (OSError, subprocess_error()):
            return ""
    try:
        return open(f"/proc/{pid}/cmdline", "rb").read().replace(b"\x00", b" ").decode("utf-8", "replace")
    except OSError:
        return ""


def subprocess_error():
    import subprocess
    return subprocess.SubprocessError


def subprocess_command(pid):
    import subprocess
    return subprocess.check_output(
        ["powershell", "-NoProfile", "-Command",
         f"(Get-CimInstance Win32_Process -Filter \"ProcessId={int(pid)}\").CommandLine"],
        text=True, timeout=15, stderr=subprocess.DEVNULL,
    )


def release_stuck_update():
    """Stop an ingest process that has held the update for more than ten minutes.

    The page process is never stopped. Only a payroll.ingest process is.
    """
    raw = (store.meta_get("ingest_pid") or "").strip()
    if not raw.isdigit():
        return False
    pid = int(raw)
    age = _age_seconds(store.meta_get("worker_at"))
    if age is None or age < STUCK_SECONDS or not _pid_alive(pid):
        return False
    command = _command_line(pid)
    if "payroll.ingest" not in command:
        return False
    import signal
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return False
    store.meta_set("last_error", "上一個更新超過十分鐘，已停下。")
    return True


def _age_seconds(text):
    if not text:
        return None
    try:
        when = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return (datetime.now() - when).total_seconds()


def ensure(month=None):
    """Record that this month should be refreshed. A page does not run the update itself."""
    nudge(month)


def run_attached(months=None, force=False, excel=True, timeout=STUCK_SECONDS):
    """Run the update in its own process so a cancelled page does not keep the lock.

    A previous ingest that is still running after ten minutes is stopped first.
    """
    import subprocess
    release_stuck_update()
    env = os.environ.copy()
    env["GRAINHR_INGEST_CHILD"] = "1"
    env["GRAINHR_MONTHS"] = ",".join(months or [])
    env["GRAINHR_FORCE"] = "1" if force else "0"
    env["GRAINHR_EXCEL"] = "0" if excel is False else "1"
    flags = {}
    if os.name == "nt":
        flags["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.Popen(
            [sys.executable, "-m", "payroll.ingest.worker"], env=env, **flags,
        )
    except OSError:
        return run_once(months=months, force=force, excel=excel, wait=False)
    store.meta_set("ingest_pid", str(proc.pid))
    try:
        code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=30)
        store.meta_set("last_error", "更新超過十分鐘，已停下。")
        store.meta_set("worker_at", _now())
        raise RuntimeError("更新超過十分鐘，已停下。請再按一次。")
    if code != 0:
        message = (store.meta_get("last_error") or "").strip() or "上一個更新還未結束，所以這次沒有開始。"
        raise store.Busy(message) if code == 2 else RuntimeError(message)
    return True


def run_once(months=None, books=None, force=False, excel=True, locked=False, wait=True):
    """File new exports, import what changed, and rebuild drafts."""
    if locked:
        return _run_body(months, books, force, excel)
    with store.exclusive(block=wait):
        return _run_body(months, books, force, excel)


def _run_body(months, books, force, excel):
    started = time.perf_counter()
    store.meta_set("worker_at", _now())
    store.meta_set("ingest_pid", str(os.getpid()))
    store.meta_set("last_error", "")
    changed = False
    try:
        with step("drive"):
            _refresh_drive()
        with step("inbox"):
            _file_inbox()
        chosen = list(months or active_months())
        for extra in _nudged_months():
            if extra not in chosen:
                chosen.append(extra)
        failed = []
        cached = False
        for key in chosen:
            try:
                month_changed = bool(_one_month(key, books, force, excel))
            except Exception as error:
                failed.append(f"{key}：{error or type(error).__name__}")
                print(f"GRAINHR_INGEST month {key} failed {error}", flush=True)
                traceback.print_exc()
                month_changed = False
            if month_changed:
                changed = True
            if _store_page_cache(key, False):
                cached = True
            store.meta_delete(f"nudge:{key}")
        if failed:
            earlier = (store.meta_get("last_error") or "").strip()
            store.meta_set("last_error", "；".join(([earlier] if earlier else []) + failed))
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
    if (store.meta_get("ingest_pid") or "").strip() == str(os.getpid()):
        store.meta_set("ingest_pid", "")
    if changed:
        store.meta_set("updated_at", finished)
    if changed or cached:
        store.bump()
    elapsed = time.perf_counter() - started
    print(f"GRAINHR_INGEST {elapsed:.3f}s changed={int(changed)}", flush=True)
    return changed


def _store_page_cache(key, refresh):
    """Keep the holiday carry and the salary rows in the database, so a page only reads them.

    Returns True when a stored table was replaced. A failure leaves the page to build it live.
    """
    from payroll.core.config import parse_month

    try:
        info = parse_month(key)
    except SystemExit:
        return False
    wrote = False
    for name, keep in (
        ("carry", _store_carry),
        ("sheet", _store_sheets),
        ("names", _store_names_status),
    ):
        try:
            wrote = keep(info, refresh) or wrote
        except (Exception, SystemExit) as error:
            print(f"GRAINHR_INGEST {name} {key} not stored: {error}", flush=True)
    return wrote


def _store_names_status(info, refresh):
    """Pre-compute unmatched roster/DAKA names so Today and Attendance skip Excel reads."""
    from payroll.attendance.daka import active_daka_names, load_daka
    from payroll.attendance.lateness import link_groups
    from payroll.attendance.matching import unmatched_names
    from payroll.core.coerce import as_text
    from payroll.core.excel_io import file_stamp, read_excel
    from payroll.core.settings import name_aliases
    from payroll.staff.staff import load_staff, pay_table_path
    from payroll.staff.store import revision as staff_rev

    key = info["key"]
    days = store.cached_frame("days", key)
    if days is None:
        days_path = info["system"] / "days.xlsx"
        if days_path.exists():
            days = read_excel(days_path)
    daka_stamp = None
    try:
        if info["daka"].exists():
            daka_stamp = file_stamp(info["daka"])
    except OSError:
        daka_stamp = None
    pay_stamps = []
    for book in ("bg", "md", "admin"):
        path = pay_table_path(book)
        try:
            pay_stamps.append(file_stamp(path) if path.exists() else None)
        except OSError:
            pay_stamps.append(None)
    aliases = name_aliases()
    stamp = repr((
        staff_rev(),
        daka_stamp,
        tuple(pay_stamps),
        sorted(aliases.items()),
        len(days) if days is not None else 0,
    ))
    stored = store.load_json(f"names_status:{key}")
    if not refresh and isinstance(stored, dict) and stored.get("stamp") == stamp:
        return False

    roster = []
    if days is not None and "Name" in getattr(days, "columns", []):
        roster = sorted({as_text(name) for name in days["Name"] if as_text(name)})
    punches = load_daka(info["daka"]) if info["daka"].exists() else {}
    seen = {as_text(name) for name in active_daka_names(punches) if as_text(name)}
    if not roster and not seen:
        payload = {"ready": False, "roster_left": [], "daka_left": [], "stamp": stamp}
    else:
        try:
            staff = load_staff()
        except SystemExit:
            staff = None
        part = []
        if staff is not None and "part_time" in getattr(staff, "columns", []):
            part = staff[staff["part_time"].fillna(False).astype(bool)].to_dict("records")
        tables = []
        for book in ("bg", "md", "admin"):
            path = pay_table_path(book)
            if path.exists():
                tables.append(read_excel(path))
        links = link_groups(sorted(set(roster) | seen), staff, tables, part)
        roster_left, daka_left = unmatched_names(roster, seen, links, aliases=aliases)
        payload = {
            "ready": not roster_left and not daka_left,
            "roster_left": roster_left,
            "daka_left": daka_left,
            "stamp": stamp,
        }
    store.save_json(f"names_status:{key}", payload)
    return True


def _store_carry(info, refresh):
    from payroll.staff.carry import _build, _stamp
    from payroll.staff.store import revision

    stamp = repr((_stamp(info), revision()))
    stored = store.get_frame("carry", info["key"])
    if not refresh and isinstance(stored, dict) and stored.get("stamp") == stamp:
        return False
    balances, note = _build(info)
    store.put_frame("carry", info["key"], {"balances": balances, "note": note, "stamp": stamp})
    return True


def _store_sheets(info, refresh):
    from payroll.core.labels import BOOKS
    from payroll.pay.payroll import pay_sheet_rows, pay_sheet_stamp
    from payroll.staff.staff import ensure_pay_table, load_staff, pay_table_path

    wrote = False
    staff = None
    for book in BOOKS:
        if not pay_table_path(book).exists():
            continue
        stamp = pay_sheet_stamp(book)
        stored = store.get_frame("sheet", info["key"], book)
        if not refresh and isinstance(stored, dict) and stored.get("stamp") == stamp:
            continue
        if staff is None:
            staff = load_staff()
        rows = pay_sheet_rows(staff, ensure_pay_table(staff, book=book), info)
        store.put_frame("sheet", info["key"], {"stamp": stamp, "rows": rows}, book)
        wrote = True
    return wrote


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
    except (OSError, SystemExit, zipfile.BadZipFile):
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


_ATTENDANCE_CODE_PATHS = ("payroll/attendance",)
_PRICING_CODE_PATHS = (
    "payroll/pay/pricing.py",
    "payroll/pay/notes.py",
    "payroll/pay/segments.py",
    "payroll/pay/draft.py",
    "payroll/core/money.py",
    "payroll/core/holidays.py",
)


def _code_digest(paths):
    import hashlib
    from payroll.core.config import CODE_ROOT

    digest = hashlib.sha256()
    for rel in sorted(paths):
        path = CODE_ROOT / rel
        if path.is_dir():
            files = sorted(path.glob("*.py"))
        elif path.is_file():
            files = [path]
        else:
            continue
        for item in files:
            digest.update(str(item.relative_to(CODE_ROOT)).encode())
            digest.update(item.read_bytes())
    return digest.hexdigest()[:16]


def _one_month(key, books, force, excel):
    from payroll.core.config import parse_month
    from payroll.core.history import is_issued

    info = parse_month(key)
    if is_issued(key) and not force:
        changed = _copy_saved_files(info)
        store.meta_set(f"checked:{key}", _now())
        return changed
    daka_changed = _import_daka(info, force)
    if daka_changed:
        store.meta_set(f"daka_pending:{key}", "1")
    roster_changed, changed_names = _import_rosters(info, force)
    pay_changed = _import_pay(info, force)
    leave_changed = _import_leave(info, force)
    inputs = info["daka"].exists() and info["rosters"].exists()
    has_facts = store.has_frame("facts", key)
    att_code = _code_digest(_ATTENDANCE_CODE_PATHS)
    pay_code = _code_digest(_PRICING_CODE_PATHS)
    stored_att = store.meta_get(f"att_code:{key}")
    stored_pay = store.meta_get(f"pay_code:{key}")
    if has_facts and not stored_att and store.meta_get(f"built_with:{key}"):
        # First pass after switching from VERSION-based checks: adopt current code hashes without a redundant rebuild.
        store.meta_set(f"att_code:{key}", att_code)
        store.meta_set(f"pay_code:{key}", pay_code)
        stored_att, stored_pay = att_code, pay_code
    new_att_code = inputs and stored_att != att_code
    new_pay_code = inputs and stored_pay != pay_code
    roster_changed = roster_changed and changed_names != set()
    changed = daka_changed or roster_changed or pay_changed or leave_changed
    daka_due = inputs and store.meta_get(f"daka_pending:{key}") == "1" and (
        force or not _recent(store.meta_get(f"attendance_at:{key}"), DAKA_REBUILD_SECONDS)
    )
    need_attendance = new_att_code or daka_due or roster_changed or not has_facts
    need_drafts = need_attendance or new_pay_code or pay_changed or not _drafts_ready(key)
    if need_attendance and inputs:
        punches_too = daka_due or store.meta_get(f"daka_pending:{key}") == "1"
        partial = roster_changed and changed_names is not None and has_facts and not (punches_too or new_att_code)
        _rebuild_attendance(info, books, excel, only_names=changed_names if partial else None)
        store.meta_set(f"att_code:{key}", att_code)
        store.meta_set(f"pay_code:{key}", pay_code)
        store.meta_set(f"attendance_at:{key}", _now())
        if not partial:
            store.meta_set(f"daka_pending:{key}", "0")
        store.meta_set(f"roster_wait:{key}", "0")
        changed = True
    elif need_drafts and store.has_frame("facts", key):
        _rebuild_drafts(info, books, excel=False)
        store.meta_set(f"pay_code:{key}", pay_code)
        changed = True
    if not need_attendance:
        store.meta_set(f"roster_wait:{key}", "0")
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
        except (OSError, ValueError, zipfile.BadZipFile):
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


def _roster_names_changed(old_rows, new_rows):
    """Roster names whose shift for a day was added, removed, or edited."""
    def keyed(rows):
        found = {}
        for row in rows:
            found[(row.get("name"), row.get("date"), row.get("shop"))] = row.get("roster")
        return found

    old = keyed(old_rows)
    new = keyed(new_rows)
    names = set()
    for key in set(old) | set(new):
        if old.get(key) != new.get(key) and key[0]:
            names.add(key[0])
    return names


def _mirror_roster(info, shop, path):
    """Keep the month folder copy aligned with the inbox file that was just read."""
    from pathlib import Path
    from payroll.core.excel_io import copy_file

    source = Path(path)
    target = info["rosters"] / shop / source.name
    try:
        if source.resolve() == target.resolve():
            return
    except OSError:
        return
    try:
        copy_file(source, target)
    except OSError:
        return


def _import_daka(info, force):
    del force
    path = info["daka"]
    if not path.exists():
        return False
    if not store.file_changed(path) and store.punches_ready(info["key"]) and store.punches_include_clocks(info["key"]):
        return False
    from payroll.attendance.daka import _parse_daka

    with step("daka-parse"):
        punches = _parse_daka(path)
    store.save_punches(info["key"], punches)
    store.mark_file(path, "daka")
    return True


def _past_dates_wiped(old_rows, new_rows, shop, today_iso, *, min_drop=3):
    """Return sorted past dates (< today_iso) present in existing roster rows for `shop` that vanished in `new_rows`."""
    old_dates = {
        str(r.get("date") or "")[:10]
        for r in (old_rows or [])
        if r.get("shop") == shop and str(r.get("date") or "")[:10] and str(r.get("date") or "")[:10] < today_iso
    }
    if len(old_dates) < min_drop:
        return []
    new_dates = {
        str(r.get("date") or "")[:10]
        for r in (new_rows or [])
        if r.get("shop") == shop and str(r.get("date") or "")[:10] and str(r.get("date") or "")[:10] < today_iso
    }
    dropped = sorted(old_dates - new_dates)
    return dropped if len(dropped) >= min_drop else []


def _import_rosters(info, force):
    """Read roster workbooks that changed, automatically merging GrainHR `roster.db` cells
    (and Auto-Office Mon-Fri + HK Bank Holidays) on top of Google Sheets cell-by-cell.

    - Shops with shifts in `roster.db` (e.g. Retail & 4 shop bakeries) always preserve
      GrainHR edits over Apps Script Google Sheet exports, while seamlessly merging partial
      transition months (e.g. Dec 1-27 from Google Sheets + Dec 28-31 from `roster.db`).
    - Shops with zero `roster.db` entries (e.g. factory shops managed in Sheets)
      stay 100% on Google Sheets unchanged.
    """
    del force
    from datetime import date as date_cls
    from pathlib import Path
    from payroll.attendance.today import cells_from_book, roster_files
    from payroll.core.config import roster_sources

    day = date_cls(info["year"], info["month"], 1)
    _info, found, missing = roster_files(day)
    ready = store.roster_ready(info["key"])

    db_stamp = ""
    use_hybrid = os.environ.get("PAYROLL_DEMO") != "1"
    if use_hybrid:
        try:
            from payroll.roster.store import roster_month_stamp
            db_stamp = roster_month_stamp(info["year"], info["month"])
        except Exception:
            db_stamp = ""
    db_changed = bool(db_stamp and store.meta_get(f"roster_db_stamp:{info['key']}") != db_stamp)

    found_by_shop = {shop: (path, sheet) for shop, path, sheet in found}
    pattern_by_shop = {shop: pattern for _folder, pattern, shop in roster_sources()}

    shops_to_check = []
    seen_s = set()
    for shop, path, _sheet in found:
        if not ready or store.file_changed(path) or db_changed:
            shops_to_check.append(shop)
            seen_s.add(shop)
    if use_hybrid and (not ready or db_changed):
        for shop in pattern_by_shop:
            if shop not in seen_s:
                shops_to_check.append(shop)
                seen_s.add(shop)

    _note_roster_built(info, found)
    if not shops_to_check:
        return False, set()

    store.meta_set(f"roster_wait:{info['key']}", "1")
    old = store.load_roster(info["key"]) or []
    new_rows = []
    read_shops = set()
    failed = list(missing)

    cached_staff_list = None
    cached_month_shifts = None
    if use_hybrid:
        try:
            from payroll.roster.io import active_staff_roster
            from payroll.roster.store import load_month_shifts
            cached_staff_list = active_staff_roster(
                ref_year=info["year"],
                ref_month=info["month"],
                lookback_months=3,
                week_start=day,
            )
            cached_month_shifts = load_month_shifts(info["year"], info["month"])
        except Exception:
            cached_staff_list = None
            cached_month_shifts = None

    hybrid_failed = False
    today_iso = date_cls.today().isoformat()
    for shop in shops_to_check:
        g_entry = found_by_shop.get(shop)
        g_path = g_entry[0] if g_entry else None
        sheet = g_entry[1] if g_entry else info["sheet"]
        pattern = pattern_by_shop.get(shop)
        file_name = pattern.format(year=info["year"], mon=info["month_token"]) if pattern else f"{shop}_{info['year']}_{info['month_token']}"

        used_overlay = False
        if use_hybrid and cached_staff_list is not None:
            try:
                from payroll.attendance.rosters import locate_roster, roster_copy_dirs
                from payroll.roster.io import build_hybrid_shop_workbook
                # Always resolve raw Google Sheet strictly from roster_copy_dirs (never re-read our own mirrored output!)
                raw_google = locate_roster(shop, file_name, roster_copy_dirs())
                xlsx_bytes, merged_cells, used_overlay = build_hybrid_shop_workbook(
                    info,
                    shop,
                    google_path=raw_google,
                    staff_list=cached_staff_list,
                    month_shifts=cached_month_shifts,
                )
                if used_overlay and xlsx_bytes:
                    dropped = _past_dates_wiped(old, merged_cells, shop, today_iso)
                    if dropped:
                        print(
                            f"GRAINHR_INGEST guard: {shop} dropped {len(dropped)} past dates "
                            f"({dropped[0]}..{dropped[-1]}), keeping existing roster",
                            flush=True,
                        )
                        hybrid_failed = True
                        if file_name not in failed:
                            failed.append(file_name)
                        continue
                    target_dir = Path(info["rosters"]) / shop
                    target_dir.mkdir(parents=True, exist_ok=True)
                    target_path = target_dir / f"{file_name}.xlsx"
                    tmp = target_path.with_suffix(".tmp.xlsx")
                    tmp.write_bytes(xlsx_bytes)
                    tmp.replace(target_path)
                    new_rows.extend(merged_cells or [])
                    read_shops.add(shop)
                    store.mark_file(target_path, "roster")
                    if g_path is not None and g_path != target_path:
                        store.mark_file(g_path, "roster")
                    if raw_google is not None and raw_google not in {target_path, g_path}:
                        store.mark_file(raw_google, "roster")
                    failed = [m for m in failed if str(m) != file_name]
                    continue
            except Exception:
                # Transient rclone/FUSE read failure on an existing Google Sheet:
                # NEVER overwrite target_path or advance roster_db_stamp — retry cleanly next tick!
                hybrid_failed = True
                if file_name not in failed:
                    failed.append(file_name)
                continue

        if g_path is None:
            continue
        try:
            plain_cells = cells_from_book(g_path, sheet, shop)
        except (OSError, ValueError, KeyError, zipfile.BadZipFile):
            failed.append(g_path.name)
            continue
        dropped = _past_dates_wiped(old, plain_cells, shop, today_iso)
        if dropped:
            print(
                f"GRAINHR_INGEST guard: {shop} dropped {len(dropped)} past dates "
                f"({dropped[0]}..{dropped[-1]}), keeping existing roster",
                flush=True,
            )
            failed.append(g_path.name)
            continue
        new_rows.extend(plain_cells)
        read_shops.add(shop)
        store.mark_file(g_path, "roster")
        _mirror_roster(info, shop, g_path)

    if db_stamp and not hybrid_failed:
        store.meta_set(f"roster_db_stamp:{info['key']}", db_stamp)

    if not read_shops:
        _save_roster_report(info, failed)
        return False, set()
    if not ready:
        rows = new_rows
        names = None
    else:
        rows = [row for row in old if row.get("shop") not in read_shops] + new_rows
        names = _roster_names_changed(
            [row for row in old if row.get("shop") in read_shops], new_rows,
        )
    store.save_roster(info["key"], rows)
    _save_roster_report(info, failed)
    if names == set():
        store.meta_set(f"roster_wait:{info['key']}", "0")
    return True, names


def _note_roster_built(info, found):
    """Remember the newest roster file this pass has seen, so the page stops saying one is waiting."""
    newest = 0
    for _shop, path, _sheet in found:
        stamp = store.file_stamp(path)
        if stamp:
            newest = max(newest, int(stamp[0]))
    if newest:
        store.meta_set(f"roster_built:{info['key']}", str(newest))
        store.meta_set(f"roster_wait:{info['key']}", "0")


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
    try:
        with step("leave-record"):
            totals, through = _read_names(path, int(info["year"]), int(info["month"]))
    except (OSError, zipfile.BadZipFile):
        return False
    store.save_leave(info["year"], info["month"], totals, through)
    store.mark_file(path, "holiday")
    return True


def _rebuild_attendance(info, books, excel, only_names=None):
    from payroll.attendance.attendance import run_attendance
    from payroll.core.excel_io import read_excel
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
    drafts = _store_drafts(info, facts, books, only_names=only_names)
    days_path = info["system"] / "days.xlsx"
    if days_path.exists():
        try:
            store.put_frame("days", info["key"], read_excel(days_path))
        except (OSError, ValueError, zipfile.BadZipFile):
            pass
    if excel and drafts:
        _write_excel(info, drafts)


def _store_drafts(info, facts, books, only_names=None):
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
            drafted = build_draft(book_info(info, book), facts, only_names=only_names)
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
            from payroll.core.config import parse_month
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
        if os.environ.get("GRAINHR_INGEST_CHILD") == "1":
            months = [part for part in os.environ.get("GRAINHR_MONTHS", "").split(",") if part]
            try:
                run_once(
                    months=months or None,
                    force=os.environ.get("GRAINHR_FORCE") == "1",
                    excel=os.environ.get("GRAINHR_EXCEL", "1") != "0",
                    wait=False,
                )
            except store.Busy:
                return 2
        else:
            run_once()
    except Exception:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
