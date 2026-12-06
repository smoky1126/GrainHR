"""Early-pay breakdown tables, allowance/deduction inputs, and CCTV/absence forms."""

import streamlit as st

from app.components.format import hk
from app.views.early_pay_slips import _paid_row
from payroll.core.coerce import as_text as _text


def _breakdown(row, office=False):
    """One line for each part of the salary, in the order it is added or taken off."""
    full = _amount(row.get("full_salary"))
    counted = _amount(row.get("counted_days"))
    month_days = _amount(row.get("month_days"))
    basic = _amount(row.get("basic_salary"))
    lines = []
    split = str(row.get("salary_split") or "").strip()
    if split and split.lower() != "nan":
        lines.append(f"基本薪金 {hk(basic)}，月中調整薪金：")
        lines.extend(f"　{line}" for line in split.splitlines())
    elif full and month_days and counted and counted != month_days:
        lines.append(f"全月基本薪金 {hk(full)}")
        lines.append(f"基本薪金 {hk(full)} ÷ {month_days:g} × {counted:g} = {hk(basic)}")
    else:
        lines.append(f"基本薪金 {hk(basic)}")
    leave_pay = _amount(row.get("leave_pay"))
    if leave_pay:
        lines.append(
            f"+ 未用年假 {hk(leave_pay)}（全月薪金 × 12 ÷ 365 × {_amount(row.get('unused_annual_days')):g} 日）"
        )
    rest_pay = _amount(row.get("rest_pay"))
    if rest_pay:
        lines.append(
            f"+ 未用例假 {hk(rest_pay)}（全月薪金 × 12 ÷ 365 × {_amount(row.get('rest_pay_days')):g} 日）"
        )
    other = _amount(row.get("other_income")) - leave_pay - rest_pay
    if other:
        sign = "+" if other > 0 else "−"
        lines.append(f"{sign} 其他收入 {hk(abs(other))}")
    overtime = _amount(row.get("ot_pay"))
    hours = _amount(row.get("ot_hours_detected"))
    if office and hours and not overtime:
        lines.append(f"加班 {hours:g} 小時，寫字樓不計加班費")
    elif overtime:
        lines.append(f"+ 加班 {hours:g} 小時 {hk(overtime)}")
    paid_bonus = _amount(row.get("bonus_paid"))
    typed_bonus = _amount(row.get("bonus_override"))
    if typed_bonus > paid_bonus:
        typed_bonus = paid_bonus
    if typed_bonus:
        lines.append(f"+ 獎金 {hk(typed_bonus)}")
    if paid_bonus - typed_bonus:
        lines.append(f"+ 勤工獎 {hk(paid_bonus - typed_bonus)}")
    unpaid = _amount(row.get("unpaid_amount"))
    if unpaid:
        lines.append(f"− 無薪假及扣薪 {hk(unpaid)}")
    for label, key in (("租金", "rent"), ("水費", "water"), ("電費", "electricity")):
        value = _amount(row.get(key))
        if value:
            lines.append(f"− {label} {hk(value)}")
    scheme = _text(row.get("scheme")).lower()
    mpf = _amount(row.get("mpf_employee"))
    if scheme == "rent":
        lines.append("強積金　不扣（內地勞工）")
    elif mpf:
        lines.append(f"− 僱員強積金 {hk(mpf)}（收入欄合計 × 5%，最後扣除，不包括交通／健康津貼）")
    else:
        lines.append("強積金　不扣")
    late = _text(row.get("late_text"))
    early = _text(row.get("early_text"))
    lines.append("遲到 " + (late if late and late.lower() != "nan" else "無"))
    lines.append("早退 " + (early if early and early.lower() != "nan" else "無"))
    pending = _text(row.get("absence_pending"))
    if pending and pending.lower() != "nan":
        lines.append(f"缺勤未確認 {pending}")
    lines.append(f"= 預計薪金 {hk(row.get('net'))}")
    allowance = _amount(row.get("allowance_amount"))
    if allowance:
        lines.append(f"+ 交通／健康津貼 {hk(allowance)}（另一筆過數）")
        lines.append(f"= 今次共付 {hk(_amount(row.get('net')) + allowance)}")
    st.markdown("\n".join(f"- {line}" for line in lines))
    from payroll.core.money import serious_late
    office_limit = 240 if office else 15
    cases = serious_late(row.get("late_text"), office_limit)
    listed = "、".join(f"{day} {minutes}分鐘" for day, minutes in cases)
    if office:
        missing = _text(row.get("missing_text"))
        if cases or missing:
            detail = listed
            if missing:
                detail = "、".join(part for part in (detail, f"缺卡 {missing}") if part)
            st.caption(f"寫字樓缺半天可以扣薪：{detail}。在「扣薪日數」填 0.5 是半天，0 是不扣。")
    if not office:
        notes = []
        for label, text in (("遲到", row.get("late_text")), ("早退", row.get("early_text"))):
            found = serious_late(text, 0)
            if not found:
                continue
            total = sum(minutes for _, minutes in found)
            detail = "、".join(f"{day} {minutes}分鐘" for day, minutes in found)
            notes.append(f"{label} {detail}，共 {total} 分鐘")
        if notes:
            st.caption("。".join(notes) + "。遲到會自動按分鐘扣薪；早退已從加班時數扣減。要改總數就在「扣薪分鐘」填。")
        charged = _amount(row.get("late_deduct_mins"))
        if charged:
            parts = [
                f"{word} {_text(row.get(key))}"
                for word, key in (("遲到", "late_deduct_text"), ("早走", "early_deduct_text"))
                if _text(row.get(key))
            ]
            st.caption(f"現在扣 {int(charged)} 分鐘：{'；'.join(parts) or '按扣薪分鐘'}。")


def _amount(value):
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        return 0.0
    if number != number:
        return 0.0
    return number


def _previous_allowance(info, staff_id):
    """Last month's allowance from the saved draft. None when that file is absent."""
    import pandas as pd
    from payroll.core.config import parse_month

    year, month = int(info["year"]), int(info["month"])
    if month == 1:
        key = f"{year - 1}-12"
    else:
        key = f"{year}-{month - 1:02d}"
    path = parse_month(key)["folder"] / "payroll_draft.xlsx"
    if not path.exists():
        return None
    wanted = _text(staff_id)
    try:
        book = pd.ExcelFile(path)
    except (OSError, ValueError):
        return None
    for sheet in book.sheet_names:
        frame = pd.read_excel(path, sheet_name=sheet)
        if "糧單編號" not in frame.columns or "津貼" not in frame.columns:
            continue
        hit = frame[frame["糧單編號"].map(_text) == wanted]
        if hit.empty:
            continue
        try:
            amount = float(hit.iloc[0]["津貼"])
        except (TypeError, ValueError):
            return None
        if amount != amount:
            return None
        return amount
    return None


def _adjustment(info, row, person, readonly):
    """Leave days and allowances for this one early slip."""
    staff_id = _text(row.get("staff_id"))
    if not staff_id:
        return
    last_allowance = _previous_allowance(info, staff_id)
    if last_allowance is None:
        st.caption("找不到上月津貼。今次交通津貼和健康津貼請自行填寫，儲存後才計入。不計入強積金。")
    else:
        st.caption(f"上月津貼 {hk(last_allowance)}。今次請自行填寫，儲存後才計入。不計入強積金。")
    prefix = f"{info['key']}-{person['book']}-{staff_id}"
    balances = []
    for label_key, days_key in (("al_1_label", "al_1_days"), ("al_2_label", "al_2_days")):
        label = _text(row.get(label_key))
        if label:
            balances.append(f"{label} {_amount(row.get(days_key)):g} 日")
    if balances:
        st.caption("年假結餘紀錄：" + "；".join(balances))
    st.caption("這裡填要發放的未用年假日數。糧單會加上全月薪金 × 12 ÷ 365 × 日數。改完按「儲存調整」才會重新計算。")
    with st.form(f"early-adj-form-{prefix}", border=False):
        from payroll.pay.payroll import utilities_charged
        values = _adjustment_inputs(row, person, readonly, prefix, utilities_charged(info))
        saved = st.form_submit_button("儲存調整", disabled=readonly)
    if readonly or not saved:
        return
    from payroll.core.config import book_info
    from payroll.pay.review import save_one
    try:
        save_one(book_info(info, person["book"]), staff_id, values)
    except SystemExit as error:
        st.error(str(error))
        return
    from payroll.pay.early import latest_early, revise_issued_net
    issued = latest_early(info).get(person["employee_no"])
    if issued is not None:
        with st.spinner("正在重新計算"):
            revised = _paid_row(info, None, person, issued)
        if revised is not None:
            revise_issued_net(info, person["employee_no"], revised.get("net"))
    st.session_state["dirty"] = True
    st.session_state.pop("drafts", None)
    st.session_state.pop("draft_stamps", None)
    st.session_state.pop("early-preview", None)
    st.toast("已儲存調整")
    st.rerun()


def _adjustment_inputs(row, person, readonly, prefix, utilities=True):
    unpaid = st.number_input(
        "無薪假（日）", value=_amount(row.get("unpaid_days")), step=0.5, disabled=readonly,
        help="只有真正沒有出糧的缺勤才填。未用年假不要填在這裡。", key=f"early-unpaid-{prefix}",
    )
    if _amount(row.get("unused_annual_days")):
        typed_leave = row.get("unused_annual_days")
    else:
        typed_leave = _amount(row.get("al_1_days")) + _amount(row.get("al_2_days"))
    annual = st.number_input(
        "未用年假（日）", value=_amount(typed_leave), step=0.01, disabled=readonly,
        help="要發放的未用年假。金額加進薪金，並計入強積金。",
        key=f"early-annual-{prefix}",
    )
    transport_value = st.number_input(
        "交通津貼", value=_amount(row.get("final_transport")), step=1.0, disabled=readonly,
        help="今次最後一筆由你填。上月金額只作提示。不計入強積金。", key=f"early-transport-{prefix}",
    )
    health_value = st.number_input(
        "健康津貼", value=_amount(row.get("final_health")), step=1.0, disabled=readonly,
        help="今次最後一筆由你填。上月金額只作提示。不計入強積金。", key=f"early-health-{prefix}",
    )
    bonus_value = st.number_input(
        "獎金", value=_amount(row.get("bonus_override")), step=1.0, min_value=0.0, disabled=readonly,
        help="今次一併發放的獎金。計入薪金和強積金。0 是沒有。",
        key=f"early-bonus-{prefix}",
    )
    deduct = st.number_input(
        "扣薪日數", value=_amount(row.get("salary_deduct_days")), step=0.5, min_value=0.0, disabled=readonly,
        help="半天或整天。0 是不扣。0.5 是半天。",
        key=f"early-deduct-{prefix}",
    )
    deduct_mins = 0.0
    if _text(person.get("book")) != "admin":
        deduct_mins = st.number_input(
            "扣薪分鐘", value=_amount(row.get("salary_deduct_minutes")), step=1.0, min_value=0.0, disabled=readonly,
            help=(
                "店舖和工場。寫字樓不適用。0 是按遲到分鐘自動扣（CCTV 核對過的日子用核對的分鐘）。"
                "填了就改用這個總數。金額 = 月薪 ÷ 當月日數 ÷ 9.5 小時 ÷ 60 × 分鐘。"
            ),
            format="%.0f",
            key=f"early-deduct-mins-{prefix}",
        )
        if deduct_mins:
            from payroll.core.money import minute_deduction
            st.caption(f"{int(deduct_mins)} 分鐘扣 {hk(minute_deduction(row.get('full_salary'), row.get('month_days'), deduct_mins))}。")
    mainland = _text(row.get("scheme")).lower() == "rent" and utilities
    water_value = 0.0
    power_value = 0.0
    if mainland:
        from payroll.pay.payroll import chosen_charge
        water_value = st.number_input(
            "水費", value=chosen_charge(row.get("water_override"), row.get("water")),
            step=0.1, min_value=0.0, disabled=readonly,
            help="你填的金額是最終水費。不會被原來的水費改掉。不計入租金。",
            key=f"early-water-{prefix}",
        )
        power_value = st.number_input(
            "電費", value=chosen_charge(row.get("electricity_override"), row.get("electricity")),
            step=0.1, min_value=0.0, disabled=readonly,
            help="你填的金額是最終電費。不會被原來的電費改掉。不計入租金。",
            key=f"early-power-{prefix}",
        )
        st.caption("水費和電費以你儲存的金額為準。租金仍然是扣薪後的 10%，不包括這兩項。")
    return {
        "unpaid_days": float(unpaid),
        "unused_annual_days": float(annual),
        "annual_taken": "",
        "manual_delta": 0,
        "bonus_override": "" if float(bonus_value) == 0 and not _amount(row.get("bonus_override")) else float(bonus_value),
        "salary_deduct_days": float(deduct),
        "salary_deduct_minutes": float(deduct_mins),
        "final_transport": float(transport_value),
        "final_health": float(health_value),
        **({"water_override": float(water_value), "electricity_override": float(power_value)} if mainland else {}),
    }


def _confirm_cctv(info, row, person, readonly):
    from app.views.cctv import editor
    from payroll.core.config import book_info
    prefix = f"early-{info['key']}-{person['book']}-{_text(row.get('staff_id'))}"
    try:
        saved = editor(book_info(info, person["book"]), row, prefix, readonly)
    except SystemExit as error:
        st.error(str(error))
        return
    if not saved:
        return
    st.session_state.pop("drafts", None)
    st.session_state.pop("draft_stamps", None)
    st.session_state.pop("early-preview", None)
    st.rerun()


def _confirm_absence(info, row, person, readonly):
    """Answer each missing punch here. The review page can still be locked."""
    _confirm_cctv(info, row, person, readonly)
    from payroll.core.config import book_info
    from app.views.absence import editor
    staff_id = _text(row.get("staff_id"))
    if editor(book_info(info, person["book"]), row, f"early-{info['key']}-{person['book']}-{staff_id}", readonly):
        st.session_state.pop("drafts", None)
        st.session_state.pop("draft_stamps", None)
        st.session_state.pop("early-preview", None)
        st.rerun()
