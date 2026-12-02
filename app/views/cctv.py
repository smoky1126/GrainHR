"""Days where lateness or early leaving may be hidden by a skipped punch. HR checks CCTV and types the real minutes."""

import pandas as pd
import streamlit as st

from app.context import _text

INTRO = (
    "有些同事遲到或早走時故意不打卡，所以打卡時間不可信。請看 CCTV，填實際分鐘："
    "0 是準時，留空是還未看。分鐘會按月薪扣薪，並印在糧單上。"
)
# (row field with flagged days, adjustment field, box heading, what the minutes mean)
KINDS = (
    ("cctv_dates", "cctv_late", "上班", "遲到", "上班卡比更表遲一小時或以上，或者沒有上班卡：填實際遲到分鐘。"),
    ("cctv_out_dates", "cctv_early", "下班", "早走", "沒有下班卡，或最後一張下班卡其實是午飯：填比更表早走的分鐘。"),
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

    groups = [
        (kind, cctv_days(row.get(kind[0])), parse_cctv(row.get(kind[1])))
        for kind in KINDS
    ]
    groups = [group for group in groups if group[1]]
    if not groups:
        return False
    staff_id = _text(row.get("staff_id"))
    facts = day_facts(days)
    st.markdown("**CCTV 核對**")
    st.caption(INTRO)
    if readonly or not staff_id:
        for (_flag, _field, part, word, _hint), flagged, stored in groups:
            for label, shown in flagged:
                minutes = stored.get(label)
                answer = "未看" if minutes is None else (f"準時{part}" if minutes == 0 else f"{word} {minutes} 分鐘")
                st.caption(f"{label} {part}：{facts.get(label) or shown} → {answer}")
        return False
    values = {}
    with st.form(f"cctv-form-{prefix}", border=False):
        for (_flag, field, part, word, hint), flagged, stored in groups:
            st.caption(hint)
            for label, shown in flagged:
                values[(field, label)] = st.number_input(
                    f"{label} {part}（{word}分鐘）　{facts.get(label) or shown}",
                    min_value=0, step=1, value=stored.get(label), placeholder="未看",
                    key=f"cctv-{prefix}-{field}-{label}",
                )
        saved = st.form_submit_button("儲存 CCTV 核對")
    if not saved:
        return False
    changes = {}
    for (_flag, field, _part, _word, _hint), _flagged, stored in groups:
        merged = dict(stored)
        for (key, label), value in values.items():
            if key != field:
                continue
            if value is None:
                merged.pop(label, None)
            else:
                merged[label] = int(value)
        changes[field] = cctv_text(merged)
    from payroll.pay.review import save_one
    save_one(booked, staff_id, changes)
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
        f"請看 CCTV：{len(people)} 人共 {count} 次打卡可疑。"
        f"在下面每人的「CCTV 核對」填實際遲到或早走分鐘，填好才可以批准。\n\n" + "、".join(people)
    )


def month_alert(draft):
    people, count = pending_summary(draft)
    if not people:
        return
    st.warning(
        f"本月有 {len(people)} 人共 {count} 次打卡要看 CCTV 核對。"
        "到「審核」的「CCTV 核對」填實際遲到或早走分鐘。\n\n" + "、".join(people)
    )


def _flagged(frame, column):
    if column not in frame.columns:
        return frame.iloc[0:0]
    return frame[pd.to_numeric(frame[column], errors="coerce").fillna(0) > 0]


def today_alert(frame):
    """The day board: a clock-in an hour late or missing, and, for a finished day, a missing clock-out."""
    if frame is None or not len(frame):
        return
    lines = []
    for _, row in _flagged(frame, "CCTV").iterrows():
        late = pd.to_numeric(row.get("Late"), errors="coerce")
        what = f"遲 {int(late)} 分鐘" if late == late and late else "沒有上班卡"
        lines.append(
            f"{_text(row.get('Name'))}：更表 {_clock(row.get('Roster cell'))}，"
            f"上班卡 {_clock(row.get('DAKA in'))}（{what}）"
        )
    for _, row in _flagged(frame, "CCTV out").iterrows():
        lines.append(
            f"{_text(row.get('Name'))}：更表 {_clock(row.get('Roster cell'))}，"
            f"最後下班卡 {_clock(row.get('DAKA out'))}（沒有正式下班卡）"
        )
    if not lines:
        return
    st.warning(
        "請看 CCTV 核對上下班時間。這些同事可能遲到或早走但沒有打卡。"
        "如屬實，到「審核」的「CCTV 核對」填分鐘，出糧時會扣。\n\n"
        + "\n".join(f"- {line}" for line in lines)
    )
