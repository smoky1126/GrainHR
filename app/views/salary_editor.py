import pandas as pd
import streamlit as st

from app.context import _show_choice, _text, clear_pt_cache, pt_rows
from payroll.core.labels import LEFT, NEW_JOINER, PAY_HEADINGS, SCHEME, SCHEME_STORED, SECTION, YES
from payroll.pay.part_time import PT_BOOKS, save_pt_checks, save_pt_lines
from payroll.pay.payroll import pay_sheet_rows
from payroll.pay.review import apply_pay
from payroll.staff.staff import ensure_pay_table, load_staff

def _pt_frame(rows):
    scheme_options = [SCHEME["mpf"], SCHEME["none"]]
    frame = pd.DataFrame([{
        "employee_no": row["employee_no"],
        "name": row["name_zh"] or row["name_en"],
        "hours": row["hours"],
        "extra_hours": row["extra_hours"],
        "extra_amount": row.get("extra_amount", 0.0),
        "extra_note": row["extra_note"],
        "rate": row["rate"],
        "salary": row["salary"],
        "employer_mpf": row["employer_mpf"],
        "employee_mpf": row["employee_mpf"],
        "transfer": row["transfer"],
        "scheme": SCHEME.get(row["scheme"], SCHEME["mpf"]),
        "bank": row["bank"],
        "account": row["account"],
        "pay_this": "是" if row["pay_this"] == "Y" else "否",
    } for row in rows])
    return frame, scheme_options

def _pt_verify_panel(info, company, shown, readonly, key_prefix="salary"):
    items = []
    for row in shown:
        if row["pay_this"] != "Y":
            continue
        name = row["name_zh"] or row["name_en"] or row["employee_no"]
        for check in row.get("checks") or []:
            items.append({**check, "name": name})
    if not items:
        st.success("本月所有兼職打卡時間與更表一致，無需核對。")
        return
    unverified = sum(1 for item in items if not item["verified"])
    with st.container(border=True):
        top_l, top_r = st.columns([2.6, 1.0], vertical_alignment="center")
        with top_l:
            if unverified:
                st.warning(f"有 **{unverified} 筆**兼職打卡與更表不符尚未核對（共 {len(items)} 筆）。核對完成後才能下載過數 CSV。")
            else:
                st.success(f"共 {len(items)} 筆打卡異常已全部核對，可以下載過數 CSV。")
        with top_r:
            only_pending = st.toggle(
                "只看未核對",
                value=bool(unverified),
                key=f"{key_prefix}-pt-only-pending-{info['key']}-{company}",
                disabled=unverified == 0,
            )
        visible_items = [item for item in items if not item["verified"]] if (only_pending and unverified) else items
        table = pd.DataFrame([{
            "employee_no": item["employee_no"],
            "day": item["day"],
            "name": item["name"],
            "date": item["date"],
            "roster": item["roster"],
            "punch": item["punch"],
            "reason": item["reason"],
            "roster_hours": item["roster_hours"],
            "punch_hours": item["punch_hours"],
            "chosen_hours": item["chosen_hours"],
            "verified": item["verified"],
        } for item in visible_items])
        with st.form(f"{key_prefix}-pt-verify-form-{info['key']}-{company}"):
            edited = st.data_editor(
                table,
                column_config={
                    "employee_no": None,
                    "day": None,
                    "name": st.column_config.TextColumn("姓名", disabled=True, pinned=True),
                    "date": st.column_config.TextColumn("日期", disabled=True),
                    "roster": st.column_config.TextColumn("更表", disabled=True),
                    "punch": st.column_config.TextColumn("打卡", disabled=True),
                    "reason": st.column_config.TextColumn("異常", disabled=True),
                    "roster_hours": st.column_config.NumberColumn("更表時數", disabled=True, format="%.2f"),
                    "punch_hours": st.column_config.NumberColumn("打卡時數", disabled=True, format="%.2f"),
                    "chosen_hours": st.column_config.NumberColumn(
                        "計薪時數", disabled=readonly, format="%.2f", min_value=0.0, max_value=24.0, step=0.25,
                    ),
                    "verified": st.column_config.CheckboxColumn("已核對", disabled=readonly),
                },
                column_order=[
                    "name", "date", "roster", "punch", "reason",
                    "roster_hours", "punch_hours", "chosen_hours", "verified",
                ],
                hide_index=True,
                key=f"{key_prefix}-pt-verify-grid-{info['key']}-{company}",
            )
            cols = st.columns([1.4, 2.0, 2.0])
            with cols[0]:
                save_btn = st.form_submit_button("儲存核對結果", type="primary", disabled=readonly)
            with cols[1]:
                bulk_btn = st.form_submit_button(
                    "一鍵確認全部完整打卡（按打卡時數）",
                    disabled=readonly or not any(item["complete"] and not item["verified"] for item in items),
                )
        if readonly:
            return
        if save_btn:
            updates = [
                {
                    "employee_no": row["employee_no"],
                    "day": int(row["day"]),
                    "hours": row["chosen_hours"],
                    "verified": bool(row["verified"]),
                }
                for row in edited.to_dict("records")
            ]
            save_pt_checks(info, updates)
            clear_pt_cache()
            st.toast("已儲存兼職核對結果")
            st.rerun()
        elif bulk_btn:
            updates = [
                {
                    "employee_no": item["employee_no"],
                    "day": int(item["day"]),
                    "hours": item["punch_hours"],
                    "verified": True,
                }
                for item in items
                if item["complete"] and not item["verified"] and item["punch_hours"] is not None
            ]
            if updates:
                save_pt_checks(info, updates)
                clear_pt_cache()
                st.toast(f"已按打卡時數確認 {len(updates)} 筆（缺卡紀錄請逐筆核對）")
                st.rerun()


def _pt_editor(info, readonly):
    try:
        rows = pt_rows(info)
    except SystemExit as error:
        st.error(str(error))
        return
    pt_labels = list(PT_BOOKS.values())
    top_row = st.columns([2.2, 1.0], vertical_alignment="center")
    with top_row[0]:
        chosen = st.segmented_control(
            "兼職糧單",
            pt_labels,
            default=pt_labels[0],
            required=True,
            key="pt-book",
            label_visibility="collapsed",
        ) or pt_labels[0]
    with top_row[1]:
        with st.container(horizontal=True, horizontal_alignment="right"):
            with st.popover("兼職計薪規則", icon=":material/help:"):
                st.caption(
                    f"兼職獨立過數（{PT_BOOKS['bg']}與 {PT_BOOKS['md']}各有交易編號）。"
                    "工時按實際打卡以 0.25 小時為單位，不計加班。未滿 60 日或薪金不足 $7,100 免僱員強積金；僱主強積金為 5%（不扣強積金者除外）。"
                )
    company = next(key for key, label in PT_BOOKS.items() if label == chosen)
    shown = [row for row in rows if row["company"] == company]
    if not shown:
        st.caption("這份兼職這個月沒有人。")
        return
    from app.components.cards import kpi
    from app.components.format import hk
    paid_pt = [row for row in shown if row.get("pay_this") == "Y"]
    pt_transfer = sum(float(row.get("transfer") or 0) for row in paid_pt)
    pt_er_mpf = sum(float(row.get("employer_mpf") or 0) for row in paid_pt)
    unverified_n = sum(int(row.get("unverified") or 0) for row in paid_pt)
    pt_cols = st.columns(3)
    with pt_cols[0]:
        kpi("出糧人數", f"{len(paid_pt)} / {len(shown)} 人", chosen, "info")
    with pt_cols[1]:
        kpi("過數合計", hk(pt_transfer), "扣除僱員強積金後", "ok")
    with pt_cols[2]:
        kpi("僱主強積金", hk(pt_er_mpf), "按計薪方式計算", "muted")
    st.space("small")
    if any(row.get("carried_over") for row in shown):
        st.caption("已自動沿用上月時薪、強積金及銀行設定，可直接在下表修改並儲存。")
    if unverified_n:
        st.warning(f"有 {unverified_n} 筆兼職打卡異常尚未核對，請於「審核 → 兼職」完成核對後再過數。")
        st.page_link("screens/review.py", label="前往審核核對兼職工時", icon=":material/fact_check:")
    frame, scheme_options = _pt_frame(shown)
    locked = ["employee_no", "name", "hours", "salary", "employer_mpf", "employee_mpf", "transfer"]
    with st.form(f"pt-form-{info['key']}-{company}"):
        edited = st.data_editor(
            frame,
            column_config={
            "employee_no": st.column_config.TextColumn("員工編號", disabled=True, pinned=True),
            "name": st.column_config.TextColumn("姓名", disabled=True, pinned=True),
            "hours": st.column_config.NumberColumn("工時", disabled=True, format="%.2f"),
            "extra_hours": st.column_config.NumberColumn(
                "其他時數", disabled=readonly, format="%.2f", min_value=-400, max_value=400,
            ),
            "extra_amount": st.column_config.NumberColumn(
                "其他金額", disabled=readonly, format="%.2f", min_value=-50000, max_value=50000,
            ),
            "extra_note": st.column_config.TextColumn("備註", disabled=readonly),
            "rate": st.column_config.NumberColumn(
                "時薪", disabled=readonly, format="%.2f", min_value=0, max_value=10000,
            ),
            "salary": st.column_config.NumberColumn("薪金", disabled=True, format="accounting"),
            "employer_mpf": st.column_config.NumberColumn("僱主強積金", disabled=True, format="accounting"),
            "employee_mpf": st.column_config.NumberColumn("僱員強積金", disabled=True, format="accounting"),
            "transfer": st.column_config.NumberColumn("過數金額", disabled=True, format="accounting"),
            "scheme": st.column_config.SelectboxColumn("計薪方式", options=scheme_options, disabled=readonly),
            "bank": st.column_config.TextColumn("銀行", disabled=readonly),
            "account": st.column_config.TextColumn("戶口", disabled=readonly),
            "pay_this": st.column_config.SelectboxColumn("本月出糧", options=["是", "否"], disabled=readonly),
        },
        column_order=[
            "employee_no", "name", "hours", "extra_hours", "extra_amount", "rate", "salary",
            "employer_mpf", "employee_mpf", "transfer", "scheme", "pay_this",
            "bank", "account", "extra_note",
        ],
            disabled=locked,
            hide_index=True,
            key=f"pt-grid-{info['key']}-{company}",
        )
        submitted = st.form_submit_button("儲存兼職薪金", type="primary", disabled=readonly)
    if readonly or not submitted:
        return
    payload = edited.to_dict("records")
    for row in payload:
        row["scheme"] = SCHEME_STORED.get(_text(row.get("scheme")), "mpf")
        row["pay_this"] = "N" if _text(row.get("pay_this")) == "否" else "Y"
    try:
        save_pt_lines(info, payload)
        clear_pt_cache()
    except SystemExit as error:
        st.error(str(error))
        return
    st.toast("兼職薪金已儲存")
    st.rerun()

_PAY_HELP = {
    "basic_salary": "跟員工總表。要改請到員工總表按「調整薪金」。",
    "rent_amount": "本月租金實額。",
    "water": "只扣內地勞工。請填實額。",
    "electricity": "只扣內地勞工。請填實額。",
    "transport_amount": "填實額。和健康津貼相加就是糧單上的津貼。",
    "health_amount": "填實額。和交通津貼相加就是糧單上的津貼。",
}

_MONEY_COLUMNS = {"basic_salary", "rent_amount", "water", "electricity", "transport_amount", "health_amount"}

def _grid_dirty(original, edited):
    if list(original.columns) != list(edited.columns) or len(original) != len(edited):
        return True
    for column in original.columns:
        for left, right in zip(original[column].tolist(), edited[column].tolist()):
            if _text(left) == _text(right):
                continue
            try:
                if abs(float(left) - float(right)) < 0.001:
                    continue
            except (TypeError, ValueError):
                return True
            return True
    return False

MAINLAND_VIEW = "內地勞工"
_FROM_STAFF_FILE = {"employee_no", "slip_name", "problem", "basic_salary", "book_label"}
_LOCAL_COLUMNS = [
    "employee_no", "slip_name", "problem", "basic_salary", "scheme", "roster_name", "bonus_eligible",
    "rest_days_month", "transport_amount", "health_amount", "allowance_section", "allowance_note",
]
_MAINLAND_COLUMNS = [
    "employee_no", "slip_name", "book_label", "problem", "basic_salary", "rent_amount", "water", "electricity",
    "roster_name", "rest_days_month", "transport_amount", "health_amount", "allowance_section", "allowance_note",
]


def salary_views(shown):
    """{view label: (books, mainland)}. Mainland staff from every shop payroll share one table."""
    views = {}
    for book, label in shown.items():
        views[label if book == "admin" else f"{label} 本地員工"] = ([book], False)
    shops = [book for book in shown if book != "admin"]
    if shops:
        names = " + ".join(shown[book] for book in shops)
        views[f"{MAINLAND_VIEW}（{names}）"] = (shops, True)
    return views


def _book_rows(info, staff, book, label):
    from payroll.core.timing import step
    from payroll.ingest.store import get_frame, put_frame
    from payroll.pay.payroll import pay_sheet_stamp
    table = ensure_pay_table(book=book)
    stamp = pay_sheet_stamp(book)
    stored = get_frame("sheet", info["key"], book)
    if isinstance(stored, dict) and stored.get("stamp") == stamp and stored.get("rows") is not None:
        rows = stored["rows"]
    else:
        with step("salary-rows"):
            rows = pay_sheet_rows(staff, table, info)
        try:
            put_frame("sheet", info["key"], {"stamp": stamp, "rows": rows}, book)
        except (OSError, ValueError):
            pass
    rows = rows[~rows["problem"].astype(str).isin({NEW_JOINER, LEFT})].copy()
    from payroll.pay.early import without_paid_early
    rows, paid_early = without_paid_early(rows, table, info)
    rows["book"] = book
    rows["book_label"] = label
    return rows, paid_early


def _salary_editor(info, readonly):
    st.markdown("**薪金資料**")
    from app.access import books as visible_books
    shown = visible_books()
    if not shown:
        st.info("沒有可以查看的糧單。")
        return
    views = salary_views(shown)
    view_names = list(views)
    chosen = st.segmented_control(
        "糧單",
        view_names,
        default=view_names[0],
        required=True,
        key="salary-book",
        label_visibility="collapsed",
    ) or view_names[0]
    books, mainland = views[chosen]
    try:
        staff = load_staff()
        parts = [_book_rows(info, staff, book, shown[book]) for book in books]
    except SystemExit as error:
        st.error(str(error))
        return
    rows = pd.concat([part for part, _early in parts], ignore_index=True)
    rows = rows[(rows["scheme"].astype(str) == "rent") == mainland].reset_index(drop=True)
    paid_early = [name for _part, early in parts for name in early]
    if paid_early:
        st.caption(f"已提前出糧，不在薪金表：{'、'.join(paid_early)}")
    if rows.empty:
        st.caption("這個表沒有人。")
        return
    from app.components.cards import kpi
    from app.components.format import hk
    basic_total = float(pd.to_numeric(rows.get("basic_salary"), errors="coerce").fillna(0).sum()) if "basic_salary" in rows.columns else 0.0
    allow_total = (
        float(pd.to_numeric(rows.get("transport_amount"), errors="coerce").fillna(0).sum()) if "transport_amount" in rows.columns else 0.0
    ) + (
        float(pd.to_numeric(rows.get("health_amount"), errors="coerce").fillna(0).sum()) if "health_amount" in rows.columns else 0.0
    )
    sum_cols = st.columns(3)
    with sum_cols[0]:
        kpi("員工人數", f"{len(rows)} 人", chosen, "info")
    with sum_cols[1]:
        kpi("基本月薪合計", hk(basic_total), "來自員工總表", "ok")
    with sum_cols[2]:
        kpi("津貼合計", hk(allow_total), "交通及健康津貼", "muted")
    st.write("")
    scheme_options = [SCHEME["mpf"], SCHEME["none"]]
    def _one_of(value, mapping, options):
        text = _show_choice(mapping, value)
        return text if text in options else ""

    rows["scheme"] = rows["scheme"].map(lambda value: _show_choice(SCHEME, value))
    rows["bonus_eligible"] = rows["bonus_eligible"].map(lambda value: _one_of(value, YES, {"", "是", "否"}))
    if mainland:
        rows.loc[rows["bonus_eligible"] == "", "bonus_eligible"] = "否"
    rows["allowance_section"] = rows["allowance_section"].map(lambda value: _one_of(value, SECTION, {"", "店舖", "寫字樓"}))
    numbers = {"basic_salary", "rent_amount", "water", "electricity", "rest_days_month", "transport_amount", "health_amount"}
    headings = {**PAY_HEADINGS, "book_label": "糧單"}
    from payroll.pay.payroll import utilities_charged
    utilities = utilities_charged(info)
    order = _MAINLAND_COLUMNS if mainland else _LOCAL_COLUMNS
    if not utilities:
        order = [key for key in order if key not in {"water", "electricity"}]
    from payroll.core.money import LOCAL_REST_DAYS, local_rest_fixed
    fixed_rest = not mainland and books != ["admin"] and local_rest_fixed(info)
    if fixed_rest:
        order = [key for key in order if key != "rest_days_month"]
    config = {}
    for key in order:
        label = headings[key]
        if key not in rows.columns:
            continue
        locked = readonly or key in _FROM_STAFF_FILE
        pinned = key in {"employee_no", "slip_name"}
        help_text = _PAY_HELP.get(key)
        if key in {"scheme"}:
            config[key] = st.column_config.SelectboxColumn(
                label, options=scheme_options, disabled=locked, pinned=pinned, help=help_text,
            )
        elif key == "bonus_eligible":
            config[key] = st.column_config.SelectboxColumn(
                label, options=["", "是", "否"], disabled=locked, pinned=pinned, help=help_text,
            )
        elif key == "allowance_section":
            config[key] = st.column_config.SelectboxColumn(
                label, options=["", "店舖", "寫字樓"], disabled=locked, pinned=pinned, help=help_text,
            )
        elif key in _MONEY_COLUMNS:
            config[key] = st.column_config.NumberColumn(
                label, disabled=locked, format="accounting", pinned=pinned, help=help_text,
                min_value=0, max_value=10000000,
            )
        elif key in numbers:
            config[key] = st.column_config.NumberColumn(
                label, disabled=locked, pinned=pinned, help=help_text, min_value=0, max_value=31,
            )
        else:
            config[key] = st.column_config.TextColumn(
                label, disabled=locked, pinned=pinned, help=help_text,
                **({"width": "medium"} if pinned else {}),
            )
    with st.container(horizontal=True, horizontal_alignment="right"):
        with st.popover("欄位說明", icon=":material/help:"):
            st.caption(
                "員工編號、姓名及基本月薪來自員工總表（調整薪金請到員工總表）。"
                + (("租金、水費及電費填實額。" if utilities else "租金填實額；水電由員工自理。") if mainland else "")
                + "交通及健康津貼填每月實額。"
                + (f"本地員工每月例假 {LOCAL_REST_DAYS} 日，上月病假少 1 日。" if fixed_rest else "")
            )
    view_key = "-".join(books) + ("-mainland" if mainland else "")
    with st.form(f"pay-form-{info['key']}-{view_key}"):
        edited = st.data_editor(
            rows,
            column_config=config,
            column_order=[key for key in order if key in rows.columns],
            disabled=sorted(_FROM_STAFF_FILE & set(rows.columns)),
            hide_index=True,
            key=f"pay-grid-{info['key']}-{view_key}",
        )
        submitted = st.form_submit_button("儲存薪金", type="primary", disabled=readonly)
    if readonly or not submitted:
        return
    records = edited.to_dict("records")
    try:
        for book in books:
            mine = [row for row in records if row.get("book") == book]
            if mine:
                apply_pay(mine, book=book, info=info)
    except SystemExit as error:
        st.error(str(error))
        return
    st.session_state["dirty"] = True
    st.session_state.pop("draft", None)
    st.toast("薪金已儲存")
    st.rerun()
