"""Compact sidebar sync indicator and manual refresh trigger."""

import streamlit as st


def caption():
    from payroll.ingest.store import meta_get, meta_keys
    from payroll.ingest.worker import STALE

    when = meta_get("updated_at") or "尚未更新"
    short_when = when[5:16] if len(when) >= 16 else when
    st.caption(f"資料更新：{short_when}")
    error = (meta_get("last_error") or "").strip()
    if error:
        st.warning(f"更新失敗：{error}")
    elif meta_keys(STALE):
        st.caption("正在背景重算金額…")


def _roster_waiting(month_key):
    """The worker's flag, remembered for a minute so a click does not ask again."""
    import time
    now = time.monotonic()
    cached = st.session_state.get("_roster_wait")
    if cached and cached[0] == month_key and now - cached[1] < 60:
        return cached[2]
    from payroll.core.timing import step
    from payroll.ingest.worker import roster_waiting
    with step("roster_waiting"):
        waiting = roster_waiting(month_key)
    st.session_state["_roster_wait"] = (month_key, now, waiting)
    return waiting


def offer(month_key):
    """Sidebar control. A click reloads the roster for the month on screen."""
    from app.context import _month_label

    with st.sidebar:
        caption()
        label = _month_label(month_key)
        if _roster_waiting(month_key):
            st.caption("正在讀入新更表…")
        if st.button(
            "立即更新",
            key="ingest-now",
            icon=":material/sync:",
            help=f"重新讀取{label}的更表和打卡。",
            width="stretch",
        ):
            from payroll.ingest.store import Busy
            from payroll.ingest.worker import run_attached

            try:
                with st.spinner(f"正在更新{label}的更表和出勤"):
                    run_attached(months=[month_key], excel=False)
            except Busy:
                st.toast("背景更新正在進行，完成後會自動更新。")
            except Exception as error:
                st.error(str(error))
            else:
                st.session_state.pop("_roster_wait", None)
                st.toast("資料已更新")
                st.rerun()
