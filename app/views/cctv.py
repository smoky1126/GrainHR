"""Days where lateness or early leaving may be hidden by a skipped punch. HR checks CCTV and types the real minutes."""

import re

import pandas as pd
import streamlit as st

from app.context import _text, rerun_fragment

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


def can_auto_approve_after_dashboard(
    row,
    *,
    remaining_cctv=None,
    remaining_absence=None,
    remaining_ot=None,
    remaining_office_late=None,
):
    """True when solving a dashboard check leaves zero pending payroll decisions for this person."""
    from payroll.pay.notes import has_unconfirmed_ot

    cctv_left = bool(_text(row.get("cctv_pending"))) if remaining_cctv is None else bool(remaining_cctv)
    abs_left = bool(_text(row.get("absence_pending"))) if remaining_absence is None else bool(remaining_absence)
    off_left = bool(_text(row.get("office_late_pending"))) if remaining_office_late is None else bool(remaining_office_late)
    ot_left = (
        has_unconfirmed_ot(row.get("ot_suggest"), row.get("ot_text"), row.get("ot_refused"))
        if remaining_ot is None
        else bool(remaining_ot)
    )
    if cctv_left or abs_left or off_left or ot_left:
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


def _saved_review_state(booked):
    """Read latest saved adjustments.xlsx answers per staff_id so front-page saves disappear instantly."""
    from payroll.pay.lines import load
    from payroll.pay.payroll import parse_absence_choices, parse_cctv

    try:
        lines, _meta = load(booked)
    except (OSError, ValueError, SystemExit):
        return {}
    if lines is None or "staff_id" not in getattr(lines, "columns", []):
        return {}
    found = {}
    for _, line in lines.iterrows():
        staff_id = _text(line.get("staff_id"))
        if not staff_id:
            continue
        found[staff_id] = {
            "cctv_late": parse_cctv(line.get("cctv_late")),
            "cctv_early": parse_cctv(line.get("cctv_early")),
            "absence_choices": parse_absence_choices(line.get("absence_choices")),
            "ot_text": _text(line.get("ot_text")),
            "ot_refused": _text(line.get("ot_refused")),
            "slip_late": _text(line.get("slip_late")),
            "approved": _text(line.get("approved")),
        }
    return found


def _ot_brief(row):
    """Compact 1-line OT summary like '2.5h（5/12、6/12 等）' for the front-page queue."""
    sug = _text(row.get("ot_suggest"))
    dates = re.findall(r"\b(\d{1,2}/\d{1,2})\b", sug)
    hrs = row.get("ot_hours_detected")
    try:
        hrs_f = float(hrs or 0)
    except (TypeError, ValueError):
        hrs_f = 0.0
    h_txt = f"{hrs_f:g}小時" if hrs_f > 0 else "加班"
    if dates:
        shown = "、".join(dates[:4]) + (f" 等 {len(dates)} 日" if len(dates) > 4 else "")
        return f"{h_txt}（{shown}）"
    return h_txt


def _other_anomaly_brief(row):
    from payroll.core.labels import chinese_note

    issue = chinese_note(row.get("review"))
    if issue:
        return issue[:48] + "…" if len(issue) > 48 else issue
    bits = []
    early_txt = _text(row.get("early_text"))
    late_txt = _text(row.get("late_text"))
    if early_txt:
        bits.append(f"早退 {early_txt}")
    if late_txt:
        bits.append(f"遲到 {late_txt}")
    return " · ".join(bits) or "出勤異常待確認"


def checking_now():
    """True while a front-page anomaly card is open, so a reload does not wipe the answer being typed."""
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
    """Unified front-page daily anomaly hub sharing the exact same unsolved queue as 審核.

    Categories: CCTV, 缺勤 (no punch), 加班 (OT), 寫字樓遲到, and 其他異常 (early leave,
    punch without roster, missing punch, etc.). Solving an item on the spot auto-approves
    the staff member when no other pending decisions remain, removing them from both the
    front page and 審核 (always modifiable anytime under 審核 → 已批准).
    """
    from datetime import date

    from app.access import books as visible_books
    from app.components.cards import callout
    from app.components.tables import style_days
    from app.state import problem_people
    from app.views.absence import editor as absence_editor
    from app.views.review_cards import _clock_summary, _has_ot, _office_slip_late, _unified_ot_panel
    from payroll.core.config import book_info, parse_month
    from payroll.core.labels import chinese_note
    from payroll.ingest.store import cached_frame, get_frame
    from payroll.pay.notes import cctv_text, has_unconfirmed_ot
    from payroll.pay.review import save_one

    today = date.today()
    buckets = {
        "cctv": [],
        "absence": [],
        "ot": [],
        "office_late": [],
        "other": [],
    }
    unique_people = set()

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
            draft = draft.copy()
            draft["book"] = book
            probs = problem_people(draft)
            if probs is None or not len(probs):
                continue
            booked = book_info(info, book)
            saved_map = _saved_review_state(booked)

            for _, raw_row in probs.iterrows():
                staff_id = _text(raw_row.get("staff_id"))
                if not staff_id:
                    continue
                row = raw_row.copy()
                sv = saved_map.get(staff_id) or {}
                if sv:
                    if sv["cctv_late"] or sv["cctv_early"]:
                        row["cctv_late"] = cctv_text(sv["cctv_late"])
                        row["cctv_early"] = cctv_text(sv["cctv_early"])
                    if sv["ot_text"]:
                        row["ot_text"] = sv["ot_text"]
                    if sv["ot_refused"]:
                        row["ot_refused"] = sv["ot_refused"]
                    if sv["slip_late"]:
                        row["slip_late"] = sv["slip_late"]
                    if sv["approved"]:
                        row["approved"] = sv["approved"]

                # 1. CCTV pending (shop & production books only)
                cctv_labels = []
                if book != "admin":
                    raw_c = [p for p in _text(row.get("cctv_pending")).split("、") if p]
                    if raw_c:
                        lm = sv.get("cctv_late") or {}
                        em = sv.get("cctv_early") or {}
                        cctv_labels = unanswered(raw_c, lm, em)
                row["cctv_pending"] = "、".join(cctv_labels)

                # 2. Absence pending (scheduled shift with zero punches)
                raw_a = [p for p in _text(row.get("absence_pending")).split("、") if p and p.lower() != "nan"]
                done_a = sv.get("absence_choices") or {}
                abs_labels = [lbl for lbl in raw_a if lbl not in done_a]
                row["absence_pending"] = "、".join(abs_labels)

                # 3. Office late pending
                off_days = _text(row.get("office_late_days"))
                off_pending = bool(book == "admin" and off_days and _text(row.get("slip_late")) not in {"yes", "no"})
                row["office_late_pending"] = off_days if off_pending else ""

                # 4. OT pending (date-aware: catches brand-new OT days even after earlier approval)
                ot_pend = has_unconfirmed_ot(row.get("ot_suggest"), row.get("ot_text"), row.get("ot_refused"))

                approved_now = _text(row.get("approved")).upper() in {"Y", "是"}
                person_key = (key, book, staff_id)

                if cctv_labels:
                    oldest = max((_age(_first_label(lbl), today, year) for lbl in cctv_labels), default=0)
                    buckets["cctv"].append((oldest, key, info, book, row, cctv_labels))
                    unique_people.add(person_key)
                if abs_labels:
                    oldest = max((_age(_first_label(lbl), today, year) for lbl in abs_labels), default=0)
                    buckets["absence"].append((oldest, key, info, book, row, abs_labels))
                    unique_people.add(person_key)
                if ot_pend:
                    sug_dates = re.findall(r"\b(\d{1,2}/\d{1,2})\b", _text(row.get("ot_suggest")))
                    oldest = max((_age(lbl, today, year) for lbl in sug_dates), default=0)
                    buckets["ot"].append((oldest, key, info, book, row, sug_dates))
                    unique_people.add(person_key)
                if off_pending:
                    off_dates = re.findall(r"\b(\d{1,2}/\d{1,2})\b", off_days)
                    oldest = max((_age(lbl, today, year) for lbl in off_dates), default=0)
                    buckets["office_late"].append((oldest, key, info, book, row, off_dates))
                    unique_people.add(person_key)

                # 5. Any other unapproved anomaly (early leave, punch without roster, missing punch, etc.)
                if not (cctv_labels or abs_labels or ot_pend or off_pending) and not approved_now:
                    ref_dates = re.findall(
                        r"\b(\d{1,2}/\d{1,2})\b",
                        f"{_text(row.get('early_text'))} {_text(row.get('late_text'))} {_text(row.get('review'))}",
                    )
                    oldest = max((_age(lbl, today, year) for lbl in ref_dates), default=0)
                    buckets["other"].append((oldest, key, info, book, row, ref_dates))
                    unique_people.add(person_key)

    non_empty = [k for k in ("cctv", "absence", "office_late", "ot", "other") if buckets[k]]
    if not non_empty:
        return

    cat_labels = {
        "cctv": f"CCTV 核對 ({len(buckets['cctv'])})",
        "absence": f"缺勤確認 ({len(buckets['absence'])})",
        "office_late": f"寫字樓遲到 ({len(buckets['office_late'])})",
        "ot": f"加班確認 ({len(buckets['ot'])})",
        "other": f"其他異常 ({len(buckets['other'])})",
    }

    with st.container(border=True):
        st.markdown(f"**每日異常待核對** · {today.month}月（共 **{len(unique_people)}** 人）")
        st.caption(
            "所有待處理出勤異常（CCTV、缺勤、加班、早退、遲到）統一在此顯示；"
            "即場解決後會自動批准並同步從「審核」移除，隨時可於「審核 → 已批准」修改。"
        )
        if st.session_state.get("home-anomaly-cat") not in non_empty:
            st.session_state["home-anomaly-cat"] = non_empty[0]
        picked_cat = st.segmented_control(
            "異常類別",
            options=non_empty,
            format_func=lambda k: cat_labels[k],
            required=True,
            label_visibility="collapsed",
            key="home-anomaly-cat",
        ) or non_empty[0]

        items = sorted(buckets[picked_cat], key=lambda item: (-item[0], _text(item[4].get("slip_name"))))
        if picked_cat == "cctv":
            count = sum(len(item[5]) for item in items)
            st.warning(
                f"有 {len(items)} 人共 {count} 次打卡可疑（沒有打卡或時間異常），最舊已 {items[0][0]} 日。"
                "CCTV 錄影會被覆蓋，請盡快核對。"
            )
        elif picked_cat == "absence":
            count = sum(len(item[5]) for item in items)
            st.info(f"有 {len(items)} 人共 {count} 日有排班但沒有打卡，請核對是否有上班、無薪假或病假。")
        elif picked_cat == "ot":
            st.info("以下同事有昨日或較早日期的偵測加班，請向同事或主管確認（可批核、不批、或選補鐘／支薪）。")
        elif picked_cat == "office_late":
            st.info("寫字樓同事遲到 15 分鐘或以上（不扣薪），請決定是否印在糧單。")
        else:
            st.info("以下同事有早退、欠卡、無排班打卡或其他出勤提醒，核實後可即場批准。")

        max_default = 8
        show_all = True
        if len(items) > max_default:
            show_all = st.toggle(
                f"顯示全部 {len(items)} 人（目前顯示前 {max_default} 人）",
                value=False,
                key=f"home-show-all-{picked_cat}",
            )
        visible_items = items if show_all else items[:max_default]

        frames = {}
        for oldest, key, info, book, row, labels in visible_items:
            name = _text(row.get("slip_name"))
            staff_id = _text(row.get("staff_id"))
            dept = _text(row.get("department"))
            dept_tag = f"（{dept}）" if dept else ""
            if picked_cat == "cctv":
                summary = f"{'、'.join(labels)} · {oldest} 日前"
            elif picked_cat == "absence":
                summary = f"沒有打卡：{'、'.join(labels)} · {oldest} 日前"
            elif picked_cat == "ot":
                summary = _ot_brief(row)
            elif picked_cat == "office_late":
                summary = _text(row.get("office_late_days"))
            else:
                summary = _other_anomaly_brief(row)

            prefix = f"home-{picked_cat}-{key}-{book}-{staff_id}"
            r_l, r_r = st.columns([3.4, 0.9], vertical_alignment="center")
            r_l.markdown(f"**{name}**{dept_tag} · {summary}")
            opened = r_r.toggle("核對", key=f"{OPEN_PREFIX}{prefix}")
            if not opened:
                continue

            if key not in frames:
                frames[key] = cached_frame("days", key)
            days = frames[key]
            roster_name = _text(row.get("roster_name"))
            own = None
            if days is not None and roster_name and "Name" in getattr(days, "columns", []):
                own = days[days["Name"].astype(str) == roster_name]
            booked = book_info(info, book)

            with st.container(border=True):
                if picked_cat == "cctv":
                    if editor(booked, row, prefix, False, own, _has_ot(row), auto_approve=True):
                        rerun_fragment()
                elif picked_cat == "absence":
                    if absence_editor(booked, row, prefix, False, auto_approve=True):
                        rerun_fragment()
                elif picked_cat == "ot":
                    if own is not None and len(own):
                        ot_days_box = st.expander(f"查看本月打卡明細（{len(own)} 天）", on_change="rerun")
                        if ot_days_box.open:
                            with ot_days_box:
                                st.dataframe(style_days(own), hide_index=True, width="stretch", alt=f"{name} 本月打卡明細")
                    _unified_ot_panel(booked, None, row, book, staff_id, False, own, auto_approve=True, key_prefix=prefix)
                elif picked_cat == "office_late":
                    _office_slip_late(booked, None, row, book, staff_id, False, auto_approve=True, key_prefix=prefix)
                else:
                    note_txt = chinese_note(row.get("review"))
                    if note_txt:
                        callout(note_txt)
                    _clock_summary(booked, None, row, book, staff_id, False)
                    if own is not None and len(own):
                        other_days_box = st.expander(f"查看本月打卡明細（{len(own)} 天）", on_change="rerun")
                        if other_days_box.open:
                            with other_days_box:
                                st.dataframe(style_days(own), hide_index=True, width="stretch", alt=f"{name} 本月打卡明細")
                    if _has_ot(row):
                        _unified_ot_panel(booked, None, row, book, staff_id, False, own, auto_approve=True, key_prefix=prefix)
                    if "已累積，未發放" in _text(row.get("review")):
                        leaver_choice = st.segmented_control(
                            "離職前已累積的勤工獎（點選即儲存）",
                            ["未決定", "發放", "不發放"],
                            default="未決定",
                            required=True,
                            key=f"home-leaver-bonus-{prefix}",
                        ) or "未決定"
                        if leaver_choice != "未決定":
                            save_one(booked, staff_id, {
                                "bonus_leaver": "pay" if leaver_choice == "發放" else "skip",
                                "approved": "Y",
                            })
                            st.session_state["dirty"] = True
                            st.toast(f"已儲存 {name} 的勤工獎決定並批准。")
                            rerun_fragment()
                    elif st.button(
                        "確認已核對並批准",
                        icon=":material/check_circle:",
                        type="primary",
                        key=f"home-approve-{prefix}",
                    ):
                        save_one(booked, staff_id, {"approved": "Y"})
                        st.session_state["dirty"] = True
                        st.toast(f"已批准 {name}（隨時可於「審核 → 已批准」修改）。")
                        rerun_fragment()
