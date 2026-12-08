"""Pure salary-slip content model: line items, notes, filenames, and metadata (no PDF drawing)."""

import re
from pathlib import Path


FONT = Path(__file__).resolve().parent / "fonts" / "NotoSansTC-Regular.otf"
FOOTER = "For salary content inquiry, please contact the HR Department within 5 days. 如對薪金內容有任何疑問，請於5天內聯絡人事部。"


def _num(row, key):
    try:
        value = row.get(key)
    except (AttributeError, TypeError):
        return 0.0
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if number != number:
        return 0.0
    return number


def _text(row, key):
    try:
        value = row.get(key)
    except (AttributeError, TypeError):
        return ""
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text.lower() == "nan" else text


def _money(value):
    return f"{float(value):,.2f}"


def _whole(value):
    number = float(value)
    if abs(number - round(number)) < 0.001:
        return f"{number:,.0f}"
    return f"{number:,.2f}"


def _days(value):
    text = f"{float(value):.2f}".rstrip("0").rstrip(".")
    return text or "0"


def _join_text(value):
    if hasattr(value, "strftime"):
        return f"{value.day} {value.strftime('%b %Y')}"
    text = _plain(value)
    return text.split(" ")[0] if "00:00:00" in text else text


def _dates_for_month(text, month):
    from payroll.documents.breakdown import dates_in_month
    return dates_in_month(text, month)


def _minute_lines(row, info, late_pay):
    """Lateness and early leave are separate deduction lines."""
    from payroll.core.money import minute_deduction, serious_late, split_charged_minutes
    from payroll.documents.breakdown import dates_in_month

    if late_pay <= 0.009:
        return []
    month = info.get("month") if isinstance(info, dict) else None
    charged = int(round(_num(row, "late_deduct_mins") or _num(row, "salary_deduct_minutes")))
    full = _num(row, "full_salary") or _num(row, "basic_salary")
    month_days = int(_num(row, "month_days") or 0)
    late_days = _text(row, "late_deduct_text")
    early_days = _text(row, "early_deduct_text")
    if late_days or early_days:
        from payroll.documents.breakdown import _day_key, _day_minutes
        entries = []
        for word, text in (("遲到", late_days), ("早退", early_days)):
            shown = dates_in_month(text, month) if month else text
            for label, minutes in _day_minutes(shown, None).items():
                entries.append((label, word, minutes))
        entries.sort(key=lambda item: (_day_key(item[0]), 0 if item[1] == "遲到" else 1))
        parts = []
        for label, word, minutes in entries:
            parts.append((
                f"{label} {word} {minutes} 分鐘",
                minute_deduction(full, month_days, minutes),
                _minute_formula(full, month_days, minutes),
            ))
        if parts:
            difference = round(late_pay - sum(amount for _label, amount, _note in parts), 2)
            label, amount, note = parts[-1]
            parts[-1] = (label, round(amount + difference, 2), note)
            return parts

    def total(text):
        kept = dates_in_month(text, month) if month else str(text or "")
        return sum(minutes for _, minutes in serious_late(kept, 0))

    late_mins, early_mins = split_charged_minutes(
        charged,
        total(_text(row, "late_text") or _text(row, "late_dates")),
        total(_text(row, "early_text") or _text(row, "early_dates")),
    )
    parts = []
    def when(text):
        kept = dates_in_month(text, month) if month else str(text or "")
        return kept

    late_when = when(_text(row, "late_text") or _text(row, "late_dates"))
    early_when = when(_text(row, "early_text") or _text(row, "early_dates"))
    if late_mins:
        parts.append((
            f"遲到 {late_mins} 分鐘",
            minute_deduction(full, month_days, late_mins),
            _minute_note(late_when, _minute_formula(full, month_days, late_mins)),
        ))
    if early_mins:
        parts.append((
            f"早退 {early_mins} 分鐘",
            minute_deduction(full, month_days, early_mins),
            _minute_note(early_when, _minute_formula(full, month_days, early_mins)),
        ))
    if not parts:
        parts.append((f"遲到 {charged} 分鐘" if charged else "遲到", late_pay, _minute_formula(full, month_days, charged)))
        return parts
    counted = round(sum(amount for _, amount, _note in parts), 2)
    difference = round(late_pay - counted, 2)
    if difference and parts:
        label, amount, note = parts[-1]
        parts[-1] = (label, round(amount + difference, 2), note)
    return parts


def _remaining_ot(row):
    """Remaining OT hours carried to next month (0 when paid out or office)."""
    if _text(row, "book") == "admin" or _num(row, "ot_pay") > 0.009:
        return 0.0
    ot_text = _text(row, "ot_text")
    if ot_text:
        first = ot_text.splitlines()[0]
        match = re.search(r"=\s*(\d+(?:\.\d+)?)\b", first)
        if match:
            return round(float(match.group(1)), 2)
    return round(_num(row, "closing_ot_hours"), 2)


def _overtime_lines(row, full, month_days):
    """The overtime hours for the payment column, then the pay formula when overtime is paid.
    An approval without a saved 加班備註 was paid on the system's suggestion, so that is shown.
    補鐘 lines belong to the deduction column. Office staff have no overtime."""
    from payroll.core.config import HOUR_STANDARD
    from payroll.core.money import overtime_pay
    from payroll.pay.payroll import review_hours

    if _text(row, "book") == "admin":
        return []
    note = _text(row, "ot_text") or _text(row, "ot_suggest")
    lines = [
        line for line in review_hours(note).splitlines()
        if line.strip() and not line.rstrip().endswith("補鐘")
    ]
    paid = _num(row, "ot_pay")
    if paid > 0.009 and full and month_days:
        hours = round(paid * month_days * float(HOUR_STANDARD) / full * 4) / 4
        if hours and abs(overtime_pay(full, month_days, hours) - paid) < 0.05:
            lines.append(f"(${_whole(full)}/{month_days}/{_days(HOUR_STANDARD)}*{_days(hours)})")
    remaining = _remaining_ot(row)
    if remaining > 0:
        lines.append(f"Remaining OT 剩餘加班時數: {_days(remaining)} hr(s)")
    return lines


_CLOCKS = {}


def _day_clocks(info, roster_name):
    """{'1/11': (clock-in, clock-out, roster)} for one person, from the month's attendance rows."""
    import sqlite3

    import pandas as pd

    key = _text(info, "key")
    name = str(roster_name or "").strip()
    if not key or not name:
        return {}
    try:
        from payroll.ingest.store import get_frame, revision
        stamp = (key, revision())
        if _CLOCKS.get("stamp") != stamp:
            days = get_frame("days", key)
            table = {}
            if days is not None and len(days) and {"Name", "Date"} <= set(days.columns):
                for _, day in days.iterrows():
                    when = pd.to_datetime(day.get("Date"), errors="coerce")
                    if pd.isna(when):
                        continue
                    table.setdefault(_plain(day.get("Name")), {})[f"{when.day}/{when.month}"] = (
                        _plain(day.get("DAKA in")), _plain(day.get("DAKA out")), _plain(day.get("Roster cell")),
                    )
            _CLOCKS.clear()
            _CLOCKS.update(stamp=stamp, table=table)
    except (OSError, ValueError, SystemExit, sqlite3.Error):
        return {}
    return _CLOCKS["table"].get(name, {})


def _cover_outcome(row):
    """補鐘 days spent against this slip's overtime, earliest first, the same way pay was worked out."""
    from payroll.pay.payroll import cover_outcome, parse_cctv

    if _text(row, "book") == "admin":
        return None
    hours = _num(row, "opening_ot_hours") + (
        _num(row, "ot_hours_paid") if _text(row, "ot_hours_paid") else _num(row, "ot_hours_detected")
    )
    outcome = cover_outcome(
        _text(row, "late_text"), _text(row, "early_text"),
        parse_cctv(_text(row, "cctv_late")), parse_cctv(_text(row, "cctv_early")),
        int(round(hours * 60)),
    )
    return outcome if outcome["items"] else None


def _cover_lines(row, info, outcome):
    """Total 補鐘 hours, then each day with the punch and the roster time it is measured from.
    A day the overtime could not fully cover says how many minutes are still deducted."""
    from payroll.attendance.days import SHIFT
    from payroll.core.money import PAY_DEDUCT_MINUTES

    if not outcome:
        return []
    short = {(label, side): minutes for label, minutes, side, _original in outcome["short"]}
    clocks = _day_clocks(info, _text(row, "roster_name"))
    used_hours = outcome["used"] / 60
    ot_first = _text(row, "ot_text").splitlines()[0] if _text(row, "ot_text").splitlines() else ""
    edited = re.search(r"[–-]\s*(\d+(?:\.\d+)?)\s*=", ot_first)
    if edited:
        used_hours = float(edited.group(1))
    lines = [f"Total 補鐘 (hrs): {_days(used_hours)}"]
    for label, minutes, side in outcome["items"]:
        still = short.get((label, side), 0)
        made = int(minutes) - still
        line = f"{label} 補鐘 {made} 分鐘" if made else f"{label} 加班已用完"
        clock_in, clock_out, roster = clocks.get(label, ("", "", ""))
        shifts = SHIFT.findall(roster)
        if side == "late":
            punch = f"上班 {clock_in or '沒有上班卡'}"
            planned = shifts[0].split("-")[0].strip() if shifts else ""
        else:
            punch = f"下班 {clock_out or '沒有下班卡'}"
            planned = shifts[-1].split("-")[-1].strip() if shifts else ""
        if planned:
            line += f"（{punch}，更表 {planned}）"
        if still >= PAY_DEDUCT_MINUTES:
            line += f"；加班不夠，{still} 分鐘照扣" if made else f"；{still} 分鐘照扣"
        lines.append(line)
    return lines


def _deduction_marks(marks, outcome, cover_lines):
    """Attendance notes, then the 補鐘 block. A 補鐘 day is not also listed as lateness."""
    sides = {
        (label, "遲到" if side == "late" else "早退")
        for label, _minutes, side in (outcome["items"] if outcome else [])
    }
    kept = []
    for mark in marks:
        label, _space, rest = mark.partition(" ")
        parts = [
            part for part in rest.split("，")
            if part and not any(part.startswith(word) and (label, word) in sides for word in ("遲到", "早退"))
        ]
        if parts:
            kept.append(f"{label} {'，'.join(parts)}")
    return kept + list(cover_lines)


def _rent_formula(basic, deductions):
    """(($16,680-$556)*10%). Water and electricity are outside this."""
    if not basic:
        return ""
    if float(deductions or 0) > 0.009:
        return f"((${_whole(basic)}-${_whole(deductions)})*10%)"
    return f"(${_whole(basic)}*10%)"


def _minute_note(dates, formula):
    return "\n".join(part for part in (dates, formula) if part)


def _minute_formula(full, month_days, minutes):
    """Same shape as the basic-salary note: ($16,680/30/9.5/60*14)."""
    from payroll.core.config import HOUR_STANDARD
    if not full or not month_days or not minutes:
        return ""
    return f"(${_whole(full)}/{month_days}/{_days(HOUR_STANDARD)}/60*{int(round(minutes))})"


def _npl_formula(row, full, month_days, amount):
    """($16,680/30*1), the same shape as a partial basic salary."""
    from payroll.core.money import unpaid_amount
    if not full or not month_days:
        return ""
    unpaid_days = _num(row, "unpaid_days")
    deduct_days = _num(row, "salary_deduct_days")
    choices = []
    if unpaid_days:
        choices.append(unpaid_days)
    if deduct_days:
        choices.append(unpaid_days + deduct_days)
    chosen = choices[-1] if choices else 0
    for days in choices:
        if abs(unpaid_amount(full, month_days, days) - amount) < 0.05:
            chosen = days
            break
    if not chosen:
        return ""
    return f"(${_whole(full)}/{month_days}*{_days(chosen)})"


def _holiday_dates(row, info):
    year = info.get("year") if isinstance(info, dict) else None
    month = info.get("month") if isinstance(info, dict) else None
    book = _text(row, "book")
    if not year or not month or not book:
        return "無"
    from payroll.core.holidays import holiday_dates
    return holiday_dates(year, month, book) or "無"


def _punch_marks(row, info):
    from payroll.documents.breakdown import day_marks
    month = info.get("month") if isinstance(info, dict) else None
    return day_marks(row, month, deducted=False)


def _detail_lines(row, info):
    from payroll.documents.breakdown import breakdown_lines
    month = info.get("month") if isinstance(info, dict) else None
    year = info.get("year") if isinstance(info, dict) else None
    return breakdown_lines(row, month, year, late=False)


def _plain(value):
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text.lower() == "nan" else text


def _contract_year(join_value, year, month):
    """Contract year for mainland staff: 1 in the first year from join_date, 2 after the 1st anniversary, etc."""
    from datetime import date, datetime

    if not year or not month or not join_value:
        return None
    if isinstance(join_value, datetime):
        joined = join_value.date()
    elif isinstance(join_value, date):
        joined = join_value
    else:
        text = str(join_value).strip()
        if not text or text.lower() in {"nan", "nat", "none"}:
            return None
        joined = None
        for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%d/%m/%Y", "%d %b %Y", "%d %B %Y"):
            try:
                joined = datetime.strptime(text[:10] if fmt[0] == "%" and fmt[1] == "Y" else text, fmt).date()
                break
            except ValueError:
                continue
        if joined is None:
            return None
    ref = date(int(year), int(month), 1)
    completed = ref.year - joined.year - int((ref.month, ref.day) < (joined.month, joined.day))
    return max(1, completed + 1)


def slip_content(row, info=None):
    """The lines on an office slip. Full monthly salary is shown, then the amount actually paid."""
    info = info or {}
    full = _num(row, "full_salary") or _num(row, "basic_salary")
    basic = _num(row, "basic_salary")
    month_days = int(_num(row, "month_days") or 0)
    counted = int(_num(row, "counted_days") or 0)
    partial = bool(month_days and counted and counted < month_days and abs(full - basic) > 0.009)
    leave_pay = _num(row, "leave_pay")
    leave_days = _num(row, "unused_annual_days")
    payments = []
    included = 0.0
    split = _text(row, "salary_split")
    payments.append(("Basic Salary 基本月薪", full if partial else basic, "" if partial else split))
    if partial:
        payments.append((
            _text(row, "period") or f"{counted} Day(s)",
            basic,
            split or f"(${_whole(full)}/{month_days}*{counted})",
        ))
        included += basic
    else:
        included += basic
    if leave_pay > 0.009:
        days = _days(leave_days) if leave_days else ""
        note = f"(${_whole(full * 12)}/365*{days})" if days else ""
        payments.append(("Unused Annual Leave 未使用年假", leave_pay, note))
        included += leave_pay
    rest_pay = _num(row, "rest_pay")
    if rest_pay > 0.009:
        payments.append((
            "Unused Rest Day 未使用例假", rest_pay, f"(${_whole(full)}/30*{_days(_num(row, 'rest_pay_days'))})",
        ))
        included += rest_pay
    other = _num(row, "other_income") - leave_pay - rest_pay
    if other > 0.009:
        payments.append(("其他收入", other, ""))
        included += other
    covered = _cover_outcome(row)
    overtime = _overtime_lines(row, full, month_days)
    remaining_ot = _remaining_ot(row)
    if _num(row, "ot_pay") > 0.009 or (covered and covered["used"]) or remaining_ot > 0:
        payments.append(("Overtime 加班費", _num(row, "ot_pay"), "\n".join(overtime)))
        included += _num(row, "ot_pay")
    paid_bonus = _num(row, "bonus_paid")
    typed_bonus = min(_num(row, "bonus_override"), paid_bonus) if _num(row, "bonus_override") > 0.009 else 0.0
    if typed_bonus > 0.009:
        payments.append(("獎金", typed_bonus, ""))
        included += typed_bonus
    quarter_bonus = round(paid_bonus - typed_bonus, 2)
    if quarter_bonus > 0.009:
        payments.append(("Attendance bonus 勤工獎", quarter_bonus, ""))
        included += quarter_bonus
    manual = _num(row, "manual_delta")
    if manual > 0.009:
        payments.append(("其他調整", manual, ""))
        included += manual
    deductions = []
    unpaid = _num(row, "unpaid_amount")
    late_pay = min(_num(row, "minute_deduct_amount"), unpaid)
    leave_unpaid = round(unpaid - late_pay, 2)
    if leave_unpaid > 0.009:
        npl_when = _dates_for_month(_text(row, "unpaid_dates"), info.get("month") if isinstance(info, dict) else None)
        deductions.append((
            "NPL 無薪假", leave_unpaid, _minute_note(npl_when, _npl_formula(row, full, month_days, leave_unpaid)),
        ))
        included -= leave_unpaid
    for label, amount, note in _minute_lines(row, info, late_pay):
        deductions.append((label, amount, note))
        included -= amount
    for key, label in (
        ("rent", "Rent 租金"),
        ("water", "Water 水費"),
        ("electricity", "Electricity 電費"),
    ):
        amount = _num(row, key)
        if amount > 0.009:
            note = _rent_formula(basic, unpaid) if key == "rent" else ""
            deductions.append((label, amount, note) if note else (label, amount))
            included -= amount
    if manual < -0.009:
        deductions.append(("其他調整", -manual))
        included += manual
    mpf_employee = _num(row, "mpf_employee")
    net = _num(row, "net")
    subtotal = round(net + mpf_employee, 2)
    gap = round(subtotal - included, 2)
    if gap >= 0.05:
        payments.append(("其他收入", gap, ""))
    elif gap <= -0.05:
        deductions.append(("其他扣除", -gap))
    health, transport = _allowances(row)
    transport_note = _prorate_note(row, "standing_transport", transport, partial, month_days, counted)
    health_note = _prorate_note(row, "standing_health", health, partial, month_days, counted)
    year = int(info.get("year") or 0) or None
    month = int(info.get("month") or 0) or None
    unused_label = _text(row, "al_1_label")
    if _text(row, "scheme") == "rent":
        contract_year = _contract_year(row.get("join_date") if hasattr(row, "get") else "", year, month)
        if contract_year is not None:
            unused_label = f"第{contract_year}年合約未使用年假:"
    if "未使用" not in unused_label:
        unused_label = f"{year} Unused Annual Leave {year}未使用年假" if year else "Unused Annual Leave 未使用年假"
    shown_days = leave_days if leave_days else _num(row, "al_1_days") + _num(row, "al_2_days")
    return {
        "company": _company_name(info),
        "name": _text(row, "slip_name"),
        "employee_no": _text(row, "employee_no"),
        "nickname": _nickname(row),
        "department": _text(row, "department"),
        "position": _text(row, "position"),
        "join_date": _join_text(row.get("join_date") if hasattr(row, "get") else ""),
        "period": _text(row, "period"),
        "file_no": _file_no(row, info),
        "unused_label": unused_label,
        "unused_days": shown_days,
        "sick_days": _num(row, "sick_days"),
        "sick_dates": _dates_for_month(_text(row, "sick_dates"), info.get("month")),
        "annual_taken": _num(row, "annual_taken"),
        "annual_dates": _dates_for_month(_text(row, "annual_dates"), info.get("month")),
        "rest_taken": _dates_for_month(
            _text(row, "taken_dates") or _text(row, "rest_dates") or _text(row, "roster_rest_dates"),
            info.get("month"),
        ),
        "rest_month": _days(_num(row, "rest_entitlement")),
        "opening_rest": _days(_num(row, "opening_rest")),
        "unused_rest": _days(_num(row, "unused_rest")),
        "office": _text(row, "book") == "admin",
        "owner": _text(row, "owner_pay").lower() in {"true", "1", "1.0", "y"},
        "holiday_title": "公眾假期 Public holiday" if _text(row, "book") == "admin" else "法定假期 Statutory holiday",
        "holiday_dates": _holiday_dates(row, info),
        "unpaid_days": _num(row, "unpaid_days"),
        "unpaid_dates": _dates_for_month(_text(row, "unpaid_dates"), info.get("month")),
        "birthday_days": _num(row, "birthday_days"),
        "birthday_dates": _dates_for_month(_text(row, "birthday_dates"), info.get("month")),
        "absent_mins": _num(row, "late_deduct_mins") or _num(row, "salary_deduct_minutes") or _num(row, "absent_mins"),
        "payments": payments,
        "deductions": deductions,
        "punch_marks": _deduction_marks(_punch_marks(row, info), covered, _cover_lines(row, info, covered)),
        "subtotal": subtotal,
        "mpf_employee": mpf_employee,
        "mpf_employer": _num(row, "mpf_employer"),
        "total": net,
        "health": health,
        "health_note": health_note,
        "transport": transport,
        "transport_note": transport_note,
        "logo": _logo_path(info),
        "details": _detail_lines(row, info),
        "pay_date": _text(info, "pay_date_override"),
        "salary_reference": _text(row, "salary_reference"),
        "allowance_reference": _text(row, "allowance_reference"),
        "bonus_lines": bonus_breakdown(row, info),
    }


_MONTH_CODES = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")


def _bonus_eligible(row):
    flag = _text(row, "bonus_ok").lower()
    if flag:
        return flag in {"true", "1", "1.0", "yes"}
    return _text(row, "book") != "admin" and _text(row, "scheme") != "rent" and (
        _num(row, "bonus") > 0.009 or bool(_text(row, "bonus_history"))
    )


def bonus_breakdown(row, info):
    """[(label, amount or None)] for each month of the quarter, then the total earned so far.

    Months still to come have no amount. Empty when the person cannot get the attendance bonus.
    """
    month = int(info.get("month") or 0) if isinstance(info, dict) else 0
    if not month or not _bonus_eligible(row):
        return []
    start = ((month - 1) // 3) * 3 + 1
    earlier = {}
    for part in _text(row, "bonus_history").split("、"):
        found = re.search(r"(\d+)月\s*\$?([\d.]+)", part)
        if found:
            earlier[int(found.group(1))] = float(found.group(2))
    lines = []
    total = 0.0
    for shown in range(start, start + 3):
        if shown < month:
            amount = earlier.get(shown, 0.0)
        elif shown == month:
            amount = _num(row, "bonus")
        else:
            amount = None
        if amount is not None:
            total += amount
        lines.append((f"Attendance Bonus in {_MONTH_CODES[shown - 1]} {shown}月份勤工獎金", amount))
    lines.append(("Overall Bonus 本季累積總獎金", round(total, 2)))
    return lines


def _allowances(row):
    if _text(row, "scheme") == "rent":
        return 0.0, 0.0
    health = _num(row, "final_health")
    transport = _num(row, "final_transport")
    paid = _num(row, "allowance_amount")
    if abs(paid - (health + transport)) < 0.02:
        return health, transport
    health = _num(row, "standing_health")
    transport = _num(row, "standing_transport")
    if health == 0 and transport == 0:
        transport = paid
    return health, transport


def _prorate_note(row, key, paid, partial, month_days, counted):
    standing = _num(row, key)
    if not partial or not standing or not month_days:
        return ""
    expected = round(standing / month_days * counted, 2)
    if abs(expected - paid) >= 0.02:
        return ""
    return f"(${_whole(standing)}/{month_days}*{counted})"


def _nickname(row):
    slip = _text(row, "slip_name")
    extra = [word for word in _text(row, "name_en").split() if word not in slip]
    return extra[-1] if extra else ""


def _file_parts(row, info):
    """(batch, number) for the slip. A month's slips are numbered 1, 2, 3 in slip order."""
    shown = _text(row, "staff_id")
    batch = info.get("batch_override") if isinstance(info, dict) else None
    if not batch:
        try:
            from payroll.staff.staff import read_batch
            batch = read_batch(info) if info else None
        except (OSError, KeyError, TypeError, ValueError):
            batch = None
    if "-" not in shown:
        return "", shown
    prefix, suffix = shown.split("-", 1)
    if batch:
        prefix = str(batch)
    if _text(row, "slip_seq"):
        suffix = str(int(_num(row, "slip_seq")))
    return prefix, suffix


def _file_no(row, info):
    prefix, suffix = _file_parts(row, info)
    return f"#{prefix}- {suffix}" if prefix else suffix


def slip_file_name(row, info):
    """#243_1_Cheung Tin Lok_張天樂.pdf"""
    prefix, suffix = _file_parts(row, info)
    english = _text(row, "name_en").title()
    chinese = _text(row, "name_zh")
    if not english and not chinese:
        english = _text(row, "slip_name") or _text(row, "staff_id")
    parts = [f"#{prefix}" if prefix else "#", suffix, english, chinese]
    name = "_".join(part for part in parts if part)
    return re.sub(r"[<>:\"/\\|?*']", "", name).strip() + ".pdf"


def month_file_name(info, label, suffix="pdf"):
    """品穀payslip_November2026.pdf"""
    from calendar import month_name
    return f"{label}payslip_{month_name[int(info['month'])]}{int(info['year'])}.{suffix}"


def _company_from_text(text):
    head = re.split(r"Employee|Department|部門|員工", str(text or "").strip())[0].strip()
    if "Limited" in head or "有限公司" in head:
        return head
    return ""


def _book_header(info):
    """(settings, folder of company.toml) for [slip_headers.<book>], when this book has its own company."""
    try:
        from payroll.core.settings import load
        settings = load()
    except (OSError, TypeError):
        return {}, None
    book = _text(info, "book") if isinstance(info, dict) else ""
    header = (settings.get("slip_headers") or {}).get(book or "bg") or {}
    root = Path(str(settings.get("_path") or "")).resolve().parent if settings.get("_path") else None
    return header, root


def _company_name(info):
    if isinstance(info, dict) and info.get("company_override"):
        return str(info["company_override"])
    company = _plain(_book_header(info)[0].get("company"))
    if company:
        return company
    template = info.get("slip_template") if isinstance(info, dict) else None
    if not template:
        try:
            from payroll.core.config import book_info
            template = book_info(info, "admin").get("slip_template")
        except (KeyError, TypeError, ValueError, OSError, SystemExit):
            template = None
    path = Path(str(template)) if template else None
    found = ""
    if path is not None and path.is_file() and path.suffix.lower() == ".xlsx":
        from openpyxl import load_workbook
        book = load_workbook(path, read_only=True, data_only=True)
        try:
            sheet = book.worksheets[0]
            for cells in sheet.iter_rows(max_row=40, max_col=3, values_only=True):
                for value in cells:
                    text = _plain(value)
                    if "有限公司" in text or "Limited" in text:
                        found = text
                        break
                if found:
                    break
        finally:
            book.close()
    elif path is not None and path.is_file() and path.suffix.lower() == ".docx":
        import zipfile
        try:
            xml = zipfile.ZipFile(path).read("word/document.xml").decode("utf-8", "ignore")
        except (OSError, KeyError, zipfile.BadZipFile):
            xml = ""
        found = _company_from_text(re.sub(r"<[^>]+>", "", xml))
    if found:
        return re.sub(r"(Limited|Ltd\.?)\s*(?=[^\s])", r"\1 ", found).strip()
    try:
        from payroll.core.settings import daka
        return str(daka().get("company") or "")
    except (OSError, TypeError):
        return ""


def _logo_path(info=None):
    from payroll.core.config import CODE_ROOT, home
    header, root = _book_header(info)
    own = _plain(header.get("logo"))
    if own:
        for path in ([root / own] if root else []) + [CODE_ROOT / own, home() / own]:
            if path.is_file():
                return path
    candidates = [
        CODE_ROOT / "app" / "assets" / "logo.jpg",
        home() / "assets" / "logo.jpg",
        home() / "app" / "assets" / "logo.jpg",
    ]
    try:
        from payroll.core.settings import load
        root = Path(str(load().get("_path") or "")).resolve().parent
        candidates.append(root / "assets" / "logo.jpg")
        logo = str((load().get("daka") or {}).get("logo") or "")
        if logo:
            candidates.append(root / logo)
            candidates.append(CODE_ROOT / logo)
    except (OSError, TypeError):
        pass
    for path in candidates:
        if path.is_file():
            return path
    return None


def _saved_pay_date(info):
    override = _text(info, "pay_date_override")
    if override:
        return override
    from payroll.pay.lines import load
    _lines, meta = load(info)
    if meta.empty or "pay_date" not in meta.columns:
        return ""
    return _plain(meta.iloc[0]["pay_date"])


def rest_taken_blank(row):
    """No rest day was taken, so the slip leaves that number empty."""
    return _num(row, "taken_rest") == 0 and not _text(row, "taken_dates")


def blank_rest_note(draft):
    """Names to show when a slip is made and the rest-day line is left blank."""
    if draft is None or not len(getattr(draft, "index", [])):
        return ""
    if "taken_rest" not in getattr(draft, "columns", []):
        return ""
    rows = draft[draft["pay_this"].astype(bool)] if "pay_this" in draft.columns else draft
    names = [
        _text(row, "slip_name") or _text(row, "employee_no")
        for _, row in rows.iterrows()
        if rest_taken_blank(row)
    ]
    names = [name for name in names if name]
    if not names:
        return ""
    shown = "、".join(names[:12])
    more = f" 等 {len(names)} 人" if len(names) > 12 else ""
    return f"沒有放假，糧單上的「已放假」留空：{shown}{more}。"


def _slip_order(row):
    suffix = _text(row, "staff_id").split("-")[-1]
    return (0, int(suffix), "") if suffix.isdigit() else (1, 0, suffix)


def allowance_rows(content):
    """Allowance lines that have an amount. A zero allowance is left off the slip."""
    rows = []
    if content.get("health", 0) > 0.009:
        rows.append(("Health Allowance", content["health"], content.get("health_note") or ""))
    if content.get("transport", 0) > 0.009:
        rows.append(("Transportation Allowance", content["transport"], content.get("transport_note") or ""))
    return rows


def deduction_sequence(deductions, marks):
    """Attendance days (missing punches, late, early) sit under NPL and the lateness lines, before rent and water."""
    marks = [mark for mark in (marks or []) if mark]
    ordered = []
    at = 0
    for item in deductions:
        label, amount = item[0], item[1]
        note = item[2] if len(item) > 2 else ""
        ordered.append(("money", label, amount, note))
        if str(label).startswith("NPL") or "遲到" in str(label) or "早退" in str(label):
            at = len(ordered)
    ordered[at:at] = [("mark", mark, None, "") for mark in marks]
    return ordered
