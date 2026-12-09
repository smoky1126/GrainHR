"""Unit tests for the Hong Kong eMPF v1.5.1 Standard Template export."""

from datetime import date
from io import BytesIO
import sys
from pathlib import Path

import openpyxl
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from payroll.documents.empf import (
    build_empf_rows,
    clean_hkid,
    clean_mobile,
    clean_staff_no,
    split_chinese_name,
    split_english_name,
    validate_empf_rows,
    write_empf_workbook,
)


def test_field_cleaners():
    assert clean_hkid("V126789(0)") == "V1267890"
    assert clean_hkid(" a 123456 (a) ") == "A123456A"
    assert clean_staff_no("RPT-001") == "RPT001"
    assert clean_staff_no("未入檔-243-1") == ""
    assert split_english_name("CHAN KA LOK (Nick)") == ("CHAN", "KA LOK")
    assert split_english_name("AU-YEUNG FUNG") == ("AU-YEUNG", "FUNG")
    assert split_chinese_name("歐陽子軒") == ("歐陽", "子軒")
    assert split_chinese_name("陳家樂") == ("陳", "家樂")
    assert clean_mobile("9888 3506") == ("852", "98883506")
    assert clean_mobile("+852-9142 8718") == ("852", "91428718")


def test_build_empf_statuses_60day_and_workbook():
    info = {"key": "2026-11", "year": 2026, "month": 11, "days": 30, "folder": ROOT / "nonexistent"}
    cfg = {
        "label": "Test Co",
        "scheme_no": "MT00245",
        "employer_account": "12345678",
        "payroll_group": "MLY",
        "include_books": ["bg", "admin"],
        "include_pt_companies": ["bg", "md"],
    }
    staff = pd.DataFrame([
        # Existing FT
        {"employee_no": "E001", "name_zh": "張三", "name_en": "CHEUNG SAM", "hkid": "A123456(7)",
         "join_date": date(2023, 1, 5), "leave_date": None, "gender": "男", "birth_date": date(1990, 5, 1),
         "phone": "9111 2222", "email": ""},
        # Early-paid resigned FT (>= 60 days) -> must appear as T even with pay_this=False
        {"employee_no": "A010", "name_zh": "李四", "name_en": "LEE SZE", "hkid": "B234567(8)",
         "join_date": date(2023, 1, 3), "leave_date": date(2026, 11, 19), "gender": "女", "birth_date": date(1994, 5, 10),
         "phone": "9888 3506", "email": ""},
        # New joiner < 60 days -> deferred
        {"employee_no": "E002", "name_zh": "王五", "name_en": "WONG NG", "hkid": "C345678(9)",
         "join_date": date(2026, 11, 2), "leave_date": None, "gender": "女", "birth_date": date(1988, 3, 11),
         "phone": "9021 2849", "email": ""},
        # PT hitting 60 days in Nov (joined 2026-09-07 -> day60 = 2026-11-05) -> N with 3 rows (Sep/Oct/Nov)
        {"employee_no": "PT01", "name_zh": "趙六", "name_en": "CHIU LUK", "hkid": "D456789(0)",
         "join_date": date(2026, 9, 7), "leave_date": None, "gender": "女", "birth_date": date(1973, 9, 16),
         "phone": "9142 8718", "email": ""},
        # PT who left after 2 days (< 60 days) -> exempt
        {"employee_no": "PT02", "name_zh": "錢七", "name_en": "CHIN CHAT", "hkid": "E567890(1)",
         "join_date": date(2026, 11, 18), "leave_date": date(2026, 11, 19), "gender": "女", "birth_date": date(1989, 12, 14),
         "phone": "6064 3206", "email": ""},
    ])
    draft = pd.DataFrame([
        {"book": "bg", "employee_no": "E001", "name_zh": "張三", "slip_name": "張三", "scheme": "mpf",
         "pay_this": True, "net": 19000.0, "mpf_employee": 1000.0, "mpf_employer": 1000.0},
        {"book": "admin", "employee_no": "A010", "name_zh": "李四", "slip_name": "李四", "scheme": "mpf",
         "pay_this": False, "net": 13391.0, "mpf_employee": 704.79, "mpf_employer": 704.79},
        {"book": "bg", "employee_no": "E002", "name_zh": "王五", "slip_name": "王五", "scheme": "mpf",
         "pay_this": True, "net": 14500.0, "mpf_employee": 0.0, "mpf_employer": 725.0},
        # Mainland rent staff must be excluded
        {"book": "bg", "employee_no": "ESL01", "name_zh": "外勞", "slip_name": "外勞", "scheme": "rent",
         "pay_this": True, "net": 12000.0, "mpf_employee": 0.0, "mpf_employer": 0.0},
    ])
    pt_rows = [
        {"company": "md", "employee_no": "PT01", "name_zh": "趙六", "name_en": "CHIU LUK",
         "scheme": "mpf", "salary": 10080.0, "employer_mpf": 504.0, "employee_mpf": 504.0},
        {"company": "bg", "employee_no": "PT02", "name_zh": "錢七", "name_en": "CHIN CHAT",
         "scheme": "mpf", "salary": 1020.0, "employer_mpf": 51.0, "employee_mpf": 0.0},
    ]

    rows, deferred, exempt = build_empf_rows(info, "bg", cfg, draft, pt_rows, staff)
    assert len(deferred) == 1 and "E002" in deferred[0], deferred
    assert len(exempt) == 1 and "PT02" in exempt[0], exempt
    statuses = [(r["staff_no"], r["status"], r["member_start"], r["er_mc"], r["ee_mc"]) for r in rows]
    assert ("A010", "T", "20261101", 704.79, 704.79) in statuses, statuses
    assert ("E001", "E", "20261101", 1000.0, 1000.0) in statuses, statuses
    # PT01 should have 3 N rows: Sep (EE exempt), Oct (EE exempt), Nov (EE=504)
    pt01_rows = [s for s in statuses if s[0] == "PT01"]
    assert len(pt01_rows) == 3, pt01_rows
    assert pt01_rows[0][1] == "N" and pt01_rows[0][2] == "20260901" and pt01_rows[0][4] is None
    assert pt01_rows[1][1] == "N" and pt01_rows[1][2] == "20261001" and pt01_rows[1][4] is None
    assert pt01_rows[2][1] == "N" and pt01_rows[2][2] == "20261101" and pt01_rows[2][3] == 504.0 and pt01_rows[2][4] == 504.0
    assert validate_empf_rows(rows) == []

    # Verify generated Excel structure
    payload = write_empf_workbook(rows, tpl_path=ROOT / "no_such_template.xlsx")
    wb = openpyxl.load_workbook(BytesIO(payload))
    ws = wb["Template"]
    # First data row is Row 10 (T row sorted first)
    assert ws.cell(10, 2).value == "MT00245"
    assert ws.cell(10, 3).value == 12345678
    assert ws.cell(10, 4).value == "MLY"
    assert ws.cell(10, 11).value == "B2345678"
    assert ws.cell(10, 12).value == 20230103
    assert ws.cell(10, 13).value == "T"
    assert ws.cell(10, 21).value == 14095.79
    assert ws.cell(10, 30).value == 1409.58
    assert ws.cell(10, 46).value == 20261119
    assert ws.cell(10, 47).value == "RESIGN"
    # Voluntary columns must stay blank (None)
    assert ws.cell(10, 25).value is None
    # eMPF v1.5 Scenario 22: status 'E' rows must leave Date of Employment (col 12) blank
    e_rows = [r for r in range(10, ws.max_row + 1) if ws.cell(r, 13).value == "E"]
    assert e_rows, "expected at least one E row"
    for r in e_rows:
        assert ws.cell(r, 12).value is None
    # Status 'N' rows must keep Date of Employment (col 12)
    n_rows = [r for r in range(10, ws.max_row + 1) if ws.cell(r, 13).value == "N"]
    assert n_rows and all(ws.cell(r, 12).value == 20260907 for r in n_rows)
    wb.close()

    # Verify separate MPF member record overrides (keeps HR join_date untouched + fills HKID for unfiled directors)
    override_file = ROOT / "_tmp" / "test_empf_members.xlsx"
    override_file.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame([
        {"employee_no": "A010", "hkid": "B234567(8)", "mpf_join_date": "2023-06-01", "member_account_no": "99887766", "note": "MPF form"},
        {"employee_no": "未入檔-243-1", "hkid": "X123456(7)", "mpf_join_date": "", "member_account_no": "", "note": "Director"},
    ]).to_excel(override_file, index=False)
    try:
        draft_with_dir = pd.concat([
            draft,
            pd.DataFrame([{
                "book": "bg", "employee_no": "未入檔-243-1", "name_zh": "董事", "slip_name": "董事",
                "scheme": "mpf", "pay_this": True, "net": 10450.0, "mpf_employee": 550.0, "mpf_employer": 550.0,
            }]),
        ], ignore_index=True)
        over_rows, _, _ = build_empf_rows(info, "bg", cfg, draft_with_dir, pt_rows, staff, members_path=override_file)
        a010 = next(r for r in over_rows if r["staff_no"] == "A010")
        assert a010["employment_date"] == "20230601", a010
        assert a010["member_account_no"] == "99887766", a010
        director = next(r for r in over_rows if "未入檔-243-1" in r["remark"])
        assert director["id_no"] == "X1234567", director
        assert validate_empf_rows(over_rows) == []
        wb2 = openpyxl.load_workbook(BytesIO(write_empf_workbook(over_rows, tpl_path=ROOT / "no_such_template.xlsx")))
        ws2 = wb2["Template"]
        assert ws2.cell(10, 12).value == 20230601
        assert ws2.cell(10, 14).value == 99887766
        wb2.close()
    finally:
        override_file.unlink(missing_ok=True)


if __name__ == "__main__":
    test_field_cleaners()
    test_build_empf_statuses_60day_and_workbook()
    print("empf ok")
