"""Early-pay row lookups, confirmation dialog, slip generation, and autopay downloads."""

from datetime import date
from pathlib import Path

import streamlit as st

from payroll.core.coerce import as_text as _text
from payroll.core.config import parse_month
from payroll.pay.early import issue_early
from payroll.pay.part_time import build_pt, clip_days
from payroll.staff.staff import load_staff


def _saved_text(label, key, current, disabled):
    if key not in st.session_state:
        st.session_state[key] = "" if current.lower() == "nan" else current
    return st.text_input(label, key=key, disabled=disabled)


def _slip_file(info, draft, person, record):
    """The download. Every slip is a PDF with the logo on top."""
    stored = Path(_text(record.get("slip")))
    pdf = stored.with_suffix(".pdf") if stored.suffix else None
    row = _full_row(draft, person)
    if row is not None and pdf is not None:
        from payroll.core.config import book_info
        from payroll.documents.slip_pdf import write_office_pdf
        try:
            booked = book_info(info, person["book"])
            booked["pay_date_override"] = _text(record.get("pay_date"))
            written = write_office_pdf(pdf, row, booked)
        except (OSError, SystemExit):
            written = None
        if written is not None:
            return written
    if pdf is not None and pdf.is_file():
        return pdf
    return stored if stored.is_file() else None


def _offer_slip(info, person, row, pay_date, readonly, key, issue=None):
    """Transaction numbers and the PDF. With issue, downloading records the early pay."""
    if row is None or person.get("kind") == "part":
        return
    staff_id = _text(row.get("staff_id")) or _text(person.get("staff_id"))
    prefix = f"{info['key']}-{person['book']}-{staff_id or person['employee_no']}"
    with st.form(f"slip-ref-form-{prefix}", border=False):
        salary_ref = _saved_text(
            "薪金交易編號", f"early-ref-{prefix}", _text(row.get("salary_reference")), readonly,
        )
        allowance_ref = _saved_text(
            "津貼交易編號", f"early-allow-ref-{prefix}", _text(row.get("allowance_reference")), readonly,
        )
        st.caption("薪金和津貼是兩次過數。編號會印在糧單的自動轉賬一行。沒有津貼就讓津貼編號留空。")
        saved = st.form_submit_button("儲存交易編號", disabled=readonly or not staff_id)
    if staff_id and not readonly and saved:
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
        st.session_state["dirty"] = True
        st.session_state.pop("drafts", None)
        st.session_state.pop("draft_stamps", None)
        st.session_state.pop("early-preview", None)
        st.toast("已儲存交易編號。下載的糧單會印上這個編號。")
        st.rerun()
    shown = row.copy()
    shown["salary_reference"] = salary_ref.strip()
    shown["allowance_reference"] = allowance_ref.strip()
    record = None
    if issue and not readonly:
        record = _record_on_download(
            info, person, staff_id, salary_ref, allowance_ref, pay_date, issue,
        )
    _download_slip(
        info, person, shown, pay_date, key, record,
        pays=issue is not None, disabled=issue is not None and record is None,
    )
    _early_autopay(person, shown, salary_ref, allowance_ref, key)


def _early_autopay(person, row, salary_ref, allowance_ref, key):
    """The same Hang Seng file, for this one resignation payment."""
    import pandas as pd
    from app.components.autopay import offer_autopay
    from payroll.documents.autopay_csv import payments_from_draft
    frame = pd.DataFrame([{
        "employee_no": person.get("employee_no"),
        "pay_this": True,
        "net": row.get("net"),
        "allowance_amount": row.get("allowance_amount"),
        "slip_name": row.get("slip_name"),
        "name_en": row.get("name_en"),
    }])
    staff = load_staff()
    st.caption("銀行過數 CSV 用恒生企業網上銀行的上載格式。參考是上面的交易編號。")
    offer_autopay(
        payments_from_draft(frame, staff, "net"),
        salary_ref,
        f"autopay_{person.get('employee_no')}_salary.csv",
        f"{key}-autopay-salary",
        "下載薪金過數 CSV",
    )
    offer_autopay(
        payments_from_draft(frame, staff, "allowance_amount"),
        allowance_ref,
        f"autopay_{person.get('employee_no')}_allowance.csv",
        f"{key}-autopay-allowance",
        "下載津貼過數 CSV",
    )


def _record_on_download(info, person, staff_id, salary_ref, allowance_ref, pay_date, issue):
    """Save the typed references, then record the early pay, when the slip is downloaded."""
    last_iso, reason, error_key = issue
    if reason:
        return None

    def record():
        from payroll.core.config import book_info
        from payroll.pay.early import issue_early
        from payroll.pay.review import save_one
        try:
            if staff_id:
                save_one(book_info(info, person["book"]), staff_id, {
                    "salary_reference": salary_ref.strip(),
                    "allowance_reference": allowance_ref.strip(),
                })
            last_day = date.fromisoformat(last_iso) if last_iso else person.get("leave_date")
            issue_early(
                info, person["employee_no"], pay_date,
                book=person["book"], kind=person.get("kind") or "full", last_day=last_day,
            )
        except PermissionError:
            st.session_state[error_key] = "請先關閉已打開的糧單或提前出糧紀錄，然後再試。"
            return
        except SystemExit as error:
            st.session_state[error_key] = str(error)
            return
        st.session_state.pop(error_key, None)
        st.session_state["dirty"] = True
        st.session_state.pop("drafts", None)
        st.session_state.pop("draft_stamps", None)
        st.session_state.pop("early-preview", None)
        st.toast(f"已為 {person['name']} 提前出糧，月結不會再發。")

    return record


def _download_slip(info, person, row, pay_date, key, record=None, pays=False, disabled=False):
    """Offer the PDF. record, when set, stores the early pay as the file downloads."""
    if row is None or person.get("kind") == "part":
        return
    from payroll.core.config import book_info
    from payroll.documents.slip_pdf import render_office_pdf, slip_file_name
    from payroll.pay.early import format_pay_date
    booked = book_info(info, person["book"])
    if hasattr(pay_date, "day"):
        booked["pay_date_override"] = format_pay_date(pay_date)
    elif _text(pay_date):
        booked["pay_date_override"] = _text(pay_date)
    shown = row.copy()

    def build():
        return render_office_pdf(shown, booked)

    st.download_button(
        "產生並下載糧單" if pays else "下載這份糧單",
        build,
        file_name=slip_file_name(shown, booked),
        mime="application/pdf",
        on_click=record or "ignore",
        disabled=disabled,
        type="primary",
        width="stretch",
        key=f"slip-make-{key}" if pays else key,
    )


@st.cache_data(ttl=6 * 60 * 60, max_entries=24, show_spinner=False)
def _cached_leaver_draft(month_key, book, plan, stamp, today_iso):
    from payroll.pay.early import leaver_draft
    del stamp, today_iso
    last_days = {number: date.fromisoformat(day) for number, day in plan}
    return leaver_draft(parse_month(month_key), book, last_days)[1]


def _issued_plan(info, book):
    from payroll.pay.early import latest_early
    from payroll.staff.staff import _as_date
    plan = {}
    for number, record in latest_early(info).items():
        left = _as_date(record.get("leave_date"))
        if left is not None and (_text(record.get("book")) or "bg") == book:
            plan[number] = left
    return plan


def _leaver_row(info, person, allow_closed=False, plan=None):
    """The calculated row, reused until a punch, roster, staff or adjustment file changes."""
    from app.context import _input_stamp
    from payroll.core.config import book_info
    from payroll.pay.early import early_keys, leaver_row
    plan = dict(plan or {})
    plan[person["employee_no"]] = person["leave_date"]
    key = tuple(sorted((number, day.isoformat()) for number, day in plan.items()))
    files = _input_stamp(book_info(info, person["book"]))
    ids, numbers = early_keys(info)
    stamp = (
        tuple(item for item in files if Path(item[0]).name != "early_paid.xlsx"),
        tuple(sorted(ids)),
        tuple(sorted(numbers)),
    )
    draft = _cached_leaver_draft(info["key"], person["book"], key, stamp, date.today().isoformat())
    return leaver_row(draft, person, allow_closed)


def _paid_row(info, draft, person, record):
    """The slip that was compiled, cut off on the last day stored with that payment."""
    from payroll.staff.staff import _as_date
    left = _as_date(record.get("leave_date")) or person.get("leave_date")
    planned = dict(person)
    if left is not None:
        planned["leave_date"] = left
    if planned.get("leave_date") is None:
        return _full_row(draft, person)
    try:
        return _leaver_row(info, planned, allow_closed=True, plan=_issued_plan(info, person["book"]))
    except SystemExit:
        return _full_row(draft, person)


def _full_row(draft, person):
    if draft is None or len(draft) == 0 or "employee_no" not in draft.columns:
        return None
    hit = draft[draft["employee_no"].map(_text) == person["employee_no"]]
    if "book" in hit.columns:
        hit = hit[hit["book"].map(_text) == person["book"]]
    if hit.empty:
        return None
    return hit.iloc[0]


def _part_rows(info, people):
    if not any(person["kind"] == "part" for person in people):
        return {}
    built = {row["employee_no"]: row for row in build_pt(info, load_staff())}
    clipped = {}
    for person in people:
        if person["kind"] != "part":
            continue
        row = built.get(person["employee_no"])
        if row is None:
            continue
        clipped[person["employee_no"]] = clip_days(row, person["leave_date"], row, info)
        clipped[person["employee_no"]]["_pay_this"] = row["pay_this"]
    return clipped


@st.dialog("提前出糧")
def confirm_early(month_key, employee_no, book, kind, name, pay_iso, amount_text, last_iso=""):
    st.write(f"現在為 {name} 出糧，出糧日期是 {pay_iso}。")
    if last_iso:
        st.write(f"計至最後工作日 {last_iso}。還沒打卡的日子按更表計算。")
    if amount_text:
        st.write(f"預計過數 {amount_text}。月結時不會再發一次。")
    else:
        st.write("月結時不會再發一次。")
    if not st.button("確定出糧", type="primary", key="yes-early"):
        return
    info = parse_month(month_key)
    last_day = date.fromisoformat(last_iso) if last_iso else None
    try:
        with st.spinner("正在製作糧單"):
            issue_early(
                info, employee_no, date.fromisoformat(pay_iso),
                book=book, kind=kind, last_day=last_day,
            )
    except PermissionError:
        st.error("請先關閉已打開的糧單或提前出糧紀錄，然後再試。")
        return
    except SystemExit as error:
        st.error(str(error))
        return
    st.session_state["dirty"] = True
    st.session_state.pop("drafts", None)
    st.session_state.pop("draft_stamps", None)
    st.toast(f"已為 {name} 提前出糧")
    st.rerun()
