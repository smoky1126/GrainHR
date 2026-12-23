"""Staff master: eight groups, one profile, and the edit dialogs."""

from datetime import date, timedelta
from io import BytesIO

import pandas as pd
import streamlit as st

from app.components.cards import page_header
from app.components.format import hk
from payroll.staff.directory import GROUPS, staff_directory
from payroll.staff.staff import _as_date, _text, next_employee_no, staff_options
from payroll.staff.staff_write import (
    add_staff, edit_staff, reinstate_staff, resign_staff, salary_history_path, set_hourly_rate, set_monthly_salary,
)
from payroll.staff.staff_write import _log_path

from payroll.core.history import is_issued
from payroll.core.settings import prefixes

_PREFIX = prefixes()
# Chrome fills "name" and "address" boxes from the signed-in person's profile unless told not to.
_NO_AUTOFILL = "off"
_PERSONAL = (
    ("gender", "性別"), ("birth_date", "出生日期"), ("marital", "婚姻狀況"),
    ("hkid", "身份證號碼"), ("phone", "手提電話"), ("email", "個人電郵"), ("address", "住址"),
    ("bank_name", "銀行"), ("bank_account", "銀行賬號"),
    ("emergency_name", "緊急聯絡人"), ("emergency_relation", "關係"), ("emergency_phone", "聯絡電話"),
    ("emergency_name_2", "緊急聯絡人 2"), ("emergency_relation_2", "關係 2"), ("emergency_phone_2", "聯絡電話 2"),
    ("contract_no", "合約編號"), ("permit_address", "批准信地址"),
)


def _sheet_for(group):
    return "內地勞工" if group in {"bg_esl", "md_esl"} else "BG & MD"


def _iso(value):
    found = _as_date(value)
    return found.isoformat() if found else ""


def _choices(options, name, current=""):
    values = list(options.get(name, []))
    if current and current not in values:
        values.insert(0, current)
    return [""] + values


def _locked_note(readonly, demo):
    if demo:
        st.caption("示範模式只供查看。")
        return True
    if readonly:
        st.caption("這個月已出糧，薪金只供查看；員工基本資料及離職紀錄仍可於進行中月份更新。")
        return True
    return False


def _restore_backup(readonly):
    if _role() != "admin":
        return
    from payroll.staff.store import list_snapshots, restore_snapshot
    copies = list_snapshots()
    if not copies:
        return
    box = st.expander(f"還原員工資料備份（{len(copies)} 份）", on_change="rerun")
    if not box.open:
        return
    with box:
        choice = st.selectbox("備份", [path.name for path in copies], key="staff-backup")
        if readonly or not st.button("還原這份備份", disabled=readonly):
            return
        picked = next(path for path in copies if path.name == choice)
        try:
            restore_snapshot(picked)
        except SystemExit as error:
            st.error(str(error))
            return
        from app.context import clear_directory_cache
        clear_directory_cache()
        st.toast("已還原員工資料。")
        st.rerun()


def _clear_dialog_state():
    prefixes = ("staff-edit-", "staff-add-", "staff-resign-", "staff-salary-", "renew-")
    for key in [k for k in st.session_state if isinstance(k, str) and k.startswith(prefixes)]:
        st.session_state.pop(key, None)


def _save(action):
    from app.context import clear_directory_cache, clear_pt_cache
    with st.spinner("正在儲存…"):
        action()
    _clear_dialog_state()
    st.session_state.pop("draft", None)
    st.session_state.pop("drafts", None)
    clear_directory_cache()
    clear_pt_cache()
    st.toast("已儲存。")
    st.rerun()


def _role():
    from app.auth import active_user
    from payroll.core.settings import role_for
    return role_for(active_user())


def _see_private():
    return _role() in {"admin", "hr"}


def _office_open(person):
    """A person row, or a staff group for someone not added yet."""
    from app.access import current_role
    from payroll.core.access import can_see_person_pay
    row = person if hasattr(person, "get") else {"group": person}
    return can_see_person_pay(row, current_role())


def _without_bank(frame, see_private):
    if see_private or frame is None or frame.empty or "field" not in frame.columns:
        return frame
    hidden = {"銀行賬號", "銀行名稱"}
    return frame[~frame["field"].map(_text).isin(hidden)]


def _history(employee_no, see_private=True):
    from payroll.core.excel_io import read_excel
    from payroll.staff.store import change_rows
    frames = []
    stored = _without_bank(pd.DataFrame(change_rows(employee_no)), see_private)
    if stored is not None and not stored.empty:
        frames.append(stored.assign(來源="系統"))
    path = _log_path()
    if path.exists():
        changes = read_excel(path)
        changes = changes[changes["employee_no"].map(_text) == employee_no]
        changes = _without_bank(changes, see_private)
        if changes is not None and not changes.empty:
            frames.append(changes.assign(來源="員工檔"))
    pay = salary_history_path()
    if see_private and pay.exists():
        salary = read_excel(pay)
        salary = salary[salary["employee_no"].map(_text) == employee_no]
        if not salary.empty:
            frames.append(salary.assign(來源="薪金"))
    if not frames:
        st.caption("這個人還沒有修改紀錄。")
        return
    st.dataframe(pd.concat(frames, ignore_index=True), hide_index=True, width="stretch")


def _profile(row, info, locked, salary_locked=None):
    """Show one person. Returns which dialog button was pressed on this run."""
    st.subheader(f"{row['employee_no']} {row['name_zh'] or row['name_en']}")
    work, pay, personal, history = st.tabs(
        ["工作", "薪金及假期", "個人資料", "修改記錄"],
        on_change="rerun",
        key="staff-profile-tabs",
    )
    action = None
    if work.open:
        with work:
            left, right = st.columns(2)
            left.write(f"職位：{row['position'] or '—'}")
            left.write(f"部門：{row['department'] or '—'}")
            left.write(f"就業形式：{row['employment'] or '—'}")
            left.write(f"入職日期：{_iso(row['join_date']) or '—'}")
            right.write(f"在職：{row['service_days'] or '—'}")
            right.write(f"離職日期：{_iso(row['leave_date']) or '—'}")
            right.write(f"合約完結：{_iso(row['contract_end']) or '—'}")
            mainland = row.get("group") in {"bg_esl", "md_esl"}
            contract = _as_date(row.get("contract_end"))
            if mainland and contract:
                right.write(f"最後工作日：{(contract - timedelta(days=1)).isoformat()}")
            frozen = _frozen_note(row)
            right.write(f"狀況：{_status_text(row)}")
            if frozen:
                st.caption(f"{frozen}。不計入出糧、審核和提前出糧。狀況和薪金保持不動。")
            if mainland:
                st.caption("內地同事的薪金計到合約完結的前一日。續約時填新合約由哪一日開始。")
                from payroll.staff.contracts import saved_terms
                terms = saved_terms(row.get("employee_no"))
                if len(terms) >= 2:
                    started, ended = terms[-1]
                    previous = terms[-2][1]
                    gap_last = (started - timedelta(days=1)).isoformat() if started else ""
                    st.caption(
                        f"今次合約由 {started.isoformat() if started else '—'} 至 {ended.isoformat()}。"
                        f"{previous.isoformat()} 至 {gap_last} 不出糧。"
                    )
            missing_leave = row["status"] == "已離職" and not _iso(row.get("leave_date"))
            if missing_leave:
                st.caption("這位同事已標成離職，但離職日期還沒有寫進員工檔。")
            with st.container(horizontal=True):
                if st.button("修改資料", key="staff-edit", disabled=locked):
                    action = "edit"
                if mainland and row["status"] == "在職" and st.button("續約", key="staff-renew", disabled=locked):
                    action = "renew"
                if not frozen:
                    resign_lbl = (
                        "離職"
                        if row["status"] == "在職"
                        else ("填寫離職日期" if missing_leave else "更改離職日期／復職")
                    )
                    if st.button(resign_lbl, key="staff-resign", disabled=locked):
                        action = "resign"
    if pay.open:
        with pay:
            left, right = st.columns(2)
            office_open = _office_open(row)
            if office_open:
                if row["pay_basis"] == "時薪":
                    left.metric("時薪", "—" if row["salary"] is None else hk(row["salary"]))
                else:
                    left.metric("月薪", "—" if row["salary"] is None else hk(row["salary"]))
            else:
                left.caption("寫字樓薪金只顯示給管理員。")
            left.metric("本年年假", "—" if row["annual_entitled"] is None else f"{row['annual_entitled']} 日")
            left.metric("本年已用年假", "—" if row["annual_taken"] is None else f"{row['annual_taken']:g} 日")
            right.metric("剩餘年假", "—" if row["annual"] is None else f"{row['annual']:g} 日")
            right.metric("剩餘休假", "—" if row["rest"] is None else f"{row['rest']:g} 日")
            pay_locked = locked if salary_locked is None else salary_locked
            if office_open and not _frozen_note(row) and st.button(
                "調整薪金", key="staff-salary",
                disabled=pay_locked or is_issued(info["key"]),
            ):
                action = "salary"
            if is_issued(info["key"]):
                st.caption("這個月已經出糧，不能改這個月的薪金。員工資料和離職仍可修改。")
    if personal.open:
        with personal:
            for key, label in _PERSONAL:
                if not _office_open(row) and key in {"bank_name", "bank_account"}:
                    continue
                value = row.get(key)
                shown = _iso(value) if key == "birth_date" else _text(value)
                if key == "email":
                    st.write(f"{label}：{shown or '—'}")
                    continue
                if shown:
                    st.write(f"{label}：{shown}")
            if row.get("group") in {"bg_esl", "md_esl"} or row.get("sheet") == "內地勞工":
                code = _text(row.get("briefing"))
                st.write(f"簡介會：{'已出席（' + code + '）' if code else '未出席'}")
    if history.open:
        with history:
            _history(row["employee_no"], see_private=_office_open(row))
    return action


def _field_map(group):
    join = "到職日期" if group in {"bg_esl", "md_esl"} else "入職日期"
    fields = [
        ("員工名稱", "text"), ("英文姓名", "text"), ("性別", "性別"), ("出生日期", "date"),
        ("婚姻狀況", "婚姻狀況"), ("住址", "text"), ("身份證號碼", "text"), ("手提電話號碼", "text"),
        ("個人電郵", "text"),
        ("職位", "text"), ("就業形式", "就業形式"), (join, "date"), ("離職日期", "date"), ("部門", "部門"),
        ("銀行名稱", "銀行名稱"), ("銀行賬號", "text"),
        ("緊急聯絡人", "text"), ("緊急聯絡人關係", "text"), ("緊急聯絡人電話號碼", "text"),
        ("合約編號", "text"), ("批准信地址", "text"), ("合約完結日期", "date"),
    ]
    if group in {"bg_esl", "md_esl"}:
        fields.append(("簡介會", "text"))
    return fields


def _row_value(row, column):
    mapping = {
        "員工名稱": "roster_hint", "英文姓名": "name_en", "性別": "gender", "出生日期": "birth_date",
        "婚姻狀況": "marital", "住址": "address", "身份證號碼": "hkid", "手提電話號碼": "phone",
        "個人電郵": "email", "簡介會": "briefing",
        "職位": "position", "就業形式": "employment", "入職日期": "join_date", "到職日期": "join_date",
        "離職日期": "leave_date",
        "部門": "department", "銀行名稱": "bank_name", "銀行賬號": "bank_account",
        "緊急聯絡人": "emergency_name", "緊急聯絡人關係": "emergency_relation",
        "緊急聯絡人電話號碼": "emergency_phone", "合約編號": "contract_no",
        "批准信地址": "permit_address", "合約完結日期": "contract_end",
    }
    key = mapping.get(column, "")
    return row.get(key) if key else ""


def _same_name(staff, number, name):
    """Numbers of other active staff who already have this Chinese name."""
    name = _text(name)
    if not name or staff is None or getattr(staff, "empty", True):
        return ""
    taken = staff[
        staff["name_zh"].map(_text).eq(name)
        & staff["status"].map(_text).isin({"", "在職"})
        & staff["employee_no"].map(_text).ne(_text(number))
    ]
    return "、".join(taken["employee_no"].map(_text))


@st.dialog("新增員工")
def _add_dialog(group, staff, info=None):
    options = staff_options()
    sheet = _sheet_for(group)
    suggested = next_employee_no(staff, _PREFIX.get(group, "A"))
    number = st.text_input("員工編號", value=suggested, autocomplete=_NO_AUTOFILL)
    name = st.text_input("中文姓名", autocomplete=_NO_AUTOFILL)
    same = _same_name(staff, number, name)
    if same:
        st.warning(f"{same} 已經用「{_text(name)}」這個中文姓名。請確認沒有被瀏覽器自動填入。")
    sure = not same or st.checkbox("確定是同名的另一位同事")
    default_emp = "兼職" if group in {"bg_pt", "md_pt"} else ("全職" if group in {"bg_prod", "bg_retail", "md_ft", "admin"} else "")
    defaults = {"employment": default_emp} if default_emp and default_emp in options.get("就業形式", []) else {}
    fields = _collect(options, group, defaults, "add", hide_bank=not _office_open(group))
    if st.button("確定新增", type="primary", disabled=not sure):
        if _text(number) == "" or _text(name) == "":
            st.error("請填員工編號和中文姓名。")
            return
        try:
            _save(lambda: add_staff(sheet, number, name, fields, info=info))
        except SystemExit as error:
            st.error(str(error))


@st.dialog("修改資料")
def _edit_dialog(row, staff, info=None):
    options = staff_options()
    name = st.text_input(
        "中文姓名", value=_text(row["name_zh"]), key=f"staff-edit-name-{row['employee_no']}",
        autocomplete=_NO_AUTOFILL, help="名字打錯時在這裡改正。",
    )
    same = _same_name(staff, row["employee_no"], name) if _text(name) != _text(row["name_zh"]) else ""
    if same:
        st.warning(f"{same} 已經用「{_text(name)}」這個中文姓名。")
    fields = _collect(options, row["group"], row, f"edit-{row['employee_no']}", hide_bank=not _office_open(row))
    fields["中文姓名"] = _text(name)
    original = {_name: _original(row, _name) for _name, _kind in _field_map(row["group"])}
    original["中文姓名"] = _text(row["name_zh"])
    if st.button("確定修改", type="primary"):
        if not _text(name):
            st.error("請填中文姓名。")
            return
        changed = {key: value for key, value in fields.items() if value != original.get(key, "")}
        if not changed:
            st.rerun()
        try:
            _save(lambda: edit_staff(
                row["sheet"] or _sheet_for(row["group"]), row["employee_no"], row["name_zh"], changed, info=info,
            ))
        except SystemExit as error:
            st.error(str(error))


def _original(row, column):
    value = _row_value(row, column)
    if column in {"出生日期", "入職日期", "到職日期", "離職日期", "合約完結日期"}:
        return _iso(value)
    return _text(value)


def _date_bounds(column):
    """Birth dates go back to 1920. Other dates can be in the past or a few years ahead."""
    today = date.today()
    if column == "出生日期":
        return date(1920, 1, 1), today
    if column in {"離職日期", "合約完結日期"}:
        return date(1990, 1, 1), date(today.year + 30, 12, 31)
    return date(1990, 1, 1), date(today.year + 2, 12, 31)


def _collect(options, group, row, prefix, hide_bank=False):
    fields = {}
    hidden = {"銀行名稱", "銀行賬號"}
    for column, kind in _field_map(group):
        if hide_bank and column in hidden:
            continue
        current = _original(row, column) if row else ""
        key = f"staff-{prefix}-{column}"
        if kind == "text":
            help_text = "可留空，不是必須填寫。" if column == "個人電郵" else None
            fields[column] = st.text_input(
                column, value=current, key=key, help=help_text, autocomplete=_NO_AUTOFILL,
            )
        elif kind == "date":
            earliest, latest = _date_bounds(column)
            picked = st.date_input(
                column, value=date.fromisoformat(current) if current else None,
                min_value=earliest, max_value=latest, key=key, format="YYYY-MM-DD",
            )
            fields[column] = picked.isoformat() if isinstance(picked, date) else ""
        else:
            choices = _choices(options, kind, current)
            fields[column] = st.selectbox(
                column, choices, index=choices.index(current) if current in choices else 0, key=key,
            )
    return fields


@st.dialog("離職／離職日期")
def _resign_dialog(row, info=None):
    cur_leave = _as_date(row.get("leave_date"))
    already_resigned = row["status"] == "已離職"
    if already_resigned:
        st.write(f"更新 **{row['name_zh']}** 的最後工作日／離職日期（亦可隨時撤銷離職、恢復在職）。")
    else:
        st.write(f"將 **{row['name_zh']}** 標成離職（之後可隨時更改離職日期或撤銷復職）。")
    picked = st.date_input(
        "離職日期（最後工作日）",
        value=cur_leave or date.today(),
        format="YYYY-MM-DD",
        key=f"staff-resign-date-{row['employee_no']}",
    )
    sheet = row["sheet"] or _sheet_for(row["group"])
    if already_resigned:
        c1, c2 = st.columns(2)
        if c1.button("💾 更新離職日期", type="primary", width="stretch", key=f"staff-resign-update-{row['employee_no']}"):
            try:
                _save(lambda: resign_staff(sheet, row["employee_no"], row["name_zh"], picked.isoformat(), info=info))
            except SystemExit as error:
                st.error(str(error))
        if c2.button("↩️ 撤銷離職（恢復在職）", width="stretch", key=f"staff-reinstate-{row['employee_no']}"):
            try:
                _save(lambda: reinstate_staff(sheet, row["employee_no"], row["name_zh"], info=info))
            except SystemExit as error:
                st.error(str(error))
    else:
        sure = st.checkbox("我確定這位同事離職", key=f"staff-resign-sure-{row['employee_no']}")
        if st.button("確定離職", type="primary", disabled=not sure):
            try:
                _save(lambda: resign_staff(sheet, row["employee_no"], row["name_zh"], picked.isoformat(), info=info))
            except SystemExit as error:
                st.error(str(error))


def _year_later(day):
    try:
        return day.replace(year=day.year + 1)
    except ValueError:
        return day + timedelta(days=365)


@st.dialog("續約")
def _renew_dialog(row, info=None):
    from payroll.staff.contracts import apply_renewal
    current = _as_date(row.get("contract_end"))
    last = (current - timedelta(days=1)).isoformat() if current else "—"
    st.caption(f"目前合約完結：{current.isoformat() if current else '未填'}。最後工作日是 {last}。")
    new_start = st.date_input(
        "新合約開始日期", value=current or date.today(), format="YYYY-MM-DD",
        key=f"renew-start-{row['employee_no']}",
    )
    suggested = _year_later(new_start) if isinstance(new_start, date) else date.today()
    new_end = st.date_input(
        "新合約完結日期", value=suggested, format="YYYY-MM-DD",
        key=f"renew-end-{row['employee_no']}",
    )
    if isinstance(new_start, date) and isinstance(new_end, date):
        paid_until = (new_end - timedelta(days=1)).isoformat()
        if current and new_start > current:
            quiet = (new_start - timedelta(days=1)).isoformat()
            st.write(f"{current.isoformat()} 至 {quiet} 不出糧。新合約計到 {paid_until}。")
        else:
            st.write(f"連續續約，薪金計到 {paid_until}。")
    if st.button("確定續約", type="primary"):
        if not isinstance(new_start, date) or not isinstance(new_end, date):
            st.error("請填新合約的開始和完結日期。")
            return
        try:
            apply_renewal(
                row["employee_no"], _as_date(row.get("join_date")), current, new_start, new_end,
            )
            _save(lambda: edit_staff(
                row["sheet"] or _sheet_for(row["group"]), row["employee_no"], row["name_zh"],
                {"合約完結日期": new_end.isoformat()}, info=info,
            ))
        except SystemExit as error:
            st.error(str(error))


@st.dialog("調整薪金")
def _salary_dialog(row, info):
    from payroll.staff.staff import paid_numbers
    if row["pay_basis"] != "時薪" and _text(row["employee_no"]) not in paid_numbers():
        st.info("這位同事還未加入薪金表。請到薪金表的「新同事」設定基本薪金、計薪方式、糧單和更表姓名。")
        st.page_link("screens/salary.py", label="前往薪金表", icon=":material/arrow_forward:")
        return
    label = "新時薪" if row["pay_basis"] == "時薪" else "新月薪"
    try:
        current = float(row.get("salary") or 0)
    except (TypeError, ValueError):
        current = 0.0
    st.caption(f"目前是 {current:.2f}")
    amount = st.number_input(
        label, min_value=0.01, max_value=10000000.0, value=max(current, 0.01), step=1.0, format="%.2f",
        key=f"staff-salary-amount-{row['employee_no']}",
    )
    effective = None
    if row["pay_basis"] != "時薪":
        from datetime import date
        effective = st.date_input(
            "生效日期", value=date(int(info["year"]), int(info["month"]), 1), format="DD/MM/YYYY",
            help="由這天起按新月薪計。月中生效的話，那個月的糧單分開兩段計算。",
            key=f"staff-salary-effective-{row['employee_no']}",
        )
        if effective.day != 1:
            st.caption(
                f"{effective.month} 月 {effective.day - 1} 日或之前按舊月薪，"
                f"{effective.day}/{effective.month} 起按新月薪，按日數分開計算。"
            )
    st.write(f"由 {current:.2f} 改為 {amount:.2f}")
    if st.button("確定", type="primary"):
        try:
            with st.spinner("正在寫入薪金…"):
                if row["pay_basis"] == "時薪":
                    set_hourly_rate(info, row["employee_no"], amount)
                else:
                    set_monthly_salary(row["book_key"], row["employee_no"], amount, info=info, effective=effective)
            st.session_state.pop("draft", None)
            from app.context import clear_directory_cache, clear_pt_cache
            clear_directory_cache()
            clear_pt_cache()
            st.toast("已更新薪金。")
            st.rerun()
        except SystemExit as error:
            st.error(str(error))


def _frozen_note(row):
    from payroll.core.settings import frozen_status
    return frozen_status().get(_text(row.get("employee_no")), "")


def _status_text(row):
    note = _frozen_note(row)
    status = row.get("status") or "在職"
    return f"{status}（{note}）" if note else status


_EXPORT_COLUMNS = (
    ("employee_no", "員工編號"),
    ("name_zh", "中文姓名"),
    ("name_en", "英文姓名"),
    ("group_label", "組別"),
    ("position", "職位"),
    ("department", "部門"),
    ("status", "狀況"),
    ("join_date", "入職日期"),
    ("leave_date", "離職日期"),
    ("service_days", "在職日數"),
    ("salary", "薪金"),
    ("pay_basis", "計薪"),
    ("annual_entitled", "本年年假"),
    ("annual_taken", "已用年假"),
    ("annual", "剩餘年假"),
    ("rest", "剩餘休假"),
    ("phone", "手提電話"),
    ("email", "個人電郵"),
    ("briefing", "簡介會"),
    ("bank_name", "銀行名稱"),
)


def export_file_name(today=None):
    today = today or date.today()
    return f"員工總表_{today:%Y%m%d}.xlsx"


_EXPORT_SHEETS = ("在職全職", "兼職", "已離職", "已離職兼職")


def _export_sheet(row):
    left = row.get("status") == "已離職"
    hourly = row.get("pay_basis") == "時薪"
    if left and hourly:
        return "已離職兼職"
    if left:
        return "已離職"
    if hourly:
        return "兼職"
    return "在職全職"


def _export_frame(rows, role):
    from payroll.core.access import office_numbers, scrub_office_row

    headers = [header for _key, header in _EXPORT_COLUMNS]
    prepared = []
    office = office_numbers()
    for row in sorted(rows, key=lambda item: (str(item.get("group_label") or ""), str(item.get("employee_no") or ""))):
        hidden = dict(scrub_office_row(row, role, office))
        hidden["status"] = _status_text(hidden)
        prepared.append([hidden.get(key, "") for key, _header in _EXPORT_COLUMNS])
    return pd.DataFrame(prepared, columns=headers)


def _append_staff_file(book, payload):
    """Add the full staff record sheets to the summary workbook."""
    from openpyxl import load_workbook

    source = load_workbook(BytesIO(payload))
    try:
        for name in source.sheetnames:
            title = name if name not in book.sheetnames else f"{name} 檔"
            grid = book.create_sheet(title[:31])
            for row in source[name].iter_rows():
                for cell in row:
                    if cell.value is not None:
                        grid.cell(cell.row, cell.column, cell.value)
    finally:
        source.close()


def export_workbook_bytes(rows, role, staff_file=None):
    """Summary sheets, then the full staff record when that file is included."""
    from openpyxl import load_workbook
    from openpyxl.utils import get_column_letter

    groups = {name: [] for name in _EXPORT_SHEETS}
    for row in rows:
        groups[_export_sheet(row)].append(row)
    buffer = BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        for name in _EXPORT_SHEETS:
            frame = _export_frame(groups[name], role)
            frame.to_excel(writer, sheet_name=name, index=False)
            sheet = writer.sheets[name]
            sheet.freeze_panes = "A2"
            if sheet.dimensions:
                sheet.auto_filter.ref = sheet.dimensions
            for index, column in enumerate(sheet.columns, start=1):
                letter = get_column_letter(index)
                width = 10
                for cell in column:
                    width = max(width, min(len(str(cell.value or "")) + 2, 22))
                sheet.column_dimensions[letter].width = width
    if not staff_file:
        return buffer.getvalue()
    book = load_workbook(BytesIO(buffer.getvalue()))
    _append_staff_file(book, staff_file)
    out = BytesIO()
    book.save(out)
    return out.getvalue()


def _staff_record(role):
    if not _see_private():
        return None
    try:
        from payroll.staff.directory import staff_group
        from payroll.staff.store import export_workbook
        return export_workbook(role, staff_group)
    except (OSError, SystemExit):
        return None


def _export(info, staff):
    role = _role()

    def _bytes():
        return export_workbook_bytes(staff_directory(info, staff), role, _staff_record(role))

    st.download_button(
        "下載總表",
        data=_bytes,
        file_name=export_file_name(),
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        icon=":material/download:",
        key="staff-export",
        on_click="ignore",
        width="stretch",
    )


@st.fragment
def render(info, readonly, staff, demo, month_label, salary_locked=None):
    page_header("員工總表", month_label, purpose="管理員工資料、薪金調整與假期餘額。")
    locked = _locked_note(readonly, demo)
    try:
        from app.context import cached_directory
        rows = cached_directory(info)
    except SystemExit as error:
        st.error(str(error))
        return
    roster_tab, leave_tab = st.tabs(["員工名單", "假期餘額"], on_change="rerun", key="staff-main-tabs")
    if leave_tab.open:
        with leave_tab:
            from app.views.leave import render_leave_tab
            render_leave_tab(info, rows=rows)
    if not roster_tab.open:
        return
    with roster_tab:
        through = max((row["leave_through"] for row in rows), default=0)
        meta_cols = st.columns([2.4, 0.8], vertical_alignment="center")
        with meta_cols[0]:
            if through:
                st.caption(f"假期紀錄計至 {info['year']}年{through}月；在職日數計至所選月份月底。")
        with meta_cols[1]:
            with st.container(horizontal=True, horizontal_alignment="right"):
                with st.popover("年假及匯出說明", icon=":material/help:"):
                    st.caption(
                        "本年年假：第一年 10 日，第二年 12 日，之後 14 日。"
                        "下載的 Excel 前面為總表，後面附完整員工檔；月薪及時薪自動同步至所選月份薪金表。"
                    )
        labels = {key: label for key, label in GROUPS}
        counts = {
            key: sum(row["group"] == key and row["status"] == "在職" for row in rows)
            for key, _label in GROUPS
        }
        options = [f"{labels[key]} {counts[key]}" for key, _label in GROUPS]
        if any(not row["group"] for row in rows):
            options.append("未分類")
        picked = st.segmented_control(
            "組別", options, default=options[0], required=True, key="staff-group", label_visibility="collapsed",
        ) or options[0]
        group_key = ""
        for key, _label in GROUPS:
            if picked.startswith(labels[key]):
                group_key = key
                break
        filters = st.columns([1.1, 1.75, 0.72, 0.72], vertical_alignment="bottom")
        with filters[0]:
            status = st.segmented_control(
                "狀況", ["全部", "在職", "已離職"], default="在職", required=True, key="staff-status", label_visibility="collapsed",
            ) or "在職"
        with filters[1]:
            query = st.text_input(
                "搜尋姓名或員工編號",
                key="staff-query",
                type="search",
                live=True,
                placeholder="輸入姓名或員工編號即時搜尋…",
                label_visibility="collapsed",
            )
        with filters[2]:
            add_clicked = st.button("新增員工", type="primary", icon=":material/person_add:", disabled=locked, key="staff-add", width="stretch")
        with filters[3]:
            if rows:
                _export(info, staff)
        needle = _text(query).lower()
        shown = [
            row for row in rows
            if (bool(needle) or row["group"] == group_key)
            and (status == "全部" or row["status"] == status)
            and (not needle or needle in f"{row['employee_no']} {row['name_zh']} {row['name_en']}".lower())
        ]
        table = pd.DataFrame(shown)
        picked_idx = None
        if table.empty:
            st.info("找不到符合條件的員工。" if needle else "這個組別沒有符合的員工。")
        else:
            from payroll.core.access import office_numbers, scrub_office_row
            office = office_numbers()
            view = pd.DataFrame([scrub_office_row(row, _role(), office) for row in shown]).rename(columns={
                "employee_no": "員工編號", "name_zh": "中文姓名", "name_en": "英文姓名",
                "group_label": "組別",
                "position": "職位", "department": "部門", "status": "狀況",
                "service_days": "在職", "salary": "薪金", "pay_basis": "計薪",
            })
            view["狀況"] = [_status_text(row) for row in shown]
            order = ["員工編號", "中文姓名", "英文姓名", "職位", "部門", "狀況", "在職", "薪金", "計薪"]
            if needle:
                order.insert(3, "組別")
            if group_key in {"bg_esl", "md_esl"} and "contract_end" in view.columns:
                view["合約完結"] = view["contract_end"].map(_iso)
                order.insert(6, "合約完結")
            if group_key in {"bg_esl", "md_esl"}:
                view["簡介會"] = ["已出席" if _text(row.get("briefing")) else "未出席" for row in shown]
                order.append("簡介會")
            st.caption("直接點選下方任一列即可查看或編輯該員工資料。")
            sel = st.dataframe(
                view, hide_index=True, width="stretch",
                column_order=order,
                on_select="rerun",
                selection_mode="single-row",
                key=f"staff-table-{group_key}-{status}",
                alt="員工總表",
            )
            sel_rows = getattr(getattr(sel, "selection", None), "rows", None) or []
            if sel_rows and 0 <= sel_rows[0] < len(shown):
                picked_idx = sel_rows[0]
        for stale in ("staff_add", "staff_edit", "staff_resign", "staff_salary", "staff_renew"):
            st.session_state.pop(stale, None)
        person = None
        action = None
        if shown:
            if picked_idx is not None:
                person = shown[picked_idx]
            else:
                labels_people = [f"{row['employee_no']} {row['name_zh'] or row['name_en']}" for row in shown]
                choice = st.selectbox("查看或編輯員工", labels_people, key="staff-person")
                person = shown[labels_people.index(choice)] if choice in labels_people else shown[0]
            with st.container(border=True):
                action = _profile(person, info, locked, salary_locked=locked if salary_locked is None else salary_locked)
        _restore_backup(readonly)
        if add_clicked:
            _clear_dialog_state()
            _add_dialog(group_key, staff, info)
        elif person is not None and action == "edit":
            _clear_dialog_state()
            _edit_dialog(person, staff, info)
        elif person is not None and action == "resign":
            _clear_dialog_state()
            _resign_dialog(person, info)
        elif person is not None and action == "renew":
            _clear_dialog_state()
            _renew_dialog(person, info)
        elif person is not None and action == "salary":
            _clear_dialog_state()
            _salary_dialog(person, info)


def page_staff():
    from app.context import DEMO, _context, _month_label

    info, readonly, _draft, people, _table = _context(payroll=False)
    render(
        info, readonly, people, demo=DEMO, month_label=_month_label(info["key"]),
        salary_locked=readonly,
    )
