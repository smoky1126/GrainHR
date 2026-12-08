"""Part-time attendance verification: actual DAKA punch hours (0.25 hr steps) vs roster."""

from datetime import date
from decimal import Decimal, ROUND_FLOOR
import re

import pandas as pd

from payroll.staff.staff import _as_date, _text

_TIME = re.compile(r"(\d{1,2}):(\d{2})\s*[-–]\s*(\d{1,2}):(\d{2})")
_HM = re.compile(r"(\d{1,2}):(\d{2})")
_QUARTER = Decimal("0.25")
CHECK_COLUMNS = ["employee_no", "day", "hours", "verified", "note"]


def _to_minutes(value):
    match = _HM.search(_text(value))
    if not match:
        return None
    return int(match.group(1)) * 60 + int(match.group(2))


def _shift_span(roster):
    matches = list(_TIME.finditer(_text(roster)))
    if not matches:
        return None
    start = int(matches[0].group(1)) * 60 + int(matches[0].group(2))
    end = int(matches[-1].group(3)) * 60 + int(matches[-1].group(4))
    if end <= start:
        end += 24 * 60
    return start, end


def floor_quarter_hours(minutes):
    """Completed 0.25-hour (15-minute) blocks from a duration in minutes."""
    if minutes is None or minutes <= 0:
        return Decimal("0")
    return Decimal(int(minutes) // 15) * _QUARTER


def quantize_quarter(value):
    """Snap a user-entered hour value to 0.25 hr steps."""
    try:
        dec = Decimal(str(value))
    except Exception:
        return Decimal("0")
    if dec < 0:
        dec = Decimal("0")
    steps = (dec / _QUARTER).to_integral_value(rounding=ROUND_FLOOR)
    return steps * _QUARTER


def _cap_for_day(employee_no, shop="", department="", max_hours=None):
    """Resolve optional max daily hours for a PT person/shop (employee_no > shop > shop prefix > dept prefix)."""
    if not max_hours:
        return None
    candidates = []
    if employee_no:
        candidates.append(_text(employee_no))
    shop_text = _text(shop)
    if shop_text:
        candidates.append(shop_text)
        if "_" in shop_text:
            candidates.append(shop_text.split("_", 1)[0].strip())
    dept_text = _text(department)
    if dept_text:
        candidates.append(dept_text)
        if "-" in dept_text:
            candidates.append(dept_text.split("-", 1)[0].strip())
    for key in candidates:
        if key in max_hours:
            try:
                val = Decimal(str(max_hours[key]))
                if val > 0:
                    return val
            except Exception:
                continue
    return None


def evaluate_pt_day(roster, clock_in, clock_out, status="", roster_hours=Decimal("0"), max_hours=None):
    """Compare DAKA punches against the roster shift for one part-time day.

    Returns (punch_hours, default_hours, reason, complete):
    - punch_hours: Decimal (0.25 hr blocks) when both punches are trustworthy, else None
    - default_hours: Decimal payable hours before manual override
    - reason: empty when punch_hours == effective roster_hours and no punch problem; else Chinese description
    - complete: True when both punches are present and not flagged as missing punch
    """
    span = _shift_span(roster)
    ci = _to_minutes(clock_in)
    co = _to_minutes(clock_out)
    status_text = _text(status)
    missing_flag = "缺卡" in status_text
    effective_roster = min(roster_hours, max_hours) if max_hours is not None else roster_hours

    if ci is not None and co is not None and not missing_flag:
        if co <= ci:
            co += 24 * 60
        eff_start = max(ci, span[0]) if span is not None else ci
        eff_end = min(co, span[1]) if span is not None else co
        actual = floor_quarter_hours(max(0, eff_end - eff_start))
        if max_hours is not None:
            actual = min(actual, max_hours)
        if span is None:
            return actual, actual, "無排班但有打卡", True
        parts = []
        if ci > span[0]:
            parts.append(f"遲到 {ci - span[0]} 分鐘")
        if co < span[1]:
            parts.append(f"早退 {span[1] - co} 分鐘")
        if not parts and actual == effective_roster:
            return actual, actual, "", True
        reason = "、".join(parts) or "工時與更表不符"
        return actual, actual, reason, True

    if ci is None and co is None:
        if effective_roster > 0:
            return Decimal("0"), Decimal("0"), "全天缺卡", False
        return Decimal("0"), Decimal("0"), "", True

    if missing_flag:
        if "上班缺卡" in status_text:
            label = "上班缺卡"
        elif "下班缺卡" in status_text:
            label = "下班缺卡"
        else:
            label = "缺卡"
        return None, effective_roster, label, False

    label = "上班缺卡" if ci is None else "下班缺卡"
    return None, effective_roster, label, False


def pt_days_and_checks(
    days_frame, names, year, month, employee_no, saved_checks, shift_hours_fn,
    department="", max_hours=None,
):
    """Compute payable day hours, punch times, and verification items for one PT person."""
    from payroll.core.settings import pt_max_daily_hours

    if max_hours is None:
        max_hours = pt_max_daily_hours()
    day_hours = {}
    day_punches = {}
    checks = []
    if days_frame is None or days_frame.empty or not names or "Name" not in days_frame.columns:
        return day_hours, checks, day_punches
    wanted = set(names)
    subset = days_frame[days_frame["Name"].astype(str).isin(wanted)]
    today = date.today()
    for _, row in subset.iterrows():
        when = _as_date(row.get("Date"))
        if when is None or when.year != year or when.month != month:
            continue
        roster = _text(row.get("Roster cell"))
        clock_in = _text(row.get("DAKA in"))
        clock_out = _text(row.get("DAKA out"))
        status = _text(row.get("Status"))
        shop = _text(row.get("Chosen shop"))
        cap_h = _cap_for_day(employee_no, shop=shop, department=department, max_hours=max_hours)
        roster_h = shift_hours_fn(roster)
        if roster_h == 0 and not clock_in and not clock_out:
            continue
        if clock_in or clock_out:
            day_punches[when.day] = (clock_in, clock_out)
        if when > today and not clock_in and not clock_out:
            planned = min(roster_h, cap_h) if cap_h is not None else roster_h
            if planned > 0:
                day_hours[when.day] = day_hours.get(when.day, Decimal("0")) + planned
            continue
        punch_h, default_h, reason, complete = evaluate_pt_day(
            roster, clock_in, clock_out, status=status, roster_hours=roster_h, max_hours=cap_h,
        )
        saved = saved_checks.get((employee_no, when.day))
        if saved and saved.get("hours") is not None and not pd.isna(saved.get("hours")):
            chosen_h = quantize_quarter(saved["hours"])
        else:
            chosen_h = default_h
        if chosen_h > 0:
            day_hours[when.day] = day_hours.get(when.day, Decimal("0")) + chosen_h
        if reason:
            effective_roster = min(roster_h, cap_h) if cap_h is not None else roster_h
            verified = bool(saved and _text(saved.get("verified")).upper() in {"Y", "是", "TRUE", "1"})
            checks.append({
                "employee_no": employee_no,
                "day": when.day,
                "date": f"{when.day}/{month}",
                "roster": roster or "無排班",
                "clock_in": clock_in,
                "clock_out": clock_out,
                "punch": f"{clock_in or '缺'} – {clock_out or '缺'}",
                "roster_hours": float(effective_roster),
                "punch_hours": float(punch_h) if punch_h is not None else None,
                "chosen_hours": float(chosen_h),
                "reason": reason,
                "complete": complete,
                "verified": verified,
                "note": _text(saved.get("note")) if saved else "",
            })
    checks.sort(key=lambda item: item["day"])
    return day_hours, checks, day_punches
