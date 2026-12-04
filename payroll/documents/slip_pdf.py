"""One-page salary slip as a PDF, with the company logo at the top."""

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
    hours = _num(row, "ot_hours_paid") if _text(row, "ot_hours_paid") else _num(row, "ot_hours_detected")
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
    lines = [f"Total 補鐘 (hrs): {_days(outcome['used'] / 60)}"]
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
    from payroll.core.config import HOUR_STANDARD
    from payroll.core.money import overtime_pay, unpaid_amount
    if not full or not month_days:
        return ""
    unpaid_days = _num(row, "unpaid_days")
    deduct_days = _num(row, "salary_deduct_days")
    sick_hours = _num(row, "sick_hours")
    choices = []
    if unpaid_days:
        choices.append(unpaid_days)
    if deduct_days:
        choices.append(unpaid_days + deduct_days)
    chosen = choices[-1] if choices else 0
    for days in choices:
        expected = unpaid_amount(full, month_days, days)
        if sick_hours:
            expected = round(expected + overtime_pay(full, month_days, sick_hours), 2)
        if abs(expected - amount) < 0.05:
            chosen = days
            break
    bits = []
    if chosen:
        bits.append(f"${_whole(full)}/{month_days}*{_days(chosen)}")
    if sick_hours:
        bits.append(f"${_whole(full)}/{month_days}/{_days(HOUR_STANDARD)}*{_days(sick_hours)}")
    if not bits:
        return ""
    return "(" + "+".join(bits) + ")"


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
            "Unused Rest Day 未使用例假", rest_pay, f"(${_whole(full * 12)}/365*{_days(_num(row, 'rest_pay_days'))})",
        ))
        included += rest_pay
    other = _num(row, "other_income") - leave_pay - rest_pay
    if other > 0.009:
        payments.append(("其他收入", other, ""))
        included += other
    covered = _cover_outcome(row)
    overtime = _overtime_lines(row, full, month_days)
    if _num(row, "ot_pay") > 0.009 or (covered and covered["used"]):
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
    unused_label = _text(row, "al_1_label")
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
        "birthday_days": _num(row, "birthday_days"),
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


def _document(row, info=None):
    from fpdf import FPDF

    pdf = FPDF(format="A4", unit="pt")
    pdf.set_auto_page_break(False)
    pdf.add_page()
    pdf.add_font("slip", "", str(FONT))
    _draw(pdf, slip_content(row, info))
    return pdf


def render_office_pdf(row, info=None):
    """The slip as PDF bytes, for a download button."""
    return bytes(_document(row, info).output())


def write_office_pdf(path, row, info=None):
    """Write one salary slip. The file is a PDF, not a spreadsheet."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    _document(row, info).output(str(target))
    return target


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


def month_rows(info, draft):
    """People on this month's slips, each with the transaction numbers and pay date to print.
    Anyone already paid early (pay_this False) has had their slip and is left out."""
    from payroll.staff.staff import read_refs

    rows = draft[draft["pay_this"].astype(bool)] if "pay_this" in draft.columns else draft
    salary_ref, allowance_ref = read_refs(info)
    booked = dict(info)
    booked["pay_date_override"] = _saved_pay_date(info)
    shown = []
    for _, row in rows.iterrows():
        if not _text(row, "staff_id"):
            continue
        row = row.copy()
        row["salary_reference"] = _text(row, "salary_reference") or salary_ref
        row["allowance_reference"] = _text(row, "allowance_reference") or allowance_ref
        shown.append(row)
    shown.sort(key=_slip_order)
    for number, row in enumerate(shown, start=1):
        row["slip_seq"] = number
    return booked, shown


def write_month_pdf(path, draft, info):
    """Every slip in this payroll, one page each, in the same layout as an early payment."""
    from fpdf import FPDF

    booked, rows = month_rows(info, draft)
    if not rows:
        raise SystemExit("這份糧單沒有要出糧的同事。")
    pdf = FPDF(format="A4", unit="pt")
    pdf.set_auto_page_break(False)
    pdf.add_font("slip", "", str(FONT))
    for row in rows:
        pdf.add_page()
        _draw(pdf, slip_content(row, booked))
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    pdf.output(str(target))
    return target


def write_person_pdf(info, draft, staff_id):
    """One person's slip from this month's payroll, saved in 個別.

    draft is the whole payroll, so the slip number matches the month's slips.
    """
    booked, rows = month_rows(info, draft)
    rows = [row for row in rows if _text(row, "staff_id") == str(staff_id)]
    if not rows:
        raise SystemExit(f"找不到 {staff_id}，或已提前出糧。")
    row = rows[0]
    return write_office_pdf(info["output"] / "個別" / slip_file_name(row, booked), row, booked)


def month_zip(info, draft):
    """Every slip in this payroll as its own PDF, in one zip file."""
    import io
    import zipfile

    booked, rows = month_rows(info, draft)
    if not rows:
        raise SystemExit("這份糧單沒有要出糧的同事。")
    buffer = io.BytesIO()
    used = set()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as bundle:
        for row in rows:
            name = slip_file_name(row, booked)
            if name in used:
                name = name[:-4] + f"_{_text(row, 'staff_id')}.pdf"
            used.add(name)
            bundle.writestr(name, bytes(_document(row, booked).output()))
    return buffer.getvalue()


_GREY = (90, 90, 90)
_ROW = 14
_LABEL = 112


def _draw(pdf, content):
    """Every box splits at the same middle line, and money sits in fixed columns, like the old slips."""
    left, right = 36, 559
    width = right - left
    mid = left + width / 2
    pdf.set_line_width(0.6)
    if content["logo"]:
        pdf.image(str(content["logo"]), x=right - 156, y=18, w=150)
        _text_at(pdf, left, 30, right - left - 160, 18, content["company"], 11, "C")
    else:
        _text_at(pdf, left, 30, width, 18, content["company"], 11, "C")
    y = 72
    y = _pair(pdf, left, y, "Employee 員工:", content["name"], content["nickname"])
    if content.get("employee_no"):
        y = _pair(pdf, left, y, "員工編號 Staff No.:", content["employee_no"], "")
    y = _pair(pdf, left, y, "Department 部門:", content["department"], "")
    y += 4
    _text_at(pdf, left, y, width, 16, "Salary Slip 薪酬單", 12, "C", bold=True)
    y += 22
    y = _info_row(pdf, left, mid, right, y, "Position 職位:", content["position"],
                  "Confidential File No.:", content["file_no"])
    y = _info_row(pdf, left, mid, right, y, "Join Date 入職日期:", content["join_date"],
                  "Payment Period 計薪周期:", content["period"])
    y = _leave_grid(pdf, left, mid, right, y + 4, content)
    y = _pay_box(pdf, left, y + 12, right, mid, content)
    y = _totals(pdf, left, y + 6, right, mid, content)
    y = _autopay(pdf, left, y + 3, right, content["pay_date"], content["salary_reference"])
    if allowance_rows(content):
        y = _allowance_box(pdf, left, y + 8, right, mid, content)
        if content["allowance_reference"]:
            y = _autopay(pdf, left, y + 3, right, content["pay_date"], content["allowance_reference"])
    if content.get("bonus_lines"):
        y = _bonus_box(pdf, left, y + 8, right, mid, content["bonus_lines"])
    y = _detail_box(pdf, left, y + 10, right, content)
    pdf.set_text_color(0, 0, 0)
    _text_at(pdf, left, min(y + 14, 806), width, 12, FOOTER, 7, "C")


def _day_text(days, dates=""):
    text = f"{_days(days)} Day(s)"
    if dates:
        return f"{dates}   {text}"
    return text


def _count(dates):
    text = str(dates or "").strip()
    if not text or text in {"無", "nan"}:
        return 0
    return len([part for part in re.split(r"[、,，]", text) if part.strip()])


def _pair(pdf, left, y, label, value, extra):
    _text_at(pdf, left, y, _LABEL, 13, label, 8, "L")
    _text_at(pdf, left + _LABEL, y, 260, 13, value, 8, "L", fit=True)
    if extra:
        _text_at(pdf, left + _LABEL + 266, y, 100, 13, extra, 8, "L")
    return y + 14


def _info_row(pdf, left, mid, right, y, left_label, left_value, right_label, right_value):
    _text_at(pdf, left, y, _LABEL, 13, left_label, 8, "L")
    _text_at(pdf, left + _LABEL, y, mid - left - _LABEL - 6, 13, left_value, 8, "L", fit=True)
    _text_at(pdf, mid + 5, y, 110, 13, right_label, 8, "L")
    _text_at(pdf, mid + 115, y, right - mid - 120, 13, right_value, 8, "R", fit=True)
    return y + 14


def _cell(pdf, x, y, width, label, value):
    """A label on the left of the cell and its day count on the right."""
    _text_at(pdf, x + 5, y, width - 72, _ROW, label, 8, "L", fit=True)
    _text_at(pdf, x + width - 68, y, 63, _ROW, value, 8, "R")


def _day_numbers(text):
    """3/11、4/11 becomes 3, 4. The leave table only lists days of this month."""
    shown = re.sub(r"(\d{1,2})/\d{1,2}", r"\1", str(text or ""))
    return re.sub(r"\s*[、,，]\s*", ", ", shown)


def _leave_grid(pdf, left, mid, right, y, content):
    taken = _day_numbers(content.get("rest_taken"))
    holidays = _day_numbers(content.get("holiday_dates")) or "無"
    annual = _day_numbers(content.get("annual_dates"))
    title = content.get("holiday_title") or "法定假期 Statutory holiday"
    unused_rest = content.get("unused_rest") or 0
    rows_left = [
        ("上月剩餘例假 Remaining Rest Day:", _day_text(content.get("opening_rest") or 0)),
        ("本月例假 Rest Day:", _day_text(content.get("rest_month") or 0)),
        (f"已放 Taken Rest Day: {taken}" if taken else "已放 Taken Rest Day:", _day_text(_count(taken))),
        ("未使用例假 Unused Rest Day:", _day_text(unused_rest)),
        (f"{title}: {holidays}", _day_text(_count(holidays))),
    ]
    if content.get("owner"):
        rows_left = [("", "")] * 5
    elif content.get("office"):
        rows_left = [rows_left[-1]] + [("", "")] * 4
    unused = content["unused_days"]
    rows_right = [
        (content["unused_label"], unused if isinstance(unused, str) else _day_text(unused)),
        (f"Annual Leave 年假: {annual}" if annual else "Annual Leave 年假:", _day_text(content["annual_taken"])),
        ("Sick Leave 病假:", _day_text(content["sick_days"])),
        ("NPL 無薪假:", _day_text(content["unpaid_days"])),
        ("Birthday Leave 生日假:", _day_text(content["birthday_days"])),
    ]
    top = y
    for (label_l, value_l), (label_r, value_r) in zip(rows_left, rows_right):
        _cell(pdf, left, y, mid - left, label_l, value_l)
        _cell(pdf, mid, y, right - mid, label_r, value_r)
        y += _ROW
    pdf.rect(left, top, right - left, y - top)
    pdf.line(mid, top, mid, y)
    return y


def _money_at(pdf, x_end, y, sign, amount, size=8, bold=False, height=12):
    """HKD$ and the amount in the same two columns everywhere on the slip."""
    _text_at(pdf, x_end - 118, y, 40, height, f"{sign}HKD$", size, "R", bold=bold)
    _text_at(pdf, x_end - 76, y, 72, height, "" if amount is None else _money(amount), size, "R", bold=bold)


def _note(pdf, x, y, width, text):
    pdf.set_text_color(*_GREY)
    pdf.set_xy(x, y)
    pdf.set_font("slip", size=7)
    pdf.multi_cell(width, 9, text)
    pdf.set_text_color(0, 0, 0)
    return pdf.get_y() + 2


def _pay_box(pdf, left, y, right, mid, content):
    _text_at(pdf, left, y, mid - left, 14, "Payment 收入", 9, "L", bold=True)
    _text_at(pdf, mid + 5, y, right - mid, 14, "Deduction 扣除項目", 9, "L", bold=True)
    y += 15
    top = y
    pay_y = y + 4
    for label, amount, note in content["payments"]:
        _text_at(pdf, left + 5, pay_y, mid - left - 125, 12, label, 8, "L", fit=True)
        _money_at(pdf, mid, pay_y, "", amount)
        pay_y += 13
        if note:
            pay_y = _note(pdf, left + 10, pay_y, mid - left - 20, note)
    cut_y = y + 4
    for kind, label, amount, note in deduction_sequence(content["deductions"], content.get("punch_marks")):
        if kind == "mark":
            _text_at(pdf, mid + 5, cut_y, right - mid - 10, 12, label, 8, "L", fit=True)
            cut_y += 13
            continue
        _text_at(pdf, mid + 5, cut_y, right - mid - 125, 12, label, 8, "L", fit=True)
        _money_at(pdf, right, cut_y, "-", amount)
        cut_y += 13
        if note:
            cut_y = _note(pdf, mid + 10, cut_y, right - mid - 20, note)
    bottom = max(pay_y, cut_y, top + 110) + 6
    pdf.rect(left, top, right - left, bottom - top)
    pdf.line(mid, top, mid, bottom)
    return bottom


def _totals(pdf, left, y, right, mid, content):
    rate_left = mid - 60
    rows = [("Subtotal 小計", "", "", content["subtotal"])]
    if content["mpf_employee"] or content["mpf_employer"]:
        rows.append(("Employee MPF 強積金僱員供款", "5%", "-", content["mpf_employee"]))
        rows.append(("Employer MPF 強積金僱主供款", "5%", "+", content["mpf_employer"]))
    top = y
    for label, rate, sign, amount in rows:
        _text_at(pdf, left + 5, y, rate_left - left - 10, _ROW, label, 8, "L")
        if rate:
            _text_at(pdf, rate_left, y, mid - rate_left, _ROW, rate, 8, "C")
        _money_at(pdf, right, y, sign, amount, height=_ROW)
        pdf.line(left, y + _ROW, right, y + _ROW)
        y += _ROW
    height = 20
    _text_at(pdf, left + 5, y, rate_left - left - 10, height, "Total 總收入", 11, "L", bold=True)
    _money_at(pdf, right, y, "", content["total"], size=11, bold=True, height=height)
    y += height
    pdf.rect(left, top, right - left, y - top)
    pdf.line(rate_left, top, rate_left, y - height)
    pdf.line(mid, top, mid, y - height)
    return y


def _autopay(pdf, left, y, right, pay_date, reference):
    when = pay_date or ""
    number = reference or ""
    if not when and not number:
        return y
    _text_at(
        pdf, left, y, right - left, 12,
        f"By Auto Pay 經自動轉賬 {when}  交易編號：{number}", 8, "L", bold=True,
    )
    return y + 14


def _detail_box(pdf, left, y, right, content):
    lines = [line for line in content.get("details") or [] if line]
    if not lines:
        return y
    top = y
    _text_at(pdf, left + 5, y + 2, right - left - 10, 12, "Others 其他", 8, "L", bold=True)
    y += 15
    pdf.set_font("slip", size=7)
    for line in lines:
        pdf.set_xy(left + 5, y)
        pdf.multi_cell(right - left - 10, 10, line)
        y = pdf.get_y()
        if y > 770:
            break
    y += 4
    pdf.rect(left, top, right - left, y - top)
    return y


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


def _allowance_box(pdf, left, y, right, mid, content):
    rows = allowance_rows(content)
    if not rows:
        return y
    top = y
    _text_at(pdf, left + 5, y, mid - left, _ROW, "Allowance 津貼", 8, "L", bold=True)
    y += _ROW
    pdf.line(left, y, right, y)
    total = 0.0
    for label, amount, note in rows:
        _text_at(pdf, left + 5, y, mid - left - 10, _ROW, label, 8, "L")
        if note:
            pdf.set_text_color(*_GREY)
            _text_at(pdf, mid + 5, y, right - mid - 130, _ROW, note, 7, "L", fit=True)
            pdf.set_text_color(0, 0, 0)
        _money_at(pdf, right, y, "", amount, height=_ROW)
        total += amount
        y += _ROW
    pdf.line(left, y, right, y)
    _text_at(pdf, left + 5, y, mid - left - 10, 18, "Total 總收入", 10, "L", bold=True)
    _money_at(pdf, right, y, "", total, size=10, bold=True, height=18)
    y += 18
    pdf.rect(left, top, right - left, y - top)
    return y


def _bonus_box(pdf, left, y, right, mid, lines):
    """Old-slip layout: the first two months on the left, the third month and the total on the right."""
    _text_at(pdf, left, y, right - left, 12, "*Breakdown of Bonus 獎金明細", 8, "L", bold=True)
    y += 13
    months, overall = lines[:-1], lines[-1]
    cells = [
        (months[0] if len(months) > 0 else None, months[2] if len(months) > 2 else None),
        (months[1] if len(months) > 1 else None, None),
        (None, overall),
    ]
    top = y
    for left_item, right_item in cells:
        for x, width, item in ((left, mid - left, left_item), (mid, right - mid, right_item)):
            if item is None:
                continue
            label, amount = item
            _text_at(pdf, x + 5, y, width - 90, _ROW, label, 8, "L", fit=True)
            _text_at(pdf, x + width - 85, y, 30, _ROW, "HKD$", 8, "R")
            _text_at(pdf, x + width - 55, y, 50, _ROW, "" if amount is None else _money(amount), 8, "R")
        y += _ROW
        pdf.line(left, y, right, y)
    pdf.rect(left, top, right - left, y - top)
    pdf.line(mid, top, mid, y)
    return y


def _text_at(pdf, x, y, width, height, text, size, align, fit=False, bold=False):
    shown = "" if text is None else str(text)
    if fit and shown:
        pdf.set_font("slip", size=size)
        while size > 6 and pdf.get_string_width(shown) > width - 1:
            size -= 0.4
            pdf.set_font("slip", size=size)
    pdf.set_font("slip", size=size)
    pdf.set_xy(x, y)
    if not bold:
        pdf.cell(width, height, shown, align=align)
        return
    with pdf.local_context(text_mode="FILL_STROKE", line_width=0.25):
        pdf.cell(width, height, shown, align=align)
