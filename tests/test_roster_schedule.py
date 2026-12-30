"""Tests for the Roster Scheduling module (cross-shop retail/production, Excel round-trip, and UI)."""

from datetime import date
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

from payroll.core.config import SKIPROWS, parse_month
from payroll.core.excel_io import read_excel
from payroll.roster.io import (
    format_cell_for_shop,
    format_whatsapp_shop_week,
    import_month_from_inbox,
    parse_shift_cell,
    publish_to_roster_inbox,
    short_shop_token,
)
from payroll.roster.store import (
    bulk_upsert_shifts,
    copy_week,
    load_month_shifts,
    month_weeks,
    pool_shops,
    shift_hours,
    summarize_month_by_employee,
    upsert_shift,
)


class TestRosterStoreAndIO(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_db = os.environ.get("GRAINHR_ROSTER_DB")
        self._old_home = os.environ.get("PAYROLL_HOME")
        os.environ["GRAINHR_ROSTER_DB"] = str(Path(self.tmp.name) / "roster.db")
        os.environ["PAYROLL_HOME"] = str(Path(self.tmp.name) / "payroll_home")

    def tearDown(self):
        if self._old_db is None:
            os.environ.pop("GRAINHR_ROSTER_DB", None)
        else:
            os.environ["GRAINHR_ROSTER_DB"] = self._old_db
        if self._old_home is None:
            os.environ.pop("PAYROLL_HOME", None)
        else:
            os.environ["PAYROLL_HOME"] = self._old_home
        self.tmp.cleanup()

    def test_shift_hours_and_split_shift(self):
        from payroll.roster.store import pool_for_staff

        self.assertEqual(shift_hours("08:15-17:45"), 9.5)
        self.assertEqual(shift_hours("09:45-13:00", "21:45"), 12.0)
        self.assertEqual(shift_hours("休假"), 0.0)
        self.assertEqual(shift_hours("年假"), 0.0)
        # Production PT (central kitchen / pastry) must stay in production pool, not retail
        self.assertEqual(pool_for_staff("K1-Bread", "bg_pt", position="生產助理 Helper", employee_no="SPKPT001"), "production")
        self.assertEqual(pool_for_staff("Bakery B - Pastry", "md_pt", position="生產助理 Helper", employee_no="B2PT006"), "production")
        self.assertEqual(pool_for_staff("S1 - Retail", "bg_pt", position="Shop Assistant", employee_no="RPT012"), "retail")

    def test_single_source_prevents_double_booking_and_counts_loans(self):
        shops = pool_shops("retail")
        self.assertTrue(len(shops) >= 2)
        s1, s2 = shops[0][0], shops[1][0]

        # Schedule R001 at s1 on Dec 1, then reassign to s2 -> replaces cleanly (no double booking)
        upsert_shift("R001", "2026-12-01", roster_name="陳大文", pool="retail", home_shop=s1, shop_code=s1, shift_text="08:15-17:45")
        upsert_shift("R001", "2026-12-01", roster_name="陳大文", pool="retail", home_shop=s1, shop_code=s2, shift_text="08:45-18:15")
        # Mid-day split shift on Dec 2: s1 -> s2
        upsert_shift("R001", "2026-12-02", roster_name="陳大文", pool="retail", home_shop=s1, shop_code=s1, shift_text="09:45-13:00", split_shop=s2, split_end="21:45")
        upsert_shift("R001", "2026-12-03", roster_name="陳大文", pool="retail", home_shop=s1, shop_code=s1, shift_text="休假")

        shifts = load_month_shifts(2026, 12, pool="retail")
        self.assertEqual(len(shifts), 3)
        stats = summarize_month_by_employee(shifts)["R001"]
        self.assertEqual(stats["work_days"], 2)
        self.assertEqual(stats["rest_days"], 1)
        self.assertEqual(stats["loan_days"], 2)
        self.assertEqual(stats["hours"], 21.5)

        # Copy week 1 -> week 2 (does not overwrite existing)
        copied = copy_week(date(2026, 11, 30), date(2026, 12, 7), pool="retail", month_filter=(2026, 12))
        self.assertEqual(copied, 3)
        self.assertEqual(len(load_month_shifts(2026, 12, pool="retail")), 6)

    def test_three_month_history_detects_usual_shop_and_ignores_resigned(self):
        from payroll.roster.io import _HISTORY_CACHE, active_staff_roster

        _HISTORY_CACHE.clear()
        shops = pool_shops("retail")
        s1, s2 = shops[0][0], shops[1][0]
        # Write Dec & Nov daily_facts where R001 (dept=s1) actually worked at s2 recently, and R099 resigned
        for ym, days in (("2026_11", 10), ("2026_12", 15)):
            d = Path(os.environ["PAYROLL_HOME"]) / "months" / ym / "_system"
            d.mkdir(parents=True, exist_ok=True)
            rows = [{"name": "陳大文", "shop": s2, "roster": "08:15-17:45"}] * days
            rows.append({"name": "離職甲", "shop": s1, "roster": "08:15-17:45"})
            pd.DataFrame(rows).to_excel(d / "daily_facts.xlsx", index=False)

        fake_staff = pd.DataFrame([
            {
                "employee_no": "R001", "name_zh": "陳大文", "name_en": "CHAN TAI MAN",
                "status": "在職", "department": s1, "employment": "全職", "position": "店員",
                "sheet": "BG & MD", "roster_hint": "",
            },
            {
                "employee_no": "R099", "name_zh": "離職甲", "name_en": "LEFT ONE",
                "status": "已離職", "department": s1, "employment": "全職", "position": "店員",
                "sheet": "BG & MD", "roster_hint": "",
            },
        ])
        people = active_staff_roster(fake_staff, ref_year=2026, ref_month=12)
        self.assertEqual([p["employee_no"] for p in people], ["R001"])
        self.assertEqual(people[0]["home_shop"], s2)

    def test_cross_shop_export_matches_attendance_parser_and_round_trips(self):
        shops = pool_shops("retail")
        s1, s2 = shops[0][0], shops[1][0]
        tok2 = short_shop_token(s2)
        info = parse_month("2026-12")

        bulk_upsert_shifts([
            {
                "employee_no": "R001", "work_date": "2026-12-01", "roster_name": "陳大文",
                "pool": "retail", "home_shop": s1, "shop_code": s2, "shift_text": "08:45-18:15",
            },
            {
                "employee_no": "R001", "work_date": "2026-12-02", "roster_name": "陳大文",
                "pool": "retail", "home_shop": s1, "shop_code": s1, "shift_text": "09:45-13:00",
                "split_shop": s2, "split_end": "21:45",
            },
            {
                "employee_no": "R001", "work_date": "2026-12-03", "roster_name": "陳大文",
                "pool": "retail", "home_shop": s1, "shop_code": s1, "shift_text": "休假",
            },
        ])
        shifts = load_month_shifts(2026, 12, pool="retail")

        # Verify home shop cell formatting for full-day loan and split shift
        c_loan_home, _ = format_cell_for_shop(shifts[0], s1)
        c_loan_dest, _ = format_cell_for_shop(shifts[0], s2)
        c_split_home, hrs = format_cell_for_shop(shifts[1], s1)
        self.assertEqual(c_loan_home, tok2)
        self.assertEqual(c_loan_dest, "08:45-18:15")
        self.assertEqual(c_split_home, f"09:45-13:00 / {tok2} 13:00-21:45")
        self.assertEqual(hrs, 12.0)

        # Verify exported workbook matches attendance.py skiprows=SKIPROWS layout
        inbox = Path(self.tmp.name) / "roster_inbox"
        written = publish_to_roster_inbox(info, [s1, s2], dest_root=inbox)
        self.assertEqual(len(written), 2)
        df = read_excel(written[0], info["sheet"], skiprows=SKIPROWS)
        self.assertTrue(bool(str(df.iloc[0, 0]).strip()))

        # Parse split shift back cleanly
        stxt, scode, ssplit, send = parse_shift_cell(f"09:45-13:00/{tok2}-21:45", s1, "retail")
        self.assertEqual((stxt, scode, ssplit, send), ("09:45-13:00", s1, s2, "21:45"))

        # Round-trip import from published inbox into fresh DB
        os.environ["GRAINHR_ROSTER_DB"] = str(Path(self.tmp.name) / "roster_reimport.db")
        fake_staff = pd.DataFrame([
            {
                "employee_no": "R001", "name_zh": "陳大文", "name_en": "CHAN TAI MAN",
                "status": "在職", "department": s1, "employment": "全職", "position": "店員",
                "sheet": "BG & MD", "roster_hint": "", "contract_end": "",
            },
            {
                "employee_no": "ESL999", "name_zh": "約滿測試", "name_en": "EXPIRED CONTRACT",
                "status": "在職", "department": s1, "employment": "24個月", "position": "麵包師傅",
                "sheet": "內地勞工", "roster_hint": "", "contract_end": "2026.11.28",
            },
        ])
        from payroll.roster.io import active_staff_roster
        active_dec = active_staff_roster(fake_staff, ref_year=2026, ref_month=12, week_start=date(2026, 12, 28))
        self.assertEqual([p["employee_no"] for p in active_dec], ["R001"])
        active_nov = active_staff_roster(fake_staff, ref_year=2026, ref_month=11, week_start=date(2026, 11, 23))
        self.assertEqual(sorted(p["employee_no"] for p in active_nov), ["ESL999", "R001"])

        # Verify transferred staff (updated department in staff.db + recent roster.db shifts at new shop)
        # immediately move to their new home_shop even when 3-month daily_facts still favor old shop!
        from collections import Counter
        xfer_staff = pd.DataFrame([
            {
                "employee_no": "B088", "name_zh": "調店測試", "name_en": "XFER TEST",
                "status": "在職", "department": s2, "employment": "全職", "position": "店員",
                "sheet": "BG & MD", "roster_hint": "", "contract_end": "",
            }
        ])
        upsert_shift("B088", "2026-12-28", roster_name="調店測試", pool="retail", home_shop=s2, shop_code=s2, shift_text="08:15-17:45")
        with patch("payroll.roster.io._facts_shop_counts", return_value={"調店測試": Counter({s1: 40, s2: 5})}):
            moved = active_staff_roster(xfer_staff, ref_year=2026, ref_month=12, week_start=date(2026, 12, 28))
            self.assertEqual(moved[0]["home_shop"], s2)
            # Also holds on the following week (Jan 4) before Jan 4 shifts are scheduled!
            moved_next = active_staff_roster(xfer_staff, ref_year=2027, ref_month=1, week_start=date(2027, 1, 4))
            self.assertEqual(moved_next[0]["home_shop"], s2)
        res = import_month_from_inbox(info, source_roots=[inbox], staff_df=fake_staff, pool="retail")
        self.assertEqual(res["shifts_imported"], 3)
        reimported = {r["work_date"]: r for r in load_month_shifts(2026, 12, pool="retail")}
        self.assertEqual(reimported["2026-12-01"]["shop_code"], s2)
        self.assertEqual(reimported["2026-12-02"]["split_shop"], s2)
        self.assertEqual(reimported["2026-12-02"]["split_end"], "21:45")
        self.assertEqual(reimported["2026-12-03"]["shift_text"], "休假")

        # WhatsApp formatter includes visiting & mid-day split staff
        wk0 = month_weeks(2026, 12)[0]
        wa = format_whatsapp_shop_week(s2, wk0, shifts)
        self.assertIn("陳大文", wa)
        self.assertIn("08:45-18:15", wa)
        self.assertNotIn("支援", wa)
        self.assertIn("09:45-13:00 →", wa)
        self.assertIn("13:00-21:45", wa)

        # Staff-friendly JPEG poster renders cleanly (valid JPEG magic bytes)
        from payroll.roster.image import render_roster_week_jpeg
        from payroll.roster.io import full_week_dates

        full_wk = full_week_dates(date(2026, 11, 30))
        jpg = render_roster_week_jpeg(
            [{"employee_no": "R001", "display_name": "陳大文", "home_shop": s1, "is_pt": False}],
            full_wk,
            shifts,
            focus_shop=s1,
        )
        self.assertTrue(jpg.startswith(b"\xff\xd8\xff"))
        self.assertGreater(len(jpg), 10_000)


class TestRosterUIAndRBAC(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_db = os.environ.get("GRAINHR_ROSTER_DB")
        os.environ["GRAINHR_ROSTER_DB"] = str(Path(self.tmp.name) / "ui_roster.db")

    def tearDown(self):
        if self._old_db is None:
            os.environ.pop("GRAINHR_ROSTER_DB", None)
        else:
            os.environ["GRAINHR_ROSTER_DB"] = self._old_db
        self.tmp.cleanup()

    def test_none_role_blocked(self):
        from streamlit.testing.v1 import AppTest

        def run_page():
            from app.views.roster import page_roster
            page_roster()

        with patch("app.views.roster.current_role", return_value="none"):
            at = AppTest.from_function(run_page)
            at.run()
        self.assertFalse(at.exception)
        self.assertTrue(any("沒有權限" in str(e.value) for e in at.error))

    def test_hr_and_admin_render_all_views(self):
        from streamlit.testing.v1 import AppTest

        from app.views.roster import _parse_cell_edit
        from app.views.roster_board import short_shop_name

        info = parse_month("2026-12")
        shops = pool_shops("retail")
        s1, s2 = shops[0][0], shops[1][0]
        person = {
            "employee_no": "R001", "roster_name": "陳大文", "home_shop": s1,
        }
        # Verify inline dropdown parsing (normal, leave, cross-shop, split-shift, clear)
        e1 = _parse_cell_edit("08:15-17:45", person, "retail", s1, shops)
        self.assertEqual((e1["shop_code"], e1["shift_text"]), (s1, "08:15-17:45"))
        e2 = _parse_cell_edit("休假", person, "retail", s1, shops)
        self.assertEqual((e2["shop_code"], e2["shift_text"]), (s1, "休假"))
        e3 = _parse_cell_edit(f"🔄 去{short_shop_name(s2)} 08:45-18:15", person, "retail", s1, shops)
        self.assertEqual((e3["shop_code"], e3["shift_text"]), (s2, "08:45-18:15"))
        e4 = _parse_cell_edit(f"09:45-13:00/{short_shop_token(s2)}-21:45", person, "retail", s1, shops)
        self.assertEqual((e4["shop_code"], e4["shift_text"], e4["split_shop"], e4["split_end"]), (s1, "09:45-13:00", s2, "21:45"))
        # Also verify crystal-clear two-leg split display format round-trips cleanly
        e4b = _parse_cell_edit(f"{short_shop_name(s1)} 11:15-14:30 → {short_shop_name(s2)} 14:30-17:30", person, "retail", None, shops)
        self.assertEqual((e4b["shop_code"], e4b["shift_text"], e4b["split_shop"], e4b["split_end"]), (s1, "11:15-14:30", s2, "17:30"))
        e4c = _parse_cell_edit(f"14:30-17:30 (先{short_shop_name(s1)} 11:15-14:30)", person, "retail", s2, shops)
        self.assertEqual((e4c["shop_code"], e4c["shift_text"], e4c["split_shop"], e4c["split_end"]), (s1, "11:15-14:30", s2, "17:30"))
        # Also verify 3-leg return-to-shop shift (e.g. s1 11:15-14:30 -> s2 14:30-17:30 -> s1 17:30-20:45 = 9.5h)
        from payroll.roster.image import _cell_hours_for_row, _classify_cell
        from payroll.roster.store import parse_shift_legs, shift_hours

        e4d = _parse_cell_edit(
            f"{short_shop_name(s1)} 11:15-14:30 → {short_shop_name(s2)} 14:30-17:30 → {short_shop_name(s1)} 17:30-20:45",
            person, "retail", None, shops,
        )
        self.assertEqual(e4d["shop_code"], s1)
        self.assertEqual(e4d["shift_text"], "11:15-14:30")
        self.assertEqual(e4d["split_shop"], s2)
        self.assertEqual(e4d["split_end"], f"17:30|{s1}:20:45")
        self.assertEqual(shift_hours(e4d["shift_text"], e4d["split_end"]), 9.5)
        self.assertEqual(
            parse_shift_legs(e4d),
            [(s1, "11:15", "14:30"), (s2, "14:30", "17:30"), (s1, "17:30", "20:45")],
        )
        _, main_ov, sub_ov, _ = _classify_cell(e4d, None, s2)
        self.assertEqual(main_ov, f"{short_shop_name(s1)} 11:15-14:30")
        self.assertEqual(sub_ov, f"{short_shop_name(s2)} 14:30-17:30\n{short_shop_name(s1)} 17:30-20:45")
        # Visiting s1 gets both legs at s1 (3.25 + 3.25 = 6.5h); home s2 gets full 9.5h
        self.assertEqual(_cell_hours_for_row(e4d, s1, s2), 6.5)
        self.assertEqual(_cell_hours_for_row(e4d, s2, s2), 9.5)
        # Verify daily working hours tag formatting & round-trip parsing (v1.19.0)
        from payroll.roster.image import _daily_hours_tag, _fmt_hours

        self.assertEqual(_fmt_hours(7.25), "7.25h")
        self.assertEqual(_fmt_hours(12.75), "12.75h")
        self.assertEqual(_daily_hours_tag({"shift_text": "09:45-17:00", "shop_code": s1, "split_shop": "", "split_end": ""}, s1, s1), "7.25h")
        self.assertEqual(_daily_hours_tag(e4d, s1, s2), "本店 6.5h / 共 9.5h")
        self.assertEqual(_daily_hours_tag(e4d, None, s2), "9.5h")
        e1_hrs = _parse_cell_edit("08:15-17:45 (9.5h)", person, "retail", s1, shops)
        self.assertEqual((e1_hrs["shop_code"], e1_hrs["shift_text"]), (s1, "08:15-17:45"))
        e_free1 = _parse_cell_edit("9:15-13:45", person, "retail", s1, shops)
        self.assertEqual((e_free1["shop_code"], e_free1["shift_text"]), (s1, "09:15-13:45"))
        e_free2 = _parse_cell_edit("9:15 to 13:45", person, "retail", s1, shops)
        self.assertEqual((e_free2["shop_code"], e_free2["shift_text"]), (s1, "09:15-13:45"))

        # Verify extra-lunch shift override (e.g. 12:00-21:45 = 9.75h span with +15m lunch -> 9.5h net & 75m/80m lunch limit)
        from payroll.attendance.daka import extra_lunch_minutes, lunch_alerts_from_days
        from payroll.roster.store import effective_shift_hours, shift_extra_lunch_minutes

        ov_rules = {s1: {"ot_delta_overrides": {"12:00-21:45": 0.0}}}
        self.assertEqual(shift_extra_lunch_minutes("12:00-21:45", shop_code=s1, rules_by_shop=ov_rules), 15)
        self.assertEqual(effective_shift_hours("12:00-21:45", shop_code=s1, rules_by_shop=ov_rules), 9.5)
        self.assertEqual(effective_shift_hours("12:00-21:45", shop_code=s2, rules_by_shop=ov_rules), 9.75)
        self.assertEqual(_daily_hours_tag({"shift_text": "12:00-21:45", "shop_code": s1, "split_shop": "", "split_end": ""}, s1, s1, rules_by_shop=ov_rules), "9.5h")
        self.assertEqual(extra_lunch_minutes(s1, "12:00-21:45", rules_by_shop=ov_rules), 15)
        lunch_df = pd.DataFrame([
            # 75-min authorized lunch on extra-lunch shift -> NOT alerted!
            {"Date": "2026-12-28", "Name": "甲一", "Chosen shop": s1, "Roster cell": "12:00-21:45", "DAKA clocks": "上班 11:58、下班 15:00、上班 16:15、下班 21:45", "Rosters": s1},
            # 83-min lunch on extra-lunch shift (>80m) -> alerted with +8m over 75m!
            {"Date": "2026-12-29", "Name": "甲一", "Chosen shop": s1, "Roster cell": "12:00-21:45", "DAKA clocks": "上班 11:58、下班 15:00、上班 16:23、下班 21:45", "Rosters": s1},
        ])
        with patch("payroll.core.settings.roster_rules_config", return_value=ov_rules):
            alerts = lunch_alerts_from_days(lunch_df, limit=65)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(int(alerts.iloc[0]["午膳分鐘"]), 83)
        self.assertEqual(int(alerts.iloc[0]["超時(+分)"]), 8)
        e4d_hrs = _parse_cell_edit(
            f"{short_shop_name(s1)} 11:15-14:30 → {short_shop_name(s2)} 14:30-17:30 → {short_shop_name(s1)} 17:30-20:45 (9.5h)",
            person, "retail", None, shops,
        )
        self.assertEqual(e4d_hrs["split_end"], f"17:30|{s1}:20:45")
        e5 = _parse_cell_edit("", person, "retail", s1, shops)
        self.assertEqual(e5["shift_text"], "")

        fake_staff = pd.DataFrame([
            {
                "employee_no": "R001", "name_zh": "陳大文", "name_en": "CHAN TAI MAN",
                "status": "在職", "department": s1, "employment": "全職", "position": "店員",
                "sheet": "BG & MD", "roster_hint": "", "contract_end": "",
            },
            {
                "employee_no": "ESL999", "name_zh": "約滿測試", "name_en": "EXPIRED CONTRACT",
                "status": "在職", "department": s1, "employment": "24個月", "position": "麵包師傅",
                "sheet": "內地勞工", "roster_hint": "", "contract_end": "2026.11.28",
            },
        ])
        from payroll.roster.io import active_staff_roster
        active_dec = active_staff_roster(fake_staff, ref_year=2026, ref_month=12, week_start=date(2026, 12, 28))
        self.assertEqual([p["employee_no"] for p in active_dec], ["R001"])
        active_nov = active_staff_roster(fake_staff, ref_year=2026, ref_month=11, week_start=date(2026, 11, 23))
        self.assertEqual(sorted(p["employee_no"] for p in active_nov), ["ESL999", "R001"])

        # Verify transferred staff (updated department in staff.db + recent roster.db shifts at new shop)
        # immediately move to their new home_shop even when 3-month daily_facts still favor old shop!
        from collections import Counter
        xfer_staff = pd.DataFrame([
            {
                "employee_no": "B088", "name_zh": "調店測試", "name_en": "XFER TEST",
                "status": "在職", "department": s2, "employment": "全職", "position": "店員",
                "sheet": "BG & MD", "roster_hint": "", "contract_end": "",
            }
        ])
        upsert_shift("B088", "2026-12-28", roster_name="調店測試", pool="retail", home_shop=s2, shop_code=s2, shift_text="08:15-17:45")
        with patch("payroll.roster.io._facts_shop_counts", return_value={"調店測試": Counter({s1: 40, s2: 5})}):
            moved = active_staff_roster(xfer_staff, ref_year=2026, ref_month=12, week_start=date(2026, 12, 28))
            self.assertEqual(moved[0]["home_shop"], s2)
            # Also holds on the following week (Jan 4) before Jan 4 shifts are scheduled!
            moved_next = active_staff_roster(xfer_staff, ref_year=2027, ref_month=1, week_start=date(2027, 1, 4))
            self.assertEqual(moved_next[0]["home_shop"], s2)
        upsert_shift("R001", "2026-12-01", roster_name="陳大文", pool="retail", home_shop=s1, shop_code=s2, shift_text="08:45-18:15")

        def run_page():
            from app.views.roster import page_roster
            page_roster()

        with patch("app.views.roster.current_role", return_value="hr"), \
             patch("app.context._context", return_value=(info, False, None, fake_staff, None)):
            at = AppTest.from_function(run_page)
            at.run()
            self.assertFalse(at.exception)

            # Toggle WhatsApp copy box
            wa_btn = next(b for b in at.button if b.key == "mom-wa-btn-retail")
            wa_btn.click().run()
            self.assertFalse(at.exception)

            # Switch to Production pool and verify separated subgroups (shop bakeries vs central units)
            at.session_state["roster-pool"] = "production"
            at.run()
            self.assertFalse(at.exception)

            from app.views.roster import _production_subgroups
            subs = _production_subgroups([
                ("P1_Bread", "Shop 1 Bakery"),
                ("P2_Bread", "Shop 2 Bakery"),
                ("3F_Bread", "Central Bakery"),
                ("3F_Pastry", "Central Pastry"),
            ])
            self.assertEqual([k for k, _, _ in subs], ["shops", "3F_Bread", "3F_Pastry"])
            self.assertEqual([c for c, _ in subs[0][2]], ["P1_Bread", "P2_Bread"])
            self.assertEqual([c for c, _ in subs[1][2]], ["3F_Bread"])
            self.assertEqual([c for c, _ in subs[2][2]], ["3F_Pastry"])

    def test_hybrid_merge_3leg_attendance_auto_office_template_and_scoped_manager(self):
        """End-to-end test for v1.15.0:
        1) Hybrid cell-by-cell merge (Google Sheet + roster.db overlay)
        2) 3-leg split shift exact hours in days.py & zero false OT in attendance.py
        3) Auto Office (11F) Mon-Fri + HK Bank Holidays + per-staff override + leave override
        4) 1-click Monthly Blank Template (.xlsx) with active staff & updated dates
        5) Scoped `roster_manager` RBAC (locked to allowed shop, zero access to other pages)
        """
        from io import BytesIO
        from openpyxl import load_workbook
        from streamlit.testing.v1 import AppTest

        from payroll.attendance.attendance import run_attendance
        from payroll.attendance.days import scheduled_hours
        from payroll.roster.io import (
            build_blank_month_template_bytes,
            build_hybrid_shop_workbook,
            build_shop_workbook_bytes,
            office_default_shift_for_day,
        )
        from payroll.roster.store import save_office_schedule_config

        info_dec = parse_month("2026-12")
        shops = pool_shops("retail")
        s1, s2 = shops[0][0], shops[1][0]
        staff_list = [
            {
                "employee_no": "R10", "name_zh": "甲一", "name_en": "ALPHA",
                "roster_hint": "", "roster_name": "甲一", "display_name": "甲一",
                "pool": "retail", "home_shop": s1, "is_pt": False, "leave_date": "",
            },
            {
                "employee_no": "A01", "name_zh": "辦公室甲", "name_en": "OFFICE ALPHA",
                "roster_hint": "Office Alpha", "roster_name": "辦公室甲", "display_name": "辦公室甲 (Office Alpha)",
                "pool": "office", "home_shop": "11F", "is_pt": False, "leave_date": "",
            },
            {
                "employee_no": "A02", "name_zh": "辦公室乙", "name_en": "OFFICE BETA",
                "roster_hint": "Office Beta", "roster_name": "辦公室乙", "display_name": "辦公室乙 (Office Beta)",
                "pool": "office", "home_shop": "11F", "is_pt": False, "leave_date": "",
            },
        ]

        # 1. Seed a Google Sheet workbook with Dec 10 + Dec 31 (old value)
        gs_path = Path(self.tmp.name) / "gs_s1_dec.xlsx"
        gs_shifts = [
            {"employee_no": "R10", "roster_name": "甲一", "home_shop": s1, "work_date": "2026-12-10", "shop_code": s1, "shift_text": "08:15-17:45", "split_shop": "", "split_end": ""},
            {"employee_no": "R10", "roster_name": "甲一", "home_shop": s1, "work_date": "2026-12-31", "shop_code": s1, "shift_text": "08:15-17:45", "split_shop": "", "split_end": ""},
        ]
        gs_path.write_bytes(build_shop_workbook_bytes(info_dec, s1, gs_shifts, staff_list=staff_list))

        # Overlay Dec 31 in roster.db with a 3-leg return-to-shop shift (11:15-20:45 = 9.5h)
        db_shifts = [
            {
                "employee_no": "R10", "roster_name": "甲一", "pool": "retail", "home_shop": s1,
                "work_date": "2026-12-31", "shop_code": s1, "shift_text": "11:15-14:30",
                "split_shop": s2, "split_end": f"17:30|{s1}:20:45",
            }
        ]
        xlsx_b, merged_cells, used_ov = build_hybrid_shop_workbook(
            info_dec, s1, google_path=gs_path, staff_list=staff_list, month_shifts=db_shifts,
        )
        self.assertTrue(used_ov)
        by_dt = {c["date"]: c["roster"] for c in merged_cells if c["name"] == "甲一"}
        # Dec 10 preserved from Google Sheet; Dec 31 overlaid from roster.db with full 3-leg string!
        self.assertEqual(by_dt["2026-12-10"], "08:15-17:45")
        self.assertIn("11:15-14:30", by_dt["2026-12-31"])
        self.assertIn("14:30-17:30", by_dt["2026-12-31"])
        self.assertIn("17:30-20:45", by_dt["2026-12-31"])

        # 2. Verify days.py scheduled_hours == 9.5h AND run_attendance() computes 0 false OT on clock-out 20:45!
        self.assertEqual(scheduled_hours(by_dt["2026-12-31"]), "9.5")
        rosters_root = Path(self.tmp.name) / "rosters_root"
        (rosters_root / s1).mkdir(parents=True, exist_ok=True)
        (rosters_root / s1 / f"{s1}_roaster_2026_Dec.xlsx").write_bytes(xlsx_b)
        daka_csv = Path(self.tmp.name) / "daka.csv"
        daka_csv.write_text(
            f"姓名,部門,工號,日期,上班,上班位置,下班,下班位置\n"
            f"甲一,{s1},R10,2026-12-10,08:15,{s1},17:45,{s1}\n"
            f"甲一,{s1},R10,2026-12-11,08:15,{s1},17:45,{s1}\n"
            f"甲一,{s1},R10,2026-12-12,08:15,{s1},17:45,{s1}\n"
            f"甲一,{s1},R10,2026-12-13,08:15,{s1},17:45,{s1}\n"
            f"甲一,{s1},R10,2026-12-14,08:15,{s1},17:45,{s1}\n"
            f"甲一,{s1},R10,2026-12-31,11:15,{s1},20:45,{s1}\n",
            encoding="utf-8-sig",
        )
        out_xlsx = Path(self.tmp.name) / "att_out.xlsx"
        facts_df = run_attendance(daka_csv, rosters_root, "12月", out_xlsx)
        f10 = facts_df[(facts_df["date"].astype(str) == "2026-12-10") & (facts_df["name"].astype(str) == "甲一")]
        self.assertEqual(len(f10), 1)
        self.assertEqual(float(f10.iloc[0]["ot_hours"] or 0), 0.0)
        f31 = facts_df[(facts_df["date"].astype(str) == "2026-12-31") & (facts_df["name"].astype(str) == "甲一")]
        self.assertEqual(len(f31), 1)
        self.assertEqual(float(f31.iloc[0]["ot_hours"] or 0), 0.0)
        self.assertEqual(int(f31.iloc[0]["late_mins"] or 0), 0)
        self.assertEqual(int(f31.iloc[0]["early_mins"] or 0), 0)

        # 3. Auto Office (11F): Mon-Fri default 09:00-18:00, A01 override 08:00-17:00, Jan 1 PH & Sat/Sun -> 休假
        save_office_schedule_config(default_shift="09:00-18:00", staff_overrides={"A01": "08:00-17:00"})
        self.assertEqual(office_default_shift_for_day("A01", date(2027, 1, 4)), "08:00-17:00")
        self.assertEqual(office_default_shift_for_day("A02", date(2027, 1, 4)), "09:00-18:00")
        self.assertEqual(office_default_shift_for_day("A01", date(2027, 1, 1)), "休假")  # HK Bank Holiday
        self.assertEqual(office_default_shift_for_day("A02", date(2027, 1, 2)), "休假")  # Saturday

        info_jan = parse_month("2027-01")
        off_db = [
            {
                "employee_no": "A02", "roster_name": "辦公室乙", "pool": "office", "home_shop": "11F",
                "work_date": "2027-01-05", "shop_code": "11F", "shift_text": "年假",
                "split_shop": "", "split_end": "",
            }
        ]
        _ox, off_cells, off_ov = build_hybrid_shop_workbook(
            info_jan, "11F", google_path=None, staff_list=staff_list, month_shifts=off_db,
        )
        self.assertTrue(off_ov)
        off_a02 = {c["date"]: c["roster"] for c in off_cells if "Beta" in c["name"] or "辦公室乙" in c["name"]}
        self.assertEqual(off_a02["2027-01-01"], "休假")
        self.assertEqual(off_a02["2027-01-04"], "09:00-18:00")
        self.assertEqual(off_a02["2027-01-05"], "年假")

        # 4. 1-click Monthly Blank Template (.xlsx) for Jan 2027
        tpl_bytes = build_blank_month_template_bytes(2027, 1, s1, staff_list=staff_list)
        wb_tpl = load_workbook(BytesIO(tpl_bytes))
        self.assertIn("1月", wb_tpl.sheetnames)
        ws_tpl = wb_tpl["1月"]
        names_in_tpl = [ws_tpl.cell(r, 1).value for r in range(1, ws_tpl.max_row + 1)]
        self.assertIn("甲一", names_in_tpl)
        self.assertNotIn("辦公室甲", names_in_tpl)

        # 5. Scoped `roster_manager` RBAC: locked to s1, no department selector, no private balance columns
        fake_staff = pd.DataFrame([
            {
                "employee_no": "R10", "name_zh": "甲一", "name_en": "ALPHA",
                "status": "在職", "department": s1, "employment": "全職", "position": "店員",
                "sheet": "BG & MD", "roster_hint": "", "contract_end": "",
            }
        ])

        def run_mgr_page():
            from app.views.roster import page_roster
            page_roster()

        with patch("app.views.roster.current_role", return_value="roster_manager"), \
             patch("app.views.roster.allowed_shops", return_value=[s1]), \
             patch("app.context._context", return_value=(info_dec, False, None, fake_staff, None)):
            at = AppTest.from_function(run_mgr_page)
            at.run()
            self.assertFalse(at.exception)
            # Scoped manager must NOT see the department switcher (`roster-pool`) or AI button!
            self.assertFalse(any(getattr(w, "key", "") == "roster-pool" for w in at.segmented_control))
            self.assertFalse(any("AI 智能" in str(b.label) for b in at.button))

    def test_v116_daka_wrong_button_ot_ledger_baselines_fuse_guard_and_office_dec(self):
        """End-to-end test for v1.16.0:
        1. Wrong-button DAKA recovery (`上班.2` late clock-out & `下班` morning quick re-tap) without breaking missed-in detection.
        2. DAKA-verified `compute_ot_ledger()` with early shift swap, early-off, cross-shop cover, same-shop OT floor,
           broken-shift guard, `ot_day_overrides` 1-click lock, and `ot_baselines` cutoff lock.
        3. Hybrid sync FUSE guard (corrupt/transient zip raises instead of wiping Dec 1-27) + Dec 2026 Office passthrough
           + Jan 2027 Office director exclusion & `join_date` filter.
        4. Upgraded `open_balances_dialog()` UI smoke test & crisp `->` arrow in PDF/JPEG formatting.
        """
        from datetime import timedelta
        from payroll.attendance.attendance import xiaban
        from payroll.attendance.daka import _pair_punches
        from payroll.roster.history import compute_ot_ledger
        from payroll.roster.image import _format_ot_cell
        from payroll.roster.io import build_hybrid_shop_workbook, build_shop_workbook_bytes
        from payroll.roster.store import bulk_save_ot_baselines, upsert_ot_day_override

        # 1. Wrong-button DAKA recovery in _pair_punches & xiaban
        cols = ["姓名", "日期", "上班", "上班位置", "下班", "下班位置", "上班.1", "上班位置.1", "下班.1", "下班位置.1", "上班.2", "上班位置.2", "下班.2", "下班位置.2"]
        # Case A: tapped 上班.2 at 21:15 at second shop after 下班.1 = 18:02
        vals_late = ["甲一", "2026/12/21", "8:18", "ShopA", "13:02", "ShopA", "13:59", "ShopA", "18:02", "ShopA", "21:15", "ShopB", "", ""]
        ci, ip, co, op = _pair_punches(cols, vals_late)
        self.assertEqual((ci, co, op), ("8:18", "21:15", "ShopB"))
        self.assertEqual(xiaban(pd.DataFrame([dict(zip(cols, vals_late))])), ["21:15"])

        # Case B: morning wrong-button tap (下班 8:53 then 上班.1 8:56)
        vals_morn = ["甲一", "2026/12/20", "", "", "8:53", "ShopA", "8:56", "ShopA", "13:16", "ShopA", "14:14", "ShopA", "17:20", "ShopA"]
        ci2, _ip2, co2, _op2 = _pair_punches(cols, vals_morn)
        self.assertEqual((ci2, co2), ("8:53", "17:20"))

        # Case C: genuine forgotten morning clock-in (lunch out 13:06 -> back 14:01 -> leave 16:17) stays empty in!
        vals_miss = ["甲一", "2026/12/19", "", "", "13:06", "ShopA", "14:01", "ShopA", "16:17", "ShopA", "", "", "", ""]
        ci3, _ip3, co3, _op3 = _pair_punches(cols, vals_miss)
        self.assertEqual((ci3, co3), ("", "16:17"))

        # Case D: 3-punch forgot evening out (07:30 in, 12:00 out, 13:00 in) must NOT promote 13:00 to clock-out!
        vals_3p = ["甲一", "2026/12/09", "7:30", "ShopA", "12:00", "ShopA", "13:00", "ShopA", "", "", "", "", "", ""]
        ci4, _ip4, co4, _op4 = _pair_punches(cols, vals_3p)
        self.assertEqual((ci4, co4), ("7:30", "12:00"))

        # 2. DAKA-verified compute_ot_ledger + overrides + locked baselines
        shops = pool_shops("retail")
        s1, s2 = shops[0][0], shops[1][0]
        person = {
            "employee_no": "R99", "name_zh": "甲一", "name_en": "ALPHA",
            "roster_hint": "", "roster_name": "甲一", "display_name": "甲一",
            "pool": "retail", "home_shop": s1, "is_pt": False, "leave_date": "",
        }
        hist = {
            # Early shift swap: roster 13:45-21:15 (-2h) vs DAKA 11:39-21:15 -> 0h
            ("R99", "2026-12-18"): {"employee_no": "R99", "work_date": "2026-12-18", "shop_code": s1, "shift_text": "13:45-21:15", "split_shop": "", "split_end": ""},
            # Early-off comp: roster 07:45-17:15 (0h) vs DAKA 07:43-15:18 -> -2h
            ("R99", "2026-12-19"): {"employee_no": "R99", "work_date": "2026-12-19", "shop_code": s1, "shift_text": "07:45-17:15", "split_shop": "", "split_end": ""},
            # Cross-shop late cover: roster 08:30-18:00 (0h) vs DAKA 08:18 s1 -> 21:15 s2 -> +3.25h
            ("R99", "2026-12-21"): {"employee_no": "R99", "work_date": "2026-12-21", "shop_code": s1, "shift_text": "08:30-18:00", "split_shop": "", "split_end": ""},
            # Same-shop late +54m -> +0.5h (30m floor)
            ("R99", "2026-12-22"): {"employee_no": "R99", "work_date": "2026-12-22", "shop_code": s1, "shift_text": "07:45-17:15", "split_shop": "", "split_end": ""},
            # Normal +28m cleanup (<30m threshold) -> 0h matched!
            ("R99", "2026-12-23"): {"employee_no": "R99", "work_date": "2026-12-23", "shop_code": s1, "shift_text": "11:45-21:15", "split_shop": "", "split_end": ""},
            # Broken shift (>120m gap) -> kept at roster 0h, flagged for review!
            ("R99", "2026-12-25"): {"employee_no": "R99", "work_date": "2026-12-25", "shop_code": s1, "shift_text": "16:30-21:45", "split_shop": "", "split_end": ""},
        }
        daka_idx = {
            "loaded_months": {(2026, 12)},
            "by_exact": {},
            "by_zh": {
                "甲一": {
                    "2026-12-18": {"in": "11:39", "out": "21:15", "in_place": s1, "out_place": s1, "in_code": s1, "out_code": s1, "clocks": [("上班", "11:39"), ("下班", "14:10"), ("上班", "15:00"), ("下班", "21:15")]},
                    "2026-12-19": {"in": "7:43", "out": "15:18", "in_place": s1, "out_place": s1, "in_code": s1, "out_code": s1, "clocks": [("上班", "7:43"), ("下班", "12:44"), ("上班", "13:39"), ("下班", "15:18")]},
                    "2026-12-21": {"in": "8:18", "out": "21:15", "in_place": s1, "out_place": s2, "in_code": s1, "out_code": s2, "clocks": [("上班", "8:18"), ("下班", "13:02"), ("上班", "13:59"), ("下班", "18:02"), ("上班", "21:15")]},
                    "2026-12-22": {"in": "7:24", "out": "18:09", "in_place": s1, "out_place": s1, "in_code": s1, "out_code": s1, "clocks": [("上班", "7:24"), ("下班", "12:13"), ("上班", "13:05"), ("下班", "18:09")]},
                    "2026-12-23": {"in": "11:27", "out": "21:43", "in_place": s1, "out_place": s1, "in_code": s1, "out_code": s1, "clocks": [("上班", "11:27"), ("下班", "14:20"), ("上班", "15:15"), ("下班", "21:43")]},
                    "2026-12-25": {"in": "8:25", "out": "21:45", "in_place": s1, "out_place": s1, "in_code": s1, "out_code": s1, "clocks": [("上班", "8:25"), ("下班", "10:16"), ("上班", "14:58"), ("下班", "21:45")]},
                }
            },
        }
        wk_dec28 = [date(2026, 12, 28) + timedelta(days=i) for i in range(7)]
        res = compute_ot_ledger([person], wk_dec28, historical_shifts=hist, daka_index=daka_idx, today_date=date(2026, 12, 28))
        b = res["R99"]
        # 0 (12/18) - 2.0 (12/19) + 3.25 (12/21) + 0.5 (12/22) + 0 (12/23) + 0 (12/25 broken) = +1.75h
        self.assertEqual(b["ot_balance"], 1.75)
        self.assertEqual(b["ot_unreviewed_count"], 5)  # 12/18, 12/19, 12/21, 12/22, 12/25 (NOT 12/23!)

        # Confirm 12/22 override to +1.0h -> balance becomes +2.25h, unreviewed drops to 4
        upsert_ot_day_override("R99", "2026-12-22", delta_hours=1.0, source_choice="manual", reason="核對")
        res2 = compute_ot_ledger([person], wk_dec28, historical_shifts=hist, daka_index=daka_idx, today_date=date(2026, 12, 28))
        self.assertEqual(res2["R99"]["ot_balance"], 2.25)
        self.assertEqual(res2["R99"]["ot_unreviewed_count"], 4)

        # Lock verified baseline as of 2026-12-27 = +3.25h -> older Dec shifts stay visible as pre_baseline history,
        # while live balance stays locked at 3.25h and unreviewed = 0!
        bulk_save_ot_baselines([{"employee_no": "R99", "as_of_date": "2026-12-27", "balance_hours": 3.25, "note": "核對基準"}])
        res3 = compute_ot_ledger([person], wk_dec28, historical_shifts=hist, daka_index=daka_idx, today_date=date(2026, 12, 28))
        self.assertEqual(res3["R99"]["ot_balance"], 3.25)
        self.assertEqual(res3["R99"]["ot_baseline_date"], "2026-12-27")
        self.assertEqual(res3["R99"]["ot_unreviewed_count"], 0)
        pre_rows = [d for d in res3["R99"]["ot_ledger_days"] if d.get("pre_baseline")]
        self.assertTrue(len(pre_rows) >= 6)

        # Crisp PDF/JPEG arrow format preserves quarter-hours without ambiguous dash
        txt_ot, _col_ot = _format_ot_cell((1.25, -2.75))
        self.assertEqual(txt_ot, "+1.25 -> -2.75h")

        # 3. Hybrid sync FUSE guard + Office Dec passthrough + Jan director exclusion & join_date
        info_dec = parse_month("2026-12")
        bad_zip = Path(self.tmp.name) / "corrupt_gs.xlsx"
        bad_zip.write_bytes(b"not a zip file")
        with self.assertRaises(Exception):
            build_hybrid_shop_workbook(
                info_dec, s1, google_path=bad_zip, staff_list=[person],
                month_shifts=[{"employee_no": "R99", "roster_name": "甲一", "pool": "retail", "home_shop": s1, "work_date": "2026-12-31", "shop_code": s1, "shift_text": "08:15-17:45", "split_shop": "", "split_end": ""}],
            )

        off_staff = [
            {"employee_no": "A001", "name_zh": "董事甲", "name_en": "DIR", "roster_hint": "Dir", "roster_name": "董事甲", "display_name": "董事甲", "pool": "office", "home_shop": "11F", "is_pt": False, "status": "", "employment": "", "join_date": "", "leave_date": ""},
            {"employee_no": "A002", "name_zh": "辦公室甲", "name_en": "OFFICE ALPHA", "roster_hint": "Office Alpha", "roster_name": "辦公室甲", "display_name": "辦公室甲", "pool": "office", "home_shop": "11F", "is_pt": False, "status": "在職", "employment": "全職", "join_date": "2027-01-10", "leave_date": ""},
        ]
        # Dec 2026 11F with existing Google Sheet and 0 roster.db rows -> untouched passthrough (used_ov=False)!
        gs_off = Path(self.tmp.name) / "gs_off_dec.xlsx"
        gs_off.write_bytes(build_shop_workbook_bytes(
            info_dec, "11F",
            [{"employee_no": "A002", "roster_name": "Office Alpha", "home_shop": "11F", "work_date": "2026-12-10", "shop_code": "11F", "shift_text": "09:00-18:00", "split_shop": "", "split_end": ""}],
            staff_list=off_staff,
        ))
        _ox0, _oc0, ov_dec_off = build_hybrid_shop_workbook(info_dec, "11F", google_path=gs_off, staff_list=off_staff, month_shifts=[])
        self.assertFalse(ov_dec_off)

        # Jan 2027 11F with NO Google Sheet -> Auto-Office skips blank-status/employment director A001 & respects join_date=2027-01-10!
        info_jan = parse_month("2027-01")
        _ox1, oc1, ov_jan_off = build_hybrid_shop_workbook(info_jan, "11F", google_path=None, staff_list=off_staff, month_shifts=[])
        self.assertTrue(ov_jan_off)
        names_jan = {c["name"] for c in oc1}
        self.assertNotIn("Dir", names_jan)
        self.assertNotIn("董事甲", names_jan)
        dates_a002 = sorted(c["date"] for c in oc1 if "Alpha" in c["name"] or "辦公室甲" in c["name"])
        self.assertTrue(dates_a002 and dates_a002[0] == "2027-01-10")

        # 4. Smoke-test upgraded open_balances_dialog (both tabs render without exceptions)
        from streamlit.testing.v1 import AppTest

        def run_bal_dialog():
            from datetime import date, timedelta
            import pandas as pd
            from app.views.roster_ai_ui import open_balances_dialog
            from payroll.roster.store import pool_shops
            sc_use = pool_shops("retail")[0][0]
            wk = [date(2026, 12, 28) + timedelta(days=i) for i in range(7)]
            p_list = [{
                "employee_no": "R99", "name_zh": "甲一", "name_en": "ALPHA",
                "roster_hint": "", "roster_name": "甲一", "display_name": "甲一",
                "pool": "retail", "home_shop": sc_use, "is_pt": False, "leave_date": "",
            }]
            open_balances_dialog(wk, p_list, pd.DataFrame(), pool="retail")

        at_bal = AppTest.from_function(run_bal_dialog)
        at_bal.run()
        self.assertFalse(at_bal.exception)

    def test_v117_frozen_exclusion_usual_shift_monthly_calendar_and_mobile_manager(self):
        """End-to-end test for v1.17.0:
        1. `active_staff_roster()` automatically excludes `frozen_status()` staff and respects `leave_date`.
        2. `infer_usual_shifts_for_shop()` picks each colleague's #1 most frequent shift.
        3. `render_monthly_roster_jpeg/pdf()` & `render_monthly_leave_calendar_jpeg/pdf()` produce
           valid JPEG & PDF bytes for both `include_pt=False` and `include_pt=True`, respecting `leave_date`.
        4. Phone-first `roster_manager` 3-tab UI (`📱 排更`, `🗓️ 休假月曆`, `📤 匯出／分享`) renders
           cleanly, saves shifts & PT multi-day / holiday entries to `roster.db`, and enforces strict scope.
        """
        from streamlit.testing.v1 import AppTest

        from payroll.roster.image import (
            render_monthly_leave_calendar_jpeg,
            render_monthly_leave_calendar_pdf,
            render_monthly_roster_jpeg,
            render_monthly_roster_pdf,
            summarize_month_roster,
        )
        from payroll.roster.io import active_staff_roster, infer_usual_shifts_for_shop

        prod_shops = pool_shops("production")
        shop_use = prod_shops[0][0]
        fake_staff = pd.DataFrame([
            {
                "employee_no": "P001", "name_zh": "甲師傅", "name_en": "BAKER ONE",
                "status": "在職", "department": shop_use, "employment": "全職", "position": "麵包師傅",
                "sheet": "BG & MD", "roster_hint": "", "join_date": "", "leave_date": "", "contract_end": "",
            },
            {
                "employee_no": "P002", "name_zh": "乙師傅", "name_en": "BAKER TWO",
                "status": "在職", "department": shop_use, "employment": "全職", "position": "麵包師傅",
                "sheet": "BG & MD", "roster_hint": "", "join_date": "", "leave_date": "2027-01-10", "contract_end": "",
            },
            {
                "employee_no": "P003", "name_zh": "丙凍結", "name_en": "FROZEN WORKER",
                "status": "在職", "department": shop_use, "employment": "全職", "position": "麵包師傅",
                "sheet": "BG & MD", "roster_hint": "", "join_date": "", "leave_date": "", "contract_end": "",
            },
            {
                "employee_no": "PT01", "name_zh": "丁兼職", "name_en": "PT HELPER",
                "status": "在職", "department": shop_use, "employment": "兼職", "position": "生產助理",
                "sheet": "BG & MD", "roster_hint": "", "join_date": "", "leave_date": "", "contract_end": "",
            },
        ])

        # 1. Frozen staff (P003) excluded automatically; resigned P002 included on Jan 4 but excluded on Jan 11
        with patch("payroll.roster.io.frozen_status", return_value={"P003": "工傷，狀況凍結"}), \
             patch("payroll.roster.io._facts_shop_counts", return_value={}):
            ppl_jan04 = active_staff_roster(fake_staff, ref_year=2027, ref_month=1, week_start=date(2027, 1, 4))
            self.assertEqual(sorted(p["employee_no"] for p in ppl_jan04), ["P001", "P002", "PT01"])
            ppl_jan11 = active_staff_roster(fake_staff, ref_year=2027, ref_month=1, week_start=date(2027, 1, 11))
            self.assertEqual(sorted(p["employee_no"] for p in ppl_jan11), ["P001", "PT01"])

        # 2. Seed Jan 2027 shifts (working + rest + annual + sick + statutory + post-leave-date noise)
        bulk_upsert_shifts([
            {"employee_no": "P001", "work_date": "2027-01-01", "roster_name": "甲師傅", "pool": "production", "home_shop": shop_use, "shop_code": shop_use, "shift_text": "勞工假"},
            {"employee_no": "P001", "work_date": "2027-01-04", "roster_name": "甲師傅", "pool": "production", "home_shop": shop_use, "shop_code": shop_use, "shift_text": "05:30-15:00"},
            {"employee_no": "P001", "work_date": "2027-01-05", "roster_name": "甲師傅", "pool": "production", "home_shop": shop_use, "shop_code": shop_use, "shift_text": "05:30-15:00"},
            {"employee_no": "P001", "work_date": "2027-01-06", "roster_name": "甲師傅", "pool": "production", "home_shop": shop_use, "shop_code": shop_use, "shift_text": "休假"},
            {"employee_no": "P001", "work_date": "2027-01-07", "roster_name": "甲師傅", "pool": "production", "home_shop": shop_use, "shop_code": shop_use, "shift_text": "年假"},
            {"employee_no": "P002", "work_date": "2027-01-04", "roster_name": "乙師傅", "pool": "production", "home_shop": shop_use, "shop_code": shop_use, "shift_text": "06:30-16:00"},
            {"employee_no": "P002", "work_date": "2027-01-05", "roster_name": "乙師傅", "pool": "production", "home_shop": shop_use, "shop_code": shop_use, "shift_text": "病假"},
            # After P002 leave_date (2027-01-10) -> must be ignored in summary!
            {"employee_no": "P002", "work_date": "2027-01-15", "roster_name": "乙師傅", "pool": "production", "home_shop": shop_use, "shop_code": shop_use, "shift_text": "休假"},
            {"employee_no": "PT01", "work_date": "2027-01-04", "roster_name": "丁兼職 (PT)", "pool": "production", "home_shop": shop_use, "shop_code": shop_use, "shift_text": "07:30-13:00"},
            {"employee_no": "PT01", "work_date": "2027-01-06", "roster_name": "丁兼職 (PT)", "pool": "production", "home_shop": shop_use, "shop_code": shop_use, "shift_text": "休假"},
        ])
        m_shifts = load_month_shifts(2027, 1, pool="production")

        usual = infer_usual_shifts_for_shop(shop_use, ppl_jan04, ref_year=2027, ref_month=1)
        self.assertEqual(usual.get("P001"), "05:30-15:00")
        self.assertEqual(usual.get("P002"), "06:30-16:00")
        self.assertEqual(usual.get("PT01"), "07:30-13:00")

        # 3. Verify monthly summary counts (FT-only vs FT+PT, leave_date cutoff enforced!)
        sum_ft = summarize_month_roster(2027, 1, shop_use, ppl_jan04, m_shifts, include_pt=False)
        self.assertEqual([r["employee_no"] for r in sum_ft], ["P001", "P002"])
        by_e = {r["employee_no"]: r for r in sum_ft}
        self.assertEqual((by_e["P001"]["rest"], by_e["P001"]["al"], by_e["P001"]["sh"], by_e["P001"]["work_days"]), (1, 1, 1, 2))
        self.assertEqual((by_e["P002"]["sick"], by_e["P002"]["rest"], by_e["P002"]["work_days"]), (1, 0, 1))
        sum_all = summarize_month_roster(2027, 1, shop_use, ppl_jan04, m_shifts, include_pt=True)
        self.assertEqual([r["employee_no"] for r in sum_all], ["P001", "P002", "PT01"])

        # Verify Monthly Roster & HR Rest-Day Calendar JPEG/PDF outputs
        m_jpg = render_monthly_roster_jpeg(2027, 1, shop_use, ppl_jan04, m_shifts)
        m_pdf = render_monthly_roster_pdf(2027, 1, shop_use, ppl_jan04, m_shifts)
        self.assertTrue(m_jpg.startswith(b"\xff\xd8\xff") and len(m_jpg) > 20_000)
        self.assertTrue(m_pdf.startswith(b"%PDF-") and len(m_pdf) > 20_000)

        for inc_pt in (False, True):
            c_jpg = render_monthly_leave_calendar_jpeg(2027, 1, shop_use, ppl_jan04, m_shifts, include_pt=inc_pt)
            c_pdf = render_monthly_leave_calendar_pdf(2027, 1, shop_use, ppl_jan04, m_shifts, include_pt=inc_pt)
            self.assertTrue(c_jpg.startswith(b"\xff\xd8\xff") and len(c_jpg) > 20_000)
            self.assertTrue(c_pdf.startswith(b"%PDF-") and len(c_pdf) > 20_000)

        # 4. Whole-month phone-first `roster_manager` UI (v1.18.0):
        #    - Persistent staff_default_shifts override
        #    - FT default-working 1-tap full-month init + tap-to-toggle holiday
        #    - PT Option A (starts blank -> tap dates to toggle working)
        #    - Classic Google-Sheet whole-month table ('sheet'), daily check ('day'), HR calendar, JPEG-only exports
        from payroll.roster.store import load_staff_default_shifts, save_staff_default_shifts

        save_staff_default_shifts(shop_use, {"PT01": "08:30-17:00"})
        self.assertEqual(load_staff_default_shifts(shop_use).get("PT01"), "08:30-17:00")
        usual_ov = infer_usual_shifts_for_shop(shop_use, ppl_jan04, ref_year=2027, ref_month=1)
        self.assertEqual(usual_ov.get("PT01"), "08:30-17:00")

        # Verify `_effective_month_shifts()` auto-fills FT defaults for immediate JPEG/table display
        # even when roster.db is completely empty (PT stays blank; resigned P002 stops at 2027-01-10!)
        from app.views.roster_mobile import _effective_month_shifts

        eff_list, eff_map = _effective_month_shifts(2027, 1, shop_use, "production", ppl_jan04, [], usual_ov)
        self.assertEqual(eff_map[("P001", "2027-01-15")]["shift_text"], "05:30-15:00")
        self.assertEqual(eff_map[("P002", "2027-01-10")]["shift_text"], "06:30-16:00")
        self.assertNotIn(("P002", "2027-01-11"), eff_map)
        self.assertNotIn(("PT01", "2027-01-15"), eff_map)
        self.assertEqual(len(eff_list), 31 + 10)

        info_jan = parse_month("2027-01")

        def run_mobile_mgr():
            from app.views.roster import page_roster
            page_roster()

        with patch("app.views.roster.current_role", return_value="roster_manager"), \
             patch("app.views.roster.allowed_shops", return_value=[shop_use]), \
             patch("app.context._context", return_value=(info_jan, False, None, fake_staff, None)), \
             patch("payroll.roster.io.frozen_status", return_value={"P003": "工傷，狀況凍結"}), \
             patch("payroll.roster.io._facts_shop_counts", return_value={}):
            at = AppTest.from_function(run_mobile_mgr)
            at.session_state["mob-cal-ym"] = (2027, 1)
            at.run()
            self.assertFalse(at.exception)
            # Strict RBAC: no department switcher, no AI button
            self.assertFalse(any(getattr(w, "key", "") == "roster-pool" for w in at.segmented_control))
            self.assertFalse(any("AI 智能" in str(b.label) for b in at.button))

            # First holiday tap on P001 (2027-01-20) automatically fills ALL blank FT working days for the month
            # (NOT PT01, NOT frozen P003, NOT past P002 leave_date 1/10) AND sets P001 1/20 = '休假'!
            day_btn = next(b for b in at.button if b.key == "mob-calbtn-P001-2027-01-20")
            day_btn.click().run()
            self.assertFalse(at.exception)
            after_tap = load_month_shifts(2027, 1, pool="production")
            p001_dates = {r["work_date"]: r["shift_text"] for r in after_tap if r["employee_no"] == "P001"}
            p002_dates = {r["work_date"]: r["shift_text"] for r in after_tap if r["employee_no"] == "P002"}
            pt01_dates = {r["work_date"]: r["shift_text"] for r in after_tap if r["employee_no"] == "PT01"}
            self.assertEqual(len(p001_dates), 31)
            self.assertEqual(p001_dates["2027-01-20"], "休假")
            self.assertEqual(p001_dates["2027-01-21"], "05:30-15:00")
            self.assertEqual(p002_dates["2027-01-09"], "06:30-16:00")
            self.assertNotIn("2027-01-11", p002_dates)  # past P002 leave_date (2027-01-10)
            self.assertNotIn("2027-01-20", pt01_dates)  # Option A: PT stays blank unless tapped!
            self.assertFalse(any(r["employee_no"] == "P003" for r in after_tap))

            # PT Option A: switch pill to PT01, tap 2027-01-20 -> sets fixed PT shift ('08:30-17:00')!
            at.session_state[f"mob-emp-pills-{shop_use}"] = "PT01"
            at.run()
            self.assertFalse(at.exception)
            pt_btn = next(b for b in at.button if b.key == "mob-calbtn-PT01-2027-01-20")
            pt_btn.click().run()
            self.assertFalse(at.exception)
            pt_after = {r["work_date"]: r["shift_text"] for r in load_month_shifts(2027, 1, pool="production") if r["employee_no"] == "PT01"}
            self.assertEqual(pt_after["2027-01-20"], "08:30-17:00")

            # Tab 2: Classic Google-Sheet Whole-Month Table ('sheet') & Daily Coverage toggle
            at.session_state["mob-main-tab"] = "sheet"
            at.run()
            self.assertFalse(at.exception)
            at.session_state[f"mob-sheet-daychk-{shop_use}"] = True
            at.run()
            self.assertFalse(at.exception)

            # Tab 3 ('🖼️ 存圖') -> all 3 iPhone JPEG-only export modes (monthly, weekly, calendar)
            at.session_state["mob-main-tab"] = "export"
            at.run()
            self.assertFalse(at.exception)
            at.session_state[f"mob-exp-kind-{shop_use}"] = "weekly"
            at.run()
            self.assertFalse(at.exception)
            at.session_state[f"mob-exp-kind-{shop_use}"] = "calendar"
            at.run()
            self.assertFalse(at.exception)

        # Admin/HR 1-click Manager View Preview renders exact mobile UI & exits cleanly
        with patch("app.views.roster.current_role", return_value="admin"), \
             patch("app.access.managed_roster_shops", return_value=[shop_use]), \
             patch("app.context._context", return_value=(info_jan, False, None, fake_staff, None)), \
             patch("payroll.roster.io.frozen_status", return_value={"P003": "工傷，狀況凍結"}), \
             patch("payroll.roster.io._facts_shop_counts", return_value={}):
            at_adm = AppTest.from_function(run_mobile_mgr)
            at_adm.session_state["roster-mgr-preview-shop"] = shop_use
            at_adm.session_state["mob-cal-ym"] = (2027, 1)
            at_adm.run()
            self.assertFalse(at_adm.exception)
            exit_btn = next(b for b in at_adm.button if b.key == "roster-mgr-preview-exit")
            exit_btn.click().run()
            self.assertFalse(at_adm.exception)
            self.assertIsNone(at_adm.session_state["roster-mgr-preview-shop"] if "roster-mgr-preview-shop" in at_adm.session_state else None)

        # Unassigned shops (e.g. retail) cannot enter Manager View even if session/query asks
        with patch("app.views.roster.current_role", return_value="admin"), \
             patch("app.access.managed_roster_shops", return_value=[shop_use]), \
             patch("app.context._context", return_value=(info_jan, False, None, fake_staff, None)), \
             patch("payroll.roster.io.frozen_status", return_value={"P003": "工傷，狀況凍結"}), \
             patch("payroll.roster.io._facts_shop_counts", return_value={}):
            at_deny = AppTest.from_function(run_mobile_mgr)
            at_deny.session_state["roster-mgr-preview-shop"] = "SHOP_UNASSIGNED"
            at_deny.run()
            self.assertFalse(at_deny.exception)
            self.assertFalse(any(b.key == "roster-mgr-preview-exit" for b in at_deny.button))

    def test_holiday_cover_auto_swap_priority_revert_and_warnings(self):
        """Automatic holiday shift coverage: swap, priority conflict, revert, backup-off guard, and manual override."""
        from payroll.roster.store import holiday_cover_warnings, reconcile_holiday_cover

        shop = "SHOP_BAKE"
        rules_by_shop = {
            shop: {
                "holiday_cover_rules": [
                    {"off": "B01", "cover": "B03", "shift": "05:30-15:00", "label": "焗爐早更"},
                    {"off": "B02", "cover": "B03", "shift": "06:30-16:00", "label": "06:30早更"},
                ]
            }
        }
        people = [
            {"employee_no": "B01", "roster_name": "甲師傅", "name_zh": "甲師傅", "home_shop": shop, "is_pt": False},
            {"employee_no": "B02", "roster_name": "乙師傅", "name_zh": "乙師傅", "home_shop": shop, "is_pt": False},
            {"employee_no": "B03", "roster_name": "丙師傅", "name_zh": "丙師傅", "home_shop": shop, "is_pt": False},
        ]
        usual = {"B01": "05:30-15:00", "B02": "06:30-16:00", "B03": "07:00-16:30"}

        def _entry(emp, iso, txt):
            p = next(x for x in people if x["employee_no"] == emp)
            return {
                "employee_no": emp, "work_date": iso, "roster_name": p["roster_name"],
                "pool": "production", "home_shop": shop, "shop_code": shop,
                "shift_text": txt, "split_shop": "", "split_end": "", "note": "",
            }

        def _apply(state, pending):
            edits, auto_n, warn_n = reconcile_holiday_cover(
                shop, people, state, pending, usual, pool="production", rules_by_shop=rules_by_shop
            )
            nxt = dict(state)
            for e in edits:
                nxt[(e["employee_no"], e["work_date"])] = e
            return nxt, auto_n, warn_n

        d5, d6, d8 = "2027-01-05", "2027-01-06", "2027-01-08"
        state = {
            (emp, iso): _entry(emp, iso, usual[emp])
            for iso in (d5, d6, d8)
            for emp in ("B01", "B02", "B03")
        }

        # 1. B01 takes holiday on d5 -> B03 auto-takes 05:30-15:00
        state, auto_n, warn_n = _apply(state, [_entry("B01", d5, "休假")])
        self.assertEqual(state[("B03", d5)]["shift_text"], "05:30-15:00")
        self.assertTrue(auto_n)
        self.assertEqual(warn_n, [])
        self.assertEqual(holiday_cover_warnings(shop, [d5], people, state, usual, rules_by_shop=rules_by_shop), [])

        # 2. B02 takes annual leave on d6 -> B03 auto-takes 06:30-16:00
        state, auto_n, warn_n = _apply(state, [_entry("B02", d6, "年假")])
        self.assertEqual(state[("B03", d6)]["shift_text"], "06:30-16:00")
        self.assertTrue(auto_n)
        self.assertEqual(warn_n, [])

        # 3. B02 ALSO takes holiday on d5 (same day as B01!) -> B03 keeps priority 05:30-15:00 + conflict warning
        state, _auto_n, warn_n = _apply(state, [_entry("B02", d5, "休假")])
        self.assertEqual(state[("B03", d5)]["shift_text"], "05:30-15:00")
        self.assertTrue(any("06:30-16:00" in w for w in warn_n))
        live_w = holiday_cover_warnings(shop, [d5], people, state, usual, rules_by_shop=rules_by_shop)
        self.assertEqual(len(live_w), 1)

        # 4. B01 cancels holiday on d5 while B02 still off -> B03 auto-switches to 06:30-16:00 & warning clears
        state, auto_n, warn_n = _apply(state, [_entry("B01", d5, "05:30-15:00")])
        self.assertEqual(state[("B03", d5)]["shift_text"], "06:30-16:00")
        self.assertTrue(auto_n)
        self.assertEqual(warn_n, [])
        self.assertEqual(holiday_cover_warnings(shop, [d5], people, state, usual, rules_by_shop=rules_by_shop), [])

        # 5. B02 cancels holiday on d5 -> B03 auto-reverts to 07:00-16:30
        state, auto_n, warn_n = _apply(state, [_entry("B02", d5, "06:30-16:00")])
        self.assertEqual(state[("B03", d5)]["shift_text"], "07:00-16:30")
        self.assertTrue(auto_n)
        self.assertEqual(warn_n, [])

        # 6. B03 is ALREADY on holiday on d8, then B01 takes holiday -> keep B03 holiday & emit warning
        state, _a, _w = _apply(state, [_entry("B03", d8, "休假")])
        state, auto_n, warn_n = _apply(state, [_entry("B01", d8, "休假")])
        self.assertEqual(state[("B03", d8)]["shift_text"], "休假")
        self.assertEqual(auto_n, [])
        self.assertTrue(warn_n)
        self.assertEqual(len(holiday_cover_warnings(shop, [d8], people, state, usual, rules_by_shop=rules_by_shop)), 1)

        # 7. B03 cancels holiday on d8 while B01 is off -> B03 jumps directly to 05:30-15:00 & warning clears
        state, auto_n, warn_n = _apply(state, [_entry("B03", d8, "07:00-16:30")])
        self.assertEqual(state[("B03", d8)]["shift_text"], "05:30-15:00")
        self.assertTrue(auto_n)
        self.assertEqual(holiday_cover_warnings(shop, [d8], people, state, usual, rules_by_shop=rules_by_shop), [])

        # 8. Manual override on B03 while B01 is off -> respected, not overwritten
        state, auto_n, _w = _apply(state, [_entry("B03", d8, "08:00-17:30")])
        self.assertEqual(state[("B03", d8)]["shift_text"], "08:00-17:30")
        self.assertEqual(auto_n, [])

    def test_dated_roster_transfer_switches_home_shop_on_effective_date(self):
        """[roster_transfers] keeps staff at old shop before effective_date and switches home_shop on/after it."""
        import pandas as pd
        from payroll.roster.io import active_staff_roster

        shops = [c for c, _ in pool_shops("retail")]
        s_old = shops[0]
        s_new = shops[1] if len(shops) > 1 else shops[0]
        fake_staff = pd.DataFrame([
            {
                "employee_no": "R901",
                "name_zh": "調店同事",
                "name_en": "Mover",
                "roster_hint": "Mover",
                "department": s_old.replace("_", " - "),
                "position": "售貨員",
                "status": "在職",
                "employment": "全職",
                "join_date": "2024-01-01",
                "leave_date": "",
                "sheet": "零售",
            }
        ])
        transfer_cfg = {"R901": [{"shop": s_new, "effective_date": "2027-01-07"}]}
        with patch("payroll.roster.io.roster_transfers_config", return_value=transfer_cfg), \
             patch("payroll.roster.io._facts_shop_counts", return_value={}), \
             patch("payroll.roster.io.frozen_status", return_value={}):
            before = active_staff_roster(fake_staff, ref_year=2026, ref_month=12, week_start=date(2026, 12, 28))
            during = active_staff_roster(fake_staff, ref_year=2027, ref_month=1, week_start=date(2027, 1, 4))
            after = active_staff_roster(fake_staff, ref_year=2027, ref_month=1, week_start=date(2027, 1, 11))
            self.assertEqual(before[0]["home_shop"], s_old)
            self.assertEqual(before[0].get("transfer_shop", ""), "")
            # Mid-week transition (Jan 4-10 contains effective_date Jan 7): stays at s_old Jan 4-6,
            # switches day-exact to s_new on Jan 7-10!
            self.assertEqual(during[0]["home_shop"], s_old)
            if s_old != s_new:
                self.assertEqual(during[0].get("transfer_shop"), s_new)
                self.assertEqual(during[0].get("transfer_date"), "2027-01-07")
            # First full week after Jan 7 (Jan 11-17): permanently based at s_new
            self.assertEqual(after[0]["home_shop"], s_new)
            if s_old != s_new:
                self.assertIn(s_old, after[0]["usual_shops"])


if __name__ == "__main__":
    unittest.main()
