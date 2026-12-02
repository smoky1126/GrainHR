"""Days where a late arrival may be hidden by a skipped clock-in. HR checks CCTV and types the real minutes."""

import pandas as pd
import streamlit as st

from app.context import _text

INTRO = (
    "上班卡比更表遲一小時或以上，或者有下班卡但沒有上班卡。"
    "有些同事遲到時故意不打上班卡，所以第一張上班卡其實是午飯後那張。"
    "請看 CCTV，填實際遲到分鐘：0 是準時，留空是還未看。遲到分鐘會按月薪扣薪，並印在糧單上。"
)


def _label(value):
    try:
        day = pd.to_datetime(value)
    except (TypeError, ValueError):
        return ""
    if pd.isna(day):
        return ""
    return f"{day.day}/{day.month}"


def _clock(value):
    text = _text(value)
    return text or "—"


def day_facts(days):
    """{label: '更表 07:00-16:30 · 上班 12:34 · 下班 16:30'} from the attendance rows."""
    found = {}
    if days is None or not len(days) or "Date" not in days.columns:
        return found
    for _, row in days.iterrows():
        label = _label(row.get("Date"))
        if not label:
            continue
        found[label] = (
            f"更表 {_clock(row.get('Roster cell'))} · "
            f"上班 {_clock(row.get('DAKA in'))} · 下班 {_clock(row.get('DAKA out'))}"
        )
    return found


def editor(booked, row, prefix, readonly, days=None):
    """One minute box per flagged day. Returns True after a save."""
    from payroll.pay.payroll import cctv_days, cctv_text, parse_cctv

    flagged = cctv_days(row.get("cctv_dates"))
    if not flagged:
        return False
    staff_id = _text(row.get("staff_id"))
    stored = parse_cctv(row.get("cctv_late"))
    facts = day_facts(days)
    st.markdown("**CCTV 核對**")
    st.caption(INTRO)
    if readonly or not staff_id:
        for label, shown in flagged:
            minutes = stored.get(label)
            answer = "未看" if minutes is None else ("準時" if minutes == 0 else f"遲到 {minutes} 分鐘")
            st.caption(f"{label}：{facts.get(label) or shown} → {answer}")
        return False
    values = {}
    with st.form(f"cctv-form-{prefix}", border=False):
        for label, shown in flagged:
            values[label] = st.number_input(
                f"{label}　{facts.get(label) or shown}",
                min_value=0, step=1, value=stored.get(label), placeholder="未看",
                key=f"cctv-{prefix}-{label}",
            )
        saved = st.form_submit_button("儲存 CCTV 核對")
    if not saved:
        return False
    merged = {label: minutes for label, minutes in stored.items()}
    for label, value in values.items():
        if value is None:
            merged.pop(label, None)
        else:
            merged[label] = int(value)
    from payroll.pay.review import save_one
    save_one(booked, staff_id, {"cctv_late": cctv_text(merged)})
    st.session_state["dirty"] = True
    st.toast("已儲存 CCTV 核對")
    return True


def pending_summary(draft):
    """(people, days) still waiting for a CCTV check."""
    if draft is None or not len(draft) or "cctv_pending" not in draft.columns:
        return [], 0
    rows = draft[draft["cctv_pending"].map(_text).ne("")]
    if "pay_this" in rows.columns:
        rows = rows[rows["pay_this"].astype(bool)]
    people = []
    count = 0
    for _, row in rows.iterrows():
        labels = [part for part in _text(row.get("cctv_pending")).split("、") if part]
        count += len(labels)
        people.append(f"{_text(row.get('slip_name'))}（{'、'.join(labels)}）")
    return people, count


def review_alert(draft):
    people, count = pending_summary(draft)
    if not people:
        return
    st.warning(
        f"請看 CCTV：{len(people)} 人共 {count} 日上班卡可疑。"
        f"在下面每人的「CCTV 核對」填實際遲到分鐘，填好才可以批准。\n\n" + "、".join(people)
    )


def month_alert(draft):
    people, count = pending_summary(draft)
    if not people:
        return
    st.warning(
        f"本月有 {len(people)} 人共 {count} 日要看 CCTV 核對上班時間。"
        "到「審核」的「CCTV 核對」填實際遲到分鐘。\n\n" + "、".join(people)
    )


def today_alert(frame):
    """Today's board: people whose first clock-in is an hour late, or who have no clock-in."""
    if frame is None or not len(frame) or "CCTV" not in frame.columns:
        return
    hits = frame[pd.to_numeric(frame["CCTV"], errors="coerce").fillna(0) > 0]
    if not len(hits):
        return
    lines = []
    for _, row in hits.iterrows():
        late = pd.to_numeric(row.get("Late"), errors="coerce")
        what = f"遲 {int(late)} 分鐘" if late == late and late else "沒有上班卡"
        lines.append(
            f"{_text(row.get('Name'))}：更表 {_clock(row.get('Roster cell'))}，"
            f"上班卡 {_clock(row.get('DAKA in'))}（{what}）"
        )
    st.warning(
        "請看 CCTV 核對上班時間。這些同事可能遲到但沒有打上班卡。"
        "如真的遲到，到「審核」的「CCTV 核對」填遲到分鐘，出糧時會扣。\n\n"
        + "\n".join(f"- {line}" for line in lines)
    )
