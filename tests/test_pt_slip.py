"""Unit tests for part-time PDF salary slips (daily punches, hours, hourly wage, MPF, ZIP)."""

from datetime import date
from io import BytesIO
from pathlib import Path
import sys
import zipfile

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from payroll.documents.pt_slip_pdf import (
    pt_slip_content,
    pt_slip_file_name,
    pt_slips_zip,
    render_pt_slip_pdf,
)


def test_pt_slip_single_and_zip():
    info = {"key": "2026-11", "year": 2026, "month": 11, "days": 30}
    staff = pd.DataFrame([
        {
            "employee_no": "PT001",
            "name_zh": "陳小明",
            "name_en": "CHAN SIU MING",
            "position": "兼職店員",
            "department": "WC-Retail",
            "join_date": date(2025, 1, 15),
        },
        {
            "employee_no": "PT002",
            "name_zh": "李大文",
            "name_en": "LEE TAI MAN",
            "position": "兼職麵包師",
            "department": "SPK-Bread",
            "join_date": date(2026, 9, 1),
        },
    ])
    row1 = {
        "employee_no": "PT001",
        "company": "bg",
        "name_zh": "陳小明",
        "name_en": "CHAN SIU MING",
        "hint": "Ming",
        "department": "WC-Retail",
        "shop": "WC",
        "join_date": date(2025, 1, 15),
        "hours": 17.5,
        "total_hours": 18.5,
        "extra_hours": 1.0,
        "extra_note": "補計試工",
        "rate": 65.0,
        "scheme": "mpf",
        "pay_this": "Y",
        "salary": 1202.5,
        "employer_mpf": 60.13,
        "employee_mpf": 0.0,
        "transfer": 1202.5,
        "days": {1: 8.0, 2: 9.5},
        "day_punches": {1: ("08:55", "17:02"), 2: ("07:01", "17:05")},
    }
    # 30-day full month stress test (must fit cleanly on 1 page)
    row2 = {
        "employee_no": "PT002",
        "company": "bg",
        "name_zh": "李大文",
        "name_en": "LEE TAI MAN",
        "hint": "",
        "department": "SPK-Bread",
        "shop": "SPK",
        "join_date": date(2026, 9, 1),
        "hours": 240.0,
        "total_hours": 240.0,
        "extra_hours": 0.0,
        "extra_note": "",
        "rate": 60.0,
        "scheme": "mpf",
        "pay_this": "Y",
        "salary": 14400.0,
        "employer_mpf": 720.0,
        "employee_mpf": 720.0,
        "transfer": 13680.0,
        "days": {d: 8.0 for d in range(1, 31)},
        "day_punches": {d: ("08:00", "17:00") for d in range(1, 31)},
    }

    content = pt_slip_content(row1, info, staff=staff, reference="TESTREF123", pay_date="09/12/2026")
    assert content["employee_no"] == "PT001"
    assert content["worked_days"] == 2
    assert content["daily_rows"][0] == {"date": "01/11", "in": "08:55", "out": "17:02", "hours": 8.0}
    assert content["daily_rows"][1] == {"date": "02/11", "in": "07:01", "out": "17:05", "hours": 9.5}
    assert pt_slip_file_name(row1, info) == "PT_Slip_202611_PT001_陳小明.pdf"

    pdf1 = render_pt_slip_pdf(row1, info, staff=staff, reference="TESTREF123", pay_date="09/12/2026")
    assert pdf1.startswith(b"%PDF-") and len(pdf1) > 1000
    pdf2 = render_pt_slip_pdf(row2, info, staff=staff, reference="TESTREF123", pay_date="09/12/2026")
    assert pdf2.startswith(b"%PDF-") and len(pdf2) > 1000

    zbytes = pt_slips_zip([row1, row2], info, staff=staff, reference="TESTREF123", pay_date="09/12/2026")
    with zipfile.ZipFile(BytesIO(zbytes)) as zf:
        names = sorted(zf.namelist())
        assert names == ["PT_Slip_202611_PT001_陳小明.pdf", "PT_Slip_202611_PT002_李大文.pdf"], names
        for name in names:
            data = zf.read(name)
            assert data.startswith(b"%PDF-") and len(data) > 1000


if __name__ == "__main__":
    test_pt_slip_single_and_zip()
    print("pt slip ok")
