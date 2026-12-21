"""Simple, Mom-friendly Weekly Roster Scheduler (Admin + HR).

Defaults automatically to Next Week (Mon–Sun), detects each active staff's usual shop
from recent 3-month attendance history (excluding resigned staff), and keeps daily
weekly scheduling to 3 clear clicks: Copy last week -> tweak changes -> copy WhatsApp.
"""

from datetime import date, timedelta
from io import BytesIO
import zipfile

import streamlit as st

from app.access import current_role
from app.components.cards import page_header
from app.views.roster_board import render_mom_week_board_html
from payroll.core.config import parse_month
from payroll.core.settings import shop_label
from payroll.roster.io import (
    active_staff_roster,
    build_shop_workbook_bytes,
    format_whatsapp_shop_week,
    full_week_dates,
    import_month_from_inbox,
    next_week_monday,
    publish_to_roster_inbox,
)
from payroll.roster.store import (
    DEFAULT_SHIFT_PRESETS,
    bulk_upsert_shifts,
    copy_week,
    load_month_shifts,
    load_shifts,
    pool_shops,
    summarize_month_by_employee,
)

_POOLS = (
    ("retail", "🏪 零售部"),
    ("production", "🥖 生產部"),
    ("office", "🏢 寫字樓"),
)
_WEEKDAYS_ZH = ("一", "二", "三", "四", "五", "六", "日")
_SIMPLE_LEAVES = ("休假", "年假", "病假", "勞工假", "生日假", "無薪假")


def _short_shop(code, labels):
    lbl = labels.get(code, code)
    for suffix in ("零售", "生產"):
        if lbl.endswith(suffix) and len(lbl) > len(suffix):
            return lbl[: -len(suffix)]
    return lbl


def _week_title(monday, today=None):
    ref = today or date.today()
    this_mon = ref - timedelta(days=ref.weekday())
    next_mon = this_mon + timedelta(days=7)
    sun = monday + timedelta(days=6)
    span = f"{monday.month}月{monday.day}日（一）– {sun.month}月{sun.day}日（日）"
    if monday == next_mon:
        return f"下星期：{span}"
    if monday == this_mon:
        return f"本星期：{span}"
    return span


def _render_simple_editor(pool, week_dates, pool_people, pool_shop_list, focus_shop):
    """3-step Mom-friendly shift editor: 1. Who -> 2. Which days -> 3. Click shift & shop -> Save."""
    if not pool_people:
        return

    shop_codes = [c for c, _ in pool_shop_list]
    shop_labels = dict(pool_shop_list)
    presets = list(DEFAULT_SHIFT_PRESETS.get(pool, ()))

    # Put staff usually stationed at `focus_shop` first so Mom finds them immediately!
    if focus_shop:
        ordered = sorted(pool_people, key=lambda p: (0 if p["home_shop"] == focus_shop else 1, p["is_pt"], p["employee_no"]))
    else:
        ordered = pool_people
    by_emp = {p["employee_no"]: p for p in ordered}
    emp_ids = [p["employee_no"] for p in ordered]

    with st.container(border=True):
        st.markdown("#### ✏️ 排更／改更／調店")

        # Step 1 & Step 2
        c1, c2 = st.columns([1.3, 2.0], vertical_alignment="bottom")
        picked_emp = c1.selectbox(
            "① 選同事",
            emp_ids,
            format_func=lambda e: (
                f"{by_emp[e]['display_name']}"
                + ("（兼職）" if by_emp[e]["is_pt"] else "")
                + (
                    f" — 🔄 原駐{_short_shop(by_emp[e]['home_shop'], shop_labels)}"
                    if (focus_shop and by_emp[e]["home_shop"] and by_emp[e]["home_shop"] != focus_shop)
                    else f"（{_short_shop(by_emp[e]['home_shop'], shop_labels)}）"
                )
            ),
            key=f"mom-ed-emp-{pool}-{focus_shop or 'all'}",
        )
        person = by_emp[picked_emp]

        day_isos = [d.isoformat() for d in week_dates]
        day_lbls = {d.isoformat(): f"週{_WEEKDAYS_ZH[d.weekday()]} {d.month}/{d.day}" for d in week_dates}
        picked_days = c2.pills(
            "② 揀日期（可一次點幾日）",
            options=day_isos,
            default=day_isos[:1],
            format_func=lambda iso: day_lbls[iso],
            selection_mode="multi",
            key=f"mom-ed-days-{pool}-{week_dates[0].isoformat()}",
        )

        # Step 3A: One-tap shift pills (no typing needed!)
        shift_choices = [*presets[:7], *_SIMPLE_LEAVES, "自訂時間", "清除這格"]
        picked_shift = st.pills(
            "③ 揀返工時間或放假",
            options=shift_choices,
            default=shift_choices[0],
            selection_mode="single",
            key=f"mom-ed-shift-{pool}",
        ) or shift_choices[0]

        custom_shift = ""
        if picked_shift == "自訂時間":
            custom_shift = st.text_input(
                "輸入時間（例如 08:30-18:00）",
                placeholder="08:30-18:00",
                key=f"mom-ed-custom-{pool}",
            )

        # Step 3B: Shop pills (defaults to focus_shop or person's usual shop — 1 tap to send them to another shop!)
        default_shop = focus_shop if (focus_shop in shop_codes) else (
            person["home_shop"] if person["home_shop"] in shop_codes else shop_codes[0]
        )
        if pool == "office" or len(shop_codes) <= 1:
            target_shop = default_shop
        else:
            target_shop = st.pills(
                "🏪 去邊間分店返工？（點其他分店即調店）",
                options=shop_codes,
                default=default_shop,
                format_func=lambda c: _short_shop(c, shop_labels) + (" ★" if c == person["home_shop"] else ""),
                selection_mode="single",
                key=f"mom-ed-shop-{pool}-{picked_emp}-{focus_shop or 'all'}",
            ) or default_shop

        # Quiet optional mid-day transfer & note
        split_shop = ""
        split_end = ""
        note = ""
        if picked_shift not in set(_SIMPLE_LEAVES) | {"清除這格"}:
            extra_exp = st.expander("➕ 同日半日轉店／加備註（如有需要才點開）", expanded=False)
            with extra_exp:
                if pool != "office" and len(shop_codes) > 1:
                    other_shops = [""] + [c for c in shop_codes if c != target_shop]
                    sc1, sc2 = st.columns(2)
                    split_shop = sc1.selectbox(
                        "下午轉去第 2 間分店（選填）",
                        other_shops,
                        format_func=lambda c: "不轉店" if not c else _short_shop(c, shop_labels),
                        key=f"mom-ed-split-shop-{pool}",
                    )
                    if split_shop:
                        split_end = sc2.text_input("第 2 間店收工時間（例如 21:45）", placeholder="21:45", key=f"mom-ed-split-end-{pool}")
                note = st.text_input("備註（選填，例如 補1小時）", placeholder="選填", key=f"mom-ed-note-{pool}")

        if st.button("✅ 儲存更表", type="primary", width="stretch", key=f"mom-ed-save-{pool}"):
            if not picked_days:
                st.warning("請先點選至少 1 個日期。")
                return
            if picked_shift == "清除這格":
                final_shift = ""
            elif picked_shift == "自訂時間":
                final_shift = custom_shift.strip()
                if not final_shift:
                    st.warning("請輸入時間（例如 08:30-18:00）。")
                    return
            else:
                final_shift = picked_shift

            entries = [
                {
                    "employee_no": person["employee_no"],
                    "work_date": iso,
                    "roster_name": person["roster_name"],
                    "pool": pool,
                    "home_shop": person["home_shop"] or target_shop,
                    "shop_code": target_shop,
                    "shift_text": final_shift,
                    "split_shop": split_shop,
                    "split_end": split_end.strip(),
                    "note": note.strip(),
                }
                for iso in picked_days
            ]
            bulk_upsert_shifts(entries)
            msg = f"已清除 {person['display_name']}（{len(picked_days)} 日）" if not final_shift else f"已儲存 {person['display_name']}（{len(picked_days)} 日 · {final_shift}）"
            st.toast(msg)
            st.rerun()


def page_roster():
    if current_role() not in {"admin", "hr"}:
        st.error("沒有權限。此功能只限管理員及人事部使用。")
        return

    from app.context import _context

    info, _readonly, _draft, staff_df, _table = _context(payroll=False)

    # Default to NEXT WEEK (Monday..Sunday) — standard weekly scheduling workflow!
    if "roster-monday" not in st.session_state:
        st.session_state["roster-monday"] = next_week_monday().isoformat()
    monday = date.fromisoformat(st.session_state["roster-monday"])
    week_dates = full_week_dates(monday)
    primary_date = week_dates[3]  # Thursday decides which month the week mostly belongs to
    primary_info = parse_month(f"{primary_date.year:04d}-{primary_date.month:02d}")

    page_header(
        "更表排班",
        _week_title(monday),
        purpose="每週排下星期更表：先按「照抄上星期」，再改動放假或跨店調配，最後複製發去 WhatsApp。",
    )

    # Row 1: Department + Week arrows (super clean & big)
    top_l, top_r = st.columns([1.6, 1.8], vertical_alignment="center")
    pool_keys = [k for k, _ in _POOLS]
    pool_labels = dict(_POOLS)
    if "roster-pool" not in st.session_state:
        st.session_state["roster-pool"] = "retail"
    pool = top_l.segmented_control(
        "部門",
        options=pool_keys,
        format_func=lambda k: pool_labels[k],
        label_visibility="collapsed",
        key="roster-pool",
    ) or "retail"

    with top_r:
        w1, w2, w3 = st.columns([1, 1.1, 1])
        if w1.button("⬅️ 上星期", key="mom-prev-wk", width="stretch"):
            st.session_state["roster-monday"] = (monday - timedelta(days=7)).isoformat()
            st.rerun()
        if w2.button("📅 回下星期", key="mom-next-target", width="stretch"):
            st.session_state["roster-monday"] = next_week_monday().isoformat()
            st.rerun()
        if w3.button("下星期 ➡️", key="mom-next-wk", width="stretch"):
            st.session_state["roster-monday"] = (monday + timedelta(days=7)).isoformat()
            st.rerun()

    pool_shop_list = pool_shops(pool)
    if not pool_shop_list:
        st.info("尚未設定此部門的分店。")
        return
    shop_codes = [c for c, _ in pool_shop_list]
    shop_labels = dict(pool_shop_list)

    # Detect each active staff's real usual shop from last 3 months (Oct / Nov / Dec) — resigned staff excluded!
    all_people = active_staff_roster(staff_df, ref_year=info["year"], ref_month=info["month"], lookback_months=3)
    pool_people = [p for p in all_people if p["pool"] == pool]

    # Row 2: Shop picker pills (Big, clear one-tap shop filter!)
    if len(shop_codes) > 1:
        shop_opts = ["ALL", *shop_codes]
        picked_shop_opt = st.segmented_control(
            "選擇分店",
            options=shop_opts,
            default=shop_codes[0],
            format_func=lambda c: "全部店一覽" if c == "ALL" else _short_shop(c, shop_labels),
            label_visibility="collapsed",
            key=f"mom-shop-{pool}",
        ) or shop_codes[0]
        focus_shop = None if picked_shop_opt == "ALL" else picked_shop_opt
    else:
        focus_shop = shop_codes[0]

    # Load this week's shifts (supports weeks crossing month boundaries like Dec 28 – Jan 3!)
    week_shifts = load_shifts(week_dates[0].isoformat(), week_dates[-1].isoformat(), pool=pool)
    month_shifts = load_month_shifts(primary_info["year"], primary_info["month"], pool=pool)
    month_stats = summarize_month_by_employee(month_shifts)

    # Mom's 2 Hero Action Buttons right above the board
    a1, a2, a3 = st.columns([1.4, 1.4, 1.6])
    if a1.button("📋 照抄上星期更表", type="primary", width="stretch", key=f"mom-copy-prev-{pool}-{monday.isoformat()}"):
        prev_mon = monday - timedelta(days=7)
        copied = copy_week(prev_mon, monday, pool=pool, month_filter=None, overwrite=False)
        if copied:
            st.toast(f"已照抄上星期 {copied} 筆班表！只需改動有變動的日子即可。")
            st.rerun()
        else:
            st.info("上星期暫未有排班資料（或這星期已全部排好）。可先在最下方點「匯入現有 Google Sheets 更表」。")

    wa_toggle_key = f"mom-wa-open-{pool}"
    if a2.button("📱 複製 WhatsApp 更表", width="stretch", key=f"mom-wa-btn-{pool}"):
        st.session_state[wa_toggle_key] = not st.session_state.get(wa_toggle_key, False)
        st.rerun()

    if not week_shifts and a3.button("📥 匯入現有更表（Google Sheets）", width="stretch", key=f"mom-quick-imp-{pool}"):
        with st.spinner("正在匯入現有更表…"):
            res = import_month_from_inbox(info, staff_df=staff_df, pool=pool)
        if res["shifts_imported"]:
            st.toast(f"已匯入 {res['people_matched']} 位同事、{res['shifts_imported']} 筆班表。")
            st.rerun()
        else:
            st.warning("找不到本月現有更表檔案。")

    # WhatsApp copy-paste drawer when toggled
    if st.session_state.get(wa_toggle_key, False):
        with st.container(border=True):
            wa_shop = focus_shop or st.selectbox(
                "選擇要發給 WhatsApp 的分店",
                shop_codes,
                format_func=lambda c: shop_labels.get(c, c),
                key=f"mom-wa-shop-{pool}",
            )
            st.caption("點右上角複製圖示即可貼到分店 WhatsApp 群組：")
            st.code(format_whatsapp_shop_week(wa_shop, week_dates, week_shifts), language="text")

    # Filter displayed staff for the board: usual staff of `focus_shop` + anyone loaned in this week
    if focus_shop:
        loaned_in = {
            r["employee_no"]
            for r in week_shifts
            if r["shop_code"] == focus_shop or r["split_shop"] == focus_shop
        }
        shown_people = [p for p in pool_people if p["home_shop"] == focus_shop or p["employee_no"] in loaned_in]
        shown_people.sort(key=lambda p: (0 if p["home_shop"] == focus_shop else 1, p["is_pt"], p["employee_no"]))
    else:
        shown_people = pool_people

    # Big, super-readable Weekly Board (with daily headcount row at the bottom!)
    st.html(
        render_mom_week_board_html(
            shown_people,
            week_dates,
            week_shifts,
            month_stats,
            pool_shop_list,
            focus_shop=focus_shop,
        )
    )

    # 3-Step Simple Editor right below the board
    _render_simple_editor(pool, week_dates, pool_people, pool_shop_list, focus_shop)

    # Quiet Admin / Payroll Sync Drawer (tucked away cleanly at bottom so Mom isn't overwhelmed!)
    more = st.expander(f"⚙️ 更多工具（匯入 Google Sheets／下載 Excel／發佈 {primary_info['key']} 給出糧系統）", on_change="rerun")
    if more.open:
        with more:
            m1, m2 = st.columns(2)
            with m1:
                st.markdown("**1. 從現有 Google Sheets 匯入**")
                st.caption(f"把目前所選月份（{info['key']}）現有更表拉進來，省去重新打一次。")
                if st.button("📥 匯入本月現有更表", key=f"mom-imp-btn-{pool}", width="stretch"):
                    res = import_month_from_inbox(info, staff_df=staff_df, pool=pool)
                    st.toast(f"已匯入 {res['people_matched']} 位同事、{res['shifts_imported']} 筆班表。" if res["shifts_imported"] else "找不到現有更表。")
                    st.rerun()

                st.markdown("**2. 下載 Excel 備份**")
                dl_shop = focus_shop or shop_codes[0]
                single_bytes = build_shop_workbook_bytes(primary_info, dl_shop, month_shifts, staff_list=all_people)
                st.download_button(
                    f"⬇️ 下載 {shop_label(dl_shop) or dl_shop}（{primary_info['key']}）.xlsx",
                    data=single_bytes,
                    file_name=f"{dl_shop}_roaster_{primary_info['year']}_{primary_info['month_token']}.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    width="stretch",
                    key=f"mom-dl-one-{pool}-{dl_shop}",
                )
                zip_buf = BytesIO()
                with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
                    for code in shop_codes:
                        zf.writestr(
                            f"{code}_roaster_{primary_info['year']}_{primary_info['month_token']}.xlsx",
                            build_shop_workbook_bytes(primary_info, code, month_shifts, staff_list=all_people),
                        )
                st.download_button(
                    f"📦 下載全部 {len(shop_codes)} 店 Excel（ZIP）",
                    data=zip_buf.getvalue(),
                    file_name=f"rosters_{pool}_{primary_info['year']}_{primary_info['month_token']}.zip",
                    mime="application/zip",
                    width="stretch",
                    key=f"mom-dl-zip-{pool}",
                )

            with m2:
                st.markdown(f"**3. 發佈 {primary_info['key']} 給系統出糧／打卡用**")
                st.caption("排好整個月份後按此按鈕，出勤紀錄與出糧就會直接讀取你排好的更表。")
                chosen = st.pills(
                    "選擇要發佈的分店",
                    options=shop_codes,
                    default=shop_codes,
                    format_func=lambda c: _short_shop(c, shop_labels),
                    selection_mode="multi",
                    key=f"mom-pub-shops-{pool}",
                )
                ok = st.checkbox("確認發佈並更新系統更表", key=f"mom-pub-ok-{pool}")
                if st.button("🚀 發佈給出糧系統", type="primary", disabled=not (ok and chosen), width="stretch", key=f"mom-pub-go-{pool}"):
                    try:
                        written = publish_to_roster_inbox(primary_info, chosen, staff_list=all_people)
                    except Exception as exc:
                        st.error(str(exc))
                    else:
                        st.success(f"已發佈 {len(written)} 份更表給系統讀取。")
