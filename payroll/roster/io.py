"""Bridge between GrainHR Roster Scheduler (roster.db), Google Sheets roster_inbox, and payroll Excel format.

Exported shop workbooks match the exact weekly-block layout expected by
payroll/attendance/attendance.py (datapro) and payroll/attendance/days.py.
"""

import calendar
from collections import Counter
from datetime import date, datetime, timedelta
from io import BytesIO
from pathlib import Path
import os
import re
import tempfile
import time

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
import pandas as pd

from payroll.attendance.rosters import locate_roster, roster_copy_dirs
from payroll.core.config import home as payroll_home
from payroll.core.config import roster_sources
from payroll.core.holidays import holiday_days
from payroll.core.names import _office_names, chinese, match_roster_name
from payroll.core.settings import code_for_shop, frozen_status, locations, name_aliases, roster_transfers_config, shop_label
from payroll.roster.store import (
    bulk_upsert_shifts,
    effective_shift_hours,
    is_leave_text,
    load_month_shifts,
    load_office_schedule_config,
    load_shifts,
    load_staff_default_shifts,
    month_weeks,
    normalize_shift_text,
    parse_shift_legs,
    pool_for_shop,
    pool_for_staff,
    shift_hours,
    shift_ot_delta,
)
from payroll.staff.directory import staff_group
from payroll.staff.staff import _as_date, _text, load_staff

_SHIFT_RE = re.compile(r"(\d{1,2}:\d{2}\s*-\s*\d{1,2}:\d{2})")
_SPLIT_RE = re.compile(
    r"(\d{1,2}:\d{2}\s*-\s*\d{1,2}:\d{2})\s*/\s*([A-Za-z0-9_]+)\s*-?\s*(\d{1,2}:\d{2})?",
    re.I,
)
_WEEKDAYS_EN = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_WEEKDAYS_ZH = ("一", "二", "三", "四", "五", "六", "日")


def short_shop_token(shop_code):
    """Short cross-shop token (e.g. JD_Retail -> JD, TW_Bread -> TW, 3F_Bread -> SPK)."""
    code = str(shop_code or "").strip()
    if not code:
        return ""
    mapped = code_for_shop(code)
    if mapped:
        return mapped
    return code.split("_")[0]


def resolve_shop_from_token(token, pool):
    """Resolve a short shop token like 'TW', 'WC', 'JD', 'TKS', 'HKU' back to a shop_code in the same pool."""
    want = str(token or "").strip().upper()
    if not want:
        return ""
    for _label, code in locations():
        if not code or pool_for_shop(code) != pool:
            continue
        if code.upper() == want or short_shop_token(code).upper() == want or code.split("_")[0].upper() == want:
            return code
    return ""


def infer_home_shop(department, group_key, position="", employee_no=""):
    """Best-effort default home shop_code for a staff member from department, group & employee_no."""
    from payroll.core.settings import match_tokens

    dept = _text(department)
    pool = pool_for_staff(dept, group_key, position=position, employee_no=employee_no)
    pool_locs = [(lbl, code) for lbl, code in locations() if code and pool_for_shop(code) == pool]
    if not pool_locs:
        return "11F" if pool == "office" else ""
    if pool == "office":
        return pool_locs[0][1]

    up = dept.upper()
    # 1. Second-company / Pastry production match (e.g. second-company PT / FT -> pastry workshop)
    is_second = (
        str(group_key or "") in {"md_ft", "md_pt", "md_esl"}
        or "PASTRY" in up
        or any(tok and tok.upper() in up for tok in match_tokens())
    )
    if pool == "production" and is_second:
        for lbl, code in pool_locs:
            combined = f"{lbl} {code}".upper()
            if "PASTRY" in combined or any(tok and tok.upper() in combined for tok in match_tokens()):
                return code

    # 2. Direct shop code / prefix match (JD, WC, TW, TKS, HKU, etc.)
    if up:
        for _lbl, code in pool_locs:
            prefix = code.split("_")[0].upper()
            tok = short_shop_token(code).upper()
            if prefix in up or (tok and tok in up):
                return code

    # 3. Central production (SPK / 3F / K1)
    if pool == "production" and ("SPK" in up or "3F" in up or str(employee_no or "").upper().startswith("SPKPT")):
        for _lbl, code in pool_locs:
            c_up = code.upper()
            if ("3F" in c_up or "K1" in c_up) and "PASTRY" not in c_up:
                return code

    return pool_locs[0][1]


_HISTORY_CACHE = {}
_ACTIVE_ROSTER_CACHE = {}
_DRIVE_STAT_TTL_S = 600.0


def _read_excel_fast(path):
    try:
        return pd.read_excel(path, engine="calamine")
    except Exception:
        return pd.read_excel(path, engine="openpyxl")


def _ingest_facts_frame(year, month):
    """Read `daily_facts` directly from local SQLite `ingest.db` (~4ms) when available."""
    try:
        from payroll.ingest import store as ingest_store
        rev = ingest_store.revision()
        df = ingest_store.cached_frame("facts", f"{int(year):04d}-{int(month):02d}")
        if df is not None and len(df):
            return rev, df
    except Exception:
        pass
    return None, None


def _is_temp_path(path):
    """True for local unit-test temp directories where Drive-stat throttling must stay off."""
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


def _recent_months(year, month, count=3):
    """Return [(year, month), ...] going backwards from (year, month), most recent first."""
    out = []
    y, m = int(year), int(month)
    for _ in range(max(1, int(count))):
        out.append((y, m))
        m -= 1
        if m == 0:
            m = 12
            y -= 1
    return out


def _facts_shop_counts(year, month, lookback=3):
    """Weighted {raw_roster_name: Counter({shop_code: weighted_days})} from recent daily_facts.xlsx.

    Weights recent months higher (e.g. current=3, -1=2, -2=1) so recent shop moves win.
    """
    base = payroll_home() / "months"
    use_ingest = not _is_temp_path(base)
    ingest_rev = ""
    if use_ingest:
        try:
            from payroll.ingest import store as ingest_store
            ingest_rev = str(ingest_store.revision() or "")
        except Exception:
            ingest_rev = ""
    cache_key = (str(base), year, month, lookback)
    cached = _HISTORY_CACHE.get(cache_key)
    now_t = time.monotonic()
    if cached and use_ingest and cached.get("ingest_rev") == ingest_rev and (now_t - cached.get("at", 0.0)) < _DRIVE_STAT_TTL_S:
        return cached["counts"]

    months = _recent_months(year, month, lookback)
    stamps = []
    sources = []
    for idx, (y, m) in enumerate(months):
        weight = max(1, lookback - idx)
        if use_ingest:
            rev_f, df_f = _ingest_facts_frame(y, m)
            if df_f is not None:
                stamps.append(("ingest", y, m, rev_f))
                sources.append(("df", df_f, weight))
                continue
        p = base / f"{y:04d}_{m:02d}" / "_system" / "daily_facts.xlsx"
        try:
            st = p.stat()
            stamps.append((str(p), st.st_mtime_ns, st.st_size))
            sources.append(("path", p, weight))
        except OSError:
            stamps.append((str(p), 0, 0))
    if cached and cached["stamps"] == stamps:
        cached["at"] = now_t
        cached["ingest_rev"] = ingest_rev
        return cached["counts"]

    counts = {}
    for kind, src, weight in sources:
        if kind == "df":
            df = src
        else:
            try:
                df = _read_excel_fast(src)
            except Exception:
                continue
        if not {"name", "shop", "roster"} <= set(df.columns):
            continue
        for name_v, shop_v, roster_v in zip(df["name"], df["shop"], df["roster"]):
            name = str(name_v or "").strip()
            shop = str(shop_v or "").strip()
            roster = str(roster_v or "").strip()
            if not name or not shop or not roster or roster.lower() == "nan":
                continue
            if is_leave_text(roster) or ":" not in roster:
                continue
            counts.setdefault(name, Counter())[shop] += weight

    _HISTORY_CACHE[cache_key] = {"stamps": stamps, "counts": counts, "at": now_t, "ingest_rev": ingest_rev}
    return counts


def _staff_df_sig(staff_df):
    if staff_df is None or getattr(staff_df, "empty", True):
        return (0,)
    cols = [c for c in ("employee_no", "status", "department", "position", "employment", "join_date", "leave_date", "contract_end") if c in staff_df.columns]
    return (
        len(staff_df),
        tuple(tuple(str(v) for v in staff_df[c].tolist()) for c in cols),
    )


def _clone_people(people):
    return [dict(p, usual_shops=list(p.get("usual_shops") or [])) for p in people]


def active_staff_roster(staff_df=None, *, ref_year=None, ref_month=None, lookback_months=3, week_start=None):
    """Return active staff list for the target week (staff with a future `leave_date >= week_start`
    are KEPT until their last working day; staff who already left before `week_start` or who are in
    `company.toml [people].frozen_status` are excluded)."""
    if staff_df is None:
        staff_df = load_staff()
    as_of = week_start if isinstance(week_start, date) else date.today()
    today = date.today()
    y = int(ref_year or today.year)
    m = int(ref_month or today.month)
    frozen_emps = set(frozen_status().keys())
    transfers = roster_transfers_config()
    base_dir = payroll_home()
    use_cache = not _is_temp_path(base_dir)
    cache_key = None
    now_t = time.monotonic()
    if use_cache:
        from payroll.roster.store import db_path as _roster_db_path
        transfers_sig = tuple(
            (emp, tuple((str(t.get("shop") or ""), str(t.get("effective_date") or "")) for t in rows))
            for emp, rows in sorted((transfers or {}).items())
        )
        cache_key = (
            str(base_dir),
            str(_roster_db_path()),
            y,
            m,
            int(lookback_months),
            as_of.isoformat(),
            tuple(sorted(frozen_emps)),
            transfers_sig,
            _staff_df_sig(staff_df),
        )
        cached = _ACTIVE_ROSTER_CACHE.get(cache_key)
        if cached and (now_t - cached["at"]) < _DRIVE_STAT_TTL_S:
            return _clone_people(cached["people"])
    people = []
    seen = set()
    for rec in staff_df.to_dict("records"):
        emp = _text(rec.get("employee_no"))
        if not emp or emp in seen or emp in frozen_emps:
            continue
        status = _text(rec.get("status"))
        leave_dt = _as_date(rec.get("leave_date"))
        if leave_dt is not None:
            # Keep staff who are still employed on or after the start of the target week (e.g. resigning Jan 6)
            if leave_dt < as_of:
                continue
        elif status and status not in {"在職", ""}:
            continue
        contract_end_dt = _as_date(rec.get("contract_end"))
        if contract_end_dt is not None and contract_end_dt < as_of:
            # Fixed-term contract already ended before the target week (e.g. awaiting renewal / long leave)
            continue
        seen.add(emp)
        name_zh = _text(rec.get("name_zh"))
        name_en = _text(rec.get("name_en"))
        hint = _text(rec.get("roster_hint"))
        grp = staff_group(rec.get("department"), rec.get("employment"), rec.get("position"), rec.get("sheet"), employee_no=emp)
        pos = _text(rec.get("position"))
        dept = _text(rec.get("department"))
        pool = pool_for_staff(dept, grp, position=pos, employee_no=emp)
        home_shop = infer_home_shop(dept, grp, position=pos, employee_no=emp)
        is_pt = "兼職" in _text(rec.get("employment")) or grp in {"bg_pt", "md_pt"}
        join_dt = _as_date(rec.get("join_date"))
        display = name_zh or name_en or emp
        if is_pt and "(PT)" not in display:
            roster_name = f"{display} (PT)" if name_zh else display
        else:
            roster_name = display
        people.append(
            {
                "employee_no": emp,
                "name_zh": name_zh,
                "name_en": name_en,
                "roster_hint": hint,
                "roster_name": roster_name,
                "display_name": f"{name_zh} ({hint})" if (name_zh and hint and hint not in name_zh) else display,
                "group": grp,
                "pool": pool,
                "home_shop": home_shop,
                "usual_shops": [home_shop] if home_shop else [],
                "is_pt": is_pt,
                "join_date": join_dt.isoformat() if join_dt else "",
                "leave_date": leave_dt.isoformat() if leave_dt else "",
                "status": status,
                "employment": _text(rec.get("employment")),
                "department": dept,
                "position": pos,
            }
        )

    # Refine each active retail/production staff's usual shop using actual last 3 months of shifts
    configured_shops = {p["employee_no"]: p["home_shop"] for p in people if p.get("department") and p.get("home_shop")}
    raw_counts = _facts_shop_counts(y, m, lookback=lookback_months)
    if raw_counts:
        aliases = name_aliases()
        emp_counts = {}
        for raw_name, counter in raw_counts.items():
            person = _match_person(raw_name, people, aliases)
            if person is None:
                continue
            emp_counts.setdefault(person["employee_no"], Counter()).update(counter)
        for p in people:
            if p["pool"] == "office":
                continue
            cnt = emp_counts.get(p["employee_no"])
            if not cnt:
                continue
            same_pool = Counter({s: w for s, w in cnt.items() if pool_for_shop(s) == p["pool"]})
            chosen_counter = same_pool if same_pool else cnt
            top_shop, top_w = chosen_counter.most_common(1)[0]
            total_w = sum(chosen_counter.values()) or 1
            major_shops = [s for s, w in chosen_counter.most_common() if (w / total_w) >= 0.15]
            is_floater = len(major_shops) >= 3 and (top_w / total_w) < 0.60
            if is_floater and p["home_shop"] in major_shops:
                # True multi-shop floater (e.g. WC/HKU/JD rover): keep their configured staff.db base shop
                pass
            elif top_shop:
                p["home_shop"] = top_shop
            p["is_floater"] = is_floater
            if top_shop:
                p["pool"] = pool_for_shop(top_shop) or p["pool"]
                p["usual_shops"] = [s for s, _ in chosen_counter.most_common(3)]

    # If a staff member recently transferred stores (staff.db department updated AND recent roster.db
    # shifts are >=50% at their new department store), honor the new store immediately instead of
    # waiting for 3-month historical daily_facts.xlsx averages to roll over.
    mismatched_emps = {
        p["employee_no"]
        for p in people
        if p["pool"] != "office"
        and p["employee_no"] in configured_shops
        and configured_shops[p["employee_no"]] != p["home_shop"]
    }
    if mismatched_emps:
        try:
            recent_rows = load_shifts(
                (as_of - timedelta(days=21)).isoformat(),
                (as_of + timedelta(days=6)).isoformat(),
            )
        except Exception:
            recent_rows = []
        recent_by_emp = {}
        for r in recent_rows:
            emp_r = str(r.get("employee_no") or "").strip()
            sc_r = str(r.get("shop_code") or "").strip()
            txt_r = str(r.get("shift_text") or "").strip()
            if emp_r in mismatched_emps and sc_r and txt_r and not is_leave_text(txt_r):
                recent_by_emp.setdefault(emp_r, Counter())[sc_r] += 1
        for p in people:
            emp_id = p["employee_no"]
            if emp_id not in mismatched_emps:
                continue
            cfg_shop = configured_shops[emp_id]
            rcnt = recent_by_emp.get(emp_id)
            if rcnt and (rcnt.get(cfg_shop, 0) / sum(rcnt.values())) >= 0.50:
                p["home_shop"] = cfg_shop
                p["pool"] = pool_for_shop(cfg_shop) or p["pool"]
                rest_usual = [s for s in (p.get("usual_shops") or []) if s != cfg_shop]
                p["usual_shops"] = [cfg_shop, *rest_usual][:3]

    # Honor explicit dated store transfers from company.toml [roster_transfers]:
    # - If `effective_date <= as_of` (full week on/after transfer date): switch `home_shop` permanently.
    # - If `as_of < effective_date <= week_end` (mid-week transition): keep `home_shop` for days before
    #   `effective_date` and attach `transfer_shop` + `transfer_date` so the solver switches day-exact!
    if transfers:
        as_of_iso = as_of.isoformat()
        week_end_iso = (as_of + timedelta(days=6)).isoformat()
        for p in people:
            entries = transfers.get(p["employee_no"])
            if not entries:
                continue
            active_shop = ""
            midweek_tr = None
            for tr in entries:
                eff = str(tr.get("effective_date") or "").strip()[:10]
                sc_t = str(tr.get("shop") or "").strip()
                if not sc_t:
                    continue
                if not eff or eff <= as_of_iso:
                    active_shop = sc_t
                elif eff <= week_end_iso:
                    midweek_tr = (sc_t, eff)
            if active_shop and active_shop != p["home_shop"]:
                prev_home = p["home_shop"]
                p["home_shop"] = active_shop
                p["pool"] = pool_for_shop(active_shop) or p["pool"]
                rest_usual = [s for s in ([prev_home] + list(p.get("usual_shops") or [])) if s and s != active_shop]
                seen_u = []
                for s in rest_usual:
                    if s not in seen_u:
                        seen_u.append(s)
                p["usual_shops"] = [active_shop, *seen_u][:3]
            if midweek_tr is not None and midweek_tr[0] != p["home_shop"]:
                p["transfer_shop"] = midweek_tr[0]
                p["transfer_date"] = midweek_tr[1]
                if midweek_tr[0] not in (p.get("usual_shops") or []):
                    p["usual_shops"] = (list(p.get("usual_shops") or []) + [midweek_tr[0]])[:3]

    people.sort(key=lambda p: (p["pool"], p["home_shop"], p["is_pt"], p["employee_no"]))
    if cache_key is not None:
        if len(_ACTIVE_ROSTER_CACHE) >= 32:
            _ACTIVE_ROSTER_CACHE.clear()
        _ACTIVE_ROSTER_CACHE[cache_key] = {"at": now_t, "people": _clone_people(people)}
    return people


_USUAL_SHIFT_CACHE = {}


def _facts_shift_counts(shop_code, year, month, lookback=3):
    """Weighted {raw_name: Counter({'HH:MM-HH:MM': weight})} for `shop_code` from recent daily_facts.xlsx."""
    base = payroll_home() / "months"
    use_ingest = not _is_temp_path(base)
    ingest_rev = ""
    if use_ingest:
        try:
            from payroll.ingest import store as ingest_store
            ingest_rev = str(ingest_store.revision() or "")
        except Exception:
            ingest_rev = ""
    cache_key = ("facts", str(base), shop_code, year, month, lookback)
    cached = _USUAL_SHIFT_CACHE.get(cache_key)
    now_t = time.monotonic()
    if cached and use_ingest and cached.get("ingest_rev") == ingest_rev and (now_t - cached.get("at", 0.0)) < _DRIVE_STAT_TTL_S:
        return cached["counts"]

    months = _recent_months(year, month, lookback)
    stamps = []
    sources = []
    for idx, (y, m) in enumerate(months):
        weight = max(1, lookback - idx)
        if use_ingest:
            rev_f, df_f = _ingest_facts_frame(y, m)
            if df_f is not None:
                stamps.append(("ingest", y, m, rev_f))
                sources.append(("df", df_f, weight))
                continue
        p = base / f"{y:04d}_{m:02d}" / "_system" / "daily_facts.xlsx"
        try:
            st_info = p.stat()
            stamps.append((str(p), st_info.st_mtime_ns, st_info.st_size))
            sources.append(("path", p, weight))
        except OSError:
            stamps.append((str(p), 0, 0))
    if cached and cached["stamps"] == stamps:
        cached["at"] = now_t
        cached["ingest_rev"] = ingest_rev
        return cached["counts"]

    counts = {}
    for kind, src, weight in sources:
        if kind == "df":
            df = src
        else:
            try:
                df = _read_excel_fast(src)
            except Exception:
                continue
        if not {"name", "shop", "roster"} <= set(df.columns):
            continue
        for name_v, shop_v, roster_v in zip(df["name"], df["shop"], df["roster"]):
            if str(shop_v or "").strip() != shop_code:
                continue
            name = str(name_v or "").strip()
            roster = str(roster_v or "").strip()
            if not name or not roster or roster.lower() == "nan" or is_leave_text(roster) or "/" in roster:
                continue
            sm = _SHIFT_RE.search(roster)
            if not sm:
                continue
            canon = normalize_shift_text(sm.group(1))
            counts.setdefault(name, Counter())[canon] += weight

    _USUAL_SHIFT_CACHE[cache_key] = {"stamps": stamps, "counts": counts, "at": now_t, "ingest_rev": ingest_rev}
    return counts


def _inbox_shift_counts(shop_code, year, month, lookback=2):
    """Fallback {raw_name: Counter({'HH:MM-HH:MM': weight})} from recent roster_inbox Excel files for `shop_code`."""
    from payroll.core.config import parse_month

    base_home = payroll_home()
    cache_key = ("inbox", str(base_home), shop_code, year, month, lookback)
    cached = _USUAL_SHIFT_CACHE.get(cache_key)
    now_t = time.monotonic()
    if cached and not _is_temp_path(base_home) and (now_t - cached.get("at", 0.0)) < _DRIVE_STAT_TTL_S:
        return cached["counts"]

    roots = roster_copy_dirs()
    pattern = next((pat for _f, pat, sc in roster_sources() if sc == shop_code), "")
    if not roots or not pattern:
        return {}
    months = _recent_months(year, month, lookback)
    files = []
    stamps = []
    for idx, (y, m) in enumerate(months):
        info = parse_month(f"{y:04d}-{m:02d}")
        fname = pattern.format(year=y, mon=info["month_token"])
        chosen = locate_roster(shop_code, fname, roots)
        if chosen is not None and chosen.exists():
            try:
                st_info = chosen.stat()
                stamps.append((str(chosen), st_info.st_mtime_ns, st_info.st_size))
                files.append((chosen, info["sheet"], max(1, lookback - idx)))
            except OSError:
                continue
    if cached and cached["stamps"] == stamps:
        cached["at"] = now_t
        return cached["counts"]

    counts = {}
    for path, sheet_name, weight in files:
        try:
            rows = _read_google_cells_reliable(path, sheet_name, shop_code, retries=2, delay_s=0.2)
        except Exception:
            continue
        for r in rows or []:
            nm = str(r.get("name") or "").strip()
            rtxt = str(r.get("roster") or "").strip()
            if not nm or not rtxt or is_leave_text(rtxt) or "/" in rtxt:
                continue
            sm = _SHIFT_RE.search(rtxt)
            if not sm:
                continue
            canon = normalize_shift_text(sm.group(1))
            counts.setdefault(nm, Counter())[canon] += weight

    _USUAL_SHIFT_CACHE[cache_key] = {"stamps": stamps, "counts": counts, "at": now_t}
    return counts


def infer_usual_shifts_for_shop(shop_code, people, *, ref_year=None, ref_month=None, lookback_months=2):
    """Return `{employee_no: 'HH:MM-HH:MM'}` for each person's most frequent working shift at `shop_code`.

    Checks recent `roster.db` shifts first, then fills missing staff from recent `daily_facts.xlsx`
    and `roster_inbox` Excel files so phone quick-fill buttons work even on Month 1 after migration.
    """
    if not shop_code or not people:
        return {}
    today = date.today()
    y = int(ref_year or today.year)
    m = int(ref_month or today.month)
    ref_dt = date(y, m, 1)
    emp_set = {p["employee_no"] for p in people if p.get("employee_no")}
    usual = {}

    # 0. Explicitly saved per-staff fixed default shifts always take top priority
    try:
        for emp, saved_shift in load_staff_default_shifts(shop_code).items():
            if emp in emp_set and saved_shift:
                usual[emp] = saved_shift
    except Exception:
        pass

    if all(e in usual for e in emp_set):
        return usual

    # 1. Recent roster.db shifts (last ~90 days + current month)
    try:
        db_rows = load_shifts(
            (ref_dt - timedelta(days=90)).isoformat(),
            (ref_dt + timedelta(days=45)).isoformat(),
            shop_code=shop_code,
        )
    except Exception:
        db_rows = []
    db_counts = {}
    for r in db_rows:
        emp = str(r.get("employee_no") or "").strip()
        txt = str(r.get("shift_text") or "").strip()
        if emp not in emp_set or emp in usual or not txt or is_leave_text(txt) or r.get("split_shop"):
            continue
        sm = _SHIFT_RE.search(txt)
        if sm:
            db_counts.setdefault(emp, Counter())[normalize_shift_text(sm.group(1))] += 1
    for emp, cnt in db_counts.items():
        if cnt and emp not in usual:
            usual[emp] = cnt.most_common(1)[0][0]

    missing = [p for p in people if p.get("employee_no") and p["employee_no"] not in usual]
    if not missing:
        return usual

    aliases = name_aliases()

    # 2. Fallback to recent daily_facts.xlsx
    facts_raw = _facts_shift_counts(shop_code, y, m, lookback=max(2, int(lookback_months)))
    if facts_raw:
        facts_emp = {}
        for raw_nm, cnt in facts_raw.items():
            matched = _match_person(raw_nm, missing, aliases)
            if matched is not None:
                facts_emp.setdefault(matched["employee_no"], Counter()).update(cnt)
        for emp, cnt in facts_emp.items():
            if emp not in usual and cnt:
                usual[emp] = cnt.most_common(1)[0][0]

    # 3. Fallback to recent roster_inbox workbook (captures PTs / fresh months before payroll run)
    missing = [p for p in people if p.get("employee_no") and p["employee_no"] not in usual]
    if missing:
        inbox_raw = _inbox_shift_counts(shop_code, y, m, lookback=max(2, int(lookback_months)))
        if inbox_raw:
            inbox_emp = {}
            for raw_nm, cnt in inbox_raw.items():
                matched = _match_person(raw_nm, missing, aliases)
                if matched is not None:
                    inbox_emp.setdefault(matched["employee_no"], Counter()).update(cnt)
            for emp, cnt in inbox_emp.items():
                if emp not in usual and cnt:
                    usual[emp] = cnt.most_common(1)[0][0]

    return usual


def full_week_dates(monday):
    """Return the 7 consecutive date objects [Mon .. Sun] starting at `monday`."""
    return [monday + timedelta(days=i) for i in range(7)]


def next_week_monday(today=None):
    """Return next Monday (the standard weekly scheduling target)."""
    ref = today or date.today()
    days_ahead = 7 - ref.weekday()
    return ref + timedelta(days=days_ahead)


def parse_shift_cell(raw_text, current_shop, pool):
    """Parse one cell from a shop Excel roster into (shift_text, shop_code, split_shop, split_end)."""
    text = str(raw_text or "").strip()
    if not text or text.lower() in {"nan", "none", "0"}:
        return "", "", "", ""
    if is_leave_text(text):
        return text, current_shop, "", ""
    # Multi-leg explicit format: '11:15-14:30 / WC 14:30-17:30 / HKU 17:30-20:45' or '11:15-15:00 / JD 15:00-20:45'
    if "/" in text:
        parts = [p.strip() for p in text.split("/") if p.strip()]
        if len(parts) >= 2:
            m1 = _SHIFT_RE.search(parts[0])
            if m1:
                base_shift = re.sub(r"\s+", "", m1.group(1))
                # Leg 2: either 'WC 14:30-17:30' or legacy 'WC-17:30'
                m2_full = re.match(r"^([A-Za-z0-9_]+)\s+(\d{1,2}:\d{2}\s*-\s*\d{1,2}:\d{2})$", parts[1])
                m2_short = re.match(r"^([A-Za-z0-9_]+)\s*-?\s*(\d{1,2}:\d{2})?$", parts[1])
                if m2_full:
                    s2 = resolve_shop_from_token(m2_full.group(1), pool)
                    e2 = re.sub(r"\s+", "", m2_full.group(2)).split("-")[1]
                elif m2_short:
                    s2 = resolve_shop_from_token(m2_short.group(1), pool)
                    e2 = (m2_short.group(2) or "").strip()
                else:
                    s2, e2 = "", ""
                if s2 and s2 != current_shop:
                    split_end = e2
                    if len(parts) >= 3 and e2:
                        m3_full = re.match(r"^([A-Za-z0-9_]+)\s+(\d{1,2}:\d{2}\s*-\s*\d{1,2}:\d{2})$", parts[2])
                        m3_short = re.match(r"^([A-Za-z0-9_]+)\s*-?\s*(\d{1,2}:\d{2})$", parts[2])
                        if m3_full:
                            s3 = resolve_shop_from_token(m3_full.group(1), pool) or current_shop
                            e3 = re.sub(r"\s+", "", m3_full.group(2)).split("-")[1]
                            split_end = f"{e2}|{s3}:{e3}"
                        elif m3_short:
                            s3 = resolve_shop_from_token(m3_short.group(1), pool) or current_shop
                            e3 = m3_short.group(2).strip()
                            split_end = f"{e2}|{s3}:{e3}"
                    return base_shift, current_shop, s2, split_end
                return base_shift, current_shop, "", ""
    # Legacy mid-day split shift e.g. '09:45-13:00/TW-21:45' or '08:45-15:15/wc -20:45'
    sp = _SPLIT_RE.search(text)
    if sp:
        base_shift = re.sub(r"\s+", "", sp.group(1))
        other_shop = resolve_shop_from_token(sp.group(2), pool)
        split_end = (sp.group(3) or "").strip()
        if other_shop and other_shop != current_shop:
            return base_shift, current_shop, other_shop, split_end
        return base_shift, current_shop, "", ""
    # Normal shift e.g. '08:15-17:45'
    sm = _SHIFT_RE.search(text)
    if sm:
        return re.sub(r"\s+", "", sm.group(1)), current_shop, "", ""
    # Pure shop marker like 'TW' or 'WC' (means working at another shop -> skip here so the destination shop's actual shift wins)
    if resolve_shop_from_token(text, pool):
        return "", "", "", ""
    return "", "", "", ""


def _match_person(raw_name, people, aliases):
    raw = str(raw_name or "").strip()
    if not raw:
        return None
    if raw in aliases:
        target = aliases[raw]
        for p in people:
            if p["employee_no"] == target or p["name_zh"] == target:
                return p
    # Direct exact match on name_zh, roster_name, name_en, or hint (also strip trailing "(PT)")
    low = raw.lower()
    stripped = re.sub(r"\s*[\(（]\s*pt\s*[\)）]\s*$", "", low, flags=re.I).strip()
    for p in people:
        candidates = {
            p["name_zh"].lower(),
            p["roster_name"].lower(),
            p["name_en"].lower(),
            p["roster_hint"].lower(),
        }
        candidates.discard("")
        if low in candidates or (stripped and stripped in candidates):
            return p
        if p["name_zh"] and p["name_zh"] in raw:
            return p
    # Fallback fuzzy match via payroll.core.names
    all_names = [p["name_zh"] or p["name_en"] for p in people]
    matched = match_roster_name(raw, "", "", all_names)
    if matched:
        for p in people:
            if (p["name_zh"] or p["name_en"]) == matched:
                return p
    return None


def import_month_from_inbox(info, *, source_roots=None, staff_df=None, pool=None):
    """Import existing Google Sheets rosters from roster_inbox into roster.db."""
    roots = [Path(r) for r in source_roots] if source_roots else roster_copy_dirs()
    people = active_staff_roster(staff_df)
    aliases = name_aliases()
    year, month, token, sheet_name = info["year"], info["month"], info["month_token"], info["sheet"]

    imported_entries = {}
    unmatched_names = set()
    shops_read = 0

    for _folder, pattern, shop_code in roster_sources():
        shop_pool = pool_for_shop(shop_code)
        if pool and shop_pool != pool:
            continue
        file_name = pattern.format(year=year, mon=token)
        chosen = locate_roster(shop_code, file_name, roots)
        if chosen is None or not chosen.exists():
            continue
        try:
            wb = load_workbook(chosen, read_only=True, data_only=True)
        except Exception:
            continue
        try:
            target_sheet = next((s for s in wb.sheetnames if s.strip() == sheet_name), None)
            if target_sheet is None:
                continue
            shops_read += 1
            ws = wb[target_sheet]
            col_dates = {}
            for row in ws.iter_rows(values_only=True):
                if not row:
                    continue
                # Detect date header row (any datetime/date values matching year/month)
                found_dates = {}
                for idx, val in enumerate(row):
                    if isinstance(val, datetime):
                        d = val.date()
                        if d.year == year and d.month == month:
                            found_dates[idx] = d.isoformat()
                    elif isinstance(val, date):
                        if val.year == year and val.month == month:
                            found_dates[idx] = val.isoformat()
                if len(found_dates) >= 1:
                    col_dates = found_dates
                    continue
                if not col_dates:
                    continue
                first = str(row[0] or "").strip()
                if not first or first in {"Name", "姓名"} or first.startswith("Remark"):
                    continue
                person = _match_person(first, people, aliases)
                if person is None:
                    unmatched_names.add(first)
                    continue
                for col_idx, iso in col_dates.items():
                    if col_idx >= len(row):
                        continue
                    shift_text, actual_shop, split_shop, split_end = parse_shift_cell(row[col_idx], shop_code, shop_pool)
                    if not shift_text:
                        continue
                    key = (person["employee_no"], iso)
                    # Prefer real timed shift over leave marker if person appears in two sheets
                    prev = imported_entries.get(key)
                    if prev and not is_leave_text(prev["shift_text"]) and is_leave_text(shift_text):
                        continue
                    imported_entries[key] = {
                        "employee_no": person["employee_no"],
                        "work_date": iso,
                        "roster_name": person["roster_name"],
                        "pool": shop_pool,
                        "home_shop": person["home_shop"] or shop_code,
                        "shop_code": actual_shop,
                        "shift_text": shift_text,
                        "split_shop": split_shop,
                        "split_end": split_end,
                        "note": "",
                    }
        finally:
            wb.close()

    count = bulk_upsert_shifts(list(imported_entries.values()))
    return {
        "shops_read": shops_read,
        "shifts_imported": count,
        "people_matched": len({emp for emp, _ in imported_entries}),
        "unmatched": sorted(unmatched_names),
    }


def format_cell_for_shop(row, target_shop):
    """Format one shift record as the exact cell text for `target_shop`'s Excel roster."""
    shift_text = str(row.get("shift_text") or "").strip()
    if not shift_text:
        return "", 0.0
    if is_leave_text(shift_text):
        return (shift_text, 0.0) if row.get("home_shop") == target_shop or row.get("shop_code") == target_shop else ("", 0.0)

    shop = str(row.get("shop_code") or "").strip()
    split_shop = str(row.get("split_shop") or "").strip()
    split_end = str(row.get("split_end") or "").strip()

    if shop == target_shop:
        legs = parse_shift_legs(row)
        if len(legs) >= 2:
            # Explicit leg ranges ('11:15-14:30 / WC 14:30-17:30 / HKU 17:30-20:45') ensure BOTH
            # days.py (summing SHIFT regex matches) and attendance.py (time1[0]..time2[-1]) parse exact hours.
            segs = [f"{legs[0][1]}-{legs[0][2]}"]
            for l_shop, ls, le in legs[1:]:
                tok = short_shop_token(l_shop)
                if ls and le:
                    segs.append(f"{tok} {ls}-{le}")
                elif le:
                    segs.append(f"{tok}-{le}")
                else:
                    segs.append(tok)
            return " / ".join(segs), shift_hours(shift_text, split_end)
        if split_shop and split_end:
            tok = short_shop_token(split_shop)
            return f"{shift_text}/{tok}-{split_end}", shift_hours(shift_text, split_end)
        if split_shop:
            tok = short_shop_token(split_shop)
            return f"{shift_text}/{tok}", shift_hours(shift_text)
        return shift_text, shift_hours(shift_text)

    # Person belongs to target_shop normally, but is loaned out to `shop` today -> write shop marker (e.g. 'TW')
    if row.get("home_shop") == target_shop and shop and shop != target_shop:
        return short_shop_token(shop), 0.0

    # Person is doing a mid-day split coming TO target_shop -> do not duplicate full shift (days.py reads it from primary shop)
    return "", 0.0


def build_shop_workbook_bytes(info, shop_code, shifts, staff_list=None):
    """Build a 100% GrainHR-compatible shop roster .xlsx (readable directly by attendance.py datapro)."""
    year, month, token, sheet_name = info["year"], info["month"], info["month_token"], info["sheet"]
    last_day = calendar.monthrange(year, month)[1]
    label = shop_label(shop_code) or shop_code

    # Collect all people who either have home_shop == shop_code OR work at shop_code during this month
    by_emp_date = {}
    emp_names = {}
    for row in shifts:
        emp = row["employee_no"]
        cell_txt, _hrs = format_cell_for_shop(row, shop_code)
        if not cell_txt:
            continue
        by_emp_date[(emp, row["work_date"])] = (cell_txt, _hrs)
        if row.get("roster_name"):
            emp_names[emp] = row["roster_name"]

    home_emps = []
    if staff_list:
        for p in staff_list:
            if p["home_shop"] == shop_code:
                home_emps.append(p["employee_no"])
                emp_names.setdefault(p["employee_no"], p["roster_name"])
    # Include visiting staff loaned to this shop
    visiting = sorted({emp for emp, _d in by_emp_date if emp not in set(home_emps)})
    ordered_emps = home_emps + visiting

    wb = Workbook()
    # Sheet 1: Time Shift (kept for parity with Google Sheets template)
    ws_ref = wb.active
    ws_ref.title = "Time Shift"
    ws_ref.append(["Store", label])
    ws_ref.append(["Staff Name", "Work Time"])
    for emp in ordered_emps:
        ws_ref.append([emp_names.get(emp, emp), ""])

    # Sheet 2: Month roster sheet (e.g. '12月') — exact skiprows=3 weekly layout for attendance.py datapro()
    ws = wb.create_sheet(sheet_name)
    ws.append(["本年:", year, None, "本月:", token, "-", token])
    ws.append(["Period:", datetime(year, month, 1), "-", datetime(year, month, last_day)])
    ws.cell(3, 1, "")

    header_fill = PatternFill("solid", fgColor="F3ECE1")
    date_fill = PatternFill("solid", fgColor="FAF7F2")
    bold = Font(bold=True)
    center = Alignment(horizontal="center", vertical="center")

    weeks = month_weeks(year, month)
    row_cursor = 4
    for w_idx, week in enumerate(weeks):
        # Week shop header row (triggers datapro() week split & cells_from_book() block break!)
        ws.cell(row_cursor, 1, label).font = bold
        ws.cell(row_cursor, 2, f"營業時間（第 {w_idx + 1} 週）")
        for c in range(1, 17):
            ws.cell(row_cursor, c).fill = header_fill
        row_cursor += 1

        # Date row (col 1 blank, cols 2,4,6,8,10,12,14 = Mon..Sun dates, col 16 = weekly total hours, cols 17..22 = carry placeholders in week 1)
        for d_idx, d in enumerate(week):
            col = 2 + d_idx * 2
            if d is not None:
                cell = ws.cell(row_cursor, col, datetime(d.year, d.month, d.day))
                cell.number_format = "dd/mm"
                cell.font = bold
                cell.alignment = center
            ws.cell(row_cursor, col).fill = date_fill
            ws.cell(row_cursor, col + 1).fill = date_fill
        ws.cell(row_cursor, 16, "").fill = date_fill
        if w_idx == 0:
            ws.cell(row_cursor, 17, "上月剩餘休假")
            ws.cell(row_cursor, 18, "當月休假")
            ws.cell(row_cursor, 21, "上月剩餘年假")
        row_cursor += 1

        # Weekday row
        ws.cell(row_cursor, 1, "Name").font = bold
        for d_idx, wd in enumerate(_WEEKDAYS_EN):
            col = 2 + d_idx * 2
            c = ws.cell(row_cursor, col, wd)
            c.alignment = center
            ws.cell(row_cursor, col + 1, "時數").alignment = center
        tot_hdr = ws.cell(row_cursor, 16, "週總時數")
        tot_hdr.font = bold
        tot_hdr.alignment = center
        row_cursor += 1

        # Staff rows for this week
        for emp in ordered_emps:
            ws.cell(row_cursor, 1, emp_names.get(emp, emp))
            week_tot_hrs = 0.0
            for d_idx, d in enumerate(week):
                col = 2 + d_idx * 2
                if d is None:
                    continue
                txt, hrs = by_emp_date.get((emp, d.isoformat()), ("", 0.0))
                if txt:
                    ws.cell(row_cursor, col, txt).alignment = center
                ws.cell(row_cursor, col + 1, hrs if hrs else 0).alignment = center
                week_tot_hrs += float(hrs or 0.0)
            tot_c = ws.cell(row_cursor, 16, round(week_tot_hrs, 2))
            tot_c.font = bold
            tot_c.alignment = center
            if w_idx == 0:
                ws.cell(row_cursor, 17, 0)
                ws.cell(row_cursor, 18, 0)
                ws.cell(row_cursor, 21, 0)
            row_cursor += 1

    ws.column_dimensions["A"].width = 18
    for c in range(2, 16):
        ws.column_dimensions[get_column_letter(c)].width = 16 if c % 2 == 0 else 6
    ws.column_dimensions["P"].width = 10

    buf = BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


def office_default_shift_for_day(employee_no, day_date, *, office_cfg=None):
    """Return Office (11F) default cell for `day_date`: Sat/Sun or HK Bank Holiday -> '休假',
    else the employee's configured Mon-Fri shift (default '09:00-18:00')."""
    if day_date.weekday() >= 5:
        return "休假"
    bank_hols = set(holiday_days(day_date.year, day_date.month, "admin"))
    if day_date in bank_hols:
        return "休假"
    cfg = office_cfg if isinstance(office_cfg, dict) else load_office_schedule_config()
    overrides = cfg.get("staff_overrides") or {}
    emp = str(employee_no or "").strip()
    return str(overrides.get(emp) or cfg.get("default_shift") or "09:00-18:00").strip()


def _office_roster_label(person):
    """Prefer company.toml `[office_names]` English label for Office staff so attendance/pay match."""
    office_map = {chinese(k): v for k, v in _office_names().items()}
    zh_key = chinese(person.get("name_zh") or "")
    if zh_key and zh_key in office_map:
        return office_map[zh_key]
    return str(person.get("roster_hint") or person.get("roster_name") or person.get("name_zh") or person.get("employee_no") or "").strip()


def _render_workbook_from_cell_map(info, shop_code, ordered_keys, name_by_key, cell_map, *, highlight_holidays=False):
    """Render a GrainHR/datapro-compatible monthly Excel workbook from `(key, iso) -> (cell_txt, hrs)`."""
    year, month, token, sheet_name = info["year"], info["month"], info["month_token"], info["sheet"]
    last_day = calendar.monthrange(year, month)[1]
    label = shop_label(shop_code) or shop_code
    book_kind = "admin" if pool_for_shop(shop_code) == "office" else "bg"
    hol_set = set(holiday_days(year, month, book_kind)) if highlight_holidays else set()

    wb = Workbook()
    ws_ref = wb.active
    ws_ref.title = "Time Shift"
    ws_ref.append(["Store", label])
    ws_ref.append(["Staff Name", "Work Time"])
    for key in ordered_keys:
        ws_ref.append([name_by_key.get(key, key), ""])

    ws = wb.create_sheet(sheet_name)
    ws.append(["本年:", year, None, "本月:", token, "-", token])
    ws.append(["Period:", datetime(year, month, 1), "-", datetime(year, month, last_day)])
    ws.cell(3, 1, "")

    header_fill = PatternFill("solid", fgColor="F3ECE1")
    date_fill = PatternFill("solid", fgColor="FAF7F2")
    hol_fill = PatternFill("solid", fgColor="FCE8E6")
    bold = Font(bold=True)
    hol_font = Font(bold=True, color="B3261E")
    center = Alignment(horizontal="center", vertical="center")

    weeks = month_weeks(year, month)
    row_cursor = 4
    for w_idx, week in enumerate(weeks):
        ws.cell(row_cursor, 1, label).font = bold
        ws.cell(row_cursor, 2, f"營業時間（第 {w_idx + 1} 週）")
        for c in range(1, 17):
            ws.cell(row_cursor, c).fill = header_fill
        row_cursor += 1

        for d_idx, d in enumerate(week):
            col = 2 + d_idx * 2
            is_h = bool(d is not None and d in hol_set)
            fill_use = hol_fill if is_h else date_fill
            if d is not None:
                cell = ws.cell(row_cursor, col, datetime(d.year, d.month, d.day))
                cell.number_format = "dd/mm"
                cell.font = hol_font if is_h else bold
                cell.alignment = center
            ws.cell(row_cursor, col).fill = fill_use
            ws.cell(row_cursor, col + 1).fill = fill_use
        ws.cell(row_cursor, 16, "").fill = date_fill
        if w_idx == 0:
            ws.cell(row_cursor, 17, "上月剩餘休假")
            ws.cell(row_cursor, 18, "當月休假")
            ws.cell(row_cursor, 21, "上月剩餘年假")
        row_cursor += 1

        ws.cell(row_cursor, 1, "Name").font = bold
        for d_idx, wd in enumerate(_WEEKDAYS_EN):
            col = 2 + d_idx * 2
            d = week[d_idx]
            is_h = bool(d is not None and d in hol_set)
            c = ws.cell(row_cursor, col, f"{wd} (PH)" if is_h else wd)
            c.alignment = center
            if is_h:
                c.font = hol_font
            ws.cell(row_cursor, col + 1, "時數").alignment = center
        tot_hdr = ws.cell(row_cursor, 16, "週總時數")
        tot_hdr.font = bold
        tot_hdr.alignment = center
        row_cursor += 1

        for key in ordered_keys:
            ws.cell(row_cursor, 1, name_by_key.get(key, key))
            week_tot_hrs = 0.0
            for d_idx, d in enumerate(week):
                col = 2 + d_idx * 2
                if d is None:
                    continue
                txt, hrs = cell_map.get((key, d.isoformat()), ("", 0.0))
                if txt:
                    ws.cell(row_cursor, col, txt).alignment = center
                ws.cell(row_cursor, col + 1, hrs if hrs else 0).alignment = center
                week_tot_hrs += float(hrs or 0.0)
            tot_c = ws.cell(row_cursor, 16, round(week_tot_hrs, 2))
            tot_c.font = bold
            tot_c.alignment = center
            if w_idx == 0:
                ws.cell(row_cursor, 17, 0)
                ws.cell(row_cursor, 18, 0)
                ws.cell(row_cursor, 21, 0)
            row_cursor += 1

    ws.column_dimensions["A"].width = 20
    for c in range(2, 16):
        ws.column_dimensions[get_column_letter(c)].width = 18 if c % 2 == 0 else 6
    ws.column_dimensions["P"].width = 10

    buf = BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


def build_blank_month_template_bytes(year, month, shop_code, *, staff_list=None):
    """Generate a clean Google-Sheets-ready monthly .xlsx template for `shop_code` with exact
    Mon-Sun dates, highlighted HK public holidays, and active (non-resigned, non-expired) staff."""
    from payroll.core.config import parse_month

    info = parse_month(f"{int(year):04d}-{int(month):02d}")
    first_day = date(int(year), int(month), 1)
    people = staff_list
    if people is None:
        people = active_staff_roster(
            ref_year=int(year),
            ref_month=int(month),
            lookback_months=3,
            week_start=first_day,
        )
    shop_people = [p for p in people if p.get("home_shop") == shop_code]
    shop_people.sort(key=lambda p: (bool(p.get("is_pt")), str(p.get("employee_no") or "")))
    ordered_keys = [p["employee_no"] for p in shop_people]
    name_by_key = {p["employee_no"]: p["roster_name"] for p in shop_people}
    return _render_workbook_from_cell_map(
        info,
        shop_code,
        ordered_keys,
        name_by_key,
        {},
        highlight_holidays=True,
    )


def _read_google_cells_reliable(google_path, sheet_name, shop_code, *, retries=3, delay_s=0.4):
    """Read a Google-Sheet Excel copy via local temp file with retry so rclone FUSE glitches
    never return silent empty baselines. Raises on persistent read failure."""
    from payroll.attendance.today import cells_from_book

    src = Path(google_path)
    last_exc = None
    for attempt in range(max(1, int(retries))):
        tmp_path = None
        try:
            payload = src.read_bytes()
            if not payload:
                raise OSError(f"Empty roster workbook: {src}")
            with tempfile.NamedTemporaryFile(suffix=src.suffix or ".xlsx", delete=False) as tf:
                tf.write(payload)
                tmp_path = Path(tf.name)
            return cells_from_book(tmp_path, sheet_name, shop_code)
        except ValueError as exc:
            msg = str(exc)
            if "Worksheet" in msg or "not found" in msg or "does not exist" in msg:
                return []
            last_exc = exc
        except Exception as exc:
            last_exc = exc
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
        if attempt + 1 < retries:
            time.sleep(delay_s)
    raise last_exc if last_exc is not None else OSError(f"Failed to read {src}")


def _is_attendance_office_staff(person):
    """True for active Office staff who participate in attendance (excludes blank-status/employment directors)."""
    if person.get("pool") != "office":
        return False
    # If neither 'employment' nor 'status' keys exist (synthetic test fixture), include by default
    if "employment" not in person and "status" not in person:
        return True
    return bool(str(person.get("employment") or "").strip() or str(person.get("status") or "").strip())


def build_hybrid_shop_workbook(info, shop_code, *, google_path=None, staff_list=None, month_shifts=None):
    """Merge Google Sheet roster cells with GrainHR `roster.db` cells cell-by-cell (`roster.db` wins).

    - For Office (`11F`): if a Google Sheet already exists for the month AND `roster.db` has zero `11F`
      overrides (e.g. Dec 2026 transition month), leaves the Google Sheet 100% untouched. Otherwise
      (Jan 2027+ or once overrides exist), auto-synthesizes Mon-Fri default hours + per-staff overrides
      + Sat/Sun & HK Bank Holidays off (skipping non-attendance directors and respecting join/leave dates).
    - For Shops / Bakeries: starts from `google_path` (preserving e.g. Dec 1-27 & mid-month leavers;
      never silently swallows FUSE read failures), then overlays every shift stored in `roster.db` on top.
    - Returns `(xlsx_bytes, merged_today_cells, has_system_overlay)` where `has_system_overlay` is True
      when `roster.db` (or auto-office) contributed shifts for this shop in this month.
    """
    year, month = int(info["year"]), int(info["month"])
    last_day = calendar.monthrange(year, month)[1]
    first_day = date(year, month, 1)
    pool = pool_for_shop(shop_code)
    is_office_shop = pool == "office"

    all_people = staff_list
    if all_people is None:
        all_people = active_staff_roster(
            ref_year=year,
            ref_month=month,
            lookback_months=3,
            week_start=first_day,
        )
    by_emp = {p["employee_no"]: p for p in all_people}
    aliases = name_aliases()

    if month_shifts is None:
        month_shifts = load_month_shifts(year, month)

    # 1. Determine whether `roster.db` has any shifts relevant to `shop_code` in this month
    db_cells = {}
    db_names = {}
    for row in month_shifts or []:
        emp = str(row.get("employee_no") or "").strip()
        iso = str(row.get("work_date") or "").strip()[:10]
        if not emp or not iso:
            continue
        cell_txt, hrs = format_cell_for_shop(row, shop_code)
        if not cell_txt:
            continue
        db_cells[(emp, iso)] = (cell_txt, hrs)
        if emp in by_emp:
            db_names[emp] = _office_roster_label(by_emp[emp]) if is_office_shop else by_emp[emp]["roster_name"]
        elif row.get("roster_name"):
            db_names[emp] = str(row["roster_name"])

    office_people = [p for p in all_people if _is_attendance_office_staff(p)] if is_office_shop else []
    has_office_staff = is_office_shop and bool(office_people)
    has_system_overlay = bool(db_cells) or has_office_staff
    if not has_system_overlay:
        return None, None, False

    # Read Google Sheet reliably up front (raises on transient FUSE/BadZipFile so caller NEVER overwrites!)
    gs_rows = []
    if google_path is not None and Path(google_path).is_file():
        gs_rows = _read_google_cells_reliable(Path(google_path), info["sheet"], shop_code)

    # Transition-month protection for Office (11F): when a Google Sheet already covers this month
    # and roster.db has zero Office entries, stay 100% on the Google Sheet untouched (e.g. Dec 2026).
    if is_office_shop and gs_rows and not db_cells:
        return None, None, False

    # 2. Seed baseline cells: Office -> auto Mon-Fri + HK Bank Holidays; Other shops -> Google Sheet
    merged_map = {}
    name_by_key = {}
    ordered_keys = []

    def _ensure_key(key, display_nm):
        if key not in name_by_key:
            name_by_key[key] = display_nm
            ordered_keys.append(key)

    if is_office_shop:
        office_cfg = load_office_schedule_config()
        for p in office_people:
            emp = p["employee_no"]
            disp = _office_roster_label(p)
            _ensure_key(emp, disp)
            join_dt = _as_date(p.get("join_date"))
            leave_dt = _as_date(p.get("leave_date"))
            for day_num in range(1, last_day + 1):
                d = date(year, month, day_num)
                if join_dt is not None and d < join_dt:
                    continue
                if leave_dt is not None and d > leave_dt:
                    continue
                stxt = office_default_shift_for_day(emp, d, office_cfg=office_cfg)
                merged_map[(emp, d.isoformat())] = (stxt, 0.0 if is_leave_text(stxt) else shift_hours(stxt))

    # Overlay Google Sheet cells (for Shops: baseline for unscheduled days like Dec 1-27;
    # for Office: preserves historical leave/half-day exceptions when overrides exist)
    if gs_rows:
        shop_lbl = shop_label(shop_code) or shop_code
        for gr in gs_rows:
            raw_nm = str(gr.get("name") or "").strip()
            iso = str(gr.get("date") or "").strip()[:10]
            rtxt = str(gr.get("roster") or "").strip()
            if not raw_nm or not iso or not rtxt:
                continue
            if raw_nm in {shop_lbl, shop_code, "Name"}:
                continue
            matched = _match_person(raw_nm, all_people, aliases)
            if matched is not None:
                key = matched["employee_no"]
                # Preserve exact Google Sheet name for this person so historical DAKA/pay matching stays identical
                if key not in name_by_key:
                    _ensure_key(key, raw_nm)
            else:
                key = f"__raw__:{raw_nm}"
                _ensure_key(key, raw_nm)
            if is_office_shop:
                if key.startswith("__raw__:") or is_leave_text(rtxt) or rtxt != merged_map.get((key, iso), ("", 0.0))[0]:
                    hrs = 0.0 if is_leave_text(rtxt) else shift_hours(rtxt)
                    merged_map[(key, iso)] = (rtxt, hrs)
            else:
                hrs = 0.0 if is_leave_text(rtxt) else shift_hours(rtxt)
                merged_map[(key, iso)] = (rtxt, hrs)

    # 3. Ensure all active home staff for `shop_code` are present, then overlay `roster.db` cells on top!
    for p in all_people:
        if p.get("home_shop") == shop_code:
            if is_office_shop and not _is_attendance_office_staff(p):
                continue
            emp = p["employee_no"]
            disp = _office_roster_label(p) if is_office_shop else p["roster_name"]
            _ensure_key(emp, disp)

    for (emp, iso), (ctxt, hrs) in db_cells.items():
        _ensure_key(emp, db_names.get(emp, emp))
        merged_map[(emp, iso)] = (ctxt, hrs)

    xlsx_bytes = _render_workbook_from_cell_map(info, shop_code, ordered_keys, name_by_key, merged_map)
    today_cells = [
        {
            "shop": shop_code,
            "name": name_by_key.get(key, key),
            "date": iso,
            "roster": ctxt,
        }
        for (key, iso), (ctxt, _hrs) in sorted(merged_map.items())
        if ctxt
    ]
    return xlsx_bytes, today_cells, True


def publish_to_roster_inbox(info, shop_codes, *, dest_root=None, staff_list=None):
    """Write GrainHR-compatible shop roster workbooks directly to roster_inbox/<shop>/<pattern>.xlsx."""
    roots = roster_copy_dirs()
    root = Path(dest_root) if dest_root else (roots[0] if roots else None)
    if root is None:
        raise ValueError("尚未設定 roster_inbox 路徑（company.toml [paths].roster_copies）。")
    root.mkdir(parents=True, exist_ok=True)

    shifts = load_month_shifts(info["year"], info["month"])
    patterns = {shop: pattern for _folder, pattern, shop in roster_sources()}
    written = []
    for code in shop_codes:
        pattern = patterns.get(code)
        if not pattern:
            continue
        file_name = pattern.format(year=info["year"], mon=info["month_token"]) + ".xlsx"
        target_dir = root / code
        target_dir.mkdir(parents=True, exist_ok=True)
        target_path = target_dir / file_name
        payload = build_shop_workbook_bytes(info, code, shifts, staff_list=staff_list)
        tmp = target_path.with_suffix(".tmp.xlsx")
        tmp.write_bytes(payload)
        tmp.replace(target_path)
        written.append(target_path)

    stamp = root / "_copied_at.txt"
    stamp.write_text(f"GrainHR 排班發佈：{datetime.now():%Y-%m-%d %H:%M}\n", encoding="utf-8")
    return written


def format_whatsapp_shop_week(shop_code, week_dates, shifts, *, balances=None, rules_by_shop=None):
    """Format a crisp copy-paste WhatsApp roster message for one shop's week (staff-safe: weekly hours only, no private OT/holiday balances)."""
    label = shop_label(shop_code) or shop_code
    valid_dates = [d for d in week_dates if d is not None]
    if not valid_dates:
        return ""
    valid_isos = {d.isoformat() for d in valid_dates}
    header = f"📅【{label} 更表】{valid_dates[0].month}/{valid_dates[0].day} – {valid_dates[-1].month}/{valid_dates[-1].day}"
    lines = [header, ""]
    by_date = {}
    hrs_by_emp = {}
    name_by_emp = {}
    for row in shifts:
        wd = row["work_date"]
        if wd not in valid_isos:
            continue
        emp = row["employee_no"]
        shop = row.get("shop_code") or ""
        split_shop = row.get("split_shop") or ""
        txt = str(row.get("shift_text") or "").strip()
        if not txt or is_leave_text(txt):
            continue
        name = row.get("roster_name") or emp
        name_by_emp[emp] = name
        legs = parse_shift_legs(row)
        day_h_tot = round(
            effective_shift_hours(txt, shop_code=shop or shop_code, split_end=row.get("split_end") or "", rules_by_shop=rules_by_shop),
            2,
        )
        day_h_str = f" ({int(day_h_tot)}h)" if day_h_tot == int(day_h_tot) else f" ({day_h_tot:g}h)"
        if len(legs) >= 2:
            if any(ls == shop_code for ls, _, _ in legs):
                chain = " → ".join(
                    f"{(shop_label(ls) or short_shop_token(ls)).replace('零售', '').replace('生產', '')} {la}-{lb}"
                    for ls, la, lb in legs
                )
                by_date.setdefault(wd, []).append(f"  • {name}：{chain}{day_h_str if day_h_tot > 0 else ''}")
                if shop == shop_code:
                    hrs_by_emp[emp] = round(hrs_by_emp.get(emp, 0.0) + day_h_tot, 2)
                else:
                    hrs_here = sum(shift_hours(f"{la}-{lb}") for ls, la, lb in legs if ls == shop_code and la and lb)
                    hrs_by_emp[emp] = round(hrs_by_emp.get(emp, 0.0) + hrs_here, 2)
        elif shop == shop_code:
            by_date.setdefault(wd, []).append(f"  • {name}：{txt}{day_h_str if day_h_tot > 0 else ''}")
            hrs_by_emp[emp] = round(hrs_by_emp.get(emp, 0.0) + day_h_tot, 2)

    for d in valid_dates:
        wd_zh = _WEEKDAYS_ZH[d.weekday()]
        entries = by_date.get(d.isoformat(), [])
        lines.append(f"▪️ {d.month}/{d.day}（{wd_zh}）— {len(entries)} 人")
        if entries:
            lines.extend(entries)
        else:
            lines.append("  （暫未排班）")
    if hrs_by_emp:
        lines.append("")
        lines.append("⏱️ 本週總時數：")
        for emp, h in sorted(hrs_by_emp.items(), key=lambda kv: name_by_emp.get(kv[0], kv[0])):
            nm = name_by_emp.get(emp, emp)
            h_txt = f"{int(h)}h" if h == int(h) else f"{h:g}h"
            lines.append(f"  • {nm}：{h_txt}")
    return "\n".join(lines)
