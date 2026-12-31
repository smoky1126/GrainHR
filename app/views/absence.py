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


def saved_absence_marks(booked):
    """Saved absence choices by staff_id directly from adjustments.xlsx (for immediate dashboard refresh)."""
    from payroll.pay.payroll import parse_absence_choices

    path = booked.get("adjustments") if isinstance(booked, dict) else None
    if not path or not Path(path).exists():
        return {}
    from payroll.pay.lines import load_path
    try:
        lines, _meta = load_path(path)
    except (OSError, ValueError):
        return {}
    if "staff_id" not in lines.columns or "absence_choices" not in lines.columns:
        return {}
    found = {}
    for _, line in lines.iterrows():
        sid = _text(line.get("staff_id"))
        if sid:
            found[sid] = parse_absence_choices(line.get("absence_choices"))
    return found


def _format_absence_answer(label, kind, worked_map):
    if kind == "unpaid":
        return f"{label}：無薪假"
    if kind == "sick":
        return f"{label}：病假"
    if kind == "worked":
        mins = worked_map.get(label)
        if not mins or mins == (0, 0):
            return f"{label}：正常工時"
        bits = []
        if mins[0]:
            bits.append(f"遲到 {mins[0]} 分")
        if mins[1]:
            bits.append(f"早走 {mins[1]} 分")
        return f"{label}：{'、'.join(bits) or '正常工時'}"
    return f"{label}：未確認"


def editor(booked, row, prefix, readonly, *, auto_approve=False):
    """Confirm no-punch days. Collapses into a 1-line editable summary once all days are answered."""
    from payroll.pay.notes import parse_worked_time

    pending = _pending(row)
    staff_id = _text(row.get("staff_id"))
    stored_abs, stored_wt = _stored(booked, staff_id, row) if staff_id else ({}, "")
    worked_map = parse_worked_time(stored_wt)
    if not pending and not stored_abs:
        return False

    all_done = not pending and bool(stored_abs)
    labels_to_edit = list(pending) if pending else list(stored_abs.keys())

    if readonly or not staff_id:
        st.markdown("**沒有打卡的日子**")
        for label in labels_to_edit:
            st.caption(_format_absence_answer(label, stored_abs.get(label), worked_map))
        return False

    def _render_form(form_prefix):
        answers = {}
        with st.form(f"abs-form-{form_prefix}", border=True):
            for label in labels_to_edit:
                prev_kind = stored_abs.get(label)
                prev_mins = worked_map.get(label)
                def_normal = prev_kind == "worked" and (not prev_mins or prev_mins == (0, 0))
                def_late = prev_mins[0] if (prev_kind == "worked" and prev_mins and prev_mins[0]) else None
                def_early = prev_mins[1] if (prev_kind == "worked" and prev_mins and prev_mins[1]) else None
                def_leave = "無薪假" if prev_kind == "unpaid" else ("病假" if prev_kind == "sick" else None)

                cols = st.columns([0.85, 1.05, 1.0, 1.0, 1.55], vertical_alignment="bottom")
                cols[0].markdown(f"**{label}**")
                normal = cols[1].checkbox("正常工時", value=def_normal, key=f"abs-normal-{form_prefix}-{label}")
                late = cols[2].number_input(
                    "遲到(分)", min_value=0, step=1, value=def_late, placeholder="未填",
                    key=f"abs-late-{form_prefix}-{label}",
                )
                early = cols[3].number_input(
                    "早走(分)", min_value=0, step=1, value=def_early, placeholder="未填",
                    key=f"abs-early-{form_prefix}-{label}",
                )
                leave = cols[4].segmented_control(
                    "如沒上班", ["無薪假", "病假"],
                    default=def_leave,
                    key=f"abs-leave-{form_prefix}-{label}",
                )
                answers[label] = (normal, late, early, leave)
            saved = st.form_submit_button("儲存出勤確認", type="primary")
        return answers, saved

    if all_done:
        summary_bits = [
            _format_absence_answer(lbl, stored_abs.get(lbl), worked_map)
            for lbl in labels_to_edit
        ]
        st.markdown(f"**缺勤確認** · :green-badge[已確認]  \n{' · '.join(summary_bits)}")
        with st.expander("修改出勤確認", icon=":material/edit:", expanded=False):
            answers, saved = _render_form(f"{prefix}-edit")
    else:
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
        answers, saved = _render_form(prefix)

    if not saved:
        return False
    from payroll.pay.payroll import absence_text, update_worked_time
    from payroll.pay.review import save_one
    from app.views.cctv import can_auto_approve_after_dashboard

    absence, worked = _stored(booked, staff_id, row)
    prev_worked_map = parse_worked_time(worked)
    updates = {}
    for label, (normal, late, early, leave) in answers.items():
        prev_kind = absence.get(label)
        prev_leave = "無薪假" if prev_kind == "unpaid" else ("病假" if prev_kind == "sick" else None)
        prev_mins = prev_worked_map.get(label)
        prev_late = prev_mins[0] if (prev_kind == "worked" and prev_mins and prev_mins[0]) else None
        prev_early = prev_mins[1] if (prev_kind == "worked" and prev_mins and prev_mins[1]) else None
        if leave in {"無薪假", "病假"} and leave != prev_leave:
            absence[label] = "unpaid" if leave == "無薪假" else "sick"
            updates[label] = ""
        elif (late is not None or early is not None) and (late != prev_late or early != prev_early):
            absence[label] = "worked"
            updates[label] = f"{int(late or 0)}/{int(early or 0)}"
        elif normal:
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
    payload = {
        "absence_choices": absence_text(absence),
        "worked_time": update_worked_time(worked, updates),
    }
    remaining_absence = any(lbl not in absence for lbl in pending)
    did_auto_approve = False
    if auto_approve and can_auto_approve_after_dashboard(
        row,
        remaining_cctv=bool(_text(row.get("cctv_pending"))),
        remaining_absence=remaining_absence,
    ):
        payload["approved"] = "Y"
        did_auto_approve = True
    try:
        save_one(booked, staff_id, payload)
    except SystemExit as error:
        st.error(str(error))
        return False
    st.session_state["dirty"] = True
    if did_auto_approve:
        st.toast("已儲存出勤確認並自動批准（無需再到「審核」重複確認，隨時可於「審核」修改）。")
    else:
        st.toast("已儲存出勤確認")
    return True
