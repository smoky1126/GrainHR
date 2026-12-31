"""Small checks for combining rosters and for overtime pay."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pandas as pd

from payroll.attendance.days import merge_days
from payroll.core.money import overtime_pay


def _facts(rows):
    return pd.DataFrame(rows)


def _punch(name, date, clock_in="", clock_out="", code=""):
    return {
        "__names__": {name},
        (name, date): {"in": clock_in, "out": clock_out, "place": "", "code": code},
    }


def test_second_roster_shift_counts():
    date = "2026-10-03"
    facts = _facts([
        {"shop": "S1_Make", "name": "Ada", "date": date, "roster": "", "late_mins": 0,
         "early_mins": 0, "ot_hours": 0, "wrong_site": 0},
        {"shop": "S3_Make", "name": "Ada", "date": date, "roster": "09:00-18:00", "late_mins": 0,
         "early_mins": 0, "ot_hours": 0, "wrong_site": 0},
    ])
    summaries, _ = merge_days(facts, _punch("Ada", date, "09:00", "18:00", "TW"))
    summary = summaries["Ada"]
    if summary["roster_days"] != "S3_Make 1" or summary["missing_days"]:
        raise SystemExit(f"second roster shift was not counted: {summary}")


def test_sick_without_punch_is_leave():
    date = "2026-10-04"
    facts = _facts([
        {"shop": "S1_Make", "name": "Ada", "date": date, "roster": "病假", "late_mins": 0,
         "early_mins": 0, "ot_hours": 0, "wrong_site": 0},
    ])
    summaries, days = merge_days(facts, _punch("Ada", date))
    summary = summaries["Ada"]
    if summary["sick_days"] != 1 or summary["missing_days"]:
        raise SystemExit(f"sick day was treated as a missing punch: {summary}")
    if days.iloc[0]["Status"] != "病假":
        raise SystemExit(f"sick day status should be 病假: {days.iloc[0]['Status']}")
    if days.iloc[0]["Leave kind"] != "sick":
        raise SystemExit(f"leave kind should be sick: {days.iloc[0]['Leave kind']}")


def test_rest_with_punch_is_day_off():
    date = "2026-10-05"
    facts = _facts([
        {"shop": "S1_Make", "name": "Ada", "date": date, "roster": "休假", "late_mins": 0,
         "early_mins": 0, "ot_hours": 0, "wrong_site": 0},
    ])
    summaries, days = merge_days(facts, _punch("Ada", date, "09:00", "18:00", "JD"))
    summary = summaries["Ada"]
    if summary["rest_days"] or not summary["day_off_dates"]:
        raise SystemExit(f"worked rest day was not flagged: {summary}")
    if days.iloc[0]["Status"] != "休息日有打卡":
        raise SystemExit(f"rest-day punch status should be 休息日有打卡: {days.iloc[0]['Status']}")


def test_shift_without_punch_is_missing():
    date = "2026-10-06"
    facts = _facts([
        {"shop": "S1_Make", "name": "Ada", "date": date, "roster": "09:00-18:00", "late_mins": 0,
         "early_mins": 0, "ot_hours": 0, "wrong_site": 0},
    ])
    summaries, days = merge_days(facts, _punch("Ada", date))
    summary = summaries["Ada"]
    if summary["missing_days"] != 1:
        raise SystemExit(f"missing shift was not flagged: {summary}")
    if days.iloc[0]["Status"] != "全天缺卡":
        raise SystemExit(f"missing shift status should be 全天缺卡: {days.iloc[0]['Status']}")
    if summary.get("absent_dates") != "6/10":
        raise SystemExit(f"full absence should be listed for confirmation: {summary}")


def test_clock_review_flags_a_missed_clock_in_and_overtime_cover():
    from payroll.pay.payroll import clock_review
    normal = clock_review("3/11 8分鐘、5/11 20分鐘", "2/11 31分鐘", 28, 31, 1.5)
    if normal["late_times"] != 2 or normal["late_mins"] != 28 or normal["worst"] != 20:
        raise SystemExit(normal)
    if normal["early_mins"] != 31 or normal["forgot"]:
        raise SystemExit(normal)
    missed = clock_review("28/11 312分鐘", "", 312, 0, 0)
    if missed["forgot"] != [("28/11", 312)] or missed["compare"]:
        raise SystemExit(missed)
    compared = clock_review("1/11 883分鐘", "16/11 169分鐘", 883, 169, 9)
    if compared["need_mins"] != 1052 or compared["need_span"] != "17小時32分鐘（1052分鐘）":
        raise SystemExit(compared)
    if not compared["compare"].startswith("遲到及早退 "):
        raise SystemExit(compared)
    if compared["ot_span"] != "9小時0分鐘（540分鐘）":
        raise SystemExit(compared)
    if "尚欠 8小時32分鐘（512分鐘）" not in compared["compare"]:
        raise SystemExit(compared)
    short = clock_review("", "16/11 169分鐘", 0, 169, 2)
    if "尚欠 0小時49分鐘（49分鐘）" not in short["compare"]:
        raise SystemExit(short)


def test_a_person_missing_from_daka_keeps_the_shift_and_the_rest_day():
    from payroll.attendance.days import problem_lines
    facts = _facts([
        {"shop": "S1_Make", "name": "Ada", "date": "2026-10-06", "roster": "09:00-18:00", "late_mins": 0,
         "early_mins": 0, "ot_hours": 0, "wrong_site": 0},
        {"shop": "S1_Make", "name": "Ada", "date": "2026-10-07", "roster": "休假", "late_mins": 0,
         "early_mins": 0, "ot_hours": 0, "wrong_site": 0},
    ])
    summaries, days = merge_days(facts, {"__names__": set()})
    summary = summaries["Ada"]
    if not summary["not_in_daka"] or summary["absent_dates"] != "6/10" or summary["rest_days"] != 1:
        raise SystemExit(summary)
    if summary["missing_dates"] != "6/10":
        raise SystemExit(summary["missing_dates"])
    status = dict(zip(days["Date"].astype(str), days["Status"]))
    if status.get("2026-10-06") != "全天缺卡" or status.get("2026-10-07") != "休假":
        raise SystemExit(status)
    if problem_lines(summary) != ["DAKA 沒有此人"]:
        raise SystemExit(problem_lines(summary))


def test_a_shift_for_someone_not_in_daka_is_shown_but_not_counted():
    facts = _facts([
        {"shop": "11F", "name": "陳大文", "date": "2026-12-01", "roster": "", "roster_shown": "09:00-18:00",
         "late_mins": 0, "early_mins": 0, "ot_hours": 0, "wrong_site": 0},
        {"shop": "11F", "name": "陳大文", "date": "2026-12-05", "roster": "休假", "roster_shown": "休假",
         "late_mins": 0, "early_mins": 0, "ot_hours": 0, "wrong_site": 0},
    ])
    summaries, days = merge_days(facts, {"__names__": set()})
    summary = summaries["陳大文"]
    if summary["missing_dates"] or summary["absent_dates"] or summary["rest_days"] != 1:
        raise SystemExit(summary)
    first = days[days["Date"].astype(str) == "2026-12-01"].iloc[0]
    if first["Status"] != "DAKA 沒有此人" or first["Roster cell"] != "09:00-18:00" or first["Rosters"] != "11F: 09:00-18:00":
        raise SystemExit(first.to_dict())
    from payroll.attendance.attendance import _record_fact
    recorded = []
    _record_fact(recorded, "陳大文", "2026-12-01", "", "缺失打卡", 0, 0, 0, 0, 0, 0, 0, 0, shown="09:00-18:00")
    _record_fact(recorded, "陳大文", "2026-12-02", "08:00-17:00", "", 0, 0, 0, 0, 0, 0, 0, 1)
    if [item["roster_shown"] for item in recorded] != ["09:00-18:00", "08:00-17:00"] or recorded[0]["roster"]:
        raise SystemExit(recorded)


def test_two_shops_are_not_flagged_when_each_day_was_clocked():
    from payroll.attendance.days import problem_lines
    facts = _facts([
        {"shop": "TKS_Retail", "name": "Ada", "date": "2026-11-02", "roster": "09:00-18:00",
         "late_mins": 0, "early_mins": 0, "ot_hours": 0, "wrong_site": 0},
        {"shop": "WC_Retail", "name": "Ada", "date": "2026-11-03", "roster": "09:00-18:00",
         "late_mins": 0, "early_mins": 0, "ot_hours": 0, "wrong_site": 0},
    ])
    punches = {"__names__": {"Ada"}}
    punches[("Ada", "2026-11-02")] = {"in": "09:00", "out": "18:00", "place": "", "code": ""}
    punches[("Ada", "2026-11-03")] = {"in": "09:02", "out": "18:01", "place": "", "code": ""}
    summary, _days = merge_days(facts, punches)
    summary = summary["Ada"]
    if problem_lines(summary):
        raise SystemExit(problem_lines(summary))
    punches.pop(("Ada", "2026-11-03"))
    summary, _days = merge_days(facts, punches)
    summary = summary["Ada"]
    lines = problem_lines(summary)
    if "出現在多於一份更表：WC_Retail 1" not in lines or any("TKS_Retail" in line for line in lines):
        raise SystemExit(lines)


def test_a_future_shift_is_not_an_absence():
    from datetime import date, timedelta
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    facts = _facts([
        {"shop": "S1_Make", "name": "Ada", "date": tomorrow, "roster": "09:00-18:00", "late_mins": 0,
         "early_mins": 0, "ot_hours": 0, "wrong_site": 0},
    ])
    summaries, days = merge_days(facts, _punch("Ada", tomorrow))
    summary = summaries["Ada"]
    if summary["missing_days"] or summary.get("absent_dates"):
        raise SystemExit(f"a future shift was treated as absence: {summary}")
    if days.iloc[0]["Status"] != "未到":
        raise SystemExit(days.iloc[0]["Status"])


def test_two_shifts_are_flagged():
    date = "2026-10-07"
    facts = _facts([
        {"shop": "S1_Make", "name": "Ada", "date": date, "roster": "09:00-18:00", "late_mins": 5,
         "early_mins": 0, "ot_hours": 0, "wrong_site": 0},
        {"shop": "S3_Make", "name": "Ada", "date": date, "roster": "10:00-19:00", "late_mins": 0,
         "early_mins": 0, "ot_hours": 1, "wrong_site": 0},
    ])
    summaries, days = merge_days(facts, _punch("Ada", date, "10:00", "19:30", "S3"))
    summary = summaries["Ada"]
    if not summary["two_shift_dates"] or summary["ot_hours"] != 0.5 or summary["late_mins"]:
        raise SystemExit(f"two shifts were not resolved from DAKA: {summary}")
    if days.iloc[0]["Chosen shop"] != "S3_Make":
        raise SystemExit(f"DAKA shop was not chosen: {days.iloc[0].to_dict()}")
    if not str(days.iloc[0]["Status"]).startswith("兩份更表同日有更"):
        raise SystemExit(f"two-shift status should be Chinese: {days.iloc[0]['Status']}")


def test_rest_without_punch_says_rest():
    date = "2026-10-08"
    facts = _facts([
        {"shop": "S1_Make", "name": "Ada", "date": date, "roster": "休假", "late_mins": 0,
         "early_mins": 0, "ot_hours": 0, "wrong_site": 0},
    ])
    _summaries, days = merge_days(facts, _punch("Ada", date))
    if days.iloc[0]["Status"] != "休假" or days.iloc[0]["Leave kind"] != "rest":
        raise SystemExit(f"rest day should say 休假: {days.iloc[0].to_dict()}")


def test_late_early_and_overtime_columns():
    rows = []
    for day, roster, clock_in, clock_out in (
        ("2026-10-10", "09:00-18:00", "09:12", "18:00"),
        ("2026-10-11", "09:00-18:00", "09:00", "17:40"),
        ("2026-10-12", "09:00-18:00", "09:04", "18:30"),
    ):
        rows.append({
            "shop": "S1_Make", "name": "Ada", "date": day, "roster": roster,
            "late_mins": 0, "early_mins": 0, "ot_hours": 0, "wrong_site": 0,
        })
    facts = _facts(rows)
    punches = {"__names__": {"Ada"}}
    punches[("Ada", "2026-10-10")] = {"in": "09:12", "out": "18:00", "place": "", "code": "JD"}
    punches[("Ada", "2026-10-11")] = {"in": "09:00", "out": "17:40", "place": "", "code": "JD"}
    punches[("Ada", "2026-10-12")] = {"in": "09:04", "out": "18:30", "place": "", "code": "JD"}
    _summaries, days = merge_days(facts, punches)
    late = days[days["Date"].astype(str).str.startswith("2026-10-10")].iloc[0]
    early = days[days["Date"].astype(str).str.startswith("2026-10-11")].iloc[0]
    overtime = days[days["Date"].astype(str).str.startswith("2026-10-12")].iloc[0]
    if int(late["Late"]) != 12 or "遲到 12 分鐘" not in str(late["Status"]):
        raise SystemExit(f"late day: {late.to_dict()}")
    if int(early["Early"]) <= 0 or "早退" not in str(early["Status"]) or "已補" not in str(early["Status"]):
        raise SystemExit(f"early day: {early.to_dict()}")
    if float(overtime["OT"]) <= 0 or "加班" not in str(overtime["Status"]):
        raise SystemExit(f"overtime day: {overtime.to_dict()}")
    if int(overtime["Late"]) != 4:
        raise SystemExit(f"four minutes late should stay on the row: {overtime.to_dict()}")


def test_open_shift_counts_late_before_clock_out():
    date = "2026-11-23"
    facts = _facts([{
        "shop": "S1_Make", "name": "Ada", "date": date, "roster": "07:00-16:00",
        "late_mins": 0, "early_mins": 0, "ot_hours": 0, "wrong_site": 0,
    }])
    punches = {"__names__": {"Ada"}, ("Ada", date): {
        "in": "08:48", "out": "", "place": "", "code": "JD",
    }}
    summary, days = merge_days(facts, punches)
    row = days.iloc[0]
    if int(row["Late"]) != 108 or "遲到 108 分鐘" not in str(row["Status"]):
        raise SystemExit(f"an open shift should already be late: {row.to_dict()}")
    if int(summary["Ada"]["late_mins"]) != 108:
        raise SystemExit(summary["Ada"]["late_mins"])
    punches[("Ada", date)]["in"] = "06:50"
    _summary, days = merge_days(facts, punches)
    if int(days.iloc[0]["Late"]) != 0:
        raise SystemExit(f"an early arrival was marked late: {days.iloc[0]['Late']}")


def test_overtime_pay():
    amount = overtime_pay(20000, 31, 3)
    if amount != 203.74:
        raise SystemExit(f"overtime pay should be 203.74, got {amount}")


def test_a_missing_morning_clock_in_is_not_the_afternoon_return():
    from payroll.attendance.daka import load_daka

    folder = Path(__file__).resolve().parents[1] / "_tmp" / "daka_punches"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "three.csv"
    path.write_text(
        "姓名,日期,上班,下班,上班,下班\n"
        "Ada,2026/11/2,,13:06,14:01,16:17\n",
        encoding="utf-8-sig",
    )
    row = load_daka(path)[("Ada", "2026-11-02")]
    if row["in"] or row["out"] != "16:17":
        raise SystemExit(row)
    if row.get("clocks") != [("下班", "13:06"), ("上班", "14:01"), ("下班", "16:17")]:
        raise SystemExit(row.get("clocks"))
    facts = _facts([
        {"shop": "S1", "name": "Ada", "date": "2026-11-02", "roster": "07:45-17:15",
         "late_mins": 0, "early_mins": 0, "ot_hours": 0, "wrong_site": 0},
    ])
    summary, _days = merge_days(facts, {"__names__": {"Ada"}, ("Ada", "2026-11-02"): row})
    person = summary["Ada"]
    if "2/11上班" not in person["missing_dates"]:
        raise SystemExit(person["missing_dates"])
    if person["early_dates"] != "2/11 58分鐘":
        raise SystemExit(person["early_dates"])
    if person["late_mins"]:
        raise SystemExit(person["late_mins"])
    shown = _days.iloc[0]
    if int(shown["DAKA count"]) != 3 or not str(shown["DAKA clocks"]).startswith("下班 13:06"):
        raise SystemExit(shown.to_dict())


def test_lunch_pair_is_not_clock_out():
    from payroll.attendance.daka import load_daka
    from payroll.core.settings import shops

    codes = [code for _label, code in shops() if code]
    first, second = codes[0], codes[1]
    folder = Path(__file__).resolve().parents[1] / "_tmp" / "daka_punches"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "daka.csv"
    path.write_text(
        "姓名,日期,上班,上班位置,下班,下班位置,上班,上班位置,下班,下班位置\n"
        f"Ada,2026/10/18,12:32,11 {first} -2,16:00,11 {first} -2,16:30,11 {first} -2,21:47,2 {second} -1\n",
        encoding="utf-8-sig",
    )
    punches = load_daka(path)
    row = punches[("Ada", "2026-10-18")]
    if row["in"] != "12:32" or row["out"] != "21:47":
        raise SystemExit(f"lunch pair was used as the clock times: {row}")
    if row["in_code"] != first or row["out_code"] != second:
        raise SystemExit(f"both places should be kept: {row}")
    if row["out"] == "16:00":
        raise SystemExit("lunch clock-out was treated as leaving")


def test_a_half_written_attendance_file_is_skipped():
    import os
    from payroll.core.config import parse_month, scratch_dir
    from payroll.staff.carry import _attendance
    from app.views.names import _days

    home = scratch_dir("bad-days")
    saved = os.environ.get("PAYROLL_HOME")
    os.environ["PAYROLL_HOME"] = str(home)
    os.environ["GRAINHR_DATA"] = str(home / "grainhr.db")
    try:
        info = parse_month("2026-12")
        info["system"].mkdir(parents=True)
        (info["system"] / "days.xlsx").write_bytes(b"not a workbook" * 20)
        if _days(info) is not None:
            raise SystemExit("a bad attendance file should be skipped")
        if _attendance(info) != ({}, {}):
            raise SystemExit("leave should continue when the attendance file is not ready")
    finally:
        if saved is None:
            os.environ.pop("PAYROLL_HOME", None)
        else:
            os.environ["PAYROLL_HOME"] = saved
        os.environ.pop("GRAINHR_DATA", None)


def test_split_shop_uses_morning_and_afternoon():
    date = "2026-10-18"
    facts = _facts([
        {"shop": "S2_Shop", "name": "Ada", "date": date, "roster": "09:00-13:00", "wrong_site": 0},
        {"shop": "S1_Shop", "name": "Ada", "date": date, "roster": "14:00-18:00", "wrong_site": 0},
    ])
    punch = {
        "in": "9:12", "out": "17:40", "place": "1 S2", "code": "S2",
        "in_place": "1 S2", "out_place": "2 S1", "in_code": "S2", "out_code": "S1",
    }
    punches = {"__names__": {"Ada"}, ( "Ada", date): punch}
    summary, days = merge_days(facts, punches)
    row = days.iloc[0]
    if int(row["Late"]) != 12 or int(row["Early"]) != 20:
        raise SystemExit(f"split times: {row.to_dict()}")
    if "轉店" not in str(row["Status"]) or "異地" in str(row["Status"]):
        raise SystemExit(f"matched shops should be 轉店: {row['Status']}")
    if summary["Ada"]["wrong_days"] or summary["Ada"]["two_shift_dates"]:
        raise SystemExit(f"a matched move was treated as a problem: {summary['Ada']}")
    if "S2" not in str(row["DAKA place"]) or "S1" not in str(row["DAKA place"]):
        raise SystemExit(f"both locations should show: {row['DAKA place']}")
    punch["out_code"] = "S9"
    punch["out_place"] = "9 S9"
    summary, days = merge_days(facts, punches)
    row = days.iloc[0]
    if "轉店" in str(row["Status"]) or "18/10" not in summary["Ada"]["wrong_dates"]:
        raise SystemExit(f"the unmatched leg should be 異地: {row['Status']} {summary['Ada']['wrong_dates']}")
    if int(row["Late"]) != 12:
        raise SystemExit(f"late should still use the morning start: {row.to_dict()}")


def test_second_company_is_separate_from_the_central_kitchen():
    from payroll.attendance.days import shop_code
    date = "2026-10-02"
    if shop_code("K1_B2") == shop_code("K1_Make"):
        raise SystemExit("the second company and the kitchen share a shop code")
    facts = _facts([
        {"shop": "K1_B2", "name": "Ada", "date": date, "roster": "09:00-18:00", "wrong_site": 0},
    ])
    punches = {"__names__": {"Ada"}, ( "Ada", date): {
        "in": "09:00", "out": "18:00", "place": "1 K1", "code": "K1",
        "in_place": "1 K1", "out_place": "1 K1", "in_code": "K1", "out_code": "K1",
    }}
    summary, days = merge_days(facts, punches)
    if "異地" in str(days.iloc[0]["Status"]) or summary["Ada"]["wrong_days"]:
        raise SystemExit(f"a paired building was treated as the wrong shop: {days.iloc[0]['Status']}")


def test_worked_hours_follow_the_roster():
    from payroll.attendance.days import half_hour_units, scheduled_hours
    if half_hour_units("7:00", "16:30") != 9.5:
        raise SystemExit(half_hour_units("7:00", "16:30"))
    if scheduled_hours("09:00-17:00", 0, 0) != "8":
        raise SystemExit(scheduled_hours("09:00-17:00", 0, 0))
    if scheduled_hours("07:00-16:30", 0, 0) != "9.5":
        raise SystemExit(scheduled_hours("07:00-16:30", 0, 0))
    if scheduled_hours("09:00-17:00", 0.5, 0) != "8.5":
        raise SystemExit("overtime should be added")
    if scheduled_hours("09:00-17:00", 0, 20) != "7.5":
        raise SystemExit(scheduled_hours("09:00-17:00", 0, 20))
    from payroll.attendance.days import day_hours
    if day_hours("休息", 0, 0, "8:36", "17:03", "休息日有打卡") != "8.5":
        raise SystemExit(day_hours("休息", 0, 0, "8:36", "17:03", "休息日有打卡"))


def test_a_map_link_is_not_a_clock_out():
    from payroll.attendance.attendance import xiaban
    link = '=HYPERLINK("http://www.google.com/maps/place/22.3,114.2", "22.3, 114.2")'
    book = pd.DataFrame([
        {"姓名": "甲", "日期": "2026-11-30", "上班": "09:00", "下班": link, "再下班": "18:05"},
        {"姓名": "乙", "日期": "2026-11-30", "上班": "09:00", "下班": link},
    ])
    found = xiaban(book)
    if found[0] != "18:05" or found[1] != "nan":
        raise SystemExit(found)


def test_two_half_day_shifts_count_as_one_rest_day():
    from payroll.documents.slip_pdf import _count

    facts = pd.DataFrame([
        {"shop": "S1", "name": "Sally", "date": "2026-11-01", "roster": "休假"},
        {"shop": "S1", "name": "Sally", "date": "2026-11-14", "roster": "07:00-11:45"},
        {"shop": "S1", "name": "Sally", "date": "2026-11-27", "roster": "07:00-11:45"},
    ])
    punches = {
        "__names__": {"Sally"},
        ("Sally", "2026-11-14"): {"in": "6:59", "out": "", "place": "", "code": ""},
        ("Sally", "2026-11-27"): {"in": "6:59", "out": "12:46", "place": "", "code": ""},
    }
    summaries, _ = merge_days(facts, punches)
    sally = summaries["Sally"]
    if sally["rest_days"] != 2.0 or sally["rest_dates"] != "1/11、14/11(PM)、27/11(PM)":
        raise SystemExit(sally)
    if _count("1, 14(PM), 27(PM)") != 2:
        raise SystemExit(_count("1, 14(PM), 27(PM)"))


def test_early_leave_after_lunch_pair_is_early_not_missing_clock_out():
    facts = pd.DataFrame([
        {"shop": "S1", "name": "Eudora", "date": "2026-11-15", "roster": "08:45-18:15"},
        {"shop": "S1", "name": "Eudora", "date": "2026-11-16", "roster": "08:45-18:15"},
    ])
    punches = {
        "__names__": {"Eudora"},
        ("Eudora", "2026-11-15"): {
            "in": "8:42", "out": "16:49", "place": "", "code": "",
            "clocks": [("上班", "8:42"), ("下班", "13:06"), ("上班", "14:05"), ("下班", "16:49")],
        },
        ("Eudora", "2026-11-16"): {
            "in": "8:42", "out": "13:06", "place": "", "code": "",
            "clocks": [("上班", "8:42"), ("下班", "13:06")],
        },
    }
    summaries, _ = merge_days(facts, punches)
    eu = summaries["Eudora"]
    if eu["early_text"] != "15/11 86分鐘" or eu["cctv_out_dates"] != "16/11 下班 13:06":
        raise SystemExit(eu)

    # Wrong button labels (3x 上班 + 1x 下班 = 4 distinct punches) must still count as real early leave, not 下班缺卡
    wrong_lbl = pd.DataFrame([
        {"shop": "3F_Bread", "name": "阿雲 (PT)", "date": "2026-12-08", "roster": "8:00-17:00"},
    ])
    wrong_p = {
        "__names__": {"阿雲 (PT)"},
        ("阿雲 (PT)", "2026-12-08"): {
            "in": "7:47", "out": "15:32", "place": "", "code": "",
            "clocks": [("上班", "7:47"), ("上班", "12:28"), ("上班", "13:21"), ("下班", "15:32")],
        },
    }
    s2, ev2 = merge_days(wrong_lbl, wrong_p)
    row2 = ev2.iloc[0]
    if int(row2["Early"]) != 88 or "缺卡" in str(row2["Status"]):
        raise SystemExit(f"4 distinct punches with wrong labels should be early leave, got: {row2.to_dict()}")
    from payroll.attendance.days import day_hours
    hrs2 = day_hours(row2["Roster cell"], row2["OT"], row2["Early"], row2["DAKA in"], row2["DAKA out"], row2["Status"])
    if hrs2 != "7.5":
        raise SystemExit(f"expected 7.5 hours, got {hrs2!r}")


def test_cross_shop_alias_folds_nickname_into_home_roster():
    import os
    from payroll.core.config import scratch_dir
    from payroll.core.settings import load

    tmp = scratch_dir("cross-shop-alias")
    toml_path = tmp / "company.toml"
    toml_path.write_text('[name_aliases]\n"Zoe" = "陳大文 Zoe"\n', encoding="utf-8")
    old_company = os.environ.get("PAYROLL_COMPANY")
    os.environ["PAYROLL_COMPANY"] = str(toml_path)
    load.cache_clear()
    try:
        # 1. Home shop has marker "S2", visiting shop uses nickname "Zoe" (even with blanked roster + roster_shown)
        facts = pd.DataFrame([
            {"shop": "S1_Shop", "name": "陳大文 Zoe", "date": "2026-12-01", "roster": "S2", "roster_shown": "S2"},
            {"shop": "S2_Shop", "name": "Zoe", "date": "2026-12-01", "roster": "", "roster_shown": "11:15-20:45"},
        ])
        punches = {
            "__names__": {"陳大文 Zoe"},
            ("陳大文 Zoe", "2026-12-01"): {
                "in": "11:02", "out": "20:45", "place": "2 S2", "code": "S2",
                "in_place": "2 S2", "out_place": "2 S2", "in_code": "S2", "out_code": "S2",
                "clocks": [("上班", "11:02"), ("下班", "13:54"), ("上班", "14:52"), ("下班", "20:45")],
            },
        }
        summaries, ev = merge_days(facts, punches)
        if "Zoe" in summaries or "陳大文 Zoe" not in summaries:
            raise SystemExit(f"Zoe should fold into 陳大文 Zoe: {list(summaries)}")
        row = ev.iloc[0]
        if row["Status"] != "正常" or row["Chosen shop"] != "S2_Shop":
            raise SystemExit(f"expected 正常 at S2_Shop, got: {row.to_dict()}")

        # 2. Single-day / single-person frame (today.py): nickname alone still folds to DAKA name
        solo = pd.DataFrame([
            {"shop": "S2_Shop", "name": "Zoe", "date": "2026-12-02", "roster": "11:15-20:45"},
        ])
        punches[("陳大文 Zoe", "2026-12-02")] = {
            "in": "11:05", "out": "20:45", "place": "2 S2", "code": "S2",
            "in_place": "2 S2", "out_place": "2 S2", "in_code": "S2", "out_code": "S2",
            "clocks": [("上班", "11:05"), ("下班", "20:45")],
        }
        s_solo, ev_solo = merge_days(solo, punches)
        if list(s_solo) != ["陳大文 Zoe"] or ev_solo.iloc[0]["Status"] != "正常":
            raise SystemExit(f"single-row nickname should fold onto DAKA name: {ev_solo.to_dict('records')}")
    finally:
        if old_company is None:
            os.environ.pop("PAYROLL_COMPANY", None)
        else:
            os.environ["PAYROLL_COMPANY"] = old_company
        load.cache_clear()


def test_cross_shop_midday_transfer_and_future_shift_not_flagged():
    from datetime import date, timedelta
    from payroll.attendance.days import problem_lines

    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    facts = _facts([
        # Scheduled at S1_Shop, clocked in at S2 and clocked out at S1 (mid-day shop transfer)
        {"shop": "S1_Shop", "name": "Ada", "date": "2026-11-02", "roster": "07:00-16:30", "wrong_site": 1},
        # Scheduled at S1_Shop, BOTH punches at S2 (genuinely wrong site)
        {"shop": "S1_Shop", "name": "Ada", "date": "2026-11-03", "roster": "07:00-16:30", "wrong_site": 1},
        # Future scheduled shift at S2_Shop must NOT trigger 出現在多於一份更表
        {"shop": "S2_Shop", "name": "Ada", "date": tomorrow, "roster": "07:00-16:30", "wrong_site": 0},
    ])
    punches = {
        "__names__": {"Ada"},
        ("Ada", "2026-11-02"): {
            "in": "06:52", "out": "16:30", "place": "2 S2", "code": "S2",
            "in_place": "2 S2", "out_place": "1 S1", "in_code": "S2", "out_code": "S1",
        },
        ("Ada", "2026-11-03"): {
            "in": "06:52", "out": "16:30", "place": "2 S2", "code": "S2",
            "in_place": "2 S2", "out_place": "2 S2", "in_code": "S2", "out_code": "S2",
        },
    }
    summaries, ev = merge_days(facts, punches)
    ada = summaries["Ada"]
    r2 = ev[ev["Date"] == "2026-11-02"].iloc[0]
    r3 = ev[ev["Date"] == "2026-11-03"].iloc[0]
    if "異地" in str(r2["Status"]):
        raise SystemExit(f"mid-day transfer ending at scheduled shop should not be 異地: {r2.to_dict()}")
    if "異地" not in str(r3["Status"]):
        raise SystemExit(f"both punches at wrong shop should still be 異地: {r3.to_dict()}")
    probs = problem_lines(ada)
    if any("多於一份更表" in line for line in probs):
        raise SystemExit(f"future cross-shop shift should not flag roster_only: {probs}")


def test_half_day_leave_with_punch_counts_as_half_day_leave():
    facts = pd.DataFrame([
        {"shop": "S1", "name": "Ada", "date": "2026-11-17", "roster": "病假 (PM)"},
        {"shop": "S1", "name": "Ada", "date": "2026-11-18", "roster": "病假"},
    ])
    punches = {
        "__names__": {"Ada"},
        ("Ada", "2026-11-17"): {"in": "7:49", "out": "", "place": "", "code": ""},
    }
    summaries, days = merge_days(facts, punches)
    ada = summaries["Ada"]
    if ada["sick_days"] != 1.5 or ada["sick_dates"] != "17/11(PM)、18/11":
        raise SystemExit(ada)
    if ada["day_off_dates"]:
        raise SystemExit(f"half-day leave should not be day_off: {ada}")
    row = days[days["Date"] == "2026-11-17"].iloc[0]
    if row["Leave kind"] != "sick" or row["Status"] != "病假(PM)":
        raise SystemExit(row.to_dict())


def test_single_cell_multileg_split_shift_has_zero_fake_ot():
    """A single-cell split shift like '07:00-11:30 / S2 11:30-16:30' ends at 16:30 (0h OT, not 5h OT) and is NOT half-day rest."""
    from payroll.attendance.days import scheduled_hours

    facts = _facts([
        {"shop": "S1_Bread", "name": "BakerA", "date": "2026-12-28", "roster": "07:00-11:30 / S2 11:30-16:30", "wrong_site": 0},
        {"shop": "S1_Bread", "name": "BakerB", "date": "2026-12-29", "roster": "07:00-11:30/S2-16:30", "wrong_site": 0},
        {"shop": "S1_Shop", "name": "ClerkC", "date": "2026-12-31", "roster": "11:15-14:00 / S2 14:00-15:30 / S1 15:30-20:45", "wrong_site": 0},
    ])
    punches = {
        "__names__": {"BakerA", "BakerB", "ClerkC"},
        ("BakerA", "2026-12-28"): {"in": "6:51", "out": "16:30", "place": "1 S1", "code": "S1", "in_code": "S1", "out_code": "S2"},
        ("BakerB", "2026-12-29"): {"in": "6:55", "out": "17:05", "place": "1 S1", "code": "S1", "in_code": "S1", "out_code": "S2"},
        ("ClerkC", "2026-12-31"): {"in": "11:10", "out": "20:47", "place": "1 S1", "code": "S1", "in_code": "S1", "out_code": "S1"},
    }
    summaries, days = merge_days(facts, punches)
    row_a = days[days["Name"] == "BakerA"].iloc[0]
    row_b = days[days["Name"] == "BakerB"].iloc[0]
    row_c = days[days["Name"] == "ClerkC"].iloc[0]
    if float(row_a["OT"]) != 0.0 or summaries["BakerA"]["rest_days"] != 0:
        raise SystemExit(f"BakerA split shift got fake OT or half-day rest: {row_a.to_dict()} {summaries['BakerA']}")
    if float(row_b["OT"]) != 0.5 or summaries["BakerB"]["rest_days"] != 0:
        raise SystemExit(f"BakerB split shift should have 0.5h OT (17:05 vs 16:30): {row_b.to_dict()}")
    if float(row_c["OT"]) != 0.0 or summaries["ClerkC"]["rest_days"] != 0:
        raise SystemExit(f"ClerkC 3-leg split shift got fake OT: {row_c.to_dict()}")
    if scheduled_hours("07:00-11:30/S2-16:30", 0, 0) != "9.5":
        raise SystemExit(f"Short split notation scheduled_hours wrong: {scheduled_hours('07:00-11:30/S2-16:30', 0, 0)}")


def test_early_start_full_shift_swap_not_charged_as_early_leave():
    """Swapping to an earlier full shift (e.g. 11:45-21:15 worked as 07:46-17:48) must NOT be charged as early leave,
    while genuine early leave (07:43-15:18 on 07:45-17:15) is still caught."""
    facts = _facts([
        {"shop": "S1_Shop", "name": "SwapClerk", "date": "2026-12-23", "roster": "11:45-21:15", "wrong_site": 0},
        {"shop": "S2_Bread", "name": "SwapBaker", "date": "2026-12-15", "roster": "07:00-16:30", "wrong_site": 0},
        {"shop": "S1_Shop", "name": "RealEarly", "date": "2026-12-02", "roster": "07:45-17:15", "wrong_site": 0},
    ])
    punches = {
        "__names__": {"SwapClerk", "SwapBaker", "RealEarly"},
        ("SwapClerk", "2026-12-23"): {
            "in": "7:46", "out": "17:48", "place": "1 S1", "code": "S1", "in_code": "S1", "out_code": "S1",
            "clocks": [("上班", "7:46"), ("下班", "12:13"), ("上班", "13:03"), ("下班", "17:48")],
        },
        ("SwapBaker", "2026-12-15"): {
            "in": "6:15", "out": "16:03", "place": "2 S2", "code": "S2", "in_code": "S2", "out_code": "S2",
            "clocks": [("上班", "6:15"), ("下班", "11:43"), ("上班", "12:19"), ("下班", "16:03")],
        },
        ("RealEarly", "2026-12-02"): {
            "in": "7:43", "out": "15:18", "place": "1 S1", "code": "S1", "in_code": "S1", "out_code": "S1",
            "clocks": [("上班", "7:43"), ("下班", "12:44"), ("上班", "13:39"), ("下班", "15:18")],
        },
    }
    summaries, days = merge_days(facts, punches)
    if summaries["SwapClerk"]["early_mins"] != 0 or summaries["SwapClerk"]["cctv_out_dates"]:
        raise SystemExit(f"Full swapped shift was falsely flagged early: {summaries['SwapClerk']}")
    if summaries["SwapBaker"]["early_mins"] != 0:
        raise SystemExit(f"Earlier full baker shift was falsely flagged early: {summaries['SwapBaker']}")
    if summaries["RealEarly"]["early_mins"] != 117:
        raise SystemExit(f"Real early leave must still be caught: {summaries['RealEarly']}")


def test_mainland_worker_has_no_quarterly_bonus_history():
    """Mainland workers (scheme='rent', bonus_ok=False) must have empty bonus_history even in payout month (Dec)."""
    import payroll.pay.pricing as pricing
    from payroll.core.config import parse_month
    from payroll.staff.staff import blank_adjustment

    orig_qh = pricing.quarter_history
    pricing.quarter_history = lambda info, staff_id, employee_no: [(10, 0), (11, 0)]
    try:
        info = parse_month("2026-12")
        person = pd.Series({
            "employee_no": "M001", "staff_id": "243-50", "slip_name": "測試外勞", "roster_name": "測試外勞",
            "basic_salary": 15000, "scheme": "rent", "water": 0, "electricity": 0, "bonus_eligible": 0,
            "rest_days_month": 4, "allowance_desc": "", "allowance_amount": 0, "allowance_section": "",
            "allowance_note": "",
        })
        record = pd.Series({
            "employee_no": "M001", "name_zh": "測試外勞", "name_en": "Mainland Worker", "sheet": "內地勞工",
            "department": "S1", "position": "店員", "active": True, "part_time": False,
            "join_date": "2024-01-01", "leave_date": "",
        })
        adj = pd.Series(blank_adjustment(person))
        row, _ = pricing.price_person(
            info, "bg", person, {"M001": record}, pd.DataFrame(), {"243-50": adj},
            {}, 31, set(), set(), set(), set(),
        )
        if row["bonus_ok"] is not False or row["bonus_history"] != "":
            raise SystemExit(f"Mainland worker must have blank bonus_history, got: {row['bonus_ok']!r}, {row['bonus_history']!r}")
    finally:
        pricing.quarter_history = orig_qh


def main():
    test_early_start_full_shift_swap_not_charged_as_early_leave()
    test_mainland_worker_has_no_quarterly_bonus_history()
    test_single_cell_multileg_split_shift_has_zero_fake_ot()
    test_cross_shop_alias_folds_nickname_into_home_roster()
    test_cross_shop_midday_transfer_and_future_shift_not_flagged()
    test_half_day_leave_with_punch_counts_as_half_day_leave()
    test_early_leave_after_lunch_pair_is_early_not_missing_clock_out()
    test_two_half_day_shifts_count_as_one_rest_day()
    test_second_roster_shift_counts()
    test_sick_without_punch_is_leave()
    test_rest_with_punch_is_day_off()
    test_shift_without_punch_is_missing()
    test_a_person_missing_from_daka_keeps_the_shift_and_the_rest_day()
    test_a_shift_for_someone_not_in_daka_is_shown_but_not_counted()
    test_two_shops_are_not_flagged_when_each_day_was_clocked()
    test_a_future_shift_is_not_an_absence()
    test_clock_review_flags_a_missed_clock_in_and_overtime_cover()
    test_rest_without_punch_says_rest()
    test_late_early_and_overtime_columns()
    test_open_shift_counts_late_before_clock_out()
    test_two_shifts_are_flagged()
    test_overtime_pay()
    test_a_missing_morning_clock_in_is_not_the_afternoon_return()
    test_lunch_pair_is_not_clock_out()
    test_split_shop_uses_morning_and_afternoon()
    test_second_company_is_separate_from_the_central_kitchen()
    test_worked_hours_follow_the_roster()
    test_a_map_link_is_not_a_clock_out()
    test_a_half_written_attendance_file_is_skipped()
    print("day checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
