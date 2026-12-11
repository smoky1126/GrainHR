import streamlit as st

from app.components.cards import mark_step as _mark, page_header
from app.context import _context, _month_label, _text, cached_step_status
from app.state import default_scheme, new_joiners, unlinked_roster_names
from app.views.salary_editor import _pt_editor, _salary_editor
from payroll.core.config import book_info
from payroll.core.labels import BOOKS, MANUAL_PAY, SCHEME
from payroll.staff.staff import add_new_joiner

def step_joiners(info, status, staff, table, readonly):
    if status["joiners"] == "wait":
        _mark("新同事", "wait", "請先完成上一步。")
        return
    from app.access import see_pay
    from payroll.staff.directory import staff_group
    people = [
        record for record in new_joiners(staff, table, info)
        if see_pay(staff_group(record.get("department"), record.get("employment"), record.get("position"), record.get("sheet")))
    ]
    if not people:
        _mark("新同事", "done", "沒有待設定的新同事。")
        return
    _mark("新同事", "todo", f"有 {len(people)} 位新同事未設定薪金。")
    names = unlinked_roster_names(info, table)
    scheme_labels = list(SCHEME.values())
    from app.access import books as visible_books
    book_labels = list(visible_books().values())
    for record in people:
        employee_no = _text(record["employee_no"])
        name = _text(record.get("name_zh")) or _text(record.get("name_en")) or employee_no
        with st.form(f"join-{employee_no}"):
            st.write(f"{name}（{employee_no}）")
            if employee_no in MANUAL_PAY:
                st.info(MANUAL_PAY[employee_no])
            salary = st.number_input("基本薪金", min_value=0.0, step=100.0, key=f"salary-{employee_no}")
            scheme = st.segmented_control(
                "計薪方式", scheme_labels,
                default=SCHEME[default_scheme(record)], required=True, key=f"scheme-{employee_no}",
            ) or SCHEME[default_scheme(record)]
            book_label = st.segmented_control(
                "糧單", book_labels, default=book_labels[0], required=True, key=f"book-{employee_no}",
            ) or book_labels[0]
            roster = st.selectbox("更表姓名", [""] + names, key=f"roster-{employee_no}")
            if st.form_submit_button("儲存", disabled=readonly):
                book = next(key for key, label in BOOKS.items() if label == book_label)
                try:
                    staff_id = add_new_joiner(
                        book_info(info, book), employee_no, name, salary, scheme, roster, book=book,
                    )
                except SystemExit as error:
                    st.error(str(error))
                else:
                    st.session_state.pop("draft", None)
                    st.session_state["dirty"] = True
                    st.toast(f"已加入，糧單編號 {staff_id}")
                    st.rerun()

def _owner_pay_editor(info, draft, readonly):
    from app.access import books as visible_books
    from app.components.format import hk
    from payroll.core.coerce import as_float as _number
    from payroll.core.money import employee_mpf, employer_mpf
    from payroll.pay.payroll import owner_rows
    from payroll.pay.review import save_one

    shown = visible_books()
    if "admin" not in shown or draft is None or not len(draft) or "owner_pay" not in draft.columns:
        return
    mask = owner_rows(draft)
    if "pay_this" in draft.columns:
        mask = mask & draft["pay_this"].astype(bool)
    if "book" in draft.columns:
        mask = mask & draft["book"].astype(str).isin(shown)
    owners = draft[mask].copy()
    if owners.empty:
        return
    owners = owners.sort_values(by=["book", "staff_id"] if "book" in owners.columns else ["staff_id"])
    owners_net = sum(_number(row.get("net")) for _, row in owners.iterrows())
    box = st.expander(f"本月老闆薪金調整（{len(owners)} 人 · 淨薪合計 {hk(owners_net)}）", on_change="rerun")
    if not box.open:
        return
    with box:
        st.caption("只套用於這個月，不改下月預設。")
        with st.form(f"owner-pay-{info['key']}", border=False):
            picks = []
            for _, row in owners.iterrows():
                book = _text(row.get("book")) or "admin"
                staff_id = _text(row.get("staff_id"))
                name = _text(row.get("slip_name")) or staff_id
                current = _number(row.get("basic_salary"))
                scheme = _text(row.get("scheme")) or "mpf"
                cols = st.columns([2.4, 1.8, 2.4])
                with cols[0]:
                    st.markdown(f"**{name}**")
                    st.caption(f"{BOOKS.get(book, book)} · {staff_id}")
                with cols[1]:
                    entered = st.number_input(
                        "基本月薪", min_value=0.0, step=500.0, value=float(current),
                        key=f"owner-basic-{info['key']}-{book}-{staff_id}",
                        disabled=readonly, label_visibility="collapsed",
                    )
                with cols[2]:
                    if abs(entered - current) > 0.005:
                        ee = employee_mpf(entered, scheme)
                        er = employer_mpf(entered, scheme)
                        net = round(entered - ee, 2)
                    else:
                        ee = _number(row.get("mpf_employee"))
                        er = _number(row.get("mpf_employer"))
                        net = _number(row.get("net"))
                    st.caption(f"MPF 僱員 {hk(ee)} · 僱主 {hk(er)} ｜ 淨薪金 **{hk(net)}**")
                picks.append((book, staff_id, current, entered))
            if st.form_submit_button("儲存本月老闆薪金", disabled=readonly):
                saved = 0
                for book, staff_id, current, entered in picks:
                    if abs(entered - current) > 0.005:
                        save_one(book_info(info, book), staff_id, {"basic_override": round(entered, 2)})
                        saved += 1
                if saved:
                    st.session_state.pop("drafts", None)
                    st.session_state.pop("draft_stamps", None)
                    st.session_state["dirty"] = True
                    st.toast("已儲存本月老闆薪金")
                    st.rerun()
                else:
                    st.toast("沒有改動")


def page_salary():
    from payroll.core.history import is_issued
    info, readonly, draft, staff, table = _context(steps=True, edit=True)
    status = cached_step_status(info, draft, staff, table)
    page_header("薪金表", _month_label(info["key"]), purpose="核對及調整本月全職與兼職薪金。")
    if is_issued(info["key"]) and not (info["folder"] / "payroll_draft.xlsx").exists():
        from app.views.overview import _issued_view
        _issued_view(info)
        return
    joiner_n = int(status.get("joiner_count") or 0)
    section_keys = (["新同事"] if joiner_n else []) + ["全職", "兼職"]
    section_labels = {
        "新同事": f"新同事 ({joiner_n})",
        "全職": "全職薪金",
        "兼職": "兼職薪金",
    }
    section = st.segmented_control(
        "薪金",
        section_keys,
        format_func=lambda k: section_labels[k],
        default="新同事" if joiner_n else "全職",
        required=True,
        key=f"salary-section-{info['key']}-{int(joiner_n > 0)}",
        label_visibility="collapsed",
    ) or ("新同事" if joiner_n else "全職")
    if section == "新同事":
        step_joiners(info, status, staff, table, readonly)
    elif section == "兼職":
        _pt_editor(info, readonly)
    else:
        _owner_pay_editor(info, draft, readonly)
        _salary_editor(info, readonly)
