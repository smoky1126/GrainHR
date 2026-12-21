"""Roster Scheduling UI (Admin + HR) with cross-shop retail/production transfers & payroll export."""

from datetime import date, timedelta
from io import BytesIO
import zipfile

import streamlit as st

from app.access import current_role
from app.components.cards import kpi, page_header
from app.views.roster_board import render_cross_shop_week_html, render_single_shop_week_html
from payroll.roster.io import (
    active_staff_roster,
    build_shop_workbook_bytes,
    format_whatsapp_shop_week,
    import_month_from_inbox,
    publish_to_roster_inbox,
    short_shop_token,
)
from payroll.roster.store import (
    DEFAULT_SHIFT_PRESETS,
    LEAVE_CODES,
    bulk_upsert_shifts,
    copy_week,
    load_month_shifts,
    month_weeks,
    pool_shops,
    summarize_month_by_employee,
)

_POOLS = (
    ("retail", "🏪 零售部"),
    ("production", "🥖 生產部"),
    ("office", "🏢 寫字樓"),
)
_WEEKDAYS_ZH = ("一", "二", "三", "四", "五", "六", "日")


def _week_label(idx, week):
    valid = [d for d in week if d is not None]
    if not valid:
        return f"第 {idx + 1} 週"
    return f"第 {idx + 1} 週（{valid[0].month}/{valid[0].day}–{valid[-1].month}/{valid[-1].day}）"


def _week_monday(week):
    for idx, d in enumerate(week):
        if d is not None:
            return d - timedelta(days=idx)
    return date.today()


def _render_quick_editor(pool, week_dates, pool_people, pool_shop_list, *, preset_shop=None, key_prefix="cross"):
    """Fast multi-day shift & cross-shop assignment editor (zero double-booking)."""
    if not pool_people:
        st.caption("此部門目前沒有在職員工。")
        return

    valid_dates = [d for d in week_dates if d is not None]
    if not valid_dates:
        return

    by_emp = {p["employee_no"]: p for p in pool_people}
    emp_ids = [p["employee_no"] for p in pool_people]
    shop_codes = [c for c, _lbl in pool_shop_list]
    shop_labels = dict(pool_shop_list)
    presets = list(DEFAULT_SHIFT_PRESETS.get(pool, ()))

    with st.container(border=True):
        st.markdown("#### ⚡ 快速排班／跨店調配")
        st.caption("選同事 → 剔選要排的日子（可一次多選幾天）→ 選上班分店與班次 → 儲存。每人每日只存一筆，絕不會兩間店重疊撞更。")

        r1c1, r1c2 = st.columns([1.4, 1.8], vertical_alignment="bottom")
        picked_emp = r1c1.selectbox(
            "👤 選擇同事",
            emp_ids,
            format_func=lambda e: (
                f"{by_emp[e]['display_name']}（{shop_labels.get(by_emp[e]['home_shop'], short_shop_token(by_emp[e]['home_shop']))}"
                + (" · PT" if by_emp[e]["is_pt"] else "")
                + "）"
            ),
            key=f"roster-ed-emp-{key_prefix}-{pool}",
        )
        person = by_emp[picked_emp]

        date_options = [d.isoformat() for d in valid_dates]
        date_fmt = {d.isoformat(): f"週{_WEEKDAYS_ZH[d.weekday()]} {d.month}/{d.day}" for d in valid_dates}
        picked_dates = r1c2.pills(
            "📅 選擇日期（可多選）",
            options=date_options,
            default=date_options[:1],
            format_func=lambda iso: date_fmt[iso],
            selection_mode="multi",
            key=f"roster-ed-days-{key_prefix}-{pool}-{valid_dates[0].isoformat()}",
        )

        # Default target shop: preset_shop (in single-shop loan mode) or person's home shop
        default_shop = preset_shop if (preset_shop in shop_codes) else (
            person["home_shop"] if person["home_shop"] in shop_codes else (shop_codes[0] if shop_codes else "")
        )

        r2c1, r2c2, r2c3 = st.columns([1.1, 1.3, 1.2], vertical_alignment="bottom")
        if pool == "office" or len(shop_codes) <= 1:
            target_shop = default_shop
            r2c1.text_input("🏢 上班地點", value=shop_labels.get(target_shop, target_shop), disabled=True, key=f"roster-ed-shop-ro-{key_prefix}-{pool}")
        else:
            shop_key = f"roster-ed-shop-{key_prefix}-{pool}-{picked_emp}"
            target_shop = r2c1.selectbox(
                "🏪 上班分店（可直接調去他店）",
                shop_codes,
                index=shop_codes.index(default_shop) if default_shop in shop_codes else 0,
                format_func=lambda c: f"{shop_labels.get(c, c)}" + ("（主店）" if c == person["home_shop"] else " 🔄 跨店"),
                key=shop_key,
            )

        shift_mode_options = [*presets, *LEAVE_CODES, "✏️ 自訂時間", "🗑️ 清除排班"]
        chosen_shift = r2c2.selectbox(
            "⏰ 班次或假期",
            shift_mode_options,
            key=f"roster-ed-shift-{key_prefix}-{pool}",
        )
        custom_shift = ""
        if chosen_shift == "✏️ 自訂時間":
            custom_shift = r2c3.text_input("自訂時間（例如 08:30-18:00）", placeholder="HH:MM-HH:MM", key=f"roster-ed-custom-{key_prefix}-{pool}")
        else:
            note = r2c3.text_input("備註（選填，例如 補1小時）", placeholder="選填", key=f"roster-ed-note-{key_prefix}-{pool}")

        if chosen_shift == "✏️ 自訂時間":
            note = st.text_input("備註（選填）", placeholder="選填", key=f"roster-ed-note2-{key_prefix}-{pool}")

        # Optional mid-day cross-shop transfer (Retail & Production only, non-leave shifts)
        split_shop = ""
        split_end = ""
        if pool != "office" and len(shop_codes) > 1 and chosen_shift not in set(LEAVE_CODES) | {"🗑️ 清除排班"}:
            enable_split = st.toggle(
                "🔄 同日半日轉店（例如上午喺本店，下午去另一間分店做到收工）",
                key=f"roster-ed-split-on-{key_prefix}-{pool}",
            )
            if enable_split:
                other_shops = [c for c in shop_codes if c != target_shop]
                sc1, sc2 = st.columns(2)
                split_shop = sc1.selectbox(
                    "第 2 間分店",
                    other_shops,
                    format_func=lambda c: shop_labels.get(c, c),
                    key=f"roster-ed-split-shop-{key_prefix}-{pool}",
                )
                split_end = sc2.text_input(
                    "第 2 間分店下班時間（例如 21:45）",
                    placeholder="21:45",
                    key=f"roster-ed-split-end-{key_prefix}-{pool}",
                )

        if st.button("💾 儲存排班", type="primary", key=f"roster-ed-save-{key_prefix}-{pool}", width="stretch"):
            if not picked_dates:
                st.warning("請先選擇至少 1 個日期。")
                return
            if chosen_shift == "🗑️ 清除排班":
                final_shift = ""
            elif chosen_shift == "✏️ 自訂時間":
                final_shift = custom_shift.strip()
                if not final_shift:
                    st.warning("請輸入自訂班次時間（例如 08:30-18:00）。")
                    return
            else:
                final_shift = chosen_shift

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
                for iso in picked_dates
            ]
            bulk_upsert_shifts(entries)
            action_txt = "已清除" if not final_shift else f"已排 {final_shift}"
            st.toast(f"{person['display_name']}（{len(picked_dates)} 日）{action_txt}。")
            st.rerun()


def _render_publish_tab(info, pool, pool_shop_list, week_dates, month_shifts, all_people):
    """Export to payroll-ready roster_inbox, download Excel/ZIP, or copy WhatsApp schedule."""
    st.markdown("### 📤 匯出 Excel、發佈至系統與 WhatsApp 群組版")
    shop_codes = [c for c, _lbl in pool_shop_list]
    shop_labels = dict(pool_shop_list)

    # 1. WhatsApp copy-paste card
    with st.container(border=True):
        st.markdown("#### 📱 WhatsApp 群組更表（複製直接發給分店）")
        wa_shop = st.selectbox(
            "選擇分店",
            shop_codes,
            format_func=lambda c: shop_labels.get(c, c),
            key=f"roster-wa-shop-{pool}",
        )
        wa_text = format_whatsapp_shop_week(wa_shop, week_dates, month_shifts)
        st.code(wa_text or "此分店本週暫未排班。", language="text")

    # 2. Download Excel / ZIP
    with st.container(border=True):
        st.markdown("#### 📥 下載標準格式更表 Excel（100% 兼容 GrainHR 出糧與打卡）")
        dc1, dc2 = st.columns(2)
        dl_shop = dc1.selectbox(
            "單店下載",
            shop_codes,
            format_func=lambda c: shop_labels.get(c, c),
            key=f"roster-dl-shop-{pool}",
        )
        single_bytes = build_shop_workbook_bytes(info, dl_shop, month_shifts, staff_list=all_people)
        dc1.download_button(
            f"⬇️ 下載 {shop_labels.get(dl_shop, dl_shop)}（{info['key']}）.xlsx",
            data=single_bytes,
            file_name=f"{dl_shop}_roaster_{info['year']}_{info['month_token']}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            width="stretch",
            key=f"roster-dl-one-{pool}-{dl_shop}",
        )

        zip_buf = BytesIO()
        with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for code in shop_codes:
                zf.writestr(
                    f"{code}_roaster_{info['year']}_{info['month_token']}.xlsx",
                    build_shop_workbook_bytes(info, code, month_shifts, staff_list=all_people),
                )
        dc2.caption(f"打包下載此部門全部 {len(shop_codes)} 間分店更表（ZIP）：")
        dc2.download_button(
            f"📦 下載全部 {len(shop_codes)} 間分店（ZIP）",
            data=zip_buf.getvalue(),
            file_name=f"rosters_{pool}_{info['year']}_{info['month_token']}.zip",
            mime="application/zip",
            width="stretch",
            key=f"roster-dl-zip-{pool}",
        )

    # 3. Publish directly into roster_inbox so GrainHR attendance & payroll read it immediately
    with st.container(border=True):
        st.markdown("#### 🚀 一鍵發佈至系統更表資料夾（`roster_inbox`）")
        st.caption("發佈後，**今日出勤**、**出勤紀錄**、**審核** 與 **出糧** 會直接讀取你排好的新更表（無需再經 Google Sheets 匯出）。")
        chosen_shops = st.pills(
            "選擇要發佈的分店",
            options=shop_codes,
            default=shop_codes,
            format_func=lambda c: shop_labels.get(c, c),
            selection_mode="multi",
            key=f"roster-pub-shops-{pool}",
        )
        confirm = st.checkbox("確認發佈並覆蓋所選分店在本月的 `roster_inbox` 更表檔案", key=f"roster-pub-ok-{pool}")
        if st.button("🚀 立即發佈所選分店更表", type="primary", disabled=not (confirm and chosen_shops), width="stretch", key=f"roster-pub-go-{pool}"):
            try:
                written = publish_to_roster_inbox(info, chosen_shops, staff_list=all_people)
            except Exception as exc:
                st.error(str(exc))
            else:
                st.success(f"已發佈 {len(written)} 份更表至系統（{', '.join(p.name for p in written)}）。")


def page_roster():
    if current_role() not in {"admin", "hr"}:
        st.error("沒有權限。此功能只限管理員及人事部使用。")
        return

    from app.context import _context, _month_label

    info, _readonly, _draft, staff_df, _table = _context(payroll=False)
    month_lbl = _month_label(info["key"])

    page_header(
        "更表排班",
        month_lbl,
        purpose="按部門跨店排班、單店人手檢查、支援全日調店及半日轉場，一鍵發佈直通打卡與出糧。",
    )

    # Top pool + view bar
    c_pool, c_view = st.columns([1.4, 1.8], vertical_alignment="center")
    pool_keys = [k for k, _ in _POOLS]
    pool_labels = dict(_POOLS)
    if "roster-pool" not in st.session_state:
        st.session_state["roster-pool"] = "retail"
    pool = c_pool.segmented_control(
        "部門",
        options=pool_keys,
        format_func=lambda k: pool_labels[k],
        label_visibility="collapsed",
        key="roster-pool",
    ) or "retail"

    if "roster-view" not in st.session_state:
        st.session_state["roster-view"] = "cross"
    view = c_view.segmented_control(
        "視角",
        options=["cross", "shop", "publish"],
        format_func=lambda v: {
            "cross": "📅 跨店週排班（按員工）",
            "shop": "🏠 單店每日人手（按分店）",
            "publish": "📤 匯出／發佈",
        }[v],
        label_visibility="collapsed",
        key="roster-view",
    ) or "cross"

    pool_shop_list = pool_shops(pool)
    if not pool_shop_list:
        st.info("`company.toml` 尚未設定此部門的分店。")
        return

    all_people = active_staff_roster(staff_df)
    pool_people = [p for p in all_people if p["pool"] == pool]
    weeks = month_weeks(info["year"], info["month"])

    # Week selector + 1-click speed tools (Import from Google Sheets / Copy previous week)
    wk_key = f"roster-week-{info['key']}"
    if wk_key not in st.session_state or st.session_state[wk_key] >= len(weeks):
        # Default to current week if viewing current month, else week 0
        today = date.today()
        default_w = 0
        if today.year == info["year"] and today.month == info["month"]:
            for i, wk in enumerate(weeks):
                if today in wk:
                    default_w = i
                    break
        st.session_state[wk_key] = default_w

    t1, t2, t3, t4, t5 = st.columns([0.55, 1.8, 0.55, 1.15, 1.35], vertical_alignment="bottom")
    cur_w = int(st.session_state[wk_key])
    if t1.button("⬅️", disabled=cur_w <= 0, key="roster-prev-wk", width="stretch"):
        st.session_state[wk_key] = max(0, cur_w - 1)
        st.rerun()
    picked_w = t2.selectbox(
        "選擇週次",
        list(range(len(weeks))),
        index=cur_w,
        format_func=lambda i: _week_label(i, weeks[i]),
        label_visibility="collapsed",
        key=f"roster-wk-sel-{info['key']}",
    )
    if picked_w != cur_w:
        st.session_state[wk_key] = picked_w
        st.rerun()
    if t3.button("➡️", disabled=cur_w >= len(weeks) - 1, key="roster-next-wk", width="stretch"):
        st.session_state[wk_key] = min(len(weeks) - 1, cur_w + 1)
        st.rerun()

    week_dates = weeks[cur_w]
    if t4.button("📋 複製上週排班", disabled=cur_w <= 0, key=f"roster-copy-wk-{pool}", width="stretch"):
        src_mon = _week_monday(weeks[cur_w - 1])
        dst_mon = _week_monday(week_dates)
        copied = copy_week(src_mon, dst_mon, pool=pool, month_filter=(info["year"], info["month"]), overwrite=False)
        st.toast(f"已從第 {cur_w} 週複製 {copied} 筆班表至本週（保留已手動排好的格子）。" if copied else "上週沒有可複製的班表，或本週已全部排好。")
        st.rerun()

    if t5.button("📥 匯入現有 Google Sheets", key=f"roster-import-{info['key']}-{pool}", width="stretch"):
        with st.spinner("正在讀取現有更表並自動對應員工…"):
            res = import_month_from_inbox(info, staff_df=staff_df, pool=pool)
        if res["shifts_imported"]:
            msg = f"已從 {res['shops_read']} 間分店匯入 {res['people_matched']} 位同事、{res['shifts_imported']} 筆班表。"
            if res["unmatched"]:
                msg += f"（未識別：{', '.join(res['unmatched'][:5])}）"
            st.toast(msg)
            st.rerun()
        else:
            st.warning(f"在 `roster_inbox` 找不到 {month_lbl} 此部門的現有更表檔案。")

    month_shifts = load_month_shifts(info["year"], info["month"], pool=pool)
    month_stats = summarize_month_by_employee(month_shifts)

    # Compact 4-KPI strip
    scheduled_people = len({r["employee_no"] for r in month_shifts})
    loan_total = sum(v.get("loan_days", 0) for v in month_stats.values())
    ft_people = [p for p in pool_people if not p["is_pt"]]
    rest_ok = sum(1 for p in ft_people if month_stats.get(p["employee_no"], {}).get("rest_days", 0) >= 8)
    valid_week_isos = {d.isoformat() for d in week_dates if d is not None}
    week_filled = sum(1 for r in month_shifts if r["work_date"] in valid_week_isos)
    week_slots = len(pool_people) * len(valid_week_isos)

    k1, k2, k3, k4 = st.columns(4)
    with k1:
        kpi("本月已排班同事", f"{scheduled_people} / {len(pool_people)}", pool_labels[pool], "ok" if scheduled_people == len(pool_people) and pool_people else "info")
    with k2:
        kpi("本月跨店調配", f"{loan_total} 人次", "含全日支援及半日轉場", "info")
    with k3:
        kpi("全職本月休假 ≥8日", f"{rest_ok} / {len(ft_people)}", "一目了然防漏休假", "ok" if ft_people and rest_ok == len(ft_people) else "warn")
    with k4:
        kpi("本週排班進度", f"{week_filled} / {week_slots}", _week_label(cur_w, week_dates), "info")

    if view == "cross":
        # Optional filter by home shop when pool has multiple shops
        shown_people = pool_people
        if len(pool_shop_list) > 1:
            shop_opts = ["ALL"] + [c for c, _ in pool_shop_list]
            shop_lbls = {"ALL": f"全部 {len(pool_shop_list)} 間分店（{len(pool_people)} 人）", **dict(pool_shop_list)}
            picked_home = st.segmented_control(
                "按主店篩選",
                options=shop_opts,
                default="ALL",
                format_func=lambda c: shop_lbls.get(c, c),
                label_visibility="collapsed",
                key=f"roster-home-flt-{pool}",
            ) or "ALL"
            if picked_home != "ALL":
                # Show home staff + anyone loaned into picked_home during this week
                loaned_in = {
                    r["employee_no"]
                    for r in month_shifts
                    if r["work_date"] in valid_week_isos and (r["shop_code"] == picked_home or r["split_shop"] == picked_home)
                }
                shown_people = [p for p in pool_people if p["home_shop"] == picked_home or p["employee_no"] in loaned_in]

        st.html(render_cross_shop_week_html(shown_people, week_dates, month_shifts, month_stats, pool_shop_list))
        _render_quick_editor(pool, week_dates, pool_people, pool_shop_list, key_prefix="cross")

    elif view == "shop":
        shop_codes = [c for c, _ in pool_shop_list]
        shop_labels = dict(pool_shop_list)
        picked_shop = st.segmented_control(
            "選擇分店",
            options=shop_codes,
            default=shop_codes[0],
            format_func=lambda c: f"🏠 {shop_labels.get(c, c)}",
            label_visibility="collapsed",
            key=f"roster-single-shop-{pool}",
        ) or shop_codes[0]

        st.html(render_single_shop_week_html(picked_shop, week_dates, month_shifts, pool_shop_list))
        _render_quick_editor(
            pool,
            week_dates,
            pool_people,
            pool_shop_list,
            preset_shop=picked_shop,
            key_prefix=f"shop-{picked_shop}",
        )

    else:
        _render_publish_tab(info, pool, pool_shop_list, week_dates, month_shifts, all_people)
