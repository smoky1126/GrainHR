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


def test_overtime_spent_on_late_and_early_cover_is_shown():
    import payroll.documents.slip_model as slip_model
    from payroll.documents.slip_pdf import slip_content

    row = pd.Series(_row("243-3", "Cat", True))
    row["ot_pay"] = 0.0
    row["ot_text"] = ""
    row["ot_suggest"] = "OT (Hours): 1.5 – 1.5 = 0\n12/11 : 1.5"
    row["ot_hours_detected"] = 1.5
    row["roster_name"] = "Cat"
    row["late_text"] = "1/11 89分鐘、3/11 20分鐘"
    row["cctv_late"] = "1/11:c"
    row["early_text"] = "2/11 30分鐘"
    row["cctv_early"] = "2/11:c"
    clocks = {"1/11": ("10:29", "18:00", "09:00-18:00"), "2/11": ("09:00", "17:30", "09:00-18:00")}
    real = slip_model._day_clocks
    slip_model._day_clocks = lambda _info, name: clocks if name == "Cat" else {}
    try:
        content = slip_content(row, {"year": 2026, "month": 11})
    finally:
        slip_model._day_clocks = real
    overtime = [item for item in content["payments"] if "加班" in item[0]]
    if not overtime or not overtime[0][2].startswith("OT (Hours): 1.5 – 1.5 = 0"):
        raise SystemExit(content["payments"])
    marks = content["punch_marks"]
    block = [
        "Total 補鐘 (hrs): 1.5",
        "1/11 補鐘 89 分鐘（上班 10:29，更表 09:00）",
        "2/11 加班已用完（下班 17:30，更表 18:00）；30 分鐘照扣",
    ]
    if marks[-3:] != block or any("2/11 早退" in mark or "1/11 遲到" in mark for mark in marks):
        raise SystemExit(marks)

    edited = row.copy()
    edited["ot_text"] = "OT (Hours): 4 + 5 – 6.75 = 2.25\n10/11 : 0.5\n18/11 : 4.5"
    edited_marks = slip_content(edited, {"year": 2026, "month": 11})["punch_marks"]
    if "Total 補鐘 (hrs): 6.75" not in edited_marks:
        raise SystemExit(edited_marks)

    unused = row.copy()
    unused["cctv_early"] = ""
    unused["cctv_late"] = ""
    unused["ot_suggest"] = "OT (Hours): 1.5\n12/11 : 1.5"
    if any("加班" in item[0] for item in slip_content(unused, {"year": 2026, "month": 11})["payments"]):
        raise SystemExit("unpaid overtime with no 補鐘 stays off the slip")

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


def test_slips_are_numbered_without_gaps_and_zipped_one_per_person():
    import io
    import zipfile

    from payroll.documents.slip_pdf import month_file_name, month_rows, month_zip, slip_content, write_person_pdf

    home = scratch_dir("month-slip-numbers")
    info = {
        "key": "2026-11", "year": 2026, "month": 11, "days": 30,
        "output": home, "adjustments": home / "adjustments.xlsx",
    }
    rows = [_row(f"243-{number}", f"Person {number}", number != 2) for number in (1, 2, 3, 10)]
    rows[0].update(name_en="CHAN TAI MAN", name_zh="陳大文")
    draft = pd.DataFrame(rows)
    booked, shown = month_rows(info, draft)
    numbers = [slip_content(row, booked)["file_no"] for row in shown]
    if numbers != ["#243- 1", "#243- 2", "#243- 3"]:
        raise SystemExit(numbers)
    bundle = zipfile.ZipFile(io.BytesIO(month_zip(info, draft)))
    names = bundle.namelist()
    if names != ["#243_1_Chan Tai Man_陳大文.pdf", "#243_2_Person 3.pdf", "#243_3_Person 10.pdf"]:
        raise SystemExit(names)
    if not bundle.read(names[0]).startswith(b"%PDF"):
        raise SystemExit("a zipped slip is not a PDF")
    one = write_person_pdf(info, draft, "243-10")
    if one.name != "#243_3_Person 10.pdf":
        raise SystemExit(one.name)
    if month_file_name(info, "Shop A") != "Shop Apayslip_November2026.pdf":
        raise SystemExit(month_file_name(info, "Shop A"))


def test_mainland_allowance_stays_in_csv_and_off_salary_slip():
    from payroll.documents.autopay_csv import payments_from_draft
    from payroll.documents.slip_model import allowance_rows, slip_content

    mainland = _row("243-11", "Mainland Staff", True)
    mainland.update(scheme="rent", allowance_amount=250.0, standing_transport=250.0, final_transport=250.0)
    local = _row("243-12", "Local Staff", True)
    local.update(scheme="mpf", allowance_amount=500.0, standing_transport=500.0, final_transport=500.0)

    mainland_content = slip_content(pd.Series(mainland), {"year": 2026, "month": 11})
    if allowance_rows(mainland_content):
        raise SystemExit(f"mainland allowance leaked onto slip: {allowance_rows(mainland_content)}")
    local_content = slip_content(pd.Series(local), {"year": 2026, "month": 11})
    if len(allowance_rows(local_content)) != 1 or allowance_rows(local_content)[0][1] != 500.0:
        raise SystemExit(f"local allowance missing from slip: {allowance_rows(local_content)}")

    draft = pd.DataFrame([mainland, local])
    staff = pd.DataFrame([
        {"employee_no": "11", "name_en": "Mainland Staff", "bank_name": "BOC", "bank_account": "012-111"},
        {"employee_no": "12", "name_en": "Local Staff", "bank_name": "HSBC", "bank_account": "004-222"},
    ])
    allowance_csv_rows = payments_from_draft(draft, staff, amount_key="allowance_amount")
    by_name = {item["name"]: item["amount"] for item in allowance_csv_rows}
    if by_name != {"Mainland Staff": 250.0, "Local Staff": 500.0}:
        raise SystemExit(f"allowance.csv dropped mainland staff: {by_name}")


def test_leave_dates_appear_in_slip_grid():
    from payroll.attendance.days import merge_days
    from payroll.documents import slip_pdf
    from payroll.documents.slip_model import slip_content

    facts = pd.DataFrame([
        {"shop": "S1", "name": "Lee", "date": "2026-11-02", "roster": "年假"},
        {"shop": "S1", "name": "Lee", "date": "2026-11-05", "roster": "病假"},
        {"shop": "S1", "name": "Lee", "date": "2026-11-09", "roster": "無薪假"},
        {"shop": "S1", "name": "Lee", "date": "2026-11-14", "roster": "生日假"},
    ])
    summaries, _ = merge_days(facts, {"__names__": {"Lee"}})
    lee = summaries["Lee"]
    if (lee["annual_dates"], lee["sick_dates"], lee["unpaid_dates"], lee["birthday_dates"]) != (
        "2/11", "5/11", "9/11", "14/11",
    ):
        raise SystemExit(lee)

    row = _row("243-20", "Lee", True)
    row.update(
        annual_taken=1, annual_dates="2/11",
        sick_days=1, sick_dates="5/11",
        unpaid_days=1, unpaid_dates="9/11",
        birthday_days=1, birthday_dates="14/11",
    )
    content = slip_content(pd.Series(row), {"year": 2026, "month": 11})
    if (content["annual_dates"], content["sick_dates"], content["unpaid_dates"], content["birthday_dates"]) != (
        "2/11", "5/11", "9/11", "14/11",
    ):
        raise SystemExit(content)

    drawn = []

    class _FakePDF:
        def rect(self, *args, **kwargs):
            pass

        def line(self, *args, **kwargs):
            pass

    real_cell = slip_pdf._cell
    slip_pdf._cell = lambda _pdf, _x, _y, _w, label, value: drawn.append((label, value))
    try:
        slip_pdf._leave_grid(_FakePDF(), 36, 297, 559, 100, content)
    finally:
        slip_pdf._cell = real_cell
    labels = [label for label, _value in drawn]
    for expected in (
        "Annual Leave 年假: 2",
        "Sick Leave 病假: 5",
        "NPL 無薪假: 9",
        "Birthday Leave 生日假: 14",
    ):
        if expected not in labels:
            raise SystemExit(f"missing {expected!r} in {labels}")


def test_mainland_contract_year_al_label_follows_join_date():
    from payroll.documents.slip_model import slip_content

    year2 = _row("243-17", "Mainland Y2", True)
    year2.update(scheme="rent", join_date="2025-07-29", al_1_label="第一年合約未使用年假:", al_1_days=7)
    c2 = slip_content(pd.Series(year2), {"year": 2026, "month": 11})
    if c2["unused_label"] != "第2年合約未使用年假:" or c2["unused_days"] != 7:
        raise SystemExit((c2["unused_label"], c2["unused_days"]))

    year1 = _row("243-21", "Mainland Y1", True)
    year1.update(scheme="rent", join_date="2026-01-06", al_1_label="第一年合約未使用年假:", al_1_days=5)
    c1 = slip_content(pd.Series(year1), {"year": 2026, "month": 11})
    if c1["unused_label"] != "第1年合約未使用年假:" or c1["unused_days"] != 5:
        raise SystemExit((c1["unused_label"], c1["unused_days"]))


def test_basic_override_recalculates_salary_mpf_and_net():
    from payroll.core.config import book_info, parse_month
    from payroll.pay.pricing import price_person
    from payroll.staff.staff import blank_adjustment

    info = book_info(parse_month("2026-11"), "admin")
    person = pd.Series({
        "employee_no": "A001", "staff_id": "197-1", "slip_name": "Boss A", "roster_name": "",
        "basic_salary": 11000, "scheme": "mpf", "rent_rate": 0, "rent_base": "basic",
        "water": 0, "electricity": 0, "bonus_eligible": 0, "rest_days_month": 0,
        "allowance_desc": "", "allowance_amount": 0, "transport_amount": 0, "health_amount": 0,
        "allowance_section": "", "allowance_note": "",
    })
    adj = pd.Series({**blank_adjustment(person), "basic_override": 25000})
    row, _ = price_person(
        info, "admin", person, {}, None, {"197-1": adj}, {}, 30, set(), set(), set(), set(),
    )
    if row["basic_salary"] != 25000 or row["mpf_employee"] != 1250 or row["net"] != 23750:
        raise SystemExit((row["basic_salary"], row["mpf_employee"], row["net"]))


def test_remaining_ot_line_appears_on_slip():
    from payroll.documents.slip_model import slip_content

    row = _row("243-23", "Staff OT", True)
    row.update(ot_pay=0, closing_ot_hours=10.5, ot_suggest="OT (Hours): 13 + 9 – 11.5 = 10.5\n2/11 : 1.5")
    content = slip_content(pd.Series(row), {"year": 2026, "month": 11})
    ot_items = [item for item in content["payments"] if item[0] == "Overtime 加班費"]
    if not ot_items or "Remaining OT 剩餘加班時數: 10.5 hr(s)" not in ot_items[0][2]:
        raise SystemExit(content["payments"])

    edited = _row("243-24", "Staff Edited", True)
    edited.update(ot_pay=0, closing_ot_hours=2.0, ot_text="OT (Hours): 4 + 5 – 6.75 = 2.25\n10/11 : 0.5")
    c2 = slip_content(pd.Series(edited), {"year": 2026, "month": 11})
    ot2 = [item for item in c2["payments"] if item[0] == "Overtime 加班費"]
    if not ot2 or "Remaining OT 剩餘加班時數: 2.25 hr(s)" not in ot2[0][2]:
        raise SystemExit(c2["payments"])


def test_month_zip_splits_combined_pdf_cleanly_and_fast():
    import io
    import zipfile
    from payroll.core.config import book_info, parse_month, scratch_dir
    from payroll.documents.slip_pdf import month_zip, write_month_pdf

    home = scratch_dir("zip-split")
    info = book_info(parse_month("2026-11"), "bg")
    rows = [_row(f"243-{i}", f"Staff {i}", True) for i in range(1, 11)]
    draft = pd.DataFrame(rows)
    pdf_path = write_month_pdf(home / "payslips.pdf", draft, info)
    raw_zip = month_zip(info, draft, source_pdf=pdf_path)
    with zipfile.ZipFile(io.BytesIO(raw_zip)) as bundle:
        names = bundle.namelist()
        if len(names) != 10:
            raise SystemExit(f"expected 10 pdfs in zip, got {len(names)}")
        for name in names:
            data = bundle.read(name)
            if not data.startswith(b"%PDF-") or b"/Count 1" not in data:
                raise SystemExit(f"invalid split PDF {name}")
            xref_pos = data.rfind(b"xref\n")
            for idx, line in enumerate(data[xref_pos:].splitlines()[2:], start=1):
                if b" n" not in line:
                    break
                offset = int(line.split()[0])
                if not data[offset:offset + 20].startswith(f"{idx} 0 obj".encode()):
                    raise SystemExit(f"bad xref offset in {name} obj {idx}")


def main():
    test_early_paid_people_are_left_out_and_late_and_overtime_are_lines()
    test_overtime_spent_on_late_and_early_cover_is_shown()
    test_slips_are_numbered_without_gaps_and_zipped_one_per_person()
    test_mainland_allowance_stays_in_csv_and_off_salary_slip()
    test_leave_dates_appear_in_slip_grid()
    test_mainland_contract_year_al_label_follows_join_date()
    test_basic_override_recalculates_salary_mpf_and_net()
    test_remaining_ot_line_appears_on_slip()
    test_month_zip_splits_combined_pdf_cleanly_and_fast()
    print("month slips ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
