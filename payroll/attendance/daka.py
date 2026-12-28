"""Clock punches from the DAKA export. These are what actually happened."""

from datetime import datetime
import re

import pandas as pd

from payroll.core.settings import shop_keywords


def _minutes(value):
    text = "" if value is None else str(value).strip()
    if text in {"", "nan", "None", "NaT"} or ":" not in text:
        return None
    text = text.replace("：", ":")
    try:
        clock = datetime.strptime(text[:5] if len(text) >= 5 else text, "%H:%M")
    except ValueError:
        return None
    return clock.hour * 60 + clock.minute


def _clock(value):
    minutes = _minutes(value)
    if minutes is None:
        return ""
    return f"{minutes // 60}:{minutes % 60:02d}"


def _place_code(place):
    text = "" if place is None else str(place)
    if text in {"", "nan", "None"}:
        return ""
    lowered = text.lower()
    pairs = shop_keywords()
    for word, code in pairs:
        if word.lower() in lowered:
            return code
    tokens = set(text.replace("-", " ").replace("/", " ").split())
    codes = sorted({code for _word, code in pairs}, key=len, reverse=True)
    for code in codes:
        if code in tokens:
            return code
    return ""


def _shown(value):
    text = "" if value is None else str(value).strip()
    if text.lower() in {"", "nan", "none", "nat"}:
        return ""
    return text


def _column_kind(name):
    """上班, 下班, or a place column. Scheduled 應上班 columns are ignored."""
    base = str(name).split(".")[0]
    if base.startswith("應") or "地" in base:
        return ""
    if base == "上班位置":
        return "in-place"
    if base == "下班位置":
        return "out-place"
    if base == "上班":
        return "in"
    if base == "下班":
        return "out"
    return ""


def _read(path):
    last_error = None
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "ANSI"):
        try:
            return pd.read_csv(path, encoding=encoding)
        except Exception as error:
            last_error = error
    raise SystemExit(f"讀不到 DAKA 檔案 {path}（{last_error}）")


def chronological_punches(columns, values):
    """Collect all filled (minutes, clock_str, kind, place) punches sorted chronologically.

    Collapses accidental same-kind double-taps within <= 5 minutes so wrong-button
    recovery and OT ledger checks see every real tap (including .2 / .3 punch columns).
    """
    raw = []
    pending = None
    for index, name in enumerate(columns):
        kind = _column_kind(name)
        if kind in {"in", "out"}:
            if pending is not None and pending[0] is not None:
                raw.append(pending)
            mins = _minutes(values[index])
            clk = _clock(values[index]) if mins is not None else ""
            pending = (mins, clk, kind, "")
        elif kind == "in-place" and pending is not None and pending[2] == "in":
            pending = (pending[0], pending[1], pending[2], _shown(values[index]))
        elif kind == "out-place" and pending is not None and pending[2] == "out":
            pending = (pending[0], pending[1], pending[2], _shown(values[index]))
    if pending is not None and pending[0] is not None:
        raw.append(pending)
    raw.sort(key=lambda item: item[0])
    dedup = []
    for item in raw:
        if dedup and abs(item[0] - dedup[-1][0]) <= 5 and item[2] == dedup[-1][2]:
            if not dedup[-1][3] and item[3]:
                dedup[-1] = (dedup[-1][0], dedup[-1][1], dedup[-1][2], item[3])
            continue
        dedup.append(item)
    return dedup


def _pair_punches(columns, values):
    """First 上班 is arrival. Last 下班 is leaving. The lunch pair in between is ignored.

    A day that starts with 下班 is normally a forgotten morning clock-in (e.g. lunch-out
    at 13:06 followed by lunch-return at 14:01). Two wrong-button edge cases are recovered:
    1. Morning wrong-button tap: 下班 followed within <= 15 min by 上班 (e.g. 08:53 then 08:56),
       or a full-day >= 8h span starting on 下班.
    2. Late wrong-button clock-out: a final 上班 punch (e.g. 上班.2 = 21:15 after 下班.1 = 18:02)
       that is >= 90 min after the last 下班 (or >= 30 min when >= 5 punches already exist),
       and >= 180 min after day start.
    """
    arrivals = []
    leaves = []
    pending_in = None
    pending_out = None
    seen_in = False
    missing_morning_in = False
    for index, name in enumerate(columns):
        kind = _column_kind(name)
        if kind == "in":
            if pending_in is not None and _clock(pending_in[0]):
                arrivals.append(pending_in)
                seen_in = True
            pending_in = (values[index], "")
        elif kind == "in-place" and pending_in is not None:
            pending_in = (pending_in[0], _shown(values[index]))
        elif kind == "out":
            if _clock(values[index]) and not seen_in and not (pending_in and _clock(pending_in[0])):
                missing_morning_in = True
            if pending_out is not None and _clock(pending_out[0]):
                leaves.append(pending_out)
            pending_out = (values[index], "")
        elif kind == "out-place" and pending_out is not None:
            pending_out = (pending_out[0], _shown(values[index]))
    if pending_in is not None and _clock(pending_in[0]):
        arrivals.append(pending_in)
        seen_in = True
    if pending_out is not None and _clock(pending_out[0]):
        leaves.append(pending_out)
    clock_in, in_place = ("", "")
    clock_out, out_place = ("", "")
    if arrivals and not missing_morning_in:
        clock_in, in_place = _clock(arrivals[0][0]), arrivals[0][1]
    if leaves:
        clock_out, out_place = _clock(leaves[-1][0]), leaves[-1][1]

    all_pts = chronological_punches(columns, values)
    if len(all_pts) >= 2:
        first_m, first_clk, first_kind, first_place = all_pts[0]
        last_m, last_clk, last_kind, last_place = all_pts[-1]
        # 1. Recover wrong-button morning arrival (e.g. tapped 下班 08:53 then 上班 08:56, or >= 8h full shift)
        if missing_morning_in and not clock_in and first_kind == "out":
            second_m, _s_clk, second_kind, _s_pl = all_pts[1]
            quick_re_tap = (second_kind == "in" and (second_m - first_m) <= 15)
            full_day_span = (last_m - first_m) >= 480
            if quick_re_tap or full_day_span:
                clock_in, in_place = first_clk, first_place
        # 2. Recover wrong-button final clock-out (e.g. 上班.2 = 21:15 after 下班.1 = 18:02 at second shop)
        if last_kind == "in" and (last_m - first_m) >= 180:
            cur_out_m = _minutes(clock_out) if clock_out else None
            if cur_out_m is None:
                if (last_m - first_m) >= 240:
                    clock_out, out_place = last_clk, last_place
            else:
                gap_after_out = last_m - cur_out_m
                if gap_after_out >= 90 or (len(all_pts) >= 5 and gap_after_out >= 30):
                    clock_out, out_place = last_clk, last_place
    return clock_in, in_place, clock_out, out_place


def _clocks(columns, values):
    """Filled 上班 and 下班 times, in the order DAKA stored them."""
    found = []
    for index, column in enumerate(columns):
        kind = _column_kind(column)
        if kind not in {"in", "out"}:
            continue
        clock = _clock(values[index])
        if clock:
            found.append(("上班" if kind == "in" else "下班", clock))
    return found


LUNCH_ALERT_MINUTES = 65
_CLOCK_PAIR_RE = re.compile(r"(上班|下班)\s+(\d{1,2}:\d{2})")


def _clock_to_mins(clock):
    parts = str(clock or "").strip().split(":")
    if len(parts) < 2 or not parts[0].isdigit() or not parts[1].isdigit():
        return None
    return int(parts[0]) * 60 + int(parts[1])


def parse_clocks_text(text):
    """Parse formatted '上班 07:00、下班 12:00、...' text back into [(kind, clock), ...]."""
    if not text:
        return []
    return [(kind, clock) for kind, clock in _CLOCK_PAIR_RE.findall(str(text))]


def lunch_span(clocks):
    """Extract midday lunch break (out_time, in_time, minutes) by chronological punch order.

    Ignores 上班/下班 labels because staff often tap the wrong button. Instead sorts
    punch times, collapses accidental double-taps (<= 10 min apart), and reads the
    standard sequence: 1st = clock in, 2nd = lunch out, 3rd = lunch back, 4th = off work.
    Works for both completed 4+ punch days and live 3-punch days still on shift.
    """
    if clocks is None or isinstance(clocks, float):
        return "", "", 0
    if isinstance(clocks, str):
        clocks = parse_clocks_text(clocks)
    if not isinstance(clocks, (list, tuple)) or len(clocks) < 3:
        return "", "", 0
    pts = []
    for item in clocks:
        clock = item[1] if isinstance(item, (list, tuple)) and len(item) >= 2 else item
        mins = _clock_to_mins(clock)
        if mins is not None:
            pts.append((mins, str(clock).strip()))
    pts.sort(key=lambda pair: pair[0])
    clean = []
    for mins, text in pts:
        if clean and (mins - clean[-1][0]) <= 10:
            continue
        clean.append((mins, text))
    if len(clean) < 3:
        return "", "", 0
    # Must have worked at least 30 min before lunch out
    if clean[1][0] - clean[0][0] < 30:
        return "", "", 0
    diff = clean[2][0] - clean[1][0]
    if len(clean) == 3:
        # In-progress shift (1st=in, 2nd=lunch out, 3rd=lunch back):
        # Cap at 150 min so a missed-lunch 3-punch day (e.g. 07:00 -> 12:30 -> 16:30) isn't misread as lunch.
        if 15 <= diff <= 150:
            return clean[1][1], clean[2][1], diff
        return "", "", 0
    # Completed 4+ punch shift: must have worked at least 30 min after lunch return
    if clean[-1][0] - clean[2][0] < 30:
        return "", "", 0
    if 15 <= diff <= 180:
        return clean[1][1], clean[2][1], diff
    return "", "", 0


def is_office_shift(shop="", place="", department="", out_place=""):
    """True when a shift belongs to Office (11F), which is excluded from shop lunch checks."""
    joined = " ".join(str(x or "") for x in (shop, place, department, out_place)).upper()
    return any(tok in joined for tok in ("11F", "11/F", "OFFICE", "寫字樓"))


_SHIFT_SPAN_RE = re.compile(r"(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})")


def extra_lunch_minutes(shop_code, roster_text, *, rules_by_shop=None):
    """Extra authorized lunch minutes for shifts whose raw span exceeds `HOUR_STANDARD`
    with a configured `ot_delta_override` (e.g. 12:00-21:45 = 9.75h span with +15m lunch -> 15)."""
    shop = str(shop_code or "").strip()
    raw = str(roster_text or "").strip()
    if not shop or not raw or "/" in raw:
        return 0
    m = _SHIFT_SPAN_RE.search(raw)
    if not m:
        return 0
    canon = f"{int(m.group(1)):02d}:{int(m.group(2)):02d}-{int(m.group(3)):02d}:{int(m.group(4)):02d}"
    s_mins = int(m.group(1)) * 60 + int(m.group(2))
    e_mins = int(m.group(3)) * 60 + int(m.group(4))
    if e_mins <= s_mins:
        e_mins += 24 * 60
    raw_h = (e_mins - s_mins) / 60.0
    from payroll.core.config import HOUR_STANDARD
    from payroll.core.settings import roster_rules_config

    std_h = float(HOUR_STANDARD or 9.5)
    if raw_h <= std_h:
        return 0
    rule_map = rules_by_shop if isinstance(rules_by_shop, dict) else roster_rules_config()
    rule = (rule_map or {}).get(shop) or {}
    override_delta = None
    for key, val in (rule.get("ot_delta_overrides") or {}).items():
        km = _SHIFT_SPAN_RE.search(str(key or ""))
        if km and f"{int(km.group(1)):02d}:{int(km.group(2)):02d}-{int(km.group(3)):02d}:{int(km.group(4)):02d}" == canon:
            try:
                override_delta = float(val)
            except (TypeError, ValueError):
                pass
            break
    if override_delta is None:
        for slot_key in ("weekday_slots", "sat_slots", "sun_slots", "ph_slots", "comp_shifts"):
            for slot in rule.get(slot_key) or []:
                if isinstance(slot, dict) and slot.get("ot_delta_override") is not None:
                    sm = _SHIFT_SPAN_RE.search(str(slot.get("time") or ""))
                    if sm and f"{int(sm.group(1)):02d}:{int(sm.group(2)):02d}-{int(sm.group(3)):02d}:{int(sm.group(4)):02d}" == canon:
                        try:
                            override_delta = float(slot["ot_delta_override"])
                        except (TypeError, ValueError):
                            pass
                        break
            if override_delta is not None:
                break
    if override_delta is None:
        return 0
    net_h = std_h + override_delta
    return int(round((raw_h - net_h) * 60)) if raw_h > net_h else 0


def lunch_records_from_days(days_frame, limit=LUNCH_ALERT_MINUTES, only_over=False):
    """Return Production & Retail (FT & PT, strictly excluding Office) lunch records.

    When `only_over=True`, keeps only rows exceeding `limit + extra_lunch_minutes` minutes.
    Prefers chronological `lunch_span(DAKA clocks)` whenever punch logs exist.
    """
    columns = ["日期", "姓名", "地點", "午膳開始", "午膳結束", "午膳分鐘", "超時(+分)", "打卡紀錄"]
    if days_frame is None or len(days_frame) == 0:
        return pd.DataFrame(columns=columns)
    from payroll.core.settings import roster_rules_config, shop_label

    rules_map = roster_rules_config()
    rows = []
    for _, row in days_frame.iterrows():
        shop = str(row.get("Chosen shop") or "").strip()
        place = str(row.get("DAKA in place") or row.get("DAKA place") or "").strip()
        out_place = str(row.get("DAKA out place") or "").strip()
        rosters = str(row.get("Rosters") or "").strip()
        roster_cell = str(row.get("Roster cell") or "").strip()
        if is_office_shift(shop, place, rosters, out_place):
            continue
        clocks_raw = row.get("DAKA clocks")
        clocks_text = "" if (clocks_raw is None or (isinstance(clocks_raw, float) and pd.isna(clocks_raw))) else str(clocks_raw).strip()
        if clocks_text:
            l_out, l_in, mins = lunch_span(clocks_text)
        else:
            mins = 0
            raw_mins = row.get("Lunch mins")
            if raw_mins is not None and not pd.isna(raw_mins):
                try:
                    mins = int(float(raw_mins))
                except (TypeError, ValueError):
                    mins = 0
            lunch_text = str(row.get("Lunch") or "").strip()
            if mins > 0 and "–" in lunch_text:
                l_out, l_in = [part.strip() for part in lunch_text.split("–", 1)]
            else:
                l_out, l_in, mins = "", "", 0
        if mins <= 0:
            continue
        extra_m = extra_lunch_minutes(shop, roster_cell, rules_by_shop=rules_map)
        row_limit = int(limit) + extra_m
        base_lunch = 60 + extra_m
        if only_over and mins <= row_limit:
            continue
        label = shop_label(shop) if shop else (place or "—")
        rows.append({
            "日期": str(row.get("Date") or "")[:10],
            "姓名": str(row.get("Name") or "").strip() or "—",
            "地點": label,
            "午膳開始": l_out,
            "午膳結束": l_in,
            "午膳分鐘": int(mins),
            "超時(+分)": max(0, int(mins) - base_lunch),
            "打卡紀錄": clocks_text,
        })
    if not rows:
        return pd.DataFrame(columns=columns)
    out = pd.DataFrame(rows, columns=columns)
    return out.sort_values(["日期", "午膳分鐘"], ascending=[False, False]).reset_index(drop=True)


def lunch_alerts_from_days(days_frame, limit=LUNCH_ALERT_MINUTES):
    """Return Production & Retail (FT & PT, excluding Office) rows whose lunch exceeded `limit` minutes."""
    return lunch_records_from_days(days_frame, limit=limit, only_over=True)


def format_clocks(clocks):
    return "、".join(f"{kind} {clock}" for kind, clock in clocks)


def punch_logs(path):
    """Every clock time for each person on each date, in DAKA column order."""
    table = _read(path)
    columns = [str(name) for name in table.columns]
    name_at = columns.index("姓名")
    date_at = columns.index("日期")
    logs = {}
    for row in table.itertuples(index=False):
        values = list(row)
        name = str(values[name_at]).strip()
        if not name or name.lower() == "nan":
            continue
        try:
            when = pd.to_datetime(values[date_at]).strftime("%Y-%m-%d")
        except Exception:
            continue
        clocks = _clocks(columns, values)
        if clocks:
            logs[(name, when)] = clocks
    return logs


def punch_counts(path):
    """How many clock times DAKA stored for each person on each date.

    Each filled 上班 or 下班 counts. A normal day with a lunch break is four:
    arrive, leave for lunch, return, and leave.
    """
    return {key: len(clocks) for key, clocks in punch_logs(path).items()}


_daka_cache = {"key": None, "value": None}


def _month_key(path):
    """months/2026_12/daka.csv -> 2026-12. Other files are not in the database."""
    from pathlib import Path
    name = Path(path).parent.name
    if len(name) == 7 and name[4] == "_" and name[:4].isdigit() and name[5:].isdigit():
        return f"{name[:4]}-{name[5:]}"
    return ""


def _copy_punches(punches):
    found = {}
    for key, value in punches.items():
        if key == "__names__":
            continue
        found[key] = dict(value) if isinstance(value, dict) else value
    found["__names__"] = set(punches.get("__names__") or ())
    return found


def load_daka(path):
    """One punch record per person per date.

    A month already imported by the worker is read from the database.
    The parsed file is kept until its size or save time changes.
    """
    import os
    from pathlib import Path
    target = Path(path)
    try:
        key = (str(target.resolve()), target.stat().st_mtime_ns, target.stat().st_size)
    except OSError:
        key = (str(target), 0, 0)
    if _daka_cache["key"] == key and _daka_cache["value"] is not None:
        return _copy_punches(_daka_cache["value"])
    month = _month_key(target)
    if month:
        from payroll.ingest.store import punch_stamp_matches, punches_for
        if punch_stamp_matches(month, target):
            stored = punches_for(month)
            if stored is not None:
                _daka_cache["key"] = key
                _daka_cache["value"] = stored
                return _copy_punches(stored)
        if os.environ.get("GRAINHR_SERVER") == "1":
            stored = punches_for(month)
            if stored is not None:
                return _copy_punches(stored)
    from payroll.core.timing import step
    with step("daka-parse"):
        punches = _parse_daka(target)
    _daka_cache["key"] = key
    _daka_cache["value"] = punches
    return _copy_punches(punches)


def _column_at(columns, *names):
    for name in names:
        if name in columns:
            return columns.index(name)
    return None


def _departed():
    """Employee number and Chinese name to the date they left. Empty when staff cannot be read."""
    try:
        from payroll.staff.staff import _as_date, _text, load_staff
        staff = load_staff()
    except (Exception, SystemExit):
        return {}, {}
    columns = getattr(staff, "columns", [])
    if "leave_date" not in columns:
        return {}, {}
    by_no, by_name = {}, {}
    for record in staff.to_dict("records"):
        left = _as_date(record.get("leave_date"))
        if left is None:
            continue
        number = _text(record.get("employee_no"))
        name = _text(record.get("name_zh"))
        if number:
            by_no[number] = left
        if name and name not in by_name:
            by_name[name] = left
    return by_no, by_name


def _left_before(name, number, when, by_no, by_name):
    """True when this person had already left before this date."""
    left = by_no.get(number) if number else None
    if left is None:
        left = by_name.get(name)
    if left is None or not when:
        return False
    try:
        day = datetime.strptime(str(when)[:10], "%Y-%m-%d").date()
    except ValueError:
        return False
    return left < day


def _parse_daka(path):
    """One punch record per person per date.

    Clock-in is the first 上班 column. Clock-out is the last 下班 column.
    A lunch break is the pair in between and is not the start or the end.
    An empty row for someone who had already left is ignored.
    """
    table = _read(path)
    columns = [str(name) for name in table.columns]
    name_at = columns.index("姓名")
    date_at = columns.index("日期")
    number_at = _column_at(columns, "编号", "編號", "員工編號")
    by_no, by_name = _departed()
    punches = {}
    names = set()
    for row in table.itertuples(index=False):
        values = list(row)
        name = str(values[name_at]).strip()
        if not name or name.lower() == "nan":
            continue
        try:
            date = pd.to_datetime(values[date_at]).strftime("%Y-%m-%d")
        except Exception:
            continue
        clock_in, in_place, clock_out, out_place = _pair_punches(columns, values)
        number = ""
        if number_at is not None and number_at < len(values):
            number = str(values[number_at]).strip()
            if number.lower() == "nan":
                number = ""
        if not clock_in and not clock_out and _left_before(name, number, date, by_no, by_name):
            continue
        names.add(name)
        punches[(name, date)] = {
            "in": clock_in,
            "out": clock_out,
            "place": in_place,
            "code": _place_code(in_place),
            "in_place": in_place,
            "out_place": out_place,
            "in_code": _place_code(in_place),
            "out_code": _place_code(out_place),
            "clocks": _clocks(columns, values),
        }
    punches["__names__"] = names
    return punches


def punch_for(punches, name, date):
    found = punches.get((name, date))
    if found:
        return found
    return {
        "in": "", "out": "", "place": "", "code": "",
        "in_place": "", "out_place": "", "in_code": "", "out_code": "",
    }


def daka_names(punches):
    return punches.get("__names__", set())


def active_daka_names(punches):
    """Names in DAKA that actually recorded at least one clock-in, clock-out, or punch."""
    found = set()
    for key, rec in (punches or {}).items():
        if not isinstance(key, tuple) or len(key) != 2 or not isinstance(rec, dict):
            continue
        if rec.get("in") or rec.get("out") or rec.get("clocks"):
            name = str(key[0] or "").strip()
            if name:
                found.add(name)
    return found
