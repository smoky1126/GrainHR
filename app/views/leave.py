"""Leave balances for one group at a time."""

from datetime import date

import pandas as pd
import streamlit as st

from app.components.cards import page_header
from app.context import _context, _month_label, cached_directory, cached_rest
from payroll.staff.directory import GROUPS
from payroll.staff.staff import _as_date


def leave_visible(row, year, month):
    """hide when they left before this month, leaving when they leave during it."""
    if row.get("status") != "已離職":
        return "show"
    left = _as_date(row.get("leave_date"))
    start = date(int(year), int(month), 1)
    if left is not None and left < start:
        return "hide"
    if left is not None and left.year == int(year) and left.month == int(month):
        return "leaving"
    return "show"


def page_leave():
    info, _readonly, _draft, _staff, _table = _context(payroll=False)
    page_header("假期", _month_label(info["key"]), "年假和休假餘額。這頁只供查看。")
    from payroll.staff.carry import carry_note
    rests = cached_rest(info)
    note = carry_note(info)
    st.caption("休假是這個月更表已經寫上的休假日。還沒排的日子不算。")
    if note:
        st.caption(note)
    try:
        rows = cached_directory(info)
    except SystemExit as error:
        st.error(str(error))
        return
    visible = []
    hidden = 0
    for row in rows:
        kind = leave_visible(row, info["year"], info["month"])
        if kind == "hide":
            hidden += 1
        else:
            visible.append((row, kind))
    if hidden:
        st.caption(f"已隱藏 {hidden} 位早前離職員工")
    _leave_groups(visible, rests)


@st.fragment
def _leave_groups(visible, rests):
    labels = {key: label for key, label in GROUPS}
    counts = {key: sum(row["group"] == key for row, _kind in visible) for key, _label in GROUPS}
    options = [f"{labels[key]} {counts[key]}" for key, _label in GROUPS]
    if any(not row["group"] for row, _kind in visible):
        options.append(f"未分類 {sum(not row['group'] for row, _kind in visible)}")
    picked = st.segmented_control(
        "組別", options, default=options[0], required=True, key="leave-group", label_visibility="collapsed",
    ) or options[0]
    query = (
        st.text_input(
            "搜尋姓名或編號",
            key="leave-query",
            type="search",
            live=True,
            placeholder="輸入姓名或員工編號即時篩選…",
            label_visibility="collapsed",
        )
        or ""
    ).strip().lower()
    group_key = ""
    for key, _label in GROUPS:
        if picked.startswith(f"{labels[key]} "):
            group_key = key
            break
    shown = []
    for row, kind in visible:
        if row.get("group") != group_key:
            continue
        emp_no = str(row.get("employee_no", "") or "")
        name = str(row.get("name", "") or "")
        if query and query not in emp_no.lower() and query not in name.lower():
            continue
        status = ""
        if kind == "leaving":
            status = "本月離職"
        elif row.get("status") == "已離職":
            status = "已離職"
        annual_val = row.get("annual", "")
        rest_val = rests.get(emp_no, "")
        shown.append({
            "員工編號": emp_no,
            "姓名": name,
            "年假": "" if annual_val is None else str(annual_val),
            "休假": "" if rest_val is None else str(rest_val),
            "年資": "" if row.get("service") is None else str(row.get("service")),
            "狀況": status,
        })
    if not shown:
        st.info("這個組別沒有符合的員工。")
        return
    frame = pd.DataFrame(shown)
    st.dataframe(
        frame,
        hide_index=True,
        width="stretch",
        alt="員工年假與休假餘額",
        column_config={
            "員工編號": st.column_config.TextColumn("員工編號", width="small", pinned=True),
            "姓名": st.column_config.TextColumn("姓名", width="medium", pinned=True),
            "年假": st.column_config.TextColumn("剩餘年假", width="small"),
            "休假": st.column_config.TextColumn("已排休假", width="medium"),
            "年資": st.column_config.TextColumn("年資", width="small"),
            "狀況": st.column_config.TextColumn("狀況", width="small"),
        },
    )
