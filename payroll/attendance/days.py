"""One line per person per date, using every roster and DAKA as the ground truth."""

import re
from collections import Counter
from datetime import date
from pathlib import Path

import pandas as pd

SHIFT = re.compile(r"\d{1,2}:\d{2}\s*-\s*\d{1,2}:\d{2}")
_SPLIT_END_TIME = re.compile(r"-\s*(\d{1,2}:\d{2})")
LEAVES = (
    ("無薪", "unpaid"),
    ("生日", "birthday"),
    ("病假", "sick"),
    ("年假", "annual"),
    ("休假", "rest"),
)
LEAVE_LABEL = {
    "unpaid": "無薪假",
    "birthday": "生日假",
    "sick": "病假",
    "annual": "年假",
    "rest": "休假",
}


def empty_summary():
    return {
        "roster_days": "",
        "days_worked": 0,
        "missing_days": 0,
        "missing_dates": "",
        "late_mins": 0,
        "late_dates": "",
        "early_mins": 0,
        "early_dates": "",
        "ot_hours": 0.0,
        "wrong_days": 0,
        "wrong_dates": "",
        "day_off_dates": "",
        "leave_text": "",
        "annual_dates": "",
        "sick_dates": "",
        "unpaid_dates": "",
        "birthday_dates": "",
        "rest_days": 0,
        "annual_days": 0,
        "sick_days": 0,
        "unpaid_days": 0,
        "birthday_days": 0,
        "rest_dates": "",
        "two_shift_dates": "",
        "no_shift_dates": "",
        "not_in_daka": False,
        "shops": "",
        "late_text": "",
        "early_text": "",
        "ot_dates": [],
        "absent_dates": "",
        "cctv_dates": "",
        "cctv_out_dates": "",
        "roster_only": "",
    }


_ISO_DAY = re.compile(r"\d{4}-\d{2}-\d{2}( 00:00:00)?")


def _date(value):
    if isinstance(value, str) and _ISO_DAY.fullmatch(value):
        return value[:10]
    try:
        if isinstance(value, date):
            return value.strftime("%Y-%m-%d")
        return pd.to_datetime(value).strftime("%Y-%m-%d")
    except Exception:
        return str(value)[:10]


def _day_label(iso):
    _year, month, day = iso.split("-")
    return f"{int(day)}/{int(month)}"


def _text(value):
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except TypeError:
        pass
    text = str(value).strip()
    return "" if text.lower() == "nan" else text


def _num(value):
    text = _text(value)
    if not text:
        return 0
    try:
        return float(text)
    except ValueError:
        return 0


def classify(roster):
    text = _text(roster)
    if not text:
        return "blank", ""
    if SHIFT.search(text):
        return "shift", text
    for word, kind in LEAVES:
        if word in text:
            return "leave", kind
    return "marker", text


def shop_code(shop):
    from payroll.core.settings import code_for_shop

    return code_for_shop(_text(shop))


def _place_ok(punch_code, codes):
    """A punch at a paired building still counts as the roster shop."""
    from payroll.core.settings import shares_site

    if not punch_code:
        return True
    if punch_code in codes:
        return True
    return any(shares_site(punch_code, code) for code in codes)


def _shift_span(roster):
    """Overall (start_text, end_text) across single-leg or multi-leg split shifts.

    Handles '07:00-11:30 / TW 11:30-16:30', '07:00-11:30/TW-16:30', and
    '11:15-14:00 / JD 14:00-15:30 / HKU 15:30-20:45'.
    """
    text = _text(roster)
    matches = list(SHIFT.finditer(text))
    if not matches:
        return None, None
    start_text = matches[0].group(0).split("-", 1)[0].strip()
    end_matches = list(_SPLIT_END_TIME.finditer(text))
    end_text = end_matches[-1].group(1).strip() if end_matches else matches[-1].group(0).split("-", 1)[1].strip()
    return start_text, end_text


def _departure(roster, clock_out):
    """Early minutes, overtime, and whether the clock-out is too early to trust.

    Used when the morning clock-in is missing but there is still a clock-out.
    """
    start_text, end_text = _shift_span(roster)
    if not start_text or not end_text:
        return 0, 0.0, False
    start = _minutes(start_text)
    end = _minutes(end_text)
    left = _minutes(clock_out)
    if start is None or end is None or left is None:
        return 0, 0.0, False
    if end <= start:
        end += 24 * 60
        if left <= start:
            left += 24 * 60
    if left < end:
        gap = end - left
        if gap <= 60:
            return gap, 0.0, False
        return 0, 0.0, True
    overtime = 0.0
    if left - end >= 30:
        overtime = ((left - end) // 30) / 2
    return 0, overtime, False


def _arrival_late(roster, clock_in):
    """Minutes after the roster start. A missing clock-out does not hide this."""
    start_text, _end_text = _shift_span(roster)
    if not start_text:
        return 0
    start = _minutes(start_text)
    arrived = _minutes(clock_in)
    if start is None or arrived is None:
        return 0
    return max(0, arrived - start)


def _metrics(roster, clock_in, clock_out):
    """Same lateness and overtime steps as the attendance check, using DAKA times."""
    start_text, end_text = _shift_span(roster)
    if not start_text or not end_text:
        return 0, 0, 0.0, False
    start = _minutes(start_text)
    end = _minutes(end_text)
    arrived = _minutes(clock_in)
    left = _minutes(clock_out)
    if start is None or end is None or arrived is None or left is None:
        return 0, 0, 0.0, False
    if end <= start:
        end += 24 * 60
        if left <= start:
            left += 24 * 60
    late = max(0, arrived - start)
    early = 0
    left_very_early = False
    if left < end:
        # Staff who swapped to an earlier full shift (started 30m-6h early and worked
        # at least the full scheduled duration) did not leave early.
        early_swap = 30 <= (start - arrived) <= 360 and (left - arrived) >= (end - start)
        if not early_swap:
            gap = end - left
            if gap <= 60:
                early = gap
            else:
                left_very_early = True
    overtime = 0.0
    if left >= end and left - end >= 30:
        overtime = ((left - end) // 30) / 2
    return late, early, overtime, left_very_early


FIT_MINUTES = 60


def roster_fit_clocks(roster, clocks, clock_in, clock_out):
    """The first and last punch of the day count as clock-in and clock-out when their
    times fit the roster, whichever button was pressed. Lunch punches stay ignored.

    A first punch far after the roster start is still a forgotten clock-in.
    """
    times = sorted(
        (minutes, clock)
        for minutes, clock in ((_minutes(clock), clock) for _kind, clock in clocks or [])
        if minutes is not None
    )
    start_text, end_text = _shift_span(roster)
    if len(times) < 2 or not start_text or not end_text:
        return clock_in, clock_out
    start, end = _minutes(start_text), _minutes(end_text)
    if start is None or end is None or end <= start:
        return clock_in, clock_out
    first, last = times[0], times[-1]
    arrived, left = _minutes(clock_in), _minutes(clock_out)
    if first[0] <= start + FIT_MINUTES and (arrived is None or first[0] < arrived):
        clock_in = first[1]
    if last[0] >= end - FIT_MINUTES and (left is None or last[0] > left):
        clock_out = last[1]
    return clock_in, clock_out


def memo_source(roster, clock_in, clock_out):
    """Why this day is in the OT memo. Blank when the day did not add hours."""
    _late, early, overtime, _left_very_early = _metrics(roster, clock_in, clock_out)
    parts = []
    if overtime:
        parts.append(f"加班 {_hour_label(overtime)}")
    if early:
        hours = ((int(early) + 29) // 30) * 0.5
        if hours:
            parts.append(f"已補 {_hour_label(hours)}")
    return "、".join(parts)


def _hour_label(hours):
    text = f"{float(hours):.1f}"
    return text[:-2] if text.endswith(".0") else text


def half_hour_units(clock_in, clock_out):
    """Hours from one clock-in to the matching clock-out, in steps of 0.5.

    07:00-16:30 is 9.5. A gap of 15 minutes or more rounds up to the next half hour.
    """
    start = _minutes(clock_in)
    end = _minutes(clock_out)
    if start is None or end is None:
        return None
    if end < start:
        end += 24 * 60
    if end == start:
        return None
    return ((end - start + 15) // 30) / 2


def scheduled_hours(roster_cell, overtime=0, early_minutes=0):
    """Roster length, plus overtime, minus early leave. An early clock-in does not add time.

    Overtime is already in half hours. Early leave is in minutes and is taken off
    in the same half-hour steps shown as 已補.
    """
    matches = list(SHIFT.finditer(_text(roster_cell)))
    if len(matches) == 1:
        s_t, e_t = _shift_span(roster_cell)
        s_m = _minutes(s_t) if s_t else None
        e_m = _minutes(e_t) if e_t else None
        if s_m is not None and e_m is not None and e_m != s_m:
            if e_m < s_m:
                e_m += 24 * 60
            total_mins = e_m - s_m
            found = True
        else:
            total_mins = 0
            found = False
    else:
        total_mins = 0
        found = False
        for match in matches:
            start_s, end_s = [part.strip() for part in match.group(0).split("-")]
            s_m = _minutes(start_s)
            e_m = _minutes(end_s)
            if s_m is None or e_m is None or e_m == s_m:
                continue
            if e_m < s_m:
                e_m += 24 * 60
            total_mins += (e_m - s_m)
            found = True
    if not found or total_mins <= 0:
        return ""
    total = ((total_mins + 15) // 30) / 2
    try:
        extra = float(overtime or 0)
    except (TypeError, ValueError):
        extra = 0.0
    try:
        early = int(float(early_minutes or 0))
    except (TypeError, ValueError):
        early = 0
    deduct = ((early + 29) // 30) * 0.5 if early > 0 else 0
    worked = total + extra - deduct
    if worked <= 0:
        return ""
    return _hour_label(worked)


def day_hours(roster_cell, overtime=0, early_minutes=0, clock_in="", clock_out="", status=""):
    """Roster length plus overtime minus early leave.

    A rest day has no roster length. A punch on that day is counted from the
    clock-in to the clock-out.
    """
    if "休息日有打卡" in _text(status):
        amount = half_hour_units(clock_in, clock_out)
        return _hour_label(amount) if amount else ""
    if "缺卡" in _text(status) or not _text(clock_in) or not _text(clock_out):
        return ""
    return scheduled_hours(roster_cell, overtime, early_minutes)


def _minutes(value):
    text = _text(value).replace("：", ":")
    found = re.search(r"(\d{1,2}):(\d{2})", text)
    if not found:
        return None
    return int(found.group(1)) * 60 + int(found.group(2))


def _join(dates):
    return "、".join(dates)


def _distinct_punch_count(clocks):
    """Count distinct punch times ignoring 上班/下班 labels (collapses double-taps <= 10 min)."""
    pts = sorted(m for m in (_minutes(t) for _kind, t in (clocks or [])) if m is not None)
    clean = []
    for m in pts:
        if clean and (m - clean[-1]) <= 10:
            continue
        clean.append(m)
    return len(clean)


def _real_early_leave(roster, clock_out, clocks):
    """After a lunch pair (4+ distinct punches or 2+ 下班 punches), leaving 61-240 min early is a real early leave."""
    if not clocks:
        return 0
    has_lunch_pair = (
        _distinct_punch_count(clocks) >= 4
        or sum(1 for kind, _time in clocks if kind in {"下班", "out"}) >= 2
    )
    if not has_lunch_pair:
        return 0
    start_text, end_text = _shift_span(roster)
    if not start_text or not end_text:
        return 0
    start = _minutes(start_text)
    end = _minutes(end_text)
    left = _minutes(clock_out)
    if start is None or end is None or left is None:
        return 0
    if end <= start:
        end += 24 * 60
        if left <= start:
            left += 24 * 60
    gap = end - left
    return gap if 60 < gap <= 240 else 0


def _half_day_rest(roster):
    """A single half-day shift (<= 5 hours, e.g. 07:00-11:45) means the other half of the day is off."""
    text = _text(roster)
    if any(word in text for word, _kind in LEAVES):
        return ""
    start_text, end_text = _shift_span(text)
    if not start_text or not end_text:
        return ""
    start = _minutes(start_text)
    end = _minutes(end_text)
    if start is None or end is None:
        return ""
    if end <= start:
        end += 24 * 60
    if not (0 < end - start <= 300):
        return ""
    return "(AM)" if start >= 11 * 60 + 30 else "(PM)"


def _leave_when(label, roster):
    """12/11, or 12/11(AM) / 12/11(PM) when the roster marks half a day."""
    text = _text(roster)
    if re.search(r"上午|\bAM\b", text, re.I):
        return f"{label}(AM)"
    if re.search(r"下午|\bPM\b", text, re.I):
        return f"{label}(PM)"
    return label


def _shift_clock(roster, which):
    start_text, end_text = _shift_span(roster)
    if not start_text or not end_text:
        return ""
    return start_text if which == "start" else end_text


def _shift_start(row):
    return _minutes(_shift_clock(row.get("roster"), "start")) or 24 * 60


def _split_metrics(morning, afternoon, clock_in, clock_out):
    """Late against the morning start. Early leave and overtime against the afternoon end."""
    morning_end = _shift_clock(morning.get("roster"), "end")
    afternoon_start = _shift_clock(afternoon.get("roster"), "start")
    late, _early, _overtime, _very = _metrics(morning.get("roster"), clock_in, morning_end)
    _late, early, overtime, left_very_early = _metrics(afternoon.get("roster"), afternoon_start, clock_out)
    return late, early, overtime, left_very_early


def _open_shift(iso, name, assume_until):
    """A roster day that has not finished, so early pay can count the shift."""
    if not assume_until or name not in assume_until:
        return False
    last = assume_until[name]
    last_iso = last.isoformat() if hasattr(last, "isoformat") else str(last)[:10]
    return date.today().isoformat() <= str(iso)[:10] <= last_iso


_PT_SUFFIX = re.compile(r"\s*[\(（]\s*PT\s*[\)）]\s*$", re.I)


def _strip_pt_suffix(name):
    return _PT_SUFFIX.sub("", _text(name)).strip()


_ALIAS_CACHE = {"key": None, "value": None}


def _alias_lookup():
    """Load alias, pay-table canonical name, and active staff name/nickname indexes."""
    from payroll.core.aliases import LEFT
    from payroll.core.config import home
    from payroll.core.names import chinese
    from payroll.core.settings import load as load_settings
    from payroll.core.settings import name_aliases
    from payroll.staff.staff import pay_table_path

    cfg = load_settings()
    cfg_path = str(cfg.get("_path") or "")
    try:
        cfg_stat = Path(cfg_path).stat() if cfg_path else None
        cfg_stamp = (cfg_stat.st_mtime_ns, cfg_stat.st_size) if cfg_stat else None
    except OSError:
        cfg_stamp = None

    table_paths = {}
    table_stamps = []
    for book in ("bg", "md", "admin"):
        try:
            path = pay_table_path(book)
            table_paths[book] = path
            if path.exists():
                st = path.stat()
                table_stamps.append((book, str(path), st.st_mtime_ns, st.st_size))
        except Exception:
            continue

    staff_rev = None
    try:
        from payroll.staff.store import revision
        staff_rev = revision()
    except Exception:
        pass

    cache_key = (cfg_path, cfg_stamp, str(home()), tuple(table_stamps), staff_rev)
    if _ALIAS_CACHE["key"] == cache_key and _ALIAS_CACHE["value"] is not None:
        return _ALIAS_CACHE["value"]

    aliases = {
        _text(k): _text(v)
        for k, v in (name_aliases() or {}).items()
        if _text(k) and _text(v) and _text(v) != LEFT
    }
    emp_to_roster = {}
    canonical_rosters = set()
    try:
        from payroll.core.excel_io import read_table

        for book, path in table_paths.items():
            if not path.exists():
                continue
            tbl = read_table(path, dtype={"employee_no": str, "roster_name": str})
            if tbl is None or not len(tbl):
                continue
            if "employee_no" in tbl.columns and "roster_name" in tbl.columns:
                for _, rec in tbl.iterrows():
                    emp = _text(rec.get("employee_no"))
                    rname = _text(rec.get("roster_name"))
                    if emp and rname:
                        emp_to_roster[emp] = rname
                        canonical_rosters.add(rname)
    except (Exception, SystemExit):
        pass

    zh_to_emps = {}
    hint_to_emps = {}
    emp_to_zh = {}
    try:
        from payroll.staff.staff import load_staff

        staff = load_staff()
        if staff is not None and len(staff):
            active = staff[staff["status"].astype(str) != "已離職"] if "status" in staff.columns else staff
            for rec in active.to_dict("records"):
                emp = _text(rec.get("employee_no"))
                if not emp:
                    continue
                zh = chinese(_text(rec.get("name_zh")))
                hint = _text(rec.get("roster_hint")).lower()
                if zh:
                    emp_to_zh[emp] = zh
                    zh_to_emps.setdefault(zh, set()).add(emp)
                if hint:
                    hint_to_emps.setdefault(hint, set()).add(emp)
    except (Exception, SystemExit):
        pass

    result = (aliases, emp_to_roster, canonical_rosters, zh_to_emps, hint_to_emps, emp_to_zh)
    _ALIAS_CACHE["key"] = cache_key
    _ALIAS_CACHE["value"] = result
    return result


def canonical_name_map(raw_names, daka_names=None):
    """Map cross-shop nickname/alias roster spellings onto each employee's canonical name.

    When production/retail staff cover another shop, that shop's roster often lists
    their nickname or Chinese-only name. Resolves explicit [name_aliases] (both direct
    names and employee_no targets), unambiguous active staff Chinese names, and
    unambiguous active staff nicknames (roster_hint).
    """
    raw_set = {_text(v) for v in (raw_names or ()) if _text(v)}
    if not raw_set:
        return {}
    daka_set = {_text(v) for v in (daka_names or ()) if _text(v)}
    known_set = raw_set | daka_set

    from payroll.core.names import chinese

    aliases, emp_to_roster, canonical_rosters, zh_to_emps, hint_to_emps, emp_to_zh = _alias_lookup()

    known_by_zh = {}
    for rn in sorted(known_set):
        cz = chinese(rn)
        if cz:
            known_by_zh.setdefault(cz, []).append(rn)

    def _pick_hit(hits, preferred=""):
        if preferred and preferred in hits:
            return preferred
        if daka_set:
            in_daka = [h for h in hits if h in daka_set]
            if len(in_daka) == 1:
                return in_daka[0]
        if len(hits) == 1:
            return hits[0]
        canon = [h for h in hits if h in canonical_rosters]
        if len(canon) == 1:
            return canon[0]
        return max(hits, key=len) if hits else ""

    def _target_for_emp(emp):
        cand = emp_to_roster.get(emp, "")
        if cand and cand in known_set:
            return cand
        cz = emp_to_zh.get(emp, "")
        if cz:
            hits = known_by_zh.get(cz, [])
            if hits:
                return _pick_hit(hits, preferred=cand)
        return cand or ""

    def _can_fold(source, target):
        if not target or target == source:
            return False
        if daka_set and source in daka_set and target not in daka_set and target not in canonical_rosters:
            return False
        return True

    fold = {}
    for name in sorted(raw_set):
        if name in canonical_rosters:
            continue
        # 1. Explicit alias in company.toml [name_aliases]
        if name in aliases:
            target = aliases[name]
            resolved = _target_for_emp(target)
            if resolved and resolved in known_set and _can_fold(name, resolved):
                fold[name] = resolved
                continue
            if target in known_set and _can_fold(name, target):
                fold[name] = target
                continue
            if resolved and not daka_set and _can_fold(name, resolved):
                fold[name] = resolved
                continue
        # 2. Unambiguous Chinese name match to a canonical/DAKA name in this month/day
        cz = chinese(name)
        if cz and len(zh_to_emps.get(cz, ())) == 1:
            emp = next(iter(zh_to_emps[cz]))
            resolved = _target_for_emp(emp)
            if resolved and resolved in known_set and _can_fold(name, resolved):
                fold[name] = resolved
                continue
        # 3. Unambiguous nickname (roster_hint) match to a canonical/DAKA name in this month/day
        low = _strip_pt_suffix(name).lower()
        if low and low in hint_to_emps and len(hint_to_emps[low]) == 1:
            emp = next(iter(hint_to_emps[low]))
            resolved = _target_for_emp(emp)
            if resolved and resolved in known_set and _can_fold(name, resolved):
                fold[name] = resolved
                continue

    return fold


def fold_roster_aliases(facts, daka_names=None):
    """Fold cross-shop nickname/alias roster rows onto the employee's canonical roster name.

    Also restores shift text from roster_shown when an aliased cross-shop row had its
    roster blanked by attendance.py before the nickname was resolved.
    """
    if facts is None or len(facts) == 0 or "name" not in facts.columns:
        return facts
    raw_names = {_text(v) for v in facts["name"] if _text(v)}
    fold = canonical_name_map(raw_names, daka_names=daka_names)
    if not fold:
        return facts
    out = facts.copy()
    orig_names = out["name"].map(_text)
    out["name"] = orig_names.map(lambda v: fold.get(v, v))
    if "roster" in out.columns and "roster_shown" in out.columns:
        daka_set = {_text(v) for v in (daka_names or ()) if _text(v)}
        healed = []
        for orig, canon, roster_val, shown_val in zip(
            orig_names, out["name"], out["roster"], out["roster_shown"],
        ):
            if (
                orig in fold
                and not _text(roster_val)
                and _text(shown_val)
                and (not daka_set or canon in daka_set)
            ):
                healed.append(shown_val)
            else:
                healed.append(roster_val)
        out["roster"] = healed
    return out


_fold_roster_aliases = fold_roster_aliases


def merge_days(facts, punches, assume_until=None):
    """Return a summary per roster name, and one evidence row per person per date.

    assume_until maps a roster name to a last working day. From today through
    that day, a shift with no complete punch counts as worked.
    """
    if facts is None or len(facts) == 0:
        return {}, pd.DataFrame()
    from payroll.attendance.daka import daka_names, format_clocks, lunch_span, punch_for
    from payroll.core.labels import STATUS, punch_label
    from payroll.core.money import CCTV_LATE_MINUTES

    names_in_daka = daka_names(punches)
    facts = fold_roster_aliases(facts, daka_names=names_in_daka)
    grouped = {}
    for _, row in facts.iterrows():
        name = _text(row.get("name"))
        if not name:
            continue
        grouped.setdefault((name, _date(row.get("date"))), []).append(row)

    people = {}
    evidence = []
    import datetime as _dt
    today_iso = _dt.date.today().isoformat()
    for (name, date), rows in sorted(grouped.items()):
        person = people.setdefault(name, _fresh())
        punch = punch_for(punches, name, date)
        clock_in, clock_out = punch["in"], punch["out"]
        in_place = punch.get("in_place") or punch.get("place") or ""
        out_place = punch.get("out_place") or ""
        in_code = punch.get("in_code") or punch.get("code") or ""
        out_code = punch.get("out_code") or ""
        has_in, has_out = bool(clock_in), bool(clock_out)
        label = _day_label(date)
        described = []
        shifts = []
        leaves = []
        for row in rows:
            kind, detail = classify(row.get("roster"))
            shop = _text(row.get("shop"))
            described.append(f"{shop}: {_text(row.get('roster')) or '空白'}")
            if kind == "shift":
                shifts.append(row)
                person["assigned"][shop] += 1
                if str(date)[:10] < today_iso:
                    person["past_shifts"][shop] += 1
            elif kind == "leave":
                leaves.append((row, detail))
                person["assigned"][shop] += 1
        if has_in or has_out:
            for row in shifts:
                shop = _text(row.get("shop"))
                if shop:
                    person["punched_shops"].add(shop)
        two_shifts = len(shifts) >= 2
        jumped = False
        morning = afternoon = None
        if two_shifts:
            ordered = sorted(shifts, key=_shift_start)
            morning, afternoon = ordered[0], ordered[-1]
            morning_code = shop_code(morning.get("shop"))
            afternoon_code = shop_code(afternoon.get("shop"))
            jumped = bool(
                in_code and out_code and in_code != out_code
                and in_code == morning_code and out_code == afternoon_code
            )
            if not jumped:
                person["two_shift"].append(label)
                matched = [
                    row for row in shifts
                    if shop_code(row.get("shop")) in {in_code, punch.get("code")} and (in_code or punch.get("code"))
                ]
                chosen = matched[0] if matched else shifts[0]
            else:
                chosen = morning
        elif shifts:
            chosen = shifts[0]
        elif leaves:
            chosen = leaves[0][0]
        else:
            chosen = rows[0]
        kind, detail = classify(chosen.get("roster"))
        chosen_shop = _text(chosen.get("shop"))
        roster_cell = _text(chosen.get("roster"))
        if jumped:
            chosen_shop = f"{_text(morning.get('shop'))}、{_text(afternoon.get('shop'))}"
            roster_cell = f"{_text(morning.get('roster'))} / {_text(afternoon.get('roster'))}"
        elif kind == "shift" and not two_shifts:
            fitted = roster_fit_clocks(chosen.get("roster"), punch.get("clocks"), clock_in, clock_out)
            if fitted != (clock_in, clock_out):
                clock_in, clock_out = fitted
                has_in, has_out = bool(clock_in), bool(clock_out)
                if has_in and has_out and chosen_shop:
                    person["punched_shops"].add(chosen_shop)
        late = early = overtime = 0
        leave_kind = ""
        cctv = False
        cctv_out = ""
        if name not in names_in_daka:
            person["not_in_daka"] = True
        if _open_shift(date, name, assume_until) and kind == "shift" and not (has_in and has_out):
            person["worked"] += 1
            person["worked_shops"][chosen_shop] += 1
            status = "先按更表"
        elif kind == "shift" and has_in and has_out:
            if jumped:
                late, early, overtime, left_very_early = _split_metrics(morning, afternoon, clock_in, clock_out)
            elif two_shifts and in_code and out_code and in_code != out_code:
                late, early, overtime, left_very_early = _split_metrics(morning, afternoon, clock_in, clock_out)
            else:
                late, early, overtime, left_very_early = _metrics(chosen.get("roster"), clock_in, clock_out)
            if left_very_early:
                real_early = _real_early_leave(
                    afternoon.get("roster") if jumped else chosen.get("roster"),
                    clock_out,
                    punch.get("clocks"),
                )
                if real_early:
                    early = real_early
                    left_very_early = False
            if left_very_early:
                if str(date)[:10] >= today_iso:
                    status = "在工作"
                else:
                    status = STATUS["missing clock-out"]
                    person["missing"].append(punch_label(label, "out"))
                    cctv_out = f"下班 {clock_out}"
            else:
                person["worked"] += 1
                person["worked_shops"][chosen_shop] += 1
                person["ot"] += overtime
                if overtime:
                    person["ot_dates"].append((label, overtime, clock_in, clock_out))
                bits = []
                if late:
                    bits.append(f"遲到 {int(late)} 分鐘")
                if early:
                    covered = ((int(early) + 29) // 30) * 0.5
                    bits.append(f"早退 {int(early)} 分鐘（已補 {_hour_label(covered)}）")
                elif overtime:
                    bits.append(f"加班 {_hour_label(overtime)}")
                status = "、".join(bits) if bits else STATUS["worked"]
            if late:
                person["late"] += late
                person["late_dates"].append(f"{label} {int(late)}分鐘")
            if early:
                person["early"] += early
                person["early_dates"].append(f"{label} {int(early)}分鐘")
            cctv = late >= CCTV_LATE_MINUTES
            shift_codes = {shop_code(row.get("shop")) for row in shifts} or {shop_code(chosen_shop)}
            mismatched = []
            if two_shifts and (in_code or out_code):
                if in_code and not _place_ok(in_code, shift_codes):
                    mismatched.append(label)
                if out_code and not _place_ok(out_code, shift_codes):
                    mismatched.append(label)
            else:
                chosen_code = shop_code(chosen_shop)
                punch_codes = [c for c in (in_code, out_code, punch.get("code") or "") if c]
                if punch_codes and chosen_code:
                    if not any(_place_ok(c, {chosen_code}) for c in punch_codes):
                        mismatched.append(label)
                elif int(_num(chosen.get("wrong_site"))):
                    mismatched.append(label)
            if mismatched and not jumped:
                person["wrong"].append(label)
                if "異地" not in status:
                    status = f"{status}、異地打卡" if status else "異地打卡"
        elif kind == "shift" and str(date)[:10] > today_iso:
            status = "未到"
        elif kind == "shift" and str(date)[:10] == today_iso and not has_in and not has_out:
            status = "未上班"
        elif kind == "shift" and not has_in and not has_out:
            status = STATUS["missing punch"]
            person["missing"].append(punch_label(label))
            person["absent_shifts"].append(label)
        elif kind == "shift" and not has_in:
            status = STATUS["missing clock-in"]
            person["missing"].append(punch_label(label, "in"))
            cctv = True
            if has_out:
                early, overtime, left_very_early = _departure(chosen.get("roster"), clock_out)
                if left_very_early:
                    if str(date)[:10] < today_iso:
                        cctv_out = f"下班 {clock_out}"
                        status = f"{status}、{STATUS['missing clock-out']}"
                elif early:
                    person["early"] += early
                    person["early_dates"].append(f"{label} {int(early)}分鐘")
                    status = f"{status}、早退 {int(early)} 分鐘"
                elif overtime:
                    person["ot"] += overtime
                    person["ot_dates"].append((label, overtime, "", clock_out))
                    status = f"{status}、加班 {_hour_label(overtime)}"
        elif kind == "shift" and not has_out:
            roster_for_late = chosen.get("roster")
            if two_shifts and morning is not None:
                roster_for_late = morning.get("roster")
            late = _arrival_late(roster_for_late, clock_in)
            if str(date)[:10] >= today_iso:
                status = "在工作"
            else:
                status = STATUS["missing clock-out"]
                person["missing"].append(punch_label(label, "out"))
            if late:
                person["late"] += late
                person["late_dates"].append(f"{label} {int(late)}分鐘")
                status = f"遲到 {int(late)} 分鐘、{status}"
            cctv = late >= CCTV_LATE_MINUTES
            cctv_out = STATUS["missing clock-out"]
        elif kind == "leave":
            source = next((item for item, kind in leaves if kind == detail), None)
            stamp = _leave_when(label, source.get("roster") if source is not None else "")
            half_leave = stamp != label
            if half_leave or (not has_in and not has_out):
                leave_kind = detail
                suffix = stamp[len(label):] if half_leave else ""
                status = f"{LEAVE_LABEL.get(detail, STATUS['leave'])}{suffix}"
                person[detail] += 0.5 if half_leave else 1
                if detail == "rest":
                    person["rest_dates"].append(stamp if half_leave else label)
                elif detail == "annual":
                    person["annual_dates"].append(stamp)
                elif detail == "sick":
                    person["sick_dates"].append(stamp)
                elif detail == "unpaid":
                    person["unpaid_dates"].append(stamp)
                elif detail == "birthday":
                    person["birthday_dates"].append(stamp)
                if half_leave and (has_in or has_out):
                    person["worked"] += 1
                    person["worked_shops"][chosen_shop] += 1
            else:
                status = STATUS["worked on day off"]
                person["worked"] += 1
                person["worked_shops"][chosen_shop] += 1
                person["day_off"].append(label)
        elif has_in or has_out:
            status = STATUS["punched with no shift"]
            person["no_shift"].append(label)
        else:
            status = STATUS["off"]
            planned = [
                (row, _text(row.get("roster_shown"))) for row in rows
                if name not in names_in_daka and classify(row.get("roster_shown"))[0] == "shift"
            ]
            if planned:
                status = STATUS["not in DAKA"]
                roster_cell = planned[0][1]
                described = [f"{_text(row.get('shop'))}: {cell}" for row, cell in planned]
        if kind == "shift" and not two_shifts and (has_in or has_out or _open_shift(date, name, assume_until)):
            half_off = _half_day_rest(chosen.get("roster"))
            if half_off:
                person["rest"] += 0.5
                person["rest_dates"].append(f"{label}{half_off}")
        if jumped:
            transfer = f"轉店（{_text(morning.get('shop'))}、{_text(afternoon.get('shop'))}）"
            status = f"{status}、{transfer}" if status else transfer
        elif two_shifts:
            status = f"{STATUS['two shifts']}；{status}"
        if cctv:
            person["cctv"].append(f"{label} {int(late)}分鐘" if late else f"{label} 上班缺卡")
        if cctv_out and str(date)[:10] >= today_iso:
            cctv_out = ""
        if cctv_out:
            person["cctv_out"].append(f"{label} {cctv_out}")
        clocks = punch.get("clocks") or []
        l_out, l_in, l_mins = lunch_span(clocks)
        evidence.append({
            "Name": name,
            "Date": date,
            "Rosters": "; ".join(described),
            "Chosen shop": chosen_shop,
            "Roster cell": roster_cell,
            "DAKA in": clock_in,
            "DAKA out": clock_out,
            "DAKA clocks": format_clocks(clocks),
            "DAKA count": len(clocks),
            "Lunch": f"{l_out}–{l_in}" if l_mins else "",
            "Lunch mins": int(l_mins) if l_mins else 0,
            "DAKA place": in_place if not out_place or out_place == in_place else f"{in_place} → {out_place}",
            "DAKA in place": in_place,
            "DAKA out place": out_place,
            "Status": status,
            "Late": int(late) if late else 0,
            "Early": int(early) if early else 0,
            "OT": overtime or 0,
            "Leave kind": leave_kind,
            "CCTV": 1 if cctv else 0,
            "CCTV out": 1 if cctv_out else 0,
        })
    summaries = {name: _finish(person) for name, person in people.items()}
    return summaries, pd.DataFrame(evidence)


def _fresh():
    return {
        "assigned": Counter(),
        "past_shifts": Counter(),
        "worked_shops": Counter(),
        "worked": 0,
        "missing": [],
        "late": 0,
        "late_dates": [],
        "early": 0,
        "early_dates": [],
        "ot": 0.0,
        "wrong": [],
        "day_off": [],
        "rest": 0,
        "annual": 0,
        "sick": 0,
        "unpaid": 0,
        "birthday": 0,
        "rest_dates": [],
        "annual_dates": [],
        "sick_dates": [],
        "unpaid_dates": [],
        "birthday_dates": [],
        "two_shift": [],
        "no_shift": [],
        "not_in_daka": False,
        "ot_dates": [],
        "absent_shifts": [],
        "cctv": [],
        "cctv_out": [],
        "punched_shops": set(),
    }


def _finish(person):
    assigned = [(shop, count) for shop, count in sorted(person["assigned"].items()) if count]
    roster_only = [
        (shop, count) for shop, count in assigned
        if shop not in person["punched_shops"] and person["past_shifts"].get(shop, 0) > 0
    ]
    leave_parts = []
    for kind, count in (
        ("rest", person["rest"]),
        ("annual", person["annual"]),
        ("sick", person["sick"]),
        ("unpaid", person["unpaid"]),
        ("birthday", person["birthday"]),
    ):
        if count:
            leave_parts.append(f"{LEAVE_LABEL[kind]} {count}")
    summary = empty_summary()
    summary.update({
        "roster_days": "、".join(f"{shop} {count}" for shop, count in assigned),
        "days_worked": person["worked"],
        "missing_days": len(person["missing"]),
        "missing_dates": _join(person["missing"]),
        "late_mins": person["late"],
        "late_dates": _join(person["late_dates"]),
        "late_text": _join(person["late_dates"]),
        "early_mins": person["early"],
        "early_dates": _join(person["early_dates"]),
        "early_text": _join(person["early_dates"]),
        "ot_hours": person["ot"],
        "ot_dates": list(person["ot_dates"]),
        "wrong_days": len(person["wrong"]),
        "wrong_dates": _join(person["wrong"]),
        "day_off_dates": _join(person["day_off"]),
        "leave_text": "、".join(leave_parts),
        "rest_days": person["rest"],
        "annual_days": person["annual"],
        "sick_days": person["sick"],
        "unpaid_days": person["unpaid"],
        "birthday_days": person["birthday"],
        "annual_dates": _join(person["annual_dates"]),
        "sick_dates": _join(person["sick_dates"]),
        "unpaid_dates": _join(person["unpaid_dates"]),
        "birthday_dates": _join(person["birthday_dates"]),
        "rest_dates": _join(person["rest_dates"]),
        "two_shift_dates": _join(person["two_shift"]),
        "no_shift_dates": _join(person["no_shift"]),
        "not_in_daka": person["not_in_daka"],
        "shops": ",".join(shop for shop, count in assigned),
        "assigned_shops": len(assigned),
        "absent_dates": _join(person["absent_shifts"]),
        "cctv_dates": _join(person["cctv"]),
        "cctv_out_dates": _join(person["cctv_out"]),
        "roster_only": "、".join(f"{shop} {count}" for shop, count in roster_only) if len(assigned) >= 2 else "",
    })
    return summary


def problem_lines(summary):
    """Attendance problems for the Review filter. Pay decisions are added by payroll."""
    from payroll.core.labels import STATUS
    if not summary:
        return []
    if summary["not_in_daka"]:
        return [STATUS["not in DAKA"]]
    lines = []
    if summary["missing_dates"]:
        lines.append(f"缺卡 {summary['missing_dates']}")
    if summary["wrong_dates"]:
        lines.append(f"異地打卡 {summary['wrong_dates']}")
    if summary["day_off_dates"]:
        lines.append(f"休息日有打卡 {summary['day_off_dates']}")
    if summary["no_shift_dates"]:
        lines.append(f"無排班但有打卡 {summary['no_shift_dates']}")
    if summary["two_shift_dates"]:
        lines.append(f"兩份更表同日有更 {summary['two_shift_dates']}")
    if summary.get("roster_only"):
        lines.append(f"出現在多於一份更表：{summary['roster_only']}")
    return lines
