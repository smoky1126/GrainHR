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


if __name__ == "__main__":
    unittest.main()
