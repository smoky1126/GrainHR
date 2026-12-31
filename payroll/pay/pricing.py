"""Single-employee payroll pricing and pay-sheet assembly."""

import copy
import math
from datetime import date

import pandas as pd

from payroll.attendance.days import empty_summary, problem_lines
from payroll.core.coerce import as_date as _as_date
from payroll.core.coerce import as_float as _num
from payroll.core.coerce import as_text as _text
from payroll.core.coerce import is_blank as _is_blank
from payroll.core.holidays import holiday_count, statutory_holidays_for, unpaid_probation_holidays
from payroll.core.labels import (
    DUPLICATE, LEFT, MANUAL_PAY, NEW_JOINER, NOT_IN_STAFF, NO_ROSTER_NAME,
    VARYING_PAY, chinese_note,
)
from payroll.core.money import (
    BONUS_MONTHS, OFFICE_SLIP_MINUTES, annual_leave_pay, attendance_bonus, employee_mpf,
    employee_mpf_exempt, employer_mpf,
    mainland_rent, minute_deduction, minutes_for_pay, net_pay, overtime_pay,
    pay_detected_overtime, rest_day_pay, rest_days_given, rest_payout_applies, round_money,
    short_employment_mpf_exempt, unpaid_amount, unused_rest,
)
from payroll.pay.notes import (
    CCTV_COVER, CCTV_UNSURE, _cctv_set_aside, _cover_ot_text, _day_order, _minute_parts,
    _sick_dates, _unpaid_dates, _worst_minutes, cctv_days, cctv_text, charge_worked, clock_review,
    cover_outcome, cover_slip_lines, drop_overtime_on_or_before, early_charges, has_unconfirmed_ot,
    late_charges, no_overtime, office_slip_lates, parse_absence_choices, parse_cctv,
    parse_ot_refused, payable_late, refuse_overtime, suggest_ot, worked_hour_summary,
)
from payroll.pay.segments import (
    MAINLAND_SHEET, _absent_memo, _annual_closing, _bonus_reason, _display_name,
    _employment_window, _empty_balance, _hours_paid, _index_staff, _leaves_in,
    _month_bounds, _override, _partial, _partial_note, _period_text, _picked_number,
    _picked_text, _planned_last, chosen_charge, final_bonus_paid, quarter_history,
    salary_segments, split_basic, staff_scheme, utilities_charged,
)
from payroll.staff.staff import blank_adjustment, employed_in, employed_window, paid_numbers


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
        "basic_override": "",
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
    *, ot_baselines=None,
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
    elif ot_baselines and employee_no in ot_baselines:
        bl_iso = str((ot_baselines[employee_no] or {}).get("as_of_date") or "")[:10]
        m_start, m_end = _month_bounds(info)
        if bl_iso and m_start.isoformat() <= bl_iso <= m_end.isoformat():
            detected = drop_overtime_on_or_before(detected, info["year"], bl_iso)
    all_overtime = "" if left or manual_case else suggest_ot(detected)
    ot_refused = [] if left else parse_ot_refused(adj.get("ot_refused"))
    detected = refuse_overtime(detected, set(ot_refused))
    basic_override = None if left else _override(adj.get("basic_override"))
    full_basic = basic_override if basic_override is not None else _num(person.basic_salary)
    partial = (not left) and (basic_override is None) and _partial(window, info)
    basic = 0 if left else (full_basic if not partial else round_money(full_basic / days * ((window[1] - window[0]).days + 1)))
    salary_split = ""
    if not left and basic_override is None and window is not None:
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
    owner = _varying_pay(record, person.slip_name)
    joined = _as_date(record.get("join_date")) if record is not None else None
    office_probation_ph = (
        unpaid_probation_holidays(info, book, joined, window=window)
        if (book == "admin" and not left and not owner and not manual_case)
        else []
    )
    default_unpaid_days = _num(detected["unpaid_days"]) + len(office_probation_ph)
    unpaid_days = 0 if left else _picked_number(adj.unpaid_days, default_unpaid_days)
    sick_days = 0 if left else _picked_number(adj.sick_days, detected["sick_days"])
    sick_hours = 0 if left else _num(adj.get("sick_hours"))
    unpaid = 0 if left else unpaid_amount(full_basic, days, unpaid_days)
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
    opening_ot = 0.0 if left or book == "admin" else max(
        0.0, _num(bal.get("opening_ot_hours") if hasattr(bal, "get") else 0),
    )
    month_ot = 0.0 if left else float(_hours_paid(adj, detected.get("ot_hours")) or 0)
    if late_rule:
        pool = 0 if left else int(round((opening_ot + month_ot) * 60))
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
    raw_late_days = list(late_days)
    raw_early_days = list(early_days)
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
    bonus_early_days = list(raw_early_days)
    if cover_result:
        for label, minutes, side, _original in cover_result["short"]:
            if side == "early" and minutes > 0:
                bonus_early_days.append((label, minutes))
    bonus_early_mins = sum(minutes for _label, minutes in bonus_early_days)
    slip_late = "" if left or book != "admin" else _text(adj.get("slip_late"))
    office_marked = [] if book != "admin" or left else office_slip_lates(detected.get("late_text"))
    if slip_late == "yes":
        late_buffer = list(office_marked)
    elif not left and book != "admin":
        charged_late = {label for label, _minutes in late_days}
        late_buffer = [(label, minutes) for label, minutes in raw_late_days if label not in charged_late]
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
        paid_hours = opening_ot + month_ot
    from payroll.staff.contracts import term_cutoff
    contract = term_cutoff(record, window[1]) if record is not None and window is not None else None
    contract_ends = contract is not None and window is not None and window[0] <= contract <= window[1]
    leaving = not left and _leaves_in(window, record, planned, contract_ends)
    if left or not pay_detected_overtime(adj.get("ot_choice"), leaving, office=book == "admin"):
        ot_pay = 0
        closing_ot = 0.0 if left or book == "admin" else round(paid_hours, 2)
    else:
        ot_pay = overtime_pay(full_basic, days, paid_hours)
        closing_ot = 0.0
    manual = 0 if left else _num(adj.manual_delta)
    subtotal = round_money(basic + other_income + ot_pay - rent - unpaid - water - electricity) if not left else 0
    # Office staff and owners have no monthly rest-day bank, so days off never carry as a debt.
    banked = not left and book != "admin" and not owner
    opening_rest = _num(bal.opening_rest) if banked else 0
    entitlement = 0 if left or owner else rest_days_given(book, scheme, person.rest_days_month, info)
    month_start, month_end = _month_bounds(info)
    new_joiner = joined is not None and month_start <= joined <= month_end
    if banked and new_joiner:
        employed_days = 0 if window is None else (window[1] - window[0]).days + 1
        entitlement = min(entitlement, float(math.floor(employed_days / 5)))
    fewer_rest = False
    if banked and scheme != "rent" and _num(bal.get("had_sick") if hasattr(bal, "get") else 0):
        entitlement = max(0, entitlement - 1)
        fewer_rest = True
    statutory = 0 if left or owner else _picked_number(adj.statutory_days, statutory_holidays_for(info, book, joined))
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
            bonus_early_mins,
            unpaid_days + (sick_days if _is_blank(adj.unpaid_days) else 0),
            _num(adj.absent_days) + len(pending_absence),
            _override(adj.bonus_override),
        )
    history = []
    payout_month = int(info["month"]) in BONUS_MONTHS
    if not left and book != "admin" and (payout_month or leaving):
        raw_history = quarter_history(info, staff_id, employee_no)
        if bonus_ok or any(amount for _month, amount in raw_history):
            history = raw_history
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
    rest_pay = rest_day_pay(full_basic, rest_pay_days)
    if rest_pay:
        other_income = round_money(float(other_income or 0) + rest_pay)
    if not left:
        subtotal = round_money(
            basic + other_income + ot_pay + bonus_paid + manual - rent - unpaid - water - electricity
        )
        if settled:
            income = float(basic or 0) + float(other_income or 0) + float(ot_pay or 0) + float(bonus_paid or 0)
            if manual > 0:
                income += manual
            mpf_income = round_money(max(0, income))
            mpf_ee = employee_mpf(mpf_income, scheme)
            mpf_er = employer_mpf(mpf_income, scheme)
        elif (int(info["year"]), int(info["month"])) >= (2026, 11):
            mpf_income = round_money(max(0, subtotal))
            leave_end = _as_date(record.get("leave_date")) if record is not None else None
            if leave_end is None:
                leave_end = planned
            if short_employment_mpf_exempt(joined, leave_end):
                mpf_ee = 0.0
                mpf_er = 0.0
            else:
                mpf_ee = 0.0 if employee_mpf_exempt(joined, month_start) else employee_mpf(mpf_income, scheme)
                mpf_er = employer_mpf(mpf_income, scheme)
        elif leaving:
            # Payment 收入: basic salary plus the other income lines. Allowances and deductions are outside it.
            income = float(basic or 0) + float(other_income or 0) + float(ot_pay or 0) + float(bonus_paid or 0)
            if manual > 0:
                income += manual
            mpf_income = round_money(max(0, income))
            mpf_ee = employee_mpf(mpf_income, scheme)
            mpf_er = employer_mpf(mpf_income, scheme)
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
    if office_probation_ph and _is_blank(adj.unpaid_days):
        ph_txt = "、".join(f"{d.day}/{d.month}" for d in office_probation_ph)
        flags.append(f"未滿3個月試用期，公眾假期 {ph_txt} 不屬有薪假，已自動扣薪 {len(office_probation_ph)} 日。")
    if pending_absence:
        flags.append("缺勤未確認：" + "、".join(pending_absence))
    if employee_no in duplicate_ids:
        flags.append(f"{DUPLICATE} {employee_no}")
    if manual_case:
        flags.append(MANUAL_PAY[employee_no])
    elif not left:
        if late_rule and (cctv_marks or out_marks) and _text(detected.get("missing_dates")):
            kept_missing = []
            for token in [p.strip() for p in _text(detected.get("missing_dates")).split("、") if p.strip()]:
                if token.endswith("上班") and cctv_marks.get(token[:-2]) == 0:
                    continue
                if token.endswith("下班") and out_marks.get(token[:-2]) == 0:
                    continue
                kept_missing.append(token)
            review_detected = dict(detected)
            review_detected["missing_dates"] = "、".join(kept_missing)
            review_detected["missing_days"] = len(kept_missing)
        else:
            review_detected = detected
        flags.extend(problem_lines(review_detected))
        reason = _bonus_reason(
            bonus_ok, partial, worst_late, detected, unpaid_days, sick_days, pending_absence,
            early_days=bonus_early_days,
        )
        if time_choice == "forgot" and str(reason).startswith("遲到"):
            reason = _bonus_reason(
                bonus_ok, partial, 0, detected, unpaid_days, sick_days, pending_absence,
                early_days=bonus_early_days,
            )
            bonus = 0 if left or manual_case or (partial and _override(adj.bonus_override) is None) else attendance_bonus(
                bonus_ok, 0, bonus_early_mins,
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
                f"{label} 遲到 {cctv_marks[label]} 分鐘"
                for label in flagged
                if label in cctv_marks and not _cctv_set_aside(cctv_marks[label]) and cctv_marks[label] > 0
            ] + [
                f"{label} 早走 {out_marks[label]} 分鐘"
                for label in flagged_out
                if label in out_marks and not _cctv_set_aside(out_marks[label]) and out_marks[label] > 0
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
    if (suggestion or opening_ot > 0) and cover_result and cover_result["items"]:
        suggestion = _cover_ot_text(
            suggestion,
            cover_result["pool"] / 60,
            cover_result["remaining"] / 60,
            cover_slip_lines(cover_result["items"]),
            rewrite=bool(cover_result["used"]),
            opening_hours=opening_ot,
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
        "sick_dates": "" if left else _sick_dates(detected.get("sick_dates"), absence_labels, absence),
        "unpaid_dates": "" if left else _unpaid_dates(detected.get("unpaid_dates"), absence_labels, absence),
        "birthday_days": birthday_days,
        "birthday_dates": "" if left else _text(detected.get("birthday_dates")),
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
        "opening_ot_hours": opening_ot,
        "closing_ot_hours": closing_ot,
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
        "basic_override": "" if left or basic_override is None else basic_override,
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
        "approved": "" if (
            left
            or bonus_unanswered
            or bool(cctv_pending or out_pending or pending_absence)
            or bool(office_marked and slip_late not in {"yes", "no"})
            or has_unconfirmed_ot(suggestion, adj.ot_text, adj.get("ot_refused"))
        ) else _text(adj.approved),
        "pay_this": False if employee_no in outside_monthly else include_in_month_pay(
            not left, staff_id, employee_no, early_ids, early_numbers,
        ),
        "show_on_review": employee_no not in outside_monthly,
        "show_not_on_slip": False,
        "owner_pay": bool(varying),
        "detected_raw": _dump_detected(raw_detected),
    }
    return row, roster_name
