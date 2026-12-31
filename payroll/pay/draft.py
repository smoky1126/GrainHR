"""Build and incrementally reprice monthly payroll drafts, and write closing balances."""

from datetime import date

import pandas as pd

from payroll.attendance.daka import daka_names, load_daka
from payroll.attendance.days import (
    canonical_name_map, empty_summary, fold_roster_aliases, merge_days, problem_lines,
)
from payroll.core.coerce import as_date as _as_date
from payroll.core.coerce import as_float as _num
from payroll.core.coerce import as_text as _text
from payroll.core.config import book_info, home, opening_balance_path, parse_month
from payroll.core.labels import DUPLICATE, MANUAL_PAY, NEW_JOINER, NOT_LINKED, PART_TIME
from payroll.pay.pricing import (
    _blank_row, _clip_facts, _load_detected, _roster_names_on_payroll, price_person,
)
from payroll.pay.segments import (
    _BUILDING, _display_name, _employment_window, _index_staff, _link_office,
    _partial, _planned_last, _roster_spelling,
)
from payroll.staff.staff import employed_in, ensure_adjustments, ensure_pay_table, load_staff, paid_numbers


def _load_ot_baselines():
    """Load locked per-employee OT cutoff dates from roster.db (skipped in demo mode)."""
    import os
    if os.environ.get("PAYROLL_DEMO") == "1":
        return {}
    try:
        from payroll.roster.store import load_ot_baselines
        return load_ot_baselines() or {}
    except Exception:
        return {}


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
    ot_baselines = _load_ot_baselines()
    updated = draft.astype("object")
    for staff_id in wanted:
        people = pay_table[pay_table["staff_id"].map(_text) == staff_id]
        if not len(people):
            return None
        priced, _roster_name = price_person(
            info, book, people.iloc[0], by_number, opening, line_by_id, snapshots,
            info["days"], duplicate_ids, early_ids, early_numbers, outside,
            ot_baselines=ot_baselines,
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
    punches = load_daka(info["daka"]) if info["daka"].exists() else {"__names__": set()}
    seen_daka = daka_names(punches)
    if facts is not None and not facts.empty and "name" in facts.columns:
        facts = fold_roster_aliases(facts, daka_names=seen_daka)
    if only_names is not None:
        expanded = canonical_name_map(only_names, daka_names=seen_daka)
        only_names = set(only_names) | set(expanded.values())
    facts = _clip_facts(facts, windows)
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
    from payroll.pay.early import early_keys
    outside_monthly = no_monthly_pay()
    early_ids, early_numbers = early_keys(info)
    ot_baselines = _load_ot_baselines()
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
            ot_baselines=ot_baselines,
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


def _closing_ot_hours(row):
    """Remaining OT hours to carry into next month; honors a manual `= X` edit in ot_text."""
    import re

    ot_text = _text(getattr(row, "ot_text", ""))
    if ot_text:
        first = ot_text.splitlines()[0]
        match = re.search(r"=\s*(\d+(?:\.\d+)?)\b", first)
        if match and _num(getattr(row, "ot_pay", 0)) == 0:
            return round(float(match.group(1)), 2)
    return round(_num(getattr(row, "closing_ot_hours", 0)), 2)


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
            "opening_ot_hours": _closing_ot_hours(row),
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
