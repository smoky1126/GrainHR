"""When the background update last finished, and a button to run it now."""

import streamlit as st


def caption():
    from payroll.ingest.store import meta_get, meta_keys
    from payroll.ingest.worker import STALE

    when = meta_get("updated_at") or "尚未更新"
    st.caption(f"資料更新時間：{when}")
    error = (meta_get("last_error") or "").strip()
    attempt = (meta_get("worker_at") or "").strip()
    finished = (meta_get("checked_at") or "").strip()
    if error:
        st.warning(f"上次更新沒有完成：{error}")
    elif attempt and attempt > finished:
        st.caption(f"更新已開始（{attempt}），尚未完成。")
    elif finished and finished != when:
        st.caption(f"最後檢查：{finished}，沒有新改動。")
    if meta_keys(STALE):
        st.caption("剛才儲存的改動已記錄。系統正在更新考勤，完成後會重新計算金額（約一兩分鐘）。")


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

    caption()
    label = _month_label(month_key)
    if _roster_waiting(month_key):
        st.info("正在背景讀入新的更表檔案（約一分鐘內自動完成）。")
    if st.button("立即更新", key="ingest-now", icon=":material/sync:", help=f"重新讀取{label}的更表和打卡。", width="stretch"):
        from payroll.ingest.store import Busy
        from payroll.ingest.worker import run_attached

        try:
            with st.spinner(f"正在更新{label}的更表和出勤"):
                run_attached(months=[month_key], excel=False)
        except Busy:
            st.info("背景更新正在進行，會讀入新的更表。完成後這頁的時間會更新，不用再按。")
        except Exception as error:
            st.error(str(error))
        else:
            st.session_state.pop("_roster_wait", None)
            st.rerun()
