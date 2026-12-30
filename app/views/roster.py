"""Direct inline-editable Weekly Roster Scheduler (Admin + HR).

Designed so anyone (including non-technical weekly schedulers) can edit shifts
directly inside the weekly chart with dropdown cells — auto-saves immediately,
updates daily headcount live right above the chart, zero scrolling.
"""

from datetime import date, timedelta
from io import BytesIO
import re
import zipfile

import pandas as pd
import streamlit as st

from app.access import active_manager_view_shop, allowed_shops, current_role, managed_roster_shops
from app.components.cards import page_header
from app.views.roster_ai_ui import (
    open_balances_dialog,
    open_shop_rules_dialog,
    render_roster_ai_panel,
)
from app.views.roster_board import render_headcount_strip_html, short_shop_name
from payroll.core.config import parse_month
from payroll.core.settings import shop_label
from payroll.roster.ai_scheduler import default_ai_shops, get_roster_ai_job, validate_live_week_roster
from payroll.roster.history import compute_retail_balances
from payroll.roster.image import (
    render_all_shops_overview_jpeg,
    render_all_shops_overview_pdf,
    render_monthly_leave_calendar_jpeg,
    render_monthly_leave_calendar_pdf,
    render_monthly_roster_jpeg,
    render_monthly_roster_pdf,
    render_roster_week_jpeg,
)
from payroll.roster.io import (
    active_staff_roster,
    build_blank_month_template_bytes,
    build_shop_workbook_bytes,
    format_whatsapp_shop_week,
    full_week_dates,
    import_month_from_inbox,
    infer_usual_shifts_for_shop,
    next_week_monday,
    office_default_shift_for_day,
    parse_shift_cell,
    publish_to_roster_inbox,
    short_shop_token,
)
from payroll.roster.store import (
    DEFAULT_SHIFT_PRESETS,
    bulk_upsert_shifts,
    copy_week,
    effective_shift_hours,
    holiday_cover_rules,
    is_leave_text,
    load_month_shifts,
    load_office_schedule_config,
    load_shifts,
    load_shop_rules,
    normalize_shift_text,
    parse_shift_legs,
    pool_for_shop,
    pool_shops,
    reconcile_holiday_cover,
    save_office_schedule_config,
    shift_hours,
    shift_ot_delta,
    summarize_month_by_employee,
)

_POOLS = (
    ("retail", "🏪 零售部"),
    ("production", "🥖 生產部"),
    ("office", "🏢 寫字樓"),
)
_WEEKDAYS_ZH = ("一", "二", "三", "四", "五", "六", "日")
_SIMPLE_LEAVES = ("休假", "年假", "病假", "勞工假", "生日假", "無薪假")
_TIME_RANGE_RE = re.compile(r"(\d{1,2}:\d{2}\s*-\s*\d{1,2}:\d{2})")
_HOURS_SUFFIX_RE = re.compile(r"\s*[(（]\d+(?:\.\d+)?h[)）]\s*$", re.I)


def _fmt_hrs_tag(hours):
    h = round(float(hours or 0.0), 2)
    if h <= 0:
        return ""
    return f" ({int(h)}h)" if h == int(h) else f" ({h:g}h)"


def _production_subgroups(all_prod_shops):
    """Split production locations into:
    - `shops`: retail-attached shop bakeries (codes not starting with `3F_`)
    - one separate group per central `3F_*` unit (e.g. central bread / pastry), labeled from config.
    """
    shop_bakeries = [(c, lbl) for c, lbl in all_prod_shops if not c.startswith("3F_")]
    central_units = [(c, lbl) for c, lbl in all_prod_shops if c.startswith("3F_")]
    groups = []
    if shop_bakeries:
        groups.append(("shops", f"🏪 門市餅房（{len(shop_bakeries)} 店）", shop_bakeries))
    for code, lbl in central_units:
        icon = "🧁" if "pastry" in code.lower() else "🏭"
        groups.append((code, f"{icon} {lbl}", [(code, lbl)]))
    return groups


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


def _cell_display(row, focus_shop, home_shop, multi_shop, *, rules_by_shop=None):
    """Format one stored shift row into a clean editable cell string for the weekly chart."""
    if not row or not str(row.get("shift_text") or "").strip():
        return ""
    txt = str(row["shift_text"]).strip()
    if is_leave_text(txt):
        if focus_shop and home_shop != focus_shop:
            return ""
        return txt

    shop = row.get("shop_code") or home_shop
    hrs_tag = _fmt_hrs_tag(
        effective_shift_hours(txt, shop_code=shop, split_end=row.get("split_end") or "", rules_by_shop=rules_by_shop)
    )
    legs = parse_shift_legs(row)
    if len(legs) >= 2:
        chain_full = " → ".join(
            f"{short_shop_name(ls)} {la}-{lb}" if (la and lb) else f"{short_shop_name(ls)} {la or lb}".strip()
            for ls, la, lb in legs
        )
        if focus_shop:
            if any(ls == focus_shop for ls, _, _ in legs) or home_shop == focus_shop:
                return f"{chain_full}{hrs_tag}"
            return ""
        return f"{chain_full}{hrs_tag}"

    if focus_shop:
        if shop == focus_shop:
            return f"{txt}{hrs_tag}"
        if home_shop == focus_shop:
            return f"🔄 去{short_shop_name(shop)} {txt}{hrs_tag}"
        return ""

    # All-shops overview mode (single-leg shift)
    if multi_shop and shop:
        prefix = f"🔄 {short_shop_name(shop)} " if (home_shop and shop != home_shop) else f"{short_shop_name(shop)} "
        return f"{prefix}{txt}{hrs_tag}"
    return f"{txt}{hrs_tag}"


def _parse_cell_edit(raw_value, person, pool, focus_shop, pool_shop_list):
    """Convert an edited cell string back into a shift entry dict for SQLite."""
    val = str(raw_value or "").strip().replace("：", ":").replace("－", "-")
    val = _HOURS_SUFFIX_RE.sub("", val).strip()
    val = re.sub(r"(\d{1,2}:\d{2})\s*(?:to|至|~|～|—|–)\s*(\d{1,2}:\d{2})", r"\1-\2", val, flags=re.I)
    home = person["home_shop"]
    default_shop = focus_shop or home or (pool_shop_list[0][0] if pool_shop_list else "")
    base_entry = {
        "employee_no": person["employee_no"],
        "roster_name": person["roster_name"],
        "pool": pool,
        "home_shop": home or default_shop,
        "shop_code": default_shop,
        "shift_text": "",
        "split_shop": "",
        "split_end": "",
        "note": "",
    }
    if not val:
        return base_entry

    if is_leave_text(val):
        base_entry["shift_text"] = val
        base_entry["shop_code"] = home or default_shop
        return base_entry

    shop_names = [(code, short_shop_name(code), lbl) for code, lbl in pool_shop_list]
    # Sort longest name first so substring match is unambiguous
    shop_names.sort(key=lambda item: len(item[1]), reverse=True)

    def _match_shop_prefix(text):
        cleaned_t = str(text or "").replace("🔄", "").strip()
        if cleaned_t.startswith("去"):
            cleaned_t = cleaned_t[1:].strip()
        for code, sname, full_lbl in shop_names:
            for candidate in (full_lbl, sname, short_shop_token(code)):
                if candidate and cleaned_t.startswith(candidate):
                    return code, cleaned_t[len(candidate) :].strip()
        return "", cleaned_t

    # Handle clear Leg-2 display format: '14:30-17:30 (先西環 11:15-14:30)'
    m_leg2 = re.match(
        r"^(\d{1,2}:\d{2}\s*-\s*\d{1,2}:\d{2})\s*\(先\s*(.+?)\s+(\d{1,2}:\d{2}\s*-\s*\d{1,2}:\d{2})\)$",
        val,
    )
    if m_leg2:
        leg2_range = m_leg2.group(1).replace(" ", "")
        s1_code, _ = _match_shop_prefix(m_leg2.group(2))
        leg1_range = m_leg2.group(3).replace(" ", "")
        base_entry["shop_code"] = s1_code or default_shop
        base_entry["shift_text"] = leg1_range
        base_entry["split_shop"] = default_shop
        base_entry["split_end"] = leg2_range.split("-")[1].strip()
        return base_entry

    # Handle clear 2-leg or 3-leg split display format:
    # '[西環] 11:15-14:30 → 灣仔 14:30-17:30 [→ 西環 17:30-20:45]'
    if "→" in val:
        arrow_parts = [x.strip() for x in val.split("→") if x.strip()]
        if len(arrow_parts) >= 2:
            s1_code, left_rem = _match_shop_prefix(arrow_parts[0])
            s2_code, right_rem = _match_shop_prefix(arrow_parts[1])
            m1 = _TIME_RANGE_RE.search(left_rem)
            m2 = _TIME_RANGE_RE.search(right_rem)
            if m1:
                base_entry["shop_code"] = s1_code or default_shop
                base_entry["shift_text"] = m1.group(1).replace(" ", "")
                base_entry["split_shop"] = s2_code or ""
                if m2:
                    leg2_end = m2.group(1).replace(" ", "").split("-")[1].strip()
                else:
                    end_m = re.search(r"(\d{1,2}:\d{2})", right_rem)
                    leg2_end = end_m.group(1) if end_m else ""
                if len(arrow_parts) >= 3:
                    s3_code, p3_rem = _match_shop_prefix(arrow_parts[2])
                    m3 = _TIME_RANGE_RE.search(p3_rem)
                    if m3:
                        leg3_end = m3.group(1).replace(" ", "").split("-")[1].strip()
                    else:
                        end3_m = re.search(r"(\d{1,2}:\d{2})", p3_rem)
                        leg3_end = end3_m.group(1) if end3_m else ""
                    s3_eff = s3_code or base_entry["shop_code"]
                    if leg2_end and s3_eff and leg3_end:
                        base_entry["split_end"] = f"{leg2_end}|{s3_eff}:{leg3_end}"
                    else:
                        base_entry["split_end"] = leg2_end
                else:
                    base_entry["split_end"] = leg2_end
                return base_entry

    # Detect explicit cross-shop prefix like '🔄 去荃灣 08:45-18:15' or '🔄 去荃灣' or '佐敦 08:15-17:45'
    matched_code, remainder = _match_shop_prefix(val)
    target_shop = matched_code or default_shop

    # If user picked a pure shop shortcut like '🔄 去荃灣', apply that pool's standard shift
    if not remainder:
        std_shift = (DEFAULT_SHIFT_PRESETS.get(pool) or ("08:45-18:15",))[0]
        base_entry["shop_code"] = target_shop
        base_entry["shift_text"] = std_shift
        return base_entry

    # Parse normal shift or mid-day split shift (e.g. '09:45-13:00/TW-21:45')
    stxt, scode, ssplit, send = parse_shift_cell(remainder, target_shop, pool)
    if stxt:
        base_entry["shop_code"] = scode or target_shop
        base_entry["shift_text"] = normalize_shift_text(stxt)
        base_entry["split_shop"] = ssplit
        base_entry["split_end"] = send
        return base_entry

    # Fallback: preserve typed text directly if it looks like a custom shift
    m = _TIME_RANGE_RE.search(remainder)
    base_entry["shop_code"] = target_shop
    base_entry["shift_text"] = normalize_shift_text(m.group(1).replace(" ", "")) if m else remainder
    return base_entry


def _build_dropdown_options(pool, focus_shop, pool_shop_list, existing_values, *, rules_by_shop=None):
    """Build clean 1-click dropdown choices for the weekly chart (with net daily hours shown)."""
    presets = list(DEFAULT_SHIFT_PRESETS.get(pool, ()))
    opts = [""]
    if focus_shop or len(pool_shop_list) <= 1:
        sc_for_hrs = focus_shop or (pool_shop_list[0][0] if pool_shop_list else "")
        opts.extend(
            f"{p}{_fmt_hrs_tag(effective_shift_hours(p, shop_code=sc_for_hrs, rules_by_shop=rules_by_shop))}"
            for p in presets
        )
        opts.extend(_SIMPLE_LEAVES)
        # Quick cross-shop transfer choices right inside the cell dropdown!
        if pool != "office" and len(pool_shop_list) > 1:
            std = presets[0] if presets else "08:45-18:15"
            for code, _lbl in pool_shop_list:
                if code == focus_shop:
                    continue
                std_tag = _fmt_hrs_tag(effective_shift_hours(std, shop_code=code, rules_by_shop=rules_by_shop))
                opts.append(f"🔄 去{short_shop_name(code)} {std}{std_tag}")
    else:
        # All-shops overview: include leave codes + shop-prefixed presets
        opts.extend(_SIMPLE_LEAVES)
        for code, _lbl in pool_shop_list:
            sname = short_shop_name(code)
            for p in presets[:4]:
                h_tag = _fmt_hrs_tag(effective_shift_hours(p, shop_code=code, rules_by_shop=rules_by_shop))
                opts.append(f"{sname} {p}{h_tag}")

    # Always preserve every value currently displayed in the grid so nothing gets blanked!
    seen = set(opts)
    for v in existing_values:
        if v and v not in seen:
            opts.append(v)
            seen.add(v)
    return opts


def _on_grid_change(editor_key, people_meta, day_col_to_iso, pool, focus_shop, pool_shop_list, rev_key=""):
    """Auto-save cell edits straight into SQLite as soon as the user clicks a dropdown or types a custom time."""
    state = st.session_state.get(editor_key) or {}
    edited_rows = state.get("edited_rows") or {}
    if not edited_rows:
        return

    entries = []
    for row_idx_raw, col_changes in edited_rows.items():
        row_idx = int(row_idx_raw)
        if row_idx < 0 or row_idx >= len(people_meta):
            continue
        person = people_meta[row_idx]
        for col_name, new_val in col_changes.items():
            iso = day_col_to_iso.get(col_name)
            if not iso:
                continue
            # Ignore read-only mid-day inbound mirror badge
            if str(new_val or "").startswith("⚡半日←"):
                continue
            entry = _parse_cell_edit(new_val, person, pool, focus_shop, pool_shop_list)
            entry["work_date"] = iso
            entries.append(entry)

    if entries:
        auto_notes, warn_notes = [], []
        touched_shops = {
            str(e.get("home_shop") or e.get("shop_code") or "").strip()
            for e in entries
            if str(e.get("home_shop") or e.get("shop_code") or "").strip()
        }
        cover_shops = [sc for sc in sorted(touched_shops) if holiday_cover_rules(sc)]
        if cover_shops:
            dates_iso = sorted({e["work_date"] for e in entries if e.get("work_date")})
            existing = load_shifts(dates_iso[0], dates_iso[-1], pool=pool)
            cur_by_key = {(r["employee_no"], r["work_date"]): r for r in existing}
            ref_d = date.fromisoformat(dates_iso[0])
            for sc in cover_shops:
                sc_people = [p for p in people_meta if p.get("home_shop") == sc]
                if not sc_people:
                    continue
                usual_map = infer_usual_shifts_for_shop(
                    sc, sc_people, ref_year=ref_d.year, ref_month=ref_d.month, lookback_months=2
                )
                entries, a_n, w_n = reconcile_holiday_cover(
                    sc, sc_people, cur_by_key, entries, usual_map, pool=pool
                )
                auto_notes.extend(a_n)
                warn_notes.extend(w_n)
        bulk_upsert_shifts(entries)
        # Bump widget revision so st.data_editor drops stale raw `edited_rows` text and immediately
        # renders the freshly formatted time + recalculated `(Xh)` daily hours from SQLite.
        if rev_key:
            st.session_state[rev_key] = int(st.session_state.get(rev_key) or 0) + 1
        suffix = f"（{'；'.join(auto_notes[:2])}）" if auto_notes else ""
        st.toast(f"✅ 已自動儲存（{len(entries)} 格）{suffix}")
        for wn in warn_notes[:2]:
            st.toast(f"⚠️ {wn}")


@st.dialog("➕ 調他店同事／自訂時間／半日轉店", width="large")
def _special_shift_dialog(pool, week_dates, pool_people, pool_shop_list, focus_shop):
    shop_codes = [c for c, _ in pool_shop_list]
    shop_labels = dict(pool_shop_list)
    presets = list(DEFAULT_SHIFT_PRESETS.get(pool, ()))

    # Put visiting staff from OTHER shops first when a shop is focused (primary use of this dialog!)
    if focus_shop:
        ordered = sorted(pool_people, key=lambda p: (0 if p["home_shop"] != focus_shop else 1, p["home_shop"], p["employee_no"]))
    else:
        ordered = pool_people
    by_emp = {p["employee_no"]: p for p in ordered}
    emp_ids = [p["employee_no"] for p in ordered]

    st.caption("用來拉其他分店的同事過來支援、輸入特別上班時間，或排「上午本店 → 下午轉去另一間店」。")
    c1, c2 = st.columns([1.3, 1.9], vertical_alignment="bottom")
    picked_emp = c1.selectbox(
        "👤 選擇同事",
        emp_ids,
        format_func=lambda e: (
            f"{by_emp[e]['display_name']}"
            + ("（兼職）" if by_emp[e]["is_pt"] else "")
            + f"（常駐：{short_shop_name(by_emp[e]['home_shop'])}）"
        ),
        key=f"dlg-emp-{pool}",
    )
    person = by_emp[picked_emp]

    day_isos = [d.isoformat() for d in week_dates]
    day_lbls = {d.isoformat(): f"週{_WEEKDAYS_ZH[d.weekday()]} {d.month}/{d.day}" for d in week_dates}
    picked_days = c2.pills(
        "📅 選擇日期（可多選）",
        options=day_isos,
        default=day_isos[:1],
        format_func=lambda iso: day_lbls[iso],
        selection_mode="multi",
        key=f"dlg-days-{pool}-{week_dates[0].isoformat()}",
    )

    default_shop = focus_shop if (focus_shop in shop_codes) else (person["home_shop"] if person["home_shop"] in shop_codes else shop_codes[0])
    s1, s2 = st.columns(2)
    target_shop = s1.selectbox(
        "🏪 上班分店",
        shop_codes,
        index=shop_codes.index(default_shop) if default_shop in shop_codes else 0,
        format_func=lambda c: shop_labels.get(c, c),
        key=f"dlg-shop-{pool}",
    )
    shift_text = s2.text_input(
        "⏰ 上班時間（例如 08:45-18:15 或 09:45-13:00）",
        value=presets[0] if presets else "08:45-18:15",
        key=f"dlg-time-{pool}",
    )

    split_shop = ""
    split_end = ""
    if pool != "office" and len(shop_codes) > 1:
        other = [""] + [c for c in shop_codes if c != target_shop]
        sp1, sp2 = st.columns(2)
        split_shop = sp1.selectbox(
            "🔄 下午半日轉去第 2 間分店（選填）",
            other,
            format_func=lambda c: "不轉店" if not c else shop_labels.get(c, c),
            key=f"dlg-split-shop-{pool}",
        )
        if split_shop:
            split_end = sp2.text_input("第 2 間分店結束時間（例如 17:30 或 21:45）", placeholder="17:30", key=f"dlg-split-end-{pool}")
            leg3_opts = ["", target_shop] + [c for c in shop_codes if c not in {target_shop, split_shop}]
            sp3, sp4 = st.columns(2)
            leg3_shop = sp3.selectbox(
                "🔁 第 3 段轉返原店／第 3 間分店（選填）",
                leg3_opts,
                format_func=lambda c: "無第 3 段" if not c else (f"返回 {shop_labels.get(c, c)}" if c == target_shop else shop_labels.get(c, c)),
                key=f"dlg-leg3-shop-{pool}",
            )
            if leg3_shop:
                leg3_end = sp4.text_input("第 3 段最終收工時間（例如 20:45）", placeholder="20:45", key=f"dlg-leg3-end-{pool}")
                if split_end.strip() and leg3_end.strip():
                    split_end = f"{split_end.strip()}|{leg3_shop}:{leg3_end.strip()}"

    if st.button("✅ 儲存並加入更表", type="primary", width="stretch", key=f"dlg-save-{pool}"):
        if not picked_days:
            st.warning("請選擇至少 1 個日期。")
            return
        if not shift_text.strip():
            st.warning("請輸入上班時間。")
            return
        entries = [
            {
                "employee_no": person["employee_no"],
                "work_date": iso,
                "roster_name": person["roster_name"],
                "pool": pool,
                "home_shop": person["home_shop"] or target_shop,
                "shop_code": target_shop,
                "shift_text": normalize_shift_text(shift_text.strip()),
                "split_shop": split_shop,
                "split_end": split_end.strip(),
                "note": "",
            }
            for iso in picked_days
        ]
        bulk_upsert_shifts(entries)
        st.toast(f"已安排 {person['display_name']}（{len(picked_days)} 日）。")
        st.rerun()


def page_roster():
    role = current_role()
    if role not in {"admin", "hr", "roster_manager"}:
        st.error("沒有權限。此功能只限管理員、人事部及獲授權排班經理使用。")
        return

    is_scoped_mgr = role == "roster_manager"
    mgr_shops = allowed_shops() if is_scoped_mgr else []
    if is_scoped_mgr and not mgr_shops:
        st.error("尚未為此帳戶設定可管理分店（company.toml `shops`），請聯絡管理員。")
        return

    from app.context import _context

    info, _readonly, _draft, staff_df, _table = _context(payroll=False)

    if is_scoped_mgr:
        from app.views.roster_mobile import render_scoped_manager_roster

        render_scoped_manager_roster(mgr_shops, staff_df, info)
        return

    preview_shop = active_manager_view_shop(role=role)
    if preview_shop:
        from app.views.roster_mobile import render_scoped_manager_roster

        render_scoped_manager_roster([preview_shop], staff_df, info)
        st.divider()
        if st.button(
            "返回管理員模式",
            icon=":material/arrow_back:",
            type="secondary",
            width="stretch",
            key="roster-mgr-preview-exit",
        ):
            st.session_state.pop("roster-mgr-preview-shop", None)
            try:
                st.query_params.pop("mode", None)
            except Exception:
                pass
            st.rerun()
        return

    # Default to NEXT WEEK (Mon..Sun)
    if "roster-monday" not in st.session_state:
        st.session_state["roster-monday"] = next_week_monday().isoformat()
    monday = date.fromisoformat(st.session_state["roster-monday"])
    week_dates = full_week_dates(monday)
    primary_date = week_dates[3]
    primary_info = parse_month(f"{primary_date.year:04d}-{primary_date.month:02d}")

    pool_keys = [k for k, _ in _POOLS]
    pool_labels = dict(_POOLS)

    if is_scoped_mgr:
        mgr_scope_labels = "、".join(shop_label(c) or c for c in mgr_shops)
        page_header(
            f"更表排班 · {mgr_scope_labels}",
            _week_title(monday),
            purpose="直接點表格揀全職／兼職班次或放假，選完即時自動儲存並同步出糧。",
        )
        pool = pool_for_shop(mgr_shops[0]) or "production"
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
        all_pool_shop_list = [(c, lbl) for c, lbl in pool_shops(pool) if c in set(mgr_shops)]
    else:
        page_header(
            "更表排班",
            _week_title(monday),
            purpose="直接在表格點格子揀更時間、放假或調店，改完即時自動儲存；上方即睇每日人數。",
        )
        # Row 1: Department + Week navigation
        top_l, top_r = st.columns([1.6, 1.8], vertical_alignment="center")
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

        all_pool_shop_list = pool_shops(pool)
    if not all_pool_shop_list:
        st.info("尚未設定此部門的分店。")
        return

    # Active staff for this week (staff resigning later in/after this week stay visible until their last day!)
    all_people = active_staff_roster(
        staff_df,
        ref_year=info["year"],
        ref_month=info["month"],
        lookback_months=3,
        week_start=week_dates[0],
    )
    all_pool_people = [p for p in all_people if p["pool"] == pool]

    # Separate Production cleanly into Shop Bakeries vs each central 3F unit (for both viewing & exporting!)
    prod_group = None
    group_title_short = pool_labels[pool].split(" ")[-1]
    if is_scoped_mgr:
        pool_shop_list = all_pool_shop_list
        prod_group = all_pool_shop_list[0][0]
        group_title_short = shop_label(prod_group) or prod_group
    elif pool == "production":
        subgroups = _production_subgroups(all_pool_shop_list)
        if len(subgroups) > 1:
            sub_opts = [k for k, _, _ in subgroups]
            sub_labels = {k: lbl for k, lbl, _ in subgroups}
            sub_shops = {k: lst for k, _, lst in subgroups}
            prod_group = st.segmented_control(
                "生產分區",
                options=sub_opts,
                default=sub_opts[0],
                format_func=lambda k: sub_labels[k],
                label_visibility="collapsed",
                key="mom-prod-group",
            ) or sub_opts[0]
            pool_shop_list = sub_shops[prod_group]
            group_title_short = "門市餅房" if prod_group == "shops" else (shop_label(prod_group) or prod_group)
        else:
            pool_shop_list = all_pool_shop_list
            prod_group = subgroups[0][0] if subgroups else "shops"
    else:
        pool_shop_list = all_pool_shop_list

    group_slug = f"production-{prod_group}" if (pool == "production" and prod_group) else pool
    shop_codes = [c for c, _ in pool_shop_list]
    shop_labels = dict(pool_shop_list)
    group_shop_set = set(shop_codes)

    # Row 2: Shop selector pills
    if len(shop_codes) > 1:
        shop_opts = [*shop_codes, "ALL"]
        picked_shop_opt = st.segmented_control(
            "選擇分店",
            options=shop_opts,
            default=shop_codes[0],
            format_func=lambda c: f"全部 {len(shop_codes)} 店一覽" if c == "ALL" else short_shop_name(c),
            label_visibility="collapsed",
            key=f"mom-shop-{group_slug}",
        ) or shop_codes[0]
        focus_shop = None if picked_shop_opt == "ALL" else picked_shop_opt
    else:
        focus_shop = shop_codes[0]

    # Load shifts + live rolling OT/rest balances once (shared across exports & inline editable table)
    all_week_shifts = load_shifts(week_dates[0].isoformat(), week_dates[-1].isoformat(), pool=pool)
    group_loaned = {
        r["employee_no"]
        for r in all_week_shifts
        if r.get("shop_code") in group_shop_set or r.get("split_shop") in group_shop_set
    }
    pool_people = [
        p for p in all_pool_people
        if p["home_shop"] in group_shop_set or p["employee_no"] in group_loaned
    ]
    pool_emp_set = {p["employee_no"] for p in pool_people}
    week_shifts = [
        r for r in all_week_shifts
        if r.get("shop_code") in group_shop_set
        or r.get("split_shop") in group_shop_set
        or (is_leave_text(r.get("shift_text") or "") and r.get("employee_no") in pool_emp_set)
    ]
    month_shifts = load_month_shifts(primary_info["year"], primary_info["month"], pool=pool)
    month_stats = summarize_month_by_employee(month_shifts)
    shop_rules_map = load_shop_rules(pool, shop_codes=shop_codes) if pool in {"retail", "production"} else {}
    retail_balances = (
        compute_retail_balances(pool_people, week_dates, pool=pool, staff_df=staff_df, rules_by_shop=shop_rules_map)
        if pool in {"retail", "production"}
        else {}
    )

    # Build people list for this view first so JPEG export & inline chart share the exact same rows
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

    # Row 3: Simple one-click action buttons (AI Smart Schedule for Retail & Shop Bakeries + Copy + Visiting + JPEG + Preview)
    managed_shop_set = set(managed_roster_shops())
    ai_enabled = (not is_scoped_mgr) and ((pool == "retail") or (pool == "production" and prod_group == "shops"))
    ai_panel_key = f"roster-ai-panel-open-{pool}" if pool != "retail" else "roster-ai-panel-open"
    ai_task_key = f"roster-ai-task-{pool}-{monday.isoformat()}" if pool != "retail" else f"roster-ai-task-{monday.isoformat()}"
    ai_task_id = st.session_state.get(ai_task_key)
    ai_job = get_roster_ai_job(ai_task_id) if ai_task_id else None
    if ai_enabled:
        b_ai, b1, b2, b3, b4 = st.columns([1.25, 1.15, 1.25, 1.2, 0.95])
        ai_btn_lbl = (
            "🤖 AI 排班中…"
            if (ai_job and ai_job["status"] == "running")
            else ("✅ 查看 AI 更表" if (ai_job and ai_job["status"] == "done") else "✨ AI 智能排下星期")
        )
        if b_ai.button(ai_btn_lbl, type="primary", width="stretch", key=f"mom-ai-btn-{pool}-{monday.isoformat()}"):
            st.session_state[ai_panel_key] = not st.session_state.get(ai_panel_key, False)
            st.rerun()
        copy_type = "secondary"
    elif focus_shop and focus_shop in managed_shop_set:
        b_mob, b1, b2, b3, b4 = st.columns([1.3, 1.15, 1.2, 1.15, 0.95])
        if b_mob.button("切換經理手機視角", icon=":material/smartphone:", type="primary", width="stretch", key=f"mom-mgr-preview-{focus_shop}"):
            st.session_state["roster-mgr-preview-shop"] = focus_shop
            st.query_params["mode"] = "manager"
            st.rerun()
        copy_type = "secondary"
    else:
        b1, b2, b3, b4 = st.columns([1.2, 1.35, 1.25, 1.0])
        copy_type = "primary"

    if b1.button("📋 照抄上星期更表", type=copy_type, width="stretch", key=f"mom-copy-prev-{pool}-{monday.isoformat()}"):
        prev_mon = monday - timedelta(days=7)
        copied = copy_week(prev_mon, monday, pool=pool, month_filter=None, overwrite=False)
        if copied:
            st.toast(f"已照抄上星期 {copied} 筆班表！")
            st.rerun()
        else:
            st.info("上星期暫未有排班資料（或這星期已排好）。可按最下方「更多工具 → 匯入本月現有更表」。")

    if b2.button(
        "➕ 自訂時間／特別更" if is_scoped_mgr else "➕ 調他店同事／自訂時間",
        width="stretch",
        key=f"mom-special-{group_slug}-{focus_shop or 'all'}",
    ):
        _special_shift_dialog(
            pool,
            week_dates,
            pool_people if is_scoped_mgr else all_pool_people,
            pool_shop_list if is_scoped_mgr else all_pool_shop_list,
            focus_shop,
        )

    jpeg_title = (
        f"{shop_label(focus_shop) or focus_shop} · 每週更表"
        if focus_shop
        else f"{group_title_short} · 全 {len(shop_codes)} 店每週更表總覽"
    )
    span_str = f"{week_dates[0].month}月{week_dates[0].day}日-{week_dates[-1].month}月{week_dates[-1].day}日"
    jpeg_fname = (
        f"{shop_label(focus_shop) or focus_shop}_更表_{span_str}.jpg"
        if focus_shop
        else f"{group_title_short}_全{len(shop_codes)}店總覽_更表_{span_str}.jpg"
    )

    def _make_jpeg():
        if focus_shop or len(shop_codes) <= 1:
            return render_roster_week_jpeg(
                shown_people,
                week_dates,
                week_shifts,
                focus_shop=focus_shop,
                title_override=jpeg_title,
                balances=retail_balances,
                rules_by_shop=shop_rules_map,
            )
        return render_all_shops_overview_jpeg(
            pool_people,
            week_dates,
            week_shifts,
            shop_codes,
            title_override=jpeg_title,
            balances=retail_balances,
            rules_by_shop=shop_rules_map,
        )

    pdf_title = (
        f"{group_title_short} · 全 {len(shop_codes)} 店每週更表總覽"
        if len(shop_codes) > 1
        else f"{group_title_short} · 每週更表總覽"
    )
    pdf_fname = (
        f"{group_title_short}_全{len(shop_codes)}店_一頁總表_{span_str}.pdf"
        if len(shop_codes) > 1
        else f"{group_title_short}_一頁總表_{span_str}.pdf"
    )

    def _make_pdf():
        return render_all_shops_overview_pdf(
            pool_people,
            week_dates,
            week_shifts,
            shop_codes,
            title_override=pdf_title,
            balances=retail_balances,
            rules_by_shop=shop_rules_map,
        )

    b3.download_button(
        "🖼️ 下載更表圖片 (JPEG)" if focus_shop else f"🖼️ {group_title_short}總覽圖 (JPEG)",
        data=_make_jpeg,
        file_name=jpeg_fname,
        mime="image/jpeg",
        width="stretch",
        on_click="ignore",
        key=f"mom-dl-jpg-{group_slug}-{focus_shop or 'all'}-{monday.isoformat()}",
    )

    wa_toggle_key = f"mom-wa-open-{pool}"
    if b4.button("👁️ 預覽／匯出", width="stretch", key=f"mom-wa-btn-{pool}"):
        st.session_state[wa_toggle_key] = not st.session_state.get(wa_toggle_key, False)
        st.rerun()

    if st.session_state.get(wa_toggle_key, False):
        with st.container(border=True):
            if len(shop_codes) > 1:
                x1, x2 = st.columns(2)
                x1.download_button(
                    f"📄 下載 {group_title_short}（全 {len(shop_codes)} 店）一頁總表 (PDF)",
                    data=_make_pdf,
                    file_name=pdf_fname,
                    mime="application/pdf",
                    width="stretch",
                    on_click="ignore",
                    key=f"mom-dl-pdf-{group_slug}-{monday.isoformat()}",
                )
                def _make_shop_jpegs_zip():
                    zbuf = BytesIO()
                    with zipfile.ZipFile(zbuf, "w", zipfile.ZIP_DEFLATED) as zf:
                        for sc in shop_codes:
                            loaned = {
                                r["employee_no"] for r in week_shifts
                                if r.get("shift_text") and not is_leave_text(r["shift_text"])
                                and (r.get("shop_code") == sc or r.get("split_shop") == sc)
                            }
                            sp = [p for p in pool_people if p["home_shop"] == sc or p["employee_no"] in loaned]
                            sp.sort(key=lambda p: (0 if p["home_shop"] == sc else 1, p["is_pt"], p["employee_no"]))
                            img_bytes = render_roster_week_jpeg(
                                sp,
                                week_dates,
                                week_shifts,
                                focus_shop=sc,
                                balances=retail_balances,
                                rules_by_shop=shop_rules_map,
                            )
                            zf.writestr(f"{shop_label(sc) or sc}_更表_{span_str}.jpg", img_bytes)
                    return zbuf.getvalue()
                x2.download_button(
                    f"📦 打包 {group_title_short} 各店圖片 (ZIP · 發員工群組)",
                    data=_make_shop_jpegs_zip,
                    file_name=f"{group_title_short}_各店圖片_{span_str}.zip",
                    mime="application/zip",
                    width="stretch",
                    on_click="ignore",
                    key=f"mom-dl-zipjpg-{group_slug}-{monday.isoformat()}",
                )
            else:
                st.download_button(
                    f"📄 下載 {group_title_short} 一頁總表 (PDF · 單頁審閱／列印)",
                    data=_make_pdf,
                    file_name=pdf_fname,
                    mime="application/pdf",
                    width="stretch",
                    on_click="ignore",
                    key=f"mom-dl-pdf-{group_slug}-{monday.isoformat()}",
                )
            # Full-Month Roster & HR Rest-Day Calendar Exports + Blank Monthly Template (for any focused shop!)
            if not is_scoped_mgr and pool in {"production", "retail"} and focus_shop:
                with st.container(border=True):
                    f_shop_name = shop_label(focus_shop) or focus_shop
                    m_y, m_m = primary_info["year"], primary_info["month"]
                    st.caption(f"🗓️ **{f_shop_name} · {m_y}年{m_m}月 全月更表 & HR 休假月曆**")
                    m_inc_pt = st.toggle(
                        "休假月曆包含兼職 (PT)",
                        value=False,
                        key=f"hr-cal-pt-{group_slug}-{focus_shop}",
                    )
                    if focus_shop in managed_shop_set:
                        if st.button(
                            f"切換 {f_shop_name} 經理手機視角",
                            icon=":material/smartphone:",
                            width="stretch",
                            key=f"hr-mgr-prev-{focus_shop}",
                        ):
                            st.session_state["roster-mgr-preview-shop"] = focus_shop
                            st.query_params["mode"] = "manager"
                            st.rerun()
                    m_ppl = active_staff_roster(
                        staff_df, ref_year=m_y, ref_month=m_m, lookback_months=3, week_start=date(m_y, m_m, 1)
                    )
                    m_ppl_shop = [p for p in m_ppl if p["pool"] == pool]
                    mc1, mc2, mc3, mc4 = st.columns(4)
                    mc1.download_button(
                        "📄 全月更表 (PDF)",
                        data=lambda: render_monthly_roster_pdf(m_y, m_m, focus_shop, m_ppl_shop, month_shifts),
                        file_name=f"{f_shop_name}_{m_y}年{m_m:02d}月_全月更表.pdf",
                        mime="application/pdf",
                        width="stretch",
                        on_click="ignore",
                        key=f"hr-mpdf-{focus_shop}-{m_y}-{m_m}",
                    )
                    mc2.download_button(
                        "🖼️ 全月更表 (JPEG)",
                        data=lambda: render_monthly_roster_jpeg(m_y, m_m, focus_shop, m_ppl_shop, month_shifts),
                        file_name=f"{f_shop_name}_{m_y}年{m_m:02d}月_全月更表.jpg",
                        mime="image/jpeg",
                        width="stretch",
                        on_click="ignore",
                        key=f"hr-mjpg-{focus_shop}-{m_y}-{m_m}",
                    )
                    mc3.download_button(
                        "🏖️ 休假月曆 (PDF)",
                        data=lambda: render_monthly_leave_calendar_pdf(
                            m_y, m_m, focus_shop, m_ppl_shop, month_shifts, include_pt=m_inc_pt
                        ),
                        file_name=f"{f_shop_name}_{m_y}年{m_m:02d}月_休假月曆.pdf",
                        mime="application/pdf",
                        width="stretch",
                        on_click="ignore",
                        key=f"hr-hpdf-{focus_shop}-{m_y}-{m_m}-{m_inc_pt}",
                    )
                    mc4.download_button(
                        "🖼️ 休假月曆 (JPEG)",
                        data=lambda: render_monthly_leave_calendar_jpeg(
                            m_y, m_m, focus_shop, m_ppl_shop, month_shifts, include_pt=m_inc_pt
                        ),
                        file_name=f"{f_shop_name}_{m_y}年{m_m:02d}月_休假月曆.jpg",
                        mime="image/jpeg",
                        width="stretch",
                        on_click="ignore",
                        key=f"hr-hjpg-{focus_shop}-{m_y}-{m_m}-{m_inc_pt}",
                    )
                with st.container(border=True):
                    st.caption(f"📅 **產生月度空白更表範本（Google Sheets 格式）** — 自動更新日期、標示香港公眾假期，並只載入最新在職全職及兼職同事：")
                    t_c1, t_c2, t_c3 = st.columns([1, 1, 2], vertical_alignment="bottom")
                    next_m_y = primary_date.year + (1 if primary_date.month == 12 else 0)
                    next_m_m = 1 if primary_date.month == 12 else (primary_date.month + 1)
                    tpl_y = t_c1.number_input("年份", min_value=2025, max_value=2030, value=next_m_y, step=1, key=f"tpl-y-{group_slug}")
                    tpl_m = t_c2.number_input("月份", min_value=1, max_value=12, value=next_m_m, step=1, key=f"tpl-m-{group_slug}")
                    tpl_info = parse_month(f"{int(tpl_y):04d}-{int(tpl_m):02d}")
                    tpl_fname = f"{focus_shop}_roaster_{int(tpl_y)}_{tpl_info['month_token']}.xlsx"
                    t_c3.download_button(
                        f"⬇️ 下載 {shop_label(focus_shop) or focus_shop} {int(tpl_y)}年{int(tpl_m)}月 空白範本 (.xlsx)",
                        data=lambda: build_blank_month_template_bytes(int(tpl_y), int(tpl_m), focus_shop),
                        file_name=tpl_fname,
                        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        width="stretch",
                        on_click="ignore",
                        key=f"tpl-dl-{group_slug}-{int(tpl_y)}-{int(tpl_m)}",
                    )
            st.caption("👇 高清更表圖片預覽（手機上可直接長按圖片儲存或轉發 WhatsApp）：")
            st.image(_make_jpeg(), width="stretch", alt=jpeg_title)
            wa_shop = focus_shop or st.selectbox(
                "或複製文字版給 WhatsApp（選擇分店）",
                shop_codes,
                format_func=lambda c: shop_labels.get(c, c),
                key=f"mom-wa-shop-{group_slug}",
            )
            st.code(
                format_whatsapp_shop_week(
                    wa_shop,
                    week_dates,
                    week_shifts,
                    balances=retail_balances,
                    rules_by_shop=shop_rules_map,
                ),
                language="text",
            )

    if ai_enabled and st.session_state.get(ai_panel_key, False):
        render_roster_ai_panel(week_dates, pool_people, pool_shop_list, staff_df, pool=pool, panel_key=ai_panel_key)

    # Office (11F): Automatic Mon-Fri + HK Bank Holidays schedule (only click cells to mark leave/half-day exceptions!)
    office_cfg = None
    if pool == "office":
        office_cfg = load_office_schedule_config()
        st.info(
            "寫字樓自動跟 **星期一至五固定工時、六日休假及香港銀行公眾假期**，唔使每週手動排更；"
            "出糧系統會自動讀取（未滿試用期同事嘅公眾假期扣薪亦會自動計算）。"
            "只需喺下方點格記錄 **年假／病假／無薪假／生日假／半日假** 即可。",
            title="🏢 寫字樓自動銀行假期模式",
        )
        with st.expander(f"⚙️ 設定寫字樓同事固定上班時間（預設 {office_cfg['default_shift']}）", expanded=False):
            oc1, oc2 = st.columns([2, 1], vertical_alignment="bottom")
            new_def = oc1.text_input("寫字樓預設工時", value=office_cfg["default_shift"], key="office-def-shift")
            cur_ov = dict(office_cfg.get("staff_overrides") or {})
            edited_ov = {}
            for op in pool_people:
                emp_o = op["employee_no"]
                val_o = st.text_input(
                    f"{op['display_name']}（留空則跟預設 {new_def.strip() or '09:00-18:00'}）",
                    value=cur_ov.get(emp_o, ""),
                    placeholder="例如：08:00-17:00",
                    key=f"office-ov-{emp_o}",
                )
                if val_o.strip():
                    edited_ov[emp_o] = val_o.strip()
            if oc2.button("💾 儲存固定工時", type="primary", width="stretch", key="office-save-cfg"):
                save_office_schedule_config(default_shift=new_def, staff_overrides=edited_ov)
                st.toast("✅ 已儲存寫字樓固定工時設定！")
                st.rerun()

    # Live 7-day headcount strip directly above the editable chart!
    st.html(render_headcount_strip_html(week_dates, week_shifts, focus_shop=focus_shop))

    # Live rule-compliance check (same hard/soft rules as AI scheduler — updates instantly on every edit!)
    if pool in {"retail", "production"}:
        live_val = validate_live_week_roster(
            week_shifts,
            week_dates=week_dates,
            pool_people=pool_people,
            pool=pool,
            shop_rules=shop_rules_map,
            focus_shop=focus_shop,
            staff_df=staff_df,
            balances=retail_balances,
        )
        if live_val["has_shifts"]:
            live_crit = live_val["critical"]
            live_warn = live_val["warnings"]
            other_crit = int(live_val.get("other_shop_critical_count") or 0)
            if live_crit:
                st.warning(
                    "\n".join(f"- {m}" for m in live_crit),
                    title=f"⚠️ 規則檢查：有 {len(live_crit)} 項硬性規則未滿足（可直接點擊下方表格微調）",
                )
            if live_warn:
                with st.expander(f"💡 規則軟性提醒（共 {len(live_warn)} 項，可按需要微調）", expanded=False):
                    for m in live_warn:
                        st.markdown(f"- {m}")
            if not live_crit and not live_warn and other_crit == 0:
                st.caption("✅ 本週更表已通過全部規則檢查（開門／收舖人手、連更、連返天數全部合規）。")
            elif other_crit > 0:
                st.caption(f"ℹ️ 其他分店尚有 **{other_crit}** 項硬性規則未滿足，點上方「全部店一覽」可一次過查看。")

    # Inline OT vs DAKA unreviewed discrepancy banner (Admin/HR only)
    if not is_scoped_mgr and pool in {"retail", "production"} and retail_balances:
        unrev_tot = sum(int((b or {}).get("ot_unreviewed_count") or 0) for b in retail_balances.values())
        if unrev_tot > 0:
            c_msg, c_btn = st.columns([3.5, 1.3], vertical_alignment="center")
            with c_msg:
                st.info(
                    f"有 **{unrev_tot}** 筆「更表 vs 實際 DAKA 打卡」補鐘差異待核對（已自動按打卡計算並標示）。",
                    title="⏱️ 補鐘核對提醒",
                )
            with c_btn:
                if st.button("🔎 逐日核對補鐘", width="stretch", key=f"roster-ot-audit-{pool}-{week_dates[0].isoformat()}"):
                    open_balances_dialog(week_dates, pool_people, staff_df, pool=pool)

    # Render direct inline st.data_editor

    if not shown_people:
        st.info("此分店目前沒有在職同事。可點上方「➕ 調他店同事」加入支援同事。")
    else:
        by_key = {(r["employee_no"], r["work_date"]): r for r in week_shifts}
        day_cols = [f"週{_WEEKDAYS_ZH[d.weekday()]} {d.month}/{d.day}" for d in week_dates]
        day_col_to_iso = {col: d.isoformat() for col, d in zip(day_cols, week_dates)}
        multi_shop = len(pool_shop_list) > 1

        records = []
        existing_vals = []
        for person in shown_people:
            emp = person["employee_no"]
            home = person["home_shop"]
            tag_bits = []
            if person["is_pt"]:
                tag_bits.append("兼職")
            if person.get("leave_date"):
                try:
                    ld = date.fromisoformat(person["leave_date"])
                    tag_bits.append(f"{ld.month}/{ld.day}離職")
                except ValueError:
                    pass
            if focus_shop and home and home != focus_shop:
                tag_bits.append(f"原{short_shop_name(home)}")
            elif not focus_shop and home and multi_shop:
                tag_bits.append(short_shop_name(home))
            name_cell = f"{person['display_name']}" + (f" [{'·'.join(tag_bits)}]" if tag_bits else "")

            wk_hrs = 0.0
            wk_rest = 0
            wk_ot_delta = 0.0
            ledger_by_iso = {}
            if not is_scoped_mgr and emp in retail_balances:
                for ld_row in (retail_balances[emp].get("ot_ledger_days") or []):
                    if ld_row.get("in_current_week") and ld_row.get("status") in {"confirmed", "daka_adjusted"}:
                        ledger_by_iso[ld_row["date"]] = float(ld_row.get("effective_delta") or 0.0)
            row_dict = {"同事": name_cell}
            for col_name, d in zip(day_cols, week_dates):
                d_iso = d.isoformat()
                srow = by_key.get((emp, d_iso))
                if pool == "office" and (not srow or not str(srow.get("shift_text") or "").strip()):
                    auto_txt = office_default_shift_for_day(emp, d, office_cfg=office_cfg)
                    srow = {"shop_code": home, "shift_text": auto_txt, "split_shop": "", "split_end": ""}
                cell = _cell_display(srow, focus_shop, home, multi_shop, rules_by_shop=shop_rules_map)
                row_dict[col_name] = cell
                if cell:
                    existing_vals.append(cell)
                if srow and srow.get("shift_text"):
                    if is_leave_text(srow["shift_text"]):
                        if "休假" in srow["shift_text"]:
                            wk_rest += 1
                    else:
                        if (not focus_shop) or (home == focus_shop) or srow.get("shop_code") == focus_shop:
                            wk_hrs = round(
                                wk_hrs
                                + effective_shift_hours(
                                    srow["shift_text"],
                                    shop_code=srow.get("shop_code") or home,
                                    split_end=srow.get("split_end") or "",
                                    rules_by_shop=shop_rules_map,
                                ),
                                2,
                            )
                        if not person["is_pt"] and pool in {"retail", "production"}:
                            if d_iso in ledger_by_iso:
                                day_ot = ledger_by_iso[d_iso]
                            else:
                                day_ot = shift_ot_delta(
                                    srow["shift_text"],
                                    shop_code=srow.get("shop_code") or "",
                                    split_end=srow.get("split_end") or "",
                                    rules_by_shop=shop_rules_map,
                                )
                            wk_ot_delta = round(wk_ot_delta + day_ot, 2)

            # 3 separate summary columns for Admin/HR; scoped managers see 本週時數 only (no private HR balances)
            row_dict["本週時數"] = f"{int(wk_hrs)}h" if wk_hrs == int(wk_hrs) else f"{wk_hrs:g}h"
            if not is_scoped_mgr:
                if person["is_pt"]:
                    row_dict["累計補鐘"] = "—"
                    row_dict["剩餘休假"] = "—"
                elif pool in {"retail", "production"} and emp in retail_balances and retail_balances[emp].get("rest_remaining") is not None:
                    b = retail_balances[emp]
                    rem = round(float(b["rest_remaining"]) - wk_rest, 1)
                    ot_b = round(float(b.get("ot_balance") or 0.0) * 4) / 4.0
                    ot_a = round((ot_b + wk_ot_delta) * 4) / 4.0
                    if abs(ot_a - ot_b) >= 0.05:
                        row_dict["累計補鐘"] = f"{ot_b:+g} -> {ot_a:+g}h"
                    elif abs(ot_a) >= 0.05:
                        row_dict["累計補鐘"] = f"{ot_a:+g}h"
                    else:
                        row_dict["累計補鐘"] = "0h"
                    row_dict["剩餘休假"] = f"{int(rem)}日" if rem == int(rem) else f"{rem:g}日"
                else:
                    st_info = month_stats.get(emp, {})
                    rest_days = st_info.get("rest_days", 0)
                    row_dict["累計補鐘"] = "—"
                    row_dict["剩餘休假"] = f"已休{rest_days}日"
            records.append(row_dict)

        grid_df = pd.DataFrame(records)
        dropdown_opts = _build_dropdown_options(pool, focus_shop, pool_shop_list, existing_vals, rules_by_shop=shop_rules_map)

        with st.container(horizontal=True, horizontal_alignment="distribute", vertical_alignment="center"):
            free_type = st.toggle(
                "✏️ 自由輸入自訂時間",
                value=False,
                key=f"roster-free-type-{group_slug}",
            )
            if free_type:
                st.caption("⌨️ 雙擊任何一格直接輸入時間（例如 `9:15-13:45`、`去佐敦 9:15-13:45`、`休假`），按 Enter 即自動儲存。")
            else:
                st.caption("💡 點擊表格選常用班次／放假／調店；要輸入特別時間請開左邊「✏️ 自由輸入自訂時間」。")

        col_cfg = {
            "同事": st.column_config.TextColumn("同事", pinned=True, width="medium"),
            "本週時數": st.column_config.TextColumn("本週時數", width="small"),
        }
        disabled_cols = ["同事", "本週時數"]
        if not is_scoped_mgr:
            col_cfg["累計補鐘"] = st.column_config.TextColumn("累計補鐘", width="small")
            col_cfg["剩餘休假"] = st.column_config.TextColumn("剩餘休假", width="small")
            disabled_cols.extend(["累計補鐘", "剩餘休假"])
        for col_name in day_cols:
            if free_type:
                col_cfg[col_name] = st.column_config.TextColumn(col_name, width="medium")
            else:
                col_cfg[col_name] = st.column_config.SelectboxColumn(
                    col_name,
                    options=dropdown_opts,
                    width="medium",
                )

        mode_tag = "text" if free_type else "drop"
        rev_key = f"roster-grid-rev-{group_slug}-{focus_shop or 'all'}-{monday.isoformat()}-{mode_tag}"
        rev_num = int(st.session_state.get(rev_key) or 0)
        editor_key = f"roster-grid-{group_slug}-{focus_shop or 'all'}-{monday.isoformat()}-{mode_tag}-v{rev_num}"
        st.data_editor(
            grid_df,
            key=editor_key,
            hide_index=True,
            num_rows="fixed",
            disabled=disabled_cols,
            column_config=col_cfg,
            width="stretch",
            height=min(680, 44 + len(records) * 38),
            on_change=_on_grid_change,
            args=(editor_key, shown_people, day_col_to_iso, pool, focus_shop, pool_shop_list, rev_key),
            alt=f"{pool_labels[pool]} 每週排班表",
        )

    # Quiet Admin / Payroll Sync Drawer at the bottom (hidden from scoped shop/3F managers)
    if is_scoped_mgr:
        return
    more = st.expander(f"⚙️ 更多工具（AI 排班規矩／待補鐘結餘／匯入 Google Sheets／下載 Excel／發佈 {primary_info['key']}）", on_change="rerun")
    if more.open:
        with more:
            if pool in {"retail", "production"}:
                ai_shop_subset = (
                    [(c, lbl) for c, lbl in pool_shop_list if c in set(default_ai_shops("production"))]
                    if pool == "production"
                    else pool_shop_list
                )
                ai_ppl_subset = (
                    [p for p in pool_people if p["home_shop"] in {c for c, _ in ai_shop_subset}]
                    if pool == "production"
                    else pool_people
                )
                ai_t1, ai_t2 = st.columns(2)
                if ai_t1.button(
                    f"⚙️ 編輯 {len(ai_shop_subset)} 店排班規矩（Base Rules）",
                    width="stretch",
                    key=f"mom-edit-rules-{pool}",
                ):
                    open_shop_rules_dialog(pool, ai_shop_subset)
                if ai_t2.button(
                    "⏱️ 查看待補鐘結餘 & 剩餘休假",
                    width="stretch",
                    key=f"mom-view-balances-{pool}",
                ):
                    open_balances_dialog(week_dates, ai_ppl_subset, staff_df, pool=pool)
                st.divider()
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
                if len(shop_codes) > 1:
                    zip_buf = BytesIO()
                    with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
                        for code in shop_codes:
                            zf.writestr(
                                f"{code}_roaster_{primary_info['year']}_{primary_info['month_token']}.xlsx",
                                build_shop_workbook_bytes(primary_info, code, month_shifts, staff_list=all_people),
                            )
                    st.download_button(
                        f"📦 下載 {group_title_short}（全部 {len(shop_codes)} 店）Excel（ZIP）",
                        data=zip_buf.getvalue(),
                        file_name=f"rosters_{group_slug}_{primary_info['year']}_{primary_info['month_token']}.zip",
                        mime="application/zip",
                        width="stretch",
                        key=f"mom-dl-zip-{group_slug}",
                    )

                    def _make_all_jpegs_zip():
                        jbuf = BytesIO()
                        with zipfile.ZipFile(jbuf, "w", zipfile.ZIP_DEFLATED) as zf:
                            for code in shop_codes:
                                loaned = {
                                    r["employee_no"]
                                    for r in week_shifts
                                    if r["shop_code"] == code or r["split_shop"] == code
                                }
                                shop_ppl = [p for p in pool_people if p["home_shop"] == code or p["employee_no"] in loaned]
                                shop_ppl.sort(key=lambda p: (0 if p["home_shop"] == code else 1, p["is_pt"], p["employee_no"]))
                                jpg = render_roster_week_jpeg(
                                    shop_ppl,
                                    week_dates,
                                    week_shifts,
                                    focus_shop=code,
                                    balances=retail_balances,
                                    rules_by_shop=shop_rules_map,
                                )
                                zf.writestr(
                                    f"{shop_label(code) or code}_更表_{week_dates[0].month}月{week_dates[0].day}日.jpg",
                                    jpg,
                                )
                        return jbuf.getvalue()

                    st.download_button(
                        f"🖼️ 打包下載 {group_title_short}（{len(shop_codes)} 店）更表圖片（JPEG ZIP）",
                        data=_make_all_jpegs_zip,
                        file_name=f"roster_images_{group_slug}_{week_dates[0].isoformat()}.zip",
                        mime="application/zip",
                        width="stretch",
                        on_click="ignore",
                        key=f"mom-dl-jpg-zip-{group_slug}-{monday.isoformat()}",
                    )

            with m2:
                st.markdown(f"**3. 發佈 {primary_info['key']} 給系統出糧／打卡用**")
                st.caption("排好整個月份後按此按鈕，出勤紀錄與出糧就會直接讀取你排好的更表。")
                chosen = st.pills(
                    "選擇要發佈的分店",
                    options=shop_codes,
                    default=shop_codes,
                    format_func=lambda c: short_shop_name(c),
                    selection_mode="multi",
                    key=f"mom-pub-shops-{group_slug}",
                )
                ok = st.checkbox("確認發佈並更新系統更表", key=f"mom-pub-ok-{group_slug}")
                if st.button("🚀 發佈給出糧系統", type="primary", disabled=not (ok and chosen), width="stretch", key=f"mom-pub-go-{group_slug}"):
                    try:
                        written = publish_to_roster_inbox(primary_info, chosen, staff_list=all_people)
                    except Exception as exc:
                        st.error(str(exc))
                    else:
                        st.success(f"已發佈 {len(written)} 份更表給系統讀取。")
