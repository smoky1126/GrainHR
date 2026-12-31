import html

import streamlit as st

from app.components.cards import callout, kpi, mark_step as _mark
from app.components.chips import chips
from app.components.format import hk
from app.components.tables import style_days as _day_style
from app.context import (
    DEMO, _absence_pending, _cctv_pending, _office_late_pending, _ot_pending, _patch,
    _pull_daka, _remember, _text, rerun_fragment,
)
from app.state import problem_people
from app.views.attendance import _days_for
from payroll.core.coerce import as_float as _number
from payroll.core.config import book_info, parse_month
from payroll.core.holidays import holiday_count, holiday_known
from payroll.core.labels import BOOKS, chinese_note
from payroll.core.money import bonus_rule_text
from payroll.pay.review import approve_all, save_one


def _is_approved(row):
    return _text(row.get("approved")).upper() in {"Y", "是"}


def _blockers(row):
    """Hard blockers that must be confirmed before approval."""
    out = []
    if _cctv_pending(row):
        out.append("CCTV 核對")
    if _absence_pending(row):
        out.append("缺勤確認")
    if _office_late_pending(row):
        out.append("寫字樓遲到決定")
    return out


def _needs_action(row):
    return (
        _cctv_pending(row)
        or _absence_pending(row)
        or _ot_pending(row)
        or _office_late_pending(row)
    )


def _cctv_done_earlier(row):
    """True when CCTV was flagged on this person and already fully answered."""
    has_flag = bool(_text(row.get("cctv_dates")) or _text(row.get("cctv_out_dates")))
    return has_flag and not _cctv_pending(row)


def _has_ot(row):
    for key in ("opening_ot_hours", "ot_hours_detected", "ot_hours"):
        try:
            if float(row.get(key) or 0) > 0:
                return True
        except (TypeError, ValueError):
            continue
    return False


@st.dialog("一鍵批准已核實")
def _confirm_approve_all(month_key, pairs, skipped):
    count = len(pairs)
    st.write(f"將批准 **{count} 位**已核實、無待決事項的同事。")
    if skipped:
        st.caption(f"另有 {skipped} 位同事仍有待處理項目（CCTV、缺勤、加班或遲到決定），本次會自動跳過。")
    if not st.button("確定批准", type="primary"):
        return
    info = parse_month(month_key)
    grouped = {}
    for book, staff_id in pairs:
        grouped.setdefault(book, []).append(staff_id)
    for book, ids in grouped.items():
        approve_all(book_info(info, book), ids)
        for staff_id in ids:
            st.session_state.pop(f"yes-{book}-{staff_id}", None)
    st.session_state.pop("approve_open", None)
    st.session_state["dirty"] = True
    st.toast(f"已批准 {count} 人")
    st.rerun()


def _render_audit_history(info, draft, staff=None):
    """Plain-Chinese approval & verification history for the selected month."""
    from app.access import current_role
    from payroll.pay.audit_log import load_month_audit

    audit_df = load_month_audit(info["key"], current_role(), draft=draft, staff=staff)
    if audit_df is None or not len(audit_df):
        st.info("這個月暫未有審核、CCTV 核對或調整紀錄。")
        return

    c_cat, c_q = st.columns([2.2, 1.4], vertical_alignment="bottom")
    with c_cat:
        cat_counts = audit_df["category"].value_counts().to_dict()
        cat_opts = ["全部", "已批准", "CCTV 核對", "兼職核對", "缺勤確認", "加班設定", "其他調整"]
        cat_opts = [c for c in cat_opts if c == "全部" or cat_counts.get(c, 0) > 0]
        picked_cat = st.segmented_control(
            "紀錄類別",
            cat_opts,
            format_func=lambda c: f"全部 ({len(audit_df)})" if c == "全部" else f"{c} ({cat_counts.get(c, 0)})",
            default="全部",
            required=True,
            key=f"review-audit-cat-{info['key']}",
            label_visibility="collapsed",
        ) or "全部"
    with c_q:
        q = (
            st.text_input(
                "搜尋紀錄",
                key=f"review-audit-q-{info['key']}",
                type="search",
                live=True,
                placeholder="搜尋員工、操作人或內容…",
                label_visibility="collapsed",
            )
            or ""
        ).strip().lower()

    shown = audit_df
    if picked_cat != "全部":
        shown = shown[shown["category"] == picked_cat]
    if q:
        hay = (
            shown["employee"].astype(str) + " " + shown["who"].astype(str) + " "
            + shown["item"].astype(str) + " " + shown["detail"].astype(str)
        ).str.lower()
        shown = shown[hay.str.contains(q, regex=False)]

    if not len(shown):
        st.caption("沒有符合篩選條件的紀錄。")
        return

    display = shown[["time", "who", "employee", "item", "detail"]].rename(columns={
        "time": "時間",
        "who": "操作人",
        "employee": "員工",
        "item": "項目",
        "detail": "內容",
    })
    st.dataframe(
        display,
        hide_index=True,
        width="stretch",
        alt="本月審核及核對紀錄",
        column_config={
            "時間": st.column_config.TextColumn("時間", width="small", pinned=True),
            "操作人": st.column_config.TextColumn("操作人", width="small"),
            "員工": st.column_config.TextColumn("員工", width="medium", pinned=True),
            "項目": st.column_config.TextColumn("項目", width="small"),
            "內容": st.column_config.TextColumn("內容", width="large"),
        },
    )


def step_problems(info, status, draft, readonly, staff=None):
    if status["problems"] == "wait":
        if status.get("problems_reason") == "joiners":
            detail = "請先到「薪金表」為新同事設定薪金。"
        else:
            detail = "請先到「出勤紀錄」等出勤資料同步完成。"
        _mark("審核", "wait", detail)
        return draft
    if draft is None:
        _mark("審核", "todo", "薪金尚未計算。請在側欄打開進階並按重新檢查。")
        return draft

    people = status.get("people")
    if people is None:
        people = problem_people(draft)

    pt_rows_list = []
    try:
        from app.context import pt_rows
        from payroll.pay.part_time import PT_BOOKS
        pt_rows_list = pt_rows(info)
    except SystemExit:
        PT_BOOKS = {}
    pt_unverified = sum(row.get("unverified", 0) for row in pt_rows_list if row.get("pay_this") == "Y")
    pt_has_checks = any(row.get("checks") for row in pt_rows_list if row.get("pay_this") == "Y")

    if (people is None or len(people) == 0) and not pt_has_checks:
        _mark("審核", "done", "本月全職及兼職均無待處理例外項目，可以直接前往「出糧」。")
        st.space("small")
        st.markdown("**本月審核紀錄**")
        _render_audit_history(info, draft, staff=staff)
        return draft

    total_n = 0 if people is None else len(people)
    if total_n:
        raw_approved = people["approved"].astype(str).str.strip().str.upper().isin(["Y", "是"])
        needs_mask = people.apply(_needs_action, axis=1)
        # Safety net: any person with a newly arrived unanswered decision ALWAYS resurfaces into 需處理
        approved_mask = raw_approved & ~needs_mask
    else:
        approved_mask = None
        needs_mask = None
    waiting = people[~approved_mask] if total_n else people
    wait_count = 0 if waiting is None else len(waiting)
    done_n = total_n - wait_count

    pending = people[needs_mask] if total_n else people
    ready = waiting.drop(index=pending.index, errors="ignore") if wait_count else waiting
    needs_action_n = 0 if pending is None else len(pending)
    ready_n = 0 if ready is None else len(ready)

    # Compact KPI summary strip (replaces stacked warning banners)
    kpi_cols = st.columns(4)
    with kpi_cols[0]:
        kpi(
            "全職審核進度",
            f"{done_n} / {total_n}",
            "全職已全部批准" if wait_count == 0 else f"尚餘 {wait_count} 人未批准",
            "ok" if wait_count == 0 else "info",
        )
    with kpi_cols[1]:
        kpi(
            "需處理決定",
            f"{needs_action_n} 人",
            "CCTV / 缺勤 / 加班 / 遲到" if needs_action_n else "全部已確認",
            "block" if needs_action_n else "ok",
        )
    with kpi_cols[2]:
        kpi(
            "可直接批准",
            f"{ready_n} 人",
            "無待決事項，可一鍵批准" if ready_n else "暫無待直批項目",
            "info" if ready_n else "muted",
        )
    with kpi_cols[3]:
        kpi(
            "兼職待核對",
            f"{pt_unverified} 筆",
            "請於「兼職」分頁核對" if pt_unverified else "兼職已全部核對",
            "todo" if pt_unverified else "ok",
        )

    st.space("small")

    from app.access import books as visible_books
    chosen = []
    if total_n:
        for book, label in visible_books().items():
            group = people[people["book"].astype(str).eq(book)] if "book" in people.columns else people.iloc[0:0]
            if len(group):
                g_needs = group.apply(_needs_action, axis=1)
                g_done = group["approved"].astype(str).str.strip().str.upper().isin(["Y", "是"]) & ~g_needs
                left_n = int((~g_done).sum())
                chosen.append((book, f"{label} ({left_n})" if left_n else label, group))
        if not chosen and "book" not in people.columns:
            p_needs = people.apply(_needs_action, axis=1)
            p_done = people["approved"].astype(str).str.strip().str.upper().isin(["Y", "是"]) & ~p_needs
            left_n = int((~p_done).sum())
            chosen = [("bg", f"{BOOKS['bg']} ({left_n})" if left_n else BOOKS["bg"], people)]

    show_pt_tab = bool(pt_rows_list)
    section_keys = [book for book, _label, _group in chosen] + (["pt"] if show_pt_tab else []) + ["history"]
    section_labels = {book: label for book, label, _group in chosen}
    if show_pt_tab:
        section_labels["pt"] = f"兼職 ({pt_unverified})" if pt_unverified else "兼職"
    section_labels["history"] = "審核紀錄"

    if not section_keys:
        return draft

    bar_left, bar_right = st.columns([2.6, 1.4], vertical_alignment="center")
    with bar_left:
        active_key = st.segmented_control(
            "審核範圍",
            section_keys,
            format_func=lambda k: section_labels[k],
            default=section_keys[0],
            required=True,
            key=f"review-book-{info['key']}",
            label_visibility="collapsed",
        ) or section_keys[0]
    with bar_right:
        if not readonly and ready_n > 0:
            with st.container(horizontal=True, horizontal_alignment="right"):
                if st.button(
                    f"一鍵批准已核實 ({ready_n})",
                    type="primary",
                    icon=":material/done_all:",
                    key=f"approve-ready-{info['key']}",
                ):
                    pairs = []
                    for book in visible_books():
                        grp = ready[ready["book"].astype(str).eq(book)] if "book" in ready.columns else ready
                        pairs.extend((book, _text(value)) for value in grp["staff_id"] if _text(value))
                    st.session_state["approve_open"] = (info["key"], tuple(pairs), needs_action_n)

    opened = st.session_state.get("approve_open")
    if opened and not readonly:
        _confirm_approve_all(*opened)

    if active_key == "history":
        _render_audit_history(info, draft, staff=staff)
    elif active_key == "pt":
        from app.views.salary_editor import _pt_verify_panel
        st.caption("兼職工時按實際打卡計算（每 0.25 小時為單位），核對完成後即可於「出糧」下載過數 CSV。")
        for company, comp_label in PT_BOOKS.items():
            comp_rows = [row for row in pt_rows_list if row["company"] == company]
            if not comp_rows:
                continue
            st.markdown(f"**{comp_label}**")
            _pt_verify_panel(info, company, comp_rows, readonly, key_prefix="review")
    else:
        book, _label, group = next(item for item in chosen if item[0] == active_key)
        book_needs = group.apply(_needs_action, axis=1) if len(group) else group["approved"].astype(bool)
        book_approved = group["approved"].astype(str).str.strip().str.upper().isin(["Y", "是"]) & ~book_needs
        action_rows = group[book_needs] if len(group) else group
        ready_rows = group[~book_approved & ~book_needs] if len(group) else group
        done_rows = group[book_approved]

        bucket_labels = {
            "action": f"需處理 ({len(action_rows)})",
            "ready": f"可直批 ({len(ready_rows)})",
            "done": f"已批准 ({len(done_rows)})",
            "all": f"全部 ({len(group)})",
        }
        default_bucket = "action" if len(action_rows) else ("ready" if len(ready_rows) else "all")
        bucket_key = f"review-bucket-{info['key']}-{book}"
        view = st.segmented_control(
            "篩選狀態",
            ["action", "ready", "done", "all"],
            format_func=lambda k: bucket_labels[k],
            default=default_bucket,
            required=True,
            key=bucket_key,
            label_visibility="collapsed",
        ) or default_bucket

        shown = (
            action_rows if view == "action"
            else ready_rows if view == "ready"
            else done_rows if view == "done"
            else group
        )
        _review_one(info, book, shown, readonly, view)
    return draft


def _queue_tag_and_priority(row):
    if _cctv_pending(row):
        return 0, "[CCTV]"
    if _absence_pending(row):
        return 0, "[缺勤]"
    if _office_late_pending(row):
        return 1, "[遲到]"
    if _ot_pending(row):
        return 1, "[加班]"
    if _is_approved(row):
        return 4, "[✓]"
    return 2, "[可批]"


def _queue_summary(row):
    if _cctv_done_earlier(row) and not _needs_action(row):
        return "CCTV 已核對"
    issue = chinese_note(row.review)
    if not issue:
        early_m = int(_number(row.get("early_mins_detected")))
        late_m = int(_number(row.get("late_mins_detected")))
        if early_m and late_m:
            issue = f"遲到 {late_m} 分、早退 {early_m} 分"
        elif early_m:
            issue = f"早退 {early_m} 分鐘"
        elif late_m:
            issue = f"遲到 {late_m} 分鐘"
        else:
            issue = "有加班"
    return issue[:24] + "…" if len(issue) > 24 else issue


def _review_one(info, book, rows, readonly, view):
    """Searchable plain-language queue on the left, focused review card on the right."""
    if rows is None or not len(rows):
        if view == "action":
            st.success("這份糧單沒有待處理項目。可切換至「可直批」一鍵批准。")
        elif view == "ready":
            st.info("目前沒有可直接批准的同事。")
        elif view == "done":
            st.caption("尚未批准任何同事。")
        else:
            st.caption("沒有需要審核的同事。")
        return

    left, right = st.columns([1.05, 2.25], gap="medium")
    with left:
        query = (
            st.text_input(
                "搜尋同事",
                key=f"review-search-{info['key']}-{book}",
                type="search",
                live=True,
                placeholder="搜尋姓名或店舖…",
                label_visibility="collapsed",
            )
            or ""
        ).strip().lower()

    items = []
    for _, row in rows.iterrows():
        staff_id = _text(row.staff_id)
        if not staff_id:
            continue
        name = _text(row.slip_name)
        shop = _text(row.get("department"))
        if query and query not in name.lower() and query not in shop.lower():
            continue
        priority, tag = _queue_tag_and_priority(row)
        issue = _queue_summary(row)
        label = f"{tag} {name}" + (f" · {shop}" if shop else "") + (f" · {issue}" if issue else "")
        items.append((priority, name, staff_id, label))

    items.sort(key=lambda item: (item[0], item[1]))
    ids = [item[2] for item in items]
    labels = [item[3] for item in items]
    if not labels:
        with left:
            st.caption("沒有符合搜尋條件的同事。")
        return

    pick_key = f"review-pick-{info['key']}-{book}-{view}"
    if st.session_state.get(pick_key) not in labels:
        st.session_state[pick_key] = labels[0]
    with left:
        choice = st.radio("同事清單", labels, key=pick_key, label_visibility="collapsed")

    index = labels.index(choice)
    staff_id = ids[index]
    next_label = labels[index + 1] if index + 1 < len(labels) else None
    with right:
        _problem_card(info, book, staff_id, readonly, pick_key=pick_key, next_label=next_label)


def _absence_editor(booked, row, book, staff_id, readonly):
    from app.views.absence import editor
    if editor(booked, row, f"{book}-{staff_id}", readonly):
        st.rerun(scope="fragment")


def _clock_summary(booked, draft, row, book, staff_id, readonly):
    """Compact attendance facts summary + instant one-click office decisions."""
    from payroll.core.money import (
        LATE_DEDUCT_MINUTES, LATE_FREE_COUNT, LATE_GRACE_MINUTES, PAY_DEDUCT_MINUTES,
    )
    from payroll.pay.payroll import (
        _minute_parts, clock_review, cover_outcome, cover_sentence, parse_cctv,
    )

    facts = clock_review(
        row.get("late_text"), row.get("early_text"),
        row.get("late_mins_detected"), row.get("early_mins_detected"), row.get("ot_hours_detected"),
    )
    if not (facts["late_mins"] or facts["early_mins"] or facts["ot_hours"] or _number(row.get("late_deduct_mins"))):
        return

    office = book == "admin"
    bullets = []
    if facts["late_mins"]:
        detail = f"（{_text(row.get('late_text'))}）" if _text(row.get("late_text")) else ""
        bullets.append(f"**遲到**：{facts['late_times']} 次，共 {facts['late_mins']} 分鐘{detail}")
    if facts["early_mins"]:
        detail = f"（{_text(row.get('early_text'))}）" if _text(row.get("early_text")) else ""
        bullets.append(f"**早退**：{facts['early_times']} 次，共 {facts['early_mins']} 分鐘{detail}")

    opening_ot = _number(row.get("opening_ot_hours"))
    opening_ot_mins = int(round(opening_ot * 60))
    pool = opening_ot_mins + facts["ot_mins"]
    if _text(row.get("ot_hours_paid")):
        try:
            pool = opening_ot_mins + int(round(float(row.get("ot_hours_paid")) * 60))
        except (TypeError, ValueError):
            pool = opening_ot_mins + facts["ot_mins"]
    outcome = cover_outcome(
        row.get("late_text"), row.get("early_text"),
        parse_cctv(row.get("cctv_late")), parse_cctv(row.get("cctv_early")), pool,
    )
    sentence = cover_sentence(outcome)
    if sentence:
        bullets.append(f"**補鐘結算**：{sentence}")

    charged = _number(row.get("late_deduct_mins"))
    if not office and charged:
        left_early = int(_number(row.get("early_deduct_mins")))
        split = f"（遲到 {int(charged) - left_early} 分、早走 {left_early} 分）" if left_early else ""
        bullets.append(f"**預計扣薪**：{int(charged)} 分鐘{split}，{hk(row.get('minute_deduct_amount'))}")

    late_parts = _minute_parts(row.get("late_text"))
    late_count = sum(1 for _label, minutes in late_parts if int(minutes) > LATE_GRACE_MINUTES)
    cutoff = PAY_DEDUCT_MINUTES if late_count > LATE_FREE_COUNT else (LATE_DEDUCT_MINUTES + 1)
    buffered = [f"{label} {minutes}分" for label, minutes in late_parts if 0 < int(minutes) < cutoff]

    if bullets or buffered:
        head = st.columns([3.2, 0.8], vertical_alignment="center")
        head[0].markdown("**考勤摘要**")
        if buffered and not office:
            rule = f"{PAY_DEDUCT_MINUTES} 分鐘以下" if cutoff == PAY_DEDUCT_MINUTES else f"{LATE_DEDUCT_MINUTES} 分鐘或以下"
            with head[1]:
                with st.container(horizontal=True, horizontal_alignment="right"):
                    with st.popover("免扣明細", icon=":material/info:"):
                        st.caption(f"{'、'.join(buffered)} 不扣薪（{rule}）。")
        if bullets:
            st.markdown("\n".join(f"- {b}" for b in bullets))

    if office:
        _office_slip_late(booked, draft, row, book, staff_id, readonly)
        forgot = facts["forgot"]
        if forgot:
            _office_forgot_confirm(booked, draft, row, book, staff_id, readonly, forgot)


def _office_forgot_confirm(booked, draft, row, book, staff_id, readonly, forgot):
    shown = "、".join(f"{day} {minutes}分鐘" for day, minutes in forgot)
    st.warning(f"遲到時間異常長，可能是忘記打上班卡：{shown}")
    stored = _text(row.get("time_choice"))
    labels = ["未確認", "真的遲到", "忘記打上班卡"]
    codes = {"未確認": "", "真的遲到": "real", "忘記打上班卡": "forgot"}
    current = next((label for label, code in codes.items() if code == stored), "未確認")
    if readonly:
        st.caption(f"遲到確認：{current}")
        return
    choice = st.segmented_control(
        "確認情況（點選即儲存）", labels, default=current, required=True, key=f"time-{book}-{staff_id}",
    ) or current
    if codes[choice] != stored:
        save_one(booked, staff_id, {"time_choice": codes[choice]})
        if draft is not None:
            _patch(draft, staff_id, book, time_choice=codes[choice])
        st.session_state["dirty"] = True
        st.toast("已儲存遲到確認")
        rerun_fragment()


def _office_slip_late(booked, draft, row, book, staff_id, readonly, *, auto_approve=False, key_prefix=""):
    """One-click decision on whether >=15m office lateness prints on the payslip."""
    from payroll.core.money import OFFICE_SLIP_MINUTES

    days = _text(row.get("office_late_days"))
    if not days:
        return False
    stored = _text(row.get("slip_late"))
    labels = ["未決定", "印在糧單", "不印糧單"]
    codes = {"未決定": "", "印在糧單": "yes", "不印糧單": "no"}
    current = next((label for label, code in codes.items() if code == stored), "未決定")
    ns = key_prefix or f"{book}-{staff_id}"
    with st.container(border=True):
        st.markdown(f"**寫字樓遲到決定** · {days}")
        st.caption(f"遲到 {OFFICE_SLIP_MINUTES} 分鐘或以上只作糧單記錄，不扣薪。")
        if readonly:
            st.caption(f"目前決定：{current}")
            return False
        choice = st.segmented_control(
            "是否印在糧單（點選即儲存）",
            labels,
            default=current,
            required=True,
            key=f"slip-late-{ns}",
        ) or current
        if codes[choice] != stored:
            changes = {"slip_late": codes[choice]}
            did_auto = False
            if auto_approve and codes[choice] in {"yes", "no"}:
                from app.views.cctv import can_auto_approve_after_dashboard
                if can_auto_approve_after_dashboard(row, remaining_office_late=False):
                    changes["approved"] = "Y"
                    did_auto = True
            save_one(booked, staff_id, changes)
            if draft is not None:
                patch_vals = {
                    "slip_late": codes[choice],
                    "office_late_pending": "" if codes[choice] else days,
                }
                if did_auto:
                    patch_vals["approved"] = "Y"
                _patch(draft, staff_id, book, **patch_vals)
            st.session_state["dirty"] = True
            if did_auto:
                st.toast("已儲存遲到決定並自動批准（無需再到「審核」重複確認）。")
            else:
                st.toast("已儲存遲到決定")
            rerun_fragment()
            return True
    return False


def _sync_ot_memo_state(ns, saved_memo, suggested):
    from payroll.pay.payroll import review_hours

    memo_key = f"otmemo-{ns}"
    base_key = f"otbase-{ns}"
    hours = review_hours(suggested or saved_memo)
    if memo_key not in st.session_state:
        st.session_state[memo_key] = hours
        st.session_state[base_key] = hours
    elif (
        suggested
        and saved_memo
        and review_hours(saved_memo) != review_hours(suggested)
        and st.session_state.get(memo_key) == review_hours(saved_memo)
        and not st.session_state.get(f"otkept-{ns}")
    ):
        st.session_state[memo_key] = hours
        st.session_state[base_key] = hours
        st.session_state[f"otkept-{ns}"] = True
    elif st.session_state.get(memo_key) == st.session_state.get(base_key) and st.session_state.get(memo_key) != hours:
        st.session_state[memo_key] = hours
        st.session_state[base_key] = hours
    return memo_key, base_key, hours


def _unified_ot_panel(booked, draft, row, book, staff_id, readonly, days, *, auto_approve=False, key_prefix=""):
    """Single unified Overtime & Time-off-in-lieu (補鐘) card replacing 4 fragmented forms."""
    from payroll.pay.payroll import (
        CCTV_COVER, _minute_parts, cctv_days, cctv_text, ot_day_rows,
        parse_cctv, parse_ot_refused, review_hours,
    )

    ns = key_prefix or f"{book}-{staff_id}"

    saved_memo = _text(row.get("ot_text"))
    suggested = _text(row.get("ot_suggest"))
    all_days = _text(row.get("ot_days"))
    detected = _number(row.get("ot_hours_detected"))
    opening_ot = _number(row.get("opening_ot_hours"))
    office = book == "admin"

    late_flagged = {label for label, _shown in cctv_days(row.get("cctv_dates"))}
    early_flagged = {label for label, _shown in cctv_days(row.get("cctv_out_dates"))}
    cover_late = [
        (label, mins) for label, mins in _minute_parts(row.get("late_text"))
        if label not in late_flagged
    ]
    cover_early = [
        (label, mins) for label, mins in _minute_parts(row.get("early_text"))
        if label not in early_flagged
    ]
    show_cover = (not office) and _has_ot(row) and bool(cover_late or cover_early)
    show_ot = bool(saved_memo or suggested or all_days or detected > 0)
    if not show_ot and not show_cover:
        return ""

    memo_key, base_key, hours = _sync_ot_memo_state(ns, saved_memo, suggested)
    day_rows = ot_day_rows(days, all_days or hours) if show_ot else []
    refused = set(parse_ot_refused(row.get("ot_refused")))
    stored_late = parse_cctv(row.get("cctv_late"))
    stored_early = parse_cctv(row.get("cctv_early"))
    stored_choice = "支薪" if _text(row.ot_choice) in {"Pay", "支薪"} else "補鐘"

    hdr = st.columns([2.6, 1.4], vertical_alignment="center")
    hdr[0].markdown("**加班與補鐘**")
    if opening_ot > 0 and not office:
        hdr[1].caption(f"上月結餘加班：{opening_ot:g} 小時")

    if readonly:
        if detected > 0:
            st.caption(f"加班處理：{stored_choice}" + (f"（{_number(row.ot_hours_paid) or detected:g} 小時）" if stored_choice == "支薪" else ""))
        for stamp, note, _clocks in day_rows:
            st.caption(f"· {note}" + ("（不批）" if stamp in refused else ""))
        if show_cover:
            chosen_c = [f"{lb} 遲到" for lb, _m in cover_late if stored_late.get(lb) == CCTV_COVER]
            chosen_c += [f"{lb} 早退" for lb, _m in cover_early if stored_early.get(lb) == CCTV_COVER]
            if chosen_c:
                st.caption("已選補鐘：" + "、".join(chosen_c))
        return st.session_state.get(memo_key, hours)

    with st.form(f"unified-ot-{ns}", border=True):
        # 1. Pay vs Exchange choice
        choice = stored_choice
        paid_hours = None
        if detected > 0:
            c1, c2 = st.columns([1.4, 1.6], vertical_alignment="bottom")
            choice = c1.segmented_control(
                "加班處理方式",
                ["補鐘", "支薪"],
                default=stored_choice,
                required=True,
                key=f"ot-{ns}",
            ) or stored_choice
            current_paid = _number(row.ot_hours_paid) or detected
            paid_hours = c2.number_input(
                "支薪時數（選擇「支薪」時生效）",
                min_value=0.0,
                step=0.5,
                value=float(current_paid),
                key=f"hrs-{ns}",
            )

        # 2. Per-day OT approval checkboxes (2-column compact grid)
        ot_picks = {}
        if day_rows:
            st.caption("批准加班日子（取消勾選＝不計加班費、不印糧單、不可補鐘）")
            grid = st.columns(2)
            for idx, (stamp, note, _clocks) in enumerate(day_rows):
                ot_picks[stamp] = grid[idx % 2].checkbox(
                    note,
                    value=stamp not in refused,
                    key=f"otday-{ns}-{stamp}",
                )

        # 3. Late/Early cover (補鐘) checkboxes (2-column compact grid)
        cover_picks = {}
        if show_cover:
            st.caption("勾選以加班補鐘的日子（不扣薪、不印糧單）")
            cgrid = st.columns(2)
            all_cover = [
                ("cctv_late", lb, f"{lb} 遲到 {mins} 分鐘", stored_late.get(lb) == CCTV_COVER)
                for lb, mins in cover_late
            ] + [
                ("cctv_early", lb, f"{lb} 早退 {mins} 分鐘", stored_early.get(lb) == CCTV_COVER)
                for lb, mins in cover_early
            ]
            for idx, (field, lb, label_txt, checked) in enumerate(all_cover):
                cover_picks[(field, lb)] = cgrid[idx % 2].checkbox(
                    label_txt,
                    value=checked,
                    key=f"cover-{field}-{ns}-{lb}",
                )

        # 4. Collapsible payslip memo text (auto-generated by default)
        memo_differs = bool(suggested and saved_memo and review_hours(saved_memo) != review_hours(suggested))
        with st.expander("修改糧單加班備註文字（已自動產生）", expanded=memo_differs):
            if suggested and not saved_memo:
                st.caption("系統已按打卡自動產生，批准或儲存時會一併採用。")
            elif memo_differs:
                st.caption("此格為最新打卡建議，與先前儲存文字不同；按下方儲存即改用此內容。")
            memo = st.text_area("加班備註", key=memo_key, label_visibility="collapsed", height=96)

        saved_btn = st.form_submit_button(
            "確認並儲存加班" if auto_approve else "儲存加班與補鐘",
            type="primary",
        )

    if not saved_btn:
        return memo

    changes = {}
    refused_changed = False
    if detected > 0:
        new_choice = "Pay" if choice == "支薪" else "Exchange"
        new_paid = paid_hours if choice == "支薪" else ""
        old_choice = "Pay" if stored_choice == "支薪" else "Exchange"
        if new_choice != old_choice or (
            new_choice == "Pay" and paid_hours is not None and abs(paid_hours - (_number(row.ot_hours_paid) or 0)) > 0.001
        ):
            changes["ot_choice"] = new_choice
            changes["ot_hours_paid"] = new_paid

    if day_rows:
        chosen_refused = [stamp for stamp, kept in ot_picks.items() if not kept]
        if set(chosen_refused) != refused:
            changes["ot_refused"] = "、".join(chosen_refused)
            refused_changed = True

    if show_cover:
        for field, stored_map in (("cctv_late", stored_late), ("cctv_early", stored_early)):
            merged = dict(stored_map)
            touched = False
            for (k_field, lb), checked in cover_picks.items():
                if k_field != field:
                    continue
                touched = True
                if checked:
                    merged[lb] = CCTV_COVER
                elif merged.get(lb) == CCTV_COVER:
                    merged.pop(lb, None)
            if touched and cctv_text(merged) != cctv_text(stored_map):
                changes[field] = cctv_text(merged)

    memo_edited = memo != st.session_state.get(base_key, memo)
    if show_ot and (memo_edited or not saved_memo or memo_differs):
        if not refused_changed or memo_edited:
            changes["ot_text"] = memo

    did_auto = False
    if auto_approve:
        from app.views.cctv import can_auto_approve_after_dashboard
        if can_auto_approve_after_dashboard(row, remaining_ot=False):
            changes["approved"] = "Y"
            did_auto = True

    if not changes:
        st.toast("沒有改動")
        return memo

    result = save_one(booked, staff_id, changes)
    if draft is not None:
        _patch(draft, staff_id, book, **changes)
    st.session_state["dirty"] = True

    if refused_changed and not memo_edited and result:
        from payroll.ingest import store
        fresh = store.get_frame("draft", booked["key"], book)
        if fresh is not None and "staff_id" in fresh.columns:
            hit = fresh[fresh["staff_id"].map(_text) == staff_id]
            if len(hit):
                new_text = _text(hit.iloc[0].get("ot_suggest"))
                follow = {"ot_text": new_text}
                if did_auto:
                    follow["approved"] = "Y"
                save_one(booked, staff_id, follow)
                if draft is not None:
                    _patch(draft, staff_id, book, **follow)
        for key in ("otmemo", "otbase", "otkept"):
            st.session_state.pop(f"{key}-{ns}", None)
    else:
        st.session_state[base_key] = memo

    if draft is not None:
        _remember(booked, draft)
    if did_auto:
        st.toast("已確認加班並自動批准（無需再到「審核」重複確認，隨時可於「審核」修改）。")
    else:
        st.toast("已儲存加班與補鐘設定")
    rerun_fragment()
    return memo


@st.fragment
def _problem_card(info, book, staff_id, readonly, pick_key=None, next_label=None):
    from app.context import _draft

    staff_id = _text(staff_id)
    if not staff_id:
        return
    booked = book_info(info, book)
    draft = _draft(booked)
    if draft is None or "staff_id" not in getattr(draft, "columns", []):
        return
    hit = draft[draft["staff_id"].map(_text) == staff_id]
    if not len(hit):
        return
    row = hit.iloc[0]
    approved_now = _is_approved(row) and not _needs_action(row)
    blockers = _blockers(row)
    held = bool(blockers)
    days = _days_for(info, _text(row.roster_name))

    with st.container(border=True):
        # Zone 1: Header + single clear approve action
        head_l, head_r = st.columns([2.4, 1.6], vertical_alignment="center")
        dept = _text(row.get("department"))
        head_l.markdown(
            f"### {_text(row.slip_name)}"
            + (f"  \n<span class='pay-detail'>{html.escape(dept)}</span>" if dept else ""),
            unsafe_allow_html=True,
        )
        with head_r:
            with st.container(horizontal=True, horizontal_alignment="right"):
                if readonly:
                    chips([("已批准" if approved_now else "未批准", "ok" if approved_now else "muted")])
                elif approved_now:
                    if st.button(
                        "取消批准",
                        icon=":material/undo:",
                        key=f"unapprove-{book}-{staff_id}",
                    ):
                        save_one(booked, staff_id, {"approved": ""})
                        _patch(draft, staff_id, book, approved="")
                        st.session_state["dirty"] = True
                        st.toast("已取消批准")
                        st.rerun()
                elif held:
                    chips([(f"待完成：{'、'.join(blockers)}", "block")])
                else:
                    btn_label = "批准並看下一位" if next_label else "批准"
                    if st.button(
                        btn_label,
                        type="primary",
                        icon=":material/check_circle:",
                        key=f"approve-next-{book}-{staff_id}",
                    ):
                        from payroll.pay.notes import has_unconfirmed_ot

                        changes = {"approved": "Y"}
                        if _ot_pending(row):
                            memo_val = st.session_state.get(f"otmemo-{book}-{staff_id}")
                            if not memo_val or has_unconfirmed_ot(row.get("ot_suggest"), memo_val, row.get("ot_refused")):
                                memo_val = _text(row.get("ot_suggest"))
                            if memo_val:
                                changes["ot_text"] = memo_val
                        save_one(booked, staff_id, changes)
                        _patch(draft, staff_id, book, **changes)
                        if pick_key and next_label:
                            st.session_state[pick_key] = next_label
                        st.session_state["dirty"] = True
                        st.toast("已批准，跳至下一位" if next_label else "已批准")
                        st.rerun()

        # Zone 2: Pay impact strip + status chips + quick punch-log expander
        pay_chips = [
            (f"基本薪金 {hk(row.get('basic_salary'))}", "muted"),
            (f"預計淨薪金 {hk(row.get('net'))}", "ok"),
        ]
        deduct = _number(row.get("minute_deduct_amount")) + _number(row.get("deduct_amount"))
        if deduct > 0:
            pay_chips.append((f"扣薪 {hk(deduct)}", "block"))
        ot_pay = _number(row.get("ot_pay"))
        if ot_pay > 0:
            pay_chips.append((f"加班費 {hk(ot_pay)}", "info"))
        if _cctv_done_earlier(row):
            pay_chips.append(("✓ CCTV 已核對", "ok"))
        if approved_now:
            pay_chips.append(("✓ 已批准", "ok"))
        chips(pay_chips)

        fallback = "有加班紀錄，請確認補鐘或支薪方式。" if _number(row.get("ot_hours_detected")) > 0 else ""
        note = html.escape(chinese_note(row.review) or fallback)
        if note:
            callout(note)

        if days is not None and len(days):
            punch_box = st.expander(f"查看本月打卡明細（{len(days)} 天）", on_change="rerun")
            if punch_box.open:
                with punch_box:
                    st.caption("紅色下班時間代表加班或早退。")
                    st.dataframe(_day_style(days), hide_index=True, width="stretch")

        # Zone 3: Focused action blocks (only what needs input)
        _clock_summary(booked, draft, row, book, staff_id, readonly)

        from app.views.cctv import editor as cctv_editor
        if cctv_editor(
            booked, row, f"{book}-{staff_id}", readonly, days, _has_ot(row),
        ):
            st.rerun(scope="fragment")

        _absence_editor(booked, row, book, staff_id, readonly)

        _unified_ot_panel(booked, draft, row, book, staff_id, readonly, days)

        history = _text(row.get("bonus_history"))
        bonus_eligible = bool(row.get("bonus_ok")) or bool(_number(row.get("bonus")) or _number(row.get("bonus_paid")))
        if history and bonus_eligible:
            st.caption(f"本季勤工獎累積：{history} · 本月勤工獎 {hk(row.get('bonus'))}。")
        if "已累積，未發放" in _text(row.get("review")) and not readonly:
            choice = st.segmented_control(
                "離職前已累積的勤工獎（點選即儲存）",
                ["未決定", "發放", "不發放"],
                default="未決定",
                required=True,
                key=f"leaver-bonus-{book}-{staff_id}",
            ) or "未決定"
            if choice != "未決定":
                save_one(booked, staff_id, {"bonus_leaver": "pay" if choice == "發放" else "skip"})
                st.session_state["dirty"] = True
                st.toast("已儲存勤工獎決定")
                st.rerun(scope="fragment")

        # Zone 4: Compact advanced overrides (2-3 column grid, collapsed by default)
        adv_box = st.expander("進階調整（假期／手動扣薪／備註）", on_change="rerun")
        if adv_box.open:
            with adv_box:
                _advanced(booked, draft, row, staff_id, readonly, book)

        from app.access import current_role
        from payroll.pay.audit_log import latest_for_staff, load_month_audit
        month_audit = load_month_audit(info["key"], current_role(), draft=draft)
        stamp_line = latest_for_staff(month_audit, staff_id, _text(row.get("employee_no")))
        if stamp_line:
            st.caption(stamp_line)


def _advanced(info, draft, row, staff_id, readonly, book="bg"):
    leave_fields = [
        ("annual_taken", "年假"),
        ("sick_days", "病假"),
        ("sick_hours", "病假時數"),
        ("unpaid_days", "無薪假"),
        ("birthday_days", "生日假"),
        ("taken_rest", "已休假"),
        ("statutory_days", "公眾假期" if book == "admin" else "法定假日"),
    ]
    pay_fields = [
        ("bonus_override", "獎金調整"),
        ("manual_delta", "其他調整"),
        ("salary_deduct_days", "扣薪日數"),
    ]
    if book != "admin":
        pay_fields.append(("salary_deduct_minutes", "扣薪分鐘"))

    with st.form(f"adv-form-{book}-{staff_id}", border=False):
        values = {}
        st.caption("假期日數調整")
        lcols = st.columns(3)
        for idx, (key, label) in enumerate(leave_fields):
            help_text = None
            if key == "statutory_days":
                count = holiday_count(info, book)
                if book == "admin":
                    help_text = f"政府公布公眾假期，本月 {count} 日（不計星期日）。"
                else:
                    help_text = f"勞工處法定假日，本月 {count} 日，會加進未用休假。"
                if not holiday_known(info["year"]):
                    help_text = "本年假期表尚未收錄，請手動填入。"
            values[key] = lcols[idx % 3].number_input(
                label, value=_number(row.get(key)), key=f"{key}-{book}-{staff_id}",
                disabled=readonly, help=help_text,
            )

        st.caption("薪金與扣薪調整")
        pcols = st.columns(2)
        for idx, (key, label) in enumerate(pay_fields):
            help_text = None
            if key == "salary_deduct_days":
                help_text = "0 = 不扣，0.5 = 半天，1 = 整天。"
            elif key == "salary_deduct_minutes":
                help_text = "0 = 按規則自動計算；填寫大於 0 則改用此總分鐘數扣薪。"
            values[key] = pcols[idx % 2].number_input(
                label, value=_number(row.get(key)), key=f"{key}-{book}-{staff_id}",
                disabled=readonly, help=help_text,
            )

        tcols = st.columns(2)
        note = tcols[0].text_input("備註", value=_text(row.note), key=f"note-{book}-{staff_id}", disabled=readonly)
        ref_key = f"ownref-{book}-{staff_id}"
        if ref_key not in st.session_state:
            st.session_state[ref_key] = _text(row.get("salary_reference"))
        own_ref = tcols[1].text_input("交易編號（只限此人）", key=ref_key, disabled=readonly)
        if bool(row.get("bonus_ok")) or bool(_number(row.get("bonus")) or _number(row.get("bonus_paid"))):
            st.caption(f"{bonus_rule_text()} 本月預計勤工獎：{hk(row.get('bonus'))}。")
        save_adv = st.form_submit_button("儲存進階調整", type="primary", disabled=readonly)

    if not readonly and not DEMO:
        if st.button("立即同步 DAKA", icon=":material/sync:", key=f"daka-sync-{book}-{staff_id}"):
            _pull_daka(force=True)
            st.rerun(scope="fragment")

    if readonly or not save_adv:
        return
    changes = dict(values)
    changes["note"] = note
    changes["salary_reference"] = own_ref
    save_one(info, staff_id, changes)
    _patch(draft, staff_id, book, **changes)
    st.session_state["dirty"] = True
    _remember(info, draft)
    st.toast("已儲存進階調整")
    st.rerun(scope="fragment")
