"""Historical retail pattern mining, HK holiday context, and live GrainHR rest/OT balance engine.

Pure Python (no Streamlit imports). Combines:
1. GrainHR's exact payroll carryover balances (`data/data/balances/YYYY_MM_close.xlsx`,
   `pay_table.xlsx`, `rest_days_given`, `unused_rest`, `holiday_count`) + current month so far.
2. Live rolling retail OT bank (`opening_ot_hours` from latest closing file + net OT/compensation
   hours from intervening worked shifts, honoring per-shop `ot_delta_overrides` and cash payouts,
   plus optional manual adjustments in `roster.db`).
3. Multi-year (2025-2026+) historical shift patterns from `roster.db`, `daily_facts.xlsx`,
   `roster_inbox/`, and optional `data/roster_history/` exports.
"""

import calendar
from collections import Counter, defaultdict
from datetime import date, timedelta
import math
import os
from pathlib import Path
import re
import tempfile
import time

from openpyxl import load_workbook
import pandas as pd

from payroll.core.config import SKIPROWS, home as payroll_home, parse_month
from payroll.core.holidays import GENERAL, STATUTORY, holiday_count, statutory_holidays_for
from payroll.core.money import rest_days_given, unused_rest
from payroll.core.names import chinese
from payroll.core.settings import name_aliases, roster_travel_config
from payroll.roster.io import _match_person, parse_shift_cell
from payroll.roster.store import (
    is_leave_text,
    load_ot_adjustments,
    load_ot_baselines,
    load_ot_day_overrides,
    load_shifts,
    load_shop_rules,
    normalize_shift_text,
    parse_shift_legs,
    pool_for_shop,
    pool_shops,
    shift_hours,
    shift_ot_delta,
    shift_polarity,
)
from payroll.staff.staff import _as_date, _text, load_staff, pay_table_path

_CLOSE_RE = re.compile(r"^(\d{4})_(\d{2})_close(?:_([A-Za-z0-9]+))?\.xlsx$")
_WEEKDAY_EN = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_WEEKDAY_ZH = ("一", "二", "三", "四", "五", "六", "日")
_HOLIDAY_NAMES = {
    (1, 1): "元旦",
    (5, 1): "勞動節",
    (7, 1): "回歸紀念日",
    (10, 1): "國慶日",
    (12, 24): "平安夜",
    (12, 25): "聖誕節",
    (12, 26): "聖誕節翌日",
    (12, 31): "除夕",
}
_XLSX_CACHE = {}
_DRIVE_CACHE = {}
_DRIVE_TTL_S = 600.0


def _read_excel_fast(path):
    """Read Excel with Rust calamine (~4-10x faster than openpyxl), falling back safely."""
    try:
        return pd.read_excel(path, engine="calamine")
    except Exception:
        return pd.read_excel(path, engine="openpyxl")


def _ingest_revision():
    try:
        from payroll.ingest import store as ingest_store
        return str(ingest_store.revision() or "")
    except Exception:
        return ""


def _is_temp_dir(path):
    """True for local unit-test temp dirs where Drive-stat throttling must stay off."""
    if os.environ.get("GRAINHR_SYNC_DISABLED", "").strip() in {"1", "true", "yes"}:
        return True
    s = str(path or "").lower()
    if "_tmp" in s or "pytest" in s:
        return True
    try:
        tmp_root = str(Path(tempfile.gettempdir()).resolve()).lower()
        return str(Path(path).resolve()).lower().startswith(tmp_root)
    except OSError:
        return False


def clear_history_caches():
    _XLSX_CACHE.clear()
    _DRIVE_CACHE.clear()


def _file_stamp(path):
    try:
        st = path.stat()
        return (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return (str(path), 0, 0)


def _safe_float(val, default=0.0):
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    return default if num != num else num


def _round_quarter(hours):
    return round(round(float(hours or 0.0) * 4.0) / 4.0, 2)


def _iter_months(start_ym, end_ym):
    y, m = start_ym
    ey, em = end_ym
    while (y, m) <= (ey, em):
        yield (y, m)
        m += 1
        if m > 12:
            m = 1
            y += 1


def _next_ym(year, month):
    return (year + 1, 1) if month == 12 else (year, month + 1)


def _parse_roster_xlsx(path, shop_code, pool="retail"):
    """Parse one weekly-block shop Excel workbook into [(raw_name, iso_date, shop_code, shift_text, split_shop, split_end)]."""
    stamp = ("roster", str(shop_code or ""), str(pool or ""), *_file_stamp(path))
    cached = _XLSX_CACHE.get(stamp)
    if cached is not None:
        return cached

    rows_out = []
    try:
        wb = load_workbook(path, read_only=True, data_only=True)
    except Exception:
        _XLSX_CACHE[stamp] = rows_out
        return rows_out

    try:
        ws = wb.active
        all_rows = list(ws.iter_rows(values_only=True))
    except Exception:
        all_rows = []
    finally:
        try:
            wb.close()
        except Exception:
            pass

    if len(all_rows) <= SKIPROWS:
        _XLSX_CACHE[stamp] = rows_out
        return rows_out

    idx = SKIPROWS
    while idx < len(all_rows):
        row = all_rows[idx]
        first = str(row[0] or "").strip() if row else ""
        # Detect weekly block header row where columns 1..7 hold dates
        col_dates = {}
        for col_i in range(1, min(8, len(row))):
            d = _as_date(row[col_i])
            if d is not None:
                col_dates[col_i] = d
        if col_dates and first in {"", "Name", "姓名"}:
            idx += 1
            while idx < len(all_rows):
                srow = all_rows[idx]
                name = str(srow[0] or "").strip() if srow else ""
                if not name:
                    break
                if name in {"Name", "姓名"}:
                    break
                # Stop if next header row begins
                if any(_as_date(srow[c]) is not None for c in range(1, min(8, len(srow)))):
                    break
                for col_i, d in col_dates.items():
                    if col_i >= len(srow):
                        continue
                    cell = srow[col_i]
                    if cell is None or str(cell).strip() == "":
                        continue
                    stxt, scode, ssplit, send = parse_shift_cell(str(cell), shop_code, pool)
                    if stxt:
                        rows_out.append((name, d.isoformat(), scode or shop_code, stxt, ssplit, send))
                idx += 1
            continue
        idx += 1

    _XLSX_CACHE[stamp] = rows_out
    return rows_out


def _parse_daily_facts_frame(df, pool="retail"):
    """Extract shift rows from a daily_facts DataFrame (from local ingest.db or Excel)."""
    rows_out = []
    if df is None or getattr(df, "empty", True):
        return rows_out
    if not {"date", "name", "shop", "roster"} <= set(df.columns):
        return rows_out
    for d_val, name_v, shop_v, roster_v in zip(df["date"], df["name"], df["shop"], df["roster"]):
        d = _as_date(d_val)
        name = str(name_v or "").strip()
        shop = str(shop_v or "").strip()
        roster = str(roster_v or "").strip()
        if d is None or not name or not roster or roster.lower() == "nan":
            continue
        if pool and shop and pool_for_shop(shop) != pool:
            continue
        stxt, scode, ssplit, send = parse_shift_cell(roster, shop, pool)
        if not stxt and is_leave_text(roster):
            stxt, scode = roster, shop
        if stxt:
            rows_out.append((name, d.isoformat(), scode or shop, stxt, ssplit, send))
    return rows_out


def _parse_daily_facts_xlsx(path, pool="retail"):
    """Read raw shift rows from one months/YYYY_MM/_system/daily_facts.xlsx (calamine-accelerated)."""
    stamp = ("daily_facts", str(pool or ""), *_file_stamp(path))
    cached = _XLSX_CACHE.get(stamp)
    if cached is not None:
        return cached
    try:
        df = _read_excel_fast(path)
    except Exception:
        _XLSX_CACHE[stamp] = []
        return []
    rows_out = _parse_daily_facts_frame(df, pool=pool)
    _XLSX_CACHE[stamp] = rows_out
    return rows_out


def _month_facts_rows(base, year, month, pool="retail"):
    """Load one month's parsed daily_facts shift rows: local SQLite `ingest.db` (~4ms) first, Drive Excel fallback."""
    ym_dash = f"{int(year):04d}-{int(month):02d}"
    use_ingest = not _is_temp_dir(base)
    now_t = time.monotonic()
    if use_ingest:
        rev = _ingest_revision()
        ckey = ("month_facts", str(base), ym_dash, str(pool or ""))
        cached = _DRIVE_CACHE.get(ckey)
        if cached and cached.get("rev") == rev and (now_t - cached["at"]) < _DRIVE_TTL_S:
            return cached["rows"]
        try:
            from payroll.ingest import store as ingest_store
            df = ingest_store.cached_frame("facts", ym_dash)
            if df is not None and len(df):
                rows = _parse_daily_facts_frame(df, pool=pool)
                _DRIVE_CACHE[ckey] = {"at": now_t, "rev": rev, "rows": rows}
                return rows
        except Exception:
            pass
    facts = base / "months" / f"{int(year):04d}_{int(month):02d}" / "_system" / "daily_facts.xlsx"
    if not facts.is_file():
        if use_ingest:
            _DRIVE_CACHE[("month_facts", str(base), ym_dash, str(pool or ""))] = {
                "at": now_t, "rev": _ingest_revision(), "rows": [],
            }
        return []
    rows = _parse_daily_facts_xlsx(facts, pool=pool)
    if use_ingest:
        _DRIVE_CACHE[("month_facts", str(base), ym_dash, str(pool or ""))] = {
            "at": now_t, "rev": _ingest_revision(), "rows": rows,
        }
    return rows


def _roster_history_rows(base, pool="retail"):
    """Cached raw rows from optional data/roster_history/<shop>/*.xlsx (skips Drive scan when empty)."""
    use_cache = not _is_temp_dir(base)
    ckey = ("roster_history_raw", str(base), str(pool or ""))
    now_t = time.monotonic()
    cached = _DRIVE_CACHE.get(ckey)
    if use_cache and cached and (now_t - cached["at"]) < _DRIVE_TTL_S:
        return cached["rows"]
    rows_out = []
    hist_root = base / "roster_history"
    if hist_root.is_dir():
        for shop_dir in sorted(hist_root.iterdir()):
            if not shop_dir.is_dir():
                continue
            shop_code = shop_dir.name
            if pool and pool_for_shop(shop_code) != pool:
                continue
            for xlsx in sorted(shop_dir.glob("*.xlsx")):
                if xlsx.name.startswith("~$"):
                    continue
                rows_out.extend(_parse_roster_xlsx(xlsx, shop_code, pool=pool))
    if use_cache:
        _DRIVE_CACHE[ckey] = {"at": now_t, "rows": rows_out}
    return rows_out


def _available_fact_months(base):
    """Cached sorted list of (year, month) present under months/YYYY_MM/."""
    use_cache = not _is_temp_dir(base)
    ckey = ("months_list", str(base))
    now_t = time.monotonic()
    cached = _DRIVE_CACHE.get(ckey)
    if use_cache and cached and (now_t - cached["at"]) < _DRIVE_TTL_S:
        return cached["yms"]
    yms = []
    months_dir = base / "months"
    if months_dir.is_dir():
        for mdir in sorted(months_dir.iterdir()):
            nm = mdir.name
            if len(nm) == 7 and nm[4] == "_" and nm[:4].isdigit() and nm[5:].isdigit():
                yms.append((int(nm[:4]), int(nm[5:])))
    if use_cache:
        _DRIVE_CACHE[ckey] = {"at": now_t, "yms": yms}
    return yms


def load_historical_shifts(people, *, pool="retail", from_date=None, up_to_date=None):
    """Load merged historical shifts keyed by (employee_no, iso_date).

    Priority: roster.db > ingest.db / months/YYYY_MM/_system/daily_facts.xlsx > roster_history/.
    Pass `from_date` whenever only recent months are needed (e.g. after last closing balance)
    so older closed months are never scanned.
    """
    base = payroll_home()
    aliases = name_aliases()
    from_iso = from_date.isoformat() if isinstance(from_date, date) else (str(from_date)[:10] if from_date else None)
    cutoff = up_to_date.isoformat() if isinstance(up_to_date, date) else (str(up_to_date)[:10] if up_to_date else None)
    pool_people = [p for p in people if not pool or p.get("pool") == pool]
    name_cache = {}

    def _resolve_emp(raw_name):
        if raw_name in name_cache:
            return name_cache[raw_name]
        person = _match_person(raw_name, pool_people, aliases)
        emp = person["employee_no"] if person else ""
        name_cache[raw_name] = emp
        return emp

    merged = {}

    def _store_same_source(emp, iso, scode, stxt, ssplit, send, source_name):
        """Insert or merge split-shift rows from the same source on the same (emp, date)."""
        norm_txt = normalize_shift_text(stxt)
        # Normalize full-day cross-shop notation like "12:15-21:45/TW" (split_shop set, no later split_end)
        if ssplit and not is_leave_text(norm_txt):
            m_full = re.match(r"(\d{2}:\d{2})-(\d{2}:\d{2})", norm_txt)
            if not send or (m_full and send == m_full.group(2)):
                scode = ssplit
                ssplit = ""
                send = ""
        key = (emp, iso)
        existing = merged.get(key)
        if (
            existing
            and existing.get("source") == source_name
            and not is_leave_text(existing.get("shift_text") or "")
            and not is_leave_text(norm_txt)
            and existing.get("shift_text") != norm_txt
            and existing.get("shop_code") != scode
        ):
            # Merge two consecutive shop shifts on the same day into one split shift
            m1 = re.match(r"(\d{2}:\d{2})-(\d{2}:\d{2})", existing["shift_text"])
            m2 = re.match(r"(\d{2}:\d{2})-(\d{2}:\d{2})", norm_txt)
            if m1 and m2:
                if m1.group(1) <= m2.group(1):
                    existing["split_shop"] = scode
                    existing["split_end"] = send or m2.group(2)
                else:
                    merged[key] = {
                        "employee_no": emp,
                        "work_date": iso,
                        "shop_code": scode,
                        "shift_text": norm_txt,
                        "split_shop": existing["shop_code"],
                        "split_end": existing.get("split_end") or m1.group(2),
                        "source": source_name,
                    }
                return
        merged[key] = {
            "employee_no": emp,
            "work_date": iso,
            "shop_code": scode,
            "shift_text": norm_txt,
            "split_shop": ssplit,
            "split_end": send,
            "source": source_name,
        }

    # 1. Optional legacy data/roster_history/<shop>/*.xlsx (cached; skipped in <0.1ms when empty)
    for raw_name, iso, scode, stxt, ssplit, send in _roster_history_rows(base, pool=pool):
        if from_iso and iso < from_iso:
            continue
        if cutoff and iso > cutoff:
            continue
        emp = _resolve_emp(raw_name)
        if not emp:
            continue
        _store_same_source(emp, iso, scode, stxt, ssplit, send, "roster_history")

    # 2. Month-scoped daily_facts (local SQLite ingest.db first ~4ms, Drive calamine fallback)
    if from_iso and cutoff:
        try:
            start_ym = (int(from_iso[:4]), int(from_iso[5:7]))
            end_ym_q = (int(cutoff[:4]), int(cutoff[5:7]))
            target_yms = list(_iter_months(start_ym, end_ym_q))
        except ValueError:
            target_yms = _available_fact_months(base)
    else:
        target_yms = _available_fact_months(base)
        if from_iso:
            try:
                s_ym = (int(from_iso[:4]), int(from_iso[5:7]))
                target_yms = [ym for ym in target_yms if ym >= s_ym]
            except ValueError:
                pass
        if cutoff:
            try:
                e_ym = (int(cutoff[:4]), int(cutoff[5:7]))
                target_yms = [ym for ym in target_yms if ym <= e_ym]
            except ValueError:
                pass

    for y, m in target_yms:
        for raw_name, iso, scode, stxt, ssplit, send in _month_facts_rows(base, y, m, pool=pool):
            if from_iso and iso < from_iso:
                continue
            if cutoff and iso > cutoff:
                continue
            emp = _resolve_emp(raw_name)
            if not emp:
                continue
            _store_same_source(emp, iso, scode, stxt, ssplit, send, "daily_facts")

    # 3. Highest priority: local SQLite roster.db (always read live — ~3ms!)
    db_start = from_iso or "2020-01-01"
    db_end = cutoff or "2099-12-31"
    for row in load_shifts(db_start, db_end, pool=pool):
        emp = str(row.get("employee_no") or "").strip()
        iso = str(row.get("work_date") or "").strip()[:10]
        if not emp or not iso:
            continue
        merged[(emp, iso)] = {
            "employee_no": emp,
            "work_date": iso,
            "shop_code": str(row.get("shop_code") or "").strip(),
            "shift_text": normalize_shift_text(row.get("shift_text") or ""),
            "split_shop": str(row.get("split_shop") or "").strip(),
            "split_end": str(row.get("split_end") or "").strip(),
            "source": "roster_db",
        }

    return merged


def _latest_close_file(book, before_ym):
    """Find latest YYYY_MM_close[_book].xlsx strictly before `before_ym`."""
    folder = payroll_home() / "data" / "balances"
    if not folder.is_dir():
        return None, None
    best = None
    best_ym = None
    for path in folder.glob("*.xlsx"):
        m = _CLOSE_RE.match(path.name)
        if not m:
            continue
        which = m.group(3) or "bg"
        if which != book:
            continue
        ym = (int(m.group(1)), int(m.group(2)))
        if ym < before_ym and (best_ym is None or ym > best_ym):
            best_ym = ym
            best = path
    return best_ym, best


def _paid_out_ot_in_month(year, month):
    """Read any OT hours already chosen for cash payout (`ot_choice == 'pay'`) in adjustments.xlsx."""
    base = payroll_home()
    path = base / "months" / f"{int(year):04d}_{int(month):02d}" / "_system" / "adjustments.xlsx"
    ckey = ("paid_ot", str(path))
    now_t = time.monotonic()
    cached = _DRIVE_CACHE.get(ckey)
    if cached and not _is_temp_dir(base) and (now_t - cached["at"]) < _DRIVE_TTL_S:
        return cached["value"]
    stamp = _file_stamp(path)
    if cached and cached.get("stamp") == stamp:
        cached["at"] = now_t
        return cached["value"]
    if not path.is_file():
        _DRIVE_CACHE[ckey] = {"at": now_t, "stamp": stamp, "value": {}}
        return {}
    try:
        df = _read_excel_fast(path)
    except Exception:
        return {}
    out = {}
    if "employee_no" not in df.columns:
        _DRIVE_CACHE[ckey] = {"at": now_t, "stamp": stamp, "value": out}
        return out
    for _, row in df.iterrows():
        emp = _text(row.get("employee_no"))
        if not emp:
            continue
        choice = _text(row.get("ot_choice")).lower()
        paid_h = _safe_float(row.get("ot_hours_paid"), 0.0)
        if choice == "pay" and paid_h > 0:
            out[emp] = out.get(emp, 0.0) + paid_h
    _DRIVE_CACHE[ckey] = {"at": now_t, "stamp": stamp, "value": out}
    return out


def _cached_pay_meta(book="bg"):
    base = payroll_home()
    pt_path = pay_table_path(book)
    ckey = ("pay_meta", str(pt_path))
    now_t = time.monotonic()
    cached = _DRIVE_CACHE.get(ckey)
    if cached and not _is_temp_dir(base) and (now_t - cached["at"]) < _DRIVE_TTL_S:
        return cached["value"]
    stamp = _file_stamp(pt_path)
    if cached and cached.get("stamp") == stamp:
        cached["at"] = now_t
        return cached["value"]
    pay_meta = {}
    if pt_path.is_file():
        try:
            pt_df = _read_excel_fast(pt_path)
            for _, r in pt_df.iterrows():
                emp = _text(r.get("employee_no"))
                if emp:
                    pay_meta[emp] = {
                        "scheme": _text(r.get("scheme")),
                        "rest_days_month": _safe_float(r.get("rest_days_month"), 6.0),
                    }
        except Exception:
            pass
    _DRIVE_CACHE[ckey] = {"at": now_t, "stamp": stamp, "value": pay_meta}
    return pay_meta


def _cached_close_rows(book, before_ym):
    base = payroll_home()
    ckey = ("close_rows", str(base), str(book), tuple(before_ym))
    now_t = time.monotonic()
    cached = _DRIVE_CACHE.get(ckey)
    if cached and not _is_temp_dir(base) and (now_t - cached["at"]) < _DRIVE_TTL_S:
        return cached["close_ym"], cached["rows"]
    close_ym, close_path = _latest_close_file(book, before_ym)
    stamp = _file_stamp(close_path) if close_path else ("", 0, 0)
    if cached and cached.get("close_ym") == close_ym and cached.get("stamp") == stamp:
        cached["at"] = now_t
        return cached["close_ym"], cached["rows"]
    close_rows = {}
    if close_path and close_path.is_file():
        try:
            cdf = _read_excel_fast(close_path)
            for _, r in cdf.iterrows():
                emp = _text(r.get("employee_no"))
                if emp:
                    close_rows[emp] = {
                        "opening_rest": _safe_float(r.get("opening_rest"), 0.0),
                        "had_sick": int(_safe_float(r.get("had_sick"), 0.0) > 0),
                        "opening_ot_hours": _safe_float(r.get("opening_ot_hours"), 0.0),
                    }
        except Exception:
            pass
    _DRIVE_CACHE[ckey] = {"at": now_t, "close_ym": close_ym, "stamp": stamp, "rows": close_rows}
    return close_ym, close_rows


def _hhmm_to_mins(text):
    s = str(text or "").strip()
    if not s or ":" not in s:
        return None
    parts = s.split(":", 1)
    try:
        return int(parts[0]) * 60 + int(parts[1][:2])
    except (TypeError, ValueError):
        return None


def _mins_to_hhmm(mins):
    return f"{int(mins) // 60:02d}:{int(mins) % 60:02d}"


def _index_daka_raw(raw):
    by_zh = defaultdict(dict)
    by_exact = defaultdict(dict)
    for key, rec in (raw or {}).items():
        if not isinstance(key, tuple) or len(key) != 2 or not isinstance(rec, dict):
            continue
        nm, iso = str(key[0] or "").strip(), str(key[1] or "").strip()[:10]
        if not nm or not iso:
            continue
        by_exact[nm.lower()][iso] = rec
        zh = chinese(nm)
        if zh:
            by_zh[zh][iso] = rec
    return dict(by_zh), dict(by_exact)


def _cached_daka_month(y, m):
    """Load & pre-index one month's DAKA punches: local SQLite ingest.db first, daka.csv fallback."""
    from payroll.attendance.daka import load_daka

    base = payroll_home()
    ym_dash = f"{int(y):04d}-{int(m):02d}"
    use_ingest = not _is_temp_dir(base)
    now_t = time.monotonic()

    if use_ingest:
        rev = _ingest_revision()
        ckey_i = ("daka_idx_ingest", str(base), ym_dash)
        cached_i = _DRIVE_CACHE.get(ckey_i)
        if cached_i and cached_i.get("rev") == rev and (now_t - cached_i["at"]) < _DRIVE_TTL_S:
            return cached_i["loaded"], cached_i["by_zh"], cached_i["by_exact"]
        try:
            from payroll.ingest import store as ingest_store
            raw_i = ingest_store.punches_for(ym_dash)
            if raw_i:
                by_zh, by_exact = _index_daka_raw(raw_i)
                _DRIVE_CACHE[ckey_i] = {
                    "at": now_t, "rev": rev, "loaded": True, "by_zh": by_zh, "by_exact": by_exact,
                }
                return True, by_zh, by_exact
        except Exception:
            pass

    daka_path = base / "months" / f"{int(y):04d}_{int(m):02d}" / "daka.csv"
    ckey = ("daka_idx_csv", str(daka_path))
    cached = _DRIVE_CACHE.get(ckey)
    if cached and use_ingest and (now_t - cached["at"]) < _DRIVE_TTL_S:
        return cached["loaded"], cached["by_zh"], cached["by_exact"]
    stamp = _file_stamp(daka_path)
    if cached and cached.get("stamp") == stamp:
        cached["at"] = now_t
        return cached["loaded"], cached["by_zh"], cached["by_exact"]
    if not daka_path.is_file():
        _DRIVE_CACHE[ckey] = {"at": now_t, "stamp": stamp, "loaded": False, "by_zh": {}, "by_exact": {}}
        return False, {}, {}
    try:
        raw = load_daka(daka_path)
    except Exception:
        return False, {}, {}
    by_zh, by_exact = _index_daka_raw(raw)
    _DRIVE_CACHE[ckey] = {"at": now_t, "stamp": stamp, "loaded": True, "by_zh": by_zh, "by_exact": by_exact}
    return True, by_zh, by_exact


def _load_daka_for_months(ym_list):
    """Load pre-indexed DAKA punches for a set of (year, month) tuples (~0.1ms warm)."""
    by_zh = defaultdict(dict)
    by_exact = defaultdict(dict)
    loaded_months = set()
    for y, m in sorted(set(ym_list)):
        loaded, m_zh, m_exact = _cached_daka_month(y, m)
        if not loaded:
            continue
        loaded_months.add((int(y), int(m)))
        for zh, days_map in m_zh.items():
            by_zh[zh].update(days_map)
        for nm, days_map in m_exact.items():
            by_exact[nm].update(days_map)
    return {"by_zh": by_zh, "by_exact": by_exact, "loaded_months": loaded_months}


def _daka_punch_for_person(daka_index, person, iso, aliases):
    if not daka_index:
        return None
    by_zh = daka_index.get("by_zh") or {}
    by_exact = daka_index.get("by_exact") or {}
    zh = chinese(person.get("name_zh") or "")
    if zh and iso in by_zh.get(zh, {}):
        return by_zh[zh][iso]
    for cand in (
        person.get("roster_name"),
        person.get("name_zh"),
        person.get("roster_hint"),
        person.get("name_en"),
    ):
        c = str(cand or "").strip().lower()
        if c and iso in by_exact.get(c, {}):
            return by_exact[c][iso]
    emp = person.get("employee_no") or ""
    for alias_k, alias_v in (aliases or {}).items():
        if alias_v in {emp, person.get("name_zh")} and str(alias_k).strip().lower() in by_exact:
            hit = by_exact[str(alias_k).strip().lower()].get(iso)
            if hit is not None:
                return hit
    return None


def _chronological_clock_mins(punch_rec):
    """Sorted unique punch minutes (deduplicating <= 5 min double-taps) from punch_rec['clocks']."""
    pts = []
    for item in (punch_rec or {}).get("clocks") or []:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            m = _hhmm_to_mins(item[1])
            if m is not None:
                pts.append(m)
    for field in ("in", "out"):
        m = _hhmm_to_mins((punch_rec or {}).get(field))
        if m is not None:
            pts.append(m)
    pts.sort()
    clean = []
    for m in pts:
        if clean and (m - clean[-1]) <= 5:
            continue
        clean.append(m)
    return clean


def _evaluate_daka_day(shift_row, punch_rec, *, rules_by_shop, has_month_daka=True):
    """Reconcile one past completed day's scheduled shift against actual DAKA punches.

    Returns dict with:
      roster_delta, daka_delta, effective_delta, status, needs_review, flag_reason, daka_text, daka_places
    """
    st = str((shift_row or {}).get("shift_text") or "").strip()
    sc = str((shift_row or {}).get("shop_code") or "").strip()
    se = str((shift_row or {}).get("split_end") or "").strip()
    is_lv = (not st) or is_leave_text(st)
    roster_delta = 0.0 if is_lv else shift_ot_delta(st, shop_code=sc, split_end=se, rules_by_shop=rules_by_shop)

    din = str((punch_rec or {}).get("in") or "").strip()
    dout = str((punch_rec or {}).get("out") or "").strip()
    in_pl = str((punch_rec or {}).get("in_place") or (punch_rec or {}).get("place") or "").strip()
    out_pl = str((punch_rec or {}).get("out_place") or "").strip()
    in_code = str((punch_rec or {}).get("in_code") or (punch_rec or {}).get("code") or "").strip()
    out_code = str((punch_rec or {}).get("out_code") or "").strip()
    daka_text = f"{din}-{dout}" if (din or dout) else ""
    daka_places = f"{in_pl} -> {out_pl}" if (in_pl and out_pl and in_pl != out_pl) else (in_pl or out_pl)

    d1, d2 = _hhmm_to_mins(din), _hhmm_to_mins(dout)
    clock_pts = _chronological_clock_mins(punch_rec) if punch_rec else []

    if is_lv:
        if d1 is not None and d2 is not None and (d2 - d1) >= 180:
            raw_h = _round_quarter((d2 - d1) / 60.0)
            return {
                "roster_delta": 0.0,
                "daka_delta": raw_h,
                "effective_delta": 0.0,
                "status": "review",
                "needs_review": True,
                "flag_reason": f"更表寫「{st or '空白'}」但有打卡 {din}-{dout}（{raw_h:g}h），請核對",
                "daka_text": daka_text,
                "daka_places": daka_places,
            }
        return {
            "roster_delta": 0.0,
            "daka_delta": 0.0,
            "effective_delta": 0.0,
            "status": "leave",
            "needs_review": False,
            "flag_reason": "",
            "daka_text": daka_text,
            "daka_places": daka_places,
        }

    # No DAKA file loaded for this month yet -> trust roster cleanly without noisy flags
    if not has_month_daka:
        return {
            "roster_delta": roster_delta,
            "daka_delta": roster_delta,
            "effective_delta": roster_delta,
            "status": "roster_only",
            "needs_review": False,
            "flag_reason": "",
            "daka_text": daka_text,
            "daka_places": daka_places,
        }

    # Parse scheduled start/end minutes across 1-, 2-, or 3-leg shifts
    legs = parse_shift_legs(shift_row or {})
    if legs:
        s1 = _hhmm_to_mins(legs[0][1])
        s2 = _hhmm_to_mins(legs[-1][2])
    else:
        times = re.findall(r"\d{1,2}:\d{2}", st + (" " + se if se else ""))
        s1 = _hhmm_to_mins(times[0]) if len(times) >= 2 else None
        s2 = _hhmm_to_mins(times[-1]) if len(times) >= 2 else None

    if s1 is None or s2 is None or s2 <= s1:
        return {
            "roster_delta": roster_delta,
            "daka_delta": roster_delta,
            "effective_delta": roster_delta,
            "status": "matched",
            "needs_review": False,
            "flag_reason": "",
            "daka_text": daka_text,
            "daka_places": daka_places,
        }

    # Incomplete / missing punch on a workday -> keep roster safely and flag
    if d1 is None or d2 is None or (d2 - d1) < 180:
        if not din and not dout:
            return {
                "roster_delta": roster_delta,
                "daka_delta": roster_delta,
                "effective_delta": roster_delta,
                "status": "incomplete",
                "needs_review": True,
                "flag_reason": "無打卡紀錄，暫沿用更表",
                "daka_text": "",
                "daka_places": "",
            }
        return {
            "roster_delta": roster_delta,
            "daka_delta": roster_delta,
            "effective_delta": roster_delta,
            "status": "incomplete",
            "needs_review": True,
            "flag_reason": f"打卡不全（{din or '缺上班'}/{dout or '缺下班'}），暫沿用更表",
            "daka_text": daka_text,
            "daka_places": daka_places,
        }

    # Detect broken/split shift with a >120 min midday break between punch #2 and punch #3
    # (e.g. 08:25-10:16 + 14:58-21:45 has break = 282m; normal 4/5-punch days have lunch ~50-65m)
    if len(clock_pts) >= 4:
        mid_break = clock_pts[2] - clock_pts[1]
        if mid_break > 120 and (clock_pts[1] - clock_pts[0]) >= 60:
            return {
                "roster_delta": roster_delta,
                "daka_delta": roster_delta,
                "effective_delta": roster_delta,
                "status": "review",
                "needs_review": True,
                "flag_reason": f"疑為分段更（中間空檔 {mid_break} 分鐘），暫沿用更表請核對",
                "daka_text": daka_text,
                "daka_places": daka_places,
            }

    early_in = s1 - d1
    late_in = d1 - s1
    late_out = d2 - s2
    early_out = s2 - d2

    # Normal tolerance window: early clock-in <= 35m, late in <= 20m, late out < 30m, early out < 25m
    if early_in <= 35 and late_in <= 20 and late_out < 30 and early_out < 25:
        return {
            "roster_delta": roster_delta,
            "daka_delta": roster_delta,
            "effective_delta": roster_delta,
            "status": "matched",
            "needs_review": False,
            "flag_reason": "",
            "daka_text": daka_text,
            "daka_places": daka_places,
        }

    # Detect likely forgotten morning clock-in (first punch >= 2h late followed by lunch return ~40-75m later)
    if late_in >= 120:
        lunch_like = len(clock_pts) >= 3 and (40 <= (clock_pts[1] - clock_pts[0]) <= 75)
        if lunch_like or late_in >= 180:
            return {
                "roster_delta": roster_delta,
                "daka_delta": roster_delta,
                "effective_delta": roster_delta,
                "status": "review",
                "needs_review": True,
                "flag_reason": f"疑忘記打上班卡（首卡 {din} vs 更表 {_mins_to_hhmm(s1)}），暫沿用更表",
                "daka_text": daka_text,
                "daka_places": daka_places,
            }

    # High-confidence DAKA adjustment relative to roster_delta (preserves per-shop ot_delta_overrides!)
    eff1, eff2 = s1, s2
    reasons = []
    if early_in >= 40:
        # Staff swapped to an earlier shift start (snap up to 15m since people arrive 5-15m early)
        eff1 = ((d1 + 14) // 15) * 15
        reasons.append(f"提早開工 {din}（更表 {_mins_to_hhmm(s1)}）")
    elif late_in >= 30:
        eff1 = (d1 // 15) * 15
        reasons.append(f"較遲開工 {din}（更表 {_mins_to_hhmm(s1)}）")

    if late_out >= 30:
        cross_shop = bool(in_code and out_code and in_code != out_code)
        if cross_shop or late_out >= 90:
            # Cross-shop evening cover or major OT: snap to nearest 15 min (e.g. 21:15 -> +3.25h)
            eff2 = int(round(d2 / 15.0)) * 15
        else:
            # Same-shop late finish: payroll 30-min floor (e.g. +54m -> +0.5h)
            eff2 = s2 + (late_out // 30) * 30
        reasons.append(f"超時收工 {dout}（更表 {_mins_to_hhmm(s2)}）")
    elif early_out >= 25:
        eff2 = int(round(d2 / 15.0)) * 15
        reasons.append(f"早收 {dout}（更表 {_mins_to_hhmm(s2)}）")

    delta_shift_mins = (s1 - eff1) + (eff2 - s2)
    daka_delta = _round_quarter(roster_delta + delta_shift_mins / 60.0)
    return {
        "roster_delta": roster_delta,
        "daka_delta": daka_delta,
        "effective_delta": daka_delta,
        "status": "daka_adjusted",
        "needs_review": True,
        "flag_reason": "、".join(reasons) or "打卡與更表有差異",
        "daka_text": daka_text,
        "daka_places": daka_places,
    }


def compute_retail_balances(
    people,
    week_dates,
    *,
    pool="retail",
    staff_df=None,
    historical_shifts=None,
    rules_by_shop=None,
    daka_index=None,
    today_date=None,
):
    """Compute exact GrainHR rest-day remaining & DAKA-verified rolling OT ledger for each active FT staff.

    - Rest days: opening_rest (from latest YYYY_MM_close.xlsx) + entitlement (6 local / 4 mainland,
      -1 if local & had_sick last month, new-joiner floor(days/5) cap) + holiday_count(info, 'bg')
      - rest days taken so far before week_start.
    - OT ledger (single source of truth):
      1. If an employee has a locked checkpoint in `ot_baselines` (`as_of_date < week_start`), starts from
         that verified balance and accumulates ONLY days strictly after `as_of_date` (zero old-sheet drift).
      2. Otherwise falls back to `opening_ot_hours` from latest `YYYY_MM_close.xlsx`.
      3. For each past completed day (`work_date < today_date`): honors `ot_day_overrides` first, then
         cross-checks scheduled shift vs actual `daka.csv` punches (wrong-button safe), auto-applying
         high-confidence DAKA changes and flagging discrepancies for 1-click HR confirmation.
      4. Subtracts any cash-paid OT (`adjustments.xlsx`) and adds optional `ot_bank_adjustments`.
    """
    if not week_dates:
        return {}
    week_start = week_dates[0]
    week_end = week_dates[-1]
    week_start_iso = week_start.isoformat()
    week_end_iso = week_end.isoformat()
    today_d = today_date if isinstance(today_date, date) else date.today()
    today_iso = today_d.isoformat()
    primary_ym = (week_start.year, week_start.month)
    end_ym = (week_end.year, week_end.month)
    cross_month = primary_ym != end_ym

    if staff_df is None:
        try:
            staff_df = load_staff()
        except SystemExit:
            staff_df = pd.DataFrame()
    join_by_emp = {}
    if not staff_df.empty and "employee_no" in staff_df.columns:
        emp_col = staff_df["employee_no"].tolist()
        join_col = staff_df["join_date"].tolist() if "join_date" in staff_df.columns else [None] * len(emp_col)
        for emp_v, join_v in zip(emp_col, join_col):
            emp = _text(emp_v)
            if emp:
                join_by_emp[emp] = _as_date(join_v)

    # Load pay_table.xlsx (bg book covers retail FT) & latest closing balance (cached off Drive!)
    pay_meta = _cached_pay_meta("bg")
    close_ym, close_rows = _cached_close_rows("bg", primary_ym)

    manual_ot = load_ot_adjustments()
    ot_baselines = load_ot_baselines()
    day_overrides = load_ot_day_overrides()
    aliases = name_aliases()

    # Months to roll forward from close_ym+1 through primary_ym (only load history from this month onward!)
    roll_start = _next_ym(*close_ym) if close_ym else primary_ym
    months_to_roll = list(_iter_months(roll_start, primary_ym))

    if rules_by_shop is None:
        rules_by_shop = load_shop_rules(pool)
    if historical_shifts is None:
        hist_from = date(roll_start[0], roll_start[1], 1).isoformat()
        earliest_bl = min(
            (str(b.get("as_of_date") or "")[:10] for b in ot_baselines.values() if b.get("as_of_date")),
            default="",
        )
        if earliest_bl and earliest_bl < hist_from:
            hist_from = earliest_bl
        historical_shifts = load_historical_shifts(
            people, pool=pool, from_date=hist_from, up_to_date=week_start - timedelta(days=1)
        )

    # Also load current target week's shifts from roster.db for full audit ledger view
    wk_db_shifts = {}
    for row in load_shifts(week_start_iso, week_end_iso, pool=pool):
        e_k = str(row.get("employee_no") or "").strip()
        d_k = str(row.get("work_date") or "").strip()[:10]
        if e_k and d_k:
            wk_db_shifts[(e_k, d_k)] = row

    # Index historical shifts strictly before week_start by (emp, year, month) and (emp, iso)
    shifts_by_emp_ym = defaultdict(list)
    hist_by_emp_iso = {}
    cutoff_iso = (week_start - timedelta(days=1)).isoformat()
    for (emp, iso), row in historical_shifts.items():
        if iso > cutoff_iso:
            continue
        hist_by_emp_iso[(emp, iso)] = row
        try:
            y = int(iso[:4])
            m = int(iso[5:7])
        except ValueError:
            continue
        shifts_by_emp_ym[(emp, y, m)].append(row)

    daka_months = set(months_to_roll) | {primary_ym, end_ym}
    if daka_index is None:
        daka_index = _load_daka_for_months(daka_months)
    paid_ot_by_ym = {ym: _paid_out_ot_in_month(*ym) for ym in months_to_roll}

    close_label = f"{close_ym[0]}-{close_ym[1]:02d}" if close_ym else "無結轉檔"
    out = {}

    for person in people:
        emp = person["employee_no"]
        if person.get("is_pt"):
            out[emp] = {
                "is_pt": True,
                "close_month": close_label,
                "rest_opening": 0.0,
                "rest_entitlement": 0.0,
                "rest_statutory": 0,
                "rest_taken_before_week": 0,
                "rest_remaining": None,
                "rest_next_month_pool": None,
                "rest_breakdown": "兼職不計月休",
                "had_sick_prev": False,
                "ot_opening": 0.0,
                "ot_close_opening": 0.0,
                "ot_month_delta": 0.0,
                "ot_paid_out": 0.0,
                "ot_manual_offset": 0.0,
                "ot_manual_note": "",
                "ot_baseline_date": "",
                "ot_baseline_hours": None,
                "ot_baseline_note": "",
                "ot_unreviewed_count": 0,
                "ot_ledger_days": [],
                "ot_balance": 0.0,
                "ot_breakdown": "兼職不設補鐘",
            }
            continue

        pm = pay_meta.get(emp, {})
        scheme = pm.get("scheme") or ("rent" if emp.upper().startswith("ESL") else "mpf")
        stored_rest = pm.get("rest_days_month", 4.0 if scheme == "rent" else 6.0)
        joined = join_by_emp.get(emp)

        c_row = close_rows.get(emp, {})
        running_rest = float(c_row.get("opening_rest", 0.0))
        prev_had_sick = bool(c_row.get("had_sick", 0))

        # Check whether this employee has a locked OT baseline strictly before week_start
        bl = ot_baselines.get(emp)
        use_baseline = bool(bl and bl.get("as_of_date") and bl["as_of_date"] < week_start_iso)
        baseline_date = bl["as_of_date"] if use_baseline else ""
        baseline_note = bl.get("note", "") if use_baseline else ""
        raw_close_ot = float(c_row.get("opening_ot_hours", 0.0))
        ot_opening = float(bl["balance_hours"]) if use_baseline else raw_close_ot
        history_start_after = (
            f"{close_ym[0]:04d}-{close_ym[1]:02d}-{calendar.monthrange(close_ym[0], close_ym[1])[1]:02d}"
            if close_ym else f"{primary_ym[0]:04d}-{primary_ym[1]:02d}-00"
        )
        ot_start_after = baseline_date if use_baseline else history_start_after
        ledger_start_after = min(ot_start_after, history_start_after)

        last_opening = running_rest
        last_entitlement = 0.0
        last_statutory = 0
        last_in_probation = False
        last_taken = 0
        last_sick_flag = prev_had_sick
        ot_paid_total = 0.0

        # 1. Roll rest days across months (unchanged exact GrainHR formula) + collect paid-out OT
        bl_ym = (int(baseline_date[:4]), int(baseline_date[5:7])) if use_baseline else None
        for ym in months_to_roll:
            y, m = ym
            m_info = parse_month(f"{y:04d}-{m:02d}")
            m_start = date(y, m, 1)
            m_end = date(y, m, calendar.monthrange(y, m)[1])
            ent = rest_days_given("bg", scheme, stored_rest, m_info)
            if joined is not None and m_start <= joined <= m_end:
                emp_days = (m_end - joined).days + 1
                ent = min(ent, float(math.floor(emp_days / 5)))
            if scheme != "rent" and prev_had_sick:
                ent = max(0.0, ent - 1.0)
            full_stat = holiday_count(m_info, "bg")
            stat = statutory_holidays_for(m_info, "bg", joined)
            in_probation = joined is not None and stat < full_stat

            m_shifts = shifts_by_emp_ym.get((emp, y, m), [])
            taken_rest = 0
            had_sick_this_month = False
            for s in m_shifts:
                txt = str(s.get("shift_text") or "").strip()
                if not txt:
                    continue
                if is_leave_text(txt):
                    if "休假" in txt:
                        taken_rest += 1
                    if "病假" in txt:
                        had_sick_this_month = True
            if bl_ym is None or ym >= bl_ym:
                ot_paid_total += paid_ot_by_ym.get(ym, {}).get(emp, 0.0)

            last_opening = running_rest
            last_entitlement = ent
            last_statutory = stat
            last_in_probation = in_probation
            last_taken = taken_rest
            last_sick_flag = prev_had_sick
            running_rest = unused_rest(running_rest, ent, stat, taken_rest)
            prev_had_sick = had_sick_this_month

        # 2. Build day-by-day DAKA-verified OT ledger from `ledger_start_after` through `week_end`
        #    (includes pre-baseline days as read-only audit history so users can always see how
        #    every staff member's +/- balance accumulated, while only counting post-baseline days!)
        ot_delta_total = 0.0
        unreviewed_count = 0
        ledger_days = []

        # Union of dates present in historical shifts, current week shifts, overrides, or DAKA punches
        cand_dates = set()
        for (e_k, iso) in hist_by_emp_iso:
            if e_k == emp and ledger_start_after < iso <= cutoff_iso:
                cand_dates.add(iso)
        for (e_k, iso) in wk_db_shifts:
            if e_k == emp and ledger_start_after < iso <= week_end_iso:
                cand_dates.add(iso)
        for (e_k, iso) in day_overrides:
            if e_k == emp and ledger_start_after < iso <= week_end_iso:
                cand_dates.add(iso)
        if daka_index:
            zh_k = chinese(person.get("name_zh") or "")
            for iso in (daka_index.get("by_zh") or {}).get(zh_k, {}):
                if ledger_start_after < iso <= week_end_iso:
                    cand_dates.add(iso)

        loaded_daka_months = (daka_index or {}).get("loaded_months") or set()
        for iso in sorted(cand_dates):
            in_week = iso >= week_start_iso
            pre_bl = bool(use_baseline and iso <= baseline_date)
            s_row = wk_db_shifts.get((emp, iso)) if in_week else hist_by_emp_iso.get((emp, iso))
            st_txt = str((s_row or {}).get("shift_text") or "").strip()
            sc_txt = str((s_row or {}).get("shop_code") or person.get("home_shop") or "").strip()
            se_txt = str((s_row or {}).get("split_end") or "").strip()
            sp_txt = str((s_row or {}).get("split_shop") or "").strip()
            roster_disp = f"{st_txt} -> {sp_txt} {se_txt}".strip() if (sp_txt and se_txt) else st_txt
            roster_dl = (
                0.0 if (not st_txt or is_leave_text(st_txt))
                else shift_ot_delta(st_txt, shop_code=sc_txt, split_end=se_txt, rules_by_shop=rules_by_shop)
            )
            punch_rec = _daka_punch_for_person(daka_index, person, iso, aliases)
            ov = day_overrides.get((emp, iso))

            try:
                day_ym = (int(iso[:4]), int(iso[5:7]))
            except ValueError:
                day_ym = primary_ym
            has_m_daka = day_ym in loaded_daka_months

            if ov is not None:
                din = str((punch_rec or {}).get("in") or "").strip()
                dout = str((punch_rec or {}).get("out") or "").strip()
                in_pl = str((punch_rec or {}).get("in_place") or (punch_rec or {}).get("place") or "").strip()
                out_pl = str((punch_rec or {}).get("out_place") or "").strip()
                entry = {
                    "date": iso,
                    "in_current_week": in_week,
                    "pre_baseline": pre_bl,
                    "shop_code": sc_txt,
                    "roster_text": roster_disp,
                    "daka_text": f"{din}-{dout}" if (din or dout) else "",
                    "daka_places": f"{in_pl} -> {out_pl}" if (in_pl and out_pl and in_pl != out_pl) else (in_pl or out_pl),
                    "roster_delta": roster_dl,
                    "daka_delta": float(ov["delta_hours"]),
                    "effective_delta": float(ov["delta_hours"]),
                    "status": "confirmed",
                    "needs_review": False,
                    "flag_reason": ov.get("reason") or f"已確認（{ov.get('source_choice') or 'manual'}）",
                }
            elif iso < today_iso:
                ev = _evaluate_daka_day(s_row, punch_rec, rules_by_shop=rules_by_shop, has_month_daka=has_m_daka)
                entry = {
                    "date": iso,
                    "in_current_week": in_week,
                    "pre_baseline": pre_bl,
                    "shop_code": sc_txt,
                    "roster_text": roster_disp,
                    "daka_text": ev["daka_text"],
                    "daka_places": ev["daka_places"],
                    "roster_delta": ev["roster_delta"],
                    "daka_delta": ev["daka_delta"],
                    "effective_delta": ev["effective_delta"],
                    "status": ev["status"],
                    "needs_review": False if pre_bl else ev["needs_review"],
                    "flag_reason": ev["flag_reason"],
                }
            else:
                entry = {
                    "date": iso,
                    "in_current_week": in_week,
                    "pre_baseline": pre_bl,
                    "shop_code": sc_txt,
                    "roster_text": roster_disp,
                    "daka_text": "",
                    "daka_places": "",
                    "roster_delta": roster_dl,
                    "daka_delta": roster_dl,
                    "effective_delta": roster_dl,
                    "status": "leave" if (not st_txt or is_leave_text(st_txt)) else "scheduled",
                    "needs_review": False,
                    "flag_reason": "",
                }

            ledger_days.append(entry)
            if not pre_bl:
                if not in_week:
                    ot_delta_total += float(entry["effective_delta"] or 0.0)
                    if entry["needs_review"]:
                        unreviewed_count += 1
                elif entry["needs_review"]:
                    unreviewed_count += 1

        # If target week crosses into the next month (e.g. Dec 28 - Jan 3), also project next month's new pool
        next_pool = None
        if cross_month:
            ny, nm = end_ym
            nm_info = parse_month(f"{ny:04d}-{nm:02d}")
            n_ent = rest_days_given("bg", scheme, stored_rest, nm_info)
            if scheme != "rent" and prev_had_sick:
                n_ent = max(0.0, n_ent - 1.0)
            n_stat = statutory_holidays_for(nm_info, "bg", joined)
            next_pool = {
                "month": f"{ny:04d}-{nm:02d}",
                "entitlement": n_ent,
                "statutory": n_stat,
                "new_days_added": round(n_ent + n_stat, 1),
            }

        manual_offset = float((manual_ot.get(emp) or {}).get("offset_hours", 0.0))
        ot_balance = _round_quarter(ot_opening + ot_delta_total - ot_paid_total + manual_offset)
        ot_month_delta = _round_quarter(ot_delta_total)

        sick_txt = "（上月病假-1）" if (scheme != "rent" and last_sick_flag) else ""
        prob_txt = "（未滿3個月試用期）" if last_in_probation else ""
        rest_breakdown = (
            f"承上{last_opening:+g} + 月休{last_entitlement:g}{sick_txt} + 勞工假{last_statutory}{prob_txt} - 已放{last_taken} = 剩{running_rest:g}日"
        )
        open_lbl = f"基準({baseline_date[5:]})" if use_baseline else "承上"
        ot_parts = [f"{open_lbl}{ot_opening:+g}h", f"累計{ot_month_delta:+g}h"]
        if ot_paid_total:
            ot_parts.append(f"已出錢-{ot_paid_total:g}h")
        if manual_offset:
            ot_parts.append(f"手動{manual_offset:+g}h")
        ot_breakdown = " ".join(ot_parts) + f" = {ot_balance:+g}h"

        out[emp] = {
            "is_pt": False,
            "scheme": scheme,
            "close_month": close_label,
            "rest_opening": round(last_opening, 1),
            "rest_entitlement": round(last_entitlement, 1),
            "rest_statutory": int(last_statutory),
            "rest_taken_before_week": int(last_taken),
            "rest_remaining": round(running_rest, 1),
            "rest_next_month_pool": next_pool,
            "rest_breakdown": rest_breakdown,
            "had_sick_prev": bool(last_sick_flag),
            "ot_opening": _round_quarter(ot_opening),
            "ot_close_opening": _round_quarter(raw_close_ot),
            "ot_month_delta": ot_month_delta,
            "ot_paid_out": _round_quarter(ot_paid_total),
            "ot_manual_offset": _round_quarter(manual_offset),
            "ot_manual_note": str((manual_ot.get(emp) or {}).get("note", "")),
            "ot_baseline_date": baseline_date,
            "ot_baseline_hours": _round_quarter(ot_opening) if use_baseline else None,
            "ot_baseline_note": baseline_note,
            "ot_unreviewed_count": int(unreviewed_count),
            "ot_ledger_days": ledger_days,
            "ot_balance": ot_balance,
            "ot_breakdown": ot_breakdown,
        }

    return out


compute_ot_ledger = compute_retail_balances


def _is_senior_baker_position(pos_text):
    """Parse seniority tier from staff position text (purely generic keywords, zero hardcoded names)."""
    low = str(pos_text or "").strip().lower()
    if not low:
        return False
    if any(tok in low for tok in ("jr.", "jr ", "junior", "初級", "helper", "助理", "學徒", "trainee")):
        return False
    return any(tok in low for tok in ("師傅", "senior", "skilled", "中級", "資深", "主管", "head", "lead", "master", "chef"))


def _starts_early_0600(shift_text):
    """True if shift starts at or before 06:15 (e.g. 05:30-15:00, 06:00-15:30)."""
    norm = normalize_shift_text(shift_text)
    m = re.match(r"^(\d{2}):(\d{2})-", norm)
    if not m:
        return False
    return (int(m.group(1)) * 60 + int(m.group(2))) <= (6 * 60 + 15)


compute_pool_balances = compute_retail_balances


def build_staff_profiles(people, week_dates, *, pool="retail", staff_df=None, rules_by_shop=None, historical_shifts=None):
    """Build rich per-staff profiles for the AI scheduler & hard-rule validator."""
    week_start = week_dates[0]
    prev_day = week_start - timedelta(days=1)
    if rules_by_shop is None:
        rules_by_shop = load_shop_rules(pool)
    if historical_shifts is None:
        historical_shifts = load_historical_shifts(people, pool=pool, up_to_date=prev_day)

    balances = compute_retail_balances(
        people,
        week_dates,
        pool=pool,
        staff_df=staff_df,
        historical_shifts=historical_shifts,
        rules_by_shop=rules_by_shop,
    )

    if staff_df is None:
        staff_df = load_staff()
    staff_join_by_emp = {}
    staff_pos_by_emp = {}
    staff_contract_end_by_emp = {}
    if staff_df is not None and not getattr(staff_df, "empty", True):
        for _, rec in staff_df.iterrows():
            eno = _text(rec.get("employee_no"))
            if not eno:
                continue
            jd = _as_date(rec.get("join_date"))
            if jd is not None:
                staff_join_by_emp[eno] = jd
            pos = _text(rec.get("position"))
            if pos:
                staff_pos_by_emp[eno] = pos
            ce = _as_date(rec.get("contract_end"))
            if ce is not None:
                staff_contract_end_by_emp[eno] = ce

    by_emp = defaultdict(dict)
    for (emp, iso), row in historical_shifts.items():
        if iso <= prev_day.isoformat():
            by_emp[emp][iso] = row

    prev_week_isos = [(week_start - timedelta(days=7 - i)).isoformat() for i in range(7)]
    recent_cutoff = (week_start - timedelta(days=62)).isoformat()
    recent_21d_cutoff = (week_start - timedelta(days=21)).isoformat()
    pattern_cutoff = (week_start - timedelta(days=92)).isoformat()
    travel_cutoff = recent_cutoff
    travel_overrides = roster_travel_config()
    profiles = []

    for person in people:
        emp = person["employee_no"]
        emp_hist = by_emp.get(emp, {})

        # 1. Cross-shop history (recent ~2 months, e.g. Dec/Nov), actual cross-shop full/split timings (~3 months),
        #    recent activity (~2 months & 21d), early-06:00 capability, stable rest weekdays, PT habits
        travel_shop_counts = Counter()
        full_shifts_by_shop = defaultdict(Counter)
        split_patterns_by_shop = defaultdict(Counter)
        hist_pol_counts = Counter()
        recent_work_days = 0
        recent_21d_work_days = 0
        early_0600_count = 0
        rest_wd = Counter()
        pt_wd = Counter()
        pt_shifts = Counter()
        pt_weeks_seen = set()

        for iso, row in emp_hist.items():
            try:
                d = date.fromisoformat(iso)
            except ValueError:
                continue
            txt = str(row.get("shift_text") or "").strip()
            if not txt:
                continue
            is_recent = iso >= recent_cutoff
            is_travel_window = iso >= travel_cutoff
            is_pattern_window = iso >= pattern_cutoff
            if is_leave_text(txt):
                if "休假" in txt:
                    rest_wd[d.weekday()] += 1
            else:
                sc = str(row.get("shop_code") or "").strip()
                sp = str(row.get("split_shop") or "").strip()
                se = str(row.get("split_end") or "").strip()
                h_pol = shift_polarity(txt, se)
                if h_pol in {"AM", "PM", "LONG"}:
                    hist_pol_counts[h_pol] += 1
                if is_travel_window:
                    if sc:
                        travel_shop_counts[sc] += 1
                    if sp:
                        travel_shop_counts[sp] += 1
                if is_pattern_window:
                    if sp and se and sc and sp != sc:
                        m_leg = re.match(r"(\d{2}:\d{2})-(\d{2}:\d{2})", normalize_shift_text(txt))
                        m_se = re.match(r"(\d{2}):(\d{2})", se)
                        if m_leg and m_se:
                            eh1, em1 = (int(x) for x in m_leg.group(2).split(":"))
                            eh2, em2 = int(m_se.group(1)), int(m_se.group(2))
                            second_leg_mins = (eh2 * 60 + em2) - (eh1 * 60 + em1)
                            if second_leg_mins < 0:
                                second_leg_mins += 24 * 60
                            # Only treat as a true mid-shift split if second leg >= 1.5h (filters merge artifacts)
                            if second_leg_mins >= 90:
                                split_patterns_by_shop[sp][(sc, normalize_shift_text(txt), se)] += 1
                    elif sc:
                        full_shifts_by_shop[sc][txt] += 1
                if is_pattern_window and _starts_early_0600(txt):
                    early_0600_count += 1
                if iso >= recent_21d_cutoff:
                    recent_21d_work_days += 1
                if is_recent:
                    recent_work_days += 1
                    if person.get("is_pt"):
                        pt_wd[d.weekday()] += 1
                        pt_shifts[txt] += 1
                        pt_weeks_seen.add(d.isocalendar()[:2])

        home = person.get("home_shop") or ""
        if emp in travel_overrides:
            cross_shops = [s for s in travel_overrides[emp] if s != home]
        else:
            # Require >= 3 shifts at another shop over the past ~2 months for regulars (filters out 1-weekend one-offs)
            min_travel = 3 if recent_work_days >= 15 else (2 if recent_work_days >= 8 else 1)
            cross_shops = [s for s, cnt in travel_shop_counts.most_common(5) if s != home and cnt >= min_travel]

        cross_shop_patterns = {}
        for target_sc in cross_shops:
            f_cnts = full_shifts_by_shop.get(target_sc) or Counter()
            s_cnts = split_patterns_by_shop.get(target_sc) or Counter()
            allowed_pols = set()
            regular_full_cnt = 0
            short_full_cnt = 0
            for sh_txt, cnt in f_cnts.items():
                spol = shift_polarity(sh_txt, "")
                if spol in {"AM", "PM", "LONG"}:
                    allowed_pols.add(spol)
                if shift_hours(sh_txt) > 7.0:
                    regular_full_cnt += int(cnt)
                else:
                    short_full_cnt += int(cnt)
            for (_src_sc, first_leg, s_end), _c in s_cnts.items():
                parts_leg = normalize_shift_text(first_leg).split("-")
                arr_start = parts_leg[1] if len(parts_leg) > 1 else ""
                arr_pol = shift_polarity(f"{arr_start}-{s_end}", "") if (arr_start and s_end) else "PM"
                if arr_pol in {"AM", "PM", "LONG"}:
                    allowed_pols.add(arr_pol)
            split_total = int(sum(s_cnts.values()))
            partial_total = split_total + short_full_cnt
            cross_shop_patterns[target_sc] = {
                "recent_count": int(travel_shop_counts.get(target_sc, 0)),
                "full_count": int(sum(f_cnts.values())),
                "split_count": split_total,
                "allowed_polarities": sorted(allowed_pols),
                "prefer_partial": bool(partial_total > 0 and partial_total >= regular_full_cnt),
                "typical_full_shifts": [sh for sh, _ in f_cnts.most_common(3)],
                "typical_splits": [
                    {"from_shop": src_sc, "first_leg": first_leg, "split_end": s_end, "count": int(c)}
                    for (src_sc, first_leg, s_end), c in s_cnts.most_common(4)
                ],
            }
        stable_rest = [_WEEKDAY_EN[wd] for wd, _ in rest_wd.most_common(2)]
        pt_weekdays = [_WEEKDAY_EN[wd] for wd, _ in pt_wd.most_common(5)]
        pt_top_shifts = [s for s, _ in pt_shifts.most_common(3)]
        pt_avg_days = round(sum(pt_wd.values()) / max(1, len(pt_weeks_seen)), 1) if person.get("is_pt") and pt_weeks_seen else 0.0

        # 2. Last week's dominant AM / PM polarity AND off-day fairness stats (double rest / annual leave last week)
        prev_pols = Counter()
        prev_off_indices = []
        prev_al_days = 0
        for w_idx, iso in enumerate(prev_week_isos):
            row = emp_hist.get(iso)
            if not row:
                continue
            r_txt = str(row.get("shift_text") or "").strip()
            if is_leave_text(r_txt):
                prev_off_indices.append(w_idx)
                if "年假" in r_txt or ("休假" not in r_txt and "病假" not in r_txt):
                    prev_al_days += 1
                continue
            pol = shift_polarity(r_txt, row.get("split_end") or "")
            if pol in {"AM", "PM"}:
                prev_pols[pol] += 1
        prev_week_off_days = len(prev_off_indices)
        prev_week_consec_off = any(b - a == 1 for a, b in zip(prev_off_indices, prev_off_indices[1:]))
        prev_week_had_double_or_al = bool(prev_week_consec_off or prev_al_days >= 1 or prev_week_off_days >= 3)
        # Fairness tier (lower = higher priority for extra/double rest this week):
        # 0 = <=1 off day last week & no annual leave (highest priority!)
        # 1 = 2 non-consecutive rest days last week (no AL, no consecutive double)
        # 2 = had consecutive double rest, annual leave, or >=3 off days last week (yield extra rest to teammates first!)
        if prev_week_had_double_or_al:
            prev_week_fairness_tier = 2
        elif prev_week_off_days >= 2:
            prev_week_fairness_tier = 1
        else:
            prev_week_fairness_tier = 0
        if not prev_pols:
            last_week_polarity = ""
        elif prev_pols["AM"] > prev_pols["PM"]:
            last_week_polarity = "AM"
        elif prev_pols["PM"] > prev_pols["AM"]:
            last_week_polarity = "PM"
        else:
            last_week_polarity = "MIXED"

        # 3. Streak ending on the Sunday immediately before week_start (for Sun->Mon continuity & max streak)
        streak_days = 0
        last_polarity = ""
        last_work_date = ""
        cursor = prev_day
        for _ in range(12):
            row = emp_hist.get(cursor.isoformat())
            if not row or not str(row.get("shift_text") or "").strip() or is_leave_text(row.get("shift_text")):
                break
            streak_days += 1
            if not last_work_date:
                last_work_date = cursor.isoformat()
            pol = shift_polarity(row.get("shift_text") or "", row.get("split_end") or "")
            if not last_polarity and pol in {"AM", "PM"}:
                last_polarity = pol
            cursor -= timedelta(days=1)

        bal = balances.get(emp, {})
        join_dt = staff_join_by_emp.get(emp)
        pos_txt = staff_pos_by_emp.get(emp, "")
        contract_end_dt = staff_contract_end_by_emp.get(emp)
        is_senior_baker = _is_senior_baker_position(pos_txt)
        inactive_reason = ""
        if contract_end_dt is not None and contract_end_dt < week_start:
            inactive_reason = f"約滿待續（合約至 {contract_end_dt.isoformat()}）"
        elif (
            not person.get("is_pt")
            and emp_hist
            and recent_21d_work_days == 0
            and (join_dt is None or (week_start - join_dt).days >= 21)
        ):
            inactive_reason = "長假／近期未排班"
        is_recent_newcomer = bool(join_dt is not None and (week_start - join_dt).days < 30)
        am_days = int(hist_pol_counts.get("AM", 0)) + int(hist_pol_counts.get("LONG", 0))
        pm_days = int(hist_pol_counts.get("PM", 0)) + int(hist_pol_counts.get("LONG", 0))
        if is_recent_newcomer:
            if am_days == 0 and pm_days > 0:
                trained_polarities = ["PM"]
            elif pm_days == 0 and am_days > 0:
                trained_polarities = ["AM"]
            elif am_days == 0 and pm_days == 0:
                # Brand-new retail joiners default to night shift (paired with a closer), never solo morning opening
                trained_polarities = ["PM"]
            else:
                trained_polarities = ["AM", "PM"]
        else:
            trained_polarities = ["AM", "PM"]
        tr_shop = str(person.get("transfer_shop") or "").strip()
        tr_date = str(person.get("transfer_date") or "").strip()[:10]
        if tr_shop and tr_shop != home:
            if tr_shop not in cross_shops:
                cross_shops = [tr_shop, *cross_shops]
            pat_tr = dict(cross_shop_patterns.get(tr_shop) or {})
            pat_tr["allowed_polarities"] = ["AM", "PM"]
            pat_tr["prefer_partial"] = False
            cross_shop_patterns[tr_shop] = pat_tr

        profiles.append(
            {
                "employee_no": emp,
                "display_name": person["display_name"],
                "roster_name": person["roster_name"],
                "is_pt": bool(person.get("is_pt")),
                "join_date": join_dt.isoformat() if join_dt else "",
                "position": pos_txt,
                "is_senior_baker": is_senior_baker,
                "early_0600_capable": bool(early_0600_count >= 2),
                "contract_end": contract_end_dt.isoformat() if contract_end_dt else "",
                "recent_21d_work_days": recent_21d_work_days,
                "inactive_reason": inactive_reason,
                "is_recent_newcomer": is_recent_newcomer,
                "trained_polarities": trained_polarities,
                "leave_date": str(person.get("leave_date") or "").strip(),
                "home_shop": home,
                "transfer_shop": tr_shop,
                "transfer_date": tr_date,
                "cross_shop_history": cross_shops,
                "cross_shop_patterns": cross_shop_patterns,
                "recent_work_days": recent_work_days,
                "stable_rest_weekdays": stable_rest,
                "pt_typical_weekdays": pt_weekdays,
                "pt_typical_shifts": pt_top_shifts,
                "pt_avg_days_per_week": pt_avg_days,
                "last_week_polarity": last_week_polarity,
                "prev_week_off_days": prev_week_off_days,
                "prev_week_annual_leave_days": prev_al_days,
                "prev_week_had_double_or_al": prev_week_had_double_or_al,
                "prev_week_fairness_tier": prev_week_fairness_tier,
                "prev_streak_end": {
                    "last_work_date": last_work_date,
                    "last_polarity": last_polarity,
                    "consecutive_days": streak_days,
                },
                "balance": bal,
            }
        )

    return profiles


def week_holiday_context(week_dates, *, historical_shifts=None, pool="retail"):
    """Tag each date in `week_dates` with HK holiday status and any historical holiday benchmarks."""
    days = []
    holiday_mmdd = set()

    for d in week_dates:
        y = d.year
        is_stat = d in STATUTORY.get(y, ())
        is_gen = d in GENERAL.get(y, ())
        eve_name = _HOLIDAY_NAMES.get((d.month, d.day), "")
        is_eve = (d.month, d.day) in {(12, 24), (12, 31)}
        if is_stat:
            kind = "PH"
            label = f"勞工假({eve_name})" if eve_name else "勞工假"
            holiday_mmdd.add((d.month, d.day))
        elif is_gen:
            kind = "PH"
            label = f"公眾假({eve_name})" if eve_name else "公眾假"
            holiday_mmdd.add((d.month, d.day))
        elif d.weekday() == 5:
            kind = "Sat"
            label = f"週六({eve_name})" if eve_name else "週六"
        elif d.weekday() == 6:
            kind = "Sun"
            label = f"週日({eve_name})" if eve_name else "週日"
        else:
            kind = "Weekday"
            label = f"週{_WEEKDAY_ZH[d.weekday()]}({eve_name})" if is_eve else f"週{_WEEKDAY_ZH[d.weekday()]}"
        if is_eve:
            holiday_mmdd.add((d.month, d.day))
        days.append(
            {
                "date": d.isoformat(),
                "weekday": _WEEKDAY_EN[d.weekday()],
                "weekday_zh": _WEEKDAY_ZH[d.weekday()],
                "day_type": kind,
                "label": label,
                "is_statutory": is_stat,
                "is_general_holiday": is_gen,
            }
        )

    # Mine historical same-date holiday staffing snapshots if any PH / eve occurs in target week
    benchmarks = {}
    if holiday_mmdd and historical_shifts:
        shop_codes = {c for c, _ in pool_shops(pool)}
        by_hist_date = defaultdict(lambda: defaultdict(list))
        target_isos = {d.isoformat() for d in week_dates}
        for (_emp, iso), row in historical_shifts.items():
            if iso in target_isos:
                continue
            try:
                hd = date.fromisoformat(iso)
            except ValueError:
                continue
            if (hd.month, hd.day) not in holiday_mmdd:
                continue
            txt = str(row.get("shift_text") or "").strip()
            sc = str(row.get("shop_code") or "").strip()
            if not txt or is_leave_text(txt) or (shop_codes and sc not in shop_codes):
                continue
            by_hist_date[iso][sc].append(txt)

        for iso in sorted(by_hist_date.keys(), reverse=True)[:6]:
            benchmarks[iso] = {
                sc: {"headcount": len(shs), "shifts": sorted(shs)}
                for sc, shs in sorted(by_hist_date[iso].items())
            }

    return {"days": days, "historical_holiday_benchmarks": benchmarks}
