"""Save one staff row in the database, and record the change.

Excel is only produced when someone exports. Pay tables stay in Excel for now.
"""

from datetime import datetime

import pandas as pd

from payroll.core.coerce import as_date as _as_date
from payroll.core.coerce import as_text as _text
from payroll.core.config import home, pay_table_path
from payroll.core.excel_io import save_excel
from payroll.staff.staff import clear_staff_cache, load_staff

_SECRET = {"身份證號碼", "銀行賬號"}
_DATE_FIELDS = {"入職日期", "到職日期", "離職日期", "出生日期", "合約完結日期"}
_CHECK = {
    "中文姓名": "name_zh",
    "英文姓名": "name_en",
    "員工名稱": "roster_hint",
    "職位": "position",
    "部門": "department",
    "僱傭狀況": "status",
    "就業形式": "employment",
    "性別": "gender",
    "婚姻狀況": "marital",
    "住址": "address",
    "身份證號碼": "hkid",
    "手提電話號碼": "phone",
    "個人電郵": "email",
    "簡介會": "briefing",
    "銀行賬號": "bank_account",
    "銀行名稱": "bank_name",
    "緊急聯絡人": "emergency_name",
    "緊急聯絡人關係": "emergency_relation",
    "緊急聯絡人電話號碼": "emergency_phone",
    "緊急聯絡人_1": "emergency_name_2",
    "緊急聯絡人關係_1": "emergency_relation_2",
    "緊急聯絡人電話號碼_1": "emergency_phone_2",
    "合約編號": "contract_no",
    "批准信地址": "permit_address",
    "入職日期": "join_date",
    "到職日期": "join_date",
    "離職日期": "leave_date",
    "出生日期": "birth_date",
    "合約完結日期": "contract_end",
}


def _log_path():
    folder = home() / "data"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "staff_changes.xlsx"


def _shown(field, value):
    if field in _SECRET and _text(value):
        return "已更改"
    return _text(value)


def _current(employee_no, name_zh):
    staff = load_staff()
    matched = staff[
        staff["employee_no"].map(_text).eq(employee_no)
        & staff["name_zh"].map(_text).eq(name_zh)
    ]
    if matched.empty:
        return None
    active = matched[matched["status"].map(_text).isin({"", "在職"})]
    chosen = active if not active.empty else matched
    return chosen.iloc[0]


def _same(field, record, expected):
    key = _CHECK.get(field)
    if key is None or record is None:
        return True
    got = record.get(key)
    if field in _DATE_FIELDS:
        found = _as_date(got)
        return (found.isoformat() if found else "") == _text(expected)
    return _text(got) == _text(expected)


def _old_text(data, field):
    if field not in _CHECK:
        return ""
    raw = data.get(field, "")
    if field in _DATE_FIELDS:
        found = _as_date(raw)
        return found.isoformat() if found else ""
    return _text(raw)


def _apply(action, sheet, employee_no, name_zh, fields, path=None, new_name=None):
    # path used to be the workbook. Staff rows now live in the database.
    del path
    new_name = _text(new_name) or _text(name_zh)
    from payroll.staff.store import (
        bump, ensure_imported, find_person, immediate, snapshot_if_due, write_changes, write_person,
    )

    ensure_imported()
    employee_no = _text(employee_no)
    name_zh = _text(name_zh)
    if not employee_no or not name_zh:
        raise SystemExit("請填員工編號和中文姓名。")
    clean = {
        key: "" if value is None else _text(value)
        for key, value in fields.items()
    }
    clean["員工編號"] = employee_no
    clean["中文姓名"] = new_name
    when = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    user = _actor()
    with immediate() as db:
        before = find_person(db, employee_no, name_zh, sheet)
        status = _text(before["data"].get("僱傭狀況")) if before else ""
        if action == "add" and before is not None and status in {"", "在職"}:
            raise SystemExit(f"{employee_no} 已有在職紀錄。")
        if action != "add" and before is None:
            raise SystemExit(f"找不到 {employee_no} {name_zh}。")
        if new_name != name_zh and find_person(db, employee_no, new_name) is not None:
            raise SystemExit(f"{employee_no} {new_name} 已經存在。")
        name_zh = new_name
        target = sheet if action == "add" or before is None else before["sheet"]
        write_person(db, action, target, employee_no, name_zh, clean, user, before)
        old_data = before["data"] if before else {}
        rows = []
        for field, value in clean.items():
            old = _old_text(old_data, field) if before is not None else ""
            if action != "add" and old == _text(value):
                continue
            rows.append({
                "time": when,
                "user": user,
                "employee_no": employee_no,
                "name_zh": name_zh,
                "sheet": target,
                "action": action,
                "field": field,
                "old": _shown(field, old),
                "new": _shown(field, value),
            })
        if rows:
            write_changes(db, rows)
        bump(db)
    clear_staff_cache()
    snapshot_if_due()
    after = _current(employee_no, name_zh)
    if after is None:
        raise SystemExit(f"寫入後找不到 {employee_no} {name_zh}。")
    for field, value in clean.items():
        if not _same(field, after, value):
            raise SystemExit(f"{field} 沒有寫進員工檔。")
    return after


def _touch_drafts(info):
    if not isinstance(info, dict):
        return
    try:
        from payroll.core.labels import BOOKS
        from payroll.ingest.worker import after_edit
        after_edit(info, books=list(BOOKS))
    except Exception:
        return


def add_staff(sheet, employee_no, name_zh, fields, path=None, info=None):
    # The staff file is not the month payroll. Another person signed in can stay there.
    saved = _apply("add", sheet, employee_no, name_zh, fields, path)
    _touch_drafts(info)
    return saved


def edit_staff(sheet, employee_no, name_zh, fields, path=None, info=None):
    changed = {key: value for key, value in fields.items() if key not in {"員工編號", "中文姓名"}}
    saved = _apply("edit", sheet, employee_no, name_zh, changed, path, new_name=fields.get("中文姓名"))
    _touch_drafts(info)
    return saved


def resign_staff(sheet, employee_no, name_zh, leave_date, path=None, info=None):
    saved = _apply("resign", sheet, employee_no, name_zh, {
        "僱傭狀況": "已離職",
        "離職日期": _text(leave_date),
    }, path)
    _touch_drafts(info)
    return saved


def reinstate_staff(sheet, employee_no, name_zh, path=None, info=None):
    """Revert a resignation back to 在職 and clear leave_date (e.g. date uncertain or employee stayed)."""
    saved = _apply("reinstate", sheet, employee_no, name_zh, {
        "僱傭狀況": "在職",
        "離職日期": "",
    }, path)
    _touch_drafts(info)
    return saved


def salary_history_path():
    folder = home() / "data"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "salary_history.xlsx"


def _actor():
    from payroll.core.settings import actor
    return actor()


def _salary_log(employee_no, old, new, kind, user=None, effective=None):
    log_salaries([(employee_no, old, new)], kind, user, effective)


def log_salaries(changes, kind, user=None, effective=None):
    """Add (employee_no, old, new) lines to the salary history that 員工總表 shows.

    effective is the first day paid at the new amount. A line without one counts from the month's first day.
    """
    if not changes:
        return
    path = salary_history_path()
    when = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    who = user if user is not None else _actor()
    starts = effective.isoformat() if effective is not None else ""
    row = pd.DataFrame([
        {
            "time": when, "user": who, "employee_no": employee_no, "kind": kind,
            "old": old, "new": new, "effective": starts,
        }
        for employee_no, old, new in changes
    ])
    if path.exists():
        row = pd.concat([pd.read_excel(path, engine="openpyxl"), row], ignore_index=True)
    save_excel(path, row)


_DATED = {}


def dated_salary_changes():
    """{employee_no: [(effective date, old salary, new salary)]} for changes saved with a 生效日期."""
    path = salary_history_path()
    try:
        stat = path.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return {}
    if _DATED.get("stamp") != stamp:
        found = {}
        try:
            history = pd.read_excel(path, engine="openpyxl")
        except (OSError, ValueError):
            history = pd.DataFrame()
        if "effective" in history.columns:
            for _, row in history.iterrows():
                day = _as_date(row.get("effective"))
                if day is None or _text(row.get("kind")) != "月薪":
                    continue
                try:
                    old, new = float(row.get("old")), float(row.get("new"))
                except (TypeError, ValueError):
                    continue
                if pd.isna(old) or pd.isna(new):
                    continue
                found.setdefault(_text(row.get("employee_no")), []).append((day, old, new))
        _DATED.clear()
        _DATED.update(stamp=stamp, found=found)
    return _DATED["found"]


def set_monthly_salary(book, employee_no, amount, info=None, effective=None):
    from payroll.core.access import ensure_office_pay
    ensure_office_pay(book)
    path = pay_table_path(book)
    if not path.exists():
        raise SystemExit("這個人不在薪金表。")
    table = pd.read_excel(path, engine="openpyxl")
    table["employee_no"] = table["employee_no"].map(_text)
    found = table.index[table["employee_no"] == _text(employee_no)]
    if len(found) == 0:
        raise SystemExit("這個人不在薪金表。")
    try:
        amount = float(amount)
    except (TypeError, ValueError):
        raise SystemExit("薪金必須是大於 0 的數字。")
    if amount <= 0:
        raise SystemExit("薪金必須是大於 0 的數字。")
    index = found[0]
    old = table.at[index, "basic_salary"]
    table.at[index, "basic_salary"] = amount
    save_excel(path, table)
    _salary_log(employee_no, old, amount, "月薪", effective=effective)
    _touch_drafts(info)
    return amount


def set_hourly_rate(info, employee_no, rate):
    from payroll.pay.part_time import load_pt, save_pt_lines
    try:
        rate = float(rate)
    except (TypeError, ValueError):
        raise SystemExit("時薪必須是大於 0 的數字。")
    if rate <= 0:
        raise SystemExit("時薪必須是大於 0 的數字。")
    lines, _meta = load_pt(info)
    number = _text(employee_no)
    old = None
    records = []
    seen = False
    for _, row in lines.iterrows():
        item = row.to_dict()
        if _text(item.get("employee_no")) == number:
            old = item.get("rate")
            item["rate"] = rate
            seen = True
        records.append(item)
    if not seen:
        records.append({
            "employee_no": number, "rate": rate, "scheme": "mpf",
            "extra_hours": 0, "extra_note": "", "bank": "", "account": "", "pay_this": "Y",
        })
    save_pt_lines(info, records)
    _salary_log(number, old, rate, "時薪")
    return rate
