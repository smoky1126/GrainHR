"""When the background update last finished, and a button to run it now."""

import streamlit as st


def caption():
    from payroll.ingest.store import meta_get, meta_keys
    from payroll.ingest.worker import STALE

    when = meta_get("updated_at") or "尚未更新"
    st.caption(f"資料更新時間：{when}")
    error = (meta_get("last_error") or "").strip()
    attempt = (meta_get("worker_at") or "").strip()
    if error:
        st.warning(f"上次更新沒有完成：{error}")
    elif attempt and when != "尚未更新" and attempt > when:
        st.caption(f"更新已開始（{attempt}），尚未完成。完成後時間才會前進。")
    if meta_keys(STALE):
        st.caption("剛才儲存的改動已記錄。系統正在更新考勤，完成後會重新計算金額（約一兩分鐘）。")


def offer(month_key):
    """Sidebar control. A click reloads the roster for the month on screen."""
    from app.context import _month_label

    caption()
    label = _month_label(month_key)
    from payroll.ingest.worker import roster_waiting
    if roster_waiting(month_key):
        st.warning("有新的更表檔案，尚未讀入。")
    if st.button("立即更新", key="ingest-now", help=f"重新讀取{label}的更表和打卡。"):
        from payroll.ingest.store import Busy
        from payroll.ingest.worker import run_attached

        try:
            with st.spinner(f"正在更新{label}的更表和出勤"):
                run_attached(months=[month_key], force=True, excel=False)
        except Busy:
            st.warning("上一個更新還未結束，所以這次沒有開始。稍後再按一次。")
        except Exception as error:
            st.error(str(error))
        else:
            st.rerun()
