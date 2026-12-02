"""Leave balances for one group at a time."""

from datetime import date

import streamlit as st

from app.components.cards import page_header
from app.components.theme import inject, show_logo
from app.context import _context, _month_label
from payroll.staff.directory import GROUPS, staff_directory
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
    inject()
    show_logo()
    info, _readonly, _draft, staff, _table = _context(payroll=False)
    page_header("假期", _month_label(info["key"]), "年假和休假餘額。這頁只供查看。")
    from payroll.staff.carry import carry_note
    from payroll.staff.rest_month import known_rest
    rests = known_rest(info)
    note = carry_note(info)
    st.caption("休假是這個月更表已經寫上的休假日。還沒排的日子不算。")
    if note:
        st.caption(note)
    try:
        rows = staff_directory(info, staff)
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
    picked = st.segmented_control("組別", options, default=options[0], key="leave-group") or options[0]
    group_key = ""
    for key, _label in GROUPS:
        if picked.startswith(f"{labels[key]} "):
            group_key = key
            break
    shown = []
    for row, kind in visible:
        if row.get("group") != group_key:
            continue
        status = ""
        if kind == "leaving":
            status = "本月離職"
        elif row.get("status") == "已離職":
            status = "已離職"
        shown.append({
            "員工編號": row.get("employee_no", ""),
            "姓名": row.get("name", ""),
            "年假": row.get("annual", ""),
            "休假": rests.get(row.get("employee_no"), ""),
            "年資": row.get("service", ""),
            "狀況": status,
        })
    if not shown:
        st.info("這個組別沒有員工。")
        return
    st.dataframe(shown, hide_index=True, width="stretch")
