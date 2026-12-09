import streamlit as st

from app.components.cards import empty_state, page_header
from app.context import _context, _month_label, cached_step_status


def page_review():
    from payroll.core.history import is_issued
    info, readonly, draft, staff, table = _context(steps=True, edit=True)
    page_header("審核", _month_label(info["key"]), purpose="核對例外、兼職工時及午膳提示，批准後即可出糧。")
    if is_issued(info["key"]):
        empty_state("這個月已出糧", "已發出的糧單不會再審核。", "前往出糧下載檔案", "screens/payout.py")
        return
    status = cached_step_status(info, draft, staff, table)
    _review_panel(info, status, draft, readonly)


@st.fragment
def _review_panel(info, status, draft, readonly):
    from app.views.review_cards import step_problems
    step_problems(info, status, draft, readonly)
