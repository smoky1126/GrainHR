"""Turn attendance facts, the pay table and the adjustments sheet into a payroll draft."""

import copy
import math
import re
from datetime import date, timedelta

import pandas as pd

from payroll.core.config import home, opening_balance_path, parse_month, book_info
from payroll.attendance.daka import load_daka
from payroll.core.holidays import holiday_count, holiday_known
from payroll.attendance.days import empty_summary, merge_days, problem_lines
from payroll.core.labels import (
    DUPLICATE, LEFT, MANUAL_PAY, NEW_JOINER, NOT_IN_STAFF, NO_ROSTER_NAME, NOT_LINKED, PART_TIME,
    VARYING_PAY, chinese_note,
)
from payroll.core.money import (
    BONUS_MONTHS,
    LATE_GRACE_MINUTES,
    OFFICE_SLIP_MINUTES,
    attendance_bonus,
    annual_leave_pay,
    employee_mpf,
    employer_mpf,
    net_pay,
    minute_deduction,
    minutes_for_pay,
    overtime_pay,
    pay_detected_overtime,
    mainland_rent,
    rest_days_given,
    rest_payout_applies,
    round_money,
    unpaid_amount,
    unused_rest,
)
from payroll.core.names import match_roster_name
from payroll.staff.staff import (
    _as_date, blank_adjustment, employed_in, employed_window, ensure_adjustments, ensure_pay_table,
    load_staff, paid_numbers, pay_table_path,
)


def _is_blank(value):
    if value is None:
        return True
    try:
        if pd.isna(value):
            return True
    except TypeError:
        pass
    return str(value).strip() == ""


def _num(value, default=0.0):
    if _is_blank(value):
        return default
    return float(value)


def _text(value):
    if _is_blank(value):
        return ""
    return str(value).strip()


def _hour_text(hours):
    """Two decimals at most, the same as the slip's Total 補鐘 line."""
    value = round(float(hours), 2)
    if abs(value - round(value)) < 0.001:
        return str(int(round(value)))
    return f"{value:.2f}".rstrip("0").rstrip(".")


def review_hours(text):
    """The hour lines in the 加班備註 box. Clock times stay on the heading."""
    kept = []
    for raw in _text(text).splitlines():
        line = raw.strip()
        if line and not line.startswith("加班備註"):
            kept.append(line)
    return "\n".join(kept)


def slip_ot_lines(text):
    """Hours printed on the payslip. Clock lines stay on the review screen."""
    lines = []
    for line in review_hours(text).splitlines():
        if line.startswith("OT (Hours):"):
            line = "加班 (小時):" + line[len("OT (Hours):"):]
        lines.append(line)
    return lines


def _day_stamp(value):
    if hasattr(value, "day") and hasattr(value, "month"):
        try:
            return f"{int(value.day)}/{int(value.month)}"
        except (TypeError, ValueError):
            pass
    text = _text(value)
    match = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", text)
    if match:
        return f"{int(match.group(3))}/{int(match.group(2))}"
    match = re.match(r"(\d{1,2})/(\d{1,2})", text)
    if match:
        return f"{int(match.group(1))}/{int(match.group(2))}"
    return ""


def _hhmm(value):
    if hasattr(value, "hour") and hasattr(value, "minute") and not hasattr(value, "year"):
        try:
            return f"{int(value.hour):02d}:{int(value.minute):02d}"
        except (TypeError, ValueError):
            return ""
    match = re.search(r"(\d{1,2}):(\d{2})", _text(value))
    if not match:
        return ""
    return f"{int(match.group(1)):02d}:{match.group(2)}"


def ot_day_rows(days, text):
    """(day, note, has_clocks) for each overtime day in the 加班備註 lines."""
    wanted = []
    hours_for = {}
    for line in review_hours(text).splitlines():
        match = re.match(r"(\d{1,2}/\d{1,2})\s*:\s*(\S+)", line)
        if match and match.group(1) not in hours_for:
            wanted.append(match.group(1))
            hours_for[match.group(1)] = match.group(2)
    found = {}
    if wanted and days is not None and len(days):
        for _, row in days.iterrows():
            stamp = _day_stamp(row.get("Date"))
            if not stamp or stamp not in wanted or stamp in found:
                continue
            clock_in = _hhmm(row.get("DAKA in"))
            clock_out = _hhmm(row.get("DAKA out"))
            if clock_in or clock_out:
                found[stamp] = (clock_in, clock_out)
    rows = []
    for stamp in wanted:
        clock_in, clock_out = found.get(stamp, ("", ""))
        parts = []
        if clock_in:
            parts.append(f"上班 {clock_in}")
        if clock_out:
            parts.append(f"下班 {clock_out}")
        amount = hours_for.get(stamp)
        if amount:
            parts.append(f"{amount}小時")
        rows.append((stamp, f"{stamp} " + " ".join(parts), stamp in found))
    return rows


def ot_clock_notes(days, text):
    """Clock-in and clock-out for each overtime day, shown beside 加班備註."""
    return [note for _stamp, note, has_clocks in ot_day_rows(days, text) if has_clocks]


def parse_ot_refused(text):
    """Overtime days the reviewer did not approve, such as 27/11、28/11."""
    found = []
    for part in re.split(r"[、,，\s]+", _text(text)):
        label = _day_stamp(part.strip())
        if label and label not in found:
            found.append(label)
    return found


def refuse_overtime(detected, refused):
    """The detected summary without the refused overtime days."""
    dates = detected.get("ot_dates")
    if not refused or not isinstance(dates, list):
        return detected
    kept, dropped = [], 0.0
    for item in dates:
        if isinstance(item, (list, tuple)) and len(item) >= 2 and _day_stamp(_text(item[0])) in refused:
            dropped += float(item[1] or 0)
        else:
            kept.append(item)
    if not dropped:
        return detected
    detected = dict(detected)
    detected["ot_dates"] = kept
    detected["ot_hours"] = max(0.0, float(detected.get("ot_hours") or 0) - dropped)
    return detected


def no_overtime(detected):
    """Office staff are never paid overtime, so there is nothing to review or cover lateness with."""
    detected = dict(detected)
    detected["ot_dates"] = []
    detected["ot_hours"] = 0.0
    return detected


def office_slip_lates(text, limit=OFFICE_SLIP_MINUTES):
    """Office days late by `limit` minutes or more. Shorter days stay on the record only."""
    return [(label, int(minutes)) for label, minutes in _minute_parts(text) if int(minutes) >= limit]


def suggest_ot(detected):
    """Overtime hours for the 審核 box. Clock times are shown beside the heading."""
    if not detected:
        return ""
    ot_dates = list(detected.get("ot_dates") or [])
    if not ot_dates:
        return ""
    hour_lines = []
    total = 0.0
    for item in ot_dates:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        label, hours = item[0], item[1]
        total += float(hours)
        hour_lines.append(f"{label} : {_hour_text(hours)}")
    if not hour_lines:
        return ""
    return "\n".join([f"OT (Hours): {_hour_text(total)}", *hour_lines])


FORGOT_MINUTES = 180


def _minute_parts(text):
    found = []
    for part in _text(text).split("、"):
        match = re.search(r"(\d{1,2}/\d{1,2}).*?(\d+)\s*分鐘", part)
        if match:
            found.append((match.group(1), int(match.group(2))))
    return found


def _same_unit(minutes):
    """Hours and minutes, then the minute count. Overtime uses the same shape."""
    minutes = int(round(float(minutes or 0)))
    hours, mins = divmod(abs(minutes), 60)
    return f"{hours}小時{mins}分鐘（{minutes}分鐘）"


def clock_review(late_text, early_text, late_mins, early_mins, ot_hours):
    """Totals for the review card, plus a very long lateness that may be a missed clock-in."""
    late = _minute_parts(late_text)
    early = _minute_parts(early_text)
    try:
        late_total = int(round(float(late_mins or 0)))
    except (TypeError, ValueError):
        late_total = sum(minutes for _day, minutes in late)
    try:
        early_total = int(round(float(early_mins or 0)))
    except (TypeError, ValueError):
        early_total = sum(minutes for _day, minutes in early)
    try:
        overtime = float(ot_hours or 0)
    except (TypeError, ValueError):
        overtime = 0.0
    if overtime != overtime:
        overtime = 0.0
    worst = max((minutes for _day, minutes in late), default=0)
    forgot = [(day, minutes) for day, minutes in late if minutes >= FORGOT_MINUTES]
    need = late_total + early_total
    ot_mins = int(round(overtime * 60))
    gap = need - ot_mins
    if need and ot_mins:
        compare = f"遲到及早退 {_same_unit(need)}。加班 {_same_unit(ot_mins)}。"
        if gap > 0:
            compare += f"尚欠 {_same_unit(gap)}。"
        else:
            compare += "加班可以補完。"
    else:
        compare = ""
    return {
        "late_times": len(late),
        "late_mins": late_total,
        "late_span": _same_unit(late_total),
        "worst": worst,
        "early_times": len(early),
        "early_mins": early_total,
        "early_span": _same_unit(early_total),
        "need_mins": need,
        "need_span": _same_unit(need),
        "ot_hours": overtime,
        "ot_mins": ot_mins,
        "ot_span": _same_unit(ot_mins),
        "forgot": forgot,
        "compare": compare,
    }


def _worst_minutes(dates):
    """The longest single lateness. Five minutes every day is still five, not the month's total."""
    worst = 0
    for part in _text(dates).split("、"):
        match = re.search(r"(\d+)\s*分鐘", part)
        if match:
            worst = max(worst, int(match.group(1)))
    return worst


_ABSENCE = {
    "unpaid": "unpaid", "無薪假": "unpaid",
    "sick": "sick", "病假": "sick",
    "worked": "worked", "有上班": "worked", "有上班（忘記打卡）": "worked",
}
_EARNED = {}
_EARLIER_DRAFTS = {}
_BUILDING = set()


def parse_absence_choices(text):
    """`6/10:unpaid、8/10:sick` into {label: kind}."""
    found = {}
    for part in re.split(r"[、,;；\n]", _text(text)):
        part = part.strip()
        if ":" not in part and "：" not in part:
            continue
        label, kind = re.split(r"[:：]", part, maxsplit=1)
        mapped = _ABSENCE.get(kind.strip())
        if mapped and label.strip():
            found[label.strip()] = mapped
    return found


def _unpaid_dates(roster_dates, absence_labels, absence):
    """Roster NPL days, then no-punch days confirmed as unpaid, in date order."""
    labels = [part.strip() for part in _text(roster_dates).split("、") if part.strip()]
    labels += [label for label in absence_labels if absence.get(label) == "unpaid" and label not in labels]
    return "、".join(sorted(labels, key=lambda label: _day_order(label.split("(")[0])))


def absence_text(choices):
    return "、".join(f"{label}:{kind}" for label, kind in choices.items())


def parse_worked_time(text):
    """`18/11:normal、19/11:30/15` into {label: (late, early)}. normal is on time."""
    found = {}
    for part in re.split(r"[、,;；\n]", _text(text)):
        match = re.fullmatch(r"\s*(\d{1,2}/\d{1,2})\s*[:：]\s*(normal|\d+\s*/\s*\d+)\s*", part, re.I)
        if not match:
            continue
        body = match.group(2)
        if body.lower() == "normal":
            found[match.group(1)] = (0, 0)
        else:
            late, early = body.split("/")
            found[match.group(1)] = (int(late), int(early))
    return found


def update_worked_time(text, updates):
    """Merge `{label: 'normal' or '30/15' or ''}` into the stored text. '' removes that day."""
    marks = {}
    for part in re.split(r"[、,;；\n]", _text(text)):
        match = re.fullmatch(r"\s*(\d{1,2}/\d{1,2})\s*[:：]\s*(\S+)\s*", part)
        if match:
            marks[match.group(1)] = match.group(2)
    for label, body in updates.items():
        if body:
            marks[label] = body
        else:
            marks.pop(label, None)
    return "、".join(f"{label}:{body}" for label, body in marks.items())


def payable_late(days):
    """Minutes of 10 or more are deducted from salary. Shorter days are not printed on the slip."""
    from payroll.core.money import PAY_DEDUCT_MINUTES
    return [(label, int(minutes)) for label, minutes in days if int(minutes) >= PAY_DEDUCT_MINUTES]


def worked_charges(absence, text):
    """Minutes typed for a no-punch day that counts as worked. Unpaid and sick days add nothing."""
    late = {}
    early = {}
    worst = 0
    for label, (late_mins, early_mins) in parse_worked_time(text).items():
        if absence.get(label) != "worked":
            continue
        if late_mins:
            late[label] = late_mins
            worst = max(worst, late_mins)
        if early_mins:
            early[label] = early_mins
    order = lambda item: _day_order(item[0])
    return sorted(late.items(), key=order), sorted(early.items(), key=order), worst


def worked_hour_summary(absence, text):
    """Hours saved for a confirmed no-punch day. A normal day is 9.5; late and early minutes come off it."""
    from payroll.core.config import HOUR_STANDARD

    parts = []
    for label, (late_mins, early_mins) in parse_worked_time(text).items():
        if absence.get(label) != "worked":
            continue
        hours = max(0.0, float(HOUR_STANDARD) - (late_mins + early_mins) / 60.0)
        shown = f"{hours:.2f}".rstrip("0").rstrip(".")
        parts.append((label, f"{label} {shown}小時"))
    parts.sort(key=lambda item: _day_order(item[0]))
    return "、".join(shown for _label, shown in parts)


def charge_worked(late_rule, absence, text, late_days, early_days, late_worst):
    """Add those minutes to the salary deduction. Admin staff are not charged."""
    if not late_rule:
        return list(late_days), list(early_days), late_worst
    extra_late, extra_early, extra_worst = worked_charges(absence, text)
    late_days = sorted([*late_days, *extra_late], key=lambda item: _day_order(item[0]))
    early_days = sorted([*early_days, *extra_early], key=lambda item: _day_order(item[0]))
    if extra_worst:
        late_worst = max(late_worst or 0, extra_worst)
    return late_days, early_days, late_worst


CCTV_UNSURE = -1
CCTV_COVER = -2


def _cctv_mark(token):
    if token == "?":
        return CCTV_UNSURE
    if token == "c":
        return CCTV_COVER
    return int(token)


def parse_cctv(text):
    """`2/11:15、5/11:0、7/11:?、1/11:c` into {label: minutes}.

    0 is on time. -1 is not sure. -2 is made up with 補鐘, not a real lateness.
    """
    found = {}
    for part in re.split(r"[、,;；\n]", _text(text)):
        match = re.fullmatch(r"\s*(\d{1,2}/\d{1,2})\s*[:：]\s*(\?|c|\d+)\s*", part)
        if match:
            found[match.group(1)] = _cctv_mark(match.group(2))
    return found


def cctv_text(marks):
    parts = []
    for label, minutes in marks.items():
        number = int(minutes)
        if number == CCTV_UNSURE:
            shown = "?"
        elif number == CCTV_COVER:
            shown = "c"
        else:
            shown = str(number)
        parts.append(f"{label}:{shown}")
    return "、".join(parts)


def _cctv_set_aside(minutes):
    return int(minutes) in (CCTV_UNSURE, CCTV_COVER)


def cctv_days(text):
    """Flagged days from attendance: [(label, what DAKA shows)]."""
    found = []
    for part in _text(text).split("、"):
        match = re.match(r"\s*(\d{1,2}/\d{1,2})\s*(.*)", part)
        if match:
            found.append((match.group(1), match.group(2).strip()))
    return found


def _day_order(label):
    day, month = (int(part) for part in label.split("/"))
    return month, day


def late_charges(late_text, flagged_text, marks):
    """Late minutes to charge per day, the flagged days still waiting for CCTV, and the worst lateness.

    A flagged day uses the CCTV minutes once they are saved. Until then it is
    not charged, but it still counts against the attendance bonus.
    A 補鐘 tick is spent from overtime instead, for lateness and early leave alike.
    """
    flagged = dict(cctv_days(flagged_text))
    parts = _minute_parts(late_text)
    charged = {}
    pending = []
    worst = 0
    for label, minutes in parts:
        if marks.get(label) == CCTV_COVER:
            continue
        if label in flagged:
            if label not in marks:
                pending.append(label)
                worst = max(worst, minutes)
                continue
            if _cctv_set_aside(marks[label]):
                continue
            minutes = marks[label]
        worst = max(worst, minutes)
        if minutes > 0:
            charged[label] = charged.get(label, 0) + minutes
    seen = {label for label, _minutes in parts}
    for label in flagged:
        if label in seen:
            continue
        if label not in marks:
            pending.append(label)
            continue
        if _cctv_set_aside(marks[label]):
            continue
        worst = max(worst, marks[label])
        if marks[label] > 0:
            charged[label] = marks[label]
    days = sorted(charged.items(), key=lambda item: _day_order(item[0]))
    return days, pending, worst


def early_charges(flagged_text, marks):
    """Minutes left early per day, from CCTV, for days with no real clock-out. Unchecked days wait."""
    days = []
    pending = []
    for label, _shown in cctv_days(flagged_text):
        if label not in marks:
            pending.append(label)
        elif _cctv_set_aside(marks[label]):
            continue
        elif marks[label] > 0:
            days.append((label, marks[label]))
    return days, pending


def cover_items(late_text, early_text, late_marks, early_marks):
    """Days ticked as 補鐘, late and early leave, with the minutes overtime has to cover."""
    late_marks = late_marks or {}
    early_marks = early_marks or {}
    items = [(label, int(minutes), "late") for label, minutes in _minute_parts(late_text) if late_marks.get(label) == CCTV_COVER]
    items += [(label, int(minutes), "early") for label, minutes in _minute_parts(early_text) if early_marks.get(label) == CCTV_COVER]
    items.sort(key=lambda item: (*_day_order(item[0]), 0 if item[2] == "late" else 1))
    return items


def spend_overtime(items, ot_minutes):
    """Spend overtime on 補鐘 days, earliest first.

    Returns the minutes still short `(label, minutes, side, original minutes)`,
    the overtime minutes left, and the overtime minutes used.
    A day is short only after the overtime has run out.
    """
    left = max(0, int(ot_minutes or 0))
    short = []
    used = 0
    for label, minutes, side in items:
        minutes = int(minutes)
        if minutes <= 0:
            continue
        if left >= minutes:
            left -= minutes
            used += minutes
            continue
        used += left
        short.append((label, minutes - left, side, minutes))
        left = 0
    return short, left, used


def cover_outcome(late_text, early_text, late_marks, early_marks, ot_minutes, extra_late=()):
    """補鐘 against one overtime balance. Lateness and early leave share the same overtime."""
    items = cover_items(late_text, early_text, late_marks, early_marks)
    seen = {label for label, _minutes, side in items if side == "late"}
    for label, minutes in extra_late:
        if label not in seen:
            items.append((label, int(minutes), "late"))
    items.sort(key=lambda item: (*_day_order(item[0]), 0 if item[2] == "late" else 1))
    short, remaining, used = spend_overtime(items, ot_minutes)
    return {"items": items, "short": short, "remaining": remaining, "used": used, "pool": max(0, int(ot_minutes or 0))}


def cover_sentence(result):
    """One line for the review card. Blank when nothing was ticked as 補鐘."""
    if not result or not result.get("items"):
        return ""
    gross = result["used"] + sum(minutes for _label, minutes, _side, _original in result["short"])
    if result["short"]:
        gap = sum(minutes for _label, minutes, _side, _original in result["short"])
        return (
            f"補鐘 {_same_unit(gross)}。加班 {_same_unit(result['pool'])}。"
            f"尚欠 {_same_unit(gap)}，這段照扣薪，加班費計 0。"
        )
    return (
        f"補鐘 {_same_unit(result['used'])}。加班 {_same_unit(result['pool'])}。"
        f"補完後加班剩 {_same_unit(result['remaining'])}。"
    )


def cover_slip_lines(items):
    """One payslip line per ticked 補鐘 day, after the overtime hours."""
    lines = []
    for label, minutes, side in items:
        word = "遲到" if side == "late" else "早退"
        lines.append(f"{label} {word} {int(minutes)} 分鐘　補鐘")
    return lines


def _cover_ot_text(text, gross_hours, net_hours, cover_lines=(), rewrite=True):
    """Show the overtime the payslip pays after 補鐘 has spent some of it."""
    lines = [line for line in _text(text).splitlines() if line.strip()]
    if rewrite:
        spent = max(0.0, float(gross_hours or 0) - float(net_hours or 0))
        first = f"OT (Hours): {_hour_text(gross_hours)} – {_hour_text(spent)} = {_hour_text(net_hours)}"
        if not lines:
            lines = [first]
        else:
            lines[0] = first
    for line in cover_lines:
        if line not in lines:
            lines.append(line)
    return "\n".join(lines)


def _link_office(pay_table, facts, book="admin"):
    """Fill a blank roster name when one roster spelling matches. Never overwrite one that is set."""
    if facts is None or facts.empty or "name" not in facts.columns:
        return pay_table
    names = sorted({_text(value) for value in facts["name"] if _text(value)})
    changed = False
    if "roster_name" not in pay_table.columns:
        pay_table["roster_name"] = ""
    pay_table["roster_name"] = pay_table["roster_name"].astype("object")
    for index, person in pay_table.iterrows():
        if _text(person.get("roster_name")):
            continue
        matched = match_roster_name(_text(person.get("slip_name")), "", "", names)
        if not matched:
            continue
        pay_table.at[index, "roster_name"] = matched
        changed = True
    if changed:
        pay_table.to_excel(pay_table_path(book), index=False)
    return pay_table


def _roster_spelling(pay_table, facts):
    """Use the roster's own spelling when the saved roster name differs by one variant character."""
    from payroll.core.names import chinese

    if facts is None or facts.empty or "name" not in facts.columns or "roster_name" not in pay_table.columns:
        return pay_table
    names = {_text(value) for value in facts["name"] if _text(value)}
    by_form = {}
    for name in names:
        if chinese(name):
            by_form.setdefault(chinese(name), set()).add(name)
    pay_table = pay_table.copy()
    for index, person in pay_table.iterrows():
        saved = _text(person.get("roster_name"))
        if not saved or saved in names:
            continue
        found = by_form.get(chinese(saved), set())
        if len(found) == 1:
            pay_table.at[index, "roster_name"] = next(iter(found))
    return pay_table


def _earlier_bonuses(booked, book):
    """{staff_id: bonus} for an earlier month that has no closing balance with the bonus in it.

    The stored draft is used when there is one. Otherwise the month is built once and its
    bonuses kept in the database until its daily facts change, so a save does not rebuild it.
    """
    import sqlite3

    from payroll.ingest import store

    def amounts(frame):
        return {_text(staff_id): _num(bonus) for staff_id, bonus in zip(frame["staff_id"], frame["bonus"])}

    try:
        stored = store.get_frame("draft", booked["key"], book)
        if stored is not None and {"staff_id", "bonus"} <= set(stored.columns):
            return amounts(stored)
        facts = booked["system"] / "daily_facts.xlsx"
        stamp = store.file_stamp(facts)
        if stamp is None:
            return None
        saved_key = f"earned:{booked['key']}:{book}"
        saved = store.load_json(saved_key)
        if saved and saved.get("stamp") == list(stamp):
            return saved.get("amounts") or {}
        found = amounts(build_draft(booked))
        store.save_json(saved_key, {"stamp": list(stamp), "amounts": found})
        return found
    except (OSError, sqlite3.Error):
        return None


_CLOSING = {}


def _closing_frame(path):
    """A closing balance file, read once until it is saved again."""
    try:
        stat = path.stat()
    except OSError:
        return None
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    if key not in _CLOSING:
        frame = pd.read_excel(path)
        for column in ("staff_id", "employee_no"):
            if column in frame.columns:
                frame[column] = frame[column].map(_text)
        for old in [old for old in _CLOSING if old[0] == key[0]]:
            del _CLOSING[old]
        _CLOSING[key] = frame
    return _CLOSING[key]


def _month_earned(info, month, staff_id, employee_no):
    """Bonus earned in an earlier month of this quarter. Missing history counts as 0."""
    book = info.get("book", "bg")
    key = (book, int(info["year"]), int(month), _text(staff_id))
    if key in _EARNED:
        return _EARNED[key]
    booked = book_info(parse_month(f"{info['year']}-{int(month):02d}"), book)
    suffix = booked.get("balance_suffix", "")
    path = home() / "data" / "balances" / f"{info['year']}_{int(month):02d}_close{suffix}.xlsx"
    amount = None
    frame = _closing_frame(path)
    if frame is not None:
        if "staff_id" in frame.columns and "bonus_earned" in frame.columns:
            rows = frame[frame["staff_id"] == _text(staff_id)]
            if rows.empty and "employee_no" in frame.columns:
                rows = frame[frame["employee_no"] == _text(employee_no)]
            if not rows.empty:
                amount = _num(rows.iloc[0]["bonus_earned"])
    draft_key = (book, int(info["year"]), int(month))
    if amount is None and draft_key not in _BUILDING:
        if draft_key not in _EARLIER_DRAFTS:
            _EARLIER_DRAFTS[draft_key] = _earlier_bonuses(booked, book)
        earlier = _EARLIER_DRAFTS[draft_key]
        if earlier is not None:
            amount = earlier.get(_text(staff_id), 0)
    amount = 0 if amount is None else amount
    _EARNED[key] = amount
    return amount


def quarter_history(info, staff_id, employee_no):
    """(month, earned) for the earlier months of this quarter."""
    month = int(info["month"])
    start = ((month - 1) // 3) * 3 + 1
    return [(earlier, _month_earned(info, earlier, staff_id, employee_no)) for earlier in range(start, month)]


def _absent_memo(adj, sick_hours):
    text = _text(adj.absent_text)
    if sick_hours:
        extra = f"病假 {sick_hours:g} 小時"
        text = f"{text}\n{extra}".strip() if text else extra
    return text


def _bonus_reason(bonus_ok, partial, worst_late, detected, unpaid_days, sick_days, pending):
    if not bonus_ok:
        return "不適用（內地勞工、寫字樓或兼職）"
    if partial:
        return "不是完整月份"
    if float(worst_late or 0) > LATE_GRACE_MINUTES:
        return f"遲到超過 {LATE_GRACE_MINUTES} 分鐘（{detected.get('late_dates', '')}）"
    if detected.get("early_mins"):
        return f"有早退（{detected.get('early_dates', '')}）"
    if float(unpaid_days or 0) > 0 or float(sick_days or 0) > 0:
        return "有無薪假或病假"
    if pending:
        return "有缺勤未確認（" + "、".join(pending) + "）"
    if detected.get("missing_days"):
        return "有缺卡"
    return ""


def _override(value):
    if _is_blank(value):
        return None
    return float(value)


UTILITIES_UNTIL = (2026, 10)


def utilities_charged(info):
    """Water and electricity come off pay up to October 2026. After that staff pay the bills themselves."""
    if not info or not info.get("year") or not info.get("month"):
        return True
    return (int(info["year"]), int(info["month"])) <= UTILITIES_UNTIL


def chosen_charge(override, standing):
    """A typed water or electricity amount replaces the standing charge, including 0."""
    picked = _override(override)
    if picked is None:
        return _num(standing)
    return picked


def _picked_number(typed, roster_value):
    """A blank adjustment cell means: use the roster."""
    if _is_blank(typed):
        return _num(roster_value)
    return _num(typed)


def _picked_text(typed, roster_value):
    if _is_blank(typed):
        return _text(roster_value)
    return _text(typed)


def _hours_paid(adj, detected_hours):
    if adj is None or _is_blank(adj.get("ot_hours_paid")):
        return detected_hours
    return _num(adj.get("ot_hours_paid"))


def _annual_closing(opening_row, taken):
    labels = []
    openings = []
    for index in (1, 2):
        label = _text(opening_row.get(f"al_{index}_label"))
        days = opening_row.get(f"al_{index}_opening")
        if label:
            labels.append(label)
            openings.append(_num(days))
    remaining = float(taken or 0)
    closings = list(openings)
    for index in range(len(closings) - 1, -1, -1):
        used = min(closings[index], remaining)
        closings[index] -= used
        remaining -= used
    return labels, closings


def _empty_balance():
    return pd.Series({
        "opening_rest": 0,
        "al_1_label": "",
        "al_1_opening": "",
        "al_2_label": "",
        "al_2_opening": "",
    })


MAINLAND_SHEET = "內地勞工"


def staff_scheme(record, stored):
    """Mainland or local comes from the staff file's sheet; the pay table only decides MPF or no MPF."""
    stored = _text(stored) or "mpf"
    sheet = _text(record.get("sheet")) if record is not None else ""
    if sheet == MAINLAND_SHEET:
        return "rent"
    if sheet and stored == "rent":
        return "mpf"
    return stored


def _display_name(record, fallback):
    if record is None:
        return fallback
    english = _text(record.get("name_en"))
    chinese_name = _text(record.get("name_zh"))
    if english and chinese_name:
        return f"{english} {chinese_name}"
    return chinese_name or english or fallback


def _index_staff(staff, employed):
    """Prefer the row that is employed this month when an employee number is reused."""
    work = staff.copy()
    work["_employed"] = employed.reindex(staff.index).fillna(False).astype(bool).to_numpy()
    by_number = {}
    for _, record in work.sort_values("_employed").iterrows():
        by_number[record["employee_no"]] = record.drop(labels=["_employed"])
    return by_number


def _planned_last(info, employee_no):
    raw = (info.get("leave_until") or {}).get(employee_no)
    if raw is None:
        return None
    from payroll.staff.staff import _as_date
    return _as_date(raw)


def _window_until(record, info, last):
    """Employment window ending on a chosen last day, including a future last day."""
    start, end = _month_bounds(info)
    if last is None or last < start or last > end:
        return None
    from payroll.staff.staff import _as_date
    joined = _as_date(record.get("join_date")) if record is not None else None
    if joined is not None and joined > last:
        return None
    first = start if joined is None or joined < start else joined
    if first > last:
        return None
    return first, last


def _employment_window(record, info, employee_no):
    planned = _planned_last(info, employee_no)
    if planned is not None and record is not None:
        return _window_until(record, info, planned)
    if record is not None:
        return employed_window(record, info)
    return None


def _month_bounds(info):
    return date(info["year"], info["month"], 1), date(info["year"], info["month"], info["days"])


def _partial(window, info):
    return window is not None and window != _month_bounds(info)


def salary_segments(current, changes, month_start, first, last):
    """[(from, to, monthly salary)] covering first..last.

    The pay table holds the newest salary. A day before a dated change that starts
    after the month's first day is paid at that change's old salary.
    """
    pending = sorted(
        ((day, old) for day, old, _new in changes or () if day > month_start),
        key=lambda item: item[0],
    )
    segments = []
    day = first
    while day <= last:
        rate = next((old for start, old in pending if start > day), current)
        if segments and segments[-1][2] == rate and segments[-1][1] == day - timedelta(days=1):
            segments[-1] = (segments[-1][0], day, rate)
        else:
            segments.append((day, day, rate))
        day += timedelta(days=1)
    return segments


def split_basic(segments, month_days):
    """Basic pay for the segments, and one formula line each when the salary changed in the month."""
    if not segments:
        return 0.0, ""
    if len(segments) < 2:
        start, end, rate = segments[0]
        return round_money(rate / month_days * ((end - start).days + 1)), ""
    parts = [
        (start, end, rate, (end - start).days + 1, round_money(rate / month_days * ((end - start).days + 1)))
        for start, end, rate in segments
    ]
    lines = [
        f"{start.day}/{start.month}\u2013{end.day}/{end.month}: (${rate:,.0f}/{month_days}*{count}) = ${amount:,.2f}"
        for start, end, rate, count, amount in parts
    ]
    return round_money(sum(amount for *_rest, amount in parts)), "\n".join(lines)


def _leaves_in(window, record, planned, contract_ends):
    """The last working day falls in this month, the month's last day included."""
    if window is None or record is None:
        return False
    from payroll.staff.staff import _as_date
    left = _as_date(record.get("leave_date"))
    inside = [day for day in (left, planned) if day is not None and window[0] <= day <= window[1]]
    return bool(inside) or contract_ends


def _partial_note(record, window, planned=False):
    first, last = window
    counted = (last - first).days + 1
    from payroll.staff.staff import _as_date
    left = _as_date(record.get("leave_date")) if record is not None else None
    from payroll.staff.contracts import term_cutoff
    contract = term_cutoff(record, last) if record is not None else None
    if planned or (left is not None and left <= last):
        title = "本月離職"
    elif contract is not None and contract <= last:
        title = "合約完結"
    else:
        title = "本月入職"
    return (
        f"{title}：只計 {first.day}/{first.month}\u2013{last.day}/{last.month} 基本薪金"
        f"（{counted} 天）。未用年假按日薪計入薪金。獎金請在「獎金」輸入。"
    )


def final_bonus_paid(leaving, payout_month, prior_total, leaver_choice, earned, typed, resigning):
    """The bonus paid on this slip. A typed 獎金 is added once when the person is leaving."""
    prior = float(prior_total or 0)
    if leaving:
        paid = prior if leaver_choice == "pay" else 0.0
        if typed:
            paid = round_money(paid + float(typed))
        return paid
    if payout_month:
        return round_money(prior + float(earned or 0))
    if resigning and typed:
        return round_money(float(typed))
    return 0.0


def _period_text(info, window):
    if window is None or not _partial(window, info):
        return info["period_text"]
    first, last = window
    counted = (last - first).days + 1
    return (
        f"{first.day:02d}/{first.month:02d}/{first.year} \u2013 "
        f"{last.day:02d}/{last.month:02d}/{last.year} ({counted} Days)"
    )


def owner_rows(frame):
    """Rows for owners who enter their own pay. They never wait for 批准."""
    if frame is None or "owner_pay" not in getattr(frame, "columns", []):
        return pd.Series(False, index=getattr(frame, "index", None), dtype=bool)
    return frame["owner_pay"].map(lambda value: str(value).strip().lower() in {"true", "1", "1.0", "y"})


def _varying_pay(record, slip_name):
    texts = [_text(slip_name)]
    if record is not None:
        texts.append(_text(record.get("name_zh")))
    return any(name in text for text in texts for name in VARYING_PAY)


def _roster_names_on_payroll():
    from payroll.staff.staff import pay_table_path
    names = set()
    for book_name in ("bg", "md", "admin"):
        path = pay_table_path(book_name)
        if not path.exists():
            continue
        table = pd.read_excel(path)
        if "roster_name" not in table.columns:
            continue
        names.update(_text(value) for value in table["roster_name"])
    names.discard("")
    return names


def _clip_facts(facts, windows):
    """Drop shifts outside a leaver's or new joiner's employed days."""
    if facts is None or len(facts) == 0 or not windows:
        return facts
    dates = pd.to_datetime(facts["date"], errors="coerce")
    names = facts["name"].map(_text)
    keep = pd.Series(True, index=facts.index)
    for name, window in windows.items():
        mask = names.eq(name)
        if not mask.any():
            continue
        keep.loc[mask] = (
            (dates.loc[mask] >= pd.Timestamp(window[0]))
            & (dates.loc[mask] <= pd.Timestamp(window[1]))
        )
    return facts.loc[keep].copy()


def _lookup_balance(opening, staff_id, employee_no):
    if opening is None or opening.empty:
        return None
    if employee_no and "employee_no" in opening.columns:
        hits = opening[opening["employee_no"].map(_text) == employee_no]
        if not hits.empty:
            return hits.iloc[0]
    if staff_id and "staff_id" in opening.columns:
        hits = opening[opening["staff_id"].map(_text) == staff_id]
        if not hits.empty:
            return hits.iloc[0]
    return None


def _blank_row(name, shops, problem, roster_name=""):
    return {
        "employee_no": "",
        "staff_id": "",
        "slip_name": name,
        "name_en": "",
        "name_zh": "",
        "roster_name": roster_name,
        "department": "",
        "position": "",
        "join_date": "",
        "shops": shops,
        "basic_salary": 0,
        "scheme": "",
        "rent": 0,
        "water": 0,
        "electricity": 0,
        "unpaid_days": 0,
        "unpaid_amount": 0,
        "other_income": 0,
        "stated_extra": 0,
        "ot_pay": 0,
        "manual_delta": 0,
        "subtotal": 0,
        "mpf_employee": 0,
        "mpf_employer": 0,
        "net": 0,
        "bonus": 0,
        "bonus_ok": False,
        "allowance_desc": "",
        "allowance_amount": 0,
        "allowance_section": "",
        "allowance_note": "",
        "opening_rest": 0,
        "rest_entitlement": 0,
        "statutory_days": 0,
        "roster_rest_days": 0,
        "taken_rest": 0,
        "taken_dates": "",
        "unused_rest": 0,
        "unused_rest_calc": 0,
        "sick_days": 0,
        "annual_taken": 0,
        "birthday_days": 0,
        "al_1_label": "",
        "al_1_days": "",
        "al_2_label": "",
        "al_2_days": "",
        "absent_days": 0,
        "absent_mins": 0,
        "absent_text": "",
        "late_deduct_mins": 0,
        "late_deduct_text": "",
        "late_buffer_text": "",
        "early_buffer_text": "",
        "early_deduct_mins": 0,
        "early_deduct_text": "",
        "cctv_dates": "",
        "cctv_late": "",
        "cctv_out_dates": "",
        "cctv_early": "",
        "cctv_pending": "",
        "absence_choices": "",
        "worked_time": "",
        "worked_hours": "",
        "hours_only": "",
        "late_mins_detected": 0,
        "early_mins_detected": 0,
        "ot_hours_detected": 0,
        "ot_text": "",
        "ot_suggest": "",
        "ot_days": "",
        "ot_refused": "",
        "salary_reference": "",
        "ot_choice": "",
        "ot_hours_paid": "",
        "bonus_override": "",
        "note": "",
        "missing_days": 0,
        "roster_days": "",
        "days_worked": 0,
        "missing_text": "",
        "late_text": "",
        "early_text": "",
        "wrong_text": "",
        "day_off_text": "",
        "leave_text": "",
        "roster_unpaid": 0,
        "roster_sick": 0,
        "roster_annual": 0,
        "roster_birthday": 0,
        "roster_rest": 0,
        "roster_rest_dates": "",
        "wrong_site_days": 0,
        "review": problem,
        "approved": "",
        "pay_this": False,
        "show_on_review": False,
        "show_not_on_slip": True,
    }


def _shown_rent(person):
    """10% of basic salary. The month's deductions are taken off when the slip is built."""
    if _text(person.get("scheme")) != "rent":
        return 0
    return mainland_rent(person.get("basic_salary"), 0)


def _shown_allowances(person):
    """Two typed amounts. An old single allowance stays as one total until it is split."""
    if not _is_blank(person.get("transport_amount")) or not _is_blank(person.get("health_amount")):
        return _num(person.get("transport_amount")), _num(person.get("health_amount"))
    desc = _text(person.get("allowance_desc"))
    amount = _num(person.get("allowance_amount"))
    health = "健康" in desc or "Health" in desc
    transport = "交通" in desc or "Transport" in desc
    if health and not transport:
        return 0, amount
    return amount, 0


def pay_sheet_stamp(book):
    """Changes when the pay table file or the staff database is saved."""
    from payroll.staff.staff import pay_table_path
    from payroll.staff.store import revision

    try:
        saved = pay_table_path(book).stat().st_mtime_ns
    except OSError:
        saved = 0
    return f"{saved}:{revision()}"


def pay_sheet_rows(staff, pay_table, info=None):
    employed = employed_in(staff, info) if info is not None else staff["active"]
    by_number = _index_staff(staff, employed)
    rows = []
    paid = paid_numbers()
    for _, person in pay_table.iterrows():
        employee_no = _text(person.employee_no)
        paid.add(employee_no)
        record = by_number.get(employee_no)
        left = record is None or employed_window(record, info) is None if info is not None else (
            record is None or not bool(record["active"])
        )
        transport, health = _shown_allowances(person)
        scheme = staff_scheme(record, person.scheme)
        rows.append({
            "employee_no": employee_no,
            "slip_name": _display_name(record, _text(person.slip_name)),
            "problem": LEFT if left else "",
            "roster_name": _text(person.roster_name),
            "basic_salary": person.basic_salary,
            "scheme": scheme,
            "rent_amount": _shown_rent({**person.to_dict(), "scheme": scheme}),
            "water": 0 if scheme != "rent" else person.water,
            "electricity": 0 if scheme != "rent" else person.get("electricity"),
            "bonus_eligible": person.bonus_eligible,
            "rest_days_month": person.rest_days_month,
            "allowance_desc": _text(person.allowance_desc),
            "transport_amount": transport,
            "health_amount": health,
            "allowance_section": _text(person.allowance_section),
            "allowance_note": _text(person.allowance_note),
        })
    from payroll.core.settings import no_monthly_pay
    outside_monthly = no_monthly_pay()
    for _, record in staff[employed & ~staff["part_time"]].iterrows():
        if record["employee_no"] in paid or record["employee_no"] in outside_monthly:
            continue
        rows.append({
            "employee_no": record["employee_no"],
            "slip_name": _display_name(record, record["employee_no"]),
            "problem": NEW_JOINER,
            "roster_name": "",
            "basic_salary": None,
            "scheme": staff_scheme(record, "") if _text(record.get("sheet")) == MAINLAND_SHEET else "",
            "rent_amount": 0,
            "water": 0,
            "electricity": 0,
            "bonus_eligible": None,
            "rest_days_month": None,
            "allowance_desc": "",
            "transport_amount": 0,
            "health_amount": 0,
            "allowance_section": "",
            "allowance_note": "",
        })
    return pd.DataFrame(rows)


def _dump_detected(detected):
    """Attendance facts for one person, saved on the draft so a later save can reprice without DAKA."""
    import json

    def fix(value):
        if isinstance(value, tuple):
            return [fix(item) for item in value]
        if isinstance(value, list):
            return [fix(item) for item in value]
        if isinstance(value, dict):
            return {key: fix(item) for key, item in value.items()}
        if isinstance(value, float) and value != value:
            return None
        return value

    return json.dumps(fix(dict(detected)), ensure_ascii=False)


def _load_detected(text):
    import json
    if not text or str(text).lower() == "nan":
        return None
    try:
        return json.loads(str(text))
    except json.JSONDecodeError:
        return None


def price_person(
    info, book, person, by_number, opening, line_by_id, summaries,
    days, duplicate_ids, early_ids, early_numbers, outside_monthly,
):
    """One payroll row from the attendance summary and this person's adjustments."""
    from payroll.pay.early import EARLY_NOTE, include_in_month_pay
    staff_id = _text(person.staff_id)
    employee_no = _text(person.employee_no)
    record = by_number.get(employee_no)
    window = _employment_window(record, info, employee_no)
    if window is None and record is None:
        window = _month_bounds(info)
    left = record is not None and window is None
    planned = _planned_last(info, employee_no)
    missing_record = record is None
    adj = line_by_id.get(staff_id)
    if adj is None:
        adj = pd.Series(blank_adjustment(person))
    bal = _lookup_balance(opening, staff_id, employee_no)
    if bal is None:
        bal = _empty_balance()
    roster_name = _text(person.roster_name)
    detected = summaries.get(roster_name, empty_summary()) if roster_name else empty_summary()
    manual_case = employee_no in MANUAL_PAY
    if manual_case:
        detected = empty_summary()
    raw_detected = copy.deepcopy(detected)
    detected = copy.deepcopy(raw_detected)
    if book == "admin":
        detected = no_overtime(detected)
    all_overtime = "" if left or manual_case else suggest_ot(detected)
    ot_refused = [] if left else parse_ot_refused(adj.get("ot_refused"))
    detected = refuse_overtime(detected, set(ot_refused))
    full_basic = _num(person.basic_salary)
    partial = (not left) and _partial(window, info)
    basic = 0 if left else (full_basic if not partial else round_money(full_basic / days * ((window[1] - window[0]).days + 1)))
    salary_split = ""
    if not left and window is not None:
        from payroll.staff.staff_write import dated_salary_changes
        segments = salary_segments(
            full_basic, dated_salary_changes().get(employee_no, []), _month_bounds(info)[0], *window,
        )
        if segments and (len(segments) > 1 or abs(segments[-1][2] - full_basic) > 0.009):
            full_basic = segments[-1][2]
            basic, salary_split = split_basic(segments, days)
            if not salary_split and not partial:
                basic = full_basic
    scheme = staff_scheme(record, person.scheme)
    punch_missing = _text(detected.get("missing_dates"))
    absence_labels = [part.strip() for part in _text(detected.get("absent_dates")).split("、") if part.strip()]
    absence = parse_absence_choices(adj.get("absence_choices"))
    punch_missing = "、".join(
        part.strip() for part in punch_missing.split("、")
        if part.strip() and absence.get(part.strip()) not in {"unpaid", "sick"}
    )
    pending_absence = [label for label in absence_labels if label not in absence]
    confirmed_unpaid = sum(1 for label in absence_labels if absence.get(label) == "unpaid")
    confirmed_sick = sum(1 for label in absence_labels if absence.get(label) == "sick")
    confirmed_worked = sum(1 for label in absence_labels if absence.get(label) == "worked")
    if not left and (confirmed_unpaid or confirmed_sick or confirmed_worked or pending_absence):
        detected = dict(detected)
        still = [
            part for part in _text(detected.get("missing_dates")).split("、")
            if part.strip() and part.strip() not in absence
        ]
        detected["missing_dates"] = "、".join(still)
        detected["missing_days"] = len([part for part in still if part])
        detected["unpaid_days"] = _num(detected.get("unpaid_days")) + confirmed_unpaid
        detected["sick_days"] = _num(detected.get("sick_days")) + confirmed_sick
        detected["days_worked"] = _num(detected.get("days_worked")) + confirmed_worked
    unpaid_days = 0 if left else _picked_number(adj.unpaid_days, detected["unpaid_days"])
    sick_days = 0 if left else _picked_number(adj.sick_days, detected["sick_days"])
    sick_hours = 0 if left else _num(adj.get("sick_hours"))
    charge_days = unpaid_days
    if not left and _is_blank(adj.unpaid_days):
        charge_days += sick_days
    unpaid = 0 if left else unpaid_amount(full_basic, days, charge_days) + overtime_pay(full_basic, days, sick_hours)
    salary_deduct_days = 0 if left else _num(adj.get("salary_deduct_days"))
    if salary_deduct_days:
        unpaid = round_money(unpaid + unpaid_amount(full_basic, days, salary_deduct_days))
    time_choice = _text(adj.get("time_choice"))
    cctv_marks = parse_cctv(adj.get("cctv_late"))
    out_marks = parse_cctv(adj.get("cctv_early"))
    cover_result = None
    late_rule = not left and not manual_case and book != "admin"
    late_days, cctv_pending, late_worst = [], [], None
    early_days, out_pending = [], []
    if late_rule:
        late_days, cctv_pending, late_worst = late_charges(
            detected.get("late_text"), detected.get("cctv_dates"), cctv_marks,
        )
        if time_choice == "forgot":
            cctv_pending = []
        early_days, out_pending = early_charges(detected.get("cctv_out_dates"), out_marks)
    if late_rule and not (partial and record is not None and (
        _as_date(record.get("leave_date")) is not None or planned is not None
    )):
        late_days, early_days, late_worst = charge_worked(
            True, absence, adj.get("worked_time"), late_days, early_days, late_worst,
        )
        seen_early = {label for label, _minutes in early_days}
        for label, minutes in _minute_parts(detected.get("early_text")):
            if label in out_marks or label in seen_early:
                continue
            early_days.append((label, minutes))
            seen_early.add(label)
    if late_rule:
        pool = 0 if left else int(round(float(_hours_paid(adj, detected.get("ot_hours")) or 0) * 60))
        extra_late = list(late_days) if time_choice == "cover" else []
        if extra_late:
            late_days = []
        cover_result = cover_outcome(
            detected.get("late_text"), detected.get("early_text"),
            cctv_marks, out_marks, pool, extra_late,
        )
    late_buffer = []
    early_buffer = []
    still_short = []
    late_days = payable_late(late_days)
    early_days = payable_late(early_days)
    if cover_result:
        from payroll.core.money import PAY_DEDUCT_MINUTES
        for label, minutes, side, _original in cover_result["short"]:
            if minutes < PAY_DEDUCT_MINUTES:
                continue
            (late_days if side == "late" else early_days).append((label, minutes))
            still_short.append(f"{label} {minutes}分鐘")
        late_days.sort(key=lambda item: _day_order(item[0]))
        early_days.sort(key=lambda item: _day_order(item[0]))
    slip_late = "" if left or book != "admin" else _text(adj.get("slip_late"))
    office_marked = [] if book != "admin" or left else office_slip_lates(detected.get("late_text"))
    if slip_late == "yes":
        late_buffer = list(office_marked)
    late_found = sum(minutes for _label, minutes in late_days)
    late_charged = late_found
    early_charged = sum(minutes for _label, minutes in early_days)
    auto_minutes = late_charged + early_charged
    salary_deduct_minutes = 0 if left else minutes_for_pay(book, adj.get("salary_deduct_minutes"))
    charged_minutes = salary_deduct_minutes or auto_minutes
    minute_amount = minute_deduction(full_basic, days, charged_minutes) if charged_minutes else 0
    if minute_amount:
        unpaid = round_money(unpaid + minute_amount)
    mainland = scheme == "rent"
    utilities = mainland and not left and utilities_charged(info)
    electricity = chosen_charge(adj.get("electricity_override"), person.get("electricity")) if utilities else 0
    water = chosen_charge(adj.get("water_override"), person.get("water")) if utilities else 0
    if left or not mainland:
        rent = 0
    else:
        rent = mainland_rent(basic, unpaid)
    mpf_income = basic
    if not left and book == "admin":
        mpf_income = round_money(max(0, basic - unpaid))
    mpf_ee = 0 if left else employee_mpf(mpf_income, scheme)
    mpf_er = 0 if left else employer_mpf(mpf_income, scheme)
    other_income = 0 if left else _num(adj.other_income)
    if left:
        paid_hours = 0
    elif cover_result and cover_result["items"]:
        paid_hours = cover_result["remaining"] / 60
    else:
        paid_hours = _hours_paid(adj, detected["ot_hours"])
    from payroll.staff.contracts import term_cutoff
    contract = term_cutoff(record, window[1]) if record is not None and window is not None else None
    contract_ends = contract is not None and window is not None and window[0] <= contract <= window[1]
    leaving = not left and _leaves_in(window, record, planned, contract_ends)
    if left or not pay_detected_overtime(adj.get("ot_choice"), leaving, office=book == "admin"):
        ot_pay = 0
    else:
        ot_pay = overtime_pay(full_basic, days, paid_hours)
    manual = 0 if left else _num(adj.manual_delta)
    subtotal = round_money(basic + other_income + ot_pay - rent - unpaid - water - electricity) if not left else 0
    # Office staff and owners have no monthly rest-day bank, so days off never carry as a debt.
    owner = _varying_pay(record, person.slip_name)
    banked = not left and book != "admin" and not owner
    opening_rest = _num(bal.opening_rest) if banked else 0
    entitlement = 0 if left or owner else rest_days_given(book, scheme, person.rest_days_month, info)
    joined = _as_date(record.get("join_date")) if record is not None else None
    month_start, month_end = _month_bounds(info)
    new_joiner = joined is not None and month_start <= joined <= month_end
    if banked and new_joiner:
        entitlement = float(math.floor(_num(detected.get("days_worked")) / 5))
    fewer_rest = False
    if banked and _num(bal.get("had_sick") if hasattr(bal, "get") else 0):
        entitlement = max(0, entitlement - 1)
        fewer_rest = True
    statutory = 0 if left or owner else _picked_number(adj.statutory_days, holiday_count(info, book))
    taken = 0 if left else _picked_number(adj.taken_rest, detected["rest_days"])
    rest_extra = 0 if book == "admin" else statutory
    unused_calc = unused_rest(opening_rest, entitlement, rest_extra, taken) if banked else 0
    unused = unused_calc if left or _override(adj.rest_override) is None else _override(adj.rest_override)
    part_time = record is not None and bool(record.get("part_time"))
    bonus_ok = (
        bool(int(_num(person.bonus_eligible)))
        and scheme != "rent"
        and book != "admin"
        and not part_time
    )
    worst_late = _worst_minutes(detected["late_dates"])
    if not worst_late and detected["late_mins"]:
        worst_late = detected["late_mins"]
    if late_worst is not None:
        worst_late = late_worst
    if left or manual_case or (partial and _override(adj.bonus_override) is None):
        bonus = 0
    else:
        bonus = attendance_bonus(
            bonus_ok,
            worst_late,
            _num(detected["early_mins"]) + early_charged,
            unpaid_days + (sick_days if _is_blank(adj.unpaid_days) else 0),
            _num(adj.absent_days) + len(pending_absence),
            _override(adj.bonus_override),
        )
    history = []
    payout_month = int(info["month"]) in BONUS_MONTHS
    if not left and book != "admin" and (payout_month or leaving):
        history = quarter_history(info, staff_id, employee_no)
    prior_total = sum(amount for _month, amount in history)
    shown_history = history
    if not history and not left and bonus_ok:
        shown_history = quarter_history(info, staff_id, employee_no)
    leaver_choice = _text(adj.get("bonus_leaver"))
    bonus_unanswered = bool(
        leaving and not manual_case and prior_total and leaver_choice not in {"pay", "skip"}
    )
    typed_bonus = 0 if left else (_override(adj.bonus_override) or 0)
    resigning = record is not None and (
        _as_date(record.get("leave_date")) is not None or planned is not None or contract_ends
    )
    bonus_paid = 0 if left else final_bonus_paid(
        leaving, payout_month, prior_total, leaver_choice, bonus, typed_bonus, resigning,
    )
    net = net_pay(basic, other_income, ot_pay, rent, unpaid, water, mpf_ee, manual, bonus_paid, electricity) if not left else 0
    labels, closings = _annual_closing(bal, 0 if left else _picked_number(adj.annual_taken, detected["annual_days"]))
    annual_taken = 0 if left else _picked_number(adj.annual_taken, detected["annual_days"])
    leave_days = 0.0
    for value in closings:
        try:
            leave_days += float(value or 0)
        except (TypeError, ValueError):
            continue
    if not _is_blank(adj.get("unused_annual_days")):
        leave_days = _num(adj.get("unused_annual_days"))
    elif leaving and not leave_days and _num(adj.get("annual_taken")):
        # The early-pay 年假 box was used for the unused days to be paid.
        leave_days = _num(adj.get("annual_taken"))
    leave_pay = 0.0 if left or not leaving else annual_leave_pay(full_basic, leave_days)
    if leave_pay:
        other_income = round_money(float(other_income or 0) + leave_pay)
    paid_early = _text(staff_id) in early_ids or bool(employee_no and employee_no in early_numbers)
    # November 2026 early leavers were paid before this rule and stay as issued.
    settled = paid_early and (int(info["year"]), int(info["month"])) == (2026, 11)
    rest_pay_days = (
        float(unused) if banked and leaving and unused > 0 and rest_payout_applies(info) and not settled else 0.0
    )
    rest_pay = annual_leave_pay(full_basic, rest_pay_days)
    if rest_pay:
        other_income = round_money(float(other_income or 0) + rest_pay)
    if not left and leaving:
        # Payment 收入: basic salary plus the other income lines. Allowances and deductions are outside it.
        income = float(basic or 0) + float(other_income or 0) + float(ot_pay or 0) + float(bonus_paid or 0)
        if manual > 0:
            income += manual
        mpf_income = round_money(max(0, income))
        mpf_ee = employee_mpf(mpf_income, scheme)
        mpf_er = employer_mpf(mpf_income, scheme)
    if not left and (leave_pay or leaving):
        subtotal = round_money(basic + other_income + ot_pay - rent - unpaid - water - electricity)
        net = net_pay(basic, other_income, ot_pay, rent, unpaid, water, mpf_ee, manual, bonus_paid, electricity)
    birthday_days = 0 if left else _picked_number(adj.birthday_days, detected["birthday_days"])
    taken_dates = "" if left else _picked_text(adj.taken_dates, detected["rest_dates"])
    flags = []
    varying = owner
    if varying:
        pass
    elif missing_record:
        flags.append(NOT_IN_STAFF)
    elif left:
        flags.append(LEFT)
    elif not roster_name:
        flags.append(NO_ROSTER_NAME)
    if partial:
        flags.append(_partial_note(record, window, planned=planned is not None))
    elif leaving:
        flags.append(
            f"本月離職：最後工作日 {window[1].day}/{window[1].month}，全月基本薪金。"
            "未用年假按日薪計入薪金。獎金請在「獎金」輸入。"
        )
    if rest_pay:
        flags.append(f"未用例假 {rest_pay_days:g} 日按日薪計入薪金 ${rest_pay:,.2f}。")
    if planned is not None and planned >= date.today() and not left:
        flags.append("未到最後工作日的更表，先按更表計算，不當作缺卡。")
    if fewer_rest:
        flags.append("上月有病假，本月休假少一天")
    if pending_absence:
        flags.append("缺勤未確認：" + "、".join(pending_absence))
    if employee_no in duplicate_ids:
        flags.append(f"{DUPLICATE} {employee_no}")
    if manual_case:
        flags.append(MANUAL_PAY[employee_no])
    elif not left:
        flags.extend(problem_lines(detected))
        reason = _bonus_reason(
            bonus_ok, partial, worst_late, detected, unpaid_days, sick_days, pending_absence,
        )
        if time_choice == "forgot" and str(reason).startswith("遲到"):
            reason = _bonus_reason(
                bonus_ok, partial, 0, detected, unpaid_days, sick_days, pending_absence,
            )
            bonus = 0 if left or manual_case or (partial and _override(adj.bonus_override) is None) else attendance_bonus(
                bonus_ok, 0, _num(detected["early_mins"]) + early_charged,
                unpaid_days + (sick_days if _is_blank(adj.unpaid_days) else 0),
                _num(adj.absent_days) + len(pending_absence),
                _override(adj.bonus_override),
            )
        override = _override(adj.bonus_override)
        if override is not None and reason:
            flags.append(
                f"舊糧單有勤工獎 ${override:g}，但按規則應為 $0（{reason}），已沿用舊糧單金額。"
            )
        elif reason and bonus_ok and override is None and not bonus:
            flags.append(f"本月沒有勤工獎：{reason}")
        clock = clock_review(
            detected.get("late_text"), detected.get("early_text"),
            detected.get("late_mins"), detected.get("early_mins"), detected.get("ot_hours"),
        )
        if late_rule:
            flagged = dict(cctv_days(detected.get("cctv_dates")))
            if cctv_pending:
                flags.append(
                    "請看 CCTV 核對上班時間："
                    + "、".join(f"{label}（{flagged.get(label) or '打卡不齊'}）" for label in cctv_pending)
                )
            flagged_out = dict(cctv_days(detected.get("cctv_out_dates")))
            if out_pending:
                flags.append(
                    "請看 CCTV 核對下班時間："
                    + "、".join(f"{label}（{flagged_out.get(label) or '下班缺卡'}）" for label in out_pending)
                )
            checked = [
                f"{label} 遲到 {cctv_marks[label]} 分鐘" if cctv_marks[label] else f"{label} 準時上班"
                for label in flagged
                if label in cctv_marks and not _cctv_set_aside(cctv_marks[label])
            ] + [
                f"{label} 早走 {out_marks[label]} 分鐘" if out_marks[label] else f"{label} 準時下班"
                for label in flagged_out
                if label in out_marks and not _cctv_set_aside(out_marks[label])
            ]
            unsure = (
                [f"{label}上班" for label in flagged if cctv_marks.get(label) == CCTV_UNSURE]
                + [f"{label}下班" for label in flagged_out if out_marks.get(label) == CCTV_UNSURE]
            )
            covered = (
                [f"{label}上班" for label in flagged if cctv_marks.get(label) == CCTV_COVER]
                + [f"{label}下班" for label in flagged_out if out_marks.get(label) == CCTV_COVER]
            )
            if checked:
                flags.append("CCTV 已核對：" + "、".join(checked))
            if unsure:
                flags.append("CCTV 不確定，不印糧單：" + "、".join(unsure))
            if covered and not still_short:
                flags.append("CCTV 補鐘，不扣薪、不印糧單：" + "、".join(covered))
        if still_short:
            flags.append("補鐘多過加班，不夠補的照扣：" + "、".join(still_short))
        if not late_rule and clock["forgot"]:
            if time_choice == "forgot":
                flags.append("已確認：過長遲到是忘記打上班卡，不算遲到。")
            elif time_choice == "real":
                flags.append("已確認：這是遲到。")
            else:
                flags.append("請確認遲到。過長的分鐘可能是忘記打上班卡。")
        if office_marked:
            shown = "、".join(f"{label} {minutes}分鐘" for label, minutes in office_marked)
            if slip_late == "yes":
                flags.append(f"已選擇：{shown} 印在糧單，不扣薪。")
            elif slip_late == "no":
                flags.append(f"已選擇：{shown} 不印糧單。")
            else:
                flags.append(f"寫字樓遲到 {OFFICE_SLIP_MINUTES} 分鐘或以上：{shown}。請決定是否印在糧單。")
        if bonus_unanswered:
            detail = "、".join(f"{month}月 ${amount:g}" for month, amount in history if amount)
            flags.append(f"{detail} 已累積，未發放。請選擇發放或不發放。")
    if not left and _text(adj.note):
        note = chinese_note(_text(adj.note))
        if note and not any("勤工獎" in flag for flag in flags):
            flags.append(note)
    suggestion = "" if left or manual_case else suggest_ot(detected)
    if suggestion and cover_result and cover_result["items"]:
        suggestion = _cover_ot_text(
            suggestion,
            cover_result["pool"] / 60,
            cover_result["remaining"] / 60,
            cover_slip_lines(cover_result["items"]),
            rewrite=bool(cover_result["used"]),
        )
    final_transport = 0 if left else _num(adj.get("final_transport"))
    final_health = 0 if left else _num(adj.get("final_health"))
    typed_final = not (_is_blank(adj.get("final_transport")) and _is_blank(adj.get("final_health")))
    if not left and leaving and (partial or typed_final):
        from payroll.pay.review import _allowance_desc
        allowance_amount = final_transport + final_health
        allowance_desc = _allowance_desc("", final_transport, final_health)
    else:
        allowance_amount = 0 if left else _num(person.allowance_amount)
        allowance_desc = "" if left else _text(person.allowance_desc)
    if _text(staff_id) in early_ids or (employee_no and employee_no in early_numbers):
        flags.append(EARLY_NOTE)
    row = {
        "book": book,
        "period": "" if left else _period_text(info, window),
        "employee_no": employee_no,
        "staff_id": staff_id,
        "slip_name": _display_name(record, _text(person.slip_name)),
        "name_en": _text(record.get("name_en")) if record is not None else "",
        "name_zh": _text(record.get("name_zh")) if record is not None else "",
        "roster_name": roster_name,
        "department": _text(record.get("department")) if record is not None else "",
        "position": _text(record.get("position")) if record is not None else "",
        "join_date": "" if record is None else record.get("join_date"),
        "shops": detected["shops"],
        "roster_days": detected["roster_days"],
        "days_worked": detected["days_worked"],
        "missing_text": detected["missing_dates"],
        "punch_missing": punch_missing,
        "late_text": detected["late_text"],
        "early_text": detected["early_text"],
        "wrong_text": detected["wrong_dates"],
        "day_off_text": detected["day_off_dates"],
        "leave_text": detected["leave_text"],
        "basic_salary": 0 if left else basic,
        "full_salary": 0 if left else full_basic,
        "salary_split": salary_split,
        "counted_days": 0 if window is None else (window[1] - window[0]).days + 1,
        "month_days": days,
        "scheme": scheme,
        "rent": rent,
        "water": water,
        "electricity": electricity,
        "unpaid_days": unpaid_days,
        "unpaid_amount": unpaid,
        "salary_deduct_days": 0 if left else salary_deduct_days,
        "salary_deduct_minutes": 0 if left else salary_deduct_minutes,
        "minute_deduct_amount": 0 if left else minute_amount,
        "late_deduct_mins": 0 if left else charged_minutes,
        "late_deduct_text": "" if salary_deduct_minutes or not late_charged else "、".join(
            f"{label} {minutes}分鐘" for label, minutes in late_days
        ),
        "late_buffer_text": "" if left else "、".join(
            f"{label} {int(minutes)}分鐘" for label, minutes in late_buffer
        ),
        "early_buffer_text": "" if left else "、".join(
            f"{label} {int(minutes)}分鐘" for label, minutes in early_buffer
        ),
        "early_deduct_mins": 0 if salary_deduct_minutes else early_charged,
        "early_deduct_text": "" if salary_deduct_minutes or not early_charged else "、".join(
            f"{label} {minutes}分鐘" for label, minutes in early_days
        ),
        "cctv_dates": _text(detected.get("cctv_dates")) if late_rule else "",
        "cctv_late": cctv_text(cctv_marks) if late_rule else "",
        "cctv_out_dates": _text(detected.get("cctv_out_dates")) if late_rule else "",
        "cctv_early": cctv_text(out_marks) if late_rule else "",
        "cctv_pending": "、".join(
            [f"{label}上班" for label in cctv_pending] + [f"{label}下班" for label in out_pending]
        ),
        "absence_choices": "" if left else _text(adj.get("absence_choices")),
        "worked_time": "" if left else _text(adj.get("worked_time")),
        "worked_hours": "" if left else worked_hour_summary(absence, adj.get("worked_time")),
        "hours_only": "" if left or not partial or record is None or (
            _as_date(record.get("leave_date")) is None and planned is None
        ) else "Y",
        "other_income": other_income,
        "leave_pay": leave_pay,
        "unused_annual_days": leave_days if not left else 0,
        "rest_pay": rest_pay,
        "rest_pay_days": rest_pay_days,
        "stated_extra": 0 if left else _num(adj.stated_extra),
        "ot_pay": ot_pay,
        "manual_delta": manual,
        "subtotal": subtotal,
        "mpf_employee": mpf_ee,
        "mpf_employer": mpf_er,
        "net": net,
        "bonus": bonus,
        "bonus_paid": bonus_paid,
        "bonus_history": "、".join(f"{month}月 ${amount:g}" for month, amount in shown_history),
        "bonus_ok": bool(bonus_ok),
        "absence_pending": "、".join(pending_absence),
        "sick_hours": sick_hours,
        "allowance_desc": allowance_desc,
        "allowance_amount": allowance_amount,
        "final_transport": final_transport,
        "final_health": final_health,
        "standing_transport": 0 if left else _shown_allowances(person)[0],
        "standing_health": 0 if left else _shown_allowances(person)[1],
        "allowance_section": "" if left else _text(person.allowance_section),
        "allowance_note": "" if left else _text(person.allowance_note),
        "opening_rest": opening_rest,
        "rest_entitlement": entitlement,
        "statutory_days": statutory,
        "roster_rest_days": detected["rest_days"],
        "taken_rest": taken,
        "taken_dates": taken_dates,
        "unused_rest": unused,
        "unused_rest_calc": unused_calc,
        "sick_days": sick_days,
        "annual_taken": annual_taken,
        "annual_dates": "" if left else _text(detected.get("annual_dates")),
        "sick_dates": "" if left else _text(detected.get("sick_dates")),
        "unpaid_dates": "" if left else _unpaid_dates(detected.get("unpaid_dates"), absence_labels, absence),
        "birthday_days": birthday_days,
        "al_1_label": labels[0] if len(labels) > 0 else "",
        "al_1_days": closings[0] if len(closings) > 0 else "",
        "al_2_label": labels[1] if len(labels) > 1 else "",
        "al_2_days": closings[1] if len(closings) > 1 else "",
        "absent_days": 0 if left else _num(adj.absent_days),
        "absent_mins": 0 if left else _num(adj.absent_mins),
        "absent_text": "" if left else _absent_memo(adj, sick_hours),
        "late_mins_detected": 0 if left else detected["late_mins"],
        "early_mins_detected": 0 if left else detected["early_mins"],
        "ot_hours_detected": 0 if left else detected["ot_hours"],
        "ot_text": "" if left else _text(adj.ot_text),
        "ot_suggest": suggestion,
        "ot_days": all_overtime,
        "ot_refused": "、".join(ot_refused),
        "salary_reference": "" if left else _text(adj.get("salary_reference")),
        "allowance_reference": "" if left else _text(adj.get("allowance_reference")),
        "ot_choice": "" if left else _text(adj.get("ot_choice")),
        "time_choice": "" if left else _text(adj.get("time_choice")),
        "slip_late": slip_late,
        "office_late_days": "" if not office_marked else "、".join(
            f"{label} {minutes}分鐘" for label, minutes in office_marked
        ),
        "office_late_pending": "" if not office_marked or slip_late in {"yes", "no"} else "、".join(
            f"{label} {minutes}分鐘" for label, minutes in office_marked
        ),
        "ot_hours_paid": "" if left or _is_blank(adj.get("ot_hours_paid")) else _num(adj.get("ot_hours_paid")),
        "bonus_override": "" if left or _is_blank(adj.bonus_override) else _num(adj.bonus_override),
        "note": "" if left else _text(adj.note),
        "missing_days": 0 if left else detected["missing_days"],
        "wrong_site_days": 0 if left else detected["wrong_days"],
        "roster_unpaid": detected["unpaid_days"],
        "roster_sick": detected["sick_days"],
        "roster_annual": detected["annual_days"],
        "roster_birthday": detected["birthday_days"],
        "roster_rest": detected["rest_days"],
        "roster_rest_dates": detected["rest_dates"],
        "review": "；".join(dict.fromkeys(flags)),
        "approved": "" if left or bonus_unanswered else _text(adj.approved),
        "pay_this": False if employee_no in outside_monthly else include_in_month_pay(
            not left, staff_id, employee_no, early_ids, early_numbers,
        ),
        "show_on_review": employee_no not in outside_monthly,
        "show_not_on_slip": False,
        "owner_pay": bool(varying),
        "detected_raw": _dump_detected(raw_detected),
    }
    return row, roster_name


def reprice_ids(info, draft, staff_ids):
    """Replace these rows from the attendance stored on the draft. None when that snapshot is missing.

    DAKA and the rosters are not read. A full build still does that when they change.
    """
    wanted = []
    for item in staff_ids:
        staff_id = _text(item)
        if staff_id and staff_id not in wanted:
            wanted.append(staff_id)
    if not wanted or draft is None or "detected_raw" not in getattr(draft, "columns", []):
        return None
    if "staff_id" not in draft.columns:
        return None
    ids = draft["staff_id"].map(_text)
    snapshots = {}
    for staff_id in wanted:
        hit = draft.index[ids == staff_id]
        if not len(hit):
            return None
        raw = _load_detected(draft.at[hit[0], "detected_raw"])
        if raw is None:
            return None
        name = _text(draft.at[hit[0], "roster_name"])
        if name:
            snapshots[name] = raw
    book = info.get("book", "bg")
    staff = load_staff()
    pay_table = ensure_pay_table(staff, book=book)
    from payroll.pay.lines import load
    lines, _meta = load(info)
    opening = _opening_balances(info)
    employed = employed_in(staff, info)
    by_number = _index_staff(staff, employed)
    line_by_id = {}
    for _, row in lines.iterrows():
        found = _text(row.staff_id) if "staff_id" in lines.columns else ""
        if found:
            line_by_id[found] = row
    duplicate_ids = set(staff.loc[employed, "employee_no"].value_counts().loc[lambda counts: counts > 1].index)
    from payroll.core.settings import no_monthly_pay
    from payroll.pay.early import early_keys
    outside = no_monthly_pay()
    early_ids, early_numbers = early_keys(info)
    updated = draft.astype("object")
    for staff_id in wanted:
        people = pay_table[pay_table["staff_id"].map(_text) == staff_id]
        if not len(people):
            return None
        priced, _roster_name = price_person(
            info, book, people.iloc[0], by_number, opening, line_by_id, snapshots,
            info["days"], duplicate_ids, early_ids, early_numbers, outside,
        )
        index = updated.index[ids == staff_id][0]
        for key, value in priced.items():
            if key not in updated.columns:
                updated[key] = pd.Series([None] * len(updated), dtype="object")
            updated.at[index, key] = value
    return updated


def _opening_balances(info):
    """Last month's closing balances, with a sick flag for each slip.

    Closing files copied from paper slips have no sick flag. Last month's saved
    lines then say who took sick leave.
    """
    path = opening_balance_path(info)
    opening = pd.read_excel(path) if path else pd.DataFrame()
    if opening.empty or "had_sick" in opening.columns or "staff_id" not in opening.columns:
        return opening
    year, month = int(info["year"]), int(info["month"])
    year, month = (year - 1, 12) if month == 1 else (year, month - 1)
    from payroll.pay.lines import load
    try:
        lines, _meta = load(book_info(parse_month(f"{year:04d}-{month:02d}"), info.get("book", "bg")))
    except (SystemExit, OSError, ValueError):
        return opening
    if lines.empty or "sick_days" not in lines.columns or "staff_id" not in lines.columns:
        return opening
    sick = {_text(row.staff_id) for row in lines.itertuples() if _num(row.sick_days) > 0}
    flagged = opening.copy()
    flagged["had_sick"] = flagged["staff_id"].map(lambda value: 1 if _text(value) in sick else 0)
    return flagged


def build_draft(info, facts=None, write=True, only_names=None):
    del write
    book = info.get("book", "bg")
    token = (book, int(info["year"]), int(info["month"]))
    _BUILDING.add(token)
    try:
        return _build_draft(info, facts, book, only_names)
    finally:
        _BUILDING.discard(token)


def _build_draft(info, facts, book, only_names=None):
    staff = load_staff()
    pay_table = ensure_pay_table(staff, book=book)
    ensure_adjustments(info, pay_table)
    from payroll.pay.lines import load
    lines, meta = load(info)
    opening = _opening_balances(info)
    if facts is None:
        facts = pd.read_excel(info["system"] / "daily_facts.xlsx")
    pay_table = _roster_spelling(_link_office(pay_table, facts, book), facts)
    employed = employed_in(staff, info)
    by_number = _index_staff(staff, employed)
    windows = {}
    assume = {}
    for _, person in pay_table.iterrows():
        number = _text(person.employee_no)
        record = by_number.get(number)
        roster_name = _text(person.roster_name)
        window = _employment_window(record, info, number)
        if roster_name and _partial(window, info):
            windows[roster_name] = window
        planned = _planned_last(info, number)
        if roster_name and planned is not None and planned >= date.today():
            assume[roster_name] = planned
    facts = _clip_facts(facts, windows)
    punches = load_daka(info["daka"]) if info["daka"].exists() else {"__names__": set()}
    if facts is not None and not facts.empty and "name" in facts.columns:
        from payroll.attendance.today import _alias_punches
        punches = _alias_punches(punches, sorted({_text(name) for name in facts["name"] if _text(name)}))
    summaries, day_rows = merge_days(facts, punches, assume_until=assume or None)
    line_by_id = {}
    for _, row in lines.iterrows():
        staff_id = _text(row.staff_id)
        if staff_id:
            line_by_id[staff_id] = row
    duplicate_ids = set(staff.loc[employed, "employee_no"].value_counts().loc[lambda counts: counts > 1].index)
    days = info["days"]
    from payroll.core.settings import no_monthly_pay
    from payroll.pay.early import EARLY_NOTE, early_keys, include_in_month_pay
    outside_monthly = no_monthly_pay()
    early_ids, early_numbers = early_keys(info)
    rows = []
    matched_names = set()
    kept = {}
    if only_names is not None:
        from payroll.ingest.store import get_frame
        existing = get_frame("draft", info["key"], book)
        if existing is not None and "staff_id" in getattr(existing, "columns", []):
            for _, old in existing.iterrows():
                staff_id = _text(old.get("staff_id"))
                if staff_id:
                    kept[staff_id] = old

    for _, person in pay_table.iterrows():
        roster_name = _text(person.roster_name)
        staff_id = _text(person.staff_id)
        old = kept.get(staff_id)
        if only_names is not None and roster_name not in only_names and old is not None:
            rows.append(old.to_dict())
            if roster_name:
                matched_names.add(roster_name)
            continue
        row, roster_name = price_person(
            info, book, person, by_number, opening, line_by_id, summaries,
            days, duplicate_ids, early_ids, early_numbers, outside_monthly,
        )
        if roster_name:
            matched_names.add(roster_name)
        rows.append(row)

    already_paid = paid_numbers()
    if book == "bg":
        for _, record in staff[employed & ~staff["part_time"]].iterrows():
            if record["employee_no"] in outside_monthly:
                continue
            if record["employee_no"] in already_paid or _as_date(record.get("leave_date")) is not None:
                continue
            problem = MANUAL_PAY.get(record["employee_no"], NEW_JOINER)
            if record["employee_no"] in duplicate_ids:
                problem += f"；{DUPLICATE} {record['employee_no']}"
            row = _blank_row(_display_name(record, record["employee_no"]), "", problem)
            row["employee_no"] = record["employee_no"]
            row["department"] = _text(record.get("department"))
            row["position"] = _text(record.get("position"))
            row["join_date"] = record.get("join_date")
            row["name_en"] = _text(record.get("name_en"))
            row["name_zh"] = _text(record.get("name_zh"))
            row["show_on_review"] = True
            row["show_not_on_slip"] = False
            rows.append(row)

    part_time_names = set()
    if book == "bg":
        employed_pt = staff[employed & staff["part_time"]]
        for _, record in employed_pt.iterrows():
            name = _display_name(record, record["employee_no"])
            part_time_names.add(name)
            part_time_names.add(_text(record.get("name_zh")))
            row = _blank_row(name, "", PART_TIME)
            row["employee_no"] = record["employee_no"]
            rows.append(row)
        if facts is not None and not getattr(facts, "empty", True) and len(employed_pt) and "name" in facts.columns:
            from payroll.pay.part_time import link_facts
            linked = link_facts(employed_pt.to_dict("records"), facts["name"].astype(str).unique())
            for names in linked.values():
                part_time_names.update(names)

    if book == "bg" and facts is not None and not facts.empty:
        from payroll.core.names import chinese
        known_rosters = _roster_names_on_payroll()
        known_forms = {chinese(name) for name in known_rosters} - {""}
        for name in sorted(set(facts["name"].astype(str)) - matched_names):
            if name in part_time_names or name in known_rosters or chinese(name) in known_forms:
                continue
            detected = summaries.get(name, empty_summary())
            row = _blank_row(name, detected["shops"], NOT_LINKED, name)
            row["roster_days"] = detected["roster_days"]
            row["days_worked"] = detected["days_worked"]
            row["missing_text"] = detected["missing_dates"]
            row["late_text"] = detected["late_text"]
            row["review"] = "; ".join(
                part for part in [NOT_LINKED, *problem_lines(detected)] if part
            )
            row["late_mins_detected"] = detected["late_mins"]
            row["missing_days"] = detected["missing_days"]
            row["wrong_site_days"] = detected["wrong_days"]
            rows.append(row)

    draft = pd.DataFrame(rows)
    if not info.get("leave_until"):
        info["system"].mkdir(parents=True, exist_ok=True)
        day_rows.to_excel(info["system"] / "days.xlsx", index=False)
        meta.to_excel(info["system"] / "pay_meta.xlsx", index=False)
    return draft


def write_closing(info, draft):
    people = draft[draft["pay_this"].astype(bool)]
    rows = []
    for _, row in people.iterrows():
        rows.append({
            "staff_id": row.staff_id,
            "employee_no": row.employee_no,
            "slip_name": row.slip_name,
            "opening_rest": row.unused_rest,
            "had_sick": 0 if info.get("book") == "admin" else (1 if _num(row.sick_days) > 0 else 0),
            "bonus_earned": _num(row.bonus),
            "opening_ot_hours": 0,
            "al_1_label": row.al_1_label,
            "al_1_opening": row.al_1_days,
            "al_2_label": row.al_2_label,
            "al_2_opening": row.al_2_days,
        })
    suffix = info.get("balance_suffix", "")
    path = home() / "data" / "balances" / f"{info['key'].replace('-', '_')}_close{suffix}.xlsx"
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_excel(path, index=False)
    return path
