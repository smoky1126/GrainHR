"""Detail lines printed on every salary slip.

Figures already printed on the slip itself, such as annual leave and NPL,
are not repeated here.
"""

import re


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


def _number(row, key):
    try:
        number = float(_text(row, key) or 0)
    except ValueError:
        return 0.0
    return number if number == number else 0.0


def breakdown_lines(row, month=None, year=None, late=True):
    """Only what the rest of the slip does not already show.

    The shop slip template has one minute total, so `late` adds the dates
    behind it. The PDF slip prints them on its own deduction line.
    """
    if row is None:
        return []
    del year
    lines = []
    sick_dates = dates_in_month(_text(row, "sick_dates"), month)
    if sick_dates:
        lines.append(f"病假 Sick leave: {sick_dates}")
    late_dates = dates_in_month(_text(row, "late_deduct_text"), month)
    early_part = int(round(_number(row, "early_deduct_mins")))
    if late and late_dates:
        total = int(round(_number(row, "late_deduct_mins"))) - early_part
        lines.append(f"遲到 Late: {late_dates}（共 {total} 分鐘，已扣薪）")
    left_early = dates_in_month(_text(row, "early_deduct_text"), month)
    if late and left_early:
        lines.append(f"早退 Left early: {left_early}（共 {early_part} 分鐘，已扣薪）")
    early_dates = dates_in_month(_text(row, "early_text"), month)
    if early_dates and _text(row, "book") != "admin" and not _number(row, "salary_deduct_minutes"):
        lines.append(f"早退 Early leave: {early_dates}（已從加班時數扣減）")
    return lines
