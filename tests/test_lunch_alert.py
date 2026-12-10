"""Unit tests for Production & Retail lunch-duration alerts (>65 min, alert-only, excludes Office)."""

from pathlib import Path
import sys

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from payroll.attendance.daka import (
    LUNCH_ALERT_MINUTES,
    format_clocks,
    is_office_shift,
    lunch_alerts_from_days,
    lunch_records_from_days,
    lunch_span,
)
from payroll.attendance.days import merge_days


def test_lunch_span_and_filters():
    assert LUNCH_ALERT_MINUTES == 65
    # Normal 60-min lunch -> 60 (not over 65)
    assert lunch_span([("上班", "07:00"), ("下班", "12:00"), ("上班", "13:00"), ("下班", "16:30")]) == ("12:00", "13:00", 60)
    # 65-min lunch (at buffer) -> 65 (not over 65)
    assert lunch_span([("上班", "07:00"), ("下班", "12:00"), ("上班", "13:05"), ("下班", "16:30")]) == ("12:00", "13:05", 65)
    # 74-min lunch -> alerts (>65)
    assert lunch_span([("上班", "11:14"), ("下班", "14:47"), ("上班", "16:01"), ("下班", "20:46")]) == ("14:47", "16:01", 74)
    # Formatted text parsing works identically
    txt = format_clocks([("上班", "07:27"), ("下班", "11:46"), ("上班", "13:14"), ("下班", "17:17")])
    assert lunch_span(txt) == ("11:46", "13:14", 88)
    # Wrong 上班/下班 button labels are ignored; chronological 2nd -> 3rd is always lunch
    assert lunch_span([("上班", "07:22"), ("上班", "12:41"), ("下班", "13:44"), ("上班", "17:01")]) == ("12:41", "13:44", 63)
    # Double-tap at end of day collapses cleanly
    assert lunch_span([("上班", "11:54"), ("下班", "13:44"), ("上班", "14:54"), ("上班", "21:45"), ("下班", "21:45")]) == ("13:44", "14:54", 70)
    # Live in-progress 3-punch day (even with wrong labels) -> detected!
    assert lunch_span([("上班", "11:58"), ("上班", "13:45"), ("下班", "14:56")]) == ("13:45", "14:56", 71)
    # 3-punch missed-lunch day (afternoon gap >150m) -> ignored
    assert lunch_span([("上班", "06:50"), ("下班", "12:54"), ("上班", "12:54"), ("下班", "16:30")]) == ("", "", 0)
    # 3-punch missing morning clock-in (afternoon gap >150m) -> ignored
    assert lunch_span([("下班", "12:00"), ("上班", "13:15"), ("下班", "17:00")]) == ("", "", 0)
    # 3-punch double-tap morning artifact -> ignored
    assert lunch_span([("上班", "12:00"), ("下班", "12:05"), ("上班", "13:20")]) == ("", "", 0)
    # Double-tap morning missing punch artifact -> ignored
    assert lunch_span([("上班", "12:32"), ("下班", "12:32"), ("上班", "13:44"), ("下班", "16:30")]) == ("", "", 0)
    # Only 2 punches -> no lunch pair
    assert lunch_span([("上班", "08:00"), ("下班", "17:00")]) == ("", "", 0)

    # Office excluded; Production & Retail included
    assert is_office_shift("11F", "", "") is True
    assert is_office_shift("", "11/F Office", "") is True
    assert is_office_shift("", "寫字樓", "") is True
    assert is_office_shift("JD_Bread", "佐敦", "") is False
    assert is_office_shift("WC_Retail", "灣仔", "") is False
    assert is_office_shift("3F_Pastry", "西餅工場", "") is False


def test_lunch_alerts_from_merge_days_and_zero_salary_impact():
    facts = pd.DataFrame([
        {"shop": "JD_Bread", "name": "阿明", "date": "2026-11-10", "roster": "07:00-16:30"},
        {"shop": "WC_Retail", "name": "阿美", "date": "2026-11-10", "roster": "11:00-20:30"},
        {"shop": "11F", "name": "寫字樓甲", "date": "2026-11-10", "roster": "09:00-18:00"},
    ])
    punches = {
        ("阿明", "2026-11-10"): {
            "in": "06:58", "out": "16:32", "place": "佐敦", "code": "JD",
            "in_place": "佐敦", "out_place": "佐敦", "in_code": "JD", "out_code": "JD",
            "clocks": [("上班", "06:58"), ("下班", "12:00"), ("上班", "13:15"), ("下班", "16:32")],
        },
        ("阿美", "2026-11-10"): {
            "in": "10:59", "out": "20:31", "place": "灣仔", "code": "WC",
            "in_place": "灣仔", "out_place": "灣仔", "in_code": "WC", "out_code": "WC",
            "clocks": [("上班", "10:59"), ("下班", "14:00"), ("上班", "15:05"), ("下班", "20:31")],
        },
        ("寫字樓甲", "2026-11-10"): {
            "in": "09:00", "out": "18:00", "place": "11/F Office", "code": "11F",
            "in_place": "11/F Office", "out_place": "11/F Office", "in_code": "11F", "out_code": "11F",
            "clocks": [("上班", "09:00"), ("下班", "12:30"), ("上班", "14:00"), ("下班", "18:00")],
        },
        "__names__": {"阿明", "阿美", "寫字樓甲"},
    }
    summaries, evidence = merge_days(facts, punches)
    # Zero late/early/deduction impact on 阿明
    assert summaries["阿明"]["late_mins"] == 0
    assert summaries["阿明"]["early_mins"] == 0
    alerts = lunch_alerts_from_days(evidence)
    # Only 阿明 (75 min) triggers; 阿美 (65 min within grace) and 寫字樓甲 (Office) are excluded
    assert len(alerts) == 1, alerts
    assert alerts.iloc[0]["姓名"] == "阿明"
    assert int(alerts.iloc[0]["午膳分鐘"]) == 75
    assert int(alerts.iloc[0]["超時(+分)"]) == 15

    # Full lunch records (only_over=False) includes 阿明 (75m) & 阿美 (65m), STILL strictly excludes Office (寫字樓甲)!
    all_records = lunch_records_from_days(evidence, only_over=False)
    assert set(all_records["姓名"]) == {"阿明", "阿美"}, all_records
    assert "寫字樓甲" not in set(all_records["姓名"])


if __name__ == "__main__":
    test_lunch_span_and_filters()
    test_lunch_alerts_from_merge_days_and_zero_salary_impact()
    print("lunch alert ok")
