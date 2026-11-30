"""Hang Seng Business e-Banking autopay upload.

The first line is the header the bank ignores. Each following line is one
payment: bank account, the name on that account, the amount, and the reference.
"""

import csv
import io
import re

from payroll.staff.staff import _text

HEADER = ["Type", "Bank Code", "Account number/Proxy", "Name", "Amount", "Particular/Debtor reference"]

# Clearing code, matched against the bank name on the staff record.
_BANKS = (
    ("匯豐", "004"),
    ("HSBC", "004"),
    ("恆生", "024"),
    ("恒生", "024"),
    ("HANG SENG", "024"),
    ("中國銀行", "012"),
    ("BANK OF CHINA", "012"),
    ("東亞", "015"),
    ("EAST ASIA", "015"),
    ("渣打", "003"),
    ("STANDARD CHARTERED", "003"),
    ("永隆", "020"),
    ("WING LUNG", "020"),
    ("大新", "040"),
    ("DAH SING", "040"),
    ("創興", "041"),
    ("CHONG HING", "041"),
    ("集友", "039"),
    ("CHIYU", "039"),
    ("ZA BANK", "387"),
    ("花旗", "250"),
    ("CITIBANK", "250"),
)


def bank_code(name):
    text = _text(name).upper()
    if not text:
        return ""
    for token, code in _BANKS:
        if token.upper() in text:
            return code
    return ""


def account_digits(code, raw):
    """Digits only. A leading copy of the bank code is the clearing code, not the account."""
    digits = re.sub(r"\D", "", _text(raw))
    if code and digits.startswith(code) and len(digits) > len(code) + 6:
        digits = digits[len(code):]
    return digits[:34]


def _amount(value):
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        return 0.0
    if number != number:
        return 0.0
    return number


def _paying(value):
    if value is True:
        return True
    text = _text(value).lower()
    return text not in {"", "n", "no", "否", "false", "0", "0.0"}


def _reference(text):
    cleaned = " ".join(_text(text).split())
    return (cleaned or "SALARY")[:35]


def _name(text):
    return " ".join(_text(text).split())[:70]


def autopay_csv(payments, reference):
    """One upload file. Returns the CSV text and the people who were left out."""
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(HEADER)
    kept = 0
    skipped = []
    particular = _reference(reference)
    for payment in payments:
        name = _name(payment.get("name"))
        if not name:
            skipped.append({"name": "未有姓名", "reason": "沒有姓名"})
            continue
        amount = _amount(payment.get("amount"))
        if amount <= 0:
            continue
        code = bank_code(payment.get("bank"))
        if not code:
            skipped.append({"name": name, "reason": "銀行名稱對不到編號"})
            continue
        account = account_digits(code, payment.get("account"))
        if not account:
            skipped.append({"name": name, "reason": "沒有銀行戶口"})
            continue
        writer.writerow(["A", code, account, name, f"{amount:.2f}", particular])
        kept += 1
    if not kept:
        return "", skipped
    return buffer.getvalue(), skipped


def _staff_by_number(staff):
    found = {}
    if staff is None:
        return found
    for _, person in staff.iterrows():
        number = _text(person.get("employee_no"))
        if number:
            found[number] = person
    return found


def _person_bank(person):
    if person is None:
        return "", ""
    return _text(person.get("bank_name")), _text(person.get("bank_account"))


def _already_paid_early(row, skip_ids, skip_numbers):
    if _text(row.get("employee_no")) in skip_numbers or _text(row.get("staff_id")) in skip_ids:
        return True
    return "已提前出糧" in _text(row.get("review"))


def payments_from_draft(draft, staff, amount_key="net", skip_ids=(), skip_numbers=()):
    """Salary or allowance rows for people this draft is paying.

    Someone already marked 已提前出糧 is left out of the month-end file.
    """
    if draft is None or not len(draft):
        return []
    paid_ids = {_text(item) for item in skip_ids if _text(item)}
    paid_numbers = {_text(item) for item in skip_numbers if _text(item)}
    people = _staff_by_number(staff)
    payments = []
    for _, row in draft.iterrows():
        if "pay_this" in draft.columns and not _paying(row.get("pay_this")):
            continue
        if _already_paid_early(row, paid_ids, paid_numbers):
            continue
        amount = _amount(row.get(amount_key))
        if amount <= 0:
            continue
        person = people.get(_text(row.get("employee_no")))
        bank, account = _person_bank(person)
        name = ""
        if person is not None:
            name = _text(person.get("name_en")) or _text(person.get("name_zh"))
        name = name or _text(row.get("name_en")) or _text(row.get("slip_name"))
        payments.append({"name": name, "bank": bank, "account": account, "amount": amount})
    return payments


def payments_from_part_time(rows, staff, skip_numbers=()):
    people = _staff_by_number(staff)
    paid_numbers = {_text(item) for item in skip_numbers if _text(item)}
    payments = []
    for row in rows:
        if not _paying(row.get("pay_this")):
            continue
        if _text(row.get("employee_no")) in paid_numbers:
            continue
        amount = _amount(row.get("transfer"))
        if amount <= 0:
            continue
        person = people.get(_text(row.get("employee_no")))
        bank = _text(row.get("bank"))
        account = _text(row.get("account"))
        if person is not None:
            staff_bank, staff_account = _person_bank(person)
            bank = bank or staff_bank
            account = account or staff_account
        name = _text(row.get("name_en")) or _text(row.get("name_zh"))
        payments.append({"name": name, "bank": bank, "account": account, "amount": amount})
    return payments
