"""Audit history formatting, deduplication, and RBAC visibility checks."""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pandas as pd

from payroll.core.config import scratch_dir
from payroll.pay.audit_log import format_audit_entry, latest_for_staff, load_month_audit


def test_format_audit_entry_translates_raw_fields():
    cat, item, detail = format_audit_entry("approved", "", "Y", "2026-12")
    if (cat, item, detail) != ("已批准", "全職批准", "已批准"):
        raise SystemExit((cat, item, detail))

    cat, item, detail = format_audit_entry("cctv_late", "", "1/12:0", "2026-12")
    if (cat, item, detail) != ("CCTV 核對", "CCTV 上班核對", "1/12 準時 (0分)"):
        raise SystemExit((cat, item, detail))

    cat, item, detail = format_audit_entry("cctv_early", "2/12:0", "2/12:0、6/12:30", "2026-12")
    if (cat, item, detail) != ("CCTV 核對", "CCTV 下班核對", "6/12 早走 30 分鐘"):
        raise SystemExit((cat, item, detail))

    cat, item, detail = format_audit_entry("pt_check:8", "未核對", "已核對 7.5 小時", "2026-12")
    if (cat, item, detail) != ("兼職核對", "兼職工時 (8/12)", "已核對 7.5 小時"):
        raise SystemExit((cat, item, detail))


def test_load_month_audit_merges_sqlite_and_enforces_rbac():
    tmp = scratch_dir("audit-log")
    old_home = os.environ.get("PAYROLL_HOME")
    old_db = os.environ.get("GRAINHR_DATA")
    os.environ["PAYROLL_HOME"] = str(tmp)
    os.environ["GRAINHR_DATA"] = str(tmp / "grainhr.db")
    try:
        (tmp / "data").mkdir(parents=True, exist_ok=True)
        # Create an admin pay table so A01 is recognized as an Office employee
        pd.DataFrame([{"employee_no": "A001", "staff_id": "A01", "slip_name": "Ada Office"}]).to_excel(
            tmp / "data" / "pay_table_admin.xlsx", index=False,
        )
        from payroll.ingest.store import append_audit

        append_audit([
            {
                "time": "2026-12-11 09:00:00", "user": "manager@example.com", "month": "2026-12",
                "staff_id": "243-1", "field": "cctv_late", "old": "", "new": "1/12:0",
            },
            {
                "time": "2026-12-11 09:30:00", "user": "manager@example.com", "month": "2026-12",
                "staff_id": "243-1", "field": "approved", "old": "", "new": "Y",
            },
            {
                "time": "2026-12-11 09:45:00", "user": "admin@example.com", "month": "2026-12",
                "staff_id": "A01", "field": "approved", "old": "", "new": "Y",
            },
            {
                "time": "2026-11-30 10:00:00", "user": "manager@example.com", "month": "2026-11",
                "staff_id": "243-1", "field": "approved", "old": "", "new": "Y",
            },
        ])
        draft = pd.DataFrame([
            {"staff_id": "243-1", "employee_no": "T001", "slip_name": "陳大文"},
            {"staff_id": "A01", "employee_no": "A001", "slip_name": "Ada Office"},
        ])

        admin_df = load_month_audit("2026-12", "admin", draft=draft)
        if len(admin_df) != 3 or list(admin_df["staff_id"]) != ["A01", "243-1", "243-1"]:
            raise SystemExit(f"admin should see all 3 Dec rows newest-first: {admin_df.to_dict('records')}")

        hr_df = load_month_audit("2026-12", "hr", draft=draft)
        if len(hr_df) != 2 or "A01" in set(hr_df["staff_id"]):
            raise SystemExit(f"hr must not see Office audit rows: {hr_df.to_dict('records')}")
        if hr_df.iloc[0]["employee"] != "陳大文" or hr_df.iloc[0]["detail"] != "已批准":
            raise SystemExit(hr_df.iloc[0].to_dict())

        stamp = latest_for_staff(hr_df, "243-1", "T001")
        if "全職批准" not in stamp or "已批准" not in stamp:
            raise SystemExit(f"unexpected latest stamp: {stamp!r}")
    finally:
        if old_home is None:
            os.environ.pop("PAYROLL_HOME", None)
        else:
            os.environ["PAYROLL_HOME"] = old_home
        if old_db is None:
            os.environ.pop("GRAINHR_DATA", None)
        else:
            os.environ["GRAINHR_DATA"] = old_db


def main():
    test_format_audit_entry_translates_raw_fields()
    test_load_month_audit_merges_sqlite_and_enforces_rbac()
    print("audit log ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
