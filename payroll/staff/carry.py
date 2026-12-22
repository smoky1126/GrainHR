"""Leave still to take, carried forward from the last finished salary.

November's salary may not be issued yet. The holiday page then starts from
the last closing file, subtracts leave taken in the months after that, and
adds each of those months' rest days. Someone already paid early keeps the
balance on that slip.
"""

import re
from datetime import date

import pandas as pd

from payroll.core.config import home, parse_month
from payroll.core.holidays import holiday_count, statutory_holidays_for
from payroll.core.money import unused_rest
from payroll.staff.staff import _as_date, _text

_FILE = re.compile(r"^(\d{4})_(\d{2})_(open|close)(?:_([A-Za-z0-9]+))?\.xlsx$")
_CACHE = {}


def carry_note(info):
    """One sentence for the holiday page."""
    return _cached(info)[1]


def carried_leave(info):
    """employee number to remaining annual leave, its labels, and rest days."""
    return _cached(info)[0]


def _cached(info):
    from payroll.ingest.store import cached_frame

    stored = cached_frame("carry", info.get("key"))
    if isinstance(stored, dict) and "balances" in stored and "note" in stored:
        return stored["balances"], stored["note"]
    key = str(info.get("key") or "")
    stamp = _stamp(info)
    hit = _CACHE.get(key)
    if hit and hit[0] == stamp:
        return hit[1], hit[2]
    balances, note = _build(info)
    _CACHE[key] = (stamp, balances, note)
    return balances, note


def _stamp(info):
    paths = []
    folder = home() / "data" / "balances"
    if folder.exists():
        paths.extend(sorted(folder.glob("*.xlsx")))
    from payroll.staff.staff import pay_table_path
    for book in ("bg", "md", "admin"):
        paths.append(pay_table_path(book))
    year, month = int(info["year"]), int(info["month"])
    cursor = date(year, month, 1)
    for _step in range(6):
        if cursor.month == 1:
            cursor = date(cursor.year - 1, 12, 1)
        else:
            cursor = date(cursor.year, cursor.month - 1, 1)
        earlier = parse_month(f"{cursor.year:04d}-{cursor.month:02d}")
        paths.append(earlier["system"] / "days.xlsx")
        paths.append(earlier["system"] / "early_paid.xlsx")
    paths.append(info["system"] / "days.xlsx")
    paths.append(info["system"] / "early_paid.xlsx")
    found = []
    for path in paths:
        try:
            stat = path.stat()
        except OSError:
            found.append((str(path), 0, 0))
        else:
            found.append((str(path), stat.st_mtime_ns, stat.st_size))
    return tuple(found)


def _build(info):
    from payroll.core.labels import BOOKS
    from payroll.staff.staff import pay_table_path

    tables = {}
    for book in BOOKS:
        path = pay_table_path(book)
        if path.exists():
            tables[book] = pd.read_excel(path, engine="openpyxl")
    balances = {}
    sources = []
    rolled = []
    early_months = []
    viewed = date(int(info["year"]), int(info["month"]), 1)
    seen_months = {}
    for book in tables:
        source = _source(book, viewed)
        if source is None:
            continue
        sources.append(source)
        _read_source(balances, tables[book], source)
        if source["final"]:
            continue
        cursor = source["start"]
        while cursor <= viewed:
            month_info = parse_month(f"{cursor.year:04d}-{cursor.month:02d}")
            paid = _early_balances(month_info, book)
            if paid:
                early_months.append(cursor)
            for number, item in paid.items():
                balances[number] = item
                balances[number]["settled"] = True
            if (month_info["system"] / "days.xlsx").exists():
                rolled.append(cursor)
                if month_info["key"] not in seen_months:
                    seen_months[month_info["key"]] = _attendance(month_info)
                _apply_month(balances, tables[book], book, month_info, paid, seen_months[month_info["key"]])
            if cursor.month == 12:
                cursor = date(cursor.year + 1, 1, 1)
            else:
                cursor = date(cursor.year, cursor.month + 1, 1)
    return _public(balances), _note(sources, rolled, early_months)


def _public(balances):
    shown = {}
    for number, item in balances.items():
        buckets = [(label, days) for label, days in item.get("buckets") or [] if label or days]
        total = None
        parts = []
        for label, days in buckets:
            total = days if total is None else total + days
            parts.append(f"{label} {days:g}".strip() if label else f"{days:g}")
        shown[number] = {
            "annual": total,
            "annual_detail": "、".join(part for part in parts if part),
            "rest": item.get("rest"),
        }
    return shown


def _note(sources, rolled, early_months):
    if not sources:
        return "還沒有出糧結餘可以結轉。"
    first = min(sources, key=lambda item: item["when"])
    text = f"由{first['when'].year}年{first['when'].month}月出糧結餘計起。"
    latest_close = max((item["when"] for item in sources if item["kind"] == "close"), default=None)
    months = []
    seen = set()
    for item in sorted(rolled):
        if latest_close is not None and item <= latest_close:
            continue
        key = (item.year, item.month)
        if key in seen:
            continue
        seen.add(key)
        months.append(f"{item.year}年{item.month}月")
    if months:
        text += f"未出糧的{'、'.join(months)}已扣已放的年假。"
    if early_months:
        text += "提前出糧的同事用該張糧單的結餘。"
    return text


def _source(book, viewed):
    """The balance a later month starts from. A closing file is the end of its month."""
    files = _balance_files(book)
    closes = [item for item in files if item["kind"] == "close" and item["when"] <= viewed]
    if closes:
        chosen = max(closes, key=lambda item: item["when"])
        start = _next_month(chosen["when"])
        return {**chosen, "final": chosen["when"] == viewed, "start": start}
    opens = [item for item in files if item["kind"] == "open" and item["when"] <= viewed]
    if not opens:
        return None
    chosen = max(opens, key=lambda item: item["when"])
    return {**chosen, "final": False, "start": chosen["when"]}


def _next_month(when):
    if when.month == 12:
        return date(when.year + 1, 1, 1)
    return date(when.year, when.month + 1, 1)


def _balance_files(book):
    folder = home() / "data" / "balances"
    if not folder.exists():
        return []
    found = []
    for path in folder.glob("*.xlsx"):
        match = _FILE.match(path.name)
        if not match:
            continue
        which = match.group(4) or "bg"
        if which != book:
            continue
        found.append({
            "when": date(int(match.group(1)), int(match.group(2)), 1),
            "kind": match.group(3),
            "path": path,
        })
    return found


def _read_source(balances, table, source):
    numbers = {}
    for _, row in table.iterrows():
        number = _text(row.get("employee_no"))
        staff_id = _text(row.get("staff_id"))
        if number and staff_id:
            numbers[staff_id] = number
    frame = pd.read_excel(source["path"], engine="openpyxl")
    for _, row in frame.iterrows():
        number = _text(row.get("employee_no")) or numbers.get(_text(row.get("staff_id")))
        if not number:
            continue
        buckets = []
        for index in (1, 2):
            label = _year_label(row.get(f"al_{index}_label"))
            days = _number(row.get(f"al_{index}_opening"))
            if not label and days is None:
                continue
            buckets.append((label, 0.0 if days is None else days))
        balances[number] = {
            "rest": _number(row.get("opening_rest")),
            "buckets": buckets,
            "settled": False,
        }


def _year_label(value):
    text = _text(value).rstrip(":：").strip()
    if not text:
        return ""
    if "合約" in text:
        text = re.sub(r"未使用年假", "", text).strip()
    year = re.search(r"20\d{2}", text)
    return year.group(0) if year else text


def _number(value):
    text = _text(value)
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _apply_month(balances, table, book, info, already, taken=None):
    taken_rest, taken_annual = taken if taken is not None else _attendance(info)
    entitlement = _entitlements(table, book, info)
    joins = _join_dates()
    gone = _left_before(info)
    numbers = {_text(row.get("employee_no")) for _, row in table.iterrows()}
    numbers.discard("")
    for number in numbers:
        if number in already or number in gone or balances.get(number, {}).get("settled"):
            continue
        item = balances.get(number)
        if item is None:
            continue
        granted = entitlement.get(number, 0)
        statutory = 0 if book == "admin" else statutory_holidays_for(info, book, joins.get(number))
        # Office staff and owners have no monthly rest-day bank. Roster days off are not a debt.
        if granted is not None and (granted or statutory):
            opening = item.get("rest") or 0
            item["rest"] = unused_rest(opening, granted, statutory, taken_rest.get(number, 0))
        _spend_annual(item, taken_annual.get(number, 0))


def _join_dates():
    from payroll.staff.staff import load_staff

    try:
        staff = load_staff()
    except SystemExit:
        return {}
    out = {}
    for _, row in staff.iterrows():
        number = _text(row.get("employee_no"))
        joined = _as_date(row.get("join_date"))
        if number and joined is not None:
            out[number] = joined
    return out


def _spend_annual(item, taken):
    remaining = float(taken or 0)
    buckets = item.get("buckets") or []
    for index in range(len(buckets) - 1, -1, -1):
        label, days = buckets[index]
        used = min(days, remaining)
        buckets[index] = (label, days - used)
        remaining -= used
    item["buckets"] = buckets


def _entitlements(table, book, info):
    from payroll.core.money import rest_days_given
    from payroll.pay.payroll import _varying_pay, staff_scheme
    from payroll.staff.staff import load_staff

    found = {}
    if "rest_days_month" not in table.columns:
        return found
    try:
        staff = load_staff()
        records = {_text(row.get("employee_no")): row for _, row in staff.iterrows()}
    except SystemExit:
        records = {}
    for _, row in table.iterrows():
        number = _text(row.get("employee_no"))
        if not number:
            continue
        record = records.get(number)
        if _varying_pay(record, row.get("slip_name")):
            found[number] = None
            continue
        scheme = staff_scheme(record, row.get("scheme"))
        found[number] = rest_days_given(book, scheme, _number(row.get("rest_days_month")), info)
    return found


def _left_before(info):
    from payroll.staff.staff import load_staff

    start = date(int(info["year"]), int(info["month"]), 1)
    try:
        staff = load_staff()
    except SystemExit:
        return set()
    gone = set()
    for _, row in staff.iterrows():
        number = _text(row.get("employee_no"))
        left = _as_date(row.get("leave_date"))
        if number and left is not None and left < start:
            gone.add(number)
    return gone


def _attendance(info):
    from payroll.core.excel_io import read_table
    from payroll.ingest.store import get_frame

    frame = get_frame("days", info["key"])
    if frame is None:
        frame = read_table(info["system"] / "days.xlsx")
    if frame is None or "Name" not in getattr(frame, "columns", []):
        return {}, {}
    links = _links(frame)
    rest, annual = {}, {}
    for _, row in frame.iterrows():
        number = links.get(_text(row.get("Name")))
        if not number:
            continue
        kind = _text(row.get("Leave kind")).lower()
        status = _text(row.get("Status"))
        if kind == "rest" or (not kind and "休假" in status):
            rest[number] = rest.get(number, 0) + 1
        elif kind == "annual" or (not kind and "年假" in status):
            annual[number] = annual.get(number, 0) + 1
    return rest, annual


def _links(frame):
    from payroll.attendance.lateness import link_groups
    from payroll.staff.staff import load_staff, pay_table_path
    from payroll.core.excel_io import read_excel

    names = sorted({_text(name) for name in frame["Name"] if _text(name)})
    try:
        staff = load_staff()
    except SystemExit:
        staff = pd.DataFrame()
    part = []
    if "part_time" in getattr(staff, "columns", []):
        part = staff[staff["part_time"].fillna(False).astype(bool)].to_dict("records")
    tables = []
    for book in ("bg", "md", "admin"):
        path = pay_table_path(book)
        if path.exists():
            tables.append(read_excel(path))
    linked = link_groups(names, staff, tables, part)
    return {
        name: (link or {}).get("employee_no")
        for name, link in linked.items()
        if (link or {}).get("employee_no")
    }


def _early_balances(info, book):
    path = info["system"] / "early_paid.xlsx"
    if not path.exists():
        return {}
    try:
        frame = pd.read_excel(path, engine="openpyxl")
    except (OSError, ValueError):
        return {}
    people = []
    for _, row in frame.iterrows():
        if _text(row.get("book")) != book or _text(row.get("kind")) != "full":
            continue
        last = _as_date(row.get("leave_date"))
        number = _text(row.get("employee_no"))
        if not number or last is None:
            continue
        people.append({
            "employee_no": number,
            "staff_id": _text(row.get("staff_id")),
            "book": book,
            "kind": "full",
            "leave_date": last,
            "name": _text(row.get("name")),
        })
    if not people:
        return {}
    from payroll.pay.early import leaver_draft, leaver_row

    plan = {person["employee_no"]: person["leave_date"] for person in people}
    try:
        _booked, draft = leaver_draft(info, book, plan)
    except SystemExit:
        return {}
    found = {}
    for person in people:
        try:
            row = leaver_row(draft, person, allow_closed=True)
        except SystemExit:
            continue
        leave_pay = _number(row.get("leave_pay")) or 0
        buckets = []
        if leave_pay <= 0:
            for index in (1, 2):
                label = _year_label(row.get(f"al_{index}_label"))
                days = _number(row.get(f"al_{index}_days"))
                if label or days:
                    buckets.append((label, 0.0 if days is None else days))
        found[person["employee_no"]] = {
            "rest": _number(row.get("unused_rest")) or 0,
            "buckets": buckets,
            "settled": True,
        }
    return found
