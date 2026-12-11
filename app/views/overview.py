"""Monthly command center: workflow progress, cost breakdown, and per-book readiness."""

import pandas as pd
import streamlit as st

from app.components.cards import empty_state, kpi, page_header
from app.components.chips import chips
from app.components.format import hk
from app.context import _blocked, _context, _month_label, cached_step_status
from payroll.core.config import book_info, made_slips


def _next_page(status, waiting):
    if status["daka"] != "done":
        return "screens/attendance.py", "處理出勤"
    if status["joiners"] != "done":
        return "screens/salary.py", "設定新同事"
    if waiting:
        return "screens/review.py", "去審核"
    return "screens/payout.py", "去出糧"


def _issued_view(info):
    """Salary figures copied once from the slips that were already issued."""
    from app.access import current_role
    from payroll.core.labels import BOOKS
    from payroll.pay.issued import load_issued, visible_issued

    with st.spinner("正在讀取已發出的糧單…"):
        frame = visible_issued(load_issued(info), current_role())
    if frame is None or not len(frame):
        empty_state(
            "找不到已發出的糧單",
            "原來的糧單檔可以在出糧頁下載。",
            "前往出糧",
            "screens/payout.py",
        )
        return
    st.caption("以下為已發出糧單之存檔數字，只供查看。")
    show = frame.copy()
    show["糧單"] = show["book"].map(lambda book: BOOKS.get(str(book), str(book)))
    names = show["name_zh"].astype(str).str.strip()
    show["姓名"] = names.where(names != "", show["slip_name"].astype(str))
    net = float(pd.to_numeric(show["net"], errors="coerce").fillna(0).sum())
    columns = st.columns(2)
    with columns[0]:
        kpi("人數", f"{len(show)} 人", "已發出糧單", "info")
    with columns[1]:
        kpi("淨薪金", hk(net), "已發出糧單合計", "ok")
    st.space("small")
    st.dataframe(
        show[["糧單", "姓名", "basic_salary", "net", "mpf_employee", "mpf_employer"]],
        column_config={
            "糧單": st.column_config.TextColumn("糧單", width="small"),
            "姓名": st.column_config.TextColumn("姓名", width="medium"),
            "basic_salary": st.column_config.NumberColumn("基本薪金", format="dollar"),
            "net": st.column_config.NumberColumn("淨薪金", format="dollar"),
            "mpf_employee": st.column_config.NumberColumn("僱員強積金", format="dollar"),
            "mpf_employer": st.column_config.NumberColumn("僱主強積金", format="dollar"),
        },
        hide_index=True,
        width="stretch",
        alt="已發出糧單的薪金",
    )


def _col_sum(frame, name):
    if frame is None or not len(frame) or name not in frame.columns:
        return 0.0
    return float(pd.to_numeric(frame[name], errors="coerce").fillna(0).sum())


def _pt_summary(info):
    from app.context import pt_rows

    try:
        rows = pt_rows(info)
    except Exception:
        return 0, 0.0, 0.0, 0.0, 0, 0
    people = [row for row in rows if row.get("pay_this") == "Y"]
    transfer = sum(float(row.get("transfer") or 0) for row in people)
    emp_mpf = sum(float(row.get("employee_mpf") or 0) for row in people)
    er_mpf = sum(float(row.get("employer_mpf") or 0) for row in people)
    checks = [check for row in people for check in (row.get("checks") or [])]
    unverified = sum(1 for check in checks if not check.get("verified"))
    return len(people), transfer, emp_mpf, er_mpf, unverified, len(checks)


def _workflow_strip(info, status, waiting_all, pt_unverified):
    """Single source of truth for the monthly payroll workflow progress."""
    from app.state import unmatched_names_status

    roster_left, daka_left, _has_any = unmatched_names_status(info)
    unmatched = len(dict.fromkeys(roster_left + daka_left))
    steps = [
        ("1. 出勤與配對", status["daka"] == "done" and unmatched == 0, "screens/attendance.py", f"欠 {unmatched} 配對" if unmatched else None),
        ("2. 審核例外", waiting_all == 0 and pt_unverified == 0 and status["daka"] == "done", "screens/review.py", f"待審 {waiting_all + pt_unverified}" if (waiting_all + pt_unverified) else None),
        ("3. 薪金確認", status["joiners"] == "done" and status["salary"] == "done", "screens/salary.py", f"新同事 {status['joiner_count']}" if status.get("joiner_count") else None),
        ("4. 製作出糧", status["pay"] == "done", "screens/payout.py", None),
    ]
    with st.container(border=True):
        cols = st.columns(4, gap="small")
        for col, (title, done, page, hint) in zip(cols, steps):
            with col:
                if done:
                    st.badge(title, icon=":material/check_circle:", color="green")
                elif hint:
                    st.badge(f"{title} · {hint}", icon=":material/pending:", color="orange")
                else:
                    st.badge(title, icon=":material/radio_button_unchecked:", color="gray")
                st.page_link(page, label="開啟", icon=":material/arrow_forward:")


def page_overview():
    from app.access import books as visible_books
    from app.components.charts import payroll_breakdown_bars
    from payroll.core.history import is_issued

    info, _readonly, draft, staff, table = _context(steps=True)
    status = cached_step_status(info, draft, staff, table)
    page_header("總覽", _month_label(info["key"]), purpose="掌握本月出糧進度、全職及兼職支出結構。")
    if is_issued(info["key"]) and not (info["folder"] / "payroll_draft.xlsx").exists():
        _issued_view(info)
        return
    if draft is None or "book" not in getattr(draft, "columns", []):
        empty_state(
            "未有計算結果",
            "請先到出勤紀錄確認打卡和更表同步。",
            "前往出勤紀錄",
            "screens/attendance.py",
        )
        return

    shown_books = visible_books()
    paid_all = draft[draft["pay_this"].astype(bool)] if "pay_this" in draft.columns else draft
    if "book" in paid_all.columns:
        paid_all = paid_all[paid_all["book"].astype(str).isin(shown_books)]

    ft_count = len(paid_all)
    net_all = _col_sum(paid_all, "net")
    allow_all = _col_sum(paid_all, "allowance_amount")
    mpf_ee_all = _col_sum(paid_all, "mpf_employee")
    mpf_er_all = _col_sum(paid_all, "mpf_employer")

    pt_count, pt_transfer, pt_ee_mpf, pt_er_mpf, pt_unverified, pt_checks = _pt_summary(info)
    total_outflow = net_all + allow_all + pt_transfer
    total_mpf = mpf_ee_all + mpf_er_all + pt_ee_mpf + pt_er_mpf
    total_er_mpf = mpf_er_all + pt_er_mpf

    waiting_all = 0
    made = 0
    for book in shown_books:
        blocked = _blocked(draft, book)
        waiting_all += 0 if blocked is None else len(blocked)
        if made_slips(book_info(info, book)) is not None:
            made += 1

    if not is_issued(info["key"]):
        _workflow_strip(info, status, waiting_all, pt_unverified)
        from app.access import current_role
        if current_role() == "admin" and waiting_all == 0 and pt_unverified == 0 and made == len(shown_books) and shown_books:
            note_l, note_r = st.columns([3.2, 0.9], vertical_alignment="center")
            note_l.info("本月全職糧單已全部製作且無待處理項目。如已完成銀行過數及 MPF，可鎖定本月為「已出糧」。")
            with note_r:
                st.page_link("screens/payout.py", label="前往月結鎖定", icon=":material/lock:")

    pending_total = waiting_all + pt_unverified
    cards = (
        ("出糧人數", f"{ft_count + pt_count} 人", f"全職 {ft_count} · 兼職 {pt_count}", "info"),
        ("本月總過數", hk(total_outflow), f"淨薪 {hk(net_all)} · 津貼 {hk(allow_all)}", "ok"),
        ("強積金合計", hk(total_mpf), f"僱主供款 {hk(total_er_mpf)}", "info"),
        (
            "待處理項目",
            f"{pending_total} 項" if pending_total else f"{made} / {len(shown_books)} 糧單",
            f"全職 {waiting_all} · 兼職 {pt_unverified}" if pending_total else "已全部批准，可出糧",
            "block" if pending_total else "ok",
        ),
    )
    columns = st.columns(4)
    for column, (label, value, note, tone) in zip(columns, cards):
        with column:
            kpi(label, value, note, tone)

    st.space("small")
    cost_rows = []
    book_cards = []
    for book, label in shown_books.items():
        group = draft[draft["book"].astype(str).eq(book)]
        paid = group[group["pay_this"].astype(bool)] if "pay_this" in group.columns else group
        waiting = _blocked(draft, book)
        waiting_n = 0 if waiting is None else len(waiting)
        net = _col_sum(paid, "net")
        allow = _col_sum(paid, "allowance_amount")
        mpf = _col_sum(paid, "mpf_employee") + _col_sum(paid, "mpf_employer")
        cost_rows.append({"糧單": label, "淨薪金": round(net, 2), "津貼": round(allow, 2), "強積金": round(mpf, 2)})

        needs = paid
        review = needs["review"].astype(str).str.strip() if len(needs) and "review" in needs.columns else None
        flagged = needs[review.ne("") & review.str.lower().ne("nan")] if review is not None else needs.iloc[0:0]
        approved = flagged["approved"].astype(str).str.strip().str.upper().isin(["Y", "是"]) if len(flagged) else []
        done_n = int(approved.sum()) if len(flagged) else 0
        total_n = len(flagged)
        ratio = 1.0 if not total_n else done_n / total_n
        is_made = made_slips(book_info(info, book)) is not None
        path, link = _next_page(status, waiting_n)
        card_chips = [(f"{len(paid)} 人", "info"), (hk(net), "ok")]
        if allow > 0:
            card_chips.append((f"津貼 {hk(allow)}", "muted"))
        if waiting_n:
            card_chips.append((f"未批准 {waiting_n} 人", "block"))
        elif is_made:
            card_chips.append(("已製作", "ok"))
        book_cards.append({
            "title": label,
            "chips": card_chips,
            "ratio": ratio,
            "progress": f"審核 {done_n}/{total_n}" if total_n else "無待審核項目",
            "path": path,
            "link": link,
        })

    if pt_count:
        cost_rows.append({
            "糧單": "兼職",
            "淨薪金": round(pt_transfer, 2),
            "津貼": 0.0,
            "強積金": round(pt_ee_mpf + pt_er_mpf, 2),
        })
        pt_done = max(pt_checks - pt_unverified, 0)
        pt_ratio = 1.0 if not pt_checks else pt_done / pt_checks
        book_cards.append({
            "title": "兼職",
            "chips": [
                (f"{pt_count} 人", "info"),
                (hk(pt_transfer), "ok"),
                (f"未核對 {pt_unverified} 筆", "block") if pt_unverified else ("工時已核對", "ok"),
            ],
            "ratio": pt_ratio,
            "progress": f"工時核對 {pt_done}/{pt_checks}" if pt_checks else "工時已核對",
            "path": "screens/review.py" if pt_unverified else "screens/payout.py",
            "link": "去核對兼職" if pt_unverified else "去出糧",
        })

    if cost_rows:
        with st.container(border=True):
            st.markdown("**各糧單本月支出結構**")
            payroll_breakdown_bars(pd.DataFrame(cost_rows), height=265)

    st.space("small")
    cols_per_row = min(3, max(1, len(book_cards)))
    for start in range(0, len(book_cards), cols_per_row):
        row_items = book_cards[start : start + cols_per_row]
        cols = st.columns(cols_per_row, gap="medium")
        for col, card in zip(cols, row_items):
            with col:
                with st.container(border=True):
                    st.markdown(f"**{card['title']}**")
                    chips(card["chips"])
                    st.progress(card["ratio"], text=card["progress"])
                    st.page_link(card["path"], label=card["link"], icon=":material/arrow_forward:")
