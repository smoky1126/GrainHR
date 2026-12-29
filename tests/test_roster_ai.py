"""Comprehensive tests for Retail AI Smart Roster Scheduling (balances, history, validator, repair loop, UI)."""

from datetime import date
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from payroll.roster.ai_scheduler import (
    apply_ai_schedule,
    build_locked_cells,
    run_retail_ai_schedule,
    submit_roster_ai_job,
    validate_schedule,
    wait_for_roster_ai_job,
)
from payroll.roster.history import (
    _XLSX_CACHE,
    build_staff_profiles,
    compute_retail_balances,
    week_holiday_context,
)
from payroll.roster.io import full_week_dates
from payroll.roster.store import (
    bulk_save_ot_adjustments,
    bulk_upsert_shifts,
    load_ot_adjustments,
    load_shifts,
    load_shop_rules,
    pool_shops,
    save_shop_rule,
    shift_ot_delta,
    shift_polarity,
)


def _vertex_ok(payload_obj):
    return (
        200,
        {
            "candidates": [
                {"content": {"parts": [{"text": json.dumps(payload_obj, ensure_ascii=False)}]}}
            ]
        },
    )


class TestRetailAIRoster(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_db = os.environ.get("GRAINHR_ROSTER_DB")
        self._old_home = os.environ.get("PAYROLL_HOME")
        os.environ["GRAINHR_ROSTER_DB"] = str(Path(self.tmp.name) / "roster.db")
        os.environ["PAYROLL_HOME"] = str(Path(self.tmp.name) / "payroll_home")
        _XLSX_CACHE.clear()

        self.shops = [c for c, _ in pool_shops("retail")]
        self.s1 = self.shops[0]
        self.s2 = self.shops[1] if len(self.shops) > 1 else self.shops[0]

    def tearDown(self):
        if self._old_db is None:
            os.environ.pop("GRAINHR_ROSTER_DB", None)
        else:
            os.environ["GRAINHR_ROSTER_DB"] = self._old_db
        if self._old_home is None:
            os.environ.pop("PAYROLL_HOME", None)
        else:
            os.environ["PAYROLL_HOME"] = self._old_home
        _XLSX_CACHE.clear()
        self.tmp.cleanup()

    def _seed_balances_and_pay_table(self):
        root = Path(os.environ["PAYROLL_HOME"]) / "data"
        (root / "balances").mkdir(parents=True, exist_ok=True)
        # Pay table: R001 local (6 rest), R002 local with prior sick (-1 -> 5 rest), ESL001 mainland (4 rest, ignores sick)
        pd.DataFrame([
            {"employee_no": "R001", "staff_id": "1", "slip_name": "甲一", "scheme": "mpf", "rest_days_month": 8},
            {"employee_no": "R002", "staff_id": "2", "slip_name": "乙二", "scheme": "mpf", "rest_days_month": 8},
            {"employee_no": "ESL001", "staff_id": "3", "slip_name": "丙三", "scheme": "rent", "rest_days_month": 4},
        ]).to_excel(root / "pay_table.xlsx", index=False)

        # Nov 2026 closing file
        pd.DataFrame([
            {"employee_no": "R001", "opening_rest": 2, "had_sick": 0, "opening_ot_hours": 2.5},
            {"employee_no": "R002", "opening_rest": 1, "had_sick": 1, "opening_ot_hours": 0.0},
            {"employee_no": "ESL001", "opening_rest": -1, "had_sick": 1, "opening_ot_hours": 0.5},
        ]).to_excel(root / "balances" / "2026_11_close.xlsx", index=False)

    def _sample_people_and_staff(self):
        people = [
            {
                "employee_no": "R001", "display_name": "甲一", "roster_name": "甲一",
                "pool": "retail", "home_shop": self.s1, "is_pt": False,
            },
            {
                "employee_no": "R002", "display_name": "乙二", "roster_name": "乙二",
                "pool": "retail", "home_shop": self.s1, "is_pt": False,
            },
            {
                "employee_no": "ESL001", "display_name": "丙三", "roster_name": "丙三",
                "pool": "retail", "home_shop": self.s2, "is_pt": False,
            },
            {
                "employee_no": "RPT001", "display_name": "兼職丁", "roster_name": "兼職丁 (PT)",
                "pool": "retail", "home_shop": self.s2, "is_pt": True,
            },
        ]
        staff_df = pd.DataFrame([
            {"employee_no": "R001", "name_zh": "甲一", "join_date": "2024-01-01", "part_time": False},
            {"employee_no": "R002", "name_zh": "乙二", "join_date": "2024-05-01", "part_time": False},
            {"employee_no": "ESL001", "name_zh": "丙三", "join_date": "2025-02-01", "part_time": False},
            {"employee_no": "RPT001", "name_zh": "兼職丁", "join_date": "2025-06-01", "part_time": True},
        ])
        return people, staff_df

    def test_shift_polarity_and_ot_delta_override(self):
        self.assertEqual(shift_polarity("07:45-17:15"), "AM")
        self.assertEqual(shift_polarity("12:00-21:45"), "PM")
        self.assertEqual(shift_polarity("08:30-21:15"), "LONG")
        self.assertEqual(shift_polarity("09:15-20:45"), "LONG")
        self.assertEqual(shift_polarity("休假"), "")

        rules = {
            self.s1: {
                "ot_delta_overrides": {"12:00-21:45": 0.0},
            }
        }
        # Extra 15m lunch override -> 0.0h OT (not +0.25h)
        self.assertEqual(shift_ot_delta("12:00-21:45", shop_code=self.s1, rules_by_shop=rules), 0.0)
        # Normal Sat overwork, Sun comp, WC full-day, TKS FT long
        self.assertEqual(shift_ot_delta("08:15-20:00", shop_code=self.s1, rules_by_shop=rules), 2.25)
        self.assertEqual(shift_ot_delta("09:45-17:00", shop_code=self.s1, rules_by_shop=rules), -2.25)
        self.assertEqual(shift_ot_delta("09:15-20:45", shop_code=self.s1, rules_by_shop=rules), 2.0)
        self.assertEqual(shift_ot_delta("08:30-21:15", shop_code=self.s1, rules_by_shop=rules), 3.25)
        # Half-day shifts (< 6.0h, e.g. half-day leave) are 0.0h OT (not negative debt)
        self.assertEqual(shift_ot_delta("07:45-12:00", shop_code=self.s1, rules_by_shop=rules), 0.0)

    def test_pt_suffix_matching_and_split_shift_merging_from_daily_facts(self):
        from payroll.roster.history import load_historical_shifts

        people = [
            {
                "employee_no": "R001", "name_zh": "甲一", "name_en": "ALPHA", "roster_hint": "",
                "display_name": "甲一", "roster_name": "甲一", "pool": "retail", "home_shop": self.s1, "is_pt": False,
            },
            {
                "employee_no": "RPT099", "name_zh": "兼職戊", "name_en": "TAYLOR", "roster_hint": "Taylor",
                "display_name": "兼職戊 (Taylor)", "roster_name": "兼職戊 (PT)", "pool": "retail", "home_shop": self.s2, "is_pt": True,
            },
        ]
        mdir = Path(os.environ["PAYROLL_HOME"]) / "months" / "2026_12" / "_system"
        mdir.mkdir(parents=True, exist_ok=True)
        pd.DataFrame([
            # Two rows on same day for R001 across two shops -> must merge into 12.5h split shift (+3.0h OT)
            {"date": "2026-12-19", "name": "甲一", "shop": self.s1, "roster": "08:45-16:15"},
            {"date": "2026-12-19", "name": "甲一", "shop": self.s2, "roster": "16:15-21:15"},
            # PT row written as "Taylor (PT)" -> must match RPT099 via roster_hint
            {"date": "2026-12-18", "name": "Taylor (PT)", "shop": self.s2, "roster": "08:30-21:15"},
        ]).to_excel(mdir / "daily_facts.xlsx", index=False)

        hist = load_historical_shifts(people, pool="retail", up_to_date=date(2026, 12, 27))
        self.assertIn(("RPT099", "2026-12-18"), hist)
        merged = hist[("R001", "2026-12-19")]
        self.assertEqual(merged["shift_text"], "08:45-16:15")
        self.assertEqual(merged["split_shop"], self.s2)
        self.assertEqual(merged["split_end"], "21:15")
        self.assertEqual(
            shift_ot_delta(merged["shift_text"], shop_code=merged["shop_code"], split_end=merged["split_end"]),
            3.0,
        )

    def test_rules_and_ot_adjustments_round_trip(self):
        saved = save_shop_rule(
            "retail",
            self.s1,
            {
                "min_weekday": 3,
                "min_sat": 3,
                "min_sun": 3,
                "min_ph": 3,
                "weekday_slots": [{"role": "am", "time": "07:45-17:15"}, {"role": "pm", "time": "12:00-21:45"}],
                "comp_shifts": [{"role": "am", "time": "09:45-17:00"}],
                "ot_delta_overrides": {"12:00-21:45": 0.0},
                "extra_notes": "夜更補15分鐘午膳",
            },
        )
        self.assertEqual(saved["min_weekday"], 3)
        loaded = load_shop_rules("retail", shop_codes=[self.s1])
        self.assertEqual(loaded[self.s1]["source"], "db")
        self.assertEqual(loaded[self.s1]["ot_delta_overrides"]["12:00-21:45"], 0.0)
        self.assertEqual(loaded[self.s1]["extra_notes"], "夜更補15分鐘午膳")

        bulk_save_ot_adjustments([{"employee_no": "R001", "offset_hours": -1.5, "note": "已手動結算"}])
        adj = load_ot_adjustments()
        self.assertEqual(adj["R001"]["offset_hours"], -1.5)
        self.assertEqual(adj["R001"]["note"], "已手動結算")

    def test_exact_system_rest_and_ot_balances_cross_month(self):
        self._seed_balances_and_pay_table()
        people, staff_df = self._sample_people_and_staff()
        save_shop_rule("retail", self.s1, {"ot_delta_overrides": {"12:00-21:45": 0.0}})

        # December shifts prior to week 2026-12-28..2027-01-03
        bulk_upsert_shifts([
            # R001: 3 rest days taken, 1x TW-style 12:00-21:45 (0h OT), 1x +2.0h OT, 1x -1.0h comp -> +1.0h Dec delta
            {"employee_no": "R001", "work_date": "2026-12-02", "roster_name": "甲一", "pool": "retail", "home_shop": self.s1, "shop_code": self.s1, "shift_text": "休假"},
            {"employee_no": "R001", "work_date": "2026-12-09", "roster_name": "甲一", "pool": "retail", "home_shop": self.s1, "shop_code": self.s1, "shift_text": "休假"},
            {"employee_no": "R001", "work_date": "2026-12-16", "roster_name": "甲一", "pool": "retail", "home_shop": self.s1, "shop_code": self.s1, "shift_text": "休假"},
            {"employee_no": "R001", "work_date": "2026-12-18", "roster_name": "甲一", "pool": "retail", "home_shop": self.s1, "shop_code": self.s1, "shift_text": "12:00-21:45"},
            {"employee_no": "R001", "work_date": "2026-12-19", "roster_name": "甲一", "pool": "retail", "home_shop": self.s1, "shop_code": self.s1, "shift_text": "09:15-20:45"},
            {"employee_no": "R001", "work_date": "2026-12-20", "roster_name": "甲一", "pool": "retail", "home_shop": self.s1, "shop_code": self.s1, "shift_text": "07:00-15:30"},
            # R002: 2 rest days taken
            {"employee_no": "R002", "work_date": "2026-12-03", "roster_name": "乙二", "pool": "retail", "home_shop": self.s1, "shop_code": self.s1, "shift_text": "休假"},
            {"employee_no": "R002", "work_date": "2026-12-10", "roster_name": "乙二", "pool": "retail", "home_shop": self.s1, "shop_code": self.s1, "shift_text": "休假"},
            # ESL001: 1 rest day taken
            {"employee_no": "ESL001", "work_date": "2026-12-04", "roster_name": "丙三", "pool": "retail", "home_shop": self.s2, "shop_code": self.s2, "shift_text": "休假"},
        ])

        week = full_week_dates(date(2026, 12, 28))  # Crosses Dec 2026 -> Jan 2027 (Jan 1 PH)
        balances = compute_retail_balances(people, week, staff_df=staff_df)

        # R001: opening(2) + local(6) + Dec PH(2) - taken(3) = 7.0 rest remaining
        self.assertEqual(balances["R001"]["rest_remaining"], 7.0)
        # R001 OT: Nov close(2.5) + Dec(0.0 + 2.0 - 1.0 = +1.0) = 3.5h
        self.assertEqual(balances["R001"]["ot_balance"], 3.5)
        # Cross-month projection includes Jan 2027 (6 + 1 PH = 7)
        self.assertEqual(balances["R001"]["rest_next_month_pool"]["month"], "2027-01")
        self.assertEqual(balances["R001"]["rest_next_month_pool"]["statutory"], 1)

        # R002: opening(1) + local(6 - 1 had_sick = 5) + Dec PH(2) - taken(2) = 6.0
        self.assertEqual(balances["R002"]["rest_entitlement"], 5.0)
        self.assertEqual(balances["R002"]["rest_remaining"], 6.0)

        # ESL001: mainland rent keeps 4 even with had_sick=1! opening(-1) + 4 + Dec PH(2) - taken(1) = 4.0
        self.assertEqual(balances["ESL001"]["rest_entitlement"], 4.0)
        self.assertEqual(balances["ESL001"]["rest_remaining"], 4.0)
        self.assertEqual(balances["ESL001"]["ot_balance"], 0.5)

        # PT has no rest quota / OT bank
        self.assertTrue(balances["RPT001"]["is_pt"])
        self.assertIsNone(balances["RPT001"]["rest_remaining"])

        # Holiday context detects 2027-01-01 as PH (元旦)
        hctx = week_holiday_context(week)
        jan1 = next(d for d in hctx["days"] if d["date"] == "2027-01-01")
        self.assertEqual(jan1["day_type"], "PH")
        self.assertIn("元旦", jan1["label"])

        # Probation new joiner (< 3 months) is NOT entitled to statutory holidays in Dec 2026 or Jan 2027
        from payroll.core.config import parse_month
        from payroll.core.holidays import statutory_holidays_for

        self.assertEqual(statutory_holidays_for(parse_month("2026-12"), "bg", date(2026, 12, 1)), 0)
        self.assertEqual(statutory_holidays_for(parse_month("2027-01"), "bg", date(2026, 12, 1)), 0)
        self.assertEqual(statutory_holidays_for(parse_month("2026-12"), "bg", date(2026, 9, 26)), 1)  # 26/12 only
        self.assertEqual(statutory_holidays_for(parse_month("2026-12"), "bg", date(2026, 9, 25)), 2)  # 25/12 + 26/12
        # Issued months <= 2026-11 stay untouched
        self.assertEqual(statutory_holidays_for(parse_month("2026-10"), "bg", date(2026, 10, 1)), 2)

    def test_validator_catches_continuity_locked_doublebook_and_coverage(self):
        people, staff_df = self._sample_people_and_staff()
        week = full_week_dates(date(2026, 12, 28))
        # Seed Sunday 2026-12-27 PM shift for R001 to verify cross-week Sun PM -> Mon AM continuity flip!
        bulk_upsert_shifts([
            {"employee_no": "R001", "work_date": "2026-12-27", "roster_name": "甲一", "pool": "retail", "home_shop": self.s1, "shop_code": self.s1, "shift_text": "11:45-21:15"},
        ])
        rules = {self.s1: load_shop_rules("retail", shop_codes=[self.s1])[self.s1]}
        profiles = build_staff_profiles(people[:2], week, staff_df=staff_df, rules_by_shop=rules)
        locked = build_locked_cells(
            [{"employee_no": "R002", "work_date": "2026-12-29", "shop_code": self.s1, "shift_text": "年假"}],
            keep_existing_work=True,
        )

        bad_draft = [
            # Cross-week Sun PM -> Mon AM flip (critical! PM -> AM without rest is forbidden)
            {"employee_no": "R001", "work_date": "2026-12-28", "shop_code": self.s1, "shift_text": "07:45-17:15"},
            # Mid-streak AM -> PM on Tue IS allowed (18h turnaround), while double-booking R001 is critical!
            {"employee_no": "R001", "work_date": "2026-12-29", "shop_code": self.s1, "shift_text": "11:45-21:15"},
            # Double booking R001 on 2026-12-29 (critical!)
            {"employee_no": "R001", "work_date": "2026-12-29", "shop_code": self.s1, "shift_text": "08:00-17:30"},
            # Overwriting R002's locked 年假 on 2026-12-29 (critical!)
            {"employee_no": "R002", "work_date": "2026-12-29", "shop_code": self.s1, "shift_text": "07:45-17:15"},
        ]
        val = validate_schedule(bad_draft, week_dates=week, staff_profiles=profiles, locked_cells=locked, shop_rules=rules)
        joined = "\n".join(val["critical"])
        self.assertIn("重複排班", joined)
        self.assertIn("改動了已鎖定班格", joined)
        self.assertIn("夜轉早連更", joined)
        self.assertIn("空店警告", joined)

        # Explicitly verify AM -> PM without rest is ALLOWED (zero continuity violation!)
        am_to_pm = [
            {"employee_no": "R002", "work_date": "2026-12-28", "shop_code": self.s1, "shift_text": "07:45-17:15"},
            {"employee_no": "R002", "work_date": "2026-12-29", "shop_code": self.s1, "shift_text": "年假"},
            {"employee_no": "R002", "work_date": "2026-12-30", "shop_code": self.s1, "shift_text": "07:45-17:15"},
            {"employee_no": "R002", "work_date": "2026-12-31", "shop_code": self.s1, "shift_text": "12:00-21:45"},
        ]
        val_ok = validate_schedule(am_to_pm, week_dates=week, staff_profiles=profiles, locked_cells=locked, shop_rules=rules)
        self.assertFalse(any("連更" in c for c in val_ok["critical"]), f"AM->PM must be allowed, got {val_ok['critical']}")

    def test_end_to_end_hybrid_solver_and_cantonese_note_parser(self):
        self._seed_balances_and_pay_table()
        people, staff_df = self._sample_people_and_staff()
        week = full_week_dates(date(2026, 12, 28))

        # Pre-enter a locked 年假 for R002 on 2026-12-29 + 1 recent shift showing ESL001 has traveled to s1 before
        bulk_upsert_shifts([
            {"employee_no": "R002", "work_date": "2026-12-29", "roster_name": "乙二", "pool": "retail", "home_shop": self.s1, "shop_code": self.s1, "shift_text": "年假"},
            {"employee_no": "ESL001", "work_date": "2026-12-10", "roster_name": "丙三", "pool": "retail", "home_shop": self.s2, "shop_code": self.s1, "shift_text": "08:00-17:30"},
        ])

        rules = {self.s1: load_shop_rules("retail", shop_codes=[self.s1])[self.s1]}
        calls = []

        def fake_hybrid_transport(_url, _token, body):
            calls.append(body)
            sys_txt = (((body.get("systemInstruction") or {}).get("parts") or [{}])[0]).get("text", "")
            if "translate a Hong Kong bakery scheduler" in sys_txt:
                return _vertex_ok({
                    "force_off": [{"employee_no": "ESL001", "work_date": "2026-12-31", "leave": "休假"}],
                    "force_shift": [],
                    "extra_headcount": [],
                    "prefer_extra_off": ["R001"],
                    "notes_parsed_zh": ["丙三 12/31 放假"],
                })
            # Stage 3 AI optimality review: 1 invalid locked-cell tweak (must be blocked!) + score/verdict
            return _vertex_ok({
                "optimality_score": 92,
                "verdict_zh": "整體人手齊全，連更與補鐘安排合理。",
                "strengths_zh": ["每日開關舖人手足夠"],
                "suggestions_zh": ["可留意跨年人流變化"],
                "recommended_tweaks": [
                    {"employee_no": "R002", "work_date": "2026-12-29", "shop_code": self.s1, "shift_text": "08:00-17:30", "reason": "嘗試改鎖定年假"},
                ],
            })

        cfg = {"project": "demo-proj", "location": "global", "model": "gemini-helium", "fallback_model": "gemini-4-hydrogen"}

        # 1. No notes -> Python solver + Stage 3 AI optimality review (1 AI call, 0 critical violations, locked tweak blocked!)
        res_fast = run_retail_ai_schedule(
            week,
            people[:3],
            staff_df=staff_df,
            user_instructions="",
            keep_existing_work=True,
            shop_rules=rules,
            cfg=cfg,
            transport=fake_hybrid_transport,
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(res_fast["critical_violations"], [])
        self.assertEqual(res_fast["ai_review"]["score"], 92)
        self.assertEqual(len(res_fast["ai_review"]["rejected_tweaks"]), 1)

        # 2. With Cantonese notes -> Stage 1 AI note parse + Stage 2 Python solver + Stage 3 AI optimality review (2 AI calls)
        res = run_retail_ai_schedule(
            week,
            people[:3],
            staff_df=staff_df,
            user_instructions="丙三 12/31 唔返，甲一有餘假可多放一日",
            keep_existing_work=True,
            shop_rules=rules,
            cfg=cfg,
            transport=fake_hybrid_transport,
        )
        self.assertEqual(len(calls), 3)
        self.assertEqual(res["critical_violations"], [])
        self.assertIn("gemini-helium", res["model"])
        self.assertIn("丙三 12/31 放假", res["summary_zh"])
        self.assertEqual(res["ai_review"]["score"], 92)

        # Apply to SQLite and verify BOTH pre-locked 年假 and Cantonese-parsed 12/31 休假 persisted!
        written = apply_ai_schedule(res, who="tester")
        self.assertGreater(written, 0)
        stored = load_shifts(week[0].isoformat(), week[-1].isoformat(), pool="retail")
        r002_dec29 = next(s for s in stored if s["employee_no"] == "R002" and s["work_date"] == "2026-12-29")
        esl_dec31 = next(s for s in stored if s["employee_no"] == "ESL001" and s["work_date"] == "2026-12-31")
        self.assertEqual(r002_dec29["shift_text"], "年假")
        self.assertEqual(esl_dec31["shift_text"], "休假")

        # Async background job queue works end-to-end
        tid = submit_roster_ai_job(
            week,
            people[:3],
            staff_df=staff_df,
            shop_rules=rules,
            cfg=cfg,
            transport=fake_hybrid_transport,
        )
        job = wait_for_roster_ai_job(tid, timeout=5.0)
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["result"]["critical_violations"], [])

    def test_strict_half_year_travel_eligibility_and_skip_inactive_pt(self):
        from datetime import timedelta
        from payroll.roster.solver import solve_retail_schedule

        week = full_week_dates(date(2026, 12, 28))
        rules = {
            self.s1: {
                "min_weekday": 1, "min_sat": 1, "min_sun": 1, "min_ph": 1,
                "weekday_slots": [{"role": "am", "time": "08:00-17:30"}],
                "sat_slots": [{"role": "am", "time": "08:00-17:30"}],
                "sun_slots": [{"role": "am", "time": "08:00-17:30"}],
                "ph_slots": [{"role": "am", "time": "08:00-17:30"}],
                "comp_shifts": [], "ot_delta_overrides": {}, "extra_notes": "",
            },
            self.s2: {
                "min_weekday": 2, "min_sat": 2, "min_sun": 2, "min_ph": 2,
                "weekday_slots": [{"role": "am", "time": "08:00-17:30"}, {"role": "pm", "time": "11:45-21:15"}],
                "sat_slots": [{"role": "am", "time": "08:00-17:30"}, {"role": "pm", "time": "11:45-21:15"}],
                "sun_slots": [{"role": "am", "time": "08:00-17:30"}, {"role": "pm", "time": "11:45-21:15"}],
                "ph_slots": [{"role": "am", "time": "08:00-17:30"}, {"role": "pm", "time": "11:45-21:15"}],
                "comp_shifts": [], "ot_delta_overrides": {}, "extra_notes": "",
            },
        }
        # R001 (s1) NEVER travels (cross_shop_history=[]); R002 (s1) DOES travel to s2; RPT999 has 0 recent_work_days (inactive/left)
        profiles = [
            {
                "employee_no": "R001", "display_name": "不調店甲", "roster_name": "不調店甲",
                "is_pt": False, "home_shop": self.s1, "cross_shop_history": [], "recent_work_days": 40,
                "stable_rest_weekdays": ["Tue"], "last_week_polarity": "PM",
                "prev_streak_end": {"last_work_date": "", "last_polarity": "", "consecutive_days": 0},
                "balance": {"rest_remaining": 2.0, "ot_balance": 0.0},
            },
            {
                "employee_no": "R002", "display_name": "可支援乙", "roster_name": "可支援乙",
                "is_pt": False, "home_shop": self.s1, "cross_shop_history": [self.s2], "recent_work_days": 40,
                "stable_rest_weekdays": ["Wed"], "last_week_polarity": "AM",
                "prev_streak_end": {"last_work_date": "", "last_polarity": "", "consecutive_days": 0},
                "balance": {"rest_remaining": 2.0, "ot_balance": 0.0},
            },
            {
                "employee_no": "R003", "display_name": "二店丙", "roster_name": "二店丙",
                "is_pt": False, "home_shop": self.s2, "cross_shop_history": [], "recent_work_days": 40,
                "stable_rest_weekdays": ["Thu"], "last_week_polarity": "PM",
                "prev_streak_end": {"last_work_date": "", "last_polarity": "", "consecutive_days": 0},
                "balance": {"rest_remaining": 2.0, "ot_balance": 0.0},
            },
            {
                "employee_no": "RPT999", "display_name": "已走兼職", "roster_name": "已走兼職 (PT)",
                "is_pt": True, "home_shop": self.s2, "cross_shop_history": [], "recent_work_days": 0,
                "pt_typical_weekdays": ["Mon", "Tue"], "pt_typical_shifts": ["11:45-21:15"], "pt_avg_days_per_week": 0.0,
                "last_week_polarity": "", "prev_streak_end": {"last_work_date": "", "last_polarity": "", "consecutive_days": 0},
                "balance": {"is_pt": True, "rest_remaining": None, "ot_balance": 0.0},
            },
        ]
        res = solve_retail_schedule(
            week_dates=week,
            staff_profiles=profiles,
            locked_cells={},
            shop_rules=rules,
            holiday_ctx=week_holiday_context(week),
        )
        # R001 must NEVER be moved to s2; RPT999 (0 recent shifts) must NEVER be scheduled; R002 covers s2!
        r001_shops = {s["shop_code"] for s in res["shifts"] if s["employee_no"] == "R001"}
        rpt999_shifts = [s for s in res["shifts"] if s["employee_no"] == "RPT999"]
        r002_s2 = [s for s in res["shifts"] if s["employee_no"] == "R002" and s["shop_code"] == self.s2]
        self.assertEqual(r001_shops, {self.s1})
        self.assertEqual(rpt999_shifts, [])
        self.assertGreater(len(r002_s2), 0)

    def test_overstaffed_shop_sends_traveler_to_sub_for_second_rest(self):
        from datetime import timedelta
        from payroll.roster.solver import solve_retail_schedule
        from payroll.roster.store import is_leave_text

        week = full_week_dates(date(2026, 12, 28))
        slots_3 = [
            {"role": "am", "time": "08:15-17:45"},
            {"role": "pm", "time": "11:45-21:15"},
            {"role": "pm", "time": "11:45-21:15"},
        ]
        slots_2 = [
            {"role": "am", "time": "08:45-18:15"},
            {"role": "pm", "time": "11:15-20:45"},
        ]
        rules = {
            self.s1: {
                "min_weekday": 3, "min_sat": 3, "min_sun": 3, "min_ph": 3,
                "weekday_slots": slots_3, "sat_slots": slots_3, "sun_slots": slots_3, "ph_slots": slots_3,
                "comp_shifts": [], "ot_delta_overrides": {}, "extra_notes": "",
            },
            self.s2: {
                "min_weekday": 2, "min_sat": 2, "min_sun": 2, "min_ph": 2,
                "weekday_slots": slots_2, "sat_slots": slots_2, "sun_slots": slots_2, "ph_slots": slots_2,
                "comp_shifts": [], "ot_delta_overrides": {}, "extra_notes": "",
            },
        }
        # s1 has 5 FT (only needs 3!): 1 mainland traveler to s2, 1 local traveler to s2, 2 local non-travelers, 1 newcomer (<1mo)
        # s2 has 2 local FT with generous remaining rest days who should receive 2nd rest days when s1 has weekend surplus!
        profiles = [
            {
                "employee_no": "M01", "display_name": "支援甲", "roster_name": "支援甲",
                "is_pt": False, "home_shop": self.s1, "cross_shop_history": [self.s2], "recent_work_days": 40,
                "stable_rest_weekdays": ["Mon"], "last_week_polarity": "AM",
                "prev_streak_end": {"last_work_date": "", "last_polarity": "", "consecutive_days": 0},
                "balance": {"rest_remaining": 1.0, "ot_balance": 0.0, "scheme": "rent"},
            },
            {
                "employee_no": "L01", "display_name": "支援乙", "roster_name": "支援乙",
                "is_pt": False, "home_shop": self.s1, "cross_shop_history": [self.s2], "recent_work_days": 40,
                "stable_rest_weekdays": ["Tue"], "last_week_polarity": "PM",
                "prev_streak_end": {"last_work_date": "", "last_polarity": "", "consecutive_days": 0},
                "balance": {"rest_remaining": 4.0, "ot_balance": 0.0, "scheme": "mpf"},
            },
            {
                "employee_no": "L02", "display_name": "本地丙", "roster_name": "本地丙",
                "is_pt": False, "home_shop": self.s1, "cross_shop_history": [], "recent_work_days": 40,
                "stable_rest_weekdays": ["Wed"], "last_week_polarity": "AM",
                "prev_streak_end": {"last_work_date": "", "last_polarity": "", "consecutive_days": 0},
                "balance": {"rest_remaining": 4.0, "ot_balance": 0.0, "scheme": "mpf"},
            },
            {
                "employee_no": "L03", "display_name": "本地丁", "roster_name": "本地丁",
                "is_pt": False, "home_shop": self.s1, "cross_shop_history": [], "recent_work_days": 40,
                "stable_rest_weekdays": ["Thu"], "last_week_polarity": "AM",
                "prev_streak_end": {"last_work_date": "", "last_polarity": "", "consecutive_days": 0},
                "balance": {"rest_remaining": 4.0, "ot_balance": 0.0, "scheme": "mpf"},
            },
            {
                "employee_no": "N01", "display_name": "新人戊", "roster_name": "新人戊",
                "is_pt": False, "home_shop": self.s1, "cross_shop_history": [], "recent_work_days": 10,
                "is_recent_newcomer": True, "stable_rest_weekdays": ["Fri"], "last_week_polarity": "AM",
                "prev_streak_end": {"last_work_date": "", "last_polarity": "", "consecutive_days": 0},
                "balance": {"rest_remaining": 3.0, "ot_balance": 0.0, "scheme": "mpf"},
            },
            {
                "employee_no": "S2A", "display_name": "二店甲", "roster_name": "二店甲",
                "is_pt": False, "home_shop": self.s2, "cross_shop_history": [], "recent_work_days": 40,
                "stable_rest_weekdays": ["Mon"], "last_week_polarity": "PM",
                "prev_streak_end": {"last_work_date": "", "last_polarity": "", "consecutive_days": 0},
                "balance": {"rest_remaining": 5.0, "ot_balance": 0.0, "scheme": "mpf"},
            },
            {
                "employee_no": "S2B", "display_name": "二店乙", "roster_name": "二店乙",
                "is_pt": False, "home_shop": self.s2, "cross_shop_history": [], "recent_work_days": 40,
                "stable_rest_weekdays": ["Tue"], "last_week_polarity": "AM",
                "prev_streak_end": {"last_work_date": "", "last_polarity": "", "consecutive_days": 0},
                "balance": {"rest_remaining": 5.0, "ot_balance": 0.0, "scheme": "mpf"},
            },
        ]
        res = solve_retail_schedule(
            week_dates=week,
            staff_profiles=profiles,
            locked_cells={},
            shop_rules=rules,
            holiday_ctx=week_holiday_context(week),
        )
        # s1 must stay cleanly at 3 (zero redundant 4-5 staff pile-ups!), and s2 (2-person shop) stays cleanly at 2!
        for iso in ("2027-01-02", "2027-01-03"):
            s1_cnt = sum(1 for s in res["shifts"] if s["work_date"] == iso and s["shop_code"] == self.s1 and not is_leave_text(s["shift_text"]))
            s2_cnt = sum(1 for s in res["shifts"] if s["work_date"] == iso and s["shop_code"] == self.s2 and not is_leave_text(s["shift_text"]))
            self.assertEqual(s1_cnt, 3, f"{iso} s1 should stay cleanly at 3, got {s1_cnt}")
            self.assertEqual(s2_cnt, 2, f"{iso} s2 should stay cleanly at 2, got {s2_cnt}")
        # Newcomer N01 stays at 1 rest day; s1 travelers sub at s2 so s2 local staff clear their rest balance (>= 4 rest days)!
        n01_rests = sum(1 for s in res["shifts"] if s["employee_no"] == "N01" and is_leave_text(s["shift_text"]))
        s2_rests = sum(1 for s in res["shifts"] if s["employee_no"] in {"S2A", "S2B"} and is_leave_text(s["shift_text"]))
        self.assertEqual(n01_rests, 1)
        self.assertGreaterEqual(s2_rests, 4)

    def test_newcomer_pm_only_and_travel_polarity_and_plan_b(self):
        from datetime import timedelta
        from payroll.roster.solver import solve_retail_schedule
        from payroll.roster.store import is_leave_text, shift_polarity

        week = full_week_dates(date(2026, 12, 28))
        slots_3 = [
            {"role": "am", "time": "08:15-17:45"},
            {"role": "pm", "time": "11:45-21:15"},
            {"role": "pm", "time": "11:45-21:15"},
        ]
        rules = {
            self.s1: {
                "min_weekday": 3, "min_sat": 3, "min_sun": 3, "min_ph": 3,
                "weekday_slots": slots_3, "sat_slots": slots_3, "sun_slots": slots_3, "ph_slots": slots_3,
                "comp_shifts": [], "ot_delta_overrides": {}, "extra_notes": "",
            },
            self.s2: {
                "min_weekday": 3, "min_sat": 3, "min_sun": 3, "min_ph": 3,
                "weekday_slots": slots_3, "sat_slots": slots_3, "sun_slots": slots_3, "ph_slots": slots_3,
                "comp_shifts": [], "ot_delta_overrides": {}, "extra_notes": "",
            },
        }
        # TR1 (s1) only ever did partial PM visits to s2 (NEVER AM at s2!);
        # NEW1 (s1) is a <1mo newcomer trained ONLY on PM (worked PM last week -> must NOT rotate to AM!).
        profiles = [
            {
                "employee_no": "TR1", "display_name": "半日支援甲", "roster_name": "半日支援甲",
                "is_pt": False, "home_shop": self.s1, "cross_shop_history": [self.s2],
                "cross_shop_patterns": {
                    self.s2: {"recent_count": 3, "full_count": 1, "split_count": 2, "allowed_polarities": ["PM"], "prefer_partial": True, "typical_splits": []},
                },
                "recent_work_days": 40, "stable_rest_weekdays": ["Mon"], "last_week_polarity": "PM",
                "prev_streak_end": {"last_work_date": "", "last_polarity": "", "consecutive_days": 0},
                "balance": {"rest_remaining": 4.0, "ot_balance": 0.0, "scheme": "mpf"},
            },
            {
                "employee_no": "VET1", "display_name": "舊人乙", "roster_name": "舊人乙",
                "is_pt": False, "home_shop": self.s1, "cross_shop_history": [],
                "recent_work_days": 40, "stable_rest_weekdays": ["Tue"], "last_week_polarity": "AM",
                "prev_streak_end": {"last_work_date": "", "last_polarity": "", "consecutive_days": 0},
                "balance": {"rest_remaining": 4.0, "ot_balance": 0.0, "scheme": "mpf"},
            },
            {
                "employee_no": "VET2", "display_name": "舊人丙", "roster_name": "舊人丙",
                "is_pt": False, "home_shop": self.s1, "cross_shop_history": [],
                "recent_work_days": 40, "stable_rest_weekdays": ["Wed"], "last_week_polarity": "AM",
                "prev_streak_end": {"last_work_date": "", "last_polarity": "", "consecutive_days": 0},
                "balance": {"rest_remaining": 4.0, "ot_balance": 0.0, "scheme": "mpf"},
            },
            {
                "employee_no": "NEW1", "display_name": "夜更新人丁", "roster_name": "夜更新人丁",
                "is_pt": False, "home_shop": self.s1, "cross_shop_history": [],
                "is_recent_newcomer": True, "trained_polarities": ["PM"],
                "recent_work_days": 8, "stable_rest_weekdays": ["Thu"], "last_week_polarity": "PM",
                "prev_streak_end": {"last_work_date": "", "last_polarity": "", "consecutive_days": 0},
                "balance": {"rest_remaining": 2.0, "ot_balance": 0.0, "scheme": "mpf"},
            },
            {
                "employee_no": "S2V1", "display_name": "二店甲", "roster_name": "二店甲",
                "is_pt": False, "home_shop": self.s2, "cross_shop_history": [],
                "recent_work_days": 40, "stable_rest_weekdays": ["Mon"], "last_week_polarity": "PM",
                "prev_streak_end": {"last_work_date": "", "last_polarity": "", "consecutive_days": 0},
                "balance": {"rest_remaining": 5.0, "ot_balance": 0.0, "scheme": "mpf"},
            },
            {
                "employee_no": "S2V2", "display_name": "二店乙", "roster_name": "二店乙",
                "is_pt": False, "home_shop": self.s2, "cross_shop_history": [],
                "recent_work_days": 40, "stable_rest_weekdays": ["Tue"], "last_week_polarity": "AM",
                "prev_streak_end": {"last_work_date": "", "last_polarity": "", "consecutive_days": 0},
                "balance": {"rest_remaining": 5.0, "ot_balance": 0.0, "scheme": "mpf"},
            },
            {
                "employee_no": "S2V3", "display_name": "二店丙", "roster_name": "二店丙",
                "is_pt": False, "home_shop": self.s2, "cross_shop_history": [],
                "recent_work_days": 40, "stable_rest_weekdays": ["Wed"], "last_week_polarity": "AM",
                "prev_streak_end": {"last_work_date": "", "last_polarity": "", "consecutive_days": 0},
                "balance": {"rest_remaining": 5.0, "ot_balance": 0.0, "scheme": "mpf"},
            },
        ]
        res = solve_retail_schedule(
            week_dates=week,
            staff_profiles=profiles,
            locked_cells={},
            shop_rules=rules,
            holiday_ctx=week_holiday_context(week),
        )
        # NEW1 must ONLY ever work PM shifts (never solo AM!)
        new1_pols = {
            shift_polarity(s["shift_text"], s.get("split_end") or "")
            for s in res["shifts"]
            if s["employee_no"] == "NEW1" and not is_leave_text(s["shift_text"])
        }
        self.assertEqual(new1_pols, {"PM"}, f"PM-only newcomer must never get AM shifts, got {new1_pols}")
        # TR1 must NEVER get an AM shift at s2!
        tr1_s2_am = [
            s for s in res["shifts"]
            if s["employee_no"] == "TR1" and s["shop_code"] == self.s2
            and not is_leave_text(s["shift_text"]) and shift_polarity(s["shift_text"]) == "AM"
        ]
        self.assertEqual(tr1_s2_am, [], f"PM-only visitor must never open AM at s2, got {tr1_s2_am}")

        # Auto Plan B: when a staff member joined < 30 days ago, run_retail_ai_schedule automatically builds res["plan_b"]!
        people, staff_df = self._sample_people_and_staff()
        staff_df_new = staff_df.copy()
        staff_df_new.loc[staff_df_new["employee_no"] == "R002", "join_date"] = "2026-12-10"
        auto_res = run_retail_ai_schedule(
            week,
            people[:3],
            staff_df=staff_df_new,
            shop_rules={self.s1: rules[self.s1], self.s2: rules[self.s2]},
            enable_ai_review=False,
        )
        self.assertIsNotNone(auto_res["plan_b"])
        self.assertEqual(auto_res["plan_b"]["excluded_employees"], ["R002"])
        self.assertIn("Plan B", auto_res["plan_b"]["summary_zh"])
        self.assertFalse(any(s["employee_no"] == "R002" for s in auto_res["plan_b"]["shifts"]))

        # Avoid-pair soft rule persistence + solver separation
        from payroll.roster.store import load_avoid_pairs, save_avoid_pairs

        save_avoid_pairs("retail", [("VET1", "VET2")])
        self.assertIn(("VET1", "VET2"), load_avoid_pairs("retail"))
        res_av = solve_retail_schedule(
            week_dates=week,
            staff_profiles=profiles,
            locked_cells={},
            shop_rules=rules,
            holiday_ctx=week_holiday_context(week),
            constraints={"avoid_pairs": [("VET1", "VET2")]},
        )
        # Every day still meets staffing targets (never understaffs for soft rule!)
        for d in week:
            iso = d.isoformat()
            s1_cnt = sum(1 for s in res_av["shifts"] if s["work_date"] == iso and s["shop_code"] == self.s1 and not is_leave_text(s["shift_text"]))
            self.assertGreaterEqual(s1_cnt, 3)

    def test_roster_ui_renders_ai_button_for_hr_and_admin(self):
        from streamlit.testing.v1 import AppTest

        people, staff_df = self._sample_people_and_staff()
        fake_info = {"year": 2026, "month": 12, "key": "2026-12", "month_token": "Dec"}

        def _app():
            import streamlit as st
            from app.views.roster import page_roster

            st.session_state["roster-pool"] = "retail"
            page_roster()

        with (
            patch("app.views.roster.current_role", return_value="hr"),
            patch("app.context._context", return_value=(fake_info, False, {}, staff_df, pd.DataFrame())),
            patch("app.views.roster.active_staff_roster", return_value=people),
            patch("app.views.roster_ai_ui.submit_roster_ai_job", return_value="fake-task-1"),
            patch(
                "app.views.roster_ai_ui.get_roster_ai_job",
                return_value={
                    "id": "fake-task-1",
                    "status": "running",
                    "stage": "正在呼叫 Google Vertex AI (gemini-helium) 編排全 5 店更表…",
                    "started_at": 1.0,
                },
            ),
            patch(
                "app.views.roster.get_roster_ai_job",
                return_value={
                    "id": "fake-task-1",
                    "status": "running",
                    "stage": "正在呼叫 Google Vertex AI (gemini-helium) 編排全 5 店更表…",
                    "started_at": 1.0,
                },
            ),
        ):
            at = AppTest.from_function(_app, default_timeout=15)
            at.run()
            self.assertEqual(len(at.exception), 0, f"Exceptions: {at.exception}")
            ai_btn = next(b for b in at.button if "AI 智能排下星期" in b.label)
            ai_btn.click().run()
            self.assertEqual(len(at.exception), 0, f"Exceptions after open: {at.exception}")
            go_btn = next(b for b in at.button if "開始 AI 智能排班" in b.label)
            go_btn.click().run()
            self.assertEqual(len(at.exception), 0, f"Exceptions after start: {at.exception}")
            # Panel must stay open and show live running status (never vanish!)
            self.assertTrue(any("取消等待" in b.label for b in at.button), f"Buttons after start: {[b.label for b in at.button]}")

    def test_production_solver_4_shop_floors_wc_early_and_seniority(self):
        from datetime import timedelta
        from payroll.roster.ai_scheduler import validate_production_schedule
        from payroll.roster.history import week_holiday_context
        from payroll.roster.solver_production import solve_production_schedule

        week = [date(2026, 12, 28) + timedelta(days=i) for i in range(7)]
        rules = {
            "P1_Bread": {
                "shop_code": "P1_Bread",
                "min_weekday": 3, "min_sat": 3, "min_sun": 3, "min_ph": 3,
                "target_weekday": 3, "target_sat": 3, "target_sun": 3, "target_ph": 3,
                "weekday_slots": [
                    {"role": "early", "time": "06:00-15:30"},
                    {"role": "early", "time": "06:00-15:30"},
                    {"role": "am", "time": "07:00-16:30"},
                ],
                "sat_slots": [{"role": "am", "time": "07:00-16:30"}] * 3,
                "sun_slots": [{"role": "am", "time": "07:00-16:30"}] * 3,
                "ph_slots": [{"role": "am", "time": "07:00-16:30"}] * 3,
                "comp_shifts": [{"role": "am", "time": "07:00-11:30"}],
                "ot_delta_overrides": {},
            },
            "P2_Bread": {
                "shop_code": "P2_Bread",
                "min_weekday": 2, "min_sat": 2, "min_sun": 2, "min_ph": 2,
                "target_weekday": 3, "target_sat": 3, "target_sun": 2, "target_ph": 2,
                "weekday_slots": [{"role": "am", "time": "07:00-16:30"}] * 3,
                "sat_slots": [{"role": "am", "time": "07:00-16:30"}] * 3,
                "sun_slots": [{"role": "am", "time": "07:00-16:30"}] * 2,
                "ph_slots": [{"role": "am", "time": "07:00-16:30"}] * 2,
                "comp_shifts": [],
                "ot_delta_overrides": {},
            },
            "P3_Bread": {
                "shop_code": "P3_Bread",
                "min_weekday": 2, "min_sat": 2, "min_sun": 2, "min_ph": 2,
                "target_weekday": 3, "target_sat": 3, "target_sun": 3, "target_ph": 2,
                "weekday_slots": [{"role": "am", "time": "07:00-16:30"}] * 3,
                "sat_slots": [{"role": "am", "time": "07:00-16:30"}] * 3,
                "sun_slots": [{"role": "am", "time": "07:00-16:30"}] * 3,
                "ph_slots": [{"role": "am", "time": "07:00-16:30"}] * 2,
                "comp_shifts": [],
                "ot_delta_overrides": {},
            },
            "P4_Bread": {
                "shop_code": "P4_Bread",
                "min_weekday": 2, "min_sat": 2, "min_sun": 2, "min_ph": 2,
                "target_weekday": 3, "target_sat": 2, "target_sun": 2, "target_ph": 2,
                "weekday_slots": [{"role": "am", "time": "07:00-16:30"}] * 3,
                "sat_slots": [{"role": "am", "time": "07:00-16:30"}] * 2,
                "sun_slots": [{"role": "am", "time": "07:00-16:30"}] * 2,
                "ph_slots": [{"role": "am", "time": "07:00-16:30"}] * 2,
                "comp_shifts": [],
                "ot_delta_overrides": {},
            },
        }

        def _mk(emp, name, home, *, senior=True, early=False, xshops=None, scheme="mpf", rem=4.0, inactive=""):
            return {
                "employee_no": emp, "display_name": name, "roster_name": name, "is_pt": False,
                "home_shop": home, "cross_shop_history": list(xshops or []), "cross_shop_patterns": {},
                "stable_rest_weekdays": [], "is_senior_baker": senior, "early_0600_capable": early,
                "inactive_reason": inactive, "is_recent_newcomer": False, "leave_date": "",
                "prev_week_fairness_tier": 0, "prev_streak_end": {"consecutive_days": 2, "last_polarity": "AM"},
                "balance": {"scheme": scheme, "rest_remaining": rem, "ot_balance": 0.0},
            }

        profiles = [
            # P1 (anchor 3/day, 3 early-capable)
            _mk("BP01", "EarlyA", "P1_Bread", senior=True, early=True, scheme="rent", rem=4.0),
            _mk("BP02", "EarlyB", "P1_Bread", senior=True, early=True, xshops=["P4_Bread"], scheme="rent", rem=5.0),
            _mk("BP03", "EarlyC", "P1_Bread", senior=True, early=True, xshops=["P4_Bread"], scheme="mpf", rem=4.0),
            _mk("BP04", "SkilledD", "P1_Bread", senior=True, early=False, scheme="mpf", rem=3.0),
            # P2 (3 FT: 2 senior + 1 jr)
            _mk("BP05", "SeniorE", "P2_Bread", senior=True, scheme="mpf", rem=4.0),
            _mk("BP06", "MasterF", "P2_Bread", senior=True, scheme="rent", rem=2.0),
            _mk("BP07", "JuniorG", "P2_Bread", senior=False, scheme="mpf", rem=1.0),
            # P3 (2 Jr FT -> needs floaters when either rests!)
            _mk("BP08", "JuniorH", "P3_Bread", senior=False, scheme="mpf", rem=6.0),
            _mk("BP09", "JuniorI", "P3_Bread", senior=False, scheme="mpf", rem=5.0),
            # P4 (1 anchor + 2 floaters)
            _mk("BP10", "SkilledJ", "P4_Bread", senior=True, scheme="mpf", rem=3.0),
            _mk("BP11", "FloatK", "P4_Bread", senior=True, xshops=["P2_Bread", "P3_Bread", "P1_Bread"], scheme="rent", rem=5.0),
            _mk("BP12", "FloatL", "P4_Bread", senior=True, xshops=["P3_Bread", "P2_Bread"], scheme="rent", rem=4.0),
            # Inactive expired-contract baker -> MUST be auto-skipped!
            _mk("BP99", "ExpiredM", "P1_Bread", senior=True, early=True, scheme="rent", rem=2.0, inactive="約滿待續（合約至 2026-11-28）"),
        ]
        h_ctx = week_holiday_context(week, pool="production")
        solved = solve_production_schedule(
            week_dates=week,
            staff_profiles=profiles,
            locked_cells={},
            shop_rules=rules,
            holiday_ctx=h_ctx,
        )
        # Auto-excluded expired-contract baker must not appear in shifts and must appear in skipped_inactive
        self.assertEqual([x["employee_no"] for x in solved["skipped_inactive"]], ["BP99"])
        self.assertFalse(any(s["employee_no"] == "BP99" for s in solved["shifts"]))

        active_profs = [p for p in profiles if p["employee_no"] != "BP99"]
        val = validate_production_schedule(
            solved["shifts"],
            week_dates=week,
            staff_profiles=active_profs,
            locked_cells={},
            shop_rules=rules,
            holiday_ctx=h_ctx,
        )
        self.assertEqual(val["critical"], [], f"Unexpected critical violations: {val['critical']}")

        # Verify P1 has 3/day all 7 days and 2x 06:00-15:30 on Mon-Thu (non-PH weekdays), 0x 06:00 on Fri(PH)/Sat/Sun
        for d in week:
            iso = d.isoformat()
            cov_p1 = val["daily_coverage"][("P1_Bread", iso)]
            self.assertEqual(cov_p1["count"], 3, f"P1 {iso} count != 3")
            if d.weekday() < 4:  # Mon-Thu non-PH
                self.assertEqual(cov_p1["early"], 2, f"P1 {iso} should have 2x 06:00-15:30")
            else:  # Fri Jan 1 PH, Sat, Sun
                self.assertEqual(cov_p1["early"], 0, f"P1 {iso} should have 0x 06:00 on PH/Sat/Sun")
            for sc in ("P2_Bread", "P3_Bread", "P4_Bread"):
                self.assertGreaterEqual(val["daily_coverage"][(sc, iso)]["count"], 2, f"{sc} {iso} dropped below 2")
            # P2 junior must always be paired with >= 1 senior/skilled baker
            self.assertGreaterEqual(val["daily_coverage"][("P2_Bread", iso)]["senior"], 1)

    def test_production_apply_never_touches_3f_shifts(self):
        from payroll.roster.ai_scheduler import apply_ai_schedule
        from payroll.roster.store import bulk_upsert_shifts, load_shifts

        # Seed existing 3F_Bread manual shift that must stay 100% untouched!
        bulk_upsert_shifts([{
            "employee_no": "SPK01",
            "roster_name": "CentralChef",
            "pool": "production",
            "home_shop": "3F_Bread",
            "work_date": "2026-12-28",
            "shop_code": "3F_Bread",
            "shift_text": "05:30-15:00",
            "note": "",
        }])
        res = {
            "pool": "production",
            "week_start": "2026-12-28",
            "week_end": "2027-01-03",
            "selected_employees": ["BP01"],
            "shifts": [{
                "employee_no": "BP01",
                "roster_name": "ShopBaker",
                "pool": "production",
                "home_shop": "P1_Bread",
                "work_date": "2026-12-28",
                "shop_code": "P1_Bread",
                "shift_text": "06:00-15:30",
                "split_shop": "",
                "split_end": "",
                "note": "",
            }],
        }
        applied = apply_ai_schedule(res)
        self.assertEqual(applied, 1)
        rows = load_shifts("2026-12-28", "2027-01-03", pool="production")
        by_emp = {(r["employee_no"], r["work_date"]): r for r in rows}
        self.assertIn(("SPK01", "2026-12-28"), by_emp)
        self.assertEqual(by_emp[("SPK01", "2026-12-28")]["shift_text"], "05:30-15:00")
        self.assertIn(("BP01", "2026-12-28"), by_emp)
        self.assertEqual(by_emp[("BP01", "2026-12-28")]["shift_text"], "06:00-15:30")

    def test_step_6b_repack_consolidates_scattered_rest_with_unavoidable_teammate_streak(self):
        """A 3-FT shop where one AM opener has an unavoidable 7-day streak should still repack
        a 2-rest colleague's scattered (Mon, Thu) rest into consecutive (Wed, Thu) via Tue AM handoff."""
        from datetime import timedelta
        from payroll.roster.solver import solve_retail_schedule
        from payroll.roster.store import is_leave_text, shift_polarity

        week = [date(2026, 12, 28) + timedelta(days=i) for i in range(7)]
        h_ctx = {
            "days": [
                {"date": d.isoformat(), "day_type": "PH" if d == date(2027, 1, 1) else ("Sat" if d.weekday() == 5 else ("Sun" if d.weekday() == 6 else "Weekday")), "label": ""}
                for d in week
            ]
        }
        rules = {
            "S1_Retail": {
                "min_weekday": 3, "min_sat": 3, "min_sun": 3, "min_ph": 3,
                "weekday_slots": [
                    {"role": "am", "time": "07:45-17:15"},
                    {"role": "long", "time": "08:30-21:15", "prefer_pt": True},
                    {"role": "pm", "time": "11:45-21:15"},
                ],
                "sat_slots": [
                    {"role": "am", "time": "08:30-18:00"},
                    {"role": "pm", "time": "11:45-21:15"},
                    {"role": "pm", "time": "13:00-21:15"},
                ],
                "sun_slots": [
                    {"role": "am", "time": "08:30-18:00"},
                    {"role": "pm", "time": "11:45-21:15"},
                    {"role": "pm", "time": "13:00-21:15"},
                ],
                "ph_slots": [
                    {"role": "am", "time": "08:30-18:00"},
                    {"role": "pm", "time": "11:45-21:15"},
                    {"role": "pm", "time": "13:00-21:15"},
                ],
            }
        }
        profiles = [
            {
                "employee_no": "M1", "roster_name": "Opener", "display_name": "Opener",
                "is_pt": False, "home_shop": "S1_Retail", "cross_shop_history": [],
                "balance": {"scheme": "rent", "rest_remaining": 1.0, "ot_balance": 0.0},
                "prev_streak_end": {"consecutive_days": 6, "last_polarity": "AM"},
                "last_week_polarity": "AM", "trained_polarities": ["AM", "PM"],
            },
            {
                "employee_no": "L2", "roster_name": "LocalTwo", "display_name": "LocalTwo",
                "is_pt": False, "home_shop": "S1_Retail", "cross_shop_history": [],
                "balance": {"scheme": "mpf", "rest_remaining": 2.0, "ot_balance": 0.0},
                "prev_streak_end": {"consecutive_days": 4, "last_polarity": "PM"},
                "last_week_polarity": "PM", "trained_polarities": ["AM", "PM"],
            },
            {
                "employee_no": "L1", "roster_name": "LocalOne", "display_name": "LocalOne",
                "is_pt": False, "home_shop": "S1_Retail", "cross_shop_history": [],
                "balance": {"scheme": "mpf", "rest_remaining": 1.0, "ot_balance": 0.0},
                "prev_streak_end": {"consecutive_days": 1, "last_polarity": "PM"},
                "last_week_polarity": "PM", "trained_polarities": ["AM", "PM"],
            },
            {
                "employee_no": "PT1", "roster_name": "HelperPT", "display_name": "HelperPT",
                "is_pt": True, "home_shop": "S1_Retail", "cross_shop_history": [],
                "balance": {}, "recent_work_days": 4,
            },
        ]
        pt_offers = [
            {"employee_no": "PT1", "work_date": week[i].isoformat(), "shop_code": "S1_Retail", "shift_text": "08:30-21:15"}
            for i in range(4)
        ]
        out = solve_retail_schedule(
            week_dates=week,
            staff_profiles=profiles,
            locked_cells={},
            shop_rules=rules,
            holiday_ctx=h_ctx,
            constraints={"pt_available": pt_offers},
        )
        by_ed = {(s["employee_no"], s["work_date"]): s for s in out["shifts"]}
        l2_rests = [i for i, d in enumerate(week) if is_leave_text(by_ed[("L2", d.isoformat())]["shift_text"])]
        self.assertEqual(len(l2_rests), 2, f"Expected L2 to get 2 rest days, got {l2_rests}")
        self.assertEqual(l2_rests[1] - l2_rests[0], 1, f"Expected L2 rests to be consecutive, got {l2_rests}")
        # Verify zero PM -> AM flips across all 3 FT staff
        for emp, prev_pol in (("M1", "AM"), ("L2", "PM"), ("L1", "PM")):
            cur_pol = prev_pol
            for d in week:
                s = by_ed[(emp, d.isoformat())]
                if is_leave_text(s["shift_text"]):
                    cur_pol = ""
                    continue
                pol = shift_polarity(s["shift_text"])
                if cur_pol == "PM":
                    self.assertNotEqual(pol, "AM", f"PM->AM flip for {emp} on {d}")
                if pol in {"AM", "PM"}:
                    cur_pol = pol

    def test_split_prune_removes_isolated_third_rest_split(self):
        """Step 6b-split-prune should un-split a 12h mid-shift split that only supports an isolated 3rd rest."""
        from datetime import timedelta
        from payroll.roster.solver_helpers import SolverContext
        from payroll.roster.solver_polish import polish_consecutive_rest_and_avoid_pairs
        from payroll.roster.store import is_leave_text

        week = [date(2026, 12, 28) + timedelta(days=i) for i in range(7)]
        h_ctx = {"days": [{"date": d.isoformat(), "day_type": "Weekday", "label": ""} for d in week]}
        rules = {
            "SA_Retail": {
                "min_weekday": 2,
                "weekday_slots": [{"role": "am", "time": "08:15-17:45"}, {"role": "pm", "time": "11:45-21:15"}],
            },
            "SB_Retail": {
                "min_weekday": 2,
                "weekday_slots": [{"role": "am", "time": "07:45-17:15"}, {"role": "pm", "time": "12:00-21:45"}],
            },
        }
        profiles = [
            {"employee_no": "A1", "roster_name": "Traveler", "display_name": "Traveler", "is_pt": False, "home_shop": "SA_Retail", "cross_shop_history": ["SB_Retail"], "balance": {"scheme": "mpf", "rest_remaining": 4.0}, "prev_streak_end": {"consecutive_days": 0}},
            {"employee_no": "A2", "roster_name": "HomeA", "display_name": "HomeA", "is_pt": False, "home_shop": "SA_Retail", "cross_shop_history": [], "balance": {"scheme": "mpf", "rest_remaining": 2.0}, "prev_streak_end": {"consecutive_days": 0}},
            {"employee_no": "B1", "roster_name": "StaffB1", "display_name": "StaffB1", "is_pt": False, "home_shop": "SB_Retail", "cross_shop_history": [], "balance": {"scheme": "mpf", "rest_remaining": 5.0}, "prev_streak_end": {"consecutive_days": 0}},
            {"employee_no": "B2", "roster_name": "StaffB2", "display_name": "StaffB2", "is_pt": False, "home_shop": "SB_Retail", "cross_shop_history": [], "balance": {"scheme": "mpf", "rest_remaining": 2.0}, "prev_streak_end": {"consecutive_days": 0}},
        ]
        ctx = SolverContext(week_dates=week, staff_profiles=profiles, shop_rules=rules, holiday_ctx=h_ctx)
        for i, d in enumerate(week):
            iso = d.isoformat()
            if i == 0:
                ctx.put("A1", iso, "SA_Retail", "休假")
                ctx.put("A2", iso, "SA_Retail", "08:30-21:15")
                ctx.put("B1", iso, "SB_Retail", "12:00-21:45")
                ctx.put("B2", iso, "SB_Retail", "07:45-17:15")
            elif i == 2:
                ctx.put("A1", iso, "SA_Retail", "09:45-15:45", split_shop="SB_Retail", split_end="21:45")
                ctx.put("A2", iso, "SA_Retail", "11:45-21:15")
                ctx.put("B1", iso, "SB_Retail", "休假")
                ctx.put("B2", iso, "SB_Retail", "07:45-17:15")
            elif i in (5, 6):
                ctx.put("A1", iso, "SA_Retail", "08:15-17:45")
                ctx.put("A2", iso, "SA_Retail", "11:45-21:15")
                ctx.put("B1", iso, "SB_Retail", "休假")
                ctx.put("B2", iso, "SB_Retail", "08:30-21:15")
            else:
                ctx.put("A1", iso, "SA_Retail", "08:15-17:45")
                ctx.put("A2", iso, "SA_Retail", "11:45-21:15")
                ctx.put("B1", iso, "SB_Retail", "12:00-21:45")
                ctx.put("B2", iso, "SB_Retail", "07:45-17:15")
        polish_consecutive_rest_and_avoid_pairs(ctx)
        # B1's isolated Wed 3rd rest & A1's 12h split should both be cleanly pruned
        self.assertEqual(ctx.assign[("A1", week[2].isoformat())]["split_shop"], "")
        self.assertFalse(is_leave_text(ctx.assign[("B1", week[2].isoformat())]["shift_text"]))
        b1_rests = [i for i, d in enumerate(week) if is_leave_text(ctx.assign[("B1", d.isoformat())]["shift_text"])]
        self.assertEqual(b1_rests, [5, 6])

    def test_image_modification_rebalance_and_exact_import(self):
        """Uploading a marked-up roster photo should pass inlineData to Gemini Vision and support
        both `rebalance` (lock photo overrides + auto-rebalance) and `exact_image` (direct verbatim import)."""
        from datetime import timedelta
        from io import BytesIO
        from PIL import Image
        from payroll.roster.ai_scheduler import run_retail_ai_schedule
        from payroll.roster.store import bulk_upsert_shifts

        buf = BytesIO()
        Image.new("RGB", (120, 80), color=(255, 250, 240)).save(buf, format="PNG")
        png_bytes = buf.getvalue()

        week = [date(2026, 12, 28) + timedelta(days=i) for i in range(7)]
        sc = self.s1
        rules = {
            sc: {
                "min_weekday": 2, "min_sat": 2, "min_sun": 2, "min_ph": 2,
                "weekday_slots": [{"role": "am", "time": "08:15-17:45"}, {"role": "pm", "time": "11:45-21:15"}],
                "sat_slots": [{"role": "am", "time": "08:15-17:45"}, {"role": "pm", "time": "11:45-21:15"}],
                "sun_slots": [{"role": "am", "time": "08:15-17:45"}, {"role": "pm", "time": "11:45-21:15"}],
                "ph_slots": [{"role": "am", "time": "08:15-17:45"}, {"role": "pm", "time": "11:45-21:15"}],
            }
        }
        people = [
            {"employee_no": "R101", "roster_name": "Alpha", "display_name": "Alpha", "pool": "retail", "home_shop": sc, "is_pt": False},
            {"employee_no": "R102", "roster_name": "Beta", "display_name": "Beta", "pool": "retail", "home_shop": sc, "is_pt": False},
            {"employee_no": "R103", "roster_name": "Gamma", "display_name": "Gamma", "pool": "retail", "home_shop": sc, "is_pt": False},
            {"employee_no": "RPT9", "roster_name": "PartT", "display_name": "PartT", "pool": "retail", "home_shop": sc, "is_pt": True},
        ]
        # Seed existing PT shift that manager crosses out on the photo
        bulk_upsert_shifts([{
            "employee_no": "RPT9",
            "roster_name": "PartT",
            "pool": "retail",
            "home_shop": sc,
            "work_date": week[0].isoformat(),
            "shop_code": sc,
            "shift_text": "12:15-21:45",
            "note": "",
        }])

        seen_parts = []

        def fake_transport_rebalance(_url, _token, body):
            parts = body["contents"][0]["parts"]
            seen_parts.append(parts)
            resp_json = {
                "force_off": [{"employee_no": "R101", "work_date": week[2].isoformat(), "leave": "休假"}],
                "force_shift": [{"employee_no": "R102", "work_date": week[2].isoformat(), "shop_code": sc, "shift_text": "08:15-17:45"}],
                "clear_cells": [{"employee_no": "RPT9", "work_date": week[0].isoformat()}],
                "image_changes_zh": ["Alpha 12-30 改為 休假", "Beta 12-30 改為 早更 08:15-17:45", "刪除 PartT 12-28 兼職更"],
            }
            return 200, {"candidates": [{"content": {"parts": [{"text": json.dumps(resp_json, ensure_ascii=False)}]}, "finishReason": "STOP"}]}

        ref_img = [{"bytes": png_bytes, "filename": "marked_roster.png", "mime_type": "image/png"}]
        res_reb = run_retail_ai_schedule(
            week,
            people,
            reference_images=ref_img,
            image_mode="rebalance",
            keep_existing_work=False,
            selected_shops=[sc],
            shop_rules=rules,
            enable_ai_review=False,
            cfg={"project": "test-proj", "location": "global", "model": "gemini-helium"},
            transport=fake_transport_rebalance,
        )
        # Verify multimodal inlineData image part was actually sent
        self.assertTrue(any("inlineData" in p for p in seen_parts[0]), "Expected inlineData image part in Vertex AI call")
        self.assertEqual(res_reb["image_mode"], "rebalance")
        self.assertEqual(len(res_reb["image_changes_zh"]), 3)
        by_ed = {(s["employee_no"], s["work_date"]): s for s in res_reb["shifts"]}
        self.assertEqual(by_ed[("R101", week[2].isoformat())]["shift_text"], "休假")
        self.assertEqual(by_ed[("R102", week[2].isoformat())]["shift_text"], "08:15-17:45")
        self.assertNotIn(("RPT9", week[0].isoformat()), by_ed)
        self.assertEqual(res_reb["critical_violations"], [])

        # Now verify `exact_image` verbatim import mode
        def fake_transport_exact(_url, _token, _body):
            full = []
            for d in week:
                iso = d.isoformat()
                full.append({"employee_no": "R101", "work_date": iso, "shop_code": sc, "shift_text": "休假" if d == week[1] else "08:15-17:45"})
                full.append({"employee_no": "R102", "work_date": iso, "shop_code": sc, "shift_text": "休假" if d == week[3] else "11:45-21:15"})
                full.append({"employee_no": "R103", "work_date": iso, "shop_code": sc, "shift_text": "休假" if d == week[0] else ("08:15-17:45" if d == week[1] else "11:45-21:15")})
            resp_json = {
                "full_shifts": full,
                "clear_cells": [{"employee_no": "RPT9", "work_date": week[0].isoformat()}],
                "image_changes_zh": ["完整匯入圖片版本（Alpha 週二休假、Beta 週四休假）"],
            }
            return 200, {"candidates": [{"content": {"parts": [{"text": json.dumps(resp_json, ensure_ascii=False)}]}, "finishReason": "STOP"}]}

        res_ex = run_retail_ai_schedule(
            week,
            people,
            reference_images=ref_img,
            image_mode="exact_image",
            selected_shops=[sc],
            shop_rules=rules,
            enable_ai_review=False,
            cfg={"project": "test-proj", "location": "global", "model": "gemini-helium"},
            transport=fake_transport_exact,
        )
        self.assertEqual(res_ex["image_mode"], "exact_image")
        by_ex = {(s["employee_no"], s["work_date"]): s for s in res_ex["shifts"]}
        self.assertEqual(by_ex[("R101", week[1].isoformat())]["shift_text"], "休假")
        self.assertEqual(by_ex[("R102", week[3].isoformat())]["shift_text"], "休假")
        self.assertNotIn(("RPT9", week[0].isoformat()), by_ex)
        self.assertEqual(res_ex["critical_violations"], [])

    def test_exports_include_per_staff_total_hours(self):
        """Per-shop JPEG, all-shops overview JPEG/PDF, Excel col P, and WhatsApp text must all show per-staff total hours."""
        from datetime import timedelta
        from io import BytesIO
        from openpyxl import load_workbook
        from PIL import Image
        from payroll.roster.image import (
            _cell_hours_for_row,
            render_all_shops_overview_jpeg,
            render_all_shops_overview_pdf,
            render_roster_week_jpeg,
        )
        from payroll.roster.io import build_shop_workbook_bytes, format_whatsapp_shop_week

        sc = self.s1
        sc2 = self.s2 if self.s2 != sc else "S2_Retail"
        week = [date(2026, 12, 28) + timedelta(days=i) for i in range(7)]
        people = [
            {"employee_no": "H1", "name_zh": "甲一", "roster_hint": "Amy", "roster_name": "甲一", "display_name": "甲一 (Amy)", "home_shop": sc, "is_pt": False},
            {"employee_no": "H2", "name_zh": "乙二", "roster_hint": "Bob", "roster_name": "乙二", "display_name": "乙二 (Bob)", "home_shop": sc2, "is_pt": False},
        ]
        shifts = [
            {"employee_no": "H1", "roster_name": "甲一", "home_shop": sc, "work_date": week[0].isoformat(), "shop_code": sc, "shift_text": "08:15-17:45", "split_shop": "", "split_end": ""},
            {"employee_no": "H1", "roster_name": "甲一", "home_shop": sc, "work_date": week[1].isoformat(), "shop_code": sc2, "shift_text": "12:15-21:45", "split_shop": "", "split_end": ""},
            {"employee_no": "H1", "roster_name": "甲一", "home_shop": sc, "work_date": week[2].isoformat(), "shop_code": sc, "shift_text": "休假", "split_shop": "", "split_end": ""},
            {"employee_no": "H2", "roster_name": "乙二", "home_shop": sc2, "work_date": week[0].isoformat(), "shop_code": sc2, "shift_text": "09:45-15:45", "split_shop": sc, "split_end": "21:45"},
        ]
        # Verify exact cell-hours logic (home staff counts full 9.5h + 9.5h = 19h; arriving visitor split counts 2nd leg 6h)
        self.assertEqual(_cell_hours_for_row(shifts[0], sc, sc), 9.5)
        self.assertEqual(_cell_hours_for_row(shifts[1], sc, sc), 9.5)
        self.assertEqual(_cell_hours_for_row(shifts[2], sc, sc), 0.0)
        self.assertEqual(_cell_hours_for_row(shifts[3], sc, sc2), 6.0)

        # Render per-shop JPEG (staff-safe: weekly hours ONLY, 1792px wide) + full A4 overview JPEG/PDF (1754px wide, 3 separate cols)
        from payroll.roster.image import _compute_ot_before_after, _compute_rest_after, _format_ot_cell, _format_rest_cell

        fake_balances = {"H1": {"ot_balance": 4.5, "rest_remaining": 3.0}}
        fake_rules = {sc: {"standard_hours": 9.5}, sc2: {"standard_hours": 9.5}}
        valid_isos = {d.isoformat() for d in week}
        ot_pair = _compute_ot_before_after("H1", shifts, valid_isos, fake_balances, fake_rules)
        self.assertEqual(ot_pair, (4.5, 4.5))
        self.assertEqual(_format_ot_cell(ot_pair)[0], "+4.5h")
        self.assertEqual(_format_ot_cell((13.0, 10.0))[0], "+13 -> +10h")
        self.assertEqual(_format_ot_cell((-3.5, -3.5))[0], "-3.5h")
        rest_after = _compute_rest_after("H1", shifts, valid_isos, fake_balances)
        self.assertEqual(rest_after, 2.0)  # 3.0 - 1 rest day on week[2]
        self.assertEqual(_format_rest_cell(rest_after)[0], "2日")

        jpg_shop = render_roster_week_jpeg(people, week, shifts, focus_shop=sc, balances=fake_balances, rules_by_shop=fake_rules)
        with Image.open(BytesIO(jpg_shop)) as im:
            self.assertEqual(im.size[0], 1792)
        jpg_all = render_all_shops_overview_jpeg(people, week, shifts, [sc], balances=fake_balances, rules_by_shop=fake_rules)
        with Image.open(BytesIO(jpg_all)) as im:
            self.assertEqual(im.size[0], 1754)
        pdf_all = render_all_shops_overview_pdf(people, week, shifts, [sc], balances=fake_balances, rules_by_shop=fake_rules)
        self.assertTrue(pdf_all.startswith(b"%PDF-"))

        # Shop WhatsApp text includes weekly total hours ONLY (excludes private OT/holiday balances!)
        wa_txt = format_whatsapp_shop_week(sc, week, shifts, balances=fake_balances, rules_by_shop=fake_rules)
        self.assertIn("本週總時數", wa_txt)
        self.assertIn("甲一：9.5h", wa_txt)
        self.assertNotIn("補鐘", wa_txt)
        self.assertIn("乙二：6h", wa_txt)

        # Excel workbook col P (col 16) carries weekly total hours
        wb_bytes = build_shop_workbook_bytes(
            {"year": 2026, "month": 12, "month_token": "Dec", "sheet": "12月"},
            sc,
            shifts,
            staff_list=people,
        )
        wb = load_workbook(BytesIO(wb_bytes))
        ws = wb["12月"]
        p_vals = [ws.cell(r, 16).value for r in range(1, ws.max_row + 1)]
        self.assertIn("週總時數", p_vals)
        self.assertIn(9.5, p_vals)

    def test_incremental_refine_preserves_untouched_cells_and_history_and_repairs(self):
        """Incremental refinement mode should send current_schedule + previous_rounds to AI,
        patch ONLY targeted cells (no reshuffling), persist history, and auto-repair a critical gap."""
        from datetime import timedelta
        from payroll.roster.ai_scheduler import run_retail_ai_schedule
        from payroll.roster.store import (
            append_week_feedback_history,
            bulk_upsert_shifts,
            clear_week_feedback_history,
            load_week_feedback_history,
        )

        sc = self.s1
        week = [date(2026, 12, 28) + timedelta(days=i) for i in range(7)]
        # Verify production-prefixed note/history keys are never truncated
        hist_key = "production:2026-12-28"
        clear_week_feedback_history(hist_key)
        append_week_feedback_history(hist_key, {"mode": "refine", "note": "第一輪意見", "changes_zh": ["A 改休週三"]})
        hist = load_week_feedback_history(hist_key)
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["round"], 1)
        self.assertEqual(hist[0]["note"], "第一輪意見")

        rules = {
            sc: {
                "min_weekday": 2, "min_sat": 2, "min_sun": 2, "min_ph": 2,
                "weekday_slots": [{"role": "am", "time": "08:15-17:45"}, {"role": "pm", "time": "11:45-21:15"}],
                "sat_slots": [{"role": "am", "time": "08:15-17:45"}, {"role": "pm", "time": "11:45-21:15"}],
                "sun_slots": [{"role": "am", "time": "08:15-17:45"}, {"role": "pm", "time": "11:45-21:15"}],
                "ph_slots": [{"role": "am", "time": "08:15-17:45"}, {"role": "pm", "time": "11:45-21:15"}],
            }
        }
        people = [
            {"employee_no": "R201", "roster_name": "One", "display_name": "One", "pool": "retail", "home_shop": sc, "is_pt": False},
            {"employee_no": "R202", "roster_name": "Two", "display_name": "Two", "pool": "retail", "home_shop": sc, "is_pt": False},
            {"employee_no": "R203", "roster_name": "Three", "display_name": "Three", "pool": "retail", "home_shop": sc, "is_pt": False},
        ]
        # Seed a clean Round-1 schedule in DB
        seed_rows = []
        for idx, d in enumerate(week):
            iso = d.isoformat()
            seed_rows.append({"employee_no": "R201", "roster_name": "One", "pool": "retail", "home_shop": sc, "work_date": iso, "shop_code": sc, "shift_text": "休假" if idx == 0 else "08:15-17:45", "note": "ai"})
            seed_rows.append({"employee_no": "R202", "roster_name": "Two", "pool": "retail", "home_shop": sc, "work_date": iso, "shop_code": sc, "shift_text": "休假" if idx == 1 else ("08:15-17:45" if idx == 0 else "11:45-21:15"), "note": "ai"})
            seed_rows.append({"employee_no": "R203", "roster_name": "Three", "pool": "retail", "home_shop": sc, "work_date": iso, "shop_code": sc, "shift_text": "休假" if idx == 2 else "11:45-21:15", "note": "ai"})
        bulk_upsert_shifts(seed_rows)

        calls = []

        def fake_refine_transport(_url, _token, body):
            payload = json.loads(body["contents"][0]["parts"][0]["text"])
            calls.append(payload)
            if len(calls) == 1:
                # Round 1 response intentionally forgets to cover AM opener on week[3] -> triggers auto-repair!
                resp = {
                    "edits": [
                        {"employee_no": "R201", "work_date": week[3].isoformat(), "shop_code": sc, "shift_text": "休假", "reason_zh": "按主管要求改休假"},
                    ],
                    "changes_summary_zh": ["One 12-31 改休假"],
                    "verdict_zh": "已將 One 週四改休假。",
                }
            else:
                # Auto-repair turn swaps R203 (who rested week[2]!) onto AM opener on week[3]!
                resp = {
                    "edits": [
                        {"employee_no": "R203", "work_date": week[3].isoformat(), "shop_code": sc, "shift_text": "08:15-17:45", "reason_zh": "補開門早更"},
                    ],
                    "changes_summary_zh": ["Three 12-31 頂開門早更 08:15-17:45"],
                    "verdict_zh": "已微調 2 格並自動補齊週四早更，其餘 19 格原樣保留。",
                }
            return 200, {"candidates": [{"content": {"parts": [{"text": json.dumps(resp, ensure_ascii=False)}]}, "finishReason": "STOP"}]}

        res = run_retail_ai_schedule(
            week,
            people,
            user_instructions="One 週四改放假",
            refine_existing=True,
            feedback_history=hist,
            selected_shops=[sc],
            shop_rules=rules,
            enable_ai_review=False,
            cfg={"project": "test-proj", "location": "global", "model": "gemini-helium"},
            transport=fake_refine_transport,
        )
        # Verify previous_rounds + current_schedule were sent, auto-repair ran, and ONLY 2 cells changed!
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["previous_rounds"][0]["note"], "第一輪意見")
        self.assertIn("R201", calls[0]["current_schedule"])
        self.assertTrue(res["refine_mode"])
        self.assertTrue(res["retried"])
        self.assertEqual(res["changed_cell_count"], 2)
        self.assertEqual(res["critical_violations"], [])
        by_ed = {(s["employee_no"], s["work_date"]): s for s in res["shifts"]}
        self.assertEqual(by_ed[("R201", week[3].isoformat())]["shift_text"], "休假")
        self.assertEqual(by_ed[("R203", week[3].isoformat())]["shift_text"], "08:15-17:45")
        # Untouched days (e.g. week[0], week[1], week[5], week[6]) stay 100% identical!
        self.assertEqual(by_ed[("R201", week[0].isoformat())]["shift_text"], "休假")
        self.assertEqual(by_ed[("R202", week[1].isoformat())]["shift_text"], "休假")
        self.assertEqual(by_ed[("R203", week[2].isoformat())]["shift_text"], "休假")

    def test_photo_unclear_items_pause_without_auto_overwriting_db(self):
        """When an uploaded roster photo has unclear handwriting, AI must return unclear_items
        and submit_roster_ai_job must pause (`auto_applied=False`, `pending_confirmation=True`) without overwriting DB."""
        from datetime import timedelta
        from io import BytesIO
        from PIL import Image
        from payroll.roster.ai_scheduler import submit_roster_ai_job, wait_for_roster_ai_job
        from payroll.roster.store import bulk_upsert_shifts, load_shifts

        buf = BytesIO()
        Image.new("RGB", (100, 80), color=(255, 255, 255)).save(buf, format="PNG")
        png_bytes = buf.getvalue()

        sc = self.s1
        week = [date(2026, 12, 28) + timedelta(days=i) for i in range(7)]
        rules = {
            sc: {
                "min_weekday": 2, "min_sat": 2, "min_sun": 2, "min_ph": 2,
                "weekday_slots": [{"role": "am", "time": "08:15-17:45"}, {"role": "pm", "time": "11:45-21:15"}],
                "sat_slots": [{"role": "am", "time": "08:15-17:45"}, {"role": "pm", "time": "11:45-21:15"}],
                "sun_slots": [{"role": "am", "time": "08:15-17:45"}, {"role": "pm", "time": "11:45-21:15"}],
                "ph_slots": [{"role": "am", "time": "08:15-17:45"}, {"role": "pm", "time": "11:45-21:15"}],
            }
        }
        people = [
            {"employee_no": "R301", "roster_name": "Alpha", "display_name": "Alpha", "pool": "retail", "home_shop": sc, "is_pt": False},
            {"employee_no": "R302", "roster_name": "Beta", "display_name": "Beta", "pool": "retail", "home_shop": sc, "is_pt": False},
        ]
        bulk_upsert_shifts([
            {"employee_no": "R301", "roster_name": "Alpha", "pool": "retail", "home_shop": sc, "work_date": week[0].isoformat(), "shop_code": sc, "shift_text": "08:15-17:45", "note": "ai"},
            {"employee_no": "R302", "roster_name": "Beta", "pool": "retail", "home_shop": sc, "work_date": week[0].isoformat(), "shop_code": sc, "shift_text": "11:45-21:15", "note": "ai"},
        ])

        def fake_unclear_transport(_url, _token, _body):
            resp = {
                "edits": [],
                "unclear_items": [
                    {"staff_label": "Alpha", "work_date": week[0].isoformat(), "what_ai_saw": "紅筆字模糊", "question_zh": "請問 Alpha 週一改做休假定係夜更？"}
                ],
                "changes_summary_zh": [],
                "verdict_zh": "圖片有一處手寫模糊，請先確認。",
            }
            return 200, {"candidates": [{"content": {"parts": [{"text": json.dumps(resp, ensure_ascii=False)}]}, "finishReason": "STOP"}]}

        jid = submit_roster_ai_job(
            week,
            people,
            pool="retail",
            reference_images=[{"bytes": png_bytes, "filename": "blurry.png", "mime_type": "image/png"}],
            image_mode="rebalance",
            refine_existing=True,
            selected_shops=[sc],
            shop_rules=rules,
            auto_apply=True,
            cfg={"project": "test-proj", "location": "global", "model": "gemini-helium"},
            transport=fake_unclear_transport,
        )
        info = wait_for_roster_ai_job(jid, timeout=5.0)
        self.assertEqual(info["status"], "done")
        res = info["result"]
        self.assertTrue(res["needs_clarification"])
        self.assertTrue(res["pending_confirmation"])
        self.assertFalse(res["auto_applied"])
        self.assertEqual(len(res["unclear_items"]), 1)
        # DB must remain untouched until user confirms!
        db_rows = load_shifts(week[0].isoformat(), week[0].isoformat(), pool="retail")
        by_e = {r["employee_no"]: r["shift_text"] for r in db_rows}
        self.assertEqual(by_e["R301"], "08:15-17:45")

    def test_boss_photo_override_overpowers_all_rules_and_cannot_be_reverted(self):
        """Manager's explicit photo edits overpower PM->AM, cross-shop history, and repair passes."""
        from datetime import timedelta
        from io import BytesIO
        from PIL import Image
        from payroll.roster.ai_scheduler import run_retail_ai_schedule
        from payroll.roster.store import bulk_upsert_shifts

        buf = BytesIO()
        Image.new("RGB", (80, 60), color=(255, 255, 255)).save(buf, format="PNG")
        png_bytes = buf.getvalue()

        sc1 = self.s1
        sc2 = self.s2 if self.s2 != sc1 else self.s1
        week = [date(2026, 12, 28) + timedelta(days=i) for i in range(7)]
        rules = {
            s: {
                "min_weekday": 1, "min_sat": 1, "min_sun": 1, "min_ph": 1,
                "weekday_slots": [{"role": "am", "time": "08:15-17:45"}, {"role": "pm", "time": "11:45-21:15"}],
                "sat_slots": [{"role": "am", "time": "08:15-17:45"}, {"role": "pm", "time": "11:45-21:15"}],
                "sun_slots": [{"role": "am", "time": "08:15-17:45"}, {"role": "pm", "time": "11:45-21:15"}],
                "ph_slots": [{"role": "am", "time": "08:15-17:45"}, {"role": "pm", "time": "11:45-21:15"}],
            }
            for s in {sc1, sc2}
        }
        people = [
            {"employee_no": "B01", "roster_name": "BossPick", "display_name": "BossPick", "pool": "retail", "home_shop": sc1, "is_pt": False},
            {"employee_no": "B02", "roster_name": "PeerOne", "display_name": "PeerOne", "pool": "retail", "home_shop": sc1, "is_pt": False},
        ]
        # B01 works PM on Mon; boss explicitly overrides Tue to AM at sc2 (PM->AM + non-history shop!)
        bulk_upsert_shifts([
            {"employee_no": "B01", "roster_name": "BossPick", "pool": "retail", "home_shop": sc1, "work_date": week[0].isoformat(), "shop_code": sc1, "shift_text": "11:45-21:15", "note": "ai"},
            {"employee_no": "B02", "roster_name": "PeerOne", "pool": "retail", "home_shop": sc1, "work_date": week[0].isoformat(), "shop_code": sc1, "shift_text": "08:15-17:45", "note": "ai"},
            {"employee_no": "B01", "roster_name": "BossPick", "pool": "retail", "home_shop": sc1, "work_date": week[1].isoformat(), "shop_code": sc1, "shift_text": "11:45-21:15", "note": "ai"},
            {"employee_no": "B02", "roster_name": "PeerOne", "pool": "retail", "home_shop": sc1, "work_date": week[1].isoformat(), "shop_code": sc1, "shift_text": "08:15-17:45", "note": "ai"},
        ])

        turn = [0]

        def fake_boss_transport(_url, _token, _body):
            turn[0] += 1
            if turn[0] == 1:
                resp = {
                    "edits": [
                        {"employee_no": "B01", "work_date": week[1].isoformat(), "shop_code": sc2, "shift_text": "08:15-17:45", "reason_zh": "陳小姐親筆指定"},
                    ],
                    "changes_summary_zh": ["BossPick 12-29 按陳小姐指定改為早更"],
                }
            else:
                # Even if repair turn tried to revert B01 back to PM, code strips boss_locked edits!
                resp = {
                    "edits": [
                        {"employee_no": "B01", "work_date": week[1].isoformat(), "shop_code": sc1, "shift_text": "11:45-21:15", "reason_zh": "should be stripped"},
                        {"employee_no": "B02", "work_date": week[1].isoformat(), "shop_code": sc1, "shift_text": "11:45-21:15", "reason_zh": "cover pm"},
                    ],
                    "changes_summary_zh": [],
                }
            return 200, {"candidates": [{"content": {"parts": [{"text": json.dumps(resp, ensure_ascii=False)}]}, "finishReason": "STOP"}]}

        res = run_retail_ai_schedule(
            week,
            people,
            reference_images=[{"bytes": png_bytes, "filename": "boss.png", "mime_type": "image/png"}],
            image_mode="rebalance",
            refine_existing=True,
            selected_shops=list(rules.keys()),
            shop_rules=rules,
            enable_ai_review=False,
            cfg={"project": "test-proj", "location": "global", "model": "gemini-helium"},
            transport=fake_boss_transport,
        )
        by_ed = {(s["employee_no"], s["work_date"]): s for s in res["shifts"]}
        # Boss's explicit AM + sc2 override is preserved verbatim (never blocked or reverted!)
        self.assertEqual(by_ed[("B01", week[1].isoformat())]["shift_text"], "08:15-17:45")
        self.assertEqual(by_ed[("B01", week[1].isoformat())]["shop_code"], sc2)
        # And PM->AM on boss's explicit cell is NOT flagged as a critical violation!
        self.assertFalse(any("夜轉早" in c for c in res["critical_violations"]))

    def test_validate_live_week_roster_flags_missing_pm_and_filters_by_focus_shop(self):
        """Main roster page live validator flags understaffed night shifts & clears once fixed."""
        from datetime import timedelta
        from payroll.roster.ai_scheduler import validate_live_week_roster

        sc1 = self.s1
        sc2 = self.s2 if self.s2 != sc1 else "S2_Retail"
        week = [date(2026, 12, 28) + timedelta(days=i) for i in range(7)]
        rules = {
            sc1: {
                "min_weekday": 3, "min_sat": 3, "min_sun": 3, "min_ph": 3,
                "weekday_slots": [
                    {"role": "am", "time": "08:15-17:45"},
                    {"role": "pm", "time": "12:15-21:45"},
                    {"role": "pm", "time": "12:15-21:45"},
                ],
            },
            sc2: {
                "min_weekday": 2, "min_sat": 2, "min_sun": 2, "min_ph": 2,
                "weekday_slots": [
                    {"role": "am", "time": "08:15-17:45"},
                    {"role": "pm", "time": "11:45-21:15"},
                ],
            },
        }
        people = [
            {"employee_no": "L1", "roster_name": "One", "display_name": "One", "home_shop": sc1, "is_pt": False},
            {"employee_no": "L2", "roster_name": "Two", "display_name": "Two", "home_shop": sc1, "is_pt": False},
            {"employee_no": "L3", "roster_name": "Three", "display_name": "Three", "home_shop": sc1, "is_pt": False},
            {"employee_no": "L4", "roster_name": "Four", "display_name": "Four", "home_shop": sc2, "is_pt": False},
            {"employee_no": "L5", "roster_name": "Five", "display_name": "Five", "home_shop": sc2, "is_pt": False},
        ]
        # Blank week stays quiet
        blank = validate_live_week_roster([], week_dates=week, pool_people=people, pool="retail", shop_rules=rules)
        self.assertFalse(blank["has_shifts"])
        self.assertEqual(blank["critical"], [])

        # Populate full week, but leave sc1 with only 1 PM on Mon (needs 2 PM!)
        shifts = []
        for idx, d in enumerate(week):
            iso = d.isoformat()
            shifts.append({"employee_no": "L1", "work_date": iso, "shop_code": sc1, "shift_text": "08:15-17:45"})
            shifts.append({"employee_no": "L2", "work_date": iso, "shop_code": sc1, "shift_text": "12:15-21:45"})
            shifts.append({"employee_no": "L3", "work_date": iso, "shop_code": sc1, "shift_text": "休假" if idx == 0 else "12:15-21:45"})
            shifts.append({"employee_no": "L4", "work_date": iso, "shop_code": sc2, "shift_text": "08:15-17:45"})
            shifts.append({"employee_no": "L5", "work_date": iso, "shop_code": sc2, "shift_text": "11:45-21:15"})

        all_view = validate_live_week_roster(shifts, week_dates=week, pool_people=people, pool="retail", shop_rules=rules)
        self.assertTrue(all_view["has_shifts"])
        self.assertTrue(any("夜更人手不足" in m and week[0].isoformat() in m for m in all_view["critical"]))

        # When focusing on sc2 (which is fully compliant), sc2 shows 0 criticals + reports 1 other-shop critical!
        sc2_view = validate_live_week_roster(shifts, week_dates=week, pool_people=people, pool="retail", shop_rules=rules, focus_shop=sc2)
        self.assertEqual(sc2_view["critical"], [])
        self.assertGreaterEqual(sc2_view["other_shop_critical_count"], 1)

    def test_incremental_refine_never_triggers_repair_on_preexisting_other_shop_violation(self):
        """Editing one staff member's hours in Shop 1 must NOT trigger Turn-2 auto-repair
        for a pre-existing violation in Shop 2, leaving Shop 2 100% untouched."""
        from datetime import timedelta
        from payroll.roster.ai_scheduler import run_retail_ai_schedule
        from payroll.roster.store import bulk_upsert_shifts

        sc1 = self.s1
        sc2 = self.s2 if self.s2 != sc1 else "S2_Retail"
        week = [date(2026, 12, 28) + timedelta(days=i) for i in range(7)]
        rules = {
            sc1: {
                "min_weekday": 2, "min_sat": 2, "min_sun": 2, "min_ph": 2,
                "weekday_slots": [{"role": "am", "time": "08:15-17:45"}, {"role": "pm", "time": "11:15-20:45"}],
                "sat_slots": [{"role": "am", "time": "08:15-17:45"}, {"role": "pm", "time": "11:15-20:45"}],
                "sun_slots": [{"role": "am", "time": "08:15-17:45"}, {"role": "pm", "time": "11:15-20:45"}],
                "ph_slots": [{"role": "am", "time": "08:15-17:45"}, {"role": "pm", "time": "11:15-20:45"}],
            },
            sc2: {
                "min_weekday": 2, "min_sat": 2, "min_sun": 2, "min_ph": 2,
                "weekday_slots": [{"role": "am", "time": "08:15-17:45"}, {"role": "pm", "time": "11:45-21:15"}],
                "sat_slots": [{"role": "am", "time": "08:15-17:45"}, {"role": "pm", "time": "11:45-21:15"}],
                "sun_slots": [{"role": "am", "time": "08:15-17:45"}, {"role": "pm", "time": "11:45-21:15"}],
                "ph_slots": [{"role": "am", "time": "08:15-17:45"}, {"role": "pm", "time": "11:45-21:15"}],
            },
        }
        people = [
            {"employee_no": "S1A", "roster_name": "OneA", "display_name": "OneA", "pool": "retail", "home_shop": sc1, "is_pt": False},
            {"employee_no": "S1B", "roster_name": "OneB", "display_name": "OneB", "pool": "retail", "home_shop": sc1, "is_pt": False},
            {"employee_no": "S2A", "roster_name": "TwoA", "display_name": "TwoA", "pool": "retail", "home_shop": sc2, "is_pt": False},
        ]
        # Seed sc2 with a pre-existing critical gap (no PM closer on Mon) while sc1 is fine
        seed = []
        for d in week:
            iso = d.isoformat()
            seed.append({"employee_no": "S1A", "roster_name": "OneA", "pool": "retail", "home_shop": sc1, "work_date": iso, "shop_code": sc1, "shift_text": "08:15-17:45", "note": "ai"})
            seed.append({"employee_no": "S1B", "roster_name": "OneB", "pool": "retail", "home_shop": sc1, "work_date": iso, "shop_code": sc1, "shift_text": "11:15-20:45", "note": "ai"})
            seed.append({"employee_no": "S2A", "roster_name": "TwoA", "pool": "retail", "home_shop": sc2, "work_date": iso, "shop_code": sc2, "shift_text": "08:15-17:45", "note": "ai"})
        bulk_upsert_shifts(seed)

        call_count = [0]

        def fake_transport(_url, _token, _body):
            call_count[0] += 1
            resp = {
                "edits": [
                    {"employee_no": "S1B", "work_date": week[0].isoformat(), "shop_code": sc1, "shift_text": "12:15-21:45", "reason_zh": "只改 OneB 週一時段"},
                ],
                "changes_summary_zh": ["OneB 12-28 改為 12:15-21:45"],
                "verdict_zh": "只微調了 OneB 1 格。",
            }
            return 200, {"candidates": [{"content": {"parts": [{"text": json.dumps(resp, ensure_ascii=False)}]}, "finishReason": "STOP"}]}

        res = run_retail_ai_schedule(
            week,
            people,
            user_instructions="only switch OneB working hours on 12/28 to 12:15-21:45",
            refine_existing=True,
            selected_shops=[sc1, sc2],
            shop_rules=rules,
            enable_ai_review=False,
            cfg={"project": "test-proj", "location": "global", "model": "gemini-helium"},
            transport=fake_transport,
        )
        # Must NOT fire Turn 2 auto-repair for sc2's pre-existing gap!
        self.assertEqual(call_count[0], 1)
        self.assertFalse(res["retried"])
        self.assertEqual(res["changed_cell_count"], 1)
        by_ed = {(s["employee_no"], s["work_date"]): s for s in res["shifts"]}
        self.assertEqual(by_ed[("S1B", week[0].isoformat())]["shift_text"], "12:15-21:45")
        self.assertEqual(by_ed[("S2A", week[0].isoformat())]["shift_text"], "08:15-17:45")

    def test_no_bidirectional_cross_swap_when_rebalancing_overstaffed_shop(self):
        """Rebalancing an overstaffed shop must return visitors home and NEVER create an A->B + B->A swap."""
        from datetime import timedelta
        from payroll.roster.solver_helpers import SolverContext
        from payroll.roster.solver_rebalance import rebalance_overstaffed_days, unwind_bidirectional_cross_swaps

        sc_a = self.s1
        sc_b = self.s2 if self.s2 != sc_a else "S2_Retail"
        week = [date(2027, 1, 4) + timedelta(days=i) for i in range(7)]
        d0 = week[0].isoformat()
        hctx = {"days": [{"date": d.isoformat(), "day_type": "Weekday"} for d in week]}
        rules = {
            sc_a: {
                "min_weekday": 3, "min_sat": 3, "min_sun": 3, "min_ph": 3,
                "weekday_slots": [
                    {"role": "am", "time": "07:45-17:15"},
                    {"role": "long", "time": "08:30-21:15"},
                    {"role": "pm", "time": "11:45-21:15"},
                ],
                "sat_slots": [{"role": "am", "time": "08:30-18:00"}, {"role": "pm", "time": "11:45-21:15"}, {"role": "pm", "time": "11:45-21:15"}],
                "sun_slots": [{"role": "am", "time": "08:30-18:00"}, {"role": "pm", "time": "11:45-21:15"}, {"role": "pm", "time": "11:45-21:15"}],
                "ph_slots": [{"role": "am", "time": "08:30-18:00"}, {"role": "pm", "time": "11:45-21:15"}, {"role": "pm", "time": "11:45-21:15"}],
            },
            sc_b: {
                "min_weekday": 3, "min_sat": 3, "min_sun": 3, "min_ph": 3,
                "weekday_slots": [
                    {"role": "am", "time": "07:00-16:30"},
                    {"role": "pm", "time": "11:15-20:45"},
                    {"role": "pm", "time": "11:15-20:45"},
                ],
                "sat_slots": [{"role": "am", "time": "07:30-17:00"}, {"role": "pm", "time": "11:15-20:45"}, {"role": "pm", "time": "11:15-20:45"}],
                "sun_slots": [{"role": "am", "time": "07:30-17:00"}, {"role": "pm", "time": "11:15-20:45"}, {"role": "pm", "time": "11:15-20:45"}],
                "ph_slots": [{"role": "am", "time": "07:30-17:00"}, {"role": "pm", "time": "11:15-20:45"}, {"role": "pm", "time": "11:15-20:45"}],
            },
        }
        # Local A2 can visit B, while B1 (home B) is currently visiting A making A overstaffed (4/3)
        def _prof(emp, home, cross):
            return {
                "employee_no": emp, "display_name": emp, "roster_name": emp, "is_pt": False,
                "home_shop": home, "cross_shop_history": list(cross), "cross_shop_patterns": {},
                "is_recent_newcomer": False, "trained_polarities": ["AM", "PM"],
                "prev_streak_end": {"consecutive_days": 0, "last_polarity": ""},
                "balance": {"rest_remaining": 4.0, "scheme": "hk", "ot_balance": 0.0},
            }

        profiles = [
            _prof("A1", sc_a, []),
            _prof("A2", sc_a, [sc_b]),
            _prof("A3", sc_a, []),
            _prof("B1", sc_b, [sc_a]),
            _prof("B2", sc_b, []),
            _prof("B3", sc_b, []),
            _prof("B4", sc_b, []),
        ]
        ctx = SolverContext(week_dates=week, staff_profiles=profiles, shop_rules=rules, holiday_ctx=hctx)
        # Seed Day 0: Shop A has A1, A2, A3 + visiting B1 (4/3 overstaffed); Shop B has B2, B3, B4 (3/3)
        ctx.put("A1", d0, sc_a, "07:45-17:15")
        ctx.put("A2", d0, sc_a, "08:30-21:15")
        ctx.put("A3", d0, sc_a, "11:45-21:15")
        ctx.put("B1", d0, sc_a, "11:45-21:15")
        ctx.put("B2", d0, sc_b, "07:00-16:30")
        ctx.put("B3", d0, sc_b, "11:15-20:45")
        ctx.put("B4", d0, sc_b, "11:15-20:45")

        rebalance_overstaffed_days(ctx)
        # Must send visitor B1 back home to sc_b, NOT ship local A2 to sc_b while leaving B1 in sc_a!
        self.assertEqual(ctx.assign[("A2", d0)]["shop_code"], sc_a)
        self.assertEqual(ctx.assign[("B1", d0)]["shop_code"], sc_b)

        # Also verify unwind_bidirectional_cross_swaps unwinds an existing A->B + B->A swap cleanly
        ctx.put("A2", d0, sc_b, "11:15-20:45")
        ctx.put("B1", d0, sc_a, "11:45-21:15")
        unwind_bidirectional_cross_swaps(ctx)
        self.assertEqual(ctx.assign[("A2", d0)]["shop_code"], sc_a)
        self.assertEqual(ctx.assign[("B1", d0)]["shop_code"], sc_b)

    def test_production_solver_hits_2_5_floors_via_half_day_splits(self):
        """4-shop production solver must honor 2.5-person floors via 07:00-11:30 / -16:30 half-day splits."""
        from datetime import timedelta
        from payroll.roster.ai_scheduler import validate_production_schedule
        from payroll.roster.solver_production import solve_production_schedule

        week = [date(2027, 1, 4) + timedelta(days=i) for i in range(7)]
        hctx = {
            "days": [
                {"date": d.isoformat(), "day_type": ("Sun" if d.weekday() == 6 else ("Sat" if d.weekday() == 5 else "Weekday")), "label": ""}
                for d in week
            ]
        }
        rules = {
            "B1_Bread": {"min_weekday": 3, "min_sat": 3, "min_sun": 3, "min_ph": 3, "target_weekday": 3, "target_sat": 3, "target_sun": 3, "target_ph": 3, "weekday_slots": [{"role": "early", "time": "06:00-15:30"}, {"role": "am", "time": "07:00-16:30"}], "sat_slots": [{"role": "am", "time": "07:00-16:30"}], "sun_slots": [{"role": "am", "time": "07:00-16:30"}], "ph_slots": [{"role": "am", "time": "07:00-16:30"}]},
            "B2_Bread": {"min_weekday": 2.5, "min_sat": 2.5, "min_sun": 2.5, "min_ph": 2.5, "target_weekday": 3, "target_sat": 3, "target_sun": 2.5, "target_ph": 2.5, "weekday_slots": [{"role": "am", "time": "07:00-16:30"}], "sat_slots": [{"role": "am", "time": "07:00-16:30"}], "sun_slots": [{"role": "am", "time": "07:00-16:30"}], "ph_slots": [{"role": "am", "time": "07:00-16:30"}]},
            "B3_Bread": {"min_weekday": 2.5, "min_sat": 2.5, "min_sun": 2.5, "min_ph": 2.5, "target_weekday": 3, "target_sat": 3, "target_sun": 3, "target_ph": 2.5, "weekday_slots": [{"role": "am", "time": "07:00-16:30"}], "sat_slots": [{"role": "am", "time": "07:00-16:30"}], "sun_slots": [{"role": "am", "time": "07:00-16:30"}], "ph_slots": [{"role": "am", "time": "07:00-16:30"}]},
            "B4_Bread": {"min_weekday": 2.5, "min_sat": 2.5, "min_sun": 2.5, "min_ph": 2.5, "target_weekday": 3, "target_sat": 2.5, "target_sun": 2.5, "target_ph": 2.5, "weekday_slots": [{"role": "am", "time": "07:00-16:30"}], "sat_slots": [{"role": "am", "time": "07:00-16:30"}], "sun_slots": [{"role": "am", "time": "07:00-16:30"}], "ph_slots": [{"role": "am", "time": "07:00-16:30"}]},
        }

        def _bp(emp, home, cross=(), senior=True, early=False, scheme="mpf"):
            return {
                "employee_no": emp, "display_name": emp, "roster_name": emp, "is_pt": False,
                "home_shop": home, "cross_shop_history": list(cross), "cross_shop_patterns": {},
                "is_senior_baker": senior, "early_0600_capable": early, "is_recent_newcomer": False,
                "prev_streak_end": {"consecutive_days": 3, "last_polarity": "AM"},
                "balance": {"rest_remaining": 6.0, "scheme": scheme, "ot_balance": 0.0},
            }

        profiles = [
            _bp("W1", "B1_Bread", early=True, scheme="rent"),
            _bp("W2", "B1_Bread", cross=["B4_Bread"], early=True, scheme="rent"),
            _bp("W3", "B1_Bread"),
            _bp("W4", "B1_Bread", senior=False),
            _bp("J1", "B2_Bread"),
            _bp("J2", "B2_Bread", senior=False),
            _bp("J3", "B2_Bread", cross=["B1_Bread"], scheme="rent"),
            _bp("T1", "B3_Bread", senior=False),
            _bp("T2", "B3_Bread", senior=False),
            _bp("K1", "B4_Bread"),
            _bp("K2", "B4_Bread", cross=["B1_Bread"]),
            _bp("K3", "B4_Bread", cross=["B2_Bread", "B3_Bread"], scheme="rent"),
            _bp("K4", "B4_Bread", cross=["B3_Bread", "B2_Bread"], scheme="rent"),
        ]
        solved = solve_production_schedule(
            week_dates=week, staff_profiles=profiles, locked_cells={}, shop_rules=rules, holiday_ctx=hctx
        )
        val = validate_production_schedule(
            solved["shifts"], week_dates=week, staff_profiles=profiles, locked_cells={}, shop_rules=rules, holiday_ctx=hctx
        )
        self.assertEqual(val["critical"], [], f"Unexpected criticals: {val['critical']}")
        # Must use half-day splits to achieve 2.5 floors across B2/B3/B4 every day
        splits = [s for s in solved["shifts"] if s.get("split_shop")]
        self.assertGreaterEqual(len(splits), 3)
        for d in week:
            iso = d.isoformat()
            self.assertGreaterEqual(val["daily_coverage"][("B1_Bread", iso)]["count"], 3.0)
            for sc in ("B2_Bread", "B3_Bread", "B4_Bread"):
                self.assertGreaterEqual(val["daily_coverage"][(sc, iso)]["count"], 2.5)
        # Split bakers must be credited full 9.5h (0h OT delta), not 4.5h!
        for sp in splits:
            self.assertEqual(sp["shift_text"], "07:00-11:30")
            self.assertEqual(sp["split_end"], "16:30")
            self.assertEqual(val["staff_deltas"][sp["employee_no"]]["week_ot_delta"], 0.0)

        # Long-holiday Sat detection: Jan 2 (day after Jan 1 PH) drops target_sat from 3 -> 2.5,
        # while regular Jan 9 Sat keeps target_sat = 3!
        from payroll.roster.solver_production import _is_long_holiday_sat, _target_for_day
        sat_rule = {"min_sat": 2.5, "target_sat": 3, "target_sat_long_holiday": 2.5}
        self.assertTrue(_is_long_holiday_sat(date(2027, 1, 2)))
        self.assertEqual(_target_for_day(sat_rule, "Sat", d_obj=date(2027, 1, 2)), 2.5)
        self.assertFalse(_is_long_holiday_sat(date(2027, 1, 9)))
        self.assertEqual(_target_for_day(sat_rule, "Sat", d_obj=date(2027, 1, 9)), 3)


if __name__ == "__main__":
    unittest.main()
