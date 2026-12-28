"""Phone-first, scoped manager scheduling workspace (v1.17.0).

Built specifically for shop / workshop managers scheduling their own team on a smartphone:
- Zero sidebar clutter, zero payroll/salary/OT/other-shop exposure.
- 3 clean tabs: 📱 排更 (Schedule) | 🗓️ 休假月曆 (HR Rest-Day Calendar + quick leave entry) | 📤 匯出／分享.
- Fast 1-tap workflows for FT usual shifts, PT reported availability (multi-day picker),
  and staff reported holidays (date-range quick entry with instant calendar preview).
"""

import calendar
from datetime import date, timedelta
from html import escape

import pandas as pd
import streamlit as st

from payroll.core.config import parse_month
from payroll.core.holidays import GENERAL, STATUTORY
from payroll.core.settings import shop_label
from payroll.roster.image import (
    render_all_shops_overview_pdf,
    render_monthly_leave_calendar_jpeg,
    render_monthly_leave_calendar_pdf,
    render_monthly_roster_jpeg,
    render_monthly_roster_pdf,
    render_roster_week_jpeg,
    summarize_month_roster,
)
from payroll.roster.io import (
    active_staff_roster,
    build_shop_workbook_bytes,
    format_whatsapp_shop_week,
    full_week_dates,
    infer_usual_shifts_for_shop,
    next_week_monday,
)
from payroll.roster.store import (
    DEFAULT_SHIFT_PRESETS,
    bulk_upsert_shifts,
    is_leave_text,
    load_month_shifts,
    load_shifts,
    normalize_shift_text,
    pool_for_shop,
    shift_hours,
)

_WEEKDAYS_ZH = ("一", "二", "三", "四", "五", "六", "日")
_QUICK_LEAVES = ("休假", "年假", "病假", "勞工假")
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


def _ph_label(d):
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


def _bump_rev():
    st.session_state["mob-rev"] = int(st.session_state.get("mob-rev") or 0) + 1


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


def _copy_shop_prev_week(prev_monday, target_monday, shop_code, pool, shop_people, existing_by_key):
    """Scoped previous-week copy restricted strictly to `shop_code` & currently employed days."""
    prev_end = prev_monday + timedelta(days=6)
    prev_rows = load_shifts(prev_monday.isoformat(), prev_end.isoformat(), pool=pool)
    people_by_emp = {p["employee_no"]: p for p in shop_people}
    delta = target_monday - prev_monday
    entries = []
    for row in prev_rows:
        emp = str(row.get("employee_no") or "").strip()
        person = people_by_emp.get(emp)
        if person is None:
            continue
        txt = str(row.get("shift_text") or "").strip()
        if not txt:
            continue
        if not is_leave_text(txt) and row.get("shop_code") != shop_code:
            continue
        if is_leave_text(txt) and row.get("home_shop") != shop_code and row.get("shop_code") != shop_code:
            continue
        orig_d = _parse_iso(row.get("work_date"))
        if orig_d is None:
            continue
        new_d = orig_d + delta
        if not _is_employed_on(person, new_d):
            continue
        if (emp, new_d.isoformat()) in existing_by_key:
            continue
        entries.append(_make_shift_entry(person, new_d, shop_code, pool, txt))
    return bulk_upsert_shifts(entries) if entries else 0


def _mobile_headcount_strip_html(week_dates, shifts, shop_code):
    """Compact 7-column mobile-friendly daily headcount strip (never wraps awkwardly on phones)."""
    by_day = {d.isoformat(): 0 for d in week_dates}
    for r in shifts:
        wd = str(r.get("work_date") or "")[:10]
        txt = str(r.get("shift_text") or "").strip()
        if wd not in by_day or not txt or is_leave_text(txt):
            continue
        if r.get("shop_code") == shop_code or r.get("split_shop") == shop_code:
            by_day[wd] += 1

    css = """
    <style>
    .mob-hc-wrap { overflow-x: auto; padding-bottom: 2px; margin: 4px 0 10px; }
    .mob-hc-bar {
      display: grid;
      grid-template-columns: repeat(7, minmax(46px, 1fr));
      gap: 5px;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang HK", "Microsoft JhengHei", sans-serif;
    }
    .mob-hc {
      background: #ffffff;
      border: 1.5px solid #e5ddd1;
      border-radius: 9px;
      padding: 5px 2px;
      text-align: center;
    }
    .mob-hc-ok   { border-color: #b7dec8; background: #f3faf6; }
    .mob-hc-warn { border-color: #ebb973; background: #fff8ec; }
    .mob-hc-zero { border-color: #ebb0b0; background: #fdf2f2; }
    .mob-hc-wd   { font-size: 11px; font-weight: 700; color: #5f574e; line-height: 1.15; }
    .mob-hc-dt   { font-size: 11px; color: #7a7066; line-height: 1.2; }
    .mob-hc-ph   { font-size: 10px; color: #c62828; font-weight: 700; line-height: 1.1; }
    .mob-hc-cnt  { font-size: 14px; font-weight: 800; margin-top: 2px; line-height: 1.15; }
    </style>
    """
    cards = []
    for d in week_dates:
        cnt = by_day[d.isoformat()]
        ph = _ph_label(d)
        is_red = bool(ph) or d.weekday() == 6
        cls = "mob-hc-zero" if cnt == 0 else ("mob-hc-warn" if cnt < 3 else "mob-hc-ok")
        cnt_col = "#b93838" if cnt == 0 else ("#9a5a12" if cnt < 3 else "#1f6b4e")
        wd_col = "#c62828" if is_red else ("#8a460b" if d.weekday() == 5 else "#5f574e")
        ph_html = f'<div class="mob-hc-ph">{escape(ph)}</div>' if ph else ""
        cards.append(
            f'<div class="mob-hc {cls}">'
            f'<div class="mob-hc-wd" style="color:{wd_col};">週{_WEEKDAYS_ZH[d.weekday()]}</div>'
            f'<div class="mob-hc-dt" style="color:{wd_col};">{d.month}/{d.day}</div>'
            f'{ph_html}'
            f'<div class="mob-hc-cnt" style="color:{cnt_col};">{cnt}人</div>'
            f"</div>"
        )
    return css + f'<div class="mob-hc-wrap"><div class="mob-hc-bar">{"".join(cards)}</div></div>'


def _month_shift_ym(year, month, delta):
    total = year * 12 + (month - 1) + delta
    return total // 12, (total % 12) + 1


def _load_shop_people_for_range(staff_df, shop_code, pool, start_date, shifts_in_range):
    """Active home + visiting staff for `shop_code`, strictly respecting `leave_date`."""
    all_people = active_staff_roster(
        staff_df,
        ref_year=start_date.year,
        ref_month=start_date.month,
        lookback_months=3,
        week_start=start_date,
    )
    visiting = {
        str(r.get("employee_no") or "").strip()
        for r in (shifts_in_range or [])
        if str(r.get("shift_text") or "").strip()
        and not is_leave_text(r.get("shift_text") or "")
        and (r.get("shop_code") == shop_code or r.get("split_shop") == shop_code)
    }
    selected = [
        p
        for p in all_people
        if p.get("pool") == pool and (p.get("home_shop") == shop_code or p["employee_no"] in visiting)
    ]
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


def _render_staff_mode(shop_code, pool, week_dates, shop_people, by_key, usual_map, presets):
    """Mode 1A: 逐個同事排 — fastest thumb-friendly card flow + PT multi-day availability entry."""
    if not shop_people:
        st.info("本週暫時未有在職同事。")
        return

    rev = int(st.session_state.get("mob-rev") or 0)
    emp_ids = [p["employee_no"] for p in shop_people]
    by_emp = {p["employee_no"]: p for p in shop_people}

    def _staff_opt_label(emp):
        p = by_emp[emp]
        work_n = off_n = 0
        for d in week_dates:
            if not _is_employed_on(p, d):
                continue
            r = by_key.get((emp, d.isoformat()))
            txt = str((r or {}).get("shift_text") or "").strip()
            if not txt:
                continue
            if is_leave_text(txt):
                off_n += 1
            else:
                work_n += 1
        kind = "兼職" if p.get("is_pt") else "全職"
        if work_n == 0 and off_n == 0:
            icon, status_txt = "🟡", "未排"
        else:
            icon = "✅" if (work_n + off_n >= 7 or p.get("is_pt")) else "🔵"
            status_txt = f"返{work_n}·休{off_n}" if off_n else f"返{work_n}日"
        leave_bit = ""
        if p.get("leave_date"):
            ld = _parse_iso(p["leave_date"])
            if ld is not None:
                leave_bit = f"·{ld.month}/{ld.day}離職"
        return f"{icon} {p['display_name']}（{kind}·{status_txt}{leave_bit}）"

    sel_key = f"mob-sel-emp-{shop_code}"
    if st.session_state.get(sel_key) not in emp_ids:
        st.session_state[sel_key] = emp_ids[0]

    picked_emp = st.selectbox(
        "選擇同事",
        options=emp_ids,
        format_func=_staff_opt_label,
        label_visibility="collapsed",
        key=sel_key,
    )
    idx_cur = emp_ids.index(picked_emp)
    nav_l, nav_r = st.columns(2, wrap=False)
    if nav_l.button("◀ 上一位", disabled=idx_cur == 0, width="stretch", key=f"mob-prev-emp-{shop_code}"):
        st.session_state[sel_key] = emp_ids[idx_cur - 1]
        st.rerun()
    if nav_r.button("下一位 ▶", disabled=idx_cur >= len(emp_ids) - 1, width="stretch", key=f"mob-next-emp-{shop_code}"):
        st.session_state[sel_key] = emp_ids[idx_cur + 1]
        st.rerun()

    person = by_emp[picked_emp]
    my_shift = _person_usual_shift(person, usual_map, pool)

    # Weekly stats summary for this person
    wk_work = wk_off = 0
    wk_hrs = 0.0
    for d in week_dates:
        if not _is_employed_on(person, d):
            continue
        r = by_key.get((picked_emp, d.isoformat()))
        txt = str((r or {}).get("shift_text") or "").strip()
        if not txt:
            continue
        if is_leave_text(txt):
            wk_off += 1
        else:
            wk_work += 1
            wk_hrs = round(wk_hrs + shift_hours(txt, (r or {}).get("split_end") or ""), 2)
    h_str = f"{int(wk_hrs)}h" if wk_hrs == int(wk_hrs) else f"{wk_hrs:g}h"
    role_tag = "兼職 (PT)" if person.get("is_pt") else "全職 (FT)"
    st.caption(f"**{person['display_name']}** · {role_tag} · 常用更：`{my_shift}` · 本週：返 **{wk_work}** 日 · 休 **{wk_off}** 日 · 共 **{h_str}**")

    # Fast PT Reported Availability Card (multi-day 1-tap apply!) vs FT Quick Full-Week Fill
    eligible_days = [d for d in week_dates if _is_employed_on(person, d)]
    if person.get("is_pt"):
        with st.container(border=True):
            st.markdown("**⚡ 兼職多日快填**（按兼職報返工日子一次過填好）")
            if not eligible_days:
                st.caption("此同事本週已離職或未入職。")
            else:
                day_isos = [d.isoformat() for d in eligible_days]
                day_lbl = {
                    d.isoformat(): f"週{_WEEKDAYS_ZH[d.weekday()]} {d.month}/{d.day}" + (f" {_ph_label(d)}" if _ph_label(d) else "")
                    for d in eligible_days
                }
                existing_work_isos = [
                    d.isoformat()
                    for d in eligible_days
                    if by_key.get((picked_emp, d.isoformat()))
                    and not is_leave_text((by_key[(picked_emp, d.isoformat())].get("shift_text") or ""))
                ]
                pt_days = st.pills(
                    "點選可返工日子（可多選）",
                    options=day_isos,
                    default=existing_work_isos,
                    format_func=lambda iso: day_lbl[iso],
                    selection_mode="multi",
                    key=f"mob-pt-days-{picked_emp}-{week_dates[0].isoformat()}-{rev}",
                )
                pt_shift_opts = [my_shift] + [p for p in presets if p != my_shift] + ["__custom__"]
                pt_shift_pick = st.selectbox(
                    "返工時間",
                    options=pt_shift_opts,
                    format_func=lambda v: "🕒 自訂開始／結束時間" if v == "__custom__" else (f"★ {v}（常用）" if v == my_shift else v),
                    key=f"mob-pt-shift-{picked_emp}-{week_dates[0].isoformat()}",
                )
                chosen_pt_shift = pt_shift_pick
                if pt_shift_pick == "__custom__":
                    tc1, tc2 = st.columns(2, wrap=False)
                    s_t = tc1.selectbox(
                        "開始",
                        _TIME_SLOTS_15M,
                        index=_TIME_SLOTS_15M.index("08:30"),
                        key=f"mob-pt-cs-{picked_emp}-{week_dates[0].isoformat()}",
                    )
                    e_t = tc2.selectbox(
                        "結束",
                        _TIME_SLOTS_15M,
                        index=_TIME_SLOTS_15M.index("17:00"),
                        key=f"mob-pt-ce-{picked_emp}-{week_dates[0].isoformat()}",
                    )
                    chosen_pt_shift = f"{s_t}-{e_t}"

                pa1, pa2 = st.columns(2, wrap=False)
                if pa1.button("✅ 套用到所選日子", type="primary", width="stretch", key=f"mob-pt-apply-{picked_emp}-{week_dates[0].isoformat()}"):
                    if not pt_days:
                        st.warning("請先點選至少 1 個返工日子。")
                    else:
                        entries = [
                            _make_shift_entry(person, date.fromisoformat(iso), shop_code, pool, chosen_pt_shift)
                            for iso in pt_days
                        ]
                        bulk_upsert_shifts(entries)
                        _bump_rev()
                        st.toast(f"已為 {person['display_name']} 填好 {len(entries)} 日（{chosen_pt_shift}）！")
                        st.rerun()
                if pa2.button("🗑️ 清空此人本週", width="stretch", key=f"mob-pt-clr-{picked_emp}-{week_dates[0].isoformat()}"):
                    entries = [_make_shift_entry(person, d, shop_code, pool, "") for d in week_dates]
                    bulk_upsert_shifts(entries)
                    _bump_rev()
                    st.toast(f"已清空 {person['display_name']} 本週更表。")
                    st.rerun()
    else:
        fa1, fa2 = st.columns(2, wrap=False)
        if fa1.button(f"⚡ 全週填 {my_shift}", width="stretch", key=f"mob-ft-fill-{picked_emp}-{week_dates[0].isoformat()}"):
            entries = [
                _make_shift_entry(person, d, shop_code, pool, my_shift)
                for d in eligible_days
                if not str((by_key.get((picked_emp, d.isoformat())) or {}).get("shift_text") or "").strip()
            ]
            if entries:
                bulk_upsert_shifts(entries)
                _bump_rev()
                st.toast(f"已填好 {len(entries)} 日常用更，再點下面日子改休假即可！")
                st.rerun()
            else:
                st.toast("此同事本週每日均已排好。")
        if fa2.button("🗑️ 清空此人本週", width="stretch", key=f"mob-ft-clr-{picked_emp}-{week_dates[0].isoformat()}"):
            entries = [_make_shift_entry(person, d, shop_code, pool, "") for d in week_dates]
            bulk_upsert_shifts(entries)
            _bump_rev()
            st.toast(f"已清空 {person['display_name']} 本週更表。")
            st.rerun()

    # 7 Crisp Day Cards (1-tap segmented pills with immediate auto-save!)
    for d in week_dates:
        iso = d.isoformat()
        ph = _ph_label(d)
        employed = _is_employed_on(person, d)
        srow = by_key.get((picked_emp, iso))
        cur_txt = normalize_shift_text((srow or {}).get("shift_text") or "")

        with st.container(border=True):
            day_hdr = f"**週{_WEEKDAYS_ZH[d.weekday()]} {d.month}/{d.day}**"
            if ph:
                day_hdr += f" · :red[{ph}（公眾假期）]"
            elif d.weekday() == 6:
                day_hdr += " · :red[星期日]"

            if not employed:
                leave_dt = _parse_iso(person.get("leave_date"))
                reason = f"已離職（最後工作日：{leave_dt.month}/{leave_dt.day}）" if (leave_dt and d > leave_dt) else "未入職"
                st.markdown(f"{day_hdr} — :gray[{reason}]")
                continue

            if not cur_txt:
                badge = ":gray[未排]"
            elif is_leave_text(cur_txt):
                badge = f":orange-badge[{cur_txt}]"
            else:
                dh = shift_hours(cur_txt, (srow or {}).get("split_end") or "")
                dh_s = f"{int(dh)}h" if dh == int(dh) else f"{dh:g}h"
                badge = f":green-badge[{cur_txt} · {dh_s}]"

            hdr_l, hdr_r = st.columns([1.4, 1.3], vertical_alignment="center", wrap=False)
            hdr_l.markdown(day_hdr)
            hdr_r.markdown(badge)

            other_open_key = f"mob-other-open-{picked_emp}-{iso}"
            pill_opts = [my_shift, *_QUICK_LEAVES, "__other__"]
            if cur_txt == my_shift:
                cur_pill = my_shift
            elif cur_txt in _QUICK_LEAVES:
                cur_pill = cur_txt
            elif cur_txt:
                cur_pill = "__other__"
            else:
                cur_pill = "__other__" if st.session_state.get(other_open_key) else None

            wkey = f"mob-pill-{picked_emp}-{iso}-{rev}"

            def _on_pill_tap(widget_key=wkey, target_person=person, target_date=d, open_key=other_open_key):
                val = st.session_state.get(widget_key)
                if val == "__other__":
                    st.session_state[open_key] = True
                    return
                st.session_state[open_key] = False
                bulk_upsert_shifts([_make_shift_entry(target_person, target_date, shop_code, pool, val or "")])
                st.toast(f"✅ 週{_WEEKDAYS_ZH[target_date.weekday()]} {target_date.month}/{target_date.day} → {val or '已清除'}")

            st.segmented_control(
                f"班次 {iso}",
                options=pill_opts,
                default=cur_pill,
                format_func=lambda v, ms=my_shift: (f"★ {ms}" if v == ms else ("其他時間" if v == "__other__" else v)),
                label_visibility="collapsed",
                width="stretch",
                key=wkey,
                on_change=_on_pill_tap,
            )

            # Inline custom preset + 15-min Start/End selector (zero mobile keyboard typing!)
            if st.session_state.get(other_open_key) or (cur_txt and cur_txt != my_shift and cur_txt not in _QUICK_LEAVES):
                other_presets = [p for p in presets if p != my_shift] + ["生日假", "無薪假"]
                pk = f"mob-op-{picked_emp}-{iso}-{rev}"

                def _on_other_preset(widget_key=pk, target_person=person, target_date=d, open_key=other_open_key):
                    val = st.session_state.get(widget_key)
                    if not val:
                        return
                    bulk_upsert_shifts([_make_shift_entry(target_person, target_date, shop_code, pool, val)])
                    st.session_state[open_key] = False
                    _bump_rev()
                    st.toast(f"✅ 週{_WEEKDAYS_ZH[target_date.weekday()]} {target_date.month}/{target_date.day} → {val}")

                st.pills(
                    "常用時間及其他假期",
                    options=other_presets,
                    default=cur_txt if cur_txt in other_presets else None,
                    key=pk,
                    on_change=_on_other_preset,
                )

                # 15-minute Start/End time dropdowns
                def_s, def_e = "07:00", "16:30"
                if cur_txt and "-" in cur_txt and ":" in cur_txt:
                    p1, p2 = [x.strip() for x in cur_txt.split("-", 1)]
                    if p1 in _TIME_SLOTS_15M:
                        def_s = p1
                    if p2 in _TIME_SLOTS_15M:
                        def_e = p2
                c_s, c_e, c_go, c_clr = st.columns([1.1, 1.1, 1.1, 0.9], vertical_alignment="bottom", wrap=False)
                pick_s = c_s.selectbox("開始", _TIME_SLOTS_15M, index=_TIME_SLOTS_15M.index(def_s), key=f"mob-cs-{picked_emp}-{iso}")
                pick_e = c_e.selectbox("結束", _TIME_SLOTS_15M, index=_TIME_SLOTS_15M.index(def_e), key=f"mob-ce-{picked_emp}-{iso}")
                if c_go.button("套用", type="primary", width="stretch", key=f"mob-cgo-{picked_emp}-{iso}"):
                    new_shift = f"{pick_s}-{pick_e}"
                    bulk_upsert_shifts([_make_shift_entry(person, d, shop_code, pool, new_shift)])
                    st.session_state[other_open_key] = False
                    _bump_rev()
                    st.toast(f"✅ 已設定 {new_shift}")
                    st.rerun()
                if c_clr.button("清除", width="stretch", key=f"mob-cclr-{picked_emp}-{iso}"):
                    bulk_upsert_shifts([_make_shift_entry(person, d, shop_code, pool, "")])
                    st.session_state[other_open_key] = False
                    _bump_rev()
                    st.toast("已清除此格。")
                    st.rerun()


def _render_day_mode(shop_code, pool, week_dates, shop_people, by_key, usual_map, presets):
    """Mode 1B: 逐日睇人手 — instant headcount check sorted by start time + 1-tap quick edit."""
    rev = int(st.session_state.get("mob-rev") or 0)
    day_isos = [d.isoformat() for d in week_dates]
    day_lbls = {
        d.isoformat(): f"週{_WEEKDAYS_ZH[d.weekday()]} {d.month}/{d.day}" + (f" {_ph_label(d)}" if _ph_label(d) else "")
        for d in week_dates
    }
    picked_iso = st.pills(
        "選擇日期",
        options=day_isos,
        default=day_isos[0],
        format_func=lambda iso: day_lbls[iso],
        label_visibility="collapsed",
        key=f"mob-day-pick-{shop_code}-{week_dates[0].isoformat()}",
    ) or day_isos[0]
    d = date.fromisoformat(picked_iso)

    working = []
    off_list = []
    blank_list = []
    for p in shop_people:
        if not _is_employed_on(p, d):
            continue
        r = by_key.get((p["employee_no"], picked_iso))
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
            st.caption("當日暫未安排上班同事。")
        for p, cur_txt in working:
            emp = p["employee_no"]
            my_s = _person_usual_shift(p, usual_map, pool)
            opts = [""] + [my_s] + [x for x in presets if x != my_s] + list(_ALL_LEAVES)
            if cur_txt and cur_txt not in opts:
                opts.insert(1, cur_txt)
            c_nm, c_sel = st.columns([1.2, 1.5], vertical_alignment="center", wrap=False)
            tag = "兼職" if p.get("is_pt") else "全職"
            c_nm.markdown(f"**{p['display_name']}** · :gray[{tag}]")
            sk = f"mob-day-w-{emp}-{picked_iso}-{rev}"

            def _on_day_change(widget_key=sk, target_person=p):
                new_val = st.session_state.get(widget_key) or ""
                bulk_upsert_shifts([_make_shift_entry(target_person, d, shop_code, pool, new_val)])
                _bump_rev()
                st.toast(f"✅ {target_person['display_name']} → {new_val or '已清除'}")

            c_sel.selectbox(
                f"班次 {emp}",
                options=opts,
                index=opts.index(cur_txt),
                format_func=lambda v: "（清除）" if not v else v,
                label_visibility="collapsed",
                key=sk,
                on_change=_on_day_change,
            )

    with st.container(border=True):
        st.markdown(f"**🏖️ 休假／未排班（休假 {len(off_list)} 人 · 未排 {len(blank_list)} 人）**")
        if not off_list and not blank_list:
            st.caption("全員均已安排上班。")
        for p, cur_txt in off_list + blank_list:
            emp = p["employee_no"]
            my_s = _person_usual_shift(p, usual_map, pool)
            c_nm, c_btn = st.columns([1.3, 1.3], vertical_alignment="center", wrap=False)
            tag = "兼職" if p.get("is_pt") else "全職"
            status_b = f":orange-badge[{cur_txt}]" if cur_txt else ":gray[未排]"
            c_nm.markdown(f"**{p['display_name']}** ({tag}) {status_b}")
            if c_btn.button(f"改返 {my_s}", width="stretch", key=f"mob-day-add-{emp}-{picked_iso}-{rev}"):
                bulk_upsert_shifts([_make_shift_entry(p, d, shop_code, pool, my_s)])
                _bump_rev()
                st.toast(f"✅ {p['display_name']} 改返 {my_s}")
                st.rerun()


def _render_grid_mode(shop_code, pool, week_dates, shop_people, by_key, presets):
    """Mode 1C: 📊 電腦總表 — compact inline st.data_editor fallback for iPad/Desktop."""
    if not shop_people:
        st.info("本週暫時未有在職同事。")
        return

    day_cols = [f"週{_WEEKDAYS_ZH[d.weekday()]} {d.month}/{d.day}" for d in week_dates]
    day_col_to_date = dict(zip(day_cols, week_dates))
    records = []
    existing_vals = []
    for p in shop_people:
        emp = p["employee_no"]
        tag = " [兼職]" if p.get("is_pt") else ""
        row = {"同事": f"{p['display_name']}{tag}"}
        wk_hrs = 0.0
        for col, d in zip(day_cols, week_dates):
            if not _is_employed_on(p, d):
                row[col] = "已離職"
                continue
            srow = by_key.get((emp, d.isoformat()))
            txt = normalize_shift_text((srow or {}).get("shift_text") or "")
            row[col] = txt
            if txt:
                existing_vals.append(txt)
                if not is_leave_text(txt):
                    wk_hrs = round(wk_hrs + shift_hours(txt, (srow or {}).get("split_end") or ""), 2)
        row["本週時數"] = f"{int(wk_hrs)}h" if wk_hrs == int(wk_hrs) else f"{wk_hrs:g}h"
        records.append(row)

    opts = [""] + list(presets) + list(_ALL_LEAVES)
    for v in existing_vals:
        if v and v not in opts:
            opts.append(v)
    if any(r[c] == "已離職" for r in records for c in day_cols):
        opts.append("已離職")

    col_cfg = {
        "同事": st.column_config.TextColumn("同事", pinned=True, width="medium"),
        "本週時數": st.column_config.TextColumn("本週時數", width="small"),
    }
    for col in day_cols:
        col_cfg[col] = st.column_config.SelectboxColumn(col, options=opts, width="medium")

    ed_key = f"mob-grid-{shop_code}-{week_dates[0].isoformat()}"

    def _on_mob_grid_change():
        edited = (st.session_state.get(ed_key) or {}).get("edited_rows") or {}
        entries = []
        for r_idx_raw, changes in edited.items():
            idx_r = int(r_idx_raw)
            if idx_r < 0 or idx_r >= len(shop_people):
                continue
            p = shop_people[idx_r]
            for col_nm, new_val in changes.items():
                d_obj = day_col_to_date.get(col_nm)
                if d_obj is None or not _is_employed_on(p, d_obj) or str(new_val or "") == "已離職":
                    continue
                entries.append(_make_shift_entry(p, d_obj, shop_code, pool, new_val or ""))
        if entries:
            bulk_upsert_shifts(entries)
            _bump_rev()
            st.toast(f"✅ 已自動儲存（{len(entries)} 格）")

    st.data_editor(
        pd.DataFrame(records),
        key=ed_key,
        hide_index=True,
        num_rows="fixed",
        disabled=["同事", "本週時數"],
        column_config=col_cfg,
        width="stretch",
        height=min(620, 44 + len(records) * 38),
        on_change=_on_mob_grid_change,
        alt=f"{shop_label(shop_code) or shop_code} 每週總表",
    )


def _render_calendar_tab(shop_code, shop_name, pool, staff_df, cal_y, cal_m):
    """Tab 2: 🗓️ 休假月曆 — Quick Holiday/Leave Entry + Live HR Rest-Day Calendar + PDF/JPEG."""
    m_prev, m_mid, m_next = st.columns([1, 2.2, 1], vertical_alignment="center", wrap=False)
    if m_prev.button("◀ 上月", width="stretch", key=f"mob-cal-prev-{shop_code}"):
        ny, nm = _month_shift_ym(cal_y, cal_m, -1)
        st.session_state["mob-cal-ym"] = (ny, nm)
        st.rerun()
    with m_mid.container(horizontal_alignment="center"):
        st.markdown(f"**{cal_y}年{cal_m}月 · 休假月曆**")
    if m_next.button("下月 ▶", width="stretch", key=f"mob-cal-next-{shop_code}"):
        ny, nm = _month_shift_ym(cal_y, cal_m, 1)
        st.session_state["mob-cal-ym"] = (ny, nm)
        st.rerun()

    include_pt = st.toggle(
        "包含兼職 (PT) 休假紀錄",
        value=bool(st.session_state.get("mob-include-pt-val", False)),
        key="mob-cal-pt-toggle",
    )
    st.session_state["mob-include-pt-val"] = include_pt

    first_day = date(cal_y, cal_m, 1)
    last_day = date(cal_y, cal_m, calendar.monthrange(cal_y, cal_m)[1])
    raw_month_shifts = load_month_shifts(cal_y, cal_m, pool=pool)
    month_people = _load_shop_people_for_range(staff_df, shop_code, pool, first_day, raw_month_shifts)
    month_emp_set = {p["employee_no"] for p in month_people}
    month_shifts = _filter_shop_shifts(raw_month_shifts, shop_code, month_emp_set)

    # 2 Prominent HR Export Buttons right at top
    cal_scope_tag = "全員" if include_pt else "全職"
    cal_fname_base = f"{shop_name}_{cal_y}年{cal_m:02d}月_{cal_scope_tag}休假月曆"
    e1, e2 = st.columns(2, wrap=False)
    e1.download_button(
        "📄 下載休假月曆 (A4 PDF · 交 HR)",
        data=lambda: render_monthly_leave_calendar_pdf(
            cal_y, cal_m, shop_code, month_people, month_shifts, include_pt=include_pt
        ),
        file_name=f"{cal_fname_base}.pdf",
        mime="application/pdf",
        type="primary",
        width="stretch",
        on_click="ignore",
        key=f"mob-cal-pdf-{shop_code}-{cal_y}-{cal_m}-{include_pt}",
    )
    e2.download_button(
        "🖼️ 下載月曆圖片 (JPEG · 發 HR)",
        data=lambda: render_monthly_leave_calendar_jpeg(
            cal_y, cal_m, shop_code, month_people, month_shifts, include_pt=include_pt
        ),
        file_name=f"{cal_fname_base}.jpg",
        mime="image/jpeg",
        width="stretch",
        on_click="ignore",
        key=f"mob-cal-jpg-{shop_code}-{cal_y}-{cal_m}-{include_pt}",
    )

    # 🏖️ Quick Holiday/Leave Entry right above the live calendar!
    with st.container(border=True):
        st.markdown("**🏖️ 快速登記同事假期**（同事報假即刻記錄並即時更新月曆）")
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
            default_d = date.today() if (date.today().year == cal_y and date.today().month == cal_m) else first_day
            d_c1, d_c2 = st.columns(2, wrap=False)
            start_d = d_c1.date_input(
                "開始日期",
                value=default_d,
                min_value=first_day,
                max_value=last_day,
                key=f"mob-qleave-start-{shop_code}-{cal_y}-{cal_m}",
            )
            end_d = d_c2.date_input(
                "結束日期",
                value=start_d,
                min_value=first_day,
                max_value=last_day,
                key=f"mob-qleave-end-{shop_code}-{cal_y}-{cal_m}",
            )
            leave_kind = st.segmented_control(
                "假期類別",
                options=list(_ALL_LEAVES),
                default="休假",
                key=f"mob-qleave-kind-{shop_code}-{cal_y}-{cal_m}",
            ) or "休假"

            b_add, b_clr = st.columns([1.4, 1.0], wrap=False)
            if b_add.button("✅ 登記假期", type="primary", width="stretch", key=f"mob-qleave-save-{shop_code}-{cal_y}-{cal_m}"):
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
                        _bump_rev()
                        st.toast(f"✅ 已為 {person['display_name']} 登記 {len(entries)} 日「{leave_kind}」！")
                        st.rerun()
                    else:
                        st.warning("所選日期已超出此同事在職期間（已離職或未入職）。")
            if b_clr.button("🗑️ 清除該段假期", width="stretch", key=f"mob-qleave-clr-{shop_code}-{cal_y}-{cal_m}"):
                if end_d < start_d:
                    st.warning("結束日期不能早於開始日期。")
                else:
                    person = by_emp[q_emp]
                    entries = []
                    cur = start_d
                    while cur <= end_d:
                        entries.append(_make_shift_entry(person, cur, shop_code, pool, ""))
                        cur += timedelta(days=1)
                    bulk_upsert_shifts(entries)
                    _bump_rev()
                    st.toast(f"已清除 {person['display_name']} 所選日期紀錄。")
                    st.rerun()

    # Live High-Res Calendar Image Preview
    st.caption("👇 全月休假月曆即時預覽（手機上可長按圖片儲存或轉發 HR）：")
    cal_jpg = render_monthly_leave_calendar_jpeg(
        cal_y, cal_m, shop_code, month_people, month_shifts, include_pt=include_pt
    )
    st.image(cal_jpg, width="stretch", alt=f"{shop_name} {cal_y}年{cal_m}月 全員休假月曆")

    # Compact Interactive Monthly Leave Summary Table
    sum_rows = summarize_month_roster(cal_y, cal_m, shop_code, month_people, month_shifts, include_pt=include_pt)
    if sum_rows:
        st.markdown(f"**{cal_y}年{cal_m}月 假期統計**")
        df_sum = pd.DataFrame(
            [
                {
                    "同事": r["name"],
                    "類別": "兼職" if r["is_pt"] else "全職",
                    "休假": r["rest"],
                    "年假": r["al"],
                    "病假": r["sick"],
                    "勞工假": r["sh"],
                    "其他": r["other"],
                    "合計假": r["total_off"],
                    "上班日": r["work_days"],
                }
                for r in sum_rows
            ]
        )
        st.dataframe(
            df_sum,
            hide_index=True,
            width="stretch",
            alt=f"{shop_name} {cal_y}年{cal_m}月 全月假期統計表",
        )


def _render_export_tab(shop_code, shop_name, pool, staff_df, monday, week_dates, cal_y, cal_m):
    """Tab 3: 📤 匯出／分享 — Weekly Roster, Full-Month Roster, and HR Rest-Day Calendar in one screen."""
    # 1. Weekly Roster Export Card
    with st.container(border=True):
        st.markdown("**📅 1. 每週更表（發團隊 WhatsApp 群組／列印）**")
        w1, w2, w3 = st.columns([1, 2.2, 1], vertical_alignment="center", wrap=False)
        if w1.button("◀ 上週", width="stretch", key=f"mob-exp-wprev-{shop_code}"):
            st.session_state["roster-monday"] = (monday - timedelta(days=7)).isoformat()
            st.rerun()
        sun = week_dates[-1]
        with w2.container(horizontal_alignment="center"):
            st.markdown(f"**{monday.month}/{monday.day}（一）– {sun.month}/{sun.day}（日）**")
        if w3.button("下週 ▶", width="stretch", key=f"mob-exp-wnext-{shop_code}"):
            st.session_state["roster-monday"] = (monday + timedelta(days=7)).isoformat()
            st.rerun()

        raw_wk = load_shifts(week_dates[0].isoformat(), week_dates[-1].isoformat(), pool=pool)
        wk_people = _load_shop_people_for_range(staff_df, shop_code, pool, week_dates[0], raw_wk)
        wk_shifts = _filter_shop_shifts(raw_wk, shop_code, {p["employee_no"] for p in wk_people})
        span_str = f"{monday.month}月{monday.day}日-{sun.month}月{sun.day}日"

        b1, b2 = st.columns(2, wrap=False)
        b1.download_button(
            "🖼️ 每週更表圖片 (JPEG)",
            data=lambda: render_roster_week_jpeg(
                wk_people, week_dates, wk_shifts, focus_shop=shop_code, title_override=f"{shop_name} · 每週更表"
            ),
            file_name=f"{shop_name}_每週更表_{span_str}.jpg",
            mime="image/jpeg",
            type="primary",
            width="stretch",
            on_click="ignore",
            key=f"mob-exp-wjpg-{shop_code}-{monday.isoformat()}",
        )
        b2.download_button(
            "📄 每週更表 (A4 PDF)",
            data=lambda: render_all_shops_overview_pdf(
                wk_people, week_dates, wk_shifts, [shop_code], title_override=f"{shop_name} · 每週更表"
            ),
            file_name=f"{shop_name}_每週更表_{span_str}.pdf",
            mime="application/pdf",
            width="stretch",
            on_click="ignore",
            key=f"mob-exp-wpdf-{shop_code}-{monday.isoformat()}",
        )

        prev_exp = st.expander("👁️ 預覽本週圖片及 WhatsApp 文字", on_change="rerun")
        if prev_exp.open:
            with prev_exp:
                st.image(
                    render_roster_week_jpeg(
                        wk_people, week_dates, wk_shifts, focus_shop=shop_code, title_override=f"{shop_name} · 每週更表"
                    ),
                    width="stretch",
                    alt=f"{shop_name} {span_str} 每週更表",
                )
                st.code(format_whatsapp_shop_week(shop_code, week_dates, wk_shifts), language="text")

    # Shared Month Picker for Cards 2 & 3
    m1, m2, m3 = st.columns([1, 2.2, 1], vertical_alignment="center", wrap=False)
    if m1.button("◀ 上月", width="stretch", key=f"mob-exp-mprev-{shop_code}"):
        st.session_state["mob-cal-ym"] = _month_shift_ym(cal_y, cal_m, -1)
        st.rerun()
    with m2.container(horizontal_alignment="center"):
        st.markdown(f"**月度匯出月份：{cal_y}年{cal_m}月**")
    if m3.button("下月 ▶", width="stretch", key=f"mob-exp-mnext-{shop_code}"):
        st.session_state["mob-cal-ym"] = _month_shift_ym(cal_y, cal_m, 1)
        st.rerun()

    first_day = date(cal_y, cal_m, 1)
    m_info = parse_month(f"{cal_y:04d}-{cal_m:02d}")
    raw_m = load_month_shifts(cal_y, cal_m, pool=pool)
    m_people = _load_shop_people_for_range(staff_df, shop_code, pool, first_day, raw_m)
    m_shifts = _filter_shop_shifts(raw_m, shop_code, {p["employee_no"] for p in m_people})

    # 2. Full-Month Roster Export Card
    with st.container(border=True):
        st.markdown(f"**🗓️ 2. 全月更表（{cal_y}年{cal_m}月 · 完整多週 + 公眾假期紅字 + 每人總時數）**")
        d1, d2, d3 = st.columns(3, wrap=False)
        d1.download_button(
            "📄 全月 PDF",
            data=lambda: render_monthly_roster_pdf(cal_y, cal_m, shop_code, m_people, m_shifts),
            file_name=f"{shop_name}_{cal_y}年{cal_m:02d}月_全月更表.pdf",
            mime="application/pdf",
            type="primary",
            width="stretch",
            on_click="ignore",
            key=f"mob-exp-mpdf-{shop_code}-{cal_y}-{cal_m}",
        )
        d2.download_button(
            "🖼️ 全月 JPEG",
            data=lambda: render_monthly_roster_jpeg(cal_y, cal_m, shop_code, m_people, m_shifts),
            file_name=f"{shop_name}_{cal_y}年{cal_m:02d}月_全月更表.jpg",
            mime="image/jpeg",
            width="stretch",
            on_click="ignore",
            key=f"mob-exp-mjpg-{shop_code}-{cal_y}-{cal_m}",
        )
        d3.download_button(
            "📊 Excel (.xlsx)",
            data=lambda: build_shop_workbook_bytes(m_info, shop_code, m_shifts, staff_list=m_people),
            file_name=f"{shop_code}_roaster_{cal_y}_{m_info['month_token']}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            width="stretch",
            on_click="ignore",
            key=f"mob-exp-mxlsx-{shop_code}-{cal_y}-{cal_m}",
        )

    # 3. HR Rest-Day Calendar Export Card
    with st.container(border=True):
        st.markdown(f"**🏖️ 3. HR 全員休假月曆（{cal_y}年{cal_m}月 · 1 頁 A4 交人事部）**")
        inc_pt = st.toggle(
            "包含兼職 (PT)",
            value=bool(st.session_state.get("mob-include-pt-val", False)),
            key="mob-exp-pt-toggle",
        )
        st.session_state["mob-include-pt-val"] = inc_pt
        scope_tag = "全員" if inc_pt else "全職"
        h1, h2 = st.columns(2, wrap=False)
        h1.download_button(
            "📄 休假月曆 (A4 PDF)",
            data=lambda: render_monthly_leave_calendar_pdf(
                cal_y, cal_m, shop_code, m_people, m_shifts, include_pt=inc_pt
            ),
            file_name=f"{shop_name}_{cal_y}年{cal_m:02d}月_{scope_tag}休假月曆.pdf",
            mime="application/pdf",
            type="primary",
            width="stretch",
            on_click="ignore",
            key=f"mob-exp-hpdf-{shop_code}-{cal_y}-{cal_m}-{inc_pt}",
        )
        h2.download_button(
            "🖼️ 休假月曆 (JPEG)",
            data=lambda: render_monthly_leave_calendar_jpeg(
                cal_y, cal_m, shop_code, m_people, m_shifts, include_pt=inc_pt
            ),
            file_name=f"{shop_name}_{cal_y}年{cal_m:02d}月_{scope_tag}休假月曆.jpg",
            mime="image/jpeg",
            width="stretch",
            on_click="ignore",
            key=f"mob-exp-hjpg-{shop_code}-{cal_y}-{cal_m}-{inc_pt}",
        )


def render_scoped_manager_roster(mgr_shops, staff_df, info):
    """Main entrypoint for scoped `roster_manager` phone-first scheduling workspace."""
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

    # Compact mobile header (zero sidebar, full screen width)
    st.markdown(f"### 🥖 {shop_name} · 排更管理")
    st.caption("選完班次即時自動儲存，並自動同步考勤與出糧系統。")

    # Default scheduling week -> next Monday; calendar month -> week's primary Thursday month
    if "roster-monday" not in st.session_state:
        st.session_state["roster-monday"] = next_week_monday().isoformat()
    monday = date.fromisoformat(st.session_state["roster-monday"])
    week_dates = full_week_dates(monday)
    primary_date = week_dates[3]

    if "mob-cal-ym" not in st.session_state:
        st.session_state["mob-cal-ym"] = (primary_date.year, primary_date.month)
    cal_y, cal_m = st.session_state["mob-cal-ym"]

    # Clean 3-tab top switcher (only active tab executes -> blazing fast on mobile!)
    tab = st.segmented_control(
        "功能分頁",
        options=["schedule", "calendar", "export"],
        default="schedule",
        format_func=lambda k: {"schedule": "📱 排更", "calendar": "🗓️ 休假月曆", "export": "📤 匯出／分享"}[k],
        label_visibility="collapsed",
        width="stretch",
        key="mob-main-tab",
    ) or "schedule"

    if tab == "calendar":
        _render_calendar_tab(shop_code, shop_name, pool, staff_df, cal_y, cal_m)
        return

    if tab == "export":
        _render_export_tab(shop_code, shop_name, pool, staff_df, monday, week_dates, cal_y, cal_m)
        return

    # --- Tab 1: 📱 排更 ---
    # 1. Week Navigator (stays on 1 horizontal line even on 375px phone!)
    w1, w2, w3 = st.columns([1, 2.2, 1], vertical_alignment="center", wrap=False)
    if w1.button("◀ 上週", width="stretch", key="mob-prev-wk"):
        new_mon = monday - timedelta(days=7)
        st.session_state["roster-monday"] = new_mon.isoformat()
        st.session_state["mob-cal-ym"] = ((new_mon + timedelta(days=3)).year, (new_mon + timedelta(days=3)).month)
        st.rerun()
    sun = week_dates[-1]
    with w2.container(horizontal_alignment="center"):
        st.markdown(f"**{monday.month}/{monday.day} – {sun.month}/{sun.day}** · {primary_date.year}年{primary_date.month}月")
    if w3.button("下週 ▶", width="stretch", key="mob-next-wk"):
        new_mon = monday + timedelta(days=7)
        st.session_state["roster-monday"] = new_mon.isoformat()
        st.session_state["mob-cal-ym"] = ((new_mon + timedelta(days=3)).year, (new_mon + timedelta(days=3)).month)
        st.rerun()

    # Load active staff, current week shifts, and personal usual shifts
    raw_week_shifts = load_shifts(week_dates[0].isoformat(), week_dates[-1].isoformat(), pool=pool)
    shop_people = _load_shop_people_for_range(staff_df, shop_code, pool, week_dates[0], raw_week_shifts)
    shop_emp_set = {p["employee_no"] for p in shop_people}
    week_shifts = _filter_shop_shifts(raw_week_shifts, shop_code, shop_emp_set)
    by_key = {(r["employee_no"], r["work_date"]): r for r in week_shifts}
    usual_map = infer_usual_shifts_for_shop(
        shop_code, shop_people, ref_year=primary_date.year, ref_month=primary_date.month, lookback_months=2
    )
    presets = _shop_presets(pool, usual_map)

    # 2. 1-Tap Quick-Fill Bar
    q1, q2 = st.columns(2, wrap=False)
    if q1.button("📋 照抄上週更表", width="stretch", key=f"mob-copy-prev-{shop_code}-{monday.isoformat()}"):
        copied = _copy_shop_prev_week(monday - timedelta(days=7), monday, shop_code, pool, shop_people, by_key)
        if copied:
            _bump_rev()
            st.toast(f"✅ 已照抄上週 {copied} 筆更表！")
            st.rerun()
        else:
            st.info("上週暫未有可照抄的新更表（或本週已排滿）。")
    if q2.button("✨ 預填全職常用更", width="stretch", key=f"mob-prefill-ft-{shop_code}-{monday.isoformat()}"):
        entries = []
        for p in shop_people:
            if p.get("is_pt"):
                continue
            my_s = _person_usual_shift(p, usual_map, pool)
            for d in week_dates:
                if not _is_employed_on(p, d):
                    continue
                if (p["employee_no"], d.isoformat()) in by_key:
                    continue
                entries.append(_make_shift_entry(p, d, shop_code, pool, my_s))
        if entries:
            bulk_upsert_shifts(entries)
            _bump_rev()
            st.toast(f"✅ 已預填全職常用更（{len(entries)} 格），直接點休假即可！")
            st.rerun()
        else:
            st.toast("全部全職同事本週每日均已排好。")

    # 3. Compact 7-Day Live Headcount Strip
    st.html(_mobile_headcount_strip_html(week_dates, week_shifts, shop_code))

    # 4. Scheduling Sub-Mode Switcher
    mode = st.segmented_control(
        "排更模式",
        options=["staff", "day", "grid"],
        default="staff",
        format_func=lambda k: {"staff": "👤 逐個同事排", "day": "📅 逐日睇人手", "grid": "📊 電腦總表"}[k],
        label_visibility="collapsed",
        width="stretch",
        key="mob-sched-mode",
    ) or "staff"

    if mode == "staff":
        _render_staff_mode(shop_code, pool, week_dates, shop_people, by_key, usual_map, presets)
    elif mode == "day":
        _render_day_mode(shop_code, pool, week_dates, shop_people, by_key, usual_map, presets)
    else:
        _render_grid_mode(shop_code, pool, week_dates, shop_people, by_key, presets)
