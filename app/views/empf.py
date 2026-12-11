"""eMPF Standard Contribution Upload (v1.5.1) tab inside 出糧."""

import re

import pandas as pd
import streamlit as st

from app.access import see_pay
from app.components.cards import kpi
from app.components.format import hk
from app.context import pt_rows
from payroll.core.money import round_money
from payroll.core.settings import empf_config
from payroll.documents.empf import (
    TERMINATION_REASONS,
    build_empf_rows,
    clean_hkid,
    validate_empf_rows,
    write_empf_workbook,
)


def _merge_edits(base_rows, edited_df):
    """Apply user edits from the preview grid back onto full eMPF row dicts."""
    merged = []
    records = edited_df.to_dict("records")
    for orig, edit in zip(base_rows, records):
        row = dict(orig)
        row["include"] = bool(edit.get("include"))
        row["status"] = str(edit.get("status") or orig.get("status") or "E").strip()
        row["id_no"] = clean_hkid(edit.get("id_no"))
        row["employment_date"] = re.sub(r"\D", "", str(edit.get("employment_date") or ""))
        ri = float(edit.get("relevant_income") or 0)
        er = float(edit.get("er_mc") or 0)
        raw_ee = edit.get("ee_mc")
        ee = None if (raw_ee is None or pd.isna(raw_ee) or str(raw_ee).strip() == "") else float(raw_ee)
        row["relevant_income"] = round_money(ri)
        row["er_mc"] = round_money(er)
        row["ee_mc"] = None if ee is None else round_money(ee)
        row["total"] = round_money(row["er_mc"] + (row["ee_mc"] or 0.0))
        row["last_date"] = str(edit.get("last_date") or "").strip()
        row["term_reason"] = str(edit.get("term_reason") or "").strip()
        row["lsp_sp"] = str(edit.get("lsp_sp") or "").strip()
        merged.append(row)
    return merged


def empf_section(info, draft, staff, readonly=False):
    del readonly
    configs = empf_config()
    if not configs:
        st.info("尚未在 company.toml 設定 eMPF 僱主資料（[empf.bg] / [empf.md]）。")
        return

    allowed = {}
    blocked_labels = []
    for key, cfg in configs.items():
        books = [str(b) for b in (cfg.get("include_books") or [key])]
        if all(see_pay(b) for b in books):
            allowed[key] = cfg
        else:
            blocked_labels.append(str(cfg.get("label") or key))

    if blocked_labels:
        st.caption(f"以下公司包含寫字樓薪金，只限管理員匯出：{'、'.join(blocked_labels)}。")
    if not allowed:
        st.info("沒有可以匯出的 eMPF 公司。")
        return

    keys = list(allowed)
    chosen_key = st.segmented_control(
        "eMPF 公司",
        keys,
        format_func=lambda k: str(allowed[k].get("label") or k),
        default=keys[0],
        required=True,
        key=f"empf-company-{info['key']}",
        label_visibility="collapsed",
    ) or keys[0]
    cfg = allowed[chosen_key]
    label = str(cfg.get("label") or chosen_key)

    try:
        pt = pt_rows(info)
    except SystemExit as error:
        st.error(str(error))
        return

    base_rows, deferred, exempt_leavers = build_empf_rows(info, chosen_key, cfg, draft, pt, staff)
    st.caption(
        f"計劃編號 `{cfg.get('scheme_no', '')}` · 僱主帳戶 `{cfg.get('employer_account', '')}` · "
        f"工資組別 `{cfg.get('payroll_group', '')}` · 標準範本 v1.5.1（可直接上載至積金易 eMPF 平台）"
    )

    if not base_rows:
        st.info("這個月沒有需要申報的本地 MPF 紀錄。")
    else:
        grid = pd.DataFrame([
            {
                "include": row["include"],
                "status": row["status"],
                "source": row["source"],
                "remark": row["remark"],
                "id_no": row["id_no"],
                "employment_date": row["employment_date"],
                "period": f"{row['member_start']}–{row['member_end']}",
                "relevant_income": row["relevant_income"],
                "er_mc": row["er_mc"],
                "ee_mc": row["ee_mc"],
                "last_date": row["last_date"],
                "term_reason": row["term_reason"],
                "lsp_sp": row["lsp_sp"],
                "note": row["note"],
            }
            for row in base_rows
        ])
        from payroll.staff.store import revision as staff_rev

        kpi_slot = st.empty()
        st.space("small")
        edited = st.data_editor(
            grid,
            hide_index=True,
            width="stretch",
            key=f"empf-grid-{info['key']}-{chosen_key}-{staff_rev()}",
            column_config={
                "include": st.column_config.CheckboxColumn("申報", width="small"),
                "status": st.column_config.SelectboxColumn("狀態", options=["E", "N", "T"], width="small"),
                "source": st.column_config.TextColumn("類別", disabled=True, width="small"),
                "remark": st.column_config.TextColumn("員工", disabled=True, pinned=True),
                "id_no": st.column_config.TextColumn("身份證／護照", width="medium"),
                "employment_date": st.column_config.TextColumn(
                    "受僱日期 (N/T)",
                    width="small",
                    help="只有狀態 N／T 會寫入範本（E 留空讓積金易按身份證配對，避免入職日差異被拒）。",
                ),
                "period": st.column_config.TextColumn("供款期", disabled=True, width="medium"),
                "relevant_income": st.column_config.NumberColumn("有關入息", format="%.2f", min_value=0.0),
                "er_mc": st.column_config.NumberColumn("僱主供款", format="%.2f", min_value=0.0),
                "ee_mc": st.column_config.NumberColumn("僱員供款", format="%.2f", min_value=0.0),
                "last_date": st.column_config.TextColumn("最後受僱日", width="small"),
                "term_reason": st.column_config.SelectboxColumn(
                    "離職理由", options=[""] + list(TERMINATION_REASONS), width="medium",
                ),
                "lsp_sp": st.column_config.SelectboxColumn("LSP/SP", options=["", "L", "S"], width="small"),
                "note": st.column_config.TextColumn("備註", disabled=True),
            },
        )
        final_rows = _merge_edits(base_rows, edited)
        active = [r for r in final_rows if r["include"]]
        total_ri = sum(r["relevant_income"] for r in active)
        total_er = sum(r["er_mc"] for r in active)
        total_ee = sum((r["ee_mc"] or 0.0) for r in active)
        total_all = round_money(total_er + total_ee)
        n_term = sum(1 for r in active if r["status"] == "T")
        n_new = sum(1 for r in active if r["status"] == "N")

        with kpi_slot.container():
            cols = st.columns(4)
            with cols[0]:
                kpi("申報筆數", f"{len(active)} 筆", f"離職 {n_term} · 滿60日新登記 {n_new}", "info")
            with cols[1]:
                kpi("有關入息合計", hk(total_ri), f"{label}", "muted")
            with cols[2]:
                kpi("僱主強制性供款", hk(total_er), "5%（上限 $1,500）", "ok")
            with cols[3]:
                kpi("總供款（僱主+僱員）", hk(total_all), f"僱員供款 {hk(total_ee)}", "ok")

        warnings = validate_empf_rows(final_rows)
        if warnings:
            st.warning(
                "上載前請先在上方表格補齊以下欄位（或在「員工總表」補填後重新開啟）：\n\n"
                + "\n".join(f"- {w}" for w in warnings)
            )

        file_name = f"eMPF_{chosen_key}_{info['key'].replace('-', '')}.xlsx"
        st.write("")
        st.download_button(
            f"下載 {label} eMPF 上載檔案（{file_name}）",
            data=lambda rows_now=final_rows: write_empf_workbook(rows_now),
            file_name=file_name,
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            type="primary",
            icon=":material/download:",
            key=f"empf-down-{info['key']}-{chosen_key}",
            on_click="ignore",
            width="stretch",
        )

    if deferred or exempt_leavers:
        box = st.expander(f"未列入本月 eMPF 的同事（未滿 60 日：{len(deferred) + len(exempt_leavers)} 人）", on_change="rerun")
        if box.open:
            with box:
                if deferred:
                    st.markdown("**在職未滿 60 日（滿 60 日當月將自動以狀態 N 登記並補供）：**")
                    for item in deferred:
                        st.caption(f"• {item}")
                if exempt_leavers:
                    st.markdown("**受僱未滿 60 日已離職（按強積金條例豁免供款）：**")
                    for item in exempt_leavers:
                        st.caption(f"• {item}")

    _empf_overrides_drawer(info)


def _empf_overrides_drawer(info):
    """In-app editor for data/empf_members.xlsx (never alters HR 員工總表 join dates)."""
    from payroll.documents.empf import load_empf_members_frame, save_empf_members_frame

    box = st.expander("MPF 特別設定（入職日／成員帳戶覆寫）", on_change="rerun")
    if not box.open:
        return
    with box:
        st.caption("僅用於積金易申報（例如重新登記 MPF 入職日、成員帳戶號碼或未入檔董事 HKID），不會更改員工總表。")
        current = load_empf_members_frame()
        with st.form(f"empf-members-form-{info['key']}"):
            edited = st.data_editor(
                current,
                num_rows="dynamic",
                hide_index=True,
                width="stretch",
                key=f"empf-members-grid-{info['key']}",
                column_config={
                    "employee_no": st.column_config.TextColumn("員工編號", width="small"),
                    "hkid": st.column_config.TextColumn("身份證／護照", width="medium"),
                    "mpf_join_date": st.column_config.TextColumn("MPF 入職日 (YYYY-MM-DD)", width="medium"),
                    "member_account_no": st.column_config.TextColumn("成員帳戶號碼", width="medium"),
                    "note": st.column_config.TextColumn("備註", width="large"),
                },
            )
            if st.form_submit_button("儲存 MPF 覆寫設定", type="primary"):
                try:
                    save_empf_members_frame(edited)
                except SystemExit as error:
                    st.error(str(error))
                else:
                    st.toast("已儲存 MPF 特別設定")
                    st.rerun()
