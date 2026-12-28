"""Whole-month, phone-first scoped manager scheduling workspace (v1.18.0).

Designed specifically for workshop / production managers on an iPhone:
- Whole-month scheduling (no tedious week-by-week flipping).
- FT staff default to working their fixed shift all month -> simply tap holiday dates on a 1-month calendar!
- PT staff start blank (Option A) -> simply tap the dates they reported they can work!
- Classic Google-Sheet-style whole-month stacked weekly table (`📊 全月總表`) 1 tap away.
- iPhone-friendly JPEG-only picture exports (long-press straight to Camera Roll — zero PDF/Excel clutter).
"""

import calendar
from datetime import date, timedelta

import pandas as pd
import streamlit as st

from payroll.core.holidays import GENERAL, STATUTORY
from payroll.core.settings import shop_label
from payroll.roster.image import (
    render_monthly_leave_calendar_jpeg,
    render_monthly_roster_jpeg,
    render_roster_week_jpeg,
    summarize_month_roster,
)
from payroll.roster.io import (
    active_staff_roster,
    full_week_dates,
    infer_usual_shifts_for_shop,
)
from payroll.roster.store import (
    DEFAULT_SHIFT_PRESETS,
    bulk_upsert_shifts,
    is_leave_text,
    load_month_shifts,
    load_shifts,
    month_weeks,
    normalize_shift_text,
    pool_for_shop,
    save_staff_default_shifts,
    shift_hours,
)

_WEEKDAYS_ZH = ("一", "二", "三", "四", "五", "六", "日")
_ALL_LEAVES = ("休假", "年假", "病假", "勞工假", "生日假", "無薪假")
_TIME_SLOTS_15M = tuple(f"{h:02d}:{m:02d}" for h in range(4, 24) for m in (0, 15, 30, 45))
_FIXED_PH_SHORT = {
    (1, 1): "元旦",
    (5, 1): "勞動節",
    (7, 1): "回歸",
    (10, 1): "國慶",
    (12, 25): "聖誕",
    (12, 26): "節禮日",
}
_LEAVE_SHORT = {
    "休假": "休",
    "年假": "年",
    "病假": "病",
    "勞工假": "勞",
    "生日假": "生",
    "無薪假": "無",
}


def _ph_label(d):
    if d is None:
        return ""
    if d in STATUTORY.get(d.year, ()) or d in GENERAL.get(d.year, ()):
        return _FIXED_PH_SHORT.get((d.month, d.day), "紅日")
    return ""


def _parse_iso(val):
    s = str(val or "").strip()[:10]
    if len(s) != 10:
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def _is_employed_on(person, d):
    join_dt = _parse_iso(person.get("join_date"))
    if join_dt is not None and d < join_dt:
        return False
    leave_dt = _parse_iso(person.get("leave_date"))
    if leave_dt is not None and d > leave_dt:
        return False
    return True


def _shift_sort_key(shift_text):
    txt = str(shift_text or "").strip()
    if ":" in txt and "-" in txt:
        part = txt.split("-", 1)[0].strip()
        try:
            hh, mm = part.split(":")
            return (0, int(hh) * 60 + int(mm), txt)
        except ValueError:
            pass
    return (1, 9999, txt)


def _shop_presets(pool, usual_map):
    seen = set()
    items = []
    for val in list((usual_map or {}).values()) + list(DEFAULT_SHIFT_PRESETS.get(pool, ())):
        norm = normalize_shift_text(val)
        if norm and ":" in norm and norm not in seen:
            seen.add(norm)
            items.append(norm)
    items.sort(key=_shift_sort_key)
    return items


def _person_usual_shift(person, usual_map, pool):
    emp = person["employee_no"]
    if emp in usual_map and usual_map[emp]:
        return usual_map[emp]
    if person.get("is_pt"):
        return "08:30-17:00" if pool == "production" else "12:00-17:45"
    return "07:00-16:30" if pool == "production" else "08:45-18:15"


def _default_schedule_ym(today=None):
    ref = today or date.today()
    # Late in the month (20th+): default straight to next month for monthly planning
    if ref.day >= 20:
        return (ref.year + 1, 1) if ref.month == 12 else (ref.year, ref.month + 1)
    return (ref.year, ref.month)


def _month_shift_ym(year, month, delta):
    total = year * 12 + (month - 1) + delta
    return total // 12, (total % 12) + 1


def _make_shift_entry(person, work_date, shop_code, pool, shift_text):
    return {
        "employee_no": person["employee_no"],
        "work_date": work_date.isoformat() if isinstance(work_date, date) else str(work_date)[:10],
        "roster_name": person["roster_name"],
        "pool": pool,
        "home_shop": person.get("home_shop") or shop_code,
        "shop_code": shop_code,
        "shift_text": str(shift_text or "").strip(),
        "split_shop": "",
        "split_end": "",
        "note": "",
    }


def _load_shop_people_for_month(staff_df, shop_code, pool, year, month, shifts_in_month):
    """Active home + visiting staff for `(year, month)` at `shop_code`, strictly respecting `leave_date`."""
    first_day = date(int(year), int(month), 1)
    last_day = date(int(year), int(month), calendar.monthrange(int(year), int(month))[1])
    all_people = active_staff_roster(
        staff_df,
        ref_year=year,
        ref_month=month,
        lookback_months=3,
        week_start=first_day,
    )
    visiting = {
        str(r.get("employee_no") or "").strip()
        for r in (shifts_in_month or [])
        if str(r.get("shift_text") or "").strip()
        and not is_leave_text(r.get("shift_text") or "")
        and (r.get("shop_code") == shop_code or r.get("split_shop") == shop_code)
    }
    selected = []
    for p in all_people:
        if p.get("pool") != pool:
            continue
        join_dt = _parse_iso(p.get("join_date"))
        if join_dt is not None and join_dt > last_day:
            continue
        if p.get("home_shop") == shop_code or p["employee_no"] in visiting:
            selected.append(p)
    selected.sort(
        key=lambda p: (
            0 if p.get("home_shop") == shop_code else 1,
            bool(p.get("is_pt")),
            str(p.get("employee_no") or ""),
        )
    )
    return selected


def _filter_shop_shifts(shifts, shop_code, shop_emp_set):
    return [
        r
        for r in (shifts or [])
        if r.get("shop_code") == shop_code
        or r.get("split_shop") == shop_code
        or (is_leave_text(r.get("shift_text") or "") and r.get("employee_no") in shop_emp_set)
    ]


def _count_blank_ft_days(year, month, shop_people, by_key):
    """Count employed days across FT staff in `(year, month)` that are still blank in `roster.db`."""
    last_day = calendar.monthrange(year, month)[1]
    blanks = 0
    for p in shop_people:
        if p.get("is_pt"):
            continue
        emp = p["employee_no"]
        for day_num in range(1, last_day + 1):
            d = date(year, month, day_num)
            if not _is_employed_on(p, d):
                continue
            r = by_key.get((emp, d.isoformat()))
            if not r or not str(r.get("shift_text") or "").strip():
                blanks += 1
    return blanks


def _prefill_ft_month(year, month, shop_code, pool, shop_people, by_key, usual_map, *, only_emp=None):
    """Fill blank employed days in `(year, month)` for FT staff with their fixed working shift."""
    last_day = calendar.monthrange(year, month)[1]
    entries = []
    for p in shop_people:
        if p.get("is_pt"):
            continue
        emp = p["employee_no"]
        if only_emp and emp != only_emp:
            continue
        my_s = _person_usual_shift(p, usual_map, pool)
        for day_num in range(1, last_day + 1):
            d = date(year, month, day_num)
            if not _is_employed_on(p, d):
                continue
            r = by_key.get((emp, d.isoformat()))
            if r and str(r.get("shift_text") or "").strip():
                continue
            entries.append(_make_shift_entry(p, d, shop_code, pool, my_s))
    return bulk_upsert_shifts(entries) if entries else 0


def _leave_short_tag(txt):
    for k, short in _LEAVE_SHORT.items():
        if k in txt:
            return short
    return "假"


def _render_fixed_shifts_settings(shop_code, pool, cal_y, cal_m, shop_people, usual_map, presets):
    """Collapsible per-staff fixed default working shift editor (persisted across future months)."""
    exp = st.expander("⚙️ 查看／修改每人固定返工時間（儲存後每月自動套用）", on_change="rerun")
    if not exp.open:
        return
    with exp:
        st.caption("全職預設全月按此時間上班（點假即休）；兼職點選返工日子時自動填入此時間。")
        new_map = {}
        for p in shop_people:
            emp = p["employee_no"]
            cur = _person_usual_shift(p, usual_map, pool)
            opts = [cur] + [x for x in presets if x != cur]
            kind = "兼職" if p.get("is_pt") else "全職"
            c_nm, c_sel = st.columns([1.2, 1.4], vertical_alignment="center", wrap=False)
            c_nm.markdown(f"**{p['display_name']}** · :gray[{kind}]")
            picked = c_sel.selectbox(
                f"固定更 {emp}",
                options=opts,
                index=0,
                label_visibility="collapsed",
                key=f"mob-defshift-{shop_code}-{emp}",
            )
            new_map[emp] = picked
        if st.button("💾 儲存各人固定時間", type="primary", width="stretch", key=f"mob-save-defshifts-{shop_code}"):
            save_staff_default_shifts(shop_code, new_map)
            st.toast("✅ 已儲存固定上班時間，之後每個月會自動沿用！")
            st.rerun()


def _render_month_tap_calendar_mode(shop_code, pool, cal_y, cal_m, shop_people, by_key, usual_map, presets):
    """Mode A (Default on iPhone): Whole-month 31-day Mon-Sun tap calendar.
    - FT: assumes working fixed shift every day -> tap dates to toggle holidays!
    - PT (Option A): starts blank -> tap dates they reported available to toggle working!
    """
    if not shop_people:
        st.info("本月暫無在職同事。")
        return

    last_day = calendar.monthrange(cal_y, cal_m)[1]
    emp_ids = [p["employee_no"] for p in shop_people]
    by_emp = {p["employee_no"]: p for p in shop_people}

    def _person_month_summary(emp):
        p = by_emp[emp]
        w_n = off_n = blank_n = 0
        for day_num in range(1, last_day + 1):
            d = date(cal_y, cal_m, day_num)
            if not _is_employed_on(p, d):
                continue
            r = by_key.get((emp, d.isoformat()))
            txt = str((r or {}).get("shift_text") or "").strip()
            if not txt:
                blank_n += 1
            elif is_leave_text(txt):
                off_n += 1
            else:
                w_n += 1
        return w_n, off_n, blank_n

    def _staff_label(emp):
        p = by_emp[emp]
        my_s = _person_usual_shift(p, usual_map, pool)
        w_n, off_n, blank_n = _person_month_summary(emp)
        if p.get("is_pt"):
            icon = "✅" if w_n > 0 else "🟡"
            stat = f"返{w_n}日" if w_n > 0 else "未點返工"
            return f"{icon} {p['display_name']}（兼職 · {my_s} · {stat}）"
        eff_work = w_n + blank_n
        icon = "✅" if off_n > 0 else "🟢"
        stat = f"休{off_n}·返{eff_work}" if off_n > 0 else "預設全月返工"
        return f"{icon} {p['display_name']}（全職 · {my_s} · {stat}）"

    sel_key = f"mob-cal-emp-{shop_code}"
    if st.session_state.get(sel_key) not in emp_ids:
        st.session_state[sel_key] = emp_ids[0]

    picked_emp = st.selectbox(
        "選擇同事",
        options=emp_ids,
        format_func=_staff_label,
        label_visibility="collapsed",
        key=sel_key,
    )
    idx_cur = emp_ids.index(picked_emp)
    nav_l, nav_r = st.columns(2, wrap=False)
    if nav_l.button("◀ 上一位", disabled=idx_cur == 0, width="stretch", key=f"mob-mprev-emp-{shop_code}"):
        st.session_state[sel_key] = emp_ids[idx_cur - 1]
        st.rerun()
    if nav_r.button("下一位 ▶", disabled=idx_cur >= len(emp_ids) - 1, width="stretch", key=f"mob-mnext-emp-{shop_code}"):
        st.session_state[sel_key] = emp_ids[idx_cur + 1]
        st.rerun()

    person = by_emp[picked_emp]
    is_pt = bool(person.get("is_pt"))
    my_shift = _person_usual_shift(person, usual_map, pool)

    # Brush selector (what tapping a date does!)
    if is_pt:
        brush_opts = ["work", "休假", "custom"]
        brush_lbls = {"work": f"✅ 點選返工（{my_shift}）", "休假": "休假", "custom": "🕒 改特別時間"}
        brush_key = f"mob-brush-pt-{shop_code}"
        default_brush = "work"
    else:
        brush_opts = ["休假", "年假", "病假", "勞工假", "custom"]
        brush_lbls = {"休假": "🏖️ 休假", "年假": "年假", "病假": "病假", "勞工假": "勞工假", "custom": "🕒 改時間"}
        brush_key = f"mob-brush-ft-{shop_code}"
        default_brush = "休假"

    brush = st.segmented_control(
        "點選日期動作",
        options=brush_opts,
        default=default_brush,
        format_func=lambda k: brush_lbls[k],
        label_visibility="collapsed",
        width="stretch",
        key=brush_key,
    ) or default_brush

    custom_shift_val = my_shift
    if brush == "custom":
        with st.container(border=True):
            c_opts = [p for p in presets] + ["生日假", "無薪假", "__pick__"]
            picked_c = st.selectbox(
                "選擇要套用的班次或假期（選好後直接點下面日期）",
                options=c_opts,
                format_func=lambda v: "🕒 自訂開始／結束時間" if v == "__pick__" else v,
                key=f"mob-custom-pick-{shop_code}-{picked_emp}",
            )
            if picked_c == "__pick__":
                t1, t2 = st.columns(2, wrap=False)
                s_t = t1.selectbox("開始", _TIME_SLOTS_15M, index=_TIME_SLOTS_15M.index("07:00"), key=f"mob-ct-s-{picked_emp}")
                e_t = t2.selectbox("結束", _TIME_SLOTS_15M, index=_TIME_SLOTS_15M.index("16:30"), key=f"mob-ct-e-{picked_emp}")
                custom_shift_val = f"{s_t}-{e_t}"
            else:
                custom_shift_val = picked_c

    if is_pt:
        st.caption(f"👆 **直接點選 {person['display_name']} 報返工嘅日子**（亮色 = 返 `{my_shift}`，再點一下取消；紅字 = 公眾假期）")
    else:
        st.caption(f"👆 **預設全月每日返 `{my_shift}` — 直接點選放假日子即可**（亮色 = 放假，再點一下變返開工；紅字 = 公眾假期）")

    # 7-column Mon-Sun Weekday Header
    hdr_cols = st.columns(7, gap="small", wrap=False)
    for i, wd in enumerate(_WEEKDAYS_ZH):
        lbl = f":red[**{wd}**]" if i == 6 else (f":orange[**{wd}**]" if i == 5 else f"**{wd}**")
        with hdr_cols[i].container(horizontal_alignment="center"):
            st.markdown(lbl)

    # Full-Month 4-5 Week Tap Calendar Grid!
    weeks = month_weeks(cal_y, cal_m)
    for w_idx, week in enumerate(weeks):
        cols = st.columns(7, gap="small", wrap=False)
        for d_idx, d in enumerate(week[:7]):
            col = cols[d_idx]
            if d is None:
                col.empty()
                continue
            iso = d.isoformat()
            ph = _ph_label(d)
            day_str = f":red[{d.day}]" if (ph or d.weekday() == 6) else f"{d.day}"
            if not _is_employed_on(person, d):
                col.button(f"{d.day}  \n離", disabled=True, width="stretch", key=f"mob-calbtn-{picked_emp}-{iso}")
                continue

            srow = by_key.get((picked_emp, iso))
            cur_txt = normalize_shift_text((srow or {}).get("shift_text") or "")

            if is_pt:
                if cur_txt and not is_leave_text(cur_txt):
                    tag = "返" if cur_txt == my_shift else cur_txt.split("-")[0]
                    btn_lbl = f"{d.day}  \n{tag}"
                    btn_type = "primary"
                elif cur_txt and is_leave_text(cur_txt):
                    btn_lbl = f"{day_str}  \n{_leave_short_tag(cur_txt)}"
                    btn_type = "secondary"
                else:
                    btn_lbl = f"{day_str}  \n—"
                    btn_type = "secondary"
            else:
                # FT: blank or working = working (subtle secondary); holiday = highlighted primary!
                if cur_txt and is_leave_text(cur_txt):
                    btn_lbl = f"{d.day}  \n{_leave_short_tag(cur_txt)}"
                    btn_type = "primary"
                elif cur_txt and cur_txt != my_shift:
                    btn_lbl = f"{day_str}  \n{cur_txt.split('-')[0]}"
                    btn_type = "secondary"
                else:
                    btn_lbl = f"{day_str}  \n✓"
                    btn_type = "secondary"

            help_txt = f"{d.month}/{d.day}（週{_WEEKDAYS_ZH[d.weekday()]}）" + (f" {ph}" if ph else "") + f" · 目前：{cur_txt or ('預設 ' + my_shift if not is_pt else '唔返')}"
            if col.button(btn_lbl, type=btn_type, width="stretch", help=help_txt, key=f"mob-calbtn-{picked_emp}-{iso}"):
                entries = []
                if is_pt:
                    if brush == "work":
                        new_val = "" if (cur_txt and not is_leave_text(cur_txt)) else my_shift
                    elif brush == "custom":
                        new_val = "" if cur_txt == custom_shift_val else custom_shift_val
                    else:
                        new_val = "" if cur_txt == brush else brush
                    entries.append(_make_shift_entry(person, d, shop_code, pool, new_val))
                    bulk_upsert_shifts(entries)
                    st.toast(f"✅ {person['display_name']} {d.month}/{d.day} → {new_val or '唔返'}")
                else:
                    # Auto-materialize any remaining blank FT days for this person on first tap!
                    for dn in range(1, last_day + 1):
                        dd = date(cal_y, cal_m, dn)
                        if dd == d or not _is_employed_on(person, dd):
                            continue
                        ex = by_key.get((picked_emp, dd.isoformat()))
                        if not ex or not str(ex.get("shift_text") or "").strip():
                            entries.append(_make_shift_entry(person, dd, shop_code, pool, my_shift))
                    if brush == "custom":
                        new_val = my_shift if cur_txt == custom_shift_val else custom_shift_val
                    else:
                        # Toggle selected holiday <-> fixed working shift
                        new_val = my_shift if cur_txt == brush else brush
                    entries.append(_make_shift_entry(person, d, shop_code, pool, new_val))
                    bulk_upsert_shifts(entries)
                    st.toast(f"✅ {person['display_name']} {d.month}/{d.day} → {new_val}")
                st.rerun()

    # Compact Month Summary & Reset Bar under the calendar
    w_n, off_n, blank_n = _person_month_summary(picked_emp)
    hrs_tot = 0.0
    for day_num in range(1, last_day + 1):
        d = date(cal_y, cal_m, day_num)
        if not _is_employed_on(person, d):
            continue
        r = by_key.get((picked_emp, d.isoformat()))
        txt = str((r or {}).get("shift_text") or "").strip()
        if txt and not is_leave_text(txt):
            hrs_tot = round(hrs_tot + shift_hours(txt, (r or {}).get("split_end") or ""), 2)
        elif not txt and not is_pt:
            hrs_tot = round(hrs_tot + shift_hours(my_shift), 2)
    eff_w = w_n if is_pt else (w_n + blank_n)
    h_txt = f"{int(hrs_tot)}h" if hrs_tot == int(hrs_tot) else f"{hrs_tot:g}h"

    st.caption(f"**{person['display_name']} · {cal_y}年{cal_m}月統計：** 返 **{eff_w}** 日 · 放假 **{off_n}** 日 · 共 **{h_txt}**")

    if is_pt:
        if st.button(f"🗑️ 清空 {person['display_name']} 全月紀錄", width="stretch", key=f"mob-mclr-pt-{picked_emp}-{cal_y}-{cal_m}"):
            entries = [_make_shift_entry(person, date(cal_y, cal_m, dn), shop_code, pool, "") for dn in range(1, last_day + 1)]
            bulk_upsert_shifts(entries)
            st.toast(f"已清空 {person['display_name']} {cal_m}月班表。")
            st.rerun()
    else:
        if st.button(f"🔄 重設 {person['display_name']} 全月為 {my_shift}", width="stretch", key=f"mob-mreset-ft-{picked_emp}-{cal_y}-{cal_m}"):
            entries = [
                _make_shift_entry(person, date(cal_y, cal_m, dn), shop_code, pool, my_shift)
                for dn in range(1, last_day + 1)
                if _is_employed_on(person, date(cal_y, cal_m, dn))
            ]
            bulk_upsert_shifts(entries)
            st.toast(f"已將 {person['display_name']} 全月重設為 {my_shift}。")
            st.rerun()


def _render_google_sheet_month_mode(shop_code, pool, cal_y, cal_m, shop_people, by_key, presets):
    """Mode B: Classic Google-Sheet-style Whole-Month Multi-Week Stacked Table."""
    if not shop_people:
        st.info("本月暫無在職同事。")
        return

    weeks = month_weeks(cal_y, cal_m)
    wk_filter_opts = ["ALL"] + [str(i) for i in range(len(weeks))]
    wk_pick = st.segmented_control(
        "顯示週數",
        options=wk_filter_opts,
        default="ALL",
        format_func=lambda k: "全月（全部週）" if k == "ALL" else f"第 {int(k) + 1} 週",
        label_visibility="collapsed",
        key=f"mob-gs-wkpick-{shop_code}-{cal_y}-{cal_m}",
    ) or "ALL"

    st.caption("💡 經典 Google Sheet 全月週表格式：直接點擊任何一格即可改放假或改時間，選完自動儲存。")
    base_opts = [""] + list(presets) + list(_ALL_LEAVES)

    for w_idx, week in enumerate(weeks):
        if wk_pick != "ALL" and str(w_idx) != wk_pick:
            continue
        valid_days = [d for d in week if d is not None]
        if not valid_days:
            continue
        span_lbl = (
            f"第 {w_idx + 1} 週：{valid_days[0].month}/{valid_days[0].day}（{_WEEKDAYS_ZH[valid_days[0].weekday()]}）– "
            f"{valid_days[-1].month}/{valid_days[-1].day}（{_WEEKDAYS_ZH[valid_days[-1].weekday()]}）"
        )

        # Daily headcount bar for this week
        hc_parts = []
        for d in valid_days:
            cnt = sum(
                1
                for p in shop_people
                if _is_employed_on(p, d)
                and (r := by_key.get((p["employee_no"], d.isoformat())))
                and str(r.get("shift_text") or "").strip()
                and not is_leave_text(r.get("shift_text") or "")
            )
            ph = _ph_label(d)
            ph_s = f"({ph})" if ph else ""
            hc_parts.append(f"{d.month}/{d.day}{ph_s}: **{cnt}人**")

        with st.container(border=True):
            st.markdown(f"**{span_lbl}**")
            st.caption(" · ".join(hc_parts))

            day_cols = []
            day_col_to_date = {}
            for d in valid_days:
                ph = _ph_label(d)
                col_lbl = f"週{_WEEKDAYS_ZH[d.weekday()]} {d.month}/{d.day}" + (f" {ph}" if ph else "")
                day_cols.append(col_lbl)
                day_col_to_date[col_lbl] = d

            records = []
            existing_vals = []
            for p in shop_people:
                emp = p["employee_no"]
                tag = " (PT)" if p.get("is_pt") else ""
                row = {"同事": f"{p['display_name']}{tag}"}
                wk_hrs = 0.0
                wk_off = 0
                for col_nm, d in zip(day_cols, valid_days):
                    if not _is_employed_on(p, d):
                        row[col_nm] = "已離職"
                        continue
                    srow = by_key.get((emp, d.isoformat()))
                    txt = normalize_shift_text((srow or {}).get("shift_text") or "")
                    row[col_nm] = txt
                    if txt:
                        existing_vals.append(txt)
                        if is_leave_text(txt):
                            wk_off += 1
                        else:
                            wk_hrs = round(wk_hrs + shift_hours(txt, (srow or {}).get("split_end") or ""), 2)
                row["週時數"] = f"{int(wk_hrs)}h" if wk_hrs == int(wk_hrs) else f"{wk_hrs:g}h"
                row["休假"] = f"{wk_off}日" if wk_off else "—"
                records.append(row)

            opts = list(base_opts)
            for v in existing_vals:
                if v and v not in opts:
                    opts.append(v)
            if any(r[c] == "已離職" for r in records for c in day_cols):
                opts.append("已離職")

            col_cfg = {
                "同事": st.column_config.TextColumn("同事", pinned=True, width="medium"),
                "週時數": st.column_config.TextColumn("週時數", width="small"),
                "休假": st.column_config.TextColumn("休假", width="small"),
            }
            for col_nm in day_cols:
                col_cfg[col_nm] = st.column_config.SelectboxColumn(col_nm, options=opts, width="medium")

            ed_key = f"mob-gs-ed-{shop_code}-{cal_y}-{cal_m}-w{w_idx}"

            def _on_gs_change(widget_key=ed_key, col_map=day_col_to_date):
                edited = (st.session_state.get(widget_key) or {}).get("edited_rows") or {}
                entries = []
                for r_raw, changes in edited.items():
                    r_i = int(r_raw)
                    if r_i < 0 or r_i >= len(shop_people):
                        continue
                    person = shop_people[r_i]
                    for c_nm, new_val in changes.items():
                        d_obj = col_map.get(c_nm)
                        if d_obj is None or not _is_employed_on(person, d_obj) or str(new_val or "") == "已離職":
                            continue
                        entries.append(_make_shift_entry(person, d_obj, shop_code, pool, new_val or ""))
                if entries:
                    bulk_upsert_shifts(entries)
                    st.toast(f"✅ 已自動儲存（{len(entries)} 格）")

            st.data_editor(
                pd.DataFrame(records),
                key=ed_key,
                hide_index=True,
                num_rows="fixed",
                disabled=["同事", "週時數", "休假"],
                column_config=col_cfg,
                width="stretch",
                height=min(560, 44 + len(records) * 37),
                on_change=_on_gs_change,
                alt=f"{shop_label(shop_code) or shop_code} {span_lbl}",
            )


def _render_daily_check_mode(shop_code, pool, cal_y, cal_m, shop_people, by_key, usual_map, presets):
    """Mode C: 逐日睇人手 — pick any date in the month to check opening/shift coverage and swap 1-tap."""
    first_day = date(cal_y, cal_m, 1)
    last_day = date(cal_y, cal_m, calendar.monthrange(cal_y, cal_m)[1])
    def_day = date.today() if (date.today().year == cal_y and date.today().month == cal_m) else first_day
    picked_d = st.date_input(
        "選擇要檢查人手的日期",
        value=def_day,
        min_value=first_day,
        max_value=last_day,
        key=f"mob-daychk-{shop_code}-{cal_y}-{cal_m}",
    )
    iso = picked_d.isoformat()
    ph = _ph_label(picked_d)
    if ph:
        st.caption(f"🔴 {picked_d.month}/{picked_d.day}（週{_WEEKDAYS_ZH[picked_d.weekday()]}）— **{ph}（香港公眾假期）**")

    working = []
    off_list = []
    blank_list = []
    for p in shop_people:
        if not _is_employed_on(p, picked_d):
            continue
        r = by_key.get((p["employee_no"], iso))
        txt = normalize_shift_text((r or {}).get("shift_text") or "")
        if not txt:
            blank_list.append((p, ""))
        elif is_leave_text(txt):
            off_list.append((p, txt))
        else:
            working.append((p, txt))
    working.sort(key=lambda pair: (_shift_sort_key(pair[1]), bool(pair[0].get("is_pt")), pair[0]["employee_no"]))

    ft_w = sum(1 for p, _ in working if not p.get("is_pt"))
    pt_w = sum(1 for p, _ in working if p.get("is_pt"))

    with st.container(border=True):
        st.markdown(f"**✅ 上班名單（共 {len(working)} 人：全職 {ft_w} ＋ 兼職 {pt_w}）**")
        if not working:
            st.caption("當日暫無上班紀錄。")
        for p, cur_txt in working:
            emp = p["employee_no"]
            my_s = _person_usual_shift(p, usual_map, pool)
            opts = [""] + [my_s] + [x for x in presets if x != my_s] + list(_ALL_LEAVES)
            if cur_txt and cur_txt not in opts:
                opts.insert(1, cur_txt)
            c_nm, c_sel = st.columns([1.2, 1.5], vertical_alignment="center", wrap=False)
            tag = "兼職" if p.get("is_pt") else "全職"
            c_nm.markdown(f"**{p['display_name']}** · :gray[{tag}]")
            sk = f"mob-dchk-w-{emp}-{iso}"

            def _on_dchk_change(widget_key=sk, target_person=p):
                new_val = st.session_state.get(widget_key) or ""
                bulk_upsert_shifts([_make_shift_entry(target_person, picked_d, shop_code, pool, new_val)])
                st.toast(f"✅ {target_person['display_name']} → {new_val or '已清除'}")

            c_sel.selectbox(
                f"班次 {emp}",
                options=opts,
                index=opts.index(cur_txt),
                format_func=lambda v: "（唔返／清除）" if not v else v,
                label_visibility="collapsed",
                key=sk,
                on_change=_on_dchk_change,
            )

    with st.container(border=True):
        st.markdown(f"**🏖️ 放假／唔返名單（放假 {len(off_list)} 人 · 未排 {len(blank_list)} 人）**")
        if not off_list and not blank_list:
            st.caption("全員均已安排上班。")
        for p, cur_txt in off_list + blank_list:
            emp = p["employee_no"]
            my_s = _person_usual_shift(p, usual_map, pool)
            c_nm, c_btn = st.columns([1.3, 1.3], vertical_alignment="center", wrap=False)
            tag = "兼職" if p.get("is_pt") else "全職"
            badge = f":orange-badge[{cur_txt}]" if cur_txt else ":gray[唔返]"
            c_nm.markdown(f"**{p['display_name']}** ({tag}) {badge}")
            if c_btn.button(f"改返 {my_s}", width="stretch", key=f"mob-dchk-add-{emp}-{iso}"):
                bulk_upsert_shifts([_make_shift_entry(p, picked_d, shop_code, pool, my_s)])
                st.toast(f"✅ {p['display_name']} 改返 {my_s}")
                st.rerun()


def _render_calendar_tab(shop_code, shop_name, pool, cal_y, cal_m, month_people, month_shifts):
    """Tab 2: 🗓️ 休假月曆 — iPhone JPEG-only HR Rest-Day Calendar + optional quick multi-day leave entry."""
    include_pt = st.toggle(
        "包含兼職 (PT) 休假紀錄",
        value=bool(st.session_state.get("mob-include-pt-val", False)),
        key="mob-cal-pt-toggle",
    )
    st.session_state["mob-include-pt-val"] = include_pt

    # Collapsible multi-day holiday entry so the calendar picture sits right at the top on iPhone
    q_exp = st.expander("🏖️ 快速登記同事多日假期（例如連放 2–3 日年假）", on_change="rerun")
    if q_exp.open:
        with q_exp:
            first_day = date(cal_y, cal_m, 1)
            last_day = date(cal_y, cal_m, calendar.monthrange(cal_y, cal_m)[1])
            if not month_people:
                st.caption("本月暫無在職同事。")
            else:
                by_emp = {p["employee_no"]: p for p in month_people}
                emp_ids = [p["employee_no"] for p in month_people]
                q_emp = st.selectbox(
                    "選擇同事",
                    options=emp_ids,
                    format_func=lambda e: f"{by_emp[e]['display_name']}" + ("（兼職）" if by_emp[e].get("is_pt") else "（全職）"),
                    key=f"mob-qleave-emp-{shop_code}-{cal_y}-{cal_m}",
                )
                def_d = date.today() if (date.today().year == cal_y and date.today().month == cal_m) else first_day
                d_c1, d_c2 = st.columns(2, wrap=False)
                start_d = d_c1.date_input("開始日期", value=def_d, min_value=first_day, max_value=last_day, key=f"mob-qleave-s-{shop_code}-{cal_y}-{cal_m}")
                end_d = d_c2.date_input("結束日期", value=start_d, min_value=first_day, max_value=last_day, key=f"mob-qleave-e-{shop_code}-{cal_y}-{cal_m}")
                leave_kind = st.segmented_control(
                    "假期類別",
                    options=list(_ALL_LEAVES),
                    default="休假",
                    key=f"mob-qleave-k-{shop_code}-{cal_y}-{cal_m}",
                ) or "休假"
                b_add, b_clr = st.columns([1.4, 1.0], wrap=False)
                if b_add.button("✅ 登記假期", type="primary", width="stretch", key=f"mob-qleave-go-{shop_code}-{cal_y}-{cal_m}"):
                    if end_d < start_d:
                        st.warning("結束日期不能早於開始日期。")
                    else:
                        person = by_emp[q_emp]
                        entries = []
                        cur = start_d
                        while cur <= end_d:
                            if _is_employed_on(person, cur):
                                entries.append(_make_shift_entry(person, cur, shop_code, pool, leave_kind))
                            cur += timedelta(days=1)
                        if entries:
                            bulk_upsert_shifts(entries)
                            st.toast(f"✅ 已為 {person['display_name']} 登記 {len(entries)} 日「{leave_kind}」！")
                            st.rerun()
                if b_clr.button("🗑️ 清除該段", width="stretch", key=f"mob-qleave-clr-{shop_code}-{cal_y}-{cal_m}"):
                    if end_d >= start_d:
                        person = by_emp[q_emp]
                        entries = []
                        cur = start_d
                        while cur <= end_d:
                            entries.append(_make_shift_entry(person, cur, shop_code, pool, ""))
                            cur += timedelta(days=1)
                        bulk_upsert_shifts(entries)
                        st.toast("已清除該段假期。")
                        st.rerun()

    cal_scope_tag = "全員" if include_pt else "全職"
    cal_jpg = render_monthly_leave_calendar_jpeg(
        cal_y, cal_m, shop_code, month_people, month_shifts, include_pt=include_pt
    )
    st.caption("📱 **iPhone 存圖：** 長按下方圖片 → 選「儲存到相片」直接存入相簿發給 HR。")
    st.download_button(
        "🖼️ 儲存休假月曆圖片 (JPEG)",
        data=cal_jpg,
        file_name=f"{shop_name}_{cal_y}年{cal_m:02d}月_{cal_scope_tag}休假月曆.jpg",
        mime="image/jpeg",
        type="primary",
        width="stretch",
        on_click="ignore",
        key=f"mob-cal-jpg-{shop_code}-{cal_y}-{cal_m}-{include_pt}",
    )
    st.image(cal_jpg, width="stretch", alt=f"{shop_name} {cal_y}年{cal_m}月 全員休假月曆")

    sum_rows = summarize_month_roster(cal_y, cal_m, shop_code, month_people, month_shifts, include_pt=include_pt)
    if sum_rows:
        st.markdown(f"**{cal_y}年{cal_m}月 假期統計**")
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "同事": r["name"],
                        "類別": "兼職" if r["is_pt"] else "全職",
                        "休假": r["rest"],
                        "年假": r["al"],
                        "病假": r["sick"],
                        "勞工假": r["sh"],
                        "合計假": r["total_off"],
                        "上班日": r["work_days"],
                    }
                    for r in sum_rows
                ]
            ),
            hide_index=True,
            width="stretch",
            alt=f"{shop_name} {cal_y}年{cal_m}月 全月假期統計",
        )


def _render_jpeg_export_tab(shop_code, shop_name, pool, cal_y, cal_m, month_people, month_shifts):
    """Tab 3: 🖼️ 匯出圖片 — iPhone Camera Roll JPEG-only hub (Monthly, Weekly, HR Calendar)."""
    pic_kind = st.segmented_control(
        "選擇圖片類型",
        options=["monthly", "weekly", "calendar"],
        default="monthly",
        format_func=lambda k: {"monthly": "📅 全月更表圖", "weekly": "🗓️ 每週更表圖", "calendar": "🏖️ HR 休假月曆圖"}[k],
        label_visibility="collapsed",
        width="stretch",
        key=f"mob-exp-kind-{shop_code}",
    ) or "monthly"

    st.caption("📱 **iPhone 存到相簿：** 長按下方圖片 → 選「儲存到相片」（或按按鈕下載 JPEG）。")

    if pic_kind == "monthly":
        jpg_bytes = render_monthly_roster_jpeg(cal_y, cal_m, shop_code, month_people, month_shifts)
        st.download_button(
            f"🖼️ 儲存 {cal_y}年{cal_m}月 全月更表圖片 (JPEG)",
            data=jpg_bytes,
            file_name=f"{shop_name}_{cal_y}年{cal_m:02d}月_全月更表.jpg",
            mime="image/jpeg",
            type="primary",
            width="stretch",
            on_click="ignore",
            key=f"mob-exp-mjpg-{shop_code}-{cal_y}-{cal_m}",
        )
        st.image(jpg_bytes, width="stretch", alt=f"{shop_name} {cal_y}年{cal_m}月 全月更表")
        return

    if pic_kind == "weekly":
        weeks = month_weeks(cal_y, cal_m)
        wk_opts = list(range(len(weeks)))

        def _wk_lbl(i):
            vd = [d for d in weeks[i] if d is not None]
            return f"第{i + 1}週 ({vd[0].month}/{vd[0].day}-{vd[-1].month}/{vd[-1].day})" if vd else f"第{i + 1}週"

        picked_w = st.pills(
            "選擇星期",
            options=wk_opts,
            default=0,
            format_func=_wk_lbl,
            label_visibility="collapsed",
            key=f"mob-exp-wk-{shop_code}-{cal_y}-{cal_m}",
        )
        w_idx = int(picked_w) if picked_w is not None else 0
        valid_days = [d for d in weeks[w_idx] if d is not None]
        first_d = valid_days[0]
        monday = first_d - timedelta(days=first_d.weekday())
        wk_dates = full_week_dates(monday)
        span_str = f"{wk_dates[0].month}月{wk_dates[0].day}日-{wk_dates[-1].month}月{wk_dates[-1].day}日"
        raw_wk = load_shifts(wk_dates[0].isoformat(), wk_dates[-1].isoformat(), pool=pool)
        wk_shifts = _filter_shop_shifts(raw_wk, shop_code, {p["employee_no"] for p in month_people})
        wk_jpg = render_roster_week_jpeg(
            month_people,
            wk_dates,
            wk_shifts,
            focus_shop=shop_code,
            title_override=f"{shop_name} · 每週更表",
        )
        st.download_button(
            f"🖼️ 儲存第 {w_idx + 1} 週更表圖片 (JPEG)",
            data=wk_jpg,
            file_name=f"{shop_name}_更表_{span_str}.jpg",
            mime="image/jpeg",
            type="primary",
            width="stretch",
            on_click="ignore",
            key=f"mob-exp-wjpg-{shop_code}-{monday.isoformat()}",
        )
        st.image(wk_jpg, width="stretch", alt=f"{shop_name} {span_str} 每週更表")
        return

    # HR Rest-Day Calendar JPEG
    inc_pt = st.toggle(
        "包含兼職 (PT)",
        value=bool(st.session_state.get("mob-include-pt-val", False)),
        key="mob-exp-pt-toggle",
    )
    st.session_state["mob-include-pt-val"] = inc_pt
    scope_tag = "全員" if inc_pt else "全職"
    cal_jpg = render_monthly_leave_calendar_jpeg(
        cal_y, cal_m, shop_code, month_people, month_shifts, include_pt=inc_pt
    )
    st.download_button(
        f"🖼️ 儲存 {cal_y}年{cal_m}月 休假月曆圖片 (JPEG)",
        data=cal_jpg,
        file_name=f"{shop_name}_{cal_y}年{cal_m:02d}月_{scope_tag}休假月曆.jpg",
        mime="image/jpeg",
        type="primary",
        width="stretch",
        on_click="ignore",
        key=f"mob-exp-hjpg-{shop_code}-{cal_y}-{cal_m}-{inc_pt}",
    )
    st.image(cal_jpg, width="stretch", alt=f"{shop_name} {cal_y}年{cal_m}月 全員休假月曆")


def render_scoped_manager_roster(mgr_shops, staff_df, info):
    """Main entrypoint for scoped `roster_manager` whole-month phone-first workspace."""
    del info
    if not mgr_shops:
        st.error("尚未為此帳戶設定可管理分店，請聯絡管理員。")
        return

    if len(mgr_shops) > 1:
        shop_code = st.segmented_control(
            "選擇管理分店",
            options=list(mgr_shops),
            default=mgr_shops[0],
            format_func=lambda c: shop_label(c) or c,
            label_visibility="collapsed",
            key="mob-mgr-shop",
        ) or mgr_shops[0]
    else:
        shop_code = mgr_shops[0]

    pool = pool_for_shop(shop_code) or "production"
    shop_name = shop_label(shop_code) or shop_code

    # Compact header + shared Whole-Month Navigator right at the top
    st.markdown(f"### 🥖 {shop_name} · 全月排更")
    if "mob-cal-ym" not in st.session_state:
        st.session_state["mob-cal-ym"] = _default_schedule_ym()
    cal_y, cal_m = st.session_state["mob-cal-ym"]

    m_l, m_mid, m_r = st.columns([1, 2.2, 1], vertical_alignment="center", wrap=False)
    if m_l.button("◀ 上月", width="stretch", key="mob-ym-prev"):
        st.session_state["mob-cal-ym"] = _month_shift_ym(cal_y, cal_m, -1)
        st.rerun()
    with m_mid.container(horizontal_alignment="center"):
        st.markdown(f"**{cal_y}年{cal_m}月**")
    if m_r.button("下月 ▶", width="stretch", key="mob-ym-next"):
        st.session_state["mob-cal-ym"] = _month_shift_ym(cal_y, cal_m, 1)
        st.rerun()

    # Load full-month staff + shifts + personal fixed working shifts once
    raw_month_shifts = load_month_shifts(cal_y, cal_m, pool=pool)
    month_people = _load_shop_people_for_month(staff_df, shop_code, pool, cal_y, cal_m, raw_month_shifts)
    month_emp_set = {p["employee_no"] for p in month_people}
    month_shifts = _filter_shop_shifts(raw_month_shifts, shop_code, month_emp_set)
    by_key = {(r["employee_no"], r["work_date"]): r for r in month_shifts}
    usual_map = infer_usual_shifts_for_shop(
        shop_code, month_people, ref_year=cal_y, ref_month=cal_m, lookback_months=2
    )
    presets = _shop_presets(pool, usual_map)

    # Smart 1-tap Full-Month FT Default-Working Banner whenever any FT days are still blank
    blank_ft = _count_blank_ft_days(cal_y, cal_m, month_people, by_key)
    ft_count = sum(1 for p in month_people if not p.get("is_pt"))
    if blank_ft > 0 and ft_count > 0:
        if st.button(
            f"✨ 一鍵預設 {cal_m}月全部全職返工（{ft_count}人固定更，之後只需點假）",
            type="primary",
            width="stretch",
            key=f"mob-init-ft-{shop_code}-{cal_y}-{cal_m}",
        ):
            filled = _prefill_ft_month(cal_y, cal_m, shop_code, pool, month_people, by_key, usual_map)
            st.toast(f"✅ 已預設全月全職班表（{filled} 格），現在直接點選放假日子即可！")
            st.rerun()

    # Clean 3-tab top navigation (only active tab executes!)
    tab = st.segmented_control(
        "功能分頁",
        options=["schedule", "calendar", "export"],
        default="schedule",
        format_func=lambda k: {"schedule": "📅 全月排更", "calendar": "🗓️ 休假月曆", "export": "🖼️ 匯出圖片"}[k],
        label_visibility="collapsed",
        width="stretch",
        key="mob-main-tab",
    ) or "schedule"

    if tab == "calendar":
        _render_calendar_tab(shop_code, shop_name, pool, cal_y, cal_m, month_people, month_shifts)
        return

    if tab == "export":
        _render_jpeg_export_tab(shop_code, shop_name, pool, cal_y, cal_m, month_people, month_shifts)
        return

    # --- Tab 1: 📅 全月排更 ---
    _render_fixed_shifts_settings(shop_code, pool, cal_y, cal_m, month_people, usual_map, presets)

    mode = st.segmented_control(
        "排更檢視",
        options=["tap", "sheet", "day"],
        default="tap",
        format_func=lambda k: {"tap": "👆 點月曆排假", "sheet": "📊 全月總表", "day": "👥 逐日睇人手"}[k],
        label_visibility="collapsed",
        width="stretch",
        key="mob-sched-mode",
    ) or "tap"

    if mode == "tap":
        _render_month_tap_calendar_mode(shop_code, pool, cal_y, cal_m, month_people, by_key, usual_map, presets)
    elif mode == "sheet":
        _render_google_sheet_month_mode(shop_code, pool, cal_y, cal_m, month_people, by_key, presets)
    else:
        _render_daily_check_mode(shop_code, pool, cal_y, cal_m, month_people, by_key, usual_map, presets)
