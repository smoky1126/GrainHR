"""Who may see office pay. Admin can. HR staff cannot."""

OFFICE = "admin"
_OFFICE_FILES = ("payslips_admin.pdf", "payslips_admin.xlsx", "pay_table_admin.xlsx", "payroll_draft.xlsx")


def can_see_pay(book_or_group, role):
    """Office pay is the admin staff group and the office payroll book."""
    if str(role or "") == "admin":
        return True
    return str(book_or_group or "").strip() != OFFICE


def viewer_role():
    from payroll.core.settings import actor, role_for
    return role_for(actor())


def ensure_office_pay(book):
    """Stop a change to office pay by anyone who is not an admin."""
    if str(book or "").strip() == OFFICE and not can_see_pay(OFFICE, viewer_role()):
        raise SystemExit("只有管理員可以查看或修改寫字樓薪金。")


def visible_books(books, role):
    return {key: label for key, label in books.items() if can_see_pay(key, role)}


def hide_office_file(name, role):
    text = str(name or "")
    if can_see_pay(OFFICE, role):
        return False
    return text in _OFFICE_FILES or "寫字樓" in text


def visible_audit(frame, role, office_ids):
    """Drop office payroll adjustments for anyone who is not an admin."""
    if can_see_pay(OFFICE, role) or frame is None or not len(frame) or "staff_id" not in frame.columns:
        return frame
    blocked = {str(item).strip() for item in office_ids if str(item).strip() and str(item).strip().lower() != "nan"}
    if not blocked:
        return frame
    keep = ~frame["staff_id"].map(lambda value: str(value).strip() in blocked)
    return frame.loc[keep].copy()


def office_numbers():
    """Employee numbers on the office pay table."""
    from payroll.core.coerce import as_text
    from payroll.core.config import pay_table_path
    from payroll.core.excel_io import read_table

    table = read_table(pay_table_path(OFFICE))
    if table is None or "employee_no" not in getattr(table, "columns", []):
        return set()
    return {as_text(value) for value in table["employee_no"]} - {""}


def is_office(row, numbers=None):
    """Office by staff group, or by sitting on the office pay table."""
    if str(row.get("group") or "").strip() == OFFICE or str(row.get("book_key") or "").strip() == OFFICE:
        return True
    number = str(row.get("employee_no") or "").strip()
    return bool(number) and number in (office_numbers() if numbers is None else numbers)


def can_see_person_pay(row, role, numbers=None):
    return can_see_pay(OFFICE, role) or not is_office(row, numbers)


def scrub_office_row(row, role, numbers=None):
    """Blank office salary fields. Attendance and leave stay."""
    if can_see_person_pay(row, role, numbers):
        return row
    hidden = dict(row)
    for key in ("salary", "net", "mpf_employee", "mpf_employer", "bank_name", "bank_account", "account", "bank"):
        if key in hidden:
            hidden[key] = None
    return hidden
