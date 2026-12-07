"""Salary segments, employment windows, quarter bonus history, and utility rules."""

from datetime import date, timedelta

import pandas as pd

from payroll.core.coerce import as_float as _num
from payroll.core.coerce import as_text as _text
from payroll.core.coerce import is_blank as _is_blank
from payroll.core.config import book_info, home, parse_month, pay_table_path
from payroll.core.money import LATE_GRACE_MINUTES, round_money
from payroll.core.names import match_roster_name
from payroll.staff.staff import employed_window

_EARNED = {}
_EARLIER_DRAFTS = {}
_BUILDING = set()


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
        from payroll.pay.draft import build_draft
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


def _bonus_reason(bonus_ok, partial, worst_late, detected, unpaid_days, sick_days, pending, early_days=None):
    if not bonus_ok:
        return "不適用（內地勞工、寫字樓或兼職）"
    if partial:
        return "不是完整月份"
    if float(worst_late or 0) > LATE_GRACE_MINUTES:
        return f"遲到超過 {LATE_GRACE_MINUTES} 分鐘（{detected.get('late_dates', '')}）"
    early_mins = detected.get("early_mins") if early_days is None else sum(m for _l, m in early_days)
    if early_mins:
        dates = detected.get("early_dates", "") if early_days is None else "、".join(
            f"{label} {minutes}分鐘" for label, minutes in early_days
        )
        return f"有早退（{dates}）"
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
