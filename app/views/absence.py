"""Confirm a roster day that has no clock-in and no clock-out."""

from pathlib import Path

import streamlit as st

from app.context import _text

INTRO = (
    "更表有更但沒有打卡。新入職還未開 DAKA 也是這樣。"
    "勾選「正常工時」代表已核對：有上班，而且準時上下班。"
    "不勾選就填遲到或早走分鐘，0 是準時。如果這天沒有上班，選無薪假或病假。"
    "留空的日子不會被改。"
)


def _pending(row):
    return [part for part in _text(row.get("absence_pending")).split("、") if part and part.lower() != "nan"]


def _stored(booked, staff_id, row):
    """Answers already saved. The file wins, so a partial save does not drop earlier days."""
    from payroll.pay.payroll import parse_absence_choices

    absence = parse_absence_choices(row.get("absence_choices"))
    worked = _text(row.get("worked_time"))
    path = booked.get("adjustments") if isinstance(booked, dict) else None
    if not path or not Path(path).exists():
        return absence, worked
    from payroll.pay.lines import load_path
    try:
        lines, _meta = load_path(path)
    except (OSError, ValueError):
        return absence, worked
    if "staff_id" not in lines.columns:
        return absence, worked
    hit = lines[lines["staff_id"].astype(str).str.strip() == str(staff_id).strip()]
    if not len(hit):
        return absence, worked
    record = hit.iloc[0]
    absence = parse_absence_choices(record.get("absence_choices"))
    if "worked_time" in lines.columns:
        worked = _text(record.get("worked_time"))
    return absence, worked


def editor(booked, row, prefix, readonly):
    """One day each. Returns True after a save."""
    pending = _pending(row)
    if not pending:
        return False
    staff_id = _text(row.get("staff_id"))
    hdr = st.columns([3.0, 1.0], vertical_alignment="center")
    hdr[0].markdown("**沒有打卡的日子**")
    with hdr[1]:
        with st.container(horizontal=True, horizontal_alignment="right"):
            with st.popover("說明", icon=":material/help:"):
                st.caption(INTRO)
    if _text(row.get("hours_only")).upper() == "Y":
        st.caption("離職／短期試工同事只紀錄工時（正常 9.5 小時，扣除遲到早走），不自動扣薪。")
    saved_hours = _text(row.get("worked_hours"))
    if saved_hours:
        st.caption(f"已存工時：{saved_hours}")
    if readonly or not staff_id:
        for label in pending:
            st.caption(f"{label}：未確認")
        return False
    answers = {}
    with st.form(f"abs-form-{prefix}", border=True):
        for label in pending:
            cols = st.columns([0.85, 1.05, 1.0, 1.0, 1.55], vertical_alignment="bottom")
            cols[0].markdown(f"**{label}**")
            normal = cols[1].checkbox("正常工時", key=f"abs-normal-{prefix}-{label}")
            late = cols[2].number_input(
                "遲到(分)", min_value=0, step=1, value=None, placeholder="未填",
                key=f"abs-late-{prefix}-{label}",
            )
            early = cols[3].number_input(
                "早走(分)", min_value=0, step=1, value=None, placeholder="未填",
                key=f"abs-early-{prefix}-{label}",
            )
            leave = cols[4].segmented_control(
                "如沒上班", ["無薪假", "病假"],
                key=f"abs-leave-{prefix}-{label}",
            )
            answers[label] = (normal, late, early, leave)
        saved = st.form_submit_button("儲存出勤確認", type="primary")
    if not saved:
        return False
    from payroll.pay.payroll import absence_text, update_worked_time
    from payroll.pay.review import save_one

    absence, worked = _stored(booked, staff_id, row)
    updates = {}
    for label, (normal, late, early, leave) in answers.items():
        if normal:
            absence[label] = "worked"
            updates[label] = "normal"
        elif leave == "無薪假":
            absence[label] = "unpaid"
            updates[label] = ""
        elif leave == "病假":
            absence[label] = "sick"
            updates[label] = ""
        elif late is not None or early is not None:
            absence[label] = "worked"
            updates[label] = f"{int(late or 0)}/{int(early or 0)}"
    if not updates:
        st.toast("沒有填任何一天")
        return False
    try:
        save_one(booked, staff_id, {
            "absence_choices": absence_text(absence),
            "worked_time": update_worked_time(worked, updates),
        })
    except SystemExit as error:
        st.error(str(error))
        return False
    st.session_state["dirty"] = True
    st.toast("已儲存出勤確認")
    return True
