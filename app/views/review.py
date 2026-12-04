import html
import os
from datetime import date, timedelta

import pandas as pd
import streamlit as st

from app.components.cards import callout, kpi, page_header, section
from app.components.chips import chip, chips, legend, stepper
from app.components.format import hk
from app.components.tables import style_days as _day_style
from app.components.theme import inject, show_logo
from app.lock import claim
from app.state import (
    default_scheme, format_pay_date, last_month, new_joiners, parse_pay_date, problem_people,
    roster_report, step_status, unlinked_roster_names,
)
from payroll.core.config import book_info, home, parse_month
from payroll.core.holidays import holiday_count, holiday_known
from payroll.core.labels import (
    BOOKS, MANUAL_PAY, NEW_JOINER, PAY_HEADINGS, SCHEME, SCHEME_STORED, SECTION, YES, chinese_note, show,
)
from payroll.core.money import bonus_rule_text
from payroll.pay.part_time import (
    PT_BOOKS, build_pt, pt_reference, save_pt_lines, set_pt_reference, summary_book, summary_name,
)
from payroll.pay.payroll import pay_sheet_rows
from payroll.pay.review import apply_pay, apply_pay_date, approve_all, save_one
from payroll.pay.run import _draft_from_facts, _pay_date, run_check, run_slips
from payroll.staff.staff import (
    add_new_joiner, ensure_pay_table, load_staff, pay_table_path, read_refs, set_batch, set_refs,
    suggested_batch,
)

from app.context import _context, _month_label

def page_review():
    from app.components.cards import empty_state
    from payroll.core.history import is_issued
    info, readonly, draft, staff, table = _context(steps=True, edit=True)
    page_header("審核", _month_label(info["key"]), purpose="核對遲到、加班和例外。批准後才能出糧。")
    if is_issued(info["key"]):
        empty_state("這個月已出糧", "已發出的糧單不會再審核。", "前往月份紀錄", "screens/records.py")
        return
    slips_ready = bool(st.session_state.get("slips_ready"))
    cached = st.session_state.get("pipeline-status")
    if cached and cached[0] == info["key"]:
        status = cached[1]
    else:
        status = step_status(info, draft, staff, table, slips_ready=slips_ready)
    _review_panel(info, status, draft, readonly)


@st.fragment
def _review_panel(info, status, draft, readonly):
    from app.views.review_cards import step_problems
    step_problems(info, status, draft, readonly)
