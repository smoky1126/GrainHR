"""GrainHR navigation."""

import sys
from pathlib import Path

import streamlit as st

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.components.update import restart_notice


def _pages(hide_chrome=False):
    # This folder must not be named pages. Streamlit would then use the file
    # names as the menu and drop these titles when a page is refreshed.
    from app.access import current_role, see_pay

    role = current_role()
    if role == "roster_manager" or hide_chrome:
        return {
            "日常": [
                st.Page("screens/roster.py", title="更表排班", icon=":material/edit_calendar:", default=True),
            ],
        }

    daily_pages = [
        st.Page("screens/today.py", title="今日出勤", icon=":material/today:", default=True),
    ]
    if role in {"admin", "hr"}:
        daily_pages.append(st.Page("screens/roster.py", title="更表排班", icon=":material/edit_calendar:"))

    hr_pages = [
        st.Page("screens/staff.py", title="員工總表", icon=":material/groups:"),
    ]
    if see_pay("admin"):
        hr_pages.append(st.Page("screens/hiring.py", title="招聘篩選", icon=":material/person_search:"))
    hr_pages.append(st.Page("screens/settings.py", title="設定", icon=":material/settings:"))

    return {
        "日常": daily_pages,
        "每月出糧": [
            st.Page("screens/overview.py", title="總覽", icon=":material/dashboard:"),
            st.Page("screens/attendance.py", title="出勤紀錄", icon=":material/calendar_month:"),
            st.Page("screens/review.py", title="審核", icon=":material/fact_check:"),
            st.Page("screens/salary.py", title="薪金表", icon=":material/table:"),
            st.Page("screens/payout.py", title="出糧", icon=":material/payments:"),
        ],
        "人事與系統": hr_pages,
    }


def _run_page(page):
    import os
    import time

    started = time.perf_counter()
    try:
        page.run()
    finally:
        if os.environ.get("GRAINHR_TIMING") == "1":
            from payroll.core.settings import actor, role_for
            elapsed = time.perf_counter() - started
            title = getattr(page, "title", "") or "page"
            print(f"GRAINHR_TIMING {title} {role_for(actor())} {elapsed:.3f}", flush=True)


def _presence_month():
    import os
    key = st.session_state.get("payroll-month") or ""
    if not key and os.environ.get("PAYROLL_DEMO") == "1":
        key = "2026-10"
    if not key or "-" not in str(key):
        return ""
    year, month = str(key).split("-", 1)
    try:
        return f"{year}年{int(month)}月"
    except ValueError:
        return ""


@st.fragment(run_every="60s")
def _who_is_here():
    """Lightweight 1-line heartbeat + active users indicator in the sidebar."""
    from app.presence import active, beat

    page = st.session_state.get("grainhr-page") or ""
    try:
        beat(page, _presence_month())
        people = active()
    except OSError:
        people = []
    if not people:
        return
    names = "、".join(
        str(person.get("name") or person.get("user") or "—")
        for person in people[:4]
    )
    extra = f" 等 {len(people)} 人" if len(people) > 4 else ""
    with st.sidebar:
        st.caption(f"在線：{names}{extra}")


def main():
    import os
    import time
    started = time.perf_counter()
    try:
        st.set_page_config(page_title="GrainHR", page_icon=":material/bakery_dining:", layout="wide")
        from app.access import active_manager_view_shop, current_role, managed_roster_shops
        from app.auth import allow_sign_in
        if not allow_sign_in():
            return
        role = current_role()
        is_scoped_mgr = role == "roster_manager"
        mgr_view_shop = active_manager_view_shop()
        hide_chrome = is_scoped_mgr or bool(mgr_view_shop)
        page = (
            st.navigation(_pages(hide_chrome=True), position="hidden")
            if hide_chrome
            else st.navigation(_pages(hide_chrome=False), expanded=True)
        )
        st.session_state["grainhr-page"] = getattr(page, "title", "") or ""
        restart_notice()
        from payroll.core.timing import step
        if hide_chrome:
            from app.context import ensure_month_state
            with step("month"):
                ensure_month_state()
        else:
            from app.context import choose_month
            with step("month"):
                choose_month()
            if role in {"admin", "hr"}:
                m_shops = managed_roster_shops()
                if m_shops:
                    from payroll.core.settings import shop_label
                    first_sc = m_shops[0]
                    first_lbl = shop_label(first_sc) or first_sc
                    with st.sidebar:
                        if st.button(
                            f"切換經理視角（{first_lbl}）",
                            icon=":material/smartphone:",
                            key="sidebar-enter-mgr-view",
                            width="stretch",
                        ):
                            st.session_state["roster-mgr-preview-shop"] = first_sc
                            st.query_params["mode"] = "manager"
                            st.rerun()
            with step("presence"):
                _who_is_here()
        try:
            _run_page(page)
        except SystemExit as error:
            from app.errors import show_failure
            show_failure(error)
        except Exception as error:
            from app.errors import show_failure
            show_failure(error)
    finally:
        if os.environ.get("GRAINHR_TIMING") == "1":
            print(f"GRAINHR_TIMING click {time.perf_counter() - started:.3f}", flush=True)


if __name__ == "__main__":
    main()
