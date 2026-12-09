import html

import streamlit as st

from app.components.cards import callout, mark_step as _mark
from app.components.chips import chips
from app.components.format import hk
from app.components.tables import style_days as _day_style
from app.context import (
    DEMO, _absence_pending, _cctv_pending, _office_late_pending, _ot_pending, _patch,
    _pull_daka, _remember, _text,
)
from app.state import problem_people
from app.views.attendance import _days_for
from payroll.core.coerce import as_float as _number
from payroll.core.config import book_info, parse_month
from payroll.core.holidays import holiday_count, holiday_known
from payroll.core.labels import BOOKS, chinese_note
from payroll.core.money import bonus_rule_text
from payroll.pay.review import approve_all, save_one

@st.dialog("全部批准")
def _confirm_approve_all(month_key, pairs, skipped):
    count = len(pairs)
    st.write(f"將批准 {count} 人。")
    if skipped:
        st.write(f"有 {skipped} 人的加班備註、缺勤或 CCTV 未確認，會跳過。")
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

@st.cache_data(ttl=600, max_entries=6, show_spinner=False)
def _cached_lunch_alerts(month_key, daka_stamp, days_stamp, limit):
    del daka_stamp, days_stamp
    import pandas as pd
    from app.views.attendance import _load_month_days
    from payroll.attendance.daka import lunch_alerts_from_days, punch_logs
    from payroll.attendance.lateness import add_punch_counts

    info = parse_month(month_key)
    days, _note = _load_month_days(info, info, DEMO)
    if days is None or not len(days):
        return pd.DataFrame()
    if info["daka"].exists() and ("DAKA clocks" not in days.columns or days["DAKA clocks"].astype(str).str.strip().eq("").all()):
        logs = punch_logs(info["daka"])
        days = add_punch_counts(days, {k: len(v) for k, v in logs.items()}, logs)
    return lunch_alerts_from_days(days, limit=limit)


def _month_lunch_alerts(info):
    from payroll.core.settings import lunch_alert_minutes
    from payroll.ingest.store import cached_frame

    limit = lunch_alert_minutes()
    stored = cached_frame("lunch_alerts", info["key"])
    if isinstance(stored, dict) and stored.get("rows") is not None:
        return stored["rows"]
    try:
        daka_stamp = info["daka"].stat().st_mtime_ns if info["daka"].exists() else None
    except OSError:
        daka_stamp = None
    days_path = info["system"] / "days.xlsx"
    try:
        days_stamp = days_path.stat().st_mtime_ns if days_path.exists() else None
    except OSError:
        days_stamp = None
    return _cached_lunch_alerts(info["key"], daka_stamp, days_stamp, limit)


def _render_lunch_alerts_tab(alerts):
    from app.components.cards import kpi
    from payroll.core.settings import lunch_alert_minutes

    limit = lunch_alert_minutes()
    st.caption(
        f"生產及零售（全職及兼職，不含寫字樓）午膳超過 {limit} 分鐘的紀錄；僅作提示，不扣薪、不阻擋出糧。"
    )
    if alerts is None or not len(alerts):
        st.success(f"這個月生產及零售暫時沒有午膳超過 {limit} 分鐘的紀錄。")
        return
    c1, c2, c3 = st.columns(3)
    with c1:
        kpi("超時次數", f"{len(alerts)} 次", f"超過 {limit} 分鐘", "warn")
    with c2:
        kpi("涉及同事", f"{alerts['姓名'].nunique()} 人", "生產及零售（FT + PT）", "info")
    with c3:
        kpi("最長午膳", f"{int(alerts['午膳分鐘'].max())} 分鐘", f"超出 +{int(alerts['超時(+分)'].max())} 分鐘", "block")
    query = (
        st.text_input(
            "搜尋午膳超時同事或地點",
            key="review-lunch-search",
            type="search",
            live=True,
            placeholder="搜尋姓名或地點…",
            label_visibility="collapsed",
        )
        or ""
    ).strip().lower()
    shown = alerts
    if query:
        mask = (
            alerts["姓名"].astype(str).str.lower().str.contains(query, regex=False)
            | alerts["地點"].astype(str).str.lower().str.contains(query, regex=False)
        )
        shown = alerts[mask]
    st.dataframe(
        shown,
        hide_index=True,
        width="stretch",
        column_config={
            "日期": st.column_config.TextColumn("日期", width="small"),
            "姓名": st.column_config.TextColumn("姓名", width="medium", pinned=True),
            "地點": st.column_config.TextColumn("地點", width="medium"),
            "午膳開始": st.column_config.TextColumn("午膳開始", width="small"),
            "午膳結束": st.column_config.TextColumn("午膳結束", width="small"),
            "午膳分鐘": st.column_config.NumberColumn("午膳分鐘", format="%d 分"),
            "超時(+分)": st.column_config.NumberColumn("超出 1 小時", format="+%d 分"),
            "打卡紀錄": st.column_config.TextColumn("全日打卡", width="large"),
        },
    )


def step_problems(info, status, draft, readonly):
    if status["problems"] == "wait":
        if status.get("problems_reason") == "joiners":
            detail = "請先到薪金表，為新同事設定薪金。"
        else:
            detail = "請先到出勤紀錄，等「出勤已核對」出現。"
        _mark("4. 審核", "wait", detail)
        return draft
    if draft is None:
        _mark("4. 審核", "todo", "薪金還沒有計算。請在側欄打開進階，按重新檢查。")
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
        _mark("4. 審核", "done", "沒有需要處理的問題。")
        return draft
    waiting = (
        people[~people["approved"].astype(str).str.strip().str.upper().isin(["Y", "是"])]
        if people is not None and len(people) else people
    )
    wait_count = 0 if waiting is None else len(waiting)
    if wait_count == 0 and pt_unverified == 0:
        _mark("4. 審核", "done", "全職及兼職問題已全部批准。")
    elif wait_count == 0:
        _mark("4. 審核", "todo", f"全職已批准，還有 {pt_unverified} 筆兼職工時未核對。")
    elif pt_unverified:
        _mark("4. 審核", "todo", f"還有 {wait_count} 位全職未批准，{pt_unverified} 筆兼職工時未核對。")
    else:
        _mark("4. 審核", "todo", f"還有 {wait_count} 人未批准。")
    if people is not None and len(people):
        st.progress((len(people) - wait_count) / len(people), text=f"{len(people) - wait_count} / {len(people)} 已批准")
        from app.views.cctv import review_alert
        review_alert(people)
    pending = waiting[waiting.apply(
        lambda row: (
            _ot_pending(row) or _absence_pending(row) or _cctv_pending(row) or _office_late_pending(row)
        ), axis=1,
    )] if wait_count else waiting
    ready = waiting.drop(index=pending.index) if wait_count else waiting
    if pending is not None and len(pending):
        st.warning(f"有 {len(pending)} 人的加班備註、缺勤、CCTV 或寫字樓遲到未確認，全部批准會跳過他們。")
    if not readonly and ready is not None and len(ready) and st.button("全部批准", icon=":material/done_all:"):
        pairs = []
        from app.access import books as visible_books
        for book in visible_books():
            group = ready[ready["book"].astype(str).eq(book)] if "book" in ready.columns else ready
            pairs.extend((book, _text(value)) for value in group["staff_id"] if _text(value))
        st.session_state["approve_open"] = (info["key"], tuple(pairs), len(pending))
    opened = st.session_state.get("approve_open")
    if opened and not readonly:
        _confirm_approve_all(*opened)
    chosen = []
    from app.access import books as visible_books
    if people is not None and len(people):
        for book, label in visible_books().items():
            group = people[people["book"].astype(str).eq(book)] if "book" in people.columns else people.iloc[0:0]
            if len(group):
                left_n = int((~group["approved"].astype(str).str.strip().str.upper().isin(["Y", "是"])).sum())
                chosen.append((book, f"{label} ({left_n})" if left_n else label, group))
        if not chosen and "book" not in people.columns:
            left_n = int((~people["approved"].astype(str).str.strip().str.upper().isin(["Y", "是"])).sum())
            chosen = [("bg", f"{BOOKS['bg']} ({left_n})" if left_n else BOOKS["bg"], people)]
    show_pt_tab = bool(pt_rows_list)
    lunch_alerts = _month_lunch_alerts(info)
    lunch_count = len(lunch_alerts) if lunch_alerts is not None else 0
    section_keys = (
        [book for book, _label, _group in chosen]
        + (["pt"] if show_pt_tab else [])
        + ["lunch"]
    )
    section_labels = {book: label for book, label, _group in chosen}
    if show_pt_tab:
        section_labels["pt"] = f"兼職 ({pt_unverified})" if pt_unverified else "兼職"
    section_labels["lunch"] = f"午膳超時 ({lunch_count})" if lunch_count else "午膳超時"
    if section_keys:
        active_key = st.segmented_control(
            "審核範圍",
            section_keys,
            format_func=lambda k: section_labels[k],
            default=section_keys[0],
            required=True,
            key=f"review-book-{info['key']}",
            label_visibility="collapsed",
        ) or section_keys[0]
        if active_key == "lunch":
            _render_lunch_alerts_tab(lunch_alerts)
        elif active_key == "pt":
            from app.views.salary_editor import _pt_verify_panel
            st.caption("工時按實際打卡計算，以 0.25 小時（15 分鐘）為單位；核對完成後才能在「出糧」下載兼職過數 CSV。")
            for company, comp_label in PT_BOOKS.items():
                comp_rows = [row for row in pt_rows_list if row["company"] == company]
                if not comp_rows:
                    continue
                st.markdown(f"**{comp_label}**")
                _pt_verify_panel(info, company, comp_rows, readonly, key_prefix="review")
        else:
            book, _label, group = next(item for item in chosen if item[0] == active_key)
            approved_mask = group["approved"].astype(str).str.strip().str.upper().isin(["Y", "是"])
            pending_rows = group[~approved_mask]
            done_rows = group[approved_mask]
            view_labels = {
                "pending": f"未批准 ({len(pending_rows)})",
                "all": f"全部 ({len(group)})",
                "done": f"已批准 ({len(done_rows)})",
            }
            view = st.segmented_control(
                "顯示",
                ["pending", "all", "done"],
                format_func=lambda k: view_labels[k],
                default="pending",
                required=True,
                key=f"review-view-{book}",
                label_visibility="collapsed",
            ) or "pending"
            shown = pending_rows if view == "pending" else done_rows if view == "done" else group
            if view == "all":
                st.caption("要再改已批准的人，先關掉批准。")
            _review_one(info, book, shown, readonly)
    return draft


def _review_one(info, book, rows, readonly):
    """A searchable queue on the left, and one person's review card on the right."""
    left, right = st.columns([1.05, 2.15], gap="medium")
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
        approved = _text(row.approved).upper() in {"Y", "是"}
        if approved:
            priority, mark = 3, "✓ "
        elif _cctv_pending(row) or _absence_pending(row):
            priority, mark = 0, "🔴 "
        elif _ot_pending(row) or _office_late_pending(row):
            priority, mark = 1, "🟠 "
        else:
            priority, mark = 2, "● "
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
        if len(issue) > 26:
            issue = issue[:26] + "…"
        items.append((priority, name, staff_id, f"{mark}{name} · {shop} · {issue}".strip(" ·")))
    items.sort(key=lambda item: (item[0], item[1]))
    ids = [item[2] for item in items]
    labels = [item[3] for item in items]
    if not labels:
        with left:
            st.caption("沒有符合條件的同事。")
        return
    pick_key = f"review-pick-{info['key']}-{book}-{len(labels)}"
    if st.session_state.get(pick_key) not in labels:
        st.session_state[pick_key] = labels[0]
    with left:
        choice = st.radio("同事", labels, key=pick_key, label_visibility="collapsed")
    index = labels.index(choice)
    staff_id = ids[index]
    row = rows[rows["staff_id"].map(_text) == staff_id].iloc[0]
    with right:
        held = _absence_pending(row) or _cctv_pending(row) or _office_late_pending(row)
        approved_now = _text(row.approved).upper() in {"Y", "是"}
        if not readonly and not held and not approved_now:
            if st.button(
                "批准並看下一位",
                type="primary",
                icon=":material/check_circle:",
                key=f"approve-next-{book}-{staff_id}",
            ):
                save_one(book_info(info, book), staff_id, {"approved": "Y"})
                if index + 1 < len(labels):
                    st.session_state[pick_key] = labels[index + 1]
                st.session_state["dirty"] = True
                st.toast("已批准，跳至下一位")
                st.rerun()
        _problem_card(info, book, staff_id, readonly)


def _absence_editor(booked, draft, row, book, staff_id, readonly):
    del draft
    from app.views.absence import editor
    if editor(booked, row, f"{book}-{staff_id}", readonly):
        st.rerun(scope="fragment")

def _has_ot(row):
    for key in ("opening_ot_hours", "ot_hours_detected", "ot_hours"):
        try:
            if float(row.get(key) or 0) > 0:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _cover_blocks(booked, draft, row, book, staff_id, readonly):
    """補鐘 on each lateness and early-leave day, when this person has overtime."""
    if not _has_ot(row):
        return
    from payroll.pay.payroll import CCTV_COVER, _minute_parts, cctv_days, cctv_text, parse_cctv

    late_flagged = {label for label, _shown in cctv_days(row.get("cctv_dates"))}
    early_flagged = {label for label, _shown in cctv_days(row.get("cctv_out_dates"))}
    late = [
        (label, minutes) for label, minutes in _minute_parts(row.get("late_text"))
        if label not in late_flagged
    ]
    early = [
        (label, minutes) for label, minutes in _minute_parts(row.get("early_text"))
        if label not in early_flagged
    ]
    if not late and not early:
        return
    stored_late = parse_cctv(row.get("cctv_late"))
    stored_early = parse_cctv(row.get("cctv_early"))
    if readonly:
        chosen = [f"{label} 遲到" for label, _minutes in late if stored_late.get(label) == CCTV_COVER]
        chosen += [f"{label} 早退" for label, _minutes in early if stored_early.get(label) == CCTV_COVER]
        if chosen:
            st.caption("補鐘：" + "、".join(chosen))
        return
    st.caption("有加班。勾了的那天當補鐘：不扣薪、不印糧單。")
    picks = {}
    with st.form(f"cover-days-{book}-{staff_id}", border=False):
        for label, minutes in late:
            picks[("cctv_late", label)] = st.checkbox(
                f"{label} 遲到 {minutes} 分鐘　補鐘",
                value=stored_late.get(label) == CCTV_COVER,
                key=f"cover-late-{book}-{staff_id}-{label}",
            )
        for label, minutes in early:
            picks[("cctv_early", label)] = st.checkbox(
                f"{label} 早退 {minutes} 分鐘　補鐘",
                value=stored_early.get(label) == CCTV_COVER,
                key=f"cover-early-{book}-{staff_id}-{label}",
            )
        if not st.form_submit_button("儲存補鐘"):
            return
    changes = {}
    for field, stored in (("cctv_late", stored_late), ("cctv_early", stored_early)):
        merged = dict(stored)
        touched = False
        for (key, label), checked in picks.items():
            if key != field:
                continue
            touched = True
            if checked:
                merged[label] = CCTV_COVER
            elif merged.get(label) == CCTV_COVER:
                merged.pop(label, None)
        if touched:
            changes[field] = cctv_text(merged)
    save_one(booked, staff_id, changes)
    _patch(draft, staff_id, book, **changes)
    st.session_state["dirty"] = True
    st.toast("已儲存補鐘")
    st.rerun(scope="fragment")


def _ot_day_picks(booked, draft, row, book, staff_id, readonly, days, text):
    """One tick per overtime day. An unticked day is not paid, not printed, and cannot cover lateness."""
    from payroll.pay.payroll import ot_day_rows, parse_ot_refused

    rows = ot_day_rows(days, text)
    if not rows:
        st.markdown("加班備註")
        return
    refused = set(parse_ot_refused(row.get("ot_refused")))
    if readonly:
        for stamp, note, _clocks in rows:
            st.markdown(f"加班備註 {note}" + ("（不批）" if stamp in refused else ""))
        return
    picks = {}
    with st.form(f"ot-days-{book}-{staff_id}", border=False):
        st.caption("加班備註：取消勾選＝不批那天加班，不計加班費、不印糧單、不可用來補鐘。")
        for stamp, note, _clocks in rows:
            picks[stamp] = st.checkbox(
                note, value=stamp not in refused, key=f"otday-{book}-{staff_id}-{stamp}",
            )
        if not st.form_submit_button("儲存加班日子"):
            return
    chosen = [stamp for stamp, kept in picks.items() if not kept]
    if set(chosen) == refused:
        st.toast("沒有改動")
        return
    text = "、".join(chosen)
    result = save_one(booked, staff_id, {"ot_refused": text})
    _patch(draft, staff_id, book, ot_refused=text)
    st.session_state["dirty"] = True
    if result and _text(row.get("ot_text")):
        from payroll.ingest import store

        fresh = store.get_frame("draft", booked["key"], book)
        if fresh is not None and "staff_id" in fresh.columns:
            hit = fresh[fresh["staff_id"].map(_text) == staff_id]
            if len(hit):
                new_text = _text(hit.iloc[0].get("ot_suggest"))
                save_one(booked, staff_id, {"ot_text": new_text})
                _patch(draft, staff_id, book, ot_text=new_text)
    for key in ("otmemo", "otbase", "otkept"):
        st.session_state.pop(f"{key}-{book}-{staff_id}", None)
    st.toast("已儲存加班日子" if result is not False else "已記錄。背景更新完成後，加班時數會跟著改。")
    st.rerun(scope="fragment")


def _clock_panel(booked, draft, row, book, staff_id, readonly):
    """Lateness, early leave, and overtime, with a confirmation when the figure may be wrong."""
    from payroll.pay.payroll import clock_review
    facts = clock_review(
        row.get("late_text"), row.get("early_text"),
        row.get("late_mins_detected"), row.get("early_mins_detected"), row.get("ot_hours_detected"),
    )
    if not (facts["late_mins"] or facts["early_mins"] or facts["ot_hours"] or _number(row.get("late_deduct_mins"))):
        return
    lines = []
    if facts["late_mins"]:
        lines.append(
            f"遲到 {facts['late_times']} 次，{facts['late_span']}，最長 {facts['worst']} 分鐘"
        )
        if _text(row.get("late_text")):
            lines.append(_text(row.get("late_text")))
    if facts["early_mins"]:
        lines.append(f"早退 {facts['early_times']} 次，{facts['early_span']}")
        if _text(row.get("early_text")):
            lines.append(_text(row.get("early_text")))
    if facts["compare"]:
        lines.append(facts["compare"])
    from payroll.pay.payroll import cover_outcome, cover_sentence, parse_cctv
    opening_ot = _number(row.get("opening_ot_hours"))
    opening_ot_mins = int(round(opening_ot * 60))
    if opening_ot > 0 and book != "admin":
        lines.append(f"上月剩餘加班：{opening_ot:g} 小時（可用於補鐘）")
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
        lines.append(sentence)
    office = book == "admin"
    charged = _number(row.get("late_deduct_mins"))
    if not office and charged:
        left_early = int(_number(row.get("early_deduct_mins")))
        split = f"（遲到 {int(charged) - left_early}、早走 {left_early}）" if left_early else ""
        lines.append(f"扣薪 {int(charged)} 分鐘{split}，{hk(row.get('minute_deduct_amount'))}")
        if _text(row.get("late_deduct_text")):
            lines.append(f"遲到 {_text(row.get('late_deduct_text'))}")
        if _text(row.get("early_deduct_text")):
            lines.append(f"早走 {_text(row.get('early_deduct_text'))}")
    from payroll.core.money import LATE_DEDUCT_MINUTES, LATE_FREE_COUNT, LATE_GRACE_MINUTES, PAY_DEDUCT_MINUTES
    from payroll.pay.payroll import _minute_parts
    late_parts = _minute_parts(row.get("late_text"))
    late_count = sum(1 for _label, minutes in late_parts if int(minutes) > LATE_GRACE_MINUTES)
    cutoff = PAY_DEDUCT_MINUTES if late_count > LATE_FREE_COUNT else (LATE_DEDUCT_MINUTES + 1)
    buffered = [
        f"{label} {minutes}分鐘"
        for label, minutes in late_parts
        if 0 < int(minutes) < cutoff
    ]
    if buffered and not office:
        rule = f"{PAY_DEDUCT_MINUTES} 分鐘以下" if cutoff == PAY_DEDUCT_MINUTES else f"{LATE_DEDUCT_MINUTES} 分鐘或以下"
        lines.append(f"{'、'.join(buffered)} 不扣薪（{rule}）。")
    st.markdown("  \n".join(lines))
    if not office:
        _cover_blocks(booked, draft, row, book, staff_id, readonly)
    if office:
        _office_slip_late(booked, draft, row, book, staff_id, readonly)
    forgot = facts["forgot"] if office else []
    if forgot:
        shown = "、".join(f"{day} {minutes}分鐘" for day, minutes in forgot)
        st.warning(f"這些遲到很長，可能是忘記打上班卡：{shown}")
    if not forgot:
        return
    stored = _text(row.get("time_choice"))
    labels = ["未確認", "真的遲到", "忘記打上班卡"]
    codes = {"未確認": "", "真的遲到": "real", "忘記打上班卡": "forgot"}
    current = next((label for label, code in codes.items() if code == stored), "未確認")
    if readonly:
        st.caption(f"遲到確認：{current}")
        return
    choice = st.segmented_control(
        "遲到確認", labels, default=current, required=True, key=f"time-{book}-{staff_id}",
    ) or current
    if codes[choice] == stored or not st.button("儲存遲到確認", key=f"time-save-{book}-{staff_id}"):
        return
    save_one(booked, staff_id, {"time_choice": codes[choice]})
    _patch(draft, staff_id, book, time_choice=codes[choice])
    st.session_state["dirty"] = True
    st.toast("已儲存遲到確認")
    st.rerun(scope="fragment")


def _office_slip_late(booked, draft, row, book, staff_id, readonly):
    """15 minutes or more: the reviewer chooses whether that lateness is printed."""
    from payroll.core.money import OFFICE_SLIP_MINUTES
    days = _text(row.get("office_late_days"))
    if not days:
        return
    stored = _text(row.get("slip_late"))
    labels = ["未決定", "印在糧單", "不印糧單"]
    codes = {"未決定": "", "印在糧單": "yes", "不印糧單": "no"}
    current = next((label for label, code in codes.items() if code == stored), "未決定")
    st.caption(
        f"遲到 {OFFICE_SLIP_MINUTES} 分鐘或以上：{days}。"
        "印在糧單只作記錄，不扣薪。少過這個數的遲到有記錄，不印糧單。"
    )
    if readonly:
        st.caption(f"糧單：{current}")
        return
    choice = st.segmented_control(
        "是否印在糧單", labels, default=current, required=True, key=f"slip-late-{book}-{staff_id}",
    ) or current
    if codes[choice] == stored or not st.button("儲存遲到決定", key=f"slip-late-save-{book}-{staff_id}"):
        return
    save_one(booked, staff_id, {"slip_late": codes[choice]})
    _patch(
        draft, staff_id, book,
        slip_late=codes[choice],
        office_late_pending="" if codes[choice] else days,
    )
    st.session_state["dirty"] = True
    st.toast("已儲存遲到決定")
    st.rerun(scope="fragment")


@st.fragment
def _problem_card(info, book, staff_id, readonly):
    from app.context import _draft
    staff_id = _text(staff_id)
    if not staff_id:
        return
    draft = _draft(book_info(info, book))
    if draft is None or "staff_id" not in getattr(draft, "columns", []):
        return
    hit = draft[draft["staff_id"].map(_text) == staff_id]
    if not len(hit):
        return
    row = hit.iloc[0]
    booked = book_info(info, book)
    approved_now = _text(row.approved).upper() in {"Y", "是"}
    with st.container(border=True):
        head = st.columns([3.5, 3.5], vertical_alignment="center")
        dept = _text(row.get("department"))
        head[0].markdown(f"### {_text(row.slip_name)}" + (f"  \n<span class='pay-detail'>{html.escape(dept)}</span>" if dept else ""), unsafe_allow_html=True)
        badges = []
        if _ot_pending(row):
            badges.append(("加班未確認", "todo"))
        if _absence_pending(row):
            badges.append(("缺勤未確認", "block"))
        if _cctv_pending(row):
            badges.append(("要看 CCTV", "block"))
        if _office_late_pending(row):
            badges.append(("遲到未決定", "todo"))
        if approved_now:
            badges.append(("已批准", "ok"))
        if badges:
            with head[1]:
                chips(badges)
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
        chips(pay_chips)
        fallback = "有加班，請選擇支薪或補鐘。" if _number(row.get("ot_hours_detected")) > 0 else ""
        note = html.escape(chinese_note(row.review) or fallback)
        if note:
            callout(note)
        _clock_panel(booked, draft, row, book, staff_id, readonly)
        from app.views.cctv import editor as cctv_editor
        if cctv_editor(
            booked, row, f"{book}-{staff_id}", readonly,
            _days_for(info, _text(row.roster_name)), _has_ot(row),
        ):
            st.rerun(scope="fragment")
        saved_memo = _text(row.get("ot_text"))
        suggested = _text(row.get("ot_suggest"))
        all_days = _text(row.get("ot_days"))
        memo = saved_memo
        if saved_memo or suggested or all_days:
            from payroll.pay.payroll import review_hours
            memo_key = f"otmemo-{book}-{staff_id}"
            base_key = f"otbase-{book}-{staff_id}"
            hours = review_hours(suggested or saved_memo)
            if memo_key not in st.session_state:
                st.session_state[memo_key] = hours
                st.session_state[base_key] = hours
            elif (
                suggested
                and saved_memo
                and review_hours(saved_memo) != review_hours(suggested)
                and st.session_state.get(memo_key) == review_hours(saved_memo)
                and not st.session_state.get(f"otkept-{book}-{staff_id}")
            ):
                st.session_state[memo_key] = hours
                st.session_state[base_key] = hours
                st.session_state[f"otkept-{book}-{staff_id}"] = True
            elif st.session_state.get(memo_key) == st.session_state.get(base_key) and st.session_state.get(memo_key) != hours:
                st.session_state[memo_key] = hours
                st.session_state[base_key] = hours
            days = _days_for(info, _text(row.roster_name))
            _ot_day_picks(booked, draft, row, book, staff_id, readonly, days, all_days or hours)
            memo = st.text_area("加班備註", key=memo_key, disabled=readonly, label_visibility="collapsed")
            if suggested and not saved_memo:
                st.caption("未確認。這是按打卡預算的時數，批准後才會印上糧單。")
            elif suggested and review_hours(saved_memo) != review_hours(suggested):
                st.caption("這格是按打卡預算的時數。已儲存的那句不同：十月是從舊糧單抄來的。按下面的按鈕，糧單才改用這格。")
                if not readonly and st.button("採用這個加班備註", key=f"useot-{book}-{staff_id}"):
                    save_one(booked, staff_id, {"ot_text": memo})
                    _patch(draft, staff_id, book, ot_text=memo)
                    st.session_state[base_key] = memo
                    st.session_state["dirty"] = True
                    st.toast("已採用加班備註")
                    st.rerun(scope="fragment")
        _absence_editor(booked, draft, row, book, staff_id, readonly)
        history = _text(row.get("bonus_history"))
        if history:
            st.caption(f"本季已累積：{history}。本月勤工獎 {hk(row.get('bonus'))}。")
        if "已累積，未發放" in _text(row.get("review")) and not readonly:
            choice = st.segmented_control(
                "離職前已累積的勤工獎", ["未決定", "發放", "不發放"],
                default="未決定", required=True, key=f"leaver-bonus-{book}-{staff_id}",
            ) or "未決定"
            if choice != "未決定" and st.button("儲存勤工獎決定", key=f"leaver-save-{book}-{staff_id}"):
                save_one(booked, staff_id, {"bonus_leaver": "pay" if choice == "發放" else "skip"})
                st.session_state["dirty"] = True
                st.toast("已儲存")
                st.rerun(scope="fragment")
        approved = _text(row.approved).upper() in {"Y", "是"}
        detected = _number(row.ot_hours_detected)
        if detected > 0 and not readonly:
            stored = "支薪" if _text(row.ot_choice) in {"Pay", "支薪"} else "補鐘"
            choice = st.segmented_control(
                "加班處理", ["補鐘", "支薪"], default=stored, required=True,
                key=f"ot-{book}-{staff_id}",
            ) or stored
            paid_hours = None
            if choice == "支薪":
                current = _number(row.ot_hours_paid) or detected
                paid_hours = st.number_input(
                    "支薪時數", min_value=0.0, step=0.5, value=float(current), key=f"hrs-{book}-{staff_id}",
                )
            changed = choice != stored
            if choice == "支薪" and paid_hours is not None and abs(paid_hours - (_number(row.ot_hours_paid) or detected)) > 0.001:
                changed = True
            if changed and st.button("儲存加班選擇", key=f"ot-save-{book}-{staff_id}"):
                save_one(booked, staff_id, {
                    "ot_choice": "Pay" if choice == "支薪" else "Exchange",
                    "ot_hours_paid": paid_hours if choice == "支薪" else "",
                })
                _patch(
                    draft, staff_id, book,
                    ot_choice="Pay" if choice == "支薪" else "Exchange",
                    ot_hours_paid=paid_hours if choice == "支薪" else "",
                )
                st.session_state["dirty"] = True
                _remember(info, draft)
                st.toast("已儲存加班選擇")
                st.rerun(scope="fragment")
        st.divider()
        foot = st.columns([3, 1])
        if readonly:
            foot[1].write("已批准" if approved else "未批准")
        else:
            held = _absence_pending(row) or _cctv_pending(row) or _office_late_pending(row)
            if _absence_pending(row):
                foot[0].caption("缺勤未確認，暫時不能批准。")
            elif _cctv_pending(row):
                foot[0].caption("CCTV 未核對，暫時不能批准。")
            elif _office_late_pending(row):
                foot[0].caption("寫字樓遲到未決定是否印在糧單，暫時不能批准。")
            toggled = foot[1].toggle(
                "批准", value=approved, key=f"yes-{book}-{staff_id}",
                disabled=held,
            )
            edited = memo != st.session_state.get(f"otbase-{book}-{staff_id}", memo)
            if toggled != approved or (toggled and edited):
                changes = {}
                if toggled != approved:
                    changes["approved"] = "Y" if toggled else ""
                if toggled:
                    changes["ot_text"] = memo
                save_one(booked, staff_id, changes)
                _patch(draft, staff_id, book, **changes)
                st.session_state[f"otbase-{book}-{staff_id}"] = memo
                st.session_state["dirty"] = True
                st.toast("已批准" if toggled else "已取消批准")
                st.rerun()
        if st.toggle("進階", key=f"advanced-{book}-{staff_id}"):
            _advanced(booked, draft, row, staff_id, readonly, book)

def _advanced(info, draft, row, staff_id, readonly, book="bg"):
    if st.button("立即同步 DAKA", key=f"daka-sync-{book}-{staff_id}", disabled=readonly or DEMO):
        _pull_daka(force=True)
        st.rerun(scope="fragment")
    fields = [
        ("unpaid_days", "無薪假"),
        ("sick_days", "病假"),
        ("sick_hours", "病假時數"),
        ("annual_taken", "年假"),
        ("birthday_days", "生日假"),
        ("taken_rest", "已休假"),
        ("statutory_days", "法定假日"),
        ("bonus_override", "獎金調整"),
        ("manual_delta", "其他調整"),
        ("salary_deduct_days", "扣薪日數"),
    ]
    if book != "admin":
        fields.append(("salary_deduct_minutes", "扣薪分鐘"))
    values = {}
    for key, label in fields:
        help_text = None
        if key == "salary_deduct_days":
            help_text = "半天或整天。0 是不扣。0.5 是半天。"
        elif key == "salary_deduct_minutes":
            help_text = (
                "店舖和工場。寫字樓不適用。10 分鐘以下的遲到或早退只列在糧單，不扣薪。"
                "10 分鐘或以上按實際分鐘扣薪，糧單印金額和公式。"
                "0 是按這個規則自動扣（CCTV 核對過的日子用你填的分鐘）。"
                "填了就改用這個總數。金額 = 月薪 ÷ 當月日數 ÷ 9.5 小時 ÷ 60 × 分鐘。"
            )
        elif key == "statutory_days":
            count = holiday_count(info, book)
            if book == "admin":
                label = "公眾假期"
                help_text = f"政府公布的公眾假期，本月 {count} 日，不包括星期日。"
            else:
                help_text = f"勞工處法定假日，本月 {count} 日。{BOOKS['bg']}和 {BOOKS['md']} 會加進未用休假。"
            if not holiday_known(info["year"]):
                help_text = "這一年的假期表還沒有收錄，請在這格填上。"
            else:
                help_text += "這格留空就用這個數；改了就以你填的為準。"
        values[key] = st.number_input(
            label, value=_number(row.get(key)), key=f"{key}-{book}-{staff_id}",
            disabled=readonly, help=help_text,
        )
    note = st.text_input("備註", value=_text(row.note), key=f"note-{book}-{staff_id}", disabled=readonly)
    ref_key = f"ownref-{book}-{staff_id}"
    if ref_key not in st.session_state:
        st.session_state[ref_key] = _text(row.get("salary_reference"))
    own_ref = st.text_input("交易編號（只限此人）", key=ref_key, disabled=readonly)
    st.caption(f"{bonus_rule_text()} 這個人本月是 {hk(row.get('bonus'))}。")
    days = _days_for(info, _text(row.roster_name))
    if days is not None and len(days):
        st.caption("紅色的下班時間是加班或早退。加班備註的時數是從這些日子算出來的。")
        st.dataframe(_day_style(days), hide_index=True, width="stretch")
    if readonly or not st.button("儲存這項修改", key=f"more-{book}-{staff_id}"):
        return
    changes = dict(values)
    changes["note"] = note
    changes["salary_reference"] = own_ref
    save_one(info, staff_id, changes)
    _patch(draft, staff_id, book, **changes)
    st.session_state["dirty"] = True
    _remember(info, draft)
    st.toast("已儲存")
    st.rerun(scope="fragment")
