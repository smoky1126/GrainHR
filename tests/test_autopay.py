"""The Hang Seng autopay upload uses bank code and account on separate columns."""

import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from payroll.documents.autopay_csv import (
    HEADER, account_digits, autopay_csv, bank_code, payments_from_draft,
)


def _fail(message):
    raise SystemExit(message)


def test_bank_code_and_account_are_split():
    if bank_code("匯豐銀行") != "004" or bank_code("恆生銀行") != "024":
        _fail(bank_code("匯豐銀行"))
    if bank_code("中國銀行") != "012" or bank_code("") != "":
        _fail("bank name was not mapped")
    if account_digits("004", "123-456789-001") != "123456789001":
        _fail(account_digits("004", "123-456789-001"))
    if account_digits("012", "012-875-1-123456-1") != "87511234561":
        _fail(account_digits("012", "012-875-1-123456-1"))


def test_csv_matches_the_bank_header_and_skips_a_missing_account():
    text, skipped = autopay_csv(
        [
            {"name": "Ada Chan", "bank": "HSBC", "account": "123-456789-001", "amount": 15000},
            {"name": "Bo", "bank": "中國銀行", "account": "012-111-2222-333", "amount": 3.5},
            {"name": "No Account", "bank": "匯豐銀行", "account": "", "amount": 100},
            {"name": "Zero", "bank": "匯豐銀行", "account": "1234567890", "amount": 0},
        ],
        "NOV SALARY",
    )
    lines = text.splitlines()
    if lines[0].split(",") != HEADER:
        _fail(lines[0])
    if lines[1] != "A,004,123456789001,Ada Chan,15000.00,NOV SALARY":
        _fail(lines[1])
    if lines[2] != "A,012,1112222333,Bo,3.50,NOV SALARY":
        _fail(lines[2])
    if len(lines) != 3:
        _fail(lines)
    if skipped != [{"name": "No Account", "reason": "沒有銀行戶口"}]:
        _fail(skipped)
    long_ref = "R" * 40
    trimmed, _skipped = autopay_csv(
        [{"name": "Ada Chan", "bank": "HSBC", "account": "1", "amount": 1}],
        long_ref,
    )
    if trimmed.splitlines()[1].endswith("," + ("R" * 35)) is False:
        _fail(trimmed)


def test_only_people_being_paid_are_included():
    draft = pd.DataFrame([
        {"employee_no": "E001", "pay_this": True, "net": 1000, "allowance_amount": 200, "slip_name": "Ada"},
        {"employee_no": "E002", "pay_this": False, "net": 900, "allowance_amount": 0, "slip_name": "Bo"},
    ])
    staff = pd.DataFrame([
        {"employee_no": "E001", "name_en": "Ada Chan", "bank_name": "匯豐銀行", "bank_account": "111"},
    ])
    salary = payments_from_draft(draft, staff, "net")
    allowance = payments_from_draft(draft, staff, "allowance_amount")
    if len(salary) != 1 or salary[0]["name"] != "Ada Chan" or salary[0]["amount"] != 1000:
        _fail(salary)
    if len(allowance) != 1 or allowance[0]["amount"] != 200:
        _fail(allowance)
    early = pd.DataFrame([
        {"employee_no": "E001", "staff_id": "1-1", "pay_this": True, "net": 1000, "slip_name": "Ada", "review": ""},
        {"employee_no": "E003", "staff_id": "1-3", "pay_this": True, "net": 800, "slip_name": "Co", "review": "已提前出糧，月結不再發放。"},
    ])
    staff_early = pd.DataFrame([
        {"employee_no": "E001", "name_en": "Ada Chan", "bank_name": "匯豐銀行", "bank_account": "111"},
        {"employee_no": "E003", "name_en": "Co", "bank_name": "匯豐銀行", "bank_account": "222"},
    ])
    kept = payments_from_draft(early, staff_early, "net", skip_numbers={"E003"})
    if [row["name"] for row in kept] != ["Ada Chan"]:
        _fail(kept)
    noted = payments_from_draft(early, staff_early, "net")
    if [row["name"] for row in noted] != ["Ada Chan"]:
        _fail(noted)


if __name__ == "__main__":
    test_bank_code_and_account_are_split()
    test_csv_matches_the_bank_header_and_skips_a_missing_account()
    test_only_people_being_paid_are_included()
    print("autopay ok")
