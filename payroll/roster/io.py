"""Bridge between GrainHR Roster Scheduler (roster.db), Google Sheets roster_inbox, and payroll Excel format.

Exported shop workbooks match the exact weekly-block layout expected by
payroll/attendance/attendance.py (datapro) and payroll/attendance/days.py.
"""

import calendar
from collections import Counter
from datetime import date, datetime, timedelta
from io import BytesIO
from pathlib import Path
import re

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
import pandas as pd

from payroll.attendance.rosters import locate_roster, roster_copy_dirs
from payroll.core.config import home as payroll_home
from payroll.core.config import roster_sources
from payroll.core.names import match_roster_name
from payroll.core.settings import code_for_shop, locations, name_aliases, shop_label
from payroll.roster.store import (
    bulk_upsert_shifts,
    is_leave_text,
    load_month_shifts,
    month_weeks,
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
    months = _recent_months(year, month, lookback)
    stamps = []
    paths = []
    for idx, (y, m) in enumerate(months):
        p = base / f"{y:04d}_{m:02d}" / "_system" / "daily_facts.xlsx"
        weight = max(1, lookback - idx)
        try:
            st = p.stat()
            stamps.append((str(p), st.st_mtime_ns, st.st_size))
            paths.append((p, weight))
        except OSError:
            stamps.append((str(p), 0, 0))
    cache_key = (str(base), year, month, lookback)
    cached = _HISTORY_CACHE.get(cache_key)
    if cached and cached["stamps"] == stamps:
        return cached["counts"]

    counts = {}
    for p, weight in paths:
        try:
            df = pd.read_excel(p, engine="openpyxl")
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

    _HISTORY_CACHE[cache_key] = {"stamps": stamps, "counts": counts}
    return counts


def active_staff_roster(staff_df=None, *, ref_year=None, ref_month=None, lookback_months=3, week_start=None):
    """Return active staff list for the target week (staff with a future `leave_date >= week_start`
    are KEPT until their last working day; staff who already left before `week_start` are excluded)."""
    if staff_df is None:
        staff_df = load_staff()
    as_of = week_start if isinstance(week_start, date) else date.today()
    people = []
    seen = set()
    for _, rec in staff_df.iterrows():
        emp = _text(rec.get("employee_no"))
        if not emp or emp in seen:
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
                "leave_date": leave_dt.isoformat() if leave_dt else "",
                "department": dept,
                "position": pos,
            }
        )

    # Refine each active retail/production staff's usual shop using actual last 3 months of shifts
    today = date.today()
    y = int(ref_year or today.year)
    m = int(ref_month or today.month)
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

    people.sort(key=lambda p: (p["pool"], p["home_shop"], p["is_pt"], p["employee_no"]))
    return people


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
    # Mid-day split shift e.g. '09:45-13:00/TW-21:45' or '08:45-15:15/wc -20:45'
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
        if len(legs) >= 3:
            segs = [shift_text]
            for l_shop, _ls, le in legs[1:]:
                tok = short_shop_token(l_shop)
                segs.append(f"{tok}-{le}" if le else tok)
            return "/".join(segs), shift_hours(shift_text, split_end)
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
        # Week shop header row (triggers datapro() week split!)
        ws.cell(row_cursor, 1, label).font = bold
        ws.cell(row_cursor, 2, f"第 {w_idx + 1} 週")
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
        if len(legs) >= 3:
            s1, st1, _e1 = legs[0]
            s2, st2, e2 = legs[1]
            s3, st3, e3 = legs[2]
            s1_lbl = (shop_label(s1) or short_shop_token(s1)).replace("零售", "").replace("生產", "")
            s2_lbl = (shop_label(s2) or short_shop_token(s2)).replace("零售", "").replace("生產", "")
            s3_lbl = (shop_label(s3) or short_shop_token(s3)).replace("零售", "").replace("生產", "")
            full_span = f"{st1}-{e3}" if (st1 and e3) else txt
            leg2_span = f"{st2}-{e2}" if (st2 and e2) else e2
            if shop_code == s1 and s3 == s1:
                by_date.setdefault(wd, []).append(f"  • {name}：{full_span}（中途{s2_lbl} {leg2_span}）")
                hrs_by_emp[emp] = round(hrs_by_emp.get(emp, 0.0) + shift_hours(txt, row.get("split_end") or ""), 2)
            elif shop_code == s2 and s3 == s1:
                by_date.setdefault(wd, []).append(f"  • {name}：{leg2_span}（前後{s1_lbl} {full_span}）")
                if st2 and e2:
                    hrs_by_emp[emp] = round(hrs_by_emp.get(emp, 0.0) + shift_hours(f"{st2}-{e2}"), 2)
            elif any(ls == shop_code for ls, _, _ in legs):
                chain = " → ".join(
                    f"{(shop_label(ls) or short_shop_token(ls)).replace('零售', '').replace('生產', '')} {la}-{lb}"
                    for ls, la, lb in legs
                )
                by_date.setdefault(wd, []).append(f"  • {name}：{chain}")
                hrs_here = sum(shift_hours(f"{la}-{lb}") for ls, la, lb in legs if ls == shop_code and la and lb)
                hrs_by_emp[emp] = round(hrs_by_emp.get(emp, 0.0) + hrs_here, 2)
        elif shop == shop_code:
            if split_shop:
                end_part = row.get("split_end") or ""
                m = _SHIFT_RE.search(txt)
                start_at_second = m.group(1).split("-")[1].strip() if m else ""
                leg2 = f"{start_at_second}-{end_part}" if (start_at_second and end_part) else end_part
                s2_lbl = (shop_label(split_shop) or short_shop_token(split_shop)).replace("零售", "").replace("生產", "")
                tag = f" → {s2_lbl} {leg2}" if leg2 else f" → {s2_lbl}"
            else:
                tag = ""
            by_date.setdefault(wd, []).append(f"  • {name}：{txt}{tag}")
            hrs_by_emp[emp] = round(hrs_by_emp.get(emp, 0.0) + shift_hours(txt, row.get("split_end") or ""), 2)
        elif split_shop == shop_code:
            # Mid-day transfer arriving at this shop
            end_part = row.get("split_end") or ""
            m = _SHIFT_RE.search(txt)
            start_at_second = m.group(1).split("-")[1].strip() if m else ""
            span = f"{start_at_second}-{end_part}" if (start_at_second and end_part) else (end_part or txt)
            s1_lbl = (shop_label(shop) or short_shop_token(shop)).replace("零售", "").replace("生產", "")
            by_date.setdefault(wd, []).append(f"  • {name}：{span}（先{s1_lbl} {txt}）")
            if start_at_second and end_part:
                hrs_by_emp[emp] = round(hrs_by_emp.get(emp, 0.0) + shift_hours(f"{start_at_second}-{end_part}"), 2)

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
