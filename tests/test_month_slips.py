"""Month-end slips use the early-payment layout and leave out anyone already paid early."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pandas as pd

from payroll.core.config import scratch_dir


def _row(staff_id, name, pay_this):
    return {
        "book": "bg", "staff_id": staff_id, "employee_no": staff_id.split("-")[-1], "slip_name": name,
        "pay_this": pay_this, "basic_salary": 15000, "full_salary": 15000, "month_days": 30,
        "counted_days": 30, "ot_pay": 120.0, "unpaid_amount": 26.32, "minute_deduct_amount": 26.32,
        "late_deduct_mins": 20, "late_deduct_text": "3/11 20分鐘", "late_text": "3/11 20分鐘",
        "mpf_employee": 750, "mpf_employer": 750, "net": 14343.68, "allowance_amount": 0,
    }


def test_early_paid_people_are_left_out_and_late_and_overtime_are_lines():
    from payroll.documents.slip_pdf import month_rows, slip_content, write_month_pdf

    home = scratch_dir("month-slips")
    info = {
        "key": "2026-11", "year": 2026, "month": 11, "days": 30,
        "output": home, "adjustments": home / "adjustments.xlsx", "pay_date_override": "30 Nov 2026",
    }
    draft = pd.DataFrame([_row("243-2", "Ada", True), _row("243-1", "Bea", False)])
    _booked, rows = month_rows(info, draft)
    if [row["staff_id"] for row in rows] != ["243-2"]:
        raise SystemExit([row["staff_id"] for row in rows])
    content = slip_content(rows[0], info)
    if not any("加班" in label for label, *_rest in content["payments"]):
        raise SystemExit(content["payments"])
    if not any("遲到" in label for label, *_rest in content["deductions"]):
        raise SystemExit(content["deductions"])
    target = write_month_pdf(home / "payslips.pdf", draft, info)
    if not target.read_bytes().startswith(b"%PDF"):
        raise SystemExit("not a PDF")
    everyone_early = draft.assign(pay_this=False)
    try:
        write_month_pdf(home / "empty.pdf", everyone_early, info)
    except SystemExit:
        pass
    else:
        raise SystemExit("an empty payroll should not write a slip")


def test_overtime_spent_on_make_up_time_is_still_listed():
    from payroll.documents.slip_pdf import slip_content

    row = pd.Series(_row("243-3", "Cat", True))
    row["ot_pay"] = 0.0
    row["ot_text"] = ""
    row["ot_suggest"] = "OT (Hours): 9 – 9 = 0\n12/11 : 4.5\n19/11 : 4.5"
    row["late_text"] = "1/11 89分鐘、3/11 20分鐘"
    row["cctv_late"] = "1/11:c"
    content = slip_content(row, {"year": 2026, "month": 11})
    overtime = [item for item in content["payments"] if "加班" in item[0]]
    if not overtime or overtime[0][1] != 0:
        raise SystemExit(content["payments"])
    lines = overtime[0][2].splitlines()
    if lines != ["OT (Hours): 9 – 9 = 0", "12/11 : 4.5", "19/11 : 4.5"]:
        raise SystemExit(lines)
    marks = content["punch_marks"]
    if "1/11 遲到 89 分鐘　補鐘" not in marks or any(mark.startswith("1/11 遲到89") for mark in marks):
        raise SystemExit(marks)

    paid = pd.Series(_row("243-4", "Dan", True))
    paid["ot_pay"] = 236.84
    paid["ot_text"] = "OT (Hours): 4.5\n12/11 : 4.5"
    lines = [item for item in slip_content(paid, {"year": 2026, "month": 11})["payments"] if "加班" in item[0]][0][2]
    if lines.splitlines() != ["OT (Hours): 4.5", "12/11 : 4.5", "($15,000/30/9.5*4.5)"]:
        raise SystemExit(lines)

    office = pd.Series(_row("197-5", "Eve", True))
    office["book"] = "admin"
    office["ot_pay"] = 0.0
    office["ot_suggest"] = "OT (Hours): 1\n27/11 : 0.5\n30/11 : 0.5"
    shown = [item[0] for item in slip_content(office, {"year": 2026, "month": 11})["payments"]]
    if any("加班" in label for label in shown):
        raise SystemExit(shown)


def main():
    test_early_paid_people_are_left_out_and_late_and_overtime_are_lines()
    test_overtime_spent_on_make_up_time_is_still_listed()
    print("month slips ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
