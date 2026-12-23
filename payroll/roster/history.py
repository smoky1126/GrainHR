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
from pathlib import Path
import re

from openpyxl import load_workbook
import pandas as pd

from payroll.core.config import SKIPROWS, home as payroll_home, parse_month
from payroll.core.holidays import GENERAL, STATUTORY, holiday_count, statutory_holidays_for
from payroll.core.money import rest_days_given, unused_rest
from payroll.core.settings import name_aliases, roster_travel_config
from payroll.roster.io import _match_person, parse_shift_cell
from payroll.roster.store import (
    is_leave_text,
    load_ot_adjustments,
    load_shifts,
    load_shop_rules,
    normalize_shift_text,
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


def _parse_daily_facts_xlsx(path, pool="retail"):
    """Read raw shift rows from one months/YYYY_MM/_system/daily_facts.xlsx."""
    stamp = ("daily_facts", str(pool or ""), *_file_stamp(path))
    cached = _XLSX_CACHE.get(stamp)
    if cached is not None:
        return cached

    rows_out = []
    try:
        df = pd.read_excel(path, engine="openpyxl")
    except Exception:
        _XLSX_CACHE[stamp] = rows_out
        return rows_out

    if not {"date", "name", "shop", "roster"} <= set(df.columns):
        _XLSX_CACHE[stamp] = rows_out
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

    _XLSX_CACHE[stamp] = rows_out
    return rows_out


def load_historical_shifts(people, *, pool="retail", up_to_date=None):
    """Load merged historical shifts keyed by (employee_no, iso_date).

    Priority: roster.db > months/YYYY_MM/_system/daily_facts.xlsx > roster_history/ & roster_inbox/.
    Only active staff in `people` are mapped.
    """
    base = payroll_home()
    aliases = name_aliases()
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

    # 1. Lowest priority: optional data/roster_history/<shop>/*.xlsx (2025 & 2026 exports)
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
                for raw_name, iso, scode, stxt, ssplit, send in _parse_roster_xlsx(xlsx, shop_code, pool=pool):
                    if cutoff and iso > cutoff:
                        continue
                    emp = _resolve_emp(raw_name)
                    if not emp:
                        continue
                    _store_same_source(emp, iso, scode, stxt, ssplit, send, "roster_history")

    # 2. Medium priority: months/YYYY_MM/_system/daily_facts.xlsx
    months_dir = base / "months"
    if months_dir.is_dir():
        for mdir in sorted(months_dir.iterdir()):
            facts = mdir / "_system" / "daily_facts.xlsx"
            if not facts.is_file():
                continue
            for raw_name, iso, scode, stxt, ssplit, send in _parse_daily_facts_xlsx(facts, pool=pool):
                if cutoff and iso > cutoff:
                    continue
                emp = _resolve_emp(raw_name)
                if not emp:
                    continue
                _store_same_source(emp, iso, scode, stxt, ssplit, send, "daily_facts")

    # 3. Highest priority: local SQLite roster.db
    db_end = cutoff or "2099-12-31"
    for row in load_shifts("2020-01-01", db_end, pool=pool):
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
    path = payroll_home() / "months" / f"{int(year):04d}_{int(month):02d}" / "_system" / "adjustments.xlsx"
    if not path.is_file():
        return {}
    try:
        df = pd.read_excel(path, engine="openpyxl")
    except Exception:
        return {}
    out = {}
    if "employee_no" not in df.columns:
        return out
    for _, row in df.iterrows():
        emp = _text(row.get("employee_no"))
        if not emp:
            continue
        choice = _text(row.get("ot_choice")).lower()
        paid_h = _safe_float(row.get("ot_hours_paid"), 0.0)
        if choice == "pay" and paid_h > 0:
            out[emp] = out.get(emp, 0.0) + paid_h
    return out


def compute_retail_balances(people, week_dates, *, pool="retail", staff_df=None, historical_shifts=None, rules_by_shop=None):
    """Compute exact GrainHR rest-day remaining & live rolling OT bank for each active retail staff.

    Follows GrainHR's exact payroll formulas (`payroll/core/money.py` + `payroll/pay/pricing.py`):
    - Rest days: opening_rest (from latest YYYY_MM_close.xlsx) + entitlement (6 local / 4 mainland,
      -1 if local & had_sick last month, new-joiner floor(days/5) cap) + holiday_count(info, 'bg')
      - rest days taken so far before week_start.
    - Cross-month weeks (e.g. Dec 28 - Jan 3) compute BOTH the ending month's remaining rest days
      and the new month's projected rest pool (including its statutory PH).
    - OT bank: opening_ot_hours (from latest YYYY_MM_close.xlsx) + sum of shift_ot_delta() across
      worked FT shifts from close_month+1 through (week_start - 1 day) - paid-out OT + manual offset.
    """
    if not week_dates:
        return {}
    week_start = week_dates[0]
    week_end = week_dates[-1]
    primary_ym = (week_start.year, week_start.month)
    end_ym = (week_end.year, week_end.month)
    cross_month = primary_ym != end_ym

    if staff_df is None:
        try:
            staff_df = load_staff()
        except SystemExit:
            staff_df = pd.DataFrame()
    staff_by_emp = {}
    if not staff_df.empty and "employee_no" in staff_df.columns:
        for _, r in staff_df.iterrows():
            emp = _text(r.get("employee_no"))
            if emp:
                staff_by_emp[emp] = r

    # Load pay_table.xlsx (bg book covers retail FT)
    pay_meta = {}
    pt_path = pay_table_path("bg")
    if pt_path.is_file():
        try:
            pt_df = pd.read_excel(pt_path, engine="openpyxl")
            for _, r in pt_df.iterrows():
                emp = _text(r.get("employee_no"))
                if emp:
                    pay_meta[emp] = {
                        "scheme": _text(r.get("scheme")),
                        "rest_days_month": _safe_float(r.get("rest_days_month"), 6.0),
                    }
        except Exception:
            pass

    close_ym, close_path = _latest_close_file("bg", primary_ym)
    close_rows = {}
    if close_path and close_path.is_file():
        try:
            cdf = pd.read_excel(close_path, engine="openpyxl")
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

    if rules_by_shop is None:
        rules_by_shop = load_shop_rules(pool)
    if historical_shifts is None:
        historical_shifts = load_historical_shifts(people, pool=pool, up_to_date=week_start - timedelta(days=1))

    manual_ot = load_ot_adjustments()

    # Index historical shifts strictly before week_start by (emp, year, month)
    shifts_by_emp_ym = defaultdict(list)
    cutoff_iso = (week_start - timedelta(days=1)).isoformat()
    for (emp, iso), row in historical_shifts.items():
        if iso > cutoff_iso:
            continue
        try:
            y = int(iso[:4])
            m = int(iso[5:7])
        except ValueError:
            continue
        shifts_by_emp_ym[(emp, y, m)].append(row)

    # Months to roll forward from close_ym+1 through primary_ym
    roll_start = _next_ym(*close_ym) if close_ym else primary_ym
    months_to_roll = list(_iter_months(roll_start, primary_ym))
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
                "ot_month_delta": 0.0,
                "ot_paid_out": 0.0,
                "ot_manual_offset": 0.0,
                "ot_balance": 0.0,
                "ot_breakdown": "兼職不設補鐘",
            }
            continue

        rec = staff_by_emp.get(emp)
        pm = pay_meta.get(emp, {})
        scheme = pm.get("scheme") or ("rent" if emp.upper().startswith("ESL") else "mpf")
        stored_rest = pm.get("rest_days_month", 4.0 if scheme == "rent" else 6.0)
        joined = _as_date(rec.get("join_date")) if rec is not None else None

        c_row = close_rows.get(emp, {})
        running_rest = float(c_row.get("opening_rest", 0.0))
        prev_had_sick = bool(c_row.get("had_sick", 0))
        ot_opening = float(c_row.get("opening_ot_hours", 0.0))

        last_opening = running_rest
        last_entitlement = 0.0
        last_statutory = 0
        last_in_probation = False
        last_taken = 0
        last_sick_flag = prev_had_sick
        ot_delta_total = 0.0
        ot_paid_total = 0.0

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
                else:
                    ot_delta_total += shift_ot_delta(
                        txt,
                        shop_code=s.get("shop_code") or "",
                        split_end=s.get("split_end") or "",
                        rules_by_shop=rules_by_shop,
                    )
            ot_paid_total += paid_ot_by_ym.get(ym, {}).get(emp, 0.0)

            last_opening = running_rest
            last_entitlement = ent
            last_statutory = stat
            last_in_probation = in_probation
            last_taken = taken_rest
            last_sick_flag = prev_had_sick
            running_rest = unused_rest(running_rest, ent, stat, taken_rest)
            prev_had_sick = had_sick_this_month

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
        ot_parts = [f"承上{ot_opening:+g}h", f"本月累計{ot_month_delta:+g}h"]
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
            "ot_month_delta": ot_month_delta,
            "ot_paid_out": _round_quarter(ot_paid_total),
            "ot_manual_offset": _round_quarter(manual_offset),
            "ot_manual_note": str((manual_ot.get(emp) or {}).get("note", "")),
            "ot_balance": ot_balance,
            "ot_breakdown": ot_breakdown,
        }

    return out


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
