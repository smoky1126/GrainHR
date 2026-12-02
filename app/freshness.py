"""When the background update last finished, and a button to run it now."""

import streamlit as st


def caption():
    from payroll.ingest.store import meta_get, meta_keys
    from payroll.ingest.worker import STALE

    when = meta_get("updated_at") or "尚未更新"
    st.caption(f"資料更新時間：{when}")
    if meta_keys(STALE):
        st.caption("剛才儲存的改動已記錄。系統正在更新考勤，完成後會重新計算金額（約一兩分鐘）。")


def offer(month_key):
    """Sidebar control. A click runs one update and reloads the page."""
    caption()
    if st.button("立即更新", key="ingest-now", help="立刻讀新的打卡和更表，不用等下一分鐘。"):
        from payroll.ingest.worker import run_once

        try:
            with st.spinner("正在更新資料"):
                run_once(months=[month_key], force=True)
        except Exception as error:
            st.error(str(error))
        else:
            st.rerun()
