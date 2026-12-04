"""The month's allowance summary workbook: shop allowances first, then office."""

import math

from openpyxl import Workbook


def _text(value):
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return ""
    return str(value)


def allowance_rows(draft):
    """Shop allowances first, then office. Only people who are paid this month."""
    people = draft
    if "pay_this" in draft.columns:
        people = draft[draft["pay_this"].astype(bool)]
    rows = []
    for _, person in people.iterrows():
        amount = 0.0 if _blank_number(person.get("allowance_amount")) else float(person.allowance_amount)
        section = _text(person.get("allowance_section")).strip().lower()
        if amount <= 0 or section not in {"shop", "office"}:
            continue
        note = _text(person.get("allowance_note")).strip()
        rows.append({
            "section": section,
            "name": _text(person.get("slip_name")).strip(),
            "description": _text(person.get("allowance_desc")).strip(),
            "amount": amount,
            "note": "" if note.lower() == "nan" else note,
        })
    rows.sort(key=lambda row: 0 if row["section"] == "shop" else 1)
    return rows


def _blank_number(value):
    if value is None:
        return True
    try:
        if math.isnan(float(value)):
            return True
    except (TypeError, ValueError):
        return True
    return False


def write_allowance_summary(info, month_title, draft):
    book = Workbook()
    sheet = book.active
    sheet.title = "allowances"
    from payroll.staff.staff import read_refs
    _salary, allowance = read_refs(info)
    from payroll.core.settings import allowance_title
    sheet["B3"] = f"{allowance_title()} - {month_title}"
    sheet["B4"] = f"交易編號：{allowance}"
    row_number = 7
    sequence = 1
    current = None
    for row in allowance_rows(draft):
        section = row["section"]
        if section != current:
            if section == "office":
                row_number += 2
                sheet.cell(row_number, 1, "Office")
                row_number += 2
                sequence = 1
            current = section
        sheet.cell(row_number, 1, sequence)
        sheet.cell(row_number, 2, row["name"])
        sheet.cell(row_number, 6, row["description"])
        sheet.cell(row_number, 9, float(row["amount"]))
        if row["note"]:
            sheet.cell(row_number, 10, row["note"])
        sequence += 1
        row_number += 2
    path = info["output"] / "allowance_summary.xlsx"
    book.save(path)
    from payroll.core.excel_io import guard_xlsx
    guard_xlsx(path)
    return path
