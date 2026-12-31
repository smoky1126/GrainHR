"""Days where lateness or early leaving may be hidden by a skipped punch. HR checks CCTV and types the real minutes."""

import pandas as pd
import streamlit as st

from app.context import _text

INTRO = (
    "有些同事遲到或早走時故意不打卡，所以打卡時間不可信。請看 CCTV，填實際分鐘："
    "0 是準時，留空是還未看。分鐘會按月薪扣薪，並印在糧單上。"
    "CCTV 已經刪掉、無法判斷時，勾不確定：不扣薪、不印糧單，批准不再被擋住。要扣薪請自行填扣薪分鐘。"
    "有加班時，每一天的遲到和早退都可以勾補鐘：不扣薪、不印糧單。沒有加班就不能補鐘。"
    "照打卡只確認這一格：上班格用上班卡計遲到，下班格用下班卡計早退。"
)
OPEN_PREFIX = "cctv-open-"
NOTHING_ENTERED = "未儲存：沒有填任何答案。準時請填 0，看不到請勾不確定，或勾照打卡。"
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


def _punch_count(value):
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return 0
    return 0 if number < 0 else number


def punch_line(count, clocks):
    """How many times DAKA recorded, and the forgotten-clock-in hint for three punches."""
    count = _punch_count(count)
    if not count:
        return ""
    listed = _text(clocks)
    line = f"打卡 {count} 次"
    if listed:
        line += f"（{listed}）"
    if count == 3 and listed.startswith("下班"):
        line += "，很可能忘記打上班卡，請看 CCTV"
    elif count == 3:
        line += "，少一次打卡，請看 CCTV"
    return line


def day_facts(days):
    """{label: '更表 07:00-16:30 · 上班 12:34 · 下班 16:30 · 打卡 3 次…'} from the attendance rows."""
    found = {}
    if days is None or not len(days) or "Date" not in days.columns:
        return found
    for _, row in days.iterrows():
        label = _label(row.get("Date"))
        if not label:
            continue
        parts = [
            f"更表 {_clock(row.get('Roster cell'))}",
            f"上班 {_clock(row.get('DAKA in'))}",
            f"下班 {_clock(row.get('DAKA out'))}",
        ]
        punches = punch_line(row.get("DAKA count"), row.get("DAKA clocks"))
        if punches:
            parts.append(punches)
        found[label] = " · ".join(parts)
    return found


def real_gaps(days):
    """{label: (late minutes, early minutes)} from the roster and the two clocks.

    A missing clock is None. Leaving before the roster end counts in full, because
    this is the choice that the punches are real.
    """
    from payroll.attendance.days import SHIFT, _minutes, _text

    found = {}
    if days is None or not len(getattr(days, "index", [])) or "Date" not in days.columns:
        return found
    for _, row in days.iterrows():
        label = _label(row.get("Date"))
        match = SHIFT.search(_text(row.get("Roster cell")))
        if not label or not match:
            continue
        start = _minutes(match.group(0).split("-")[0])
        end = _minutes(match.group(0).split("-")[1])
        arrived = _minutes(row.get("DAKA in"))
        left = _minutes(row.get("DAKA out"))
        if start is None or end is None or (arrived is None and left is None):
            continue
        if end <= start:
            end += 24 * 60
            if arrived is not None and arrived <= start:
                arrived += 24 * 60
            if left is not None and left <= start:
                left += 24 * 60
        late = None if arrived is None else max(0, arrived - start)
        early = None if left is None else max(0, end - left)
        found[label] = (late, early)
    return found


def _punch_caption(word, minutes):
    if not minutes:
        return f"照打卡（準時）"
    return f"照打卡（{word}{minutes}）"


def companion_early_rows(early_text, late_flags, early_flags, early_marks):
    """Early leave on a CCTV lateness day, still to confirm because 補鐘 was not ticked."""
    from payroll.pay.payroll import CCTV_COVER, _minute_parts, cctv_days

    late_labels = {label for label, _shown in cctv_days(late_flags)}
    early_labels = {label for label, _shown in cctv_days(early_flags)}
    rows = []
    for label, minutes in _minute_parts(early_text):
        if label not in late_labels or label in early_labels:
            continue
        if early_marks.get(label) == CCTV_COVER:
            continue
        rows.append((label, f"{minutes}分鐘"))
    return rows


def can_auto_approve_after_dashboard(row, *, remaining_cctv=False, remaining_absence=False):
    """True when solving a dashboard check leaves zero pending payroll decisions for this person."""
    if remaining_cctv or remaining_absence:
        return False
    if _text(row.get("office_late_pending")):
        return False
    if _text(row.get("ot_suggest")) and not _text(row.get("ot_text")):
        return False
    if "已累積，未發放" in _text(row.get("review")):
        return False
    return True


def _format_cctv_answer(minutes, part, word):
    from payroll.pay.payroll import CCTV_COVER, CCTV_UNSURE

    if minutes is None:
        return "未看"
    if minutes == CCTV_UNSURE:
        return "不確定（不印糧單）"
    if minutes == CCTV_COVER:
        return "補鐘（不扣薪）"
    if minutes == 0:
        return f"準時{part}"
    return f"{word} {minutes} 分鐘"


def editor(booked, row, prefix, readonly, days=None, has_ot=False, *, auto_approve=False):
    """One minute box per flagged day. Collapses into a 1-line editable summary once all days are answered."""
    from payroll.pay.payroll import CCTV_COVER, CCTV_UNSURE, cctv_days, cctv_text, parse_cctv

    groups = [
        (kind, cctv_days(row.get(kind[0])), parse_cctv(row.get(kind[1])))
        for kind in KINDS
    ]
    early_kind = KINDS[1]
    extra_early = companion_early_rows(
        row.get("early_text"), row.get("cctv_dates"), row.get("cctv_out_dates"),
        parse_cctv(row.get("cctv_early")),
    )
    if extra_early:
        groups = [
            (kind, flagged + (extra_early if kind is early_kind else []), stored)
            if kind is early_kind else (kind, flagged, stored)
            for kind, flagged, stored in groups
        ]
        if not any(kind is early_kind for kind, _flagged, _stored in groups):
            groups.append((early_kind, extra_early, parse_cctv(row.get("cctv_early"))))
    groups = [group for group in groups if group[1]]
    if not groups:
        return False
    staff_id = _text(row.get("staff_id"))
    facts = day_facts(days)
    gaps = real_gaps(days)
    all_answered = all(
        stored.get(label) is not None
        for (_kind, flagged, stored) in groups
        for label, _shown in flagged
    )

    if readonly or not staff_id:
        st.markdown("**CCTV 核對**")
        for (_flag, _field, part, word, _hint), flagged, stored in groups:
            for label, shown in flagged:
                answer = _format_cctv_answer(stored.get(label), part, word)
                st.caption(f"{label} {part}：{facts.get(label) or shown} → {answer}")
        return False

    extra_labels = {label for label, _shown in extra_early}

    def _render_form():
        values = {}
        with st.form(f"cctv-form-{prefix}", border=True):
            for (_flag, field, part, word, hint), flagged, stored in groups:
                standard = [item for item in flagged if item[0] not in extra_labels]
                added = [item for item in flagged if item[0] in extra_labels]

                def draw(items, allow_cover):
                    for label, shown in items:
                        saved_minutes = stored.get(label)
                        unsure = saved_minutes == CCTV_UNSURE
                        covered = saved_minutes == CCTV_COVER
                        gap = gaps.get(label)
                        detail = facts.get(label) or shown
                        st.markdown(f"**{label} {part}** · {detail}")
                        cols = st.columns([1.25, 0.9, 0.9, 1.45], vertical_alignment="bottom")
                        values[(field, label)] = cols[0].number_input(
                            f"實際{word}分鐘",
                            min_value=0, step=1, value=None if unsure or covered else saved_minutes,
                            placeholder="0 = 準時", key=f"cctv-{prefix}-{field}-{label}",
                        )
                        values[(field, label, "unsure")] = cols[1].checkbox(
                            "不確定", value=unsure, key=f"cctv-unsure-{prefix}-{field}-{label}",
                        )
                        if allow_cover and (has_ot or covered):
                            values[(field, label, "cover")] = cols[2].checkbox(
                                "補鐘", value=covered, disabled=not has_ot,
                                key=f"cctv-cover-{prefix}-{field}-{label}",
                            )
                        side = None if gap is None else (gap[0] if field == "cctv_late" else gap[1])
                        if side is not None:
                            values[(field, label, "punch")] = cols[3].checkbox(
                                _punch_caption(word, side), value=False,
                                key=f"cctv-punch-{prefix}-{field}-{label}",
                            )

                if standard:
                    st.caption(hint)
                    draw(standard, True)
                if added:
                    st.caption("上面的早退沒有勾補鐘，這裡確認當日早退：")
                    draw(added, False)
            saved = st.form_submit_button("儲存 CCTV 核對", type="primary")
        return values, saved

    if all_answered:
        summary_bits = [
            f"{label}{part}：{_format_cctv_answer(stored.get(label), part, word)}"
            for (_flag, _field, part, word, _hint), flagged, stored in groups
            for label, _shown in flagged
        ]
        st.markdown(f"**CCTV 核對** · :green-badge[已核對]  \n{' · '.join(summary_bits)}")
        with st.expander("修改 CCTV 核對", icon=":material/edit:", expanded=False):
            values, saved = _render_form()
    else:
        hdr = st.columns([3.0, 1.0], vertical_alignment="center")
        hdr[0].markdown("**CCTV 核對**")
        with hdr[1]:
            with st.container(horizontal=True, horizontal_alignment="right"):
                with st.popover("說明", icon=":material/help:"):
                    st.caption(INTRO)
        values, saved = _render_form()

    if not saved:
        return False
    changes = {}
    remaining_cctv = False
    for (_flag, field, _part, _word, _hint), flagged, stored in groups:
        merged = dict(stored)
        for key, value in values.items():
            if len(key) != 2 or key[0] != field:
                continue
            label = key[1]
            gap = gaps.get(label)
            side = None if gap is None else (gap[0] if field == "cctv_late" else gap[1])
            if values.get((field, label, "punch")) and side is not None:
                merged[label] = side
            elif values.get((field, label, "cover")):
                merged[label] = CCTV_COVER
            elif values.get((field, label, "unsure")):
                merged[label] = CCTV_UNSURE
            elif value is None:
                merged.pop(label, None)
            else:
                merged[label] = int(value)
        if any(merged.get(lbl) is None for lbl, _sh in flagged):
            remaining_cctv = True
        changes[field] = cctv_text(merged)
    if all(changes[field] == cctv_text(stored) for (_flag, field, *_rest), _flagged, stored in groups):
        st.warning(NOTHING_ENTERED)
        return False
    did_auto_approve = False
    if auto_approve and can_auto_approve_after_dashboard(
        row,
        remaining_cctv=remaining_cctv,
        remaining_absence=bool(_text(row.get("absence_pending"))),
    ):
        changes["approved"] = "Y"
        did_auto_approve = True
    from payroll.pay.review import save_one
    with st.spinner("儲存中…"):
        rebuilt = save_one(booked, staff_id, changes)
    st.session_state["dirty"] = True
    if did_auto_approve:
        st.toast("已儲存 CCTV 核對並自動批准（無需再到「審核」重複確認，隨時可於「審核」修改）。")
    elif rebuilt is False:
        st.toast("已儲存 CCTV 核對。系統正在更新考勤，扣薪金額會在一兩分鐘內更新。")
    else:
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


def unanswered(labels, late_marks, early_marks):
    """Pending labels such as 18/11上班 that have no saved CCTV answer yet."""
    left = []
    for label in labels:
        day = _first_label(label)
        marks = early_marks if label.endswith("下班") else late_marks
        if day and day in marks:
            continue
        left.append(label)
    return left


def _saved_marks(booked):
    """Saved CCTV answers by staff id. A draft being rebuilt may not show them yet."""
    from payroll.pay.lines import load
    from payroll.pay.payroll import parse_cctv

    try:
        lines, _meta = load(booked)
    except (OSError, ValueError, SystemExit):
        return {}
    if lines is None or "staff_id" not in getattr(lines, "columns", []):
        return {}
    found = {}
    for _, line in lines.iterrows():
        staff_id = _text(line.get("staff_id"))
        if staff_id:
            found[staff_id] = (parse_cctv(line.get("cctv_late")), parse_cctv(line.get("cctv_early")))
    return found


def checking_now():
    """True while a front-page CCTV card is open, so a reload does not wipe the answer being typed."""
    return any(
        str(key).startswith(OPEN_PREFIX) and value is True
        for key, value in st.session_state.items()
    )


def _open_months(today):
    from payroll.core.history import is_issued

    key = f"{today.year}-{today.month:02d}"
    return [] if is_issued(key) else [key]


@st.fragment
def home_panel():
    """This calendar month's unchecked daily items (CCTV + no-punch absences), oldest first.

    Solving an item here auto-approves the staff member if they have no other pending
    payroll decisions (so 審核 never asks again), while keeping everything editable in 審核.
    """
    from datetime import date

    from app.access import books as visible_books
    from app.views.absence import editor as absence_editor, saved_absence_marks
    from payroll.core.config import book_info, parse_month
    from payroll.ingest.store import get_frame

    today = date.today()
    waiting_cctv = []
    waiting_abs = []
    for key in _open_months(today):
        try:
            info = parse_month(key)
        except (OSError, SystemExit):
            continue
        year = int(key[:4])
        for book in visible_books():
            draft = get_frame("draft", key, book)
            if draft is None or not len(draft):
                continue
            booked = book_info(info, book)
            # 1. CCTV checks (shop & production books only)
            if book != "admin" and "cctv_pending" in draft.columns:
                rows = draft[draft["cctv_pending"].map(_text).ne("")]
                if "pay_this" in rows.columns:
                    rows = rows[rows["pay_this"].astype(bool)]
                saved = _saved_marks(booked) if len(rows) else {}
                for _, row in rows.iterrows():
                    labels = [part for part in _text(row.get("cctv_pending")).split("、") if part]
                    staff_id = _text(row.get("staff_id"))
                    late_marks, early_marks = saved.get(staff_id, ({}, {}))
                    labels = unanswered(labels, late_marks, early_marks)
                    if not labels:
                        continue
                    if staff_id in saved:
                        from payroll.pay.payroll import cctv_text
                        row = row.copy()
                        row["cctv_late"] = cctv_text(late_marks)
                        row["cctv_early"] = cctv_text(early_marks)
                    oldest = max((_age(_first_label(label), today, year) for label in labels), default=0)
                    waiting_cctv.append((oldest, key, info, book, row, labels))

            # 2. Scheduled shift with zero punches (absence_pending — all visible books)
            if "absence_pending" in draft.columns:
                a_rows = draft[draft["absence_pending"].map(_text).ne("")]
                if "pay_this" in a_rows.columns:
                    a_rows = a_rows[a_rows["pay_this"].astype(bool)]
                saved_abs = saved_absence_marks(booked) if len(a_rows) else {}
                for _, row in a_rows.iterrows():
                    labels = [
                        part for part in _text(row.get("absence_pending")).split("、")
                        if part and part.lower() != "nan"
                    ]
                    staff_id = _text(row.get("staff_id"))
                    done_map = saved_abs.get(staff_id, {})
                    labels = [lbl for lbl in labels if lbl not in done_map]
                    if not labels:
                        continue
                    oldest = max((_age(_first_label(label), today, year) for label in labels), default=0)
                    waiting_abs.append((oldest, key, info, book, row, labels))

    if not waiting_cctv and not waiting_abs:
        return

    with st.container(border=True):
        st.markdown(f"**每日待核對（CCTV／缺勤）** · {today.month}月")
        st.caption("在這裡核對完成後會自動記錄（如無其他加班或遲到待決，會自動批准，不用在「審核」重複確認；隨時可於「審核」修改）。")

        if waiting_cctv:
            waiting_cctv.sort(key=lambda item: -item[0])
            count = sum(len(item[5]) for item in waiting_cctv)
            st.warning(
                f"CCTV 核對：{len(waiting_cctv)} 人共 {count} 次打卡可疑（沒有打卡，或打卡時間不合理），最舊的已經 {waiting_cctv[0][0]} 日。"
                "CCTV 錄影會被覆蓋，請盡快核對，填實際遲到或早走分鐘。",
            )
            from payroll.ingest.store import cached_frame
            frames = {}
            for oldest, key, info, book, row, labels in waiting_cctv:
                name = _text(row.get("slip_name"))
                staff_id = _text(row.get("staff_id"))
                prefix = f"home-{key}-{book}-{staff_id}"
                st.markdown(f"**{name}** · {'、'.join(labels)} · {oldest} 日前")
                if not st.toggle("核對 CCTV", key=f"{OPEN_PREFIX}{prefix}"):
                    continue
                if key not in frames:
                    frames[key] = cached_frame("days", key)
                days = frames[key]
                roster_name = _text(row.get("roster_name"))
                own = None
                if days is not None and roster_name and "Name" in getattr(days, "columns", []):
                    own = days[days["Name"].astype(str) == roster_name]
                has_ot = any(
                    float(row.get(k) or 0) > 0
                    for k in ("opening_ot_hours", "ot_hours_detected", "ot_hours")
                    if str(row.get(k) or "").replace(".", "", 1).replace("-", "", 1).isdigit()
                )
                if editor(book_info(info, book), row, prefix, False, own, has_ot, auto_approve=True):
                    st.rerun(scope="fragment")

        if waiting_abs:
            if waiting_cctv:
                st.divider()
            waiting_abs.sort(key=lambda item: -item[0])
            abs_count = sum(len(item[5]) for item in waiting_abs)
            st.info(
                f"缺勤確認：{len(waiting_abs)} 人共 {abs_count} 日有排班但沒有打卡紀錄，請確認是否有上班、無薪假或病假。",
            )
            for oldest, key, info, book, row, labels in waiting_abs:
                name = _text(row.get("slip_name"))
                staff_id = _text(row.get("staff_id"))
                prefix = f"home-abs-{key}-{book}-{staff_id}"
                st.markdown(f"**{name}** · 沒有打卡：{'、'.join(labels)} · {oldest} 日前")
                if not st.toggle("確認出勤", key=f"{OPEN_PREFIX}{prefix}"):
                    continue
                if absence_editor(book_info(info, book), row, prefix, False, auto_approve=True):
                    st.rerun(scope="fragment")
