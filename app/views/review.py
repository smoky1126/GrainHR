import streamlit as st

from app.components.cards import page_header
from app.context import _context, _month_label
from app.state import step_status

def page_review():
    from app.components.cards import empty_state
    from payroll.core.history import is_issued
    info, readonly, draft, staff, table = _context(steps=True, edit=True)
    page_header("審核", _month_label(info["key"]), purpose="核對遲到、加班和例外。批准後才能出糧。")
    if is_issued(info["key"]):
        empty_state("這個月已出糧", "已發出的糧單不會再審核。", "前往出糧下載檔案", "screens/payout.py")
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
