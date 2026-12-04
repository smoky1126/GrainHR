"""A save reprices one person from the stored attendance and matches a full rebuild."""

import os
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pandas as pd
from openpyxl import Workbook

from payroll.core.config import book_info, parse_month, scratch_dir


def _same(left, right):
    keys = list(left.index)
    for key in keys:
        if key not in right.index:
            return key, "missing", ""
        one, other = left[key], right[key]
        if pd.isna(one) and pd.isna(other):
            continue
        if key == "detected_raw":
            import json
            if json.loads(one) != json.loads(other):
                return key, one, other
            continue
        try:
            if abs(float(one) - float(other)) < 0.05:
                continue
        except (TypeError, ValueError):
            pass
        if str(one) != str(other):
            return key, one, other
    return None


def _month(folder, days, book_name="bg"):
    home = scratch_dir(folder)
    os.environ["PAYROLL_HOME"] = str(home)
    os.environ["PAYROLL_STAFF"] = str(home / "staff.xlsx")
    os.environ["GRAINHR_NO_INGEST"] = "1"
    os.environ["GRAINHR_DATA"] = str(home / "grainhr.db")
    book = Workbook()
    sheet = book.active
    sheet.title = "BG & MD"
    sheet.append(["員工編號", "中文姓名", "英文姓名", "職位", "部門", "入職日期", "離職日期", "僱傭狀況", "就業形式"])
    sheet.append(["C1", "全勤", "Ada", "", "", datetime(2020, 1, 1), None, "在職", "全職"])
    book.save(home / "staff.xlsx")
    data = home / "data"
    data.mkdir(parents=True, exist_ok=True)
    table = pd.DataFrame([{
        "employee_no": "C1", "staff_id": "243-1", "slip_name": "全勤", "roster_name": "Ada",
        "basic_salary": 20000, "scheme": "mpf", "rent_rate": 0, "rent_base": "basic",
        "water": 0, "bonus_eligible": 1, "rest_days_month": 4,
        "allowance_desc": "", "allowance_amount": 0, "allowance_note": "", "allowance_section": "",
    }])
    table.to_excel(data / ("pay_table.xlsx" if book_name == "bg" else f"pay_table_{book_name}.xlsx"), index=False)
    info = book_info(parse_month("2026-11"), book_name)
    info["folder"].mkdir(parents=True, exist_ok=True)
    info["system"].mkdir(parents=True, exist_ok=True)
    facts = []
    punches = ["姓名,日期,上班,下班"]
    for day, roster, clock_in, clock_out in days:
        facts.append({
            "name": "Ada", "date": datetime(2026, 11, day), "roster": roster,
            "shop": "S3_Make", "wrong_site": 0,
        })
        if clock_in:
            punches.append(f"Ada,2026-11-{day:02d},{clock_in},{clock_out}")
    pd.DataFrame(facts).to_excel(info["system"] / "daily_facts.xlsx", index=False)
    info["daka"].write_text("\n".join(punches), encoding="utf-8")
    return info


def test_a_refused_overtime_day_is_not_paid_or_printed():
    info = _month("reprice-ot", (
        (4, "09:00-18:00", "09:00", "19:00"),
        (5, "09:00-18:00", "09:00", "20:00"),
    ))
    from payroll.pay.payroll import build_draft, reprice_ids
    from payroll.pay.review import save_one
    build_draft(info, write=False)
    save_one(info, "243-1", {"ot_choice": "Pay"})
    before = build_draft(info, write=False)
    row = before.iloc[0]
    if float(row["ot_hours_detected"]) != 3 or "4/11 : 1" not in str(row["ot_suggest"]):
        raise SystemExit(row[["ot_hours_detected", "ot_suggest"]].to_dict())
    paid_both = float(row["ot_pay"])
    if paid_both <= 0:
        raise SystemExit(("overtime was not paid", row["ot_choice"], paid_both))
    save_one(info, "243-1", {"ot_refused": "4/11"})
    fast = reprice_ids(info, before, ["243-1"]).iloc[0]
    full = build_draft(info, write=False).iloc[0]
    differ = _same(fast, full)
    if differ:
        raise SystemExit(differ)
    if float(full["ot_hours_detected"]) != 2 or "4/11" in str(full["ot_suggest"]):
        raise SystemExit(full[["ot_hours_detected", "ot_suggest"]].to_dict())
    if "4/11 : 1" not in str(full["ot_days"]) or str(full["ot_refused"]) != "4/11":
        raise SystemExit(full[["ot_days", "ot_refused"]].to_dict())
    if abs(float(full["ot_pay"]) - paid_both * 2 / 3) > 0.05:
        raise SystemExit((paid_both, full["ot_pay"]))


def test_office_staff_have_no_overtime_to_review():
    info = _month("reprice-office", (
        (4, "09:00-18:00", "09:00", "19:00"),
        (5, "09:00-18:00", "09:00", "20:00"),
    ), book_name="admin")
    from app.state import problem_people
    from payroll.pay.payroll import build_draft
    draft = build_draft(info, write=False)
    row = draft.iloc[0]
    shown = row[["ot_hours_detected", "ot_suggest", "ot_days", "ot_pay"]].to_dict()
    if float(row["ot_hours_detected"]) or str(row["ot_suggest"]) or str(row["ot_days"]) or float(row["ot_pay"]):
        raise SystemExit(("office overtime", shown))
    if "加班" in str(row["review"]):
        raise SystemExit(("office overtime note", row["review"]))
    if "243-1" in set(problem_people(draft)["staff_id"].astype(str)):
        raise SystemExit(("office overtime listed for 審核", row["review"]))


def test_one_person_matches_a_full_draft():
    info = _month("reprice", (
        (2, "07:00-16:30", "12:34", "16:30"),
        (3, "09:00-18:00", "", ""),
        (4, "09:00-18:00", "09:00", "18:00"),
    ))
    from payroll.pay.payroll import build_draft, reprice_ids
    from payroll.pay.review import save_one
    before = build_draft(info, write=False)
    if "detected_raw" not in before.columns or not str(before.iloc[0]["detected_raw"]):
        raise SystemExit("the draft did not keep the attendance snapshot")
    save_one(info, "243-1", {
        "cctv_late": "2/11:20",
        "absence_choices": "3/11:worked",
        "salary_deduct_minutes": 10,
        "approved": "Y",
    })
    on_disk = pd.read_excel(info["adjustments"], sheet_name="lines")
    if "2/11:20" in str(on_disk.to_dict("records")):
        raise SystemExit("the save wrote the workbook immediately")
    from payroll.ingest.worker import _export_saved
    _export_saved()
    copied = pd.read_excel(info["adjustments"], sheet_name="lines")
    if "2/11:20" not in str(copied.to_dict("records")):
        raise SystemExit(copied.to_dict("records"))
    fast = reprice_ids(info, before, ["243-1"])
    full = build_draft(info, write=False)
    if fast is None:
        raise SystemExit("reprice refused a draft that has a snapshot")
    left = fast[fast["staff_id"].astype(str) == "243-1"].iloc[0]
    right = full[full["staff_id"].astype(str) == "243-1"].iloc[0]
    differ = _same(left, right)
    if differ:
        raise SystemExit(differ)
    if float(left["salary_deduct_minutes"]) != 10 or str(left["approved"]) not in {"Y", "是"}:
        raise SystemExit((left["salary_deduct_minutes"], left["approved"]))
    if "3/11" in str(left["absence_pending"]):
        raise SystemExit(left["absence_pending"])
    others = fast[fast["staff_id"].astype(str) != "243-1"].reset_index(drop=True)
    original = before[before["staff_id"].astype(str) != "243-1"].reset_index(drop=True)
    if len(others) != len(original):
        raise SystemExit((len(others), len(original)))
    for index in range(len(others)):
        differ = _same(others.iloc[index], original.iloc[index])
        if differ:
            raise SystemExit(("other", differ))


def main():
    test_one_person_matches_a_full_draft()
    test_a_refused_overtime_day_is_not_paid_or_printed()
    test_office_staff_have_no_overtime_to_review()
    print("reprice ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
