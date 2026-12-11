"""System status, sync controls, configurable rules, and Admin month-lock management."""

import pandas as pd
import streamlit as st

from app.auth import active_user
from app.components.cards import page_header
from app.context import (
    DEMO, _context, _month_label, _pull_daka, clear_directory_cache, clear_pt_cache,
)
from payroll.core.settings import (
    app_version, daka, display_name, is_private, issued_through, pt_max_daily_hours, role_for, rules,
)


def page_settings():
    info, readonly, _draft, _staff, _table = _context(payroll=False)
    who = active_user()
    role = role_for(who)
    roles = {"admin": "管理員", "hr": "HR 同事"}
    page_header("設定", f"GrainHR v{app_version()}", purpose="系統同步狀態、計薪規則與權限管理。")

    # Account & System Status
    top_l, top_r = st.columns(2, gap="medium")
    with top_l:
        with st.container(border=True):
            st.markdown("**登入帳戶與權限**")
            st.write(f"使用者：**{display_name(who)}**（{roles.get(role, 'HR 同事')}）")
            if role != "admin":
                st.caption("寫字樓薪金、銀行資料及總公司 eMPF 只限管理員查看。")
            if not is_private():
                st.info("目前使用公開範例設定（company.example.toml）。")
    with top_r:
        with st.container(border=True):
            st.markdown("**DAKA 與背景同步**")
            daka_info = daka()
            st.write(f"伺服器：`{daka_info.get('server') or '未設定'}`")
            from payroll.ingest.store import meta_get
            updated = meta_get("updated_at") or "尚未更新"
            st.caption(f"最近資料更新：{updated} · 目前選擇月份：{_month_label(info['key'])}")
            with st.container(horizontal=True):
                if st.button("立即同步 DAKA", icon=":material/sync:", disabled=readonly or DEMO, key="settings-daka"):
                    msg = _pull_daka(force=True)
                    if msg:
                        st.toast(msg)
                    st.rerun()
                if st.button("強制重算本月", icon=":material/refresh:", disabled=readonly or DEMO, key="settings-recheck"):
                    from payroll.ingest.worker import run_once
                    try:
                        with st.spinner("正在重新核對出勤與計算薪金"):
                            run_once(months=[info["key"]], force=True)
                    except PermissionError:
                        st.error("請先關閉 Excel 中的考勤核對表，然後再試。")
                    except (SystemExit, OSError) as error:
                        st.error(str(error))
                    else:
                        st.session_state.pop("draft", None)
                        st.session_state.pop("drafts", None)
                        st.session_state.pop("draft_stamps", None)
                        clear_pt_cache()
                        clear_directory_cache()
                        st.toast("已完成重算")
                        st.rerun()

    # Configurable Rules & PT Caps
    st.space("small")
    can_edit_cfg = role == "admin" and is_private() and not DEMO
    current_rules = rules()
    with st.container(border=True):
        st.markdown("**考勤與計薪規則**")
        if not can_edit_cfg:
            st.caption("目前生效規則（由管理員在 company.toml 或本頁設定）。")
        with st.form("rules-form", border=False):
            r1, r2, r3 = st.columns(3)
            lunch_lim = r1.number_input(
                "午膳超時提示（分鐘）", min_value=30, max_value=180, step=5,
                value=int(current_rules["lunch_alert_minutes"]), disabled=not can_edit_cfg,
                help="生產及零售午膳超過此分鐘數會於今日出勤及出勤紀錄提示（不扣薪）。",
            )
            grace_lim = r2.number_input(
                "勤工獎遲到寬限（分鐘）", min_value=0, max_value=30, step=1,
                value=int(current_rules["late_grace_minutes"]), disabled=not can_edit_cfg,
            )
            cctv_lim = r3.number_input(
                "CCTV 核對門檻（分鐘）", min_value=15, max_value=240, step=5,
                value=int(current_rules["cctv_late_minutes"]), disabled=not can_edit_cfg,
            )
            if can_edit_cfg and st.form_submit_button("儲存規則", type="primary"):
                from payroll.core.settings_write import save_rules
                try:
                    save_rules({
                        "lunch_alert_minutes": int(lunch_lim),
                        "late_grace_minutes": int(grace_lim),
                        "cctv_late_minutes": int(cctv_lim),
                    })
                except SystemExit as error:
                    st.error(str(error))
                else:
                    st.toast("已儲存規則設定")
                    st.rerun()

    # PT Daily Hour Caps
    caps = pt_max_daily_hours()
    caps_box = st.expander(f"兼職每日工時上限（{len(caps)} 項設定）", on_change="rerun")
    if caps_box.open:
        with caps_box:
            st.caption("按店舖代號（如 TW）或員工編號設定兼職每日最高計薪時數。")
            cap_df = pd.DataFrame(
                [{"代碼或員工編號": k, "上限小時": v} for k, v in sorted(caps.items())],
                columns=["代碼或員工編號", "上限小時"],
            )
            if can_edit_cfg:
                with st.form("pt-caps-form", border=False):
                    edited_caps = st.data_editor(
                        cap_df,
                        num_rows="dynamic",
                        hide_index=True,
                        width="stretch",
                        column_config={
                            "代碼或員工編號": st.column_config.TextColumn("店舖代碼／員工編號"),
                            "上限小時": st.column_config.NumberColumn("每日上限（小時）", min_value=0.5, max_value=24.0, step=0.5, format="%.1f"),
                        },
                    )
                    if st.form_submit_button("儲存兼職工時上限", type="primary"):
                        from payroll.core.settings_write import save_pt_max_hours
                        mapping = {
                            str(row["代碼或員工編號"]).strip(): float(row["上限小時"])
                            for row in edited_caps.to_dict("records")
                            if str(row.get("代碼或員工編號") or "").strip() and row.get("上限小時") is not None
                        }
                        try:
                            save_pt_max_hours(mapping)
                        except SystemExit as error:
                            st.error(str(error))
                        else:
                            clear_pt_cache()
                            st.toast("已更新兼職工時上限")
                            st.rerun()
            else:
                if cap_df.empty:
                    st.caption("未設定特別上限。")
                else:
                    st.dataframe(cap_df, hide_index=True, width="stretch", alt="兼職每日工時上限")

    # Admin Month-Lock Management
    if can_edit_cfg:
        lock_box = st.expander("月份鎖定管理（已出糧截止月份）", on_change="rerun")
        if lock_box.open:
            with lock_box:
                current_issued = issued_through()
                st.caption("此月份及之前的月份會鎖定為「已出糧」，系統不會自動重算。")
                with st.form("issued-through-form", border=False):
                    new_limit = st.text_input(
                        "已出糧截止月份（YYYY-MM，留空表示全部開放）",
                        value=current_issued,
                        placeholder="例如 2026-11",
                    )
                    if st.form_submit_button("更新鎖定月份"):
                        from payroll.core.settings_write import set_issued_through
                        try:
                            set_issued_through(new_limit)
                        except SystemExit as error:
                            st.error(str(error))
                        else:
                            st.toast("已更新已出糧截止月份")
                            st.rerun()
