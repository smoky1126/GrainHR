"""Review note parsing, formatting, overtime cover, and CCTV/absence charge helpers."""

import re

from payroll.core.coerce import as_text as _text
from payroll.core.money import OFFICE_SLIP_MINUTES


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


def drop_overtime_on_or_before(detected, year, cutoff_iso):
    """Drop detected OT days on or before a locked cutoff date (e.g. '2026-12-27')
    that were already reconciled into the employee's locked OT baseline."""
    dates = detected.get("ot_dates")
    cutoff = str(cutoff_iso or "").strip()[:10]
    if not cutoff or not isinstance(dates, list) or not dates:
        return detected
    kept, dropped = [], 0.0
    for item in dates:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            stamp = _day_stamp(_text(item[0]))
            if stamp and "/" in stamp:
                try:
                    d_num, m_num = (int(p) for p in stamp.split("/", 1))
                    iso = f"{int(year):04d}-{m_num:02d}-{d_num:02d}"
                except ValueError:
                    iso = ""
                if iso and iso <= cutoff:
                    dropped += float(item[1] or 0)
                    continue
        kept.append(item)
    if not dropped:
        return detected
    detected = dict(detected)
    detected["ot_dates"] = kept
    detected["ot_hours"] = max(0.0, round(float(detected.get("ot_hours") or 0) - dropped, 2))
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


def _leave_dates(roster_dates, absence_labels, absence, kind):
    """Roster leave days, plus no-punch days confirmed as that leave kind, in date order."""
    labels = [part.strip() for part in _text(roster_dates).split("、") if part.strip()]
    labels += [label for label in absence_labels if absence.get(label) == kind and label not in labels]
    return "、".join(sorted(labels, key=lambda label: _day_order(label.split("(")[0])))


def _unpaid_dates(roster_dates, absence_labels, absence):
    """Roster NPL days, then no-punch days confirmed as unpaid, in date order."""
    return _leave_dates(roster_dates, absence_labels, absence, "unpaid")


def _sick_dates(roster_dates, absence_labels, absence):
    """Roster sick days, then no-punch days confirmed as sick, in date order."""
    return _leave_dates(roster_dates, absence_labels, absence, "sick")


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
    """Above 15 minutes is always deducted. 10–15 minutes is deducted when late (>5 min) more than twice."""
    from payroll.core.money import LATE_DEDUCT_MINUTES, LATE_FREE_COUNT, LATE_GRACE_MINUTES, PAY_DEDUCT_MINUTES

    late_count = sum(1 for _label, minutes in days if int(minutes) > LATE_GRACE_MINUTES)
    threshold = PAY_DEDUCT_MINUTES if late_count > LATE_FREE_COUNT else (LATE_DEDUCT_MINUTES + 1)
    return [(label, int(minutes)) for label, minutes in days if int(minutes) >= threshold]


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


def _cover_block(minutes):
    """Round each 補鐘 day up to the next 30-minute (0.5 hour) block."""
    minutes = int(minutes or 0)
    if minutes <= 0:
        return 0
    return ((minutes + 29) // 30) * 30


def spend_overtime(items, ot_minutes):
    """Spend overtime on 補鐘 days in 0.5-hour blocks (rounded up per day), earliest first.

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
        need = _cover_block(minutes)
        if left >= need:
            left -= need
            used += need
            continue
        used += left
        short.append((label, max(0, minutes - left), side, minutes))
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


_OT_DATE_TOKEN = re.compile(r"\b(\d{1,2}/\d{1,2})\b")


def has_unconfirmed_ot(ot_suggest, ot_text, ot_refused=""):
    """True when detected OT has never been confirmed or includes new dates after an earlier confirmation."""
    suggest = _text(ot_suggest)
    if not suggest or suggest.lower() == "nan":
        return False
    saved = _text(ot_text)
    saved_clean = "" if saved.lower() == "nan" else saved
    refused = _text(ot_refused)
    refused_clean = "" if refused.lower() == "nan" else refused
    sug_dates = set(_OT_DATE_TOKEN.findall(suggest))
    if not sug_dates:
        return not bool(saved_clean or refused_clean)
    seen_dates = set(_OT_DATE_TOKEN.findall(saved_clean)) | set(_OT_DATE_TOKEN.findall(refused_clean))
    return bool(sug_dates - seen_dates)


def _cover_ot_text(text, gross_hours, net_hours, cover_lines=(), rewrite=True, opening_hours=0):
    """Show the overtime the payslip pays after 補鐘 has spent some of it."""
    lines = [line for line in _text(text).splitlines() if line.strip()]
    if rewrite:
        spent = max(0.0, float(gross_hours or 0) - float(net_hours or 0))
        opening = max(0.0, float(opening_hours or 0))
        if opening > 0:
            month_hours = max(0.0, float(gross_hours or 0) - opening)
            if month_hours > 0:
                first = (
                    f"OT (Hours): {_hour_text(opening)} + {_hour_text(month_hours)}"
                    f" – {_hour_text(spent)} = {_hour_text(net_hours)}"
                )
            else:
                first = f"OT (Hours): {_hour_text(opening)} – {_hour_text(spent)} = {_hour_text(net_hours)}"
        else:
            first = f"OT (Hours): {_hour_text(gross_hours)} – {_hour_text(spent)} = {_hour_text(net_hours)}"
        if not lines:
            lines = [first]
        else:
            lines[0] = first
    for line in cover_lines:
        if line not in lines:
            lines.append(line)
    return "\n".join(lines)
