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


def _age(label, today, year):
    from datetime import date

    try:
        day, month = (int(part) for part in label[:5].split("/")[:2])
        return max((today - date(year, month, day)).days, 0)
    except ValueError:
        return 0


def _first_label(text):
    import re

    match = re.match(r"(\d{1,2}/\d{1,2})", text)
    return match.group(1) if match else ""


# CCTV checking started with this month; older months were settled without it.
FIRST_MONTH = "2026-11"


def _open_months(today):
    from payroll.core.history import is_issued

    year, month = (int(part) for part in FIRST_MONTH.split("-"))
    keys = []
    while (year, month) <= (today.year, today.month):
        key = f"{year}-{month:02d}"
        if not is_issued(key):
            keys.append(key)
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return keys


def home_panel():
    """Unchecked punches of every unissued month, oldest first, with the boxes to answer them.

    CCTV footage is overwritten after a while, so these are checked from the
    first page as they come in, not at month end.
    """
    from datetime import date

    from app.access import books as visible_books
    from payroll.core.config import book_info, parse_month
    from payroll.ingest.store import get_frame

    today = date.today()
    waiting = []
    for key in _open_months(today):
        try:
            info = parse_month(key)
        except (OSError, SystemExit):
            continue
        year = int(key[:4])
        for book in visible_books():
            if book == "admin":
                continue
            draft = get_frame("draft", key, book)
            if draft is None or "cctv_pending" not in draft.columns:
                continue
            rows = draft[draft["cctv_pending"].map(_text).ne("")]
            if "pay_this" in rows.columns:
                rows = rows[rows["pay_this"].astype(bool)]
            for _, row in rows.iterrows():
                labels = [part for part in _text(row.get("cctv_pending")).split("、") if part]
                oldest = max((_age(_first_label(label), today, year) for label in labels), default=0)
                waiting.append((oldest, key, info, book, row, labels))
    with st.container(border=True):
        st.markdown("**CCTV 核對**")
        if not waiting:
            st.success("沒有要看 CCTV 的打卡。")
            return
        waiting.sort(key=lambda item: -item[0])
        count = sum(len(item[5]) for item in waiting)
        st.warning(
            f"{len(waiting)} 人共 {count} 次打卡可疑（沒有打卡，或打卡時間不合理），要看 CCTV。"
            f"最舊的已經 {waiting[0][0]} 日。CCTV 錄影會被覆蓋，請盡快核對，填實際遲到或早走分鐘。"
        )
        frames = {}
        for oldest, key, info, book, row, labels in waiting:
            if key not in frames:
                frames[key] = get_frame("days", key)
            days = frames[key]
            name = _text(row.get("slip_name"))
            staff_id = _text(row.get("staff_id"))
            with st.expander(f"{name} · {'、'.join(labels)} · {oldest} 日前"):
                roster_name = _text(row.get("roster_name"))
                own = None
                if days is not None and roster_name and "Name" in days.columns:
                    own = days[days["Name"].astype(str) == roster_name]
                if editor(book_info(info, book), row, f"home-{key}-{book}-{staff_id}", False, own):
                    st.rerun()
