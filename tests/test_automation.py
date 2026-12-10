"""Tests for PT auto-carryover, fuzzy name suggestions, editable rules, and eMPF overrides."""

from datetime import datetime
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import pandas as pd

from payroll.attendance.matching import suggest_matches
from payroll.core.config import parse_month, scratch_dir
from payroll.core.settings import issued_through, load, lunch_alert_minutes, pt_max_daily_hours, rules
from payroll.core.settings_write import save_pt_max_hours, save_rules, set_issued_through
from payroll.documents.empf import load_empf_members, load_empf_members_frame, save_empf_members_frame
from payroll.pay.part_time import build_pt, prior_pt_defaults, save_pt_lines


def _fail(msg):
    raise SystemExit(msg)


def test_pt_month_auto_carryover_and_override():
    home = scratch_dir("auto-pt-carry")
    if home.exists():
        shutil.rmtree(home)
    home.mkdir(parents=True)
    old_home = os.environ.get("PAYROLL_HOME")
    os.environ["PAYROLL_HOME"] = str(home)
    try:
        nov = parse_month("2026-11")
        nov["system"].mkdir(parents=True, exist_ok=True)
        save_pt_lines(nov, [
            {
                "employee_no": "RPT001", "rate": 68, "scheme": "不扣強積金",
                "extra_hours": 2.0, "extra_amount": 300.0, "extra_note": "十一月補差",
                "bank": "HSBC", "account": "123-456", "pay_this": "是",
            },
            {
                "employee_no": "RPT002", "rate": 65, "scheme": "強積金",
                "extra_hours": 0, "extra_amount": 0, "extra_note": "",
                "bank": "BOC", "account": "999-888", "pay_this": "是",
            },
        ])
        dec = parse_month("2026-12")
        dec["system"].mkdir(parents=True, exist_ok=True)
        defaults = prior_pt_defaults(dec)
        if defaults["RPT001"]["rate"] != 68 or defaults["RPT001"]["scheme"] != "none":
            _fail(f"expected carried rate/scheme, got {defaults}")

        staff = pd.DataFrame([
            {
                "employee_no": "RPT001", "name_zh": "陳大文", "name_en": "CHAN TAI MAN",
                "roster_hint": "TaiMan", "department": "S1 - Retail", "position": "PT",
                "join_date": datetime(2024, 1, 1), "leave_date": None,
                "status": "在職", "employment": "兼職", "part_time": True, "salary": 60,
            },
            {
                "employee_no": "RPT003", "name_zh": "林小美", "name_en": "LAM SIU MEI",
                "roster_hint": "May", "department": "S1 - Retail", "position": "PT",
                "join_date": datetime(2026, 12, 1), "leave_date": None,
                "status": "在職", "employment": "兼職", "part_time": True, "salary": 72,
            },
        ])
        facts = pd.DataFrame([
            {"name": "陳大文 (PT)", "date": datetime(2026, 12, 2), "roster": "09:00-17:00"},
            {"name": "林小美 (PT)", "date": datetime(2026, 12, 2), "roster": "09:00-17:00"},
        ])
        rows = {r["employee_no"]: r for r in build_pt(dec, staff, facts)}
        r1 = rows["RPT001"]
        if not r1["carried_over"] or r1["rate"] != 68 or r1["scheme"] != "none":
            _fail(f"RPT001 carryover mismatch: {r1}")
        if r1["extra_hours"] != 0 or r1["extra_amount"] != 0 or r1["extra_note"] != "":
            _fail(f"extra fields should reset in new month: {r1}")
        if r1["bank"] != "HSBC" or r1["account"] != "123-456":
            _fail(f"bank/account should carry over: {r1}")
        # Brand new PT hire falls back to staff.db hourly salary (72), not 60
        r3 = rows["RPT003"]
        if r3["carried_over"] or r3["rate"] != 72:
            _fail(f"new PT hire should use staff salary 72: {r3}")
        # Explicit override in December takes precedence over carryover
        save_pt_lines(dec, [
            {
                "employee_no": "RPT001", "rate": 70, "scheme": "強積金",
                "extra_hours": 0, "extra_amount": 0, "extra_note": "",
                "bank": "HSBC", "account": "123-456", "pay_this": "是",
            },
        ])
        rows_after = {r["employee_no"]: r for r in build_pt(dec, staff, facts)}
        if rows_after["RPT001"]["rate"] != 70 or rows_after["RPT001"]["carried_over"]:
            _fail(f"manual override did not win: {rows_after['RPT001']}")
    finally:
        if old_home is None:
            os.environ.pop("PAYROLL_HOME", None)
        else:
            os.environ["PAYROLL_HOME"] = old_home


def test_fuzzy_name_suggestions():
    records = [
        {"employee_no": "B001", "name_zh": "陳大文", "name_en": "CHAN TAI MAN", "roster_hint": "David", "department": "S1 Retail"},
        {"employee_no": "B002", "name_zh": "李小明", "name_en": "LEE SIU MING", "roster_hint": "Ming", "department": "S2 Bread"},
        {"employee_no": "B003", "name_zh": "陳大錫", "name_en": "CHAN TAI SEK", "roster_hint": "Sek", "department": "S3 Retail"},
    ]
    hits = suggest_matches("陳大文(PT)", records, shop_hints={"S1"})
    if not hits or hits[0]["employee_no"] != "B001":
        _fail(f"expected B001 first: {hits}")
    hits_en = suggest_matches("David (PT)", records, shop_hints={"S1"})
    if not hits_en or hits_en[0]["employee_no"] != "B001":
        _fail(f"expected B001 for David: {hits_en}")


def test_settings_write_rules_caps_and_issued():
    home = scratch_dir("auto-settings")
    if home.exists():
        shutil.rmtree(home)
    home.mkdir(parents=True)
    toml_path = home / "company.toml"
    toml_path.write_text(
        'private = true\n\n[history]\nissued_through = "2026-10"\nkeep = "yes"\n\n[daka]\nserver = "host"\n',
        encoding="utf-8",
    )
    old_company = os.environ.get("PAYROLL_COMPANY")
    os.environ["PAYROLL_COMPANY"] = str(toml_path)
    load.cache_clear()
    try:
        save_rules({"lunch_alert_minutes": 70, "late_grace_minutes": 6})
        if lunch_alert_minutes() != 70 or rules()["late_grace_minutes"] != 6:
            _fail(f"rules not updated: {rules()}")
        save_pt_max_hours({"TW": 9.5, "S2": 8.0})
        caps = pt_max_daily_hours()
        if caps.get("TW") != 9.5 or caps.get("S2") != 8.0:
            _fail(f"pt caps mismatch: {caps}")
        set_issued_through("2026-11")
        if issued_through() != "2026-11":
            _fail(f"issued_through mismatch: {issued_through()}")
        # Sibling keys must be preserved
        if load().get("history", {}).get("keep") != "yes" or load().get("daka", {}).get("server") != "host":
            _fail(f"unrelated keys lost: {load()}")
    finally:
        if old_company is None:
            os.environ.pop("PAYROLL_COMPANY", None)
        else:
            os.environ["PAYROLL_COMPANY"] = old_company
        load.cache_clear()


def test_empf_members_frame_roundtrip():
    home = scratch_dir("auto-empf-members")
    if home.exists():
        shutil.rmtree(home)
    home.mkdir(parents=True)
    target = home / "empf_members.xlsx"
    df = pd.DataFrame([
        {
            "employee_no": "RPT001", "hkid": "A123456(7)", "mpf_join_date": "2020-09-01",
            "member_account_no": "4691-5954", "note": "MPF override",
        },
        {"employee_no": "", "hkid": "", "mpf_join_date": "", "member_account_no": "", "note": ""},
    ])
    save_empf_members_frame(df, path=target)
    loaded_df = load_empf_members_frame(path=target)
    if len(loaded_df) != 1 or loaded_df.iloc[0]["hkid"] != "A1234567" or loaded_df.iloc[0]["member_account_no"] != "46915954":
        _fail(f"unexpected saved frame: {loaded_df.to_dict('records')}")
    by_emp, by_hkid = load_empf_members(path=target)
    if "RPT001" not in by_emp or "A1234567" not in by_hkid:
        _fail((by_emp, by_hkid))


def test_active_daka_names_skips_zero_punch_ghosts():
    from payroll.attendance.daka import active_daka_names, daka_names

    punches = {
        ("__names__"): {"Ghost (PT)", "Real (PT)", "OnlyOut"},
        ("Ghost (PT)", "2026-11-01"): {"in": "", "out": "", "clocks": []},
        ("Ghost (PT)", "2026-11-02"): {"in": "", "out": "", "clocks": []},
        ("Real (PT)", "2026-11-04"): {"in": "16:46", "out": "21:46", "clocks": [("上班", "16:46"), ("下班", "21:46")]},
        ("OnlyOut", "2026-11-09"): {"in": "", "out": "13:26", "clocks": [("下班", "13:26")]},
    }
    if daka_names(punches) != {"Ghost (PT)", "Real (PT)", "OnlyOut"}:
        _fail("daka_names should still report all accounts")
    if active_daka_names(punches) != {"Real (PT)", "OnlyOut"}:
        _fail(f"zero-punch ghost should be excluded: {active_daka_names(punches)}")


def test_style_days_safe_with_dataframe_attrs():
    from app.components.tables import style_days

    df = pd.DataFrame([{
        "Name": "甲", "Date": "2026-12-10", "Chosen shop": "S1", "Roster cell": "09:00-18:00",
        "DAKA in": "09:00", "DAKA out": "18:00", "DAKA clocks": "上班 09:00、下班 12:00、上班 13:15、下班 18:00",
        "Late": 0, "Early": 0, "OT": 0, "Status": "正常",
    }])
    # Even if an upstream DataFrame carries non-scalar attrs, style_days must clear attrs so pandas 3.1 astype(str) never fails.
    df.attrs["poison"] = {"a": df.copy()}
    styler = style_days(df)
    _ = styler.data.astype(str)


if __name__ == "__main__":
    test_pt_month_auto_carryover_and_override()
    test_fuzzy_name_suggestions()
    test_settings_write_rules_caps_and_issued()
    test_empf_members_frame_roundtrip()
    test_active_daka_names_skips_zero_punch_ghosts()
    test_style_days_safe_with_dataframe_attrs()
    print("automation ok")
