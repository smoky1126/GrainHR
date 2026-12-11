from datetime import date

import streamlit as st

from app.components.autopay import offer_autopay
from app.components.cards import mark_step as _mark, page_header
from app.components.chips import chip, chips
from app.components.format import hk
from app.context import _blocked, _context, _drafts, _month_label, _text, cached_step_status
from app.state import format_pay_date, parse_pay_date
from payroll.core.config import book_info, made_slips, parse_month
from payroll.pay.part_time import (
    PT_BOOKS, pt_reference, set_pt_reference, summary_book, summary_name,
)
from payroll.pay.review import apply_pay_date
from payroll.pay.run import _pay_date, run_slips
from payroll.staff.staff import load_staff, pay_table_path, read_refs, set_batch, set_refs, suggested_batch

def _prepare_pay_keys(info, present):
    for book in present:
        booked = book_info(info, book)
        batch_key = f"batch-{book}"
        if batch_key not in st.session_state:
            st.session_state[batch_key] = int(suggested_batch(booked))
        salary_ref, allowance_ref = read_refs(booked)
        st.session_state.setdefault(f"salref-{book}", salary_ref)
        st.session_state.setdefault(f"allref-{book}", allowance_ref)

@st.dialog("製作全部糧單")
def _confirm_make_all(month_key, books, pay_text):
    st.write(f"將製作 {len(books)} 份糧單。出糧日期是 {pay_text}。")
    _rest_blank_notice(parse_month(month_key))
    if not st.button("確定製作", type="primary"):
        return
    info = parse_month(month_key)
    try:
        with st.spinner("正在製作糧單，請稍候"):
            for book in books:
                booked = book_info(info, book)
                apply_pay_date(booked, pay_text)
                set_batch(booked, int(st.session_state[f"batch-{book}"]))
                set_refs(
                    booked,
                    st.session_state.get(f"salref-{book}", ""),
                    st.session_state.get(f"allref-{book}", ""),
                )
            run_slips(info, None, books=books)
    except SystemExit as error:
        st.error(str(error))
        return
    st.session_state["slips_ready"] = True
    st.session_state["dirty"] = False
    st.session_state.pop("drafts", None)
    st.toast("糧單已製作")
    st.rerun()


@st.dialog("製作這份糧單")
def _confirm_make_one(month_key, book, label, pay_text, present):
    st.write(f"將製作{label}糧單。已有的糧單會被覆蓋。出糧日期是 {pay_text}。")
    _rest_blank_notice(parse_month(month_key), book)
    if not st.button("確定製作", type="primary", key=f"yes-slip-{book}"):
        return
    info = parse_month(month_key)
    try:
        with st.spinner("正在製作糧單，請稍候"):
            for other in present:
                apply_pay_date(book_info(info, other), pay_text)
            booked = book_info(info, book)
            set_batch(booked, int(st.session_state[f"batch-{book}"]))
            set_refs(
                booked,
                st.session_state.get(f"salref-{book}", ""),
                st.session_state.get(f"allref-{book}", ""),
            )
            run_slips(info, None, books=[book])
    except SystemExit as error:
        st.error(str(error))
        return
    st.session_state["slips_ready"] = True
    st.session_state["dirty"] = False
    st.session_state.pop("drafts", None)
    st.toast(f"{label}糧單已製作")
    st.rerun()


@st.dialog("製作個人糧單")
def _confirm_person(month_key, book, staff_id, name):
    st.write(f"將製作 {name} 的糧單。已有的個人糧單會被覆蓋。")
    _rest_blank_notice(parse_month(month_key), book, staff_id)
    if not st.button("確定製作", type="primary", key="yes-person"):
        return
    info = parse_month(month_key)
    draft = _drafts(info)
    booked = book_info(info, book or "bg")
    mine = draft[draft["book"].astype(str) == book] if draft is not None and "book" in draft.columns else draft
    try:
        from payroll.documents.slip_pdf import write_person_pdf
        with st.spinner("正在製作個人糧單，請稍候"):
            path = write_person_pdf(booked, mine if mine is not None and len(mine) else draft, staff_id)
    except SystemExit as error:
        st.error(str(error))
        return
    st.toast(f"已製作 {path.name}")
    st.download_button(
        "下載這份糧單", path.read_bytes(), file_name=path.name,
        mime="application/pdf" if path.suffix.lower() == ".pdf" else None, key="one-slip",
    )

def _rest_blank_notice(info, book=None, staff_id=None):
    """Say so when a slip will leave 已放假 empty because nobody took a rest day."""
    from payroll.documents.slip_pdf import blank_rest_note
    draft = _drafts(info)
    if draft is None or not len(draft):
        return
    shown = draft
    if book and "book" in shown.columns:
        shown = shown[shown["book"].astype(str).eq(book)]
    if staff_id and "staff_id" in shown.columns:
        shown = shown[shown["staff_id"].astype(str).eq(str(staff_id))]
    note = blank_rest_note(shown)
    if note:
        st.info(note)


def _paid_early(draft, book, early_ids, early_numbers):
    if draft is None or not len(draft) or "staff_id" not in draft.columns:
        return []
    rows = draft[draft["book"].astype(str) == book] if "book" in draft.columns else draft
    names = []
    for _, row in rows.iterrows():
        staff_id = _text(row.get("staff_id"))
        number = _text(row.get("employee_no"))
        if (staff_id and staff_id in early_ids) or (number and number in early_numbers):
            names.append(_text(row.get("slip_name")) or staff_id)
    return names


def step_pay(info, status, draft, readonly):
    if status["pay"] == "wait":
        if status.get("pay_reason") == "joiners":
            detail = "請先到「薪金表」為新同事設定薪金。"
        else:
            detail = "請先到「出勤紀錄」確認打卡及更表已核對。"
        _mark("出糧", "wait", detail)
        return draft
    from app.access import books as visible_books
    shown = visible_books()
    present = [book for book in shown if pay_table_path(book).exists()]
    if st.session_state.get("dirty") and draft is not None:
        with st.spinner("正在計算總數"):
            draft = _drafts(info)
        st.session_state["dirty"] = False
    _prepare_pay_keys(info, present)
    current = parse_pay_date(_pay_date(info)) or date.today()
    top = st.columns([2, 1], vertical_alignment="bottom")
    picked = top[0].date_input("出糧日期", value=current, disabled=readonly, format="YYYY-MM-DD")
    blocked_by_book = {book: _blocked(draft, book) for book in present}
    any_blocked = any(rows is not None and len(rows) for rows in blocked_by_book.values())
    if not readonly and top[1].button(
        "製作全部糧單", type="primary", disabled=any_blocked, width="stretch",
        icon=":material/payments:", help="按已批准的數字製作這個月的糧單。",
    ):
        _confirm_make_all(info["key"], tuple(present), format_pay_date(picked))
    book_keys = list(shown)
    if book_keys:
        book_labels = {}
        for bk, lbl in shown.items():
            if bk not in present:
                book_labels[bk] = lbl
                continue
            w = len(blocked_by_book[bk]) if blocked_by_book.get(bk) is not None else 0
            is_made = made_slips(book_info(info, bk)) is not None and not st.session_state.get("dirty")
            if w > 0:
                book_labels[bk] = f"{lbl} (待批 {w})"
            elif is_made:
                book_labels[bk] = f"{lbl} ✓"
            else:
                book_labels[bk] = lbl
        choice = st.segmented_control(
            "這次出糧",
            book_keys,
            format_func=lambda k: book_labels[k],
            default=book_keys[0],
            required=True,
            key="payout-book",
            label_visibility="collapsed",
        ) or book_keys[0]
        shown = {choice: shown[choice]}
    from payroll.pay.early import early_keys
    early_ids, early_numbers = early_keys(info)
    for book, label in shown.items():
        with st.container(border=True):
            if book not in present:
                st.markdown(f"**{label}**")
                chip("未有這份糧單", "muted")
                continue
            booked = book_info(info, book)
            blocked = blocked_by_book[book]
            waiting = 0 if blocked is None else len(blocked)
            made = made_slips(booked) is not None and not st.session_state.get("dirty")
            book_group = (
                draft[draft["book"].astype(str).eq(book)]
                if draft is not None and "book" in getattr(draft, "columns", [])
                else None
            )
            paid_group = (
                book_group[book_group["pay_this"].astype(bool)]
                if book_group is not None and "pay_this" in book_group.columns
                else book_group
            )
            head_chips = []
            if paid_group is not None and len(paid_group):
                net_total = float(paid_group["net"].sum()) if "net" in paid_group.columns else 0.0
                head_chips.append((f"{len(paid_group)} 人", "info"))
                head_chips.append((f"淨薪金 {hk(net_total)}", "ok"))
            if waiting:
                head_chips.append((f"{waiting} 人未批准", "block"))
            elif made:
                head_chips.append(("已製作", "ok"))
            else:
                head_chips.append(("可製作", "info"))
            st.markdown(f"### {label}")
            chips(head_chips)

            left_col, right_col = st.columns([1.05, 1.15], gap="large")
            with left_col:
                st.markdown("**1. 設定編號與製作**")
                st.number_input(f"{label} 糧單編號", min_value=1, step=1, disabled=readonly, key=f"batch-{book}")
                salary = st.text_input("薪金交易編號", key=f"salref-{book}", disabled=readonly)
                st.text_input("津貼交易編號", key=f"allref-{book}", disabled=readonly)
                if not _text(salary):
                    st.warning(f"{label}未填薪金交易編號。糧單上的交易編號會是空白。")
                if waiting:
                    names_waiting = "、".join(_text(name) for name in blocked["slip_name"].head(8))
                    st.caption(f"還有 {waiting} 人未批准（{names_waiting}），未能製作這份糧單。")
                if not readonly and st.button(
                    f"製作{label}糧單",
                    icon=":material/receipt_long:",
                    disabled=waiting > 0,
                    key=f"slip-make-{book}",
                    width="stretch",
                ):
                    _confirm_make_one(info["key"], book, label, format_pay_date(picked), tuple(present))
                paid_early = _paid_early(draft, book, early_ids, early_numbers)
                if paid_early:
                    st.caption(f"已提前出糧，不在這份糧單：{'、'.join(paid_early)}")

            with right_col:
                st.markdown("**2. 糧單與銀行過數下載**")
                slips = made_slips(booked)
                if slips is not None:
                    from payroll.documents.slip_pdf import month_file_name, month_zip
                    slip_path = slips
                    pdf = slips.suffix.lower() == ".pdf"

                    def _slip_bytes(target=slip_path):
                        return target.read_bytes()

                    st.download_button(
                        f"下載{label}糧單（PDF）" if pdf else f"下載{label}糧單",
                        data=_slip_bytes,
                        file_name=month_file_name(info, label) if pdf else slips.name,
                        mime="application/pdf" if pdf else None,
                        icon=":material/download:",
                        key=f"down-{book}",
                        on_click="ignore",
                        width="stretch",
                    )
                    if pdf and book_group is not None:
                        def _zip_bytes(rows=book_group, target=booked, src=slip_path):
                            return month_zip(target, rows, source_pdf=src)

                        st.download_button(
                            f"下載{label}個人糧單（zip）",
                            data=_zip_bytes,
                            file_name=month_file_name(info, label, "zip"),
                            mime="application/zip",
                            icon=":material/folder_zip:",
                            key=f"zip-{book}",
                            on_click="ignore",
                            width="stretch",
                        )
                else:
                    st.info(f"尚未製作{label}糧單。確認左側編號後按「製作{label}糧單」。")
                if book == "bg":
                    summary = info["output"] / "allowance_summary.xlsx"
                    if summary.exists():
                        summary_path = summary

                        def _summary_bytes(target=summary_path):
                            return target.read_bytes()

                        st.download_button(
                            "下載津貼表",
                            data=_summary_bytes,
                            file_name=summary.name,
                            icon=":material/table_view:",
                            on_click="ignore",
                            width="stretch",
                        )
                if book_group is not None:
                    from payroll.documents.autopay_csv import payments_from_draft
                    staff = load_staff()
                    st.divider()
                    st.caption("恒生企業網上銀行過數 CSV（參考欄取自左側交易編號；已提前出糧不列入）。")
                    offer_autopay(
                        payments_from_draft(book_group, staff, "net", early_ids, early_numbers),
                        st.session_state.get(f"salref-{book}", ""),
                        f"autopay_{book}_{info['key']}_salary.csv",
                        f"autopay-salary-{book}",
                        "下載薪金過數 CSV",
                        width="stretch",
                    )
                    offer_autopay(
                        payments_from_draft(book_group, staff, "allowance_amount", early_ids, early_numbers),
                        st.session_state.get(f"allref-{book}", ""),
                        f"autopay_{book}_{info['key']}_allowance.csv",
                        f"autopay-allow-{book}",
                        "下載津貼過數 CSV",
                        width="stretch",
                    )
    extra_box = st.expander("其他下載：個人糧單及 Excel 報告", on_change="rerun")
    if extra_box.open:
        with extra_box:
            from app.access import see_pay
            extra_left, extra_right = st.columns(2, gap="medium")
            with extra_left:
                if draft is not None and len(draft) and "staff_id" in draft.columns and not readonly:
                    paid = draft[draft["pay_this"].astype(bool)] if "pay_this" in draft.columns else draft
                    if "book" in paid.columns:
                        paid = paid[paid["book"].map(lambda book: see_pay(book))]
                    labels = [f"{_text(row.slip_name)}（{_text(row.staff_id)}）" for _, row in paid.iterrows()]
                    ids = [_text(row.staff_id) for _, row in paid.iterrows()]
                    books_for = [_text(row.book) for _, row in paid.iterrows()] if "book" in paid.columns else ["bg"] * len(ids)
                    if labels:
                        chosen = st.selectbox("個人糧單", labels)
                        if st.button("製作這個人的糧單", icon=":material/person:"):
                            index = labels.index(chosen)
                            _confirm_person(info["key"], books_for[index] or "bg", ids[index], labels[index])
            with extra_right:
                report = info["output"] / "payroll_draft.xlsx"
                if see_pay("admin") and not readonly and st.button("匯出 Excel 報告", icon=":material/description:"):
                    try:
                        with st.spinner("正在匯出 Excel 報告"):
                            from payroll.documents.report import write_report
                            write_report(info)
                    except PermissionError:
                        st.error("請先關閉 Excel 中的 payroll_draft.xlsx，然後再試。")
                    except SystemExit as error:
                        st.error(str(error))
                    else:
                        st.toast("報告已匯出")
                if see_pay("admin") and report.exists():
                    report_path = report

                    def _report_bytes(target=report_path):
                        return target.read_bytes()

                    st.download_button(
                        "下載 Excel 報告", data=_report_bytes, file_name=report.name,
                        icon=":material/download:", key="report-download", on_click="ignore",
                    )
    return draft

def _pt_payout(info, readonly):
    from app.context import clear_pt_cache, pt_rows
    st.markdown("**兼職（另一次過數）**")
    st.caption(f"{PT_BOOKS['bg']}和 {PT_BOOKS['md']}是兩次過數，交易編號不要和全職薪金用同一個。")
    try:
        staff = load_staff()
        rows = pt_rows(info)
    except SystemExit as error:
        st.error(str(error))
        return
    columns = st.columns(2)
    for column, (company, label) in zip(columns, PT_BOOKS.items()):
        with column:
            with st.container(border=True):
                people = [row for row in rows if row["company"] == company and row["pay_this"] == "Y"]
                transfer = sum(row["transfer"] for row in people)
                employer = sum(row["employer_mpf"] for row in people)
                unverified = [
                    (row["name_zh"] or row["name_en"] or row["employee_no"], check)
                    for row in people
                    for check in (row.get("checks") or [])
                    if not check["verified"]
                ]
                st.markdown(f"**{label}**")
                status_chip = (f"{len(unverified)} 筆工時未核對", "block") if unverified else ("工時已核對", "ok")
                chips([
                    (f"{len(people)} 人", "info"),
                    (f"過數 {hk(transfer)}", "ok"),
                    (f"僱主強積金 {hk(employer)}", "muted"),
                    status_chip,
                ])
                stored = pt_reference(info, company)
                if stored:
                    st.text_input(
                        f"{label}交易編號",
                        value=stored,
                        disabled=True,
                        key=f"ptref-locked-{info['key']}-{company}-{stored}",
                    )
                    st.caption("✓ 交易編號已儲存並鎖定。")
                    if not readonly and st.toggle("修改交易編號", key=f"ptref-unlock-{info['key']}-{company}"):
                        updated_ref = st.text_input(
                            f"新的{label}交易編號",
                            value=stored,
                            key=f"ptref-edit-{info['key']}-{company}",
                        )
                        if st.button(
                            f"更新{label}交易編號",
                            key=f"update-ptref-{company}",
                            disabled=not _text(updated_ref) or _text(updated_ref) == stored,
                        ):
                            try:
                                set_pt_reference(info, company, updated_ref, force=True)
                                clear_pt_cache()
                            except SystemExit as error:
                                st.error(str(error))
                            else:
                                st.session_state.pop(f"ptref-unlock-{info['key']}-{company}", None)
                                st.toast("交易編號已更新")
                                st.rerun()
                else:
                    typed = st.text_input(
                        f"{label}交易編號",
                        value="",
                        disabled=readonly,
                        key=f"ptref-{info['key']}-{company}",
                    )
                    if not readonly and st.button(
                        f"儲存{label}交易編號",
                        key=f"save-ptref-{company}",
                        disabled=not _text(typed),
                    ):
                        try:
                            set_pt_reference(info, company, typed)
                            clear_pt_cache()
                        except SystemExit as error:
                            st.error(str(error))
                        else:
                            st.toast("交易編號已儲存")
                            st.rerun()
                    st.warning(f"{label}未填交易編號。總表上的交易編號會是空白。")
                def _pt_summary_bytes(comp=company, ref=stored, all_rows=rows):
                    payload = summary_book(info, comp, all_rows, ref)
                    try:
                        out_path = info["output"] / summary_name(info, comp)
                        out_path.parent.mkdir(parents=True, exist_ok=True)
                        out_path.write_bytes(payload)
                    except OSError:
                        pass
                    return payload

                st.download_button(
                    f"下載{label}總表（Excel）",
                    data=_pt_summary_bytes,
                    file_name=summary_name(info, company),
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    icon=":material/table_view:",
                    key=f"pt-down-{company}",
                    on_click="ignore",
                    width="stretch",
                )
                if unverified:
                    sample = "、".join(
                        f"{name} {item['date']}（{item['reason']}）"
                        for name, item in unverified[:5]
                    )
                    more = f" 等共 {len(unverified)} 筆" if len(unverified) > 5 else ""
                    st.warning(f"請先到「審核 → 兼職」核對打卡工時，完成後才能下載過數 CSV：{sample}{more}。")
                    st.page_link("screens/review.py", label="前往審核核對兼職工時", icon=":material/fact_check:")
                else:
                    from payroll.documents.autopay_csv import payments_from_part_time
                    from payroll.pay.early import early_employee_nos
                    offer_autopay(
                        payments_from_part_time(people, staff, early_employee_nos(info)),
                        stored,
                        f"autopay_pt_{company}_{info['key']}.csv",
                        f"autopay-pt-{company}",
                        "下載過數 CSV",
                        width="stretch",
                    )
                paid_pt = [r for r in people if float(r.get("salary") or 0) > 0]
                if paid_pt:
                    from payroll.documents.pt_slip_pdf import (
                        pt_slip_file_name,
                        pt_slips_zip,
                        render_pt_slip_pdf,
                    )
                    st.divider()
                    st.markdown("**兼職糧單（PDF，含每日上下班打卡及工時）**")
                    labels_pt = [
                        f"{r['employee_no']} {r['name_zh'] or r['name_en']} · {r['total_hours']:g} hr · {hk(r['transfer'])}"
                        for r in paid_pt
                    ]
                    picked_idx = st.selectbox(
                        f"選擇{label}員工",
                        range(len(paid_pt)),
                        format_func=lambda idx, lbls=labels_pt: lbls[idx],
                        key=f"pt-slip-pick-{info['key']}-{company}",
                        label_visibility="collapsed",
                    )
                    chosen_pt = paid_pt[picked_idx]
                    dl_left, dl_right = st.columns(2)
                    with dl_left:
                        st.download_button(
                            "下載個人糧單 (PDF)",
                            data=lambda r=chosen_pt, ref=stored: render_pt_slip_pdf(r, info, staff=staff, reference=ref),
                            file_name=pt_slip_file_name(chosen_pt, info),
                            mime="application/pdf",
                            icon=":material/description:",
                            key=f"pt-slip-one-{info['key']}-{company}-{chosen_pt['employee_no']}",
                            on_click="ignore",
                            width="stretch",
                        )
                    with dl_right:
                        ym_tag = info["key"].replace("-", "")
                        st.download_button(
                            f"全部糧單 (ZIP · {len(paid_pt)}份)",
                            data=lambda grp=paid_pt, ref=stored: pt_slips_zip(grp, info, staff=staff, reference=ref),
                            file_name=f"PT_Slips_{company}_{ym_tag}.zip",
                            mime="application/zip",
                            icon=":material/folder_zip:",
                            key=f"pt-slip-zip-{info['key']}-{company}",
                            on_click="ignore",
                            width="stretch",
                        )

@st.dialog("鎖定本月為已出糧")
def _confirm_close_month(month_key):
    from payroll.core.settings_write import set_issued_through

    st.write(f"確定將 **{month_key}** 標記為已出糧？鎖定後本月糧單、出勤與薪金將變為唯讀，不再自動重算。")
    st.caption("如日後確需更正，管理員仍可在「設定 → 月份鎖定管理」解鎖。")
    if st.button("確定鎖定", type="primary", key=f"confirm-close-{month_key}"):
        try:
            set_issued_through(month_key)
        except SystemExit as error:
            st.error(str(error))
            return
        st.toast(f"已鎖定 {month_key} 為已出糧")
        st.rerun()


def _month_close_panel(info):
    from app.access import current_role
    from payroll.core.settings import is_private

    if current_role() != "admin" or not is_private():
        return
    box = st.expander("月結鎖定（管理員）", on_change="rerun")
    if not box.open:
        return
    with box:
        books_present = [b for b in ("bg", "md", "admin") if pay_table_path(b).exists()]
        slips_done = sum(1 for b in books_present if made_slips(book_info(info, b)) is not None)
        pt_bg_ref = pt_reference(info, "bg")
        pt_md_ref = pt_reference(info, "md")
        chips([
            (f"全職糧單 {slips_done}/{len(books_present)}", "ok" if slips_done == len(books_present) else "todo"),
            ("兼職交易編號已填" if (pt_bg_ref or pt_md_ref) else "兼職交易編號未填", "ok" if (pt_bg_ref or pt_md_ref) else "muted"),
        ])
        st.caption("完成全職、兼職出糧及 eMPF 申報後，可鎖定本月以防誤改。")
        if st.button(f"鎖定 {info['key']} 為已出糧", icon=":material/lock:", key=f"close-month-{info['key']}"):
            _confirm_close_month(info["key"])


def page_payout():
    from app.views.records import render_month_archive
    from payroll.core.history import is_issued
    info, readonly, draft, staff, table = _context(steps=True, edit=True)
    page_header("出糧", _month_label(info["key"]), purpose="製作糧單、下載銀行過數 CSV，以及匯出 eMPF 供款檔。")
    if is_issued(info["key"]):
        st.info("這個月已出糧。以下為已保存的糧單及考勤檔案，只供下載。")
        render_month_archive(info)
        return
    status = cached_step_status(info, draft, staff, table)
    section = st.segmented_control(
        "出糧類型",
        ["全職出糧", "兼職出糧", "提前出糧", "MPF 供款"],
        default="全職出糧",
        required=True,
        key=f"payout-section-{info['key']}",
        label_visibility="collapsed",
    ) or "全職出糧"
    if section == "兼職出糧":
        _pt_payout(info, readonly)
    elif section == "提前出糧":
        from app.views.early_pay import early_section
        early_section(info, draft, readonly)
    elif section == "MPF 供款":
        from app.views.empf import empf_section
        empf_section(info, draft, staff, readonly)
    else:
        step_pay(info, status, draft, readonly)
    _month_close_panel(info)
    archive = st.expander("已保存檔案及薪金調整紀錄", on_change="rerun")
    if archive.open:
        with archive:
            render_month_archive(info)
