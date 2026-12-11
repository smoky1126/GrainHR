"""Pay one resigned person before the rest of the month."""

from datetime import date

import streamlit as st

from app.components.format import hk
from app.views.early_pay_forms import _adjustment, _breakdown, _confirm_absence
from app.views.early_pay_plan import _plan_ahead, _slip_then_issue, _transfer_reference
from app.views.early_pay_slips import (
    _download_slip, _full_row, _paid_row, _part_rows, _slip_file, confirm_early as confirm_early,
)
from payroll.core.coerce import as_text as _text
from payroll.core.labels import BOOKS
from payroll.pay.early import early_hold, latest_early, open_people
from payroll.pay.part_time import PT_BOOKS


def _card(info, draft, person, record, part_rows, readonly):
    kind = "兼職" if person["kind"] == "part" else "全職"
    books = PT_BOOKS if person["kind"] == "part" else BOOKS
    left = person["leave_date"]
    left_text = left.isoformat() if hasattr(left, "isoformat") else _text(left)
    key = f"{info['key']}-{person['book']}-{person['employee_no']}"
    with st.container(border=True):
        st.markdown(f"**{person['name']}**")
        st.caption(f"{kind} · {books.get(person['book'], person['book'])} · {person['employee_no']} · 離職日期 {left_text}")
        if record is not None:
            amount = hk(record.get("net"))
            when = _text(record.get("pay_date"))
            detail = f"出糧日期 {when}" if when else "已記錄"
            if amount:
                detail = f"{detail}，過數 {amount}"
            st.success(f"{detail}。月結不會再發。", title="已提前出糧")
            panel = st.expander("查看、修改及下載糧單", key=f"early-open-{key}", on_change="rerun")
            with panel:
                if panel.open:
                    _issued_editor(info, draft, person, record, readonly, key)
            return
        amount = None
        reason = ""
        if person["kind"] == "part":
            row = part_rows.get(person["employee_no"])
            if row is None:
                reason = "這個人不在本月兼職糧單。"
            elif row.get("_pay_this") != "Y":
                reason = "這個人本月不發薪。"
            elif float(row.get("total_hours") or 0) <= 0:
                reason = "到離職日沒有工時。請先核對出勤。"
            else:
                amount = row.get("transfer")
        else:
            row = _full_row(draft, person)
            if row is None:
                reason = "請先核對出勤，才能計算這個人的薪金。"
            elif not bool(row.get("pay_this")):
                reason = "這個人本月不發薪。"
            else:
                reason = early_hold(row)
                amount = row.get("net")
        amount_text = hk(amount)
        calculated = person["kind"] == "full" and row is not None
        if calculated:
            _breakdown(row, office=person["book"] == "admin")
            note = _text(row.get("review"))
            if note and note.lower() != "nan":
                st.caption(note)
            _adjustment(info, row, person, readonly)
            _confirm_absence(info, row, person, readonly)
        if hasattr(left, "year") and left >= date.today():
            st.caption("最後工作日之前可以先出。還沒打卡的日子按更表計算，不當作缺卡。")
        if calculated:
            _slip_then_issue(
                info, person, row, reason, readonly, f"early-card-{key}",
                left.isoformat() if hasattr(left, "isoformat") else "",
            )
            return
        if reason:
            st.warning(reason)
        actions = st.container(horizontal=True, vertical_alignment="bottom")
        with actions:
            picked = st.date_input(
                "出糧日期",
                value=date.today(),
                disabled=readonly,
                format="YYYY-MM-DD",
                key=f"early-date-{key}",
            )
            go = st.button(
                "提前出糧",
                type="primary",
                disabled=readonly or bool(reason),
                key=f"early-go-{key}",
            )
        if go:
            confirm_early(
                info["key"], person["employee_no"], person["book"], person["kind"],
                person["name"], picked.isoformat(), amount_text,
                left.isoformat() if hasattr(left, "isoformat") else "",
            )


def _issued_editor(info, draft, person, record, readonly, key):
    st.caption("可以再改這份糧單。儲存調整後，下載的 PDF 和過數金額會更新。不會再出一次糧。")
    paid_row = _paid_row(info, draft, person, record)
    if person["kind"] == "full" and paid_row is not None:
        _breakdown(paid_row, office=person["book"] == "admin")
        _adjustment(info, paid_row, person, readonly)
        _confirm_absence(info, paid_row, person, readonly)
    _transfer_reference(info, draft, person, record, readonly, paid_row)
    if paid_row is not None:
        _download_slip(info, person, paid_row, record.get("pay_date"), f"early-down-{key}")
        return
    path = _slip_file(info, draft, person, record)
    if path is not None and path.is_file():
        target = path

        def _early_bytes(file_path=target):
            return file_path.read_bytes()

        st.download_button(
            "下載這份糧單",
            data=_early_bytes,
            file_name=path.name,
            mime="application/pdf" if path.suffix.lower() == ".pdf" else None,
            key=f"early-down-{key}",
            on_click="ignore",
        )


def early_section(info, draft, readonly):
    try:
        from payroll.pay.early import early_cards
        people = early_cards(info)
        waiting = open_people(info)
    except SystemExit as error:
        st.error(str(error))
        return
    if not people and not waiting:
        from app.components.cards import empty_state
        empty_state(
            "本月沒有離職提前出糧的員工",
            "如同事於月中離職，請先到「員工總表」填寫離職日期。",
            "前往員工總表",
            "screens/staff.py",
        )
        return
    st.markdown("**離職提前出糧**")
    st.caption("可以在最後工作日之前幾天先計算和出糧。月結時不會再發一次。")
    try:
        paid = latest_early(info)
        part_rows = _part_rows(info, people)
    except SystemExit as error:
        st.error(str(error))
        return
    for person in people:
        _card(info, draft, person, paid.get(person["employee_no"]), part_rows, readonly)
    if waiting:
        _plan_ahead(info, waiting, readonly)
