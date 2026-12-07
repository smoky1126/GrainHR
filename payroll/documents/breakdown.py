"""Detail lines printed on every salary slip.

Figures already printed on the slip itself, such as annual leave and NPL,
are not repeated here.
"""

import re

from payroll.core.money import PAY_DEDUCT_MINUTES


def _text(row, key):
    try:
        value = row.get(key)
    except (AttributeError, TypeError):
        return ""
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text.lower() == "nan" else text


def dates_in_month(text, month):
    """Keep only dates in this pay month. 12/10 is October and must not stay on a November slip."""
    kept = []
    for part in re.split(r"[、,，;；]", str(text or "")):
        part = part.strip()
        match = re.search(r"(\d{1,2})/(\d{1,2})", part)
        if not match:
            continue
        if month and int(match.group(2)) != int(month):
            continue
        kept.append(part)
    return "、".join(kept)


def missing_punch_marks(text, month=None):
    """Forgot to clock in, clock out, or both. Dates outside this pay month are left out."""
    marks = []
    source = dates_in_month(text, month) if month else str(text or "")
    for part in re.split(r"[、,，;；]", source):
        part = part.strip()
        if not part:
            continue
        if part.endswith("上班"):
            marks.append(f"{part[:-2]} 上班缺卡")
        elif part.endswith("下班"):
            marks.append(f"{part[:-2]} 下班缺卡")
        else:
            marks.append(f"{part} 全天缺卡")
    return marks


def _day_minutes(text, month):
    """`2/11 334分鐘、4/11 30分鐘` into {'2/11': 334, '4/11': 30} for this pay month."""
    found = {}
    for part in re.split(r"[、,，;；]", dates_in_month(text, month) if month else str(text or "")):
        match = re.match(r"\s*(\d{1,2}/\d{1,2})\s*(\d+)", part)
        if match:
            found[match.group(1)] = found.get(match.group(1), 0) + int(match.group(2))
    return found


def _day_key(label):
    day, month = (int(part) for part in label.split("/"))
    return month, day


def _passed_clock_in(text):
    """Days where CCTV says the arrival was on time."""
    found = set()
    for part in re.split(r"[、,;；\n]", str(text or "")):
        match = re.fullmatch(r"\s*(\d{1,2}/\d{1,2})\s*[:：]\s*0\s*", part.strip())
        if match:
            found.add(match.group(1))
    return found


def day_marks(row, month=None, deducted=True):
    """One line per day. Deducted lateness is omitted when the money line already carries the date."""
    if row is None:
        return []
    passed = _passed_clock_in(_text(row, "cctv_late"))
    days = {}
    for mark in missing_punch_marks(_text(row, "punch_missing") or _text(row, "missing_text"), month):
        label, _space, what = mark.partition(" ")
        if what == "上班缺卡" and label in passed:
            what = "忘記打上班卡"
        days.setdefault(label, []).append(what)
    if deducted:
        for label, minutes in _day_minutes(_text(row, "late_deduct_text"), month).items():
            days.setdefault(label, []).append(f"遲到{minutes}分鐘")
        for label, minutes in _day_minutes(_text(row, "early_deduct_text"), month).items():
            days.setdefault(label, []).append(f"早退{minutes}分鐘")
    for label, minutes in _day_minutes(_text(row, "late_buffer_text"), month).items():
        if not any(part.startswith("遲到") for part in days.get(label, [])):
            days.setdefault(label, []).append(f"遲到{minutes}分鐘")
    for label, minutes in _day_minutes(_text(row, "early_buffer_text"), month).items():
        if not any(part.startswith("早退") for part in days.get(label, [])):
            days.setdefault(label, []).append(f"早退{minutes}分鐘")
    if _text(row, "book") != "admin" and not _number(row, "salary_deduct_minutes"):
        from payroll.pay.notes import CCTV_UNSURE, parse_cctv
        early_marks = parse_cctv(_text(row, "cctv_early"))
        for label, minutes in _day_minutes(_text(row, "early_text"), month).items():
            if early_marks.get(label) in (0, CCTV_UNSURE):
                continue
            if minutes < PAY_DEDUCT_MINUTES or any(part.startswith("早退") for part in days.get(label, [])):
                continue
            days.setdefault(label, []).append(f"早退{minutes}分鐘")
    if _text(row, "hours_only").upper() == "Y":
        for part in re.split(r"[、,，;；]", dates_in_month(_text(row, "worked_hours"), month) if month else _text(row, "worked_hours")):
            match = re.match(r"\s*(\d{1,2}/\d{1,2})\s+(\S+)", part.strip())
            if match:
                days.setdefault(match.group(1), []).append(match.group(2))
    return [f"{label} {'，'.join(days[label])}" for label in sorted(days, key=_day_key)]


def _number(row, key):
    try:
        number = float(_text(row, key) or 0)
    except ValueError:
        return 0.0
    return number if number == number else 0.0


def breakdown_lines(row, month=None, year=None, late=True):
    """Only what the rest of the slip does not already show.

    The shop slip template has one minute total, so `late` adds the day by
    day attendance behind it. The PDF slip prints those days in its
    deduction column instead.
    """
    if row is None:
        return []
    del year
    lines = []
    marks = day_marks(row, month) if late else []
    if marks:
        lines.append("考勤 Attendance: " + "；".join(marks))
    return lines
