"""Clock punches from the DAKA export. These are what actually happened."""

from datetime import datetime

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


def _pair_punches(columns, values):
    """First 上班 is arrival. Last 下班 is leaving. The lunch pair in between is ignored.

    A day that starts with 下班 is a forgotten morning clock-in. A later 上班 is the
    return from lunch, not the start of the shift.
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
