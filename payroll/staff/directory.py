"""A read-only staff master: employment, pay, leave, and the staff-file record.

Salary comes from the pay tables. Annual leave still to take, and unused rest,
are carried forward from the last salary. Annual leave already taken this year
comes from the Staff Holiday Record in the accounting folder.
"""

import calendar
from datetime import date, timedelta

from payroll.core.labels import BOOKS
from payroll.core.settings import groups as group_rows
from payroll.staff.leave_record import annual_leave_taken
from payroll.staff.staff import _as_date, _text, pay_table_path

GROUPS = group_rows()
GROUP_LABEL = dict(GROUPS)


def _optional_number(value):
    text = _text(value)
    if text == "":
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _date_text(value):
    found = _as_date(value)
    if found is None:
        return ""
    return f"{found.year}-{found.month:02d}-{found.day:02d}"


def _blank_pay():
    return {"salary": None, "book": "", "book_key": "", "annual": None, "annual_detail": "", "rest": None}


def _salaries_from_tables():
    """{employee_no: blank pay with salary and payroll filled} from the three pay tables."""
    from payroll.core.excel_io import read_excel
    from payroll.core.timing import step

    found = {}
    with step("pay-tables"):
        for book, label in BOOKS.items():
            path = pay_table_path(book)
            if not path.exists():
                continue
            table = read_excel(path)
            for _, row in table.iterrows():
                number = _text(row.get("employee_no"))
                if not number or number.lower() == "nan" or number in found:
                    continue
                found[number] = _blank_pay()
                found[number]["salary"] = _optional_number(row.get("basic_salary"))
                found[number]["book"] = label
                found[number]["book_key"] = book
    return found


_SALARIES = {}


def _salaries():
    """The pay tables, read again only when one of the files changes."""
    stamp = tuple(_file_stamp(pay_table_path(book)) for book in BOOKS)
    if _SALARIES.get("stamp") != stamp:
        _SALARIES.clear()
        _SALARIES.update(stamp=stamp, found=_salaries_from_tables())
    return _SALARIES["found"]


def _file_stamp(path):
    try:
        stat = path.stat()
    except OSError:
        return (str(path), 0, 0)
    return (str(path), stat.st_mtime_ns, stat.st_size)


def pay_from_files(info):
    """Join each payroll's pay table to that same payroll's balance file."""
    from payroll.staff.carry import carried_leave

    found = _salaries_from_tables()
    try:
        carried = carried_leave(info)
    except SystemExit:
        carried = {}
    for number, item in carried.items():
        if number not in found:
            continue
        found[number]["annual"] = item.get("annual")
        found[number]["annual_detail"] = item.get("annual_detail", "")
        found[number]["rest"] = item.get("rest")
    return found


def _pay_stamp(info):
    from payroll.staff.carry import _stamp

    parts = []
    for book in BOOKS:
        path = pay_table_path(book)
        try:
            stat = path.stat()
            parts.append((str(path), stat.st_mtime_ns, stat.st_size))
        except OSError:
            parts.append((str(path), 0, 0))
    try:
        carried = _stamp(info)
    except OSError:
        carried = ()
    return (tuple(parts), tuple(carried))


def _copy_pay(found):
    return {key: dict(value) for key, value in found.items()}


def _cached_pay_from_files(stamp, month_key):
    del stamp
    from payroll.core.config import parse_month
    return pay_from_files(parse_month(month_key))


def _pay_cache():
    from payroll.core.shared_cache import shared_cache
    cached = getattr(_pay_cache, "fn", None)
    if cached is None:
        cached = shared_cache(ttl=6 * 60 * 60)(_cached_pay_from_files)
        _pay_cache.fn = cached
    return cached


def _pay_and_leave(info):
    """Leave balances from the worker's copy, with salaries read from the pay tables as they are now.

    Rebuilding the balances takes seconds and the worker keeps them current, so a salary
    saved a moment ago is the only thing the page reads again.
    """
    from payroll.ingest.store import load_pay

    stored = load_pay(info["key"])
    if stored is None:
        return _copy_pay(_pay_cache()(_pay_stamp(info), info["key"]))
    found = _copy_pay(stored)
    for number, item in found.items():
        item.update(salary=None, book="", book_key="")
    for number, current in _salaries().items():
        item = found.setdefault(number, _blank_pay())
        item.update(salary=current["salary"], book=current["book"], book_key=current["book_key"])
    return found


def staff_group(department, employment, position, sheet="", employee_no=""):
    """Which staff list this person belongs to. Mainland workers are split by company."""
    from payroll.core.settings import match_tokens, prefixes

    dept = _text(department)
    job = _text(position)
    part_time = "兼職" in _text(employment)
    second = any(token and token in dept for token in match_tokens())
    if _text(sheet) == "內地勞工":
        return "md_esl" if second else "bg_esl"
    if part_time:
        return "md_pt" if second else "bg_pt"
    if "Office" in dept or "Administration" in dept:
        return "admin"
    if second:
        return "md_ft"
    if "Retail" in dept:
        return "bg_retail"
    if "Bread" in dept or "Baker" in job or "麵包" in job:
        return "bg_prod"
    code = _text(employee_no).upper()
    if code:
        by_prefix = sorted(
            ((str(prefix).upper(), key) for key, prefix in prefixes().items() if str(prefix).strip()),
            key=lambda item: len(item[0]),
            reverse=True,
        )
        for prefix, key in by_prefix:
            if code.startswith(prefix) and len(code) > len(prefix) and code[len(prefix)].isdigit():
                return key
    return ""


def service_until(join_value, leave_value, year, month, today=None):
    """Years, months, and days from the join date to the end of this month, or to the leave date.

    The current month counts to today.
    """
    joined = _as_date(join_value)
    if joined is None:
        return "", None
    left = _as_date(leave_value)
    month_end = calendar.monthrange(int(year), int(month))[1]
    end = date(int(year), int(month), month_end)
    today = today or date.today()
    if (today.year, today.month) == (int(year), int(month)):
        end = today
    if left is not None and left < end:
        end = left
    if end < joined:
        return "0年0個月", "0年0個月0日"
    years = end.year - joined.year
    months = end.month - joined.month
    day_part = end.day - joined.day
    if day_part < 0:
        months -= 1
        previous = end.replace(day=1) - timedelta(days=1)
        day_part += previous.day
    if months < 0:
        years -= 1
        months += 12
    return f"{years}年{months}個月", f"{years}年{months}個月{day_part}日"


def annual_entitlement(join_value, leave_value, year, month):
    """Annual leave for the year of service they are in. First year 10, second 12, then 14."""
    joined = _as_date(join_value)
    if joined is None:
        return None
    left = _as_date(leave_value)
    month_end = calendar.monthrange(int(year), int(month))[1]
    end = date(int(year), int(month), month_end)
    if left is not None and left < end:
        end = left
    if end < joined:
        return 0
    completed = end.year - joined.year
    if (end.month, end.day) < (joined.month, joined.day):
        completed -= 1
    if completed >= 2:
        return 14
    if completed == 1:
        return 12
    return 10


def _status(record):
    status = _text(record.get("status"))
    if status == "已離職":
        return "已離職"
    if status in {"", "在職"}:
        return "在職"
    return status or "在職"


def _person_text(record, key):
    return _text(record.get(key)) if hasattr(record, "get") else ""


def _hourly_from_file(stamp, month_key):
    del stamp
    from payroll.core.config import parse_month
    from payroll.pay.part_time import load_pt

    lines, _meta = load_pt(parse_month(month_key))
    rates = {}
    for _, row in lines.iterrows():
        number = _text(row.get("employee_no"))
        if number and number.lower() != "nan":
            rates[number] = _optional_number(row.get("rate"))
    return rates


def _hourly_cache():
    from payroll.core.shared_cache import shared_cache
    cached = getattr(_hourly_cache, "fn", None)
    if cached is None:
        cached = shared_cache(ttl=6 * 60 * 60)(_hourly_from_file)
        _hourly_cache.fn = cached
    return cached


def _hourly_rates(info):
    from payroll.pay.part_time import pt_path

    path = pt_path(info)
    try:
        stat = path.stat()
        stamp = (str(path), stat.st_mtime_ns, stat.st_size)
    except OSError:
        stamp = (str(path), 0, 0)
    return dict(_hourly_cache()(stamp, info["key"]))


def staff_directory(info, staff):
    """One row per staff-file record, including people who have left."""
    pay = _pay_and_leave(info)
    rates = _hourly_rates(info)
    taken, leave_through = annual_leave_taken(staff, info["year"], info["month"])
    rows = []
    for _, record in staff.iterrows():
        number = _text(record.get("employee_no"))
        if not number or number.lower() == "nan":
            continue
        paid = pay.get(number, _blank_pay())
        chinese_name = _text(record.get("name_zh"))
        english_name = _text(record.get("name_en"))
        name = " ".join(part for part in (chinese_name, english_name) if part)
        group = staff_group(
            record.get("department"), record.get("employment"), record.get("position"), record.get("sheet"),
            employee_no=number,
        )
        years, days = service_until(record.get("join_date"), record.get("leave_date"), info["year"], info["month"])
        hourly = "兼職" in _text(record.get("employment"))
        salary = paid.get("salary")
        if salary is None and hourly:
            salary = rates.get(number)
        rows.append({
            "employee_no": number,
            "name": name or number,
            "name_zh": chinese_name,
            "name_en": english_name,
            "roster_hint": _text(record.get("roster_hint")),
            "status": _status(record),
            "group": group,
            "group_label": GROUP_LABEL.get(group, "未分類"),
            "sheet": _text(record.get("sheet")),
            "position": _text(record.get("position")),
            "department": _text(record.get("department")),
            "employment": _text(record.get("employment")),
            "join_date": _date_text(record.get("join_date")),
            "leave_date": _date_text(record.get("leave_date")),
            "service": years,
            "service_days": days,
            "book": paid.get("book", ""),
            "book_key": paid.get("book_key", ""),
            "salary": salary,
            "pay_basis": "時薪" if hourly else "月薪",
            "annual_entitled": annual_entitlement(
                record.get("join_date"), record.get("leave_date"), info["year"], info["month"],
            ),
            "annual": paid.get("annual"),
            "annual_detail": paid.get("annual_detail", ""),
            "annual_taken": taken.get(number),
            "leave_through": leave_through,
            "rest": paid.get("rest"),
            "gender": _person_text(record, "gender"),
            "birth_date": _date_text(record.get("birth_date")),
            "marital": _person_text(record, "marital"),
            "phone": _person_text(record, "phone"),
            "email": _person_text(record, "email"),
            "briefing": _person_text(record, "briefing"),
            "address": _person_text(record, "address"),
            "hkid": _person_text(record, "hkid"),
            "bank_name": _person_text(record, "bank_name"),
            "bank_account": _person_text(record, "bank_account"),
            "emergency_name": _person_text(record, "emergency_name"),
            "emergency_relation": _person_text(record, "emergency_relation"),
            "emergency_phone": _person_text(record, "emergency_phone"),
            "emergency_name_2": _person_text(record, "emergency_name_2"),
            "emergency_relation_2": _person_text(record, "emergency_relation_2"),
            "emergency_phone_2": _person_text(record, "emergency_phone_2"),
            "contract_end": _date_text(record.get("contract_end")),
            "contract_no": _person_text(record, "contract_no"),
            "permit_address": _person_text(record, "permit_address"),
        })
    rows.sort(key=lambda row: (row["status"] != "在職", row["group_label"], row["employee_no"]))
    return rows
