"""Part-time pay. Hours come from the roster shift, not the full-time salary.

The two part-time companies are paid separately. Each has its own transaction number.
Employer MPF is 5% of pay when the person is on MPF, including pay under $7,100
and the first 60 days. Employee MPF starts once 60 days are complete, and only
when pay is at least $7,100. Overtime is not added. A day of 休假 is not a shift.
"""

import calendar
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from io import BytesIO
import math
import os
import re

import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from payroll.core.config import MPF_MAX_INCOME, MPF_MIN_INCOME, MPF_RATE
from payroll.core.labels import SCHEME_STORED
from payroll.core.settings import match_tokens, part_time_books
from payroll.core.names import chinese
from payroll.staff.staff import _as_date, _text, employed_in

PT_BOOKS = part_time_books()
PT_COLUMNS = [
    "employee_no", "rate", "scheme", "extra_hours", "extra_amount", "extra_note",
    "bank", "account", "pay_this",
]
_TIME = re.compile(r"(\d{1,2}):(\d{2})\s*[-–]\s*(\d{1,2}):(\d{2})")
_PT_TAIL = re.compile(r"\s*[\(（]\s*PT\s*[\)）]\s*$", re.I)
_PT_SAME = str.maketrans({"鈴": "玲"})
_CENT = Decimal("0.01")


def pt_path(info):
    return info["system"] / "pay_table_pt.xlsx"


def pt_company(record):
    text = f"{_text(record.get('department'))} {_text(record.get('position'))}"
    if any(token and token in text for token in match_tokens()):
        return "md"
    return "bg"


def excel_money(value):
    return float(Decimal(value).quantize(_CENT, rounding=ROUND_HALF_UP))


def shift_hours(roster):
    text = _text(roster)
    total = Decimal("0")
    for match in _TIME.finditer(text):
        start = int(match.group(1)) * 60 + int(match.group(2))
        end = int(match.group(3)) * 60 + int(match.group(4))
        if end <= start:
            end += 24 * 60
        total += Decimal(end - start) / Decimal(60)
    return total


def _zh(text):
    return chinese(text).translate(_PT_SAME)


def _strip_pt(name):
    return _PT_TAIL.sub("", _text(name)).strip()


def _shop_matches(department, shops):
    dept = _text(department).upper()
    if not dept or not shops:
        return False
    from payroll.attendance.days import shop_code
    dept_token = re.split(r"[\s\-–/]+", dept)[0]
    codes = {shop_code(s).upper() for s in shops if _text(s)} | {
        re.split(r"[_\s\-–/]+", _text(s).upper())[0] for s in shops if _text(s)
    }
    codes.discard("")
    return bool(dept_token and dept_token in codes)


def link_facts(people, fact_names, fact_shops=None):
    """Which roster names belong to each part-time employee.

    Match Chinese names first, then nickname hints. When two PT staff share a
    nickname (e.g. two Kellys), prefer the one not already linked by Chinese
    name, then the one whose department matches the roster shop, then the one
    with a department filled in.
    """
    assigned = {_text(person.get("employee_no")): [] for person in people}
    pending = []
    for fact in fact_names:
        key = _strip_pt(fact)
        if not key:
            continue
        zh_hits = [person for person in people if _zh(person.get("name_zh")) and _zh(person.get("name_zh")) == _zh(key)]
        if len(zh_hits) == 1:
            assigned[_text(zh_hits[0].get("employee_no"))].append(str(fact))
            continue
        if len(zh_hits) > 1:
            continue
        pending.append((fact, key))
    for fact, key in pending:
        hint_hits = [
            person for person in people
            if _text(person.get("roster_hint")).lower() == key.lower()
        ]
        chosen = hint_hits
        if len(chosen) > 1:
            unmatched = [person for person in chosen if not assigned.get(_text(person.get("employee_no")))]
            if unmatched:
                chosen = unmatched
        if len(chosen) > 1 and fact_shops:
            shops = fact_shops.get(str(fact))
            by_shop = [person for person in chosen if _shop_matches(person.get("department"), shops)]
            if len(by_shop) == 1:
                chosen = by_shop
        if len(chosen) > 1:
            named = [person for person in chosen if _text(person.get("department"))]
            chosen = named if len(named) == 1 else []
        if len(chosen) == 1:
            assigned[_text(chosen[0].get("employee_no"))].append(str(fact))
    return assigned


def _blank_store():
    lines = pd.DataFrame(columns=PT_COLUMNS)
    meta = pd.DataFrame([{"bg_reference": "", "md_reference": ""}])
    return lines, meta


_PT = {}


def load_pt(info):
    path = pt_path(info)
    if not path.exists():
        return _blank_store()
    try:
        stat = path.stat()
        key = (str(path), stat.st_mtime_ns, stat.st_size)
    except OSError:
        key = None
    if key is not None and _PT.get("key") == key:
        return _PT["lines"].copy(), _PT["meta"].copy()
    from payroll.core.excel_io import read_excel
    try:
        lines = read_excel(path, sheet_name="lines")
    except ValueError:
        lines = pd.DataFrame(columns=PT_COLUMNS)
    try:
        meta = read_excel(path, sheet_name="meta")
    except ValueError:
        meta = pd.DataFrame([{"bg_reference": "", "md_reference": ""}])
    for column in PT_COLUMNS:
        if column not in lines.columns:
            lines[column] = "" if column in {"employee_no", "scheme", "extra_note", "bank", "account", "pay_this"} else 0
    if meta.empty:
        meta = pd.DataFrame([{"bg_reference": "", "md_reference": ""}])
    for column in ("bg_reference", "md_reference"):
        if column not in meta.columns:
            meta[column] = ""
    if key is not None:
        _PT["key"] = key
        _PT["lines"] = lines.copy()
        _PT["meta"] = meta.copy()
    return lines, meta


def _load_checks_frame(path):
    from payroll.core.excel_io import read_excel
    from payroll.pay.pt_verify import CHECK_COLUMNS

    if not path.exists():
        return pd.DataFrame(columns=CHECK_COLUMNS)
    try:
        frame = read_excel(path, sheet_name="checks")
    except ValueError:
        return pd.DataFrame(columns=CHECK_COLUMNS)
    for col in CHECK_COLUMNS:
        if col not in frame.columns:
            frame[col] = ""
    return frame[CHECK_COLUMNS]


def load_pt_checks(info):
    """{(employee_no, int(day)): {'hours': float|None, 'verified': 'Y'|'N', 'note': str}}."""
    path = pt_path(info)
    if not path.exists():
        return {}
    try:
        stat = path.stat()
        key = (str(path), stat.st_mtime_ns, stat.st_size)
    except OSError:
        key = None
    if key is not None and _PT.get("key") == key and "checks" in _PT:
        return dict(_PT["checks"])
    frame = _load_checks_frame(path)
    out = {}
    for row in frame.to_dict("records"):
        emp = _text(row.get("employee_no"))
        try:
            day = int(float(row.get("day")))
        except (TypeError, ValueError):
            continue
        if not emp:
            continue
        raw_h = row.get("hours")
        hours = None
        if raw_h is not None and not pd.isna(raw_h) and _text(raw_h) != "":
            try:
                hours = float(raw_h)
            except (TypeError, ValueError):
                hours = None
        out[(emp, day)] = {
            "hours": hours,
            "verified": "Y" if _text(row.get("verified")).upper() in {"Y", "是", "TRUE", "1"} else "N",
            "note": _text(row.get("note")),
        }
    if key is not None and _PT.get("key") == key:
        _PT["checks"] = dict(out)
    return out


def _write_pt(info, lines, meta, checks=None):
    from payroll.pay.pt_verify import CHECK_COLUMNS

    path = pt_path(info)
    if checks is None:
        checks = _load_checks_frame(path)
    elif not isinstance(checks, pd.DataFrame):
        checks = pd.DataFrame(checks, columns=CHECK_COLUMNS)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.stem + "._new.xlsx")
    with pd.ExcelWriter(temp, engine="openpyxl") as writer:
        lines.to_excel(writer, sheet_name="lines", index=False)
        meta.to_excel(writer, sheet_name="meta", index=False)
        checks.to_excel(writer, sheet_name="checks", index=False)
    try:
        os.replace(temp, path)
    except PermissionError as error:
        raise SystemExit(f"請先關閉 Excel 中的 {path.name}，然後再儲存。") from error
    _PT.clear()


def save_pt_checks(info, updates):
    """Save per-day PT verification hours/flags in pay_table_pt.xlsx."""
    from payroll.pay.pt_verify import CHECK_COLUMNS, quantize_quarter

    lines, meta = load_pt(info)
    existing = load_pt_checks(info)
    changes = {}
    for item in updates:
        emp = _text(item.get("employee_no"))
        try:
            day = int(item.get("day"))
        except (TypeError, ValueError):
            continue
        if not emp:
            continue
        raw_h = item.get("hours")
        hours = float(quantize_quarter(raw_h)) if raw_h is not None and not pd.isna(raw_h) and _text(raw_h) != "" else None
        verified = "Y" if (item.get("verified") is True or _text(item.get("verified")).upper() in {"Y", "是", "TRUE", "1"}) else "N"
        prev = existing.get((emp, day)) or {}
        old_v = prev.get("verified") or "N"
        old_h = prev.get("hours")
        if old_v != verified or old_h != hours:
            old_lbl = (f"已核對 {old_h:g} 小時" if old_h is not None else "已核對") if old_v == "Y" else "未核對"
            new_lbl = (f"已核對 {hours:g} 小時" if hours is not None else "已核對") if verified == "Y" else "取消核對"
            changes.setdefault(emp, []).append((f"pt_check:{day}", old_lbl, new_lbl))
        existing[(emp, day)] = {
            "hours": hours,
            "verified": verified,
            "note": _text(item.get("note")),
        }
    rows = [
        {"employee_no": emp, "day": day, **data}
        for (emp, day), data in sorted(existing.items())
    ]
    _write_pt(info, lines, meta, checks=pd.DataFrame(rows, columns=CHECK_COLUMNS))
    if changes:
        from payroll.pay.review import log_changes
        month = info.get("key", "") if isinstance(info, dict) else ""
        for emp, pairs in changes.items():
            log_changes(month, emp, pairs)


def save_pt_lines(info, records):
    lines, meta = load_pt(info)
    stored = {_text(row.get("employee_no")): row for row in lines.to_dict("records")}
    changes = {}
    for record in records:
        number = _text(record.get("employee_no"))
        if not number:
            continue
        scheme = SCHEME_STORED.get(_text(record.get("scheme")), _text(record.get("scheme")) or "mpf")
        if scheme not in {"mpf", "none"}:
            scheme = "mpf"
        pay_this = _text(record.get("pay_this"))
        previous = stored.get(number) or {}
        updated = {
            "employee_no": number,
            "rate": _num(record.get("rate"), 60),
            "scheme": scheme,
            "extra_hours": _num(record.get("extra_hours"), 0),
            "extra_amount": _num(record.get("extra_amount"), 0),
            "extra_note": _text(record.get("extra_note")),
            "bank": _text(record.get("bank")),
            "account": _text(record.get("account")),
            "pay_this": "N" if pay_this in {"N", "否"} else "Y",
        }
        stored[number] = updated
        changes[number] = [
            (field, previous.get(field, ""), updated[field])
            for field in ("rate", "scheme", "extra_hours", "extra_amount", "extra_note", "bank", "account", "pay_this")
        ]
    _write_pt(info, pd.DataFrame(list(stored.values()), columns=PT_COLUMNS), meta)
    from payroll.pay.review import log_changes
    month = info.get("key", "") if isinstance(info, dict) else ""
    for number, pairs in changes.items():
        log_changes(month, number, pairs)


def pt_reference(info, company):
    _lines, meta = load_pt(info)
    value = meta.iloc[0].get(f"{company}_reference")
    return _text(value)


def set_pt_reference(info, company, value, force=False):
    lines, meta = load_pt(info)
    column = f"{company}_reference"
    old = _text(meta.iloc[0].get(column)) if column in meta.columns and len(meta) else ""
    new = _text(value)
    if old and not force:
        if new == old:
            return
        raise SystemExit(f"交易編號（{old}）已儲存並鎖定，不能更改。")
    if not new:
        raise SystemExit("請先輸入交易編號。")
    meta[column] = meta[column].astype(object)
    meta.loc[0, column] = new
    _write_pt(info, lines, meta)
    from payroll.pay.review import log_changes
    month = info.get("key", "") if isinstance(info, dict) else ""
    log_changes(month, company, [(column, old, new)])


def _num(value, default):
    text = _text(value)
    if text == "":
        return float(default)
    try:
        return float(text)
    except ValueError:
        return float(default)


def _load_facts(info, facts):
    if facts is not None:
        return facts
    from payroll.ingest.store import cached_frame
    stored = cached_frame("facts", info["key"])
    if stored is not None:
        return stored
    path = info["system"] / "daily_facts.xlsx"
    if not path.exists():
        return pd.DataFrame(columns=["name", "date", "roster"])
    from payroll.core.excel_io import read_excel
    return read_excel(path)


def _load_days(info, days):
    if days is not None:
        return days
    from payroll.ingest.store import cached_frame
    stored = cached_frame("days", info["key"])
    if stored is not None:
        return stored
    path = info["system"] / "days.xlsx"
    if not path.exists():
        return None
    try:
        from payroll.core.excel_io import read_excel
        return read_excel(path)
    except Exception:
        return None


def _hours_by_day(facts, names, year, month, employee_no="", department="", max_hours=None):
    from payroll.core.settings import pt_max_daily_hours
    from payroll.pay.pt_verify import _cap_for_day

    if max_hours is None:
        max_hours = pt_max_daily_hours()
    days = {}
    if facts is None or facts.empty or not names or "name" not in facts.columns:
        return days
    wanted = set(names)
    subset = facts[facts["name"].astype(str).isin(wanted)]
    for _, row in subset.iterrows():
        when = _as_date(row.get("date"))
        if when is None or when.year != year or when.month != month:
            continue
        amount = shift_hours(row.get("roster"))
        if amount == 0:
            continue
        cap_h = _cap_for_day(employee_no, shop=_text(row.get("shop")), department=department, max_hours=max_hours)
        if cap_h is not None:
            amount = min(amount, cap_h)
        days[when.day] = days.get(when.day, Decimal("0")) + amount
    return days


def _employee_due(join_date, info):
    joined = _as_date(join_date)
    if joined is None:
        return True
    end = date(info["year"], info["month"], info["days"])
    return (end - joined).days + 1 >= 60


def _mpf(salary, scheme, employee_due):
    if scheme != "mpf" or salary <= 0:
        return 0.0, 0.0
    capped = min(Decimal(str(salary)), Decimal(str(MPF_MAX_INCOME)))
    employer = excel_money(capped * Decimal(str(MPF_RATE)))
    if not employee_due or salary < MPF_MIN_INCOME:
        return employer, 0.0
    return employer, excel_money(capped * Decimal(str(MPF_RATE)))


def clip_days(row, last_day, person, info):
    """Drop hours after the leave date and recompute pay.

    Employee MPF's 60-day check uses the leave date, not the month end.
    """
    limit = last_day.day if hasattr(last_day, "day") else int(last_day)
    days = {}
    for day, amount in (row.get("days") or {}).items():
        if int(day) <= limit:
            days[int(day)] = amount
    hours = sum((Decimal(str(amount)) for amount in days.values()), Decimal("0"))
    extra = Decimal(str(row.get("extra_hours") or 0))
    total = hours + extra
    if total < 0:
        total = Decimal("0")
    rate = Decimal(str(row.get("rate") or 0))
    extra_amt = Decimal(str(row.get("extra_amount") or 0))
    salary = max(0.0, excel_money(total * rate + extra_amt))
    through = dict(info)
    through["days"] = limit
    employer, employee = _mpf(salary, row.get("scheme") or "mpf", _employee_due(person.get("join_date"), through))
    transfer = excel_money(Decimal(str(salary)) - Decimal(str(employee)))
    updated = dict(row)
    updated["days"] = days
    updated["hours"] = float(hours)
    updated["total_hours"] = float(total)
    updated["salary"] = salary
    updated["employer_mpf"] = employer
    updated["employee_mpf"] = employee
    updated["transfer"] = transfer
    return updated


def _shop_label(department, company):
    if company == "md":
        from payroll.core.settings import second_shop
        return second_shop() or _text(department).split("-")[0].strip()
    text = _text(department)
    if not text:
        return ""
    return text.split("-")[0].strip().split()[0]


def _prior_month_keys(year, month, count=6):
    keys = []
    y, m = int(year), int(month)
    for _ in range(count):
        m -= 1
        if m == 0:
            m = 12
            y -= 1
        keys.append(f"{y:04d}-{m:02d}")
    return keys


def prior_pt_defaults(info, max_back=6):
    """Carry over per-employee rate/scheme/bank/account from the latest prior month's pay_table_pt.xlsx.

    Never copies extra_hours, extra_amount, extra_note, checks, or transaction references.
    """
    from payroll.core.config import parse_month

    defaults = {}
    if not isinstance(info, dict) or not info.get("year") or not info.get("month"):
        return defaults
    for key in _prior_month_keys(info["year"], info["month"], max_back):
        try:
            prev_info = parse_month(key)
        except Exception:
            continue
        prev_path = pt_path(prev_info)
        if not prev_path.is_file():
            continue
        prev_lines, _meta = load_pt(prev_info)
        for row in prev_lines.to_dict("records"):
            emp = _text(row.get("employee_no"))
            if not emp or emp in defaults:
                continue
            scheme = SCHEME_STORED.get(_text(row.get("scheme")), _text(row.get("scheme")) or "mpf")
            if scheme not in {"mpf", "none"}:
                scheme = "mpf"
            defaults[emp] = {
                "rate": _num(row.get("rate"), 60),
                "scheme": scheme,
                "bank": _text(row.get("bank")),
                "account": _text(row.get("account")),
                "source_month": key,
            }
    return defaults


def build_pt(info, staff, facts=None, lines=None, days=None):
    """One row per part-time person employed this month."""
    from payroll.pay.pt_verify import pt_days_and_checks

    use_days = days is not None or facts is None
    facts = _load_facts(info, facts)
    days_frame = _load_days(info, days) if use_days else None
    carry_defaults = {}
    if lines is None:
        lines, _meta = load_pt(info)
        carry_defaults = prior_pt_defaults(info)
    saved_checks = load_pt_checks(info) if days_frame is not None else {}
    saved = {_text(row.get("employee_no")): row for row in lines.to_dict("records")}
    people = staff[employed_in(staff, info) & staff["part_time"]].to_dict("records")
    fact_names = [] if facts is None or facts.empty or "name" not in facts.columns else list(facts["name"].astype(str).unique())
    if days_frame is not None and not days_frame.empty and "Name" in days_frame.columns:
        seen = set(fact_names)
        for name in days_frame["Name"].astype(str).unique():
            if name not in seen:
                fact_names.append(name)
                seen.add(name)
    fact_shops = {}
    if facts is not None and not facts.empty and {"name", "shop"} <= set(facts.columns):
        for fname, group in facts.groupby(facts["name"].astype(str)):
            fact_shops[fname] = {_text(s) for s in group["shop"].dropna().unique() if _text(s)}
    linked = link_facts(people, fact_names, fact_shops=fact_shops)
    from payroll.pay.early import early_employee_nos
    paid_early = early_employee_nos(info)
    rows = []
    for person in people:
        number = _text(person.get("employee_no"))
        company = pt_company(person)
        stored = saved.get(number)
        inherited = carry_defaults.get(number) if stored is None else None
        carried_over = inherited is not None
        base = stored if stored is not None else (inherited or {})
        scheme = SCHEME_STORED.get(_text(base.get("scheme")), _text(base.get("scheme")) or "mpf")
        if scheme not in {"mpf", "none"}:
            scheme = "mpf"
        fallback_rate = _num(person.get("salary"), 60)
        if fallback_rate <= 0:
            fallback_rate = 60.0
        rate = Decimal(str(_num(base.get("rate"), fallback_rate)))
        extra = Decimal(str(_num((stored or {}).get("extra_hours"), 0)))
        extra_amt = Decimal(str(_num((stored or {}).get("extra_amount"), 0)))
        pay = _text((stored or {}).get("pay_this")) != "N" and number not in paid_early
        if days_frame is not None and not days_frame.empty:
            day_map, checks, day_punches = pt_days_and_checks(
                days_frame, linked.get(number, []), info["year"], info["month"],
                number, saved_checks, shift_hours,
                department=_text(person.get("department")),
            )
        else:
            day_map = _hours_by_day(
                facts, linked.get(number, []), info["year"], info["month"],
                employee_no=number, department=_text(person.get("department")),
            )
            checks = []
            day_punches = {}
        hours = sum(day_map.values(), Decimal("0"))
        total_hours = hours + extra
        if total_hours < 0:
            total_hours = Decimal("0")
        salary = max(0.0, excel_money(total_hours * rate + extra_amt)) if pay else 0.0
        employer, employee = _mpf(salary, scheme, _employee_due(person.get("join_date"), info)) if pay else (0.0, 0.0)
        transfer = excel_money(Decimal(str(salary)) - Decimal(str(employee)))
        rows.append({
            "employee_no": number,
            "company": company,
            "name_zh": _text(person.get("name_zh")),
            "name_en": _text(person.get("name_en")),
            "hint": _text(person.get("roster_hint")),
            "department": _text(person.get("department")),
            "shop": _shop_label(person.get("department"), company),
            "join_date": _as_date(person.get("join_date")),
            "hours": float(hours),
            "total_hours": float(total_hours),
            "extra_hours": float(extra),
            "extra_amount": float(extra_amt),
            "extra_note": _text((stored or {}).get("extra_note")),
            "rate": float(rate),
            "scheme": scheme,
            "pay_this": "Y" if pay else "N",
            "salary": salary,
            "employer_mpf": employer,
            "employee_mpf": employee,
            "transfer": transfer,
            "bank": _text(base.get("bank")),
            "account": _text(base.get("account")),
            "carried_over": carried_over,
            "days": {day: float(amount) for day, amount in day_map.items()},
            "day_punches": day_punches,
            "checks": checks,
            "unverified": sum(1 for item in checks if not item["verified"]),
        })
    rows.sort(key=lambda row: (row["company"], row["name_en"] or row["name_zh"], row["employee_no"]))
    return rows


def _header(row):
    en = row["name_en"] or row["name_zh"]
    nick = row["hint"]
    shop = row["shop"]
    zh = row["name_zh"]
    first = en
    if zh and zh not in first:
        first = f"{first}\n{zh}"
    if nick and nick.lower() not in first.lower():
        first = f"{first}\n{nick}"
    if shop:
        first = f"{first} ({shop})"
    joined = row["join_date"]
    if joined is not None:
        first += f"\n入職日期:{joined.day}/{joined.month}/{joined.year}"
    if row["pay_this"] != "Y":
        first += "\n不出糧"
    return first


def _header_lines(text, width=15):
    total = 0
    for line in str(text or "").splitlines() or [""]:
        units = sum(1.8 if ord(ch) > 127 else 1.0 for ch in line)
        total += max(1, math.ceil(units / max(1, width - 1)))
    return total


def summary_book(info, company, rows, reference):
    """Printable A4-landscape PT summary: one column per person plus a totals column."""
    book = Workbook()
    sheet = book.active
    sheet.title = "PT"
    title = "BG Part-time" if company == "bg" else "MD Part-time"
    people = [row for row in rows if row["company"] == company]
    month_days = calendar.monthrange(int(info["year"]), int(info["month"]))[1]

    font_name = "Microsoft JhengHei"
    title_font = Font(name=font_name, bold=True, size=14)
    sub_font = Font(name=font_name, size=11)
    header_font = Font(name=font_name, bold=True, size=10)
    body_font = Font(name=font_name, size=11)
    label_font = Font(name=font_name, bold=True, size=11)
    total_font = Font(name=font_name, bold=True, size=11)
    note_font = Font(name=font_name, size=10)
    punch_font = Font(name=font_name, size=9.5)
    alert_font = Font(name=font_name, size=8.5)

    header_fill = PatternFill("solid", fgColor="D9E1F2")
    zebra_fill = PatternFill("solid", fgColor="F7F9FC")
    alert_fill = PatternFill("solid", fgColor="FCE4D6")
    summary_fill = PatternFill("solid", fgColor="F2F2F2")
    transfer_fill = PatternFill("solid", fgColor="E2EFDA")
    total_col_fill = PatternFill("solid", fgColor="FFF2CC")

    thin = Side(style="thin", color="BFBFBF")
    med = Side(style="medium", color="595959")
    grid = Border(left=thin, right=thin, top=thin, bottom=thin)
    header_border = Border(left=thin, right=thin, top=med, bottom=med)
    summary_top = Border(left=thin, right=thin, top=med, bottom=thin)
    transfer_border = Border(left=thin, right=thin, top=thin, bottom=med)

    center = Alignment(horizontal="center", vertical="center")
    center_wrap = Alignment(horizontal="center", vertical="center", wrap_text=True)
    left_mid = Alignment(horizontal="left", vertical="center")
    right_mid = Alignment(horizontal="right", vertical="center")

    sheet["A1"] = f"{title} ({info['month']}月份/{info['year']})"
    sheet["A1"].font = title_font
    sheet["A1"].alignment = left_mid
    sheet["A2"] = f"交易編號：{reference}" if reference else "交易編號："
    sheet["A2"].font = sub_font
    sheet["A2"].alignment = left_mid

    total_col = 2 + len(people)
    hdr_a = sheet.cell(3, 1, f"{info['month']}月/{info['year']}")
    hdr_a.font = header_font
    hdr_a.fill = header_fill
    hdr_a.alignment = center_wrap
    hdr_a.border = header_border

    max_lines = 3
    for index, row in enumerate(people):
        col = 2 + index
        text = _header(row)
        max_lines = max(max_lines, _header_lines(text, width=15))
        cell = sheet.cell(3, col, text)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = center_wrap
        cell.border = header_border

    hdr_total = sheet.cell(3, total_col, "總計\nTotal")
    hdr_total.font = header_font
    hdr_total.fill = total_col_fill
    hdr_total.alignment = center_wrap
    hdr_total.border = header_border

    missing_by_person = [
        {c["day"]: c for c in (row.get("checks") or []) if not c.get("complete", True)}
        for row in people
    ]
    for day in range(1, month_days + 1):
        excel_row = 3 + day
        fill = zebra_fill if day % 2 == 0 else None
        day_cell = sheet.cell(excel_row, 1, day)
        day_cell.font = body_font
        day_cell.alignment = center
        day_cell.border = grid
        if fill:
            day_cell.fill = fill
        day_sum = 0.0
        row_has_alert = False
        for index, row in enumerate(people):
            col = 2 + index
            amount = row["days"].get(day)
            miss = missing_by_person[index].get(day)
            punches = (row.get("day_punches") or {}).get(day)
            if miss is not None:
                row_has_alert = True
                hrs_text = f"{float(amount or 0):g}"
                reason = miss.get("reason") or "缺卡"
                ci, co = miss.get("clock_in") or "", miss.get("clock_out") or ""
                if ci or co:
                    text = f"({ci or '缺'}-{co or '缺'}) {hrs_text}\n{reason}"
                else:
                    text = f"{hrs_text} ({reason})"
                cell = sheet.cell(excel_row, col, text)
                cell.font = alert_font
                cell.alignment = center_wrap
                cell.border = grid
                cell.fill = alert_fill
                if amount:
                    day_sum += float(amount)
            elif amount and punches and (punches[0] or punches[1]):
                ci, co = punches[0] or "缺", punches[1] or "缺"
                hrs_text = f"{float(amount):g}"
                cell = sheet.cell(excel_row, col, f"({ci}-{co}) {hrs_text}")
                cell.font = punch_font
                cell.alignment = center
                cell.border = grid
                day_sum += float(amount)
                if fill:
                    cell.fill = fill
            else:
                cell = sheet.cell(excel_row, col, amount if amount else None)
                cell.font = body_font
                cell.alignment = center
                cell.border = grid
                if amount:
                    cell.number_format = "0.##"
                    day_sum += float(amount)
                if fill:
                    cell.fill = fill
        tot_cell = sheet.cell(excel_row, total_col, round(day_sum, 2) if day_sum else None)
        tot_cell.font = body_font
        tot_cell.alignment = center
        tot_cell.border = grid
        tot_cell.fill = total_col_fill
        if day_sum:
            tot_cell.number_format = "0.##"
        sheet.row_dimensions[excel_row].height = 28 if row_has_alert else 15

    base = 4 + month_days
    has_extra_amount = any(abs(float(r.get("extra_amount") or 0)) > 0.001 for r in people)
    raw_summary = [
        ("其他時數", "extra_hours", "hours", True),
        *( [("其他金額", "extra_amount", "money", True)] if has_extra_amount else [] ),
        ("備註", "extra_note", "text", False),
        ("總時數", "total_hours", "hours", True),
        ("時薪", "rate", "money", False),
        ("薪金", "salary", "money", True),
        ("僱主強積金(5%)", "employer_mpf", "money", True),
        ("僱員強積金(5%)", "employee_mpf", "money", True),
        ("過數金額", "transfer", "money", True),
        ("銀行", "bank", "text", False),
        ("戶口", "account", "account", False),
    ]
    summary_rows = [(idx, *item) for idx, item in enumerate(raw_summary)]
    for offset, label, key, kind, has_total in summary_rows:
        excel_row = base + offset
        is_transfer = key == "transfer"
        is_bold = key in {"total_hours", "salary", "transfer"}
        row_border = summary_top if offset == 0 else (transfer_border if is_transfer else grid)
        row_fill = transfer_fill if is_transfer else (summary_fill if key in {"total_hours", "salary"} else None)

        lbl = sheet.cell(excel_row, 1, label)
        lbl.font = label_font if is_bold else body_font
        lbl.alignment = left_mid
        lbl.border = row_border
        if row_fill:
            lbl.fill = row_fill

        total_val = 0.0
        for index, row in enumerate(people):
            col = 2 + index
            raw = row.get(key)
            if kind == "text":
                val = raw or None
            elif kind == "account":
                val = str(raw) if raw else None
            elif key in {"extra_hours", "extra_amount"}:
                val = raw or None
            else:
                val = raw
            cell = sheet.cell(excel_row, col, val)
            cell.border = row_border
            if row_fill:
                cell.fill = row_fill
            if kind == "money":
                cell.font = total_font if is_bold else body_font
                cell.alignment = right_mid
                cell.number_format = "#,##0.00"
                if val is not None:
                    total_val += float(val)
            elif kind == "hours":
                cell.font = total_font if is_bold else body_font
                cell.alignment = center
                if val is not None:
                    cell.number_format = "0.##"
                    total_val += float(val)
            else:
                cell.font = note_font
                cell.alignment = center_wrap
                if kind == "account":
                    cell.number_format = "@"

        tot = sheet.cell(excel_row, total_col, round(total_val, 2) if has_total else None)
        tot.border = row_border
        tot.fill = transfer_fill if is_transfer else total_col_fill
        tot.font = total_font if is_bold else body_font
        if has_total and kind == "money":
            tot.alignment = right_mid
            tot.number_format = "#,##0.00"
        elif has_total and kind == "hours":
            tot.alignment = center
            tot.number_format = "0.##"
        else:
            tot.alignment = center

        sheet.row_dimensions[excel_row].height = 24 if key in {"extra_note", "account"} else (19 if is_transfer else 16.5)

    last_row = base + len(summary_rows) - 1
    last_col_letter = get_column_letter(total_col)

    sheet.column_dimensions["A"].width = 16
    for col in range(2, total_col):
        sheet.column_dimensions[get_column_letter(col)].width = 18
    sheet.column_dimensions[get_column_letter(total_col)].width = 14
    sheet.row_dimensions[1].height = 24
    sheet.row_dimensions[2].height = 18
    sheet.row_dimensions[3].height = max(56, max_lines * 14 + 8)
    sheet.freeze_panes = "B4"

    # Page setup: A4 landscape, 1 page tall, paginated across ~7 staff per page so fonts stay large & readable.
    pages_wide = max(1, math.ceil((len(people) + 1) / 8))
    sheet.page_setup.orientation = sheet.ORIENTATION_LANDSCAPE
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.page_setup.fitToWidth = pages_wide
    sheet.page_setup.fitToHeight = 1
    sheet.page_margins.left = 0.25
    sheet.page_margins.right = 0.25
    sheet.page_margins.top = 0.3
    sheet.page_margins.bottom = 0.3
    sheet.page_margins.header = 0.15
    sheet.page_margins.footer = 0.15
    sheet.print_options.horizontalCentered = True
    sheet.print_title_cols = "A:A"
    sheet.print_title_rows = "1:3"
    sheet.print_area = f"A1:{last_col_letter}{last_row}"

    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def summary_name(info, company):
    token = info.get("month_token") or str(info["month"])
    prefix = "BG" if company == "bg" else "MD"
    return f"{prefix} PT Summary_{token}_{info['year']}.xlsx"
