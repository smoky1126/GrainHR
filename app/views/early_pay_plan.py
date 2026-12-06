"""Plan-ahead early-pay flow: pick a resigning person before the month ends."""

from datetime import date

import streamlit as st

from app.components.format import hk
from app.views.early_pay_forms import _adjustment, _breakdown, _confirm_absence
from app.views.early_pay_slips import (
    _full_row, _leaver_row, _offer_slip, _saved_text, confirm_early,
)
from payroll.core.coerce import as_text as _text
from payroll.pay.early import early_hold, quote_early


def _transfer_reference(info, draft, person, record, readonly, paid_row=None):
    """The bank reference for this early payment. It is printed on the slip."""
    row = paid_row if paid_row is not None else _full_row(draft, person)
    staff_id = _text(record.get("staff_id"))
    if not staff_id and row is not None:
        staff_id = _text(row.get("staff_id"))
    if not staff_id:
        st.caption("這個人沒有糧單編號，不能寫入交易編號。")
        return
    prefix = f"{info['key']}-{person['book']}-{staff_id}-issued"
    current_salary = _text(row.get("salary_reference")) if row is not None else ""
    current_allowance = _text(row.get("allowance_reference")) if row is not None else ""
    with st.form(f"issued-ref-form-{prefix}", border=False):
        salary_ref = _saved_text("薪金交易編號", f"issued-ref-{prefix}", current_salary, readonly)
        allowance_ref = _saved_text("津貼交易編號", f"issued-allow-{prefix}", current_allowance, readonly)
        st.caption("薪金和津貼是兩次過數。編號會印在糧單的自動轉賬一行。")
        saved = st.form_submit_button("儲存交易編號", disabled=readonly)
    if readonly or not saved:
        return
    from payroll.core.config import book_info
    from payroll.pay.review import save_one
    try:
        save_one(book_info(info, person["book"]), staff_id, {
            "salary_reference": salary_ref.strip(),
            "allowance_reference": allowance_ref.strip(),
        })
    except SystemExit as error:
        st.error(str(error))
        return
    if row is not None:
        _rewrite_slip(info, person, record, row, salary_ref.strip(), allowance_ref.strip())
    st.session_state["dirty"] = True
    st.session_state.pop("drafts", None)
    st.session_state.pop("draft_stamps", None)
    st.toast("已儲存交易編號。重新下載糧單就會看到編號。")
    st.rerun()


def _rewrite_slip(info, person, record, row, salary_ref, allowance_ref):
    from payroll.core.config import book_info
    from payroll.pay.early import slip_pdf
    updated = row.copy()
    updated["salary_reference"] = salary_ref
    updated["allowance_reference"] = allowance_ref
    booked = book_info(info, person["book"])
    booked["pay_date_override"] = _text(record.get("pay_date"))
    try:
        slip_pdf(booked, updated)
    except (OSError, SystemExit):
        return


def _plan_departments(waiting):
    """Departments that still have someone to calculate, in the staff-list order."""
    from payroll.staff.directory import GROUPS
    counts = {}
    for person in waiting:
        label = person.get("group_label") or "未分類"
        counts[label] = counts.get(label, 0) + 1
    ordered = []
    seen = set()
    for _key, label in GROUPS:
        if counts.get(label) and label not in seen:
            ordered.append((label, counts[label]))
            seen.add(label)
    for label, count in sorted(counts.items()):
        if label not in seen:
            ordered.append((label, count))
    return ordered


def _plan_ahead(info, waiting, readonly):
    st.markdown("**最後工作日之前先計算**")
    st.caption("先選部門，再選同事。打開下面才填最後工作日和計算。")
    departments = _plan_departments(waiting)
    dept_labels = [f"{label}（{count}）" for label, count in departments]
    dept_key = f"early-dept-{info['key']}"
    if st.session_state.get(dept_key) not in dept_labels:
        st.session_state.pop(dept_key, None)
    filters = st.columns(2)
    dept_choice = filters[0].selectbox(
        "部門", dept_labels, index=None, placeholder="選擇部門", key=dept_key,
    )
    if dept_choice not in dept_labels:
        return
    dept = departments[dept_labels.index(dept_choice)][0]
    people = [person for person in waiting if (person.get("group_label") or "未分類") == dept]
    people.sort(key=lambda person: person["name"])
    labels = [f"{person['name']}（{person['employee_no']}）" for person in people]
    staff_key = f"early-who-{info['key']}-{dept}"
    if st.session_state.get(staff_key) not in labels:
        st.session_state.pop(staff_key, None)
    chosen = filters[1].selectbox(
        "同事", labels, index=None, placeholder="選擇同事", key=staff_key,
    )
    if chosen not in labels:
        return
    person = people[labels.index(chosen)]
    panel = st.expander(
        f"計算 {person['name']}",
        key=f"early-plan-open-{info['key']}-{person['employee_no']}",
        on_change="rerun",
    )
    with panel:
        if panel.open:
            _plan_person(info, person, readonly)


def _plan_person(info, person, readonly):
    start = date(int(info["year"]), int(info["month"]), 1)
    end = date(int(info["year"]), int(info["month"]), int(info["days"]))
    contract = person.get("contract_end")
    default = contract if isinstance(contract, date) and start <= contract <= end else date.today()
    if default < start or default > end:
        default = end
    if isinstance(contract, date) and start <= contract <= end:
        st.caption(f"按合約，最後工作日是 {contract.isoformat()}（合約完結日的前一日）。續約請到員工總表按「續約」。")
    picked_last = st.date_input(
        "最後工作日",
        value=default,
        min_value=start,
        max_value=end,
        format="YYYY-MM-DD",
        disabled=readonly,
        key=f"early-last-{info['key']}-{person['employee_no']}",
    )
    if person["kind"] == "full":
        _plan_editor(info, person, picked_last, readonly)
        return
    pay_on = st.date_input(
        "出糧日期",
        value=date.today(),
        format="YYYY-MM-DD",
        disabled=readonly,
        key=f"early-payon-{info['key']}",
    )
    quote = st.session_state.get("early-quote")
    same = (
        isinstance(quote, dict)
        and quote.get("key") == info["key"]
        and quote.get("employee_no") == person["employee_no"]
        and quote.get("book") == person["book"]
        and quote.get("last") == picked_last.isoformat()
    )
    if not same:
        quote = None
    actions = st.container(horizontal=True, vertical_alignment="bottom")
    with actions:
        if st.button("計算薪金", disabled=readonly, key=f"early-quote-{info['key']}"):
            try:
                with st.spinner("正在計算"):
                    quote = quote_early(
                        info, person["employee_no"], picked_last,
                        book=person["book"], kind=person["kind"],
                    )
            except SystemExit as error:
                st.error(str(error))
            else:
                st.session_state["early-quote"] = quote
                st.rerun()
        amount_text = hk(quote.get("net")) if quote else ""
        if quote and st.button(
            "提前出糧",
            type="primary",
            disabled=readonly or bool(quote.get("reason")),
            key=f"early-issue-{info['key']}",
        ):
            confirm_early(
                info["key"], person["employee_no"], person["book"], person["kind"],
                person["name"], pay_on.isoformat(), amount_text, picked_last.isoformat(),
            )
    if not quote:
        return
    if quote.get("period"):
        st.caption(quote["period"])
    if amount_text:
        st.write(f"預計過數 {amount_text}")
    if quote.get("prior"):
        st.caption("還沒打卡的日子按更表計算，不當作缺卡。")
    if quote.get("reason"):
        st.warning(quote["reason"])


def _plan_editor(info, person, last_day, readonly):
    """Same salary editor as a resignation payment, for a last day chosen in advance.

    The salary is calculated only after 計算薪金, so opening 出糧 does not build it.
    """
    from app.context import _input_stamp
    from payroll.core.config import book_info
    from payroll.pay.early import early_hold
    planned = dict(person)
    planned["leave_date"] = last_day
    token = (info["key"], person["employee_no"], person["book"], last_day.isoformat(), date.today().isoformat())
    cached = st.session_state.get("early-plan")
    same = isinstance(cached, dict) and cached.get("token") == token
    if not same:
        if st.button("計算薪金", disabled=readonly, key=f"early-plan-go-{info['key']}"):
            try:
                with st.spinner("正在計算"):
                    row = _leaver_row(info, planned)
            except SystemExit as error:
                st.error(str(error))
                return
            stamp = _input_stamp(book_info(info, person["book"]))
            st.session_state["early-plan"] = {"token": token, "stamp": stamp, "row": row}
            st.rerun()
        st.caption("選好同事和最後工作日，按「計算薪金」。")
        return
    stamp = _input_stamp(book_info(info, person["book"]))
    if cached.get("stamp") != stamp:
        try:
            with st.spinner("正在計算"):
                row = _leaver_row(info, planned)
        except SystemExit as error:
            st.error(str(error))
            return
        cached = {"token": token, "stamp": stamp, "row": row}
        st.session_state["early-plan"] = cached
    row = cached["row"]
    reason = early_hold(row)
    _breakdown(row, office=person["book"] == "admin")
    note = _text(row.get("review"))
    if note and note.lower() != "nan":
        st.caption(note)
    _adjustment(info, row, person, readonly)
    _confirm_absence(info, row, person, readonly)
    if last_day >= date.today():
        st.caption("還沒打卡的日子按更表計算，不當作缺卡。")
    _slip_then_issue(
        info, person, row, reason, readonly,
        f"early-plan-{info['key']}-{person['employee_no']}", last_day.isoformat(),
    )


def _slip_then_issue(info, person, row, reason, readonly, key, last_iso):
    """One action: download the slip, and that records the early pay."""
    st.caption("核對上面的計算和調整，然後按「產生並下載糧單」。下載即提前出糧，月結不會再發一次。")
    from payroll.documents.slip_pdf import rest_taken_blank
    if rest_taken_blank(row):
        st.info("沒有放假，糧單上的「已放假」留空。")
    picked = st.date_input(
        "出糧日期",
        value=date.today(),
        disabled=readonly,
        format="YYYY-MM-DD",
        key=f"{key}-payon",
    )
    error_key = f"early-issue-error-{key}"
    error = st.session_state.pop(error_key, "")
    if reason:
        st.warning(reason)
    elif error:
        st.error(error)
    _offer_slip(
        info, person, row, picked, readonly, f"{key}-pdf",
        issue=None if readonly else (last_iso, reason, error_key),
    )
