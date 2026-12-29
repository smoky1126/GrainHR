"""Whole-month, ultra-simple iPhone-first scoped manager workspace (v1.18.1).

Built for a busy workshop manager on an iPhone (375px+ viewport, zero horizontal scroll):
- Flat 3-tab layout (no nested tabs!): 👆 點假排更 | 📊 全月總表 | 🖼️ 存圖
- Compact 1-tap staff pills (no dropdown scrolling!) with live holiday/work count badges.
- FT staff default to working their fixed shift all month -> just tap holiday dates on a 7-col calendar!
  First holiday tap auto-fills all FT working days for that month (zero extra setup clicks).
- PT staff start blank (Option A) -> just tap the dates they reported available!
- Classic Google-Sheet-style whole-month stacked weekly table (`📊 全月總表`) 1 tap away.
- iPhone Camera Roll JPEG-only exports (`🖼️ 存圖` -> long-press straight to Photos).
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
    holiday_cover_rules,
    holiday_cover_warnings,
    is_leave_text,
    load_month_shifts,
    load_shifts,
    month_weeks,
    normalize_shift_text,
    pool_for_shop,
    reconcile_holiday_cover,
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

# Scoped mobile CSS: fits all 7 Mon-Sun calendar cells edge-to-edge on any phone (320px+)
# inside st.grid(7, min_column_width=32, gap=(4, 4)) with zero sideways scroll.
_MOBILE_CAL_CSS = """
<style>
.mob-wd-hdr {
  display: grid;
  grid-template-columns: repeat(7, minmax(32px, 1fr));
  gap: 4px;
  text-align: center;
  font-weight: 700;
  font-size: 13px;
  line-height: 22px;
  margin: 2px 0 6px;
}
.st-key-mob-cal-wrap button {
  padding: 3px 1px !important;
  min-width: 0 !important;
  min-height: 44px !important;
  line-height: 1.15 !important;
  font-size: 13px !important;
  border-radius: 9px !important;
}
.st-key-mob-cal-wrap button p {
  font-size: 13px !important;
  line-height: 1.15 !important;
  margin: 0 !important;
}
</style>
"""


def _weekday_header_html():
    cells = []
    for i, wd in enumerate(_WEEKDAYS_ZH):
        col = "#C62828" if i == 6 else ("#B85D19" if i == 5 else "#2B2520")
        cells.append(f'<div style="color:{col};">{wd}</div>')
    return _MOBILE_CAL_CSS + f'<div class="mob-wd-hdr">{"".join(cells)}</div>'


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


def _short_person_name(person):
    zh = str(person.get("name_zh") or "").strip()
    return zh or str(person.get("display_name") or person.get("employee_no") or "").strip()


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


def _blank_ft_entries(year, month, shop_code, pool, shop_people, by_key, usual_map, *, skip_key=None):
    """Build entries for all blank FT employed days in `(year, month)` so any edit completes the team."""
    last_day = calendar.monthrange(year, month)[1]
    entries = []
    for p in shop_people:
        if p.get("is_pt"):
            continue
        emp = p["employee_no"]
        my_s = _person_usual_shift(p, usual_map, pool)
        for day_num in range(1, last_day + 1):
            d = date(year, month, day_num)
            iso = d.isoformat()
            if skip_key == (emp, iso) or not _is_employed_on(p, d):
                continue
            r = by_key.get((emp, iso))
            if r and str(r.get("shift_text") or "").strip():
                continue
            entries.append(_make_shift_entry(p, d, shop_code, pool, my_s))
    return entries


def _effective_month_shifts(year, month, shop_code, pool, shop_people, month_shifts, usual_map):
    """Return `(effective_shifts, effective_by_key)` where active FT staff default to working their
    fixed shift on every employed day that has no explicit record yet (PTs stay blank per Option A).

    Guarantees 100% consistency across the tap calendar, Google-Sheet monthly table, daily coverage,
    and all 3 JPEG exports without writing to `roster.db` on read-only views.
    """
    raw_by_key = {(r["employee_no"], r["work_date"]): r for r in (month_shifts or [])}
    synth = _blank_ft_entries(year, month, shop_code, pool, shop_people, raw_by_key, usual_map)
    eff_shifts = list(month_shifts or []) + synth
    eff_by_key = dict(raw_by_key)
    for row in synth:
        eff_by_key[(row["employee_no"], row["work_date"])] = row
    return eff_shifts, eff_by_key


def _leave_short_tag(txt):
    for k, short in _LEAVE_SHORT.items():
        if k in txt:
            return short
    return "假"


def _save_with_cover(cal_y, cal_m, shop_code, pool, shop_people, raw_by_key, eff_by_key, usual_map, pending_edits):
    """Apply holiday auto-cover rules on `pending_edits`, fill any blank FT days, and save atomically."""
    final_edits, auto_notes, warn_notes = reconcile_holiday_cover(
        shop_code,
        shop_people,
        eff_by_key,
        pending_edits,
        usual_map,
        pool=pool,
    )
    touched = {(e["employee_no"], e["work_date"]) for e in final_edits}
    base_ft = [
        e
        for e in _blank_ft_entries(cal_y, cal_m, shop_code, pool, shop_people, raw_by_key, usual_map)
        if (e["employee_no"], e["work_date"]) not in touched
    ]
    bulk_upsert_shifts(base_ft + final_edits)
    return auto_notes, warn_notes


def _cover_rule_caption(shop_code, person, shop_people, usual_map, pool):
    """Return a concise 1-line auto-cover hint if `person` participates in shop cover rules."""
    rules = holiday_cover_rules(shop_code)
    if not rules:
        return ""
    emp = person["employee_no"]
    by_emp = {p["employee_no"]: p for p in shop_people}
    as_off = [r for r in rules if r["off"] == emp and r["cover"] in by_emp]
    if as_off:
        parts = []
        for r in as_off:
            c_nm = _short_person_name(by_emp[r["cover"]])
            sh = r.get("shift") or _person_usual_shift(person, usual_map, pool)
            lbl = f"（{r['label']}）" if r.get("label") else ""
            parts.append(f"{c_nm} 頂 `{sh}`{lbl}")
        return f"🔁 放假時自動安排 {'、'.join(parts)}"
    as_cover = [r for r in rules if r["cover"] == emp and r["off"] in by_emp]
    if as_cover:
        parts = []
        for r in as_cover:
            o_nm = _short_person_name(by_emp[r["off"]])
            sh = r.get("shift") or _person_usual_shift(by_emp[r["off"]], usual_map, pool)
            parts.append(f"{o_nm} 放假 → `{sh}`")
        return f"🔁 自動頂更：{' · '.join(parts)}"
    return ""


def _render_cover_warnings(shop_code, pool, cal_y, cal_m, shop_people, by_key, usual_map):
    last_day = calendar.monthrange(cal_y, cal_m)[1]
    dates = [date(cal_y, cal_m, dn) for dn in range(1, last_day + 1)]
    warns = holiday_cover_warnings(shop_code, dates, shop_people, by_key, usual_map, pool=pool)
    if warns:
        st.warning("\n".join(f"- {w}" for w in warns[:6]) + (f"\n- 等共 {len(warns)} 日" if len(warns) > 6 else ""), title="早更頂更提醒")


def _render_fixed_shifts_expander(shop_code, pool, cal_y, cal_m, shop_people, by_key, usual_map, presets):
    """Quiet bottom expander so permanent fixed-shift changes stay out of the thumb area."""
    exp = st.expander("⚙️ 修改每人固定返工時間", on_change="rerun")
    if not exp.open:
        return
    with exp:
        st.caption("全職預設全月按此時間上班（點假即休）；兼職點選返工日子時自動填入此時間。")
        new_map = {}
        for p in shop_people:
            emp = p["employee_no"]
            cur = _person_usual_shift(p, usual_map, pool)
            opts = [cur] + [x for x in presets if x != cur] + ["__custom__"]
            kind = "PT" if p.get("is_pt") else "全職"
            c_nm, c_sel = st.columns([1.1, 1.4], vertical_alignment="center", wrap=False)
            c_nm.markdown(f"**{_short_person_name(p)}** · :gray[{kind}]")
            picked = c_sel.selectbox(
                f"固定更 {emp}",
                options=opts,
                index=0,
                format_func=lambda v: "🕒 自訂開始／結束" if v == "__custom__" else v,
                label_visibility="collapsed",
                key=f"mob-defshift-{shop_code}-{emp}",
            )
            if picked == "__custom__":
                def_s, def_e = (cur.split("-", 1) if "-" in cur else ("07:00", "16:30"))
                idx_s = _TIME_SLOTS_15M.index(def_s) if def_s in _TIME_SLOTS_15M else _TIME_SLOTS_15M.index("07:00")
                idx_e = _TIME_SLOTS_15M.index(def_e) if def_e in _TIME_SLOTS_15M else _TIME_SLOTS_15M.index("16:30")
                tc1, tc2 = st.columns(2, wrap=False)
                cs = tc1.selectbox(f"{_short_person_name(p)} 開始", _TIME_SLOTS_15M, index=idx_s, key=f"mob-defs-{shop_code}-{emp}")
                ce = tc2.selectbox(f"{_short_person_name(p)} 結束", _TIME_SLOTS_15M, index=idx_e, key=f"mob-defe-{shop_code}-{emp}")
                picked = f"{cs}-{ce}"
            new_map[emp] = picked
        also_update_month = st.checkbox(
            f"同時更新 {cal_m}月已填的舊固定時間（不影響假期或特別更）",
            value=True,
            key=f"mob-defshift-apply-{shop_code}-{cal_y}-{cal_m}",
        )
        if st.button("💾 儲存固定時間", type="primary", width="stretch", key=f"mob-save-defshifts-{shop_code}"):
            save_staff_default_shifts(shop_code, new_map)
            updated_cells = 0
            if also_update_month:
                last_day = calendar.monthrange(cal_y, cal_m)[1]
                entries = []
                for p in shop_people:
                    emp = p["employee_no"]
                    old_s = _person_usual_shift(p, usual_map, pool)
                    new_s = new_map.get(emp) or old_s
                    if new_s == old_s:
                        continue
                    for dn in range(1, last_day + 1):
                        d = date(cal_y, cal_m, dn)
                        r = by_key.get((emp, d.isoformat()))
                        if r and normalize_shift_text(r.get("shift_text") or "") == old_s:
                            entries.append(_make_shift_entry(p, d, shop_code, pool, new_s))
                if entries:
                    updated_cells = bulk_upsert_shifts(entries)
            msg = f"✅ 已儲存固定時間（並同步更新本月 {updated_cells} 格）！" if updated_cells else "✅ 已儲存！以後每月自動套用。"
            st.toast(msg)
            st.rerun()


def _render_tap_schedule_tab(shop_code, pool, cal_y, cal_m, shop_people, raw_by_key, by_key, usual_map, presets):
    """Tab 1: 👆 點假排更 — 1-tap staff pills + 1-tap edge-to-edge 31-day iPhone calendar."""
    if not shop_people:
        st.info("本月暫無在職同事。")
        return

    last_day = calendar.monthrange(cal_y, cal_m)[1]
    emp_ids = [p["employee_no"] for p in shop_people]
    by_emp = {p["employee_no"]: p for p in shop_people}

    def _person_counts(emp):
        p = by_emp[emp]
        w_n = off_n = blank_n = 0
        for dn in range(1, last_day + 1):
            d = date(cal_y, cal_m, dn)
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

    def _pill_label(emp):
        p = by_emp[emp]
        short_nm = _short_person_name(p)
        w_n, off_n, _blank_n = _person_counts(emp)
        if p.get("is_pt"):
            return f"{short_nm}(PT·{w_n}日)" if w_n > 0 else f"{short_nm}(PT)"
        return f"{short_nm} 休{off_n}" if off_n > 0 else short_nm

    # 1-Tap Staff Pills (zero iOS dropdown scrolling — see the whole team at once!)
    sel_key = f"mob-cal-emp-{shop_code}"
    default_emp = st.session_state.get(sel_key)
    if default_emp not in emp_ids:
        default_emp = emp_ids[0]
    picked_emp = st.pills(
        "點選同事",
        options=emp_ids,
        default=default_emp,
        format_func=_pill_label,
        label_visibility="collapsed",
        key=f"mob-emp-pills-{shop_code}",
    ) or default_emp
    st.session_state[sel_key] = picked_emp

    person = by_emp[picked_emp]
    is_pt = bool(person.get("is_pt"))
    my_shift = _person_usual_shift(person, usual_map, pool)

    # Compact 1-tap action brush (short labels so all options stay compact on narrow phones)
    if is_pt:
        brush_opts = ["work", "休假", "custom"]
        brush_lbls = {"work": f"✅ 返工 ({my_shift})", "休假": "休假", "custom": "🕒 改時間"}
        brush_key = f"mob-brush-pt-{shop_code}"
        default_brush = "work"
    else:
        brush_opts = ["休假", "年假", "病假", "勞工假", "custom"]
        brush_lbls = {"休假": "休假", "年假": "年假", "病假": "病假", "勞工假": "勞工", "custom": "🕒 改時間"}
        brush_key = f"mob-brush-ft-{shop_code}"
        default_brush = "休假"

    brush = st.segmented_control(
        "點選動作",
        options=brush_opts,
        default=default_brush,
        format_func=lambda k: brush_lbls[k],
        label_visibility="collapsed",
        width="stretch",
        wrap=True,
        key=brush_key,
    ) or default_brush

    custom_shift_val = my_shift
    if brush == "custom":
        with st.container(border=True):
            c_opts = list(presets) + ["生日假", "無薪假", "__pick__"]
            default_c = next((x for x in presets if x != my_shift), presets[0] if presets else "__pick__")
            picked_c = st.pills(
                "點選新時間（再點下面日期即可套用）",
                options=c_opts,
                default=default_c,
                format_func=lambda v: "🕒 自訂開始／結束" if v == "__pick__" else v,
                key=f"mob-custom-pills-{shop_code}-{picked_emp}",
            ) or default_c
            if picked_c == "__pick__":
                t1, t2 = st.columns(2, wrap=False)
                s_t = t1.selectbox("開始", _TIME_SLOTS_15M, index=_TIME_SLOTS_15M.index("07:00"), key=f"mob-ct-s-{picked_emp}")
                e_t = t2.selectbox("結束", _TIME_SLOTS_15M, index=_TIME_SLOTS_15M.index("16:30"), key=f"mob-ct-e-{picked_emp}")
                custom_shift_val = f"{s_t}-{e_t}"
            else:
                custom_shift_val = picked_c

    if brush == "custom":
        st.caption(f"🕒 點選下面日期即可將 **{_short_person_name(person)}** 改做 **`{custom_shift_val}`**（再點還原）")
    elif is_pt:
        st.caption(f"👆 點選 **{_short_person_name(person)}** 報返工日子（亮色 = `{my_shift}`，再點取消）")
    else:
        st.caption(f"👆 **{_short_person_name(person)}** 預設全月返 `{my_shift}` — 直接點選放假日子即可")
    cover_hint = _cover_rule_caption(shop_code, person, shop_people, usual_map, pool)
    if cover_hint:
        st.caption(cover_hint)

    # Edge-to-edge 7-column iPhone Mon-Sun Calendar: separate pixel-aligned weekday header
    # above the button st.grid so Week 1 Fri-Sun NEVER collides with weekday labels!
    st.html(_weekday_header_html())
    weeks = month_weeks(cal_y, cal_m)
    with st.grid(7, min_column_width=32, wrap=False, gap=(4, 4), key="mob-cal-wrap"):
        for week in weeks:
            for d in week[:7]:
                if d is None:
                    st.empty()
                    continue
                iso = d.isoformat()
                ph = _ph_label(d)
                day_str = f":red[{d.day}]" if (ph or d.weekday() == 6) else f"{d.day}"
                if not _is_employed_on(person, d):
                    st.button(f"{d.day}  \n離", disabled=True, width="stretch", key=f"mob-calbtn-{picked_emp}-{iso}")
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
                        btn_lbl = f"{day_str}  \n·"
                        btn_type = "secondary"
                else:
                    if cur_txt and is_leave_text(cur_txt):
                        btn_lbl = f"{d.day}  \n{_leave_short_tag(cur_txt)}"
                        btn_type = "primary"
                    elif cur_txt and cur_txt != my_shift:
                        btn_lbl = f"{day_str}  \n{cur_txt.split('-')[0]}"
                        btn_type = "secondary"
                    else:
                        btn_lbl = f"{day_str}  \n✓"
                        btn_type = "secondary"

                help_txt = (
                    f"{d.month}/{d.day}（週{_WEEKDAYS_ZH[d.weekday()]}）"
                    + (f" {ph}" if ph else "")
                    + f" · {cur_txt or ('預設 ' + my_shift if not is_pt else '唔返')}"
                )
                if st.button(btn_lbl, type=btn_type, width="stretch", help=help_txt, key=f"mob-calbtn-{picked_emp}-{iso}"):
                    if is_pt:
                        if brush == "work":
                            new_val = "" if (cur_txt and not is_leave_text(cur_txt)) else my_shift
                        elif brush == "custom":
                            new_val = "" if cur_txt == custom_shift_val else custom_shift_val
                        else:
                            new_val = "" if cur_txt == brush else brush
                    else:
                        if brush == "custom":
                            new_val = my_shift if cur_txt == custom_shift_val else custom_shift_val
                        else:
                            new_val = my_shift if cur_txt == brush else brush
                    pending = [_make_shift_entry(person, d, shop_code, pool, new_val)]
                    auto_notes, warn_notes = _save_with_cover(
                        cal_y, cal_m, shop_code, pool, shop_people, raw_by_key, by_key, usual_map, pending
                    )
                    suffix = f"（{'；'.join(auto_notes)}）" if auto_notes else ""
                    st.toast(f"✅ {_short_person_name(person)} {d.month}/{d.day} → {new_val or '唔返'}{suffix}")
                    for wn in warn_notes[:2]:
                        st.toast(f"⚠️ {wn}")
                    st.rerun()

    # Show live holiday cover conflict / uncovered-shift alerts right below the calendar
    _render_cover_warnings(shop_code, pool, cal_y, cal_m, shop_people, by_key, usual_map)

    # Show any custom non-default shift times for this person cleanly right below the calendar
    custom_day_notes = []
    for dn in range(1, last_day + 1):
        d = date(cal_y, cal_m, dn)
        if not _is_employed_on(person, d):
            continue
        r = by_key.get((picked_emp, d.isoformat()))
        t_val = normalize_shift_text((r or {}).get("shift_text") or "")
        if t_val and not is_leave_text(t_val) and t_val != my_shift:
            custom_day_notes.append(f"{d.month}/{d.day} ({t_val})")
    if custom_day_notes:
        st.caption(f"🕒 **{_short_person_name(person)} 特別時間：** {' · '.join(custom_day_notes)}")

    # Live FT multi-person holiday overlap heads-up right below the calendar!
    overlap_notes = []
    for dn in range(1, last_day + 1):
        d = date(cal_y, cal_m, dn)
        iso = d.isoformat()
        ft_off_names = [
            _short_person_name(p)
            for p in shop_people
            if not p.get("is_pt")
            and _is_employed_on(p, d)
            and (r := by_key.get((p["employee_no"], iso)))
            and is_leave_text(r.get("shift_text") or "")
        ]
        if len(ft_off_names) >= 2:
            overlap_notes.append(f"{d.month}/{d.day}（{'、'.join(ft_off_names)}）")
    if overlap_notes:
        shown_ov = " · ".join(overlap_notes[:6]) + (f" 等 {len(overlap_notes)} 日" if len(overlap_notes) > 6 else "")
        st.caption(f"⚠️ **同日多人放假（全職）：** {shown_ov}")

    # Compact person stats + quiet bottom utilities
    w_n, off_n, blank_n = _person_counts(picked_emp)
    hrs_tot = 0.0
    for dn in range(1, last_day + 1):
        d = date(cal_y, cal_m, dn)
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
    st.caption(f"**{_short_person_name(person)} {cal_m}月：** 返 **{eff_w}** 日 · 假 **{off_n}** 日 · 共 **{h_txt}**")

    if is_pt:
        if st.button(f"🗑️ 清空 {_short_person_name(person)} {cal_m}月", width="stretch", key=f"mob-mclr-pt-{picked_emp}-{cal_y}-{cal_m}"):
            entries = [_make_shift_entry(person, date(cal_y, cal_m, dn), shop_code, pool, "") for dn in range(1, last_day + 1)]
            bulk_upsert_shifts(entries)
            st.toast(f"已清空 {_short_person_name(person)} {cal_m}月班表。")
            st.rerun()
    else:
        if st.button(f"🔄 重設 {_short_person_name(person)} 全月返 {my_shift}", width="stretch", key=f"mob-mreset-ft-{picked_emp}-{cal_y}-{cal_m}"):
            entries = [
                _make_shift_entry(person, date(cal_y, cal_m, dn), shop_code, pool, my_shift)
                for dn in range(1, last_day + 1)
                if _is_employed_on(person, date(cal_y, cal_m, dn))
            ]
            auto_notes, _warn_notes = _save_with_cover(
                cal_y, cal_m, shop_code, pool, shop_people, raw_by_key, by_key, usual_map, entries
            )
            extra = f"（已同步還原頂更 {len(auto_notes)} 日）" if auto_notes else ""
            st.toast(f"已重設 {_short_person_name(person)} 全月為 {my_shift}。{extra}")
            st.rerun()

    _render_fixed_shifts_expander(shop_code, pool, cal_y, cal_m, shop_people, by_key, usual_map, presets)


def _render_sheet_and_daily_tab(shop_code, pool, cal_y, cal_m, shop_people, raw_by_key, by_key, usual_map, presets):
    """Tab 2: 📊 全月總表 — Classic Google-Sheet stacked weekly table + optional 1-day coverage check."""
    if not shop_people:
        st.info("本月暫無在職同事。")
        return

    day_check_on = st.toggle("👥 改用「逐日睇人手」檢查開門班次", value=False, key=f"mob-sheet-daychk-{shop_code}")
    _render_cover_warnings(shop_code, pool, cal_y, cal_m, shop_people, by_key, usual_map)
    if day_check_on:
        _render_daily_check_panel(shop_code, pool, cal_y, cal_m, shop_people, raw_by_key, by_key, usual_map, presets)
        return

    weeks = month_weeks(cal_y, cal_m)
    wk_opts = ["ALL"] + [str(i) for i in range(len(weeks))]
    wk_pick = st.segmented_control(
        "顯示週數",
        options=wk_opts,
        default="ALL",
        format_func=lambda k: "全月" if k == "ALL" else f"第{int(k) + 1}週",
        label_visibility="collapsed",
        key=f"mob-gs-wkpick-{shop_code}-{cal_y}-{cal_m}",
    ) or "ALL"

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
            hc_parts.append(f"{d.month}/{d.day}{'(' + ph + ')' if ph else ''}: **{cnt}人**")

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
                row = {"同事": f"{_short_person_name(p)}{tag}"}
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
                row["假"] = f"{wk_off}日" if wk_off else "—"
                records.append(row)

            opts = list(base_opts)
            for v in existing_vals:
                if v and v not in opts:
                    opts.append(v)
            if any(r[c] == "已離職" for r in records for c in day_cols):
                opts.append("已離職")

            col_cfg = {
                "同事": st.column_config.TextColumn("同事", pinned=True, width="small"),
                "週時數": st.column_config.TextColumn("時數", width="small"),
                "假": st.column_config.TextColumn("假", width="small"),
            }
            for col_nm in day_cols:
                col_cfg[col_nm] = st.column_config.SelectboxColumn(col_nm, options=opts, width="medium")

            ed_key = f"mob-gs-ed-{shop_code}-{cal_y}-{cal_m}-w{w_idx}"

            def _on_gs_change(widget_key=ed_key, col_map=day_col_to_date):
                edited = (st.session_state.get(widget_key) or {}).get("edited_rows") or {}
                edits = []
                edited_keys = set()
                for r_raw, changes in edited.items():
                    r_i = int(r_raw)
                    if r_i < 0 or r_i >= len(shop_people):
                        continue
                    person = shop_people[r_i]
                    for c_nm, new_val in changes.items():
                        d_obj = col_map.get(c_nm)
                        if d_obj is None or not _is_employed_on(person, d_obj) or str(new_val or "") == "已離職":
                            continue
                        edited_keys.add((person["employee_no"], d_obj.isoformat()))
                        edits.append(_make_shift_entry(person, d_obj, shop_code, pool, new_val or ""))
                if edits:
                    auto_notes, warn_notes = _save_with_cover(
                        cal_y, cal_m, shop_code, pool, shop_people, raw_by_key, by_key, usual_map, edits
                    )
                    suffix = f"（{'；'.join(auto_notes[:2])}）" if auto_notes else ""
                    st.toast(f"✅ 已儲存（{len(edits)} 格）{suffix}")
                    for wn in warn_notes[:2]:
                        st.toast(f"⚠️ {wn}")

            st.data_editor(
                pd.DataFrame(records),
                key=ed_key,
                hide_index=True,
                num_rows="fixed",
                disabled=["同事", "週時數", "假"],
                column_config=col_cfg,
                width="stretch",
                height=min(540, 44 + len(records) * 36),
                on_change=_on_gs_change,
                alt=f"{shop_label(shop_code) or shop_code} {span_lbl}",
            )


def _render_daily_check_panel(shop_code, pool, cal_y, cal_m, shop_people, raw_by_key, by_key, usual_map, presets):
    first_day = date(cal_y, cal_m, 1)
    last_day = date(cal_y, cal_m, calendar.monthrange(cal_y, cal_m)[1])
    def_day = date.today() if (date.today().year == cal_y and date.today().month == cal_m) else first_day
    picked_d = st.date_input(
        "選擇日期",
        value=def_day,
        min_value=first_day,
        max_value=last_day,
        key=f"mob-daychk-{shop_code}-{cal_y}-{cal_m}",
    )
    iso = picked_d.isoformat()
    working, off_list, blank_list = [], [], []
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

    with st.container(border=True):
        st.markdown(f"**✅ 上班（{len(working)} 人）**")
        for p, cur_txt in working:
            emp = p["employee_no"]
            my_s = _person_usual_shift(p, usual_map, pool)
            opts = [""] + [my_s] + [x for x in presets if x != my_s] + list(_ALL_LEAVES)
            if cur_txt and cur_txt not in opts:
                opts.insert(1, cur_txt)
            c_nm, c_sel = st.columns([1.1, 1.5], vertical_alignment="center", wrap=False)
            c_nm.markdown(f"**{_short_person_name(p)}**" + (" · :gray[PT]" if p.get("is_pt") else ""))
            sk = f"mob-dchk-w-{emp}-{iso}"

            def _on_dchk_change(widget_key=sk, target_person=p):
                new_val = st.session_state.get(widget_key) or ""
                pending = [_make_shift_entry(target_person, picked_d, shop_code, pool, new_val)]
                auto_notes, warn_notes = _save_with_cover(
                    cal_y, cal_m, shop_code, pool, shop_people, raw_by_key, by_key, usual_map, pending
                )
                suffix = f"（{'；'.join(auto_notes)}）" if auto_notes else ""
                st.toast(f"✅ {_short_person_name(target_person)} → {new_val or '唔返'}{suffix}")
                for wn in warn_notes[:2]:
                    st.toast(f"⚠️ {wn}")

            c_sel.selectbox(
                f"班次 {emp}",
                options=opts,
                index=opts.index(cur_txt),
                format_func=lambda v: "（唔返）" if not v else v,
                label_visibility="collapsed",
                key=sk,
                on_change=_on_dchk_change,
            )

    with st.container(border=True):
        st.markdown(f"**🏖️ 放假／唔返（{len(off_list) + len(blank_list)} 人）**")
        for p, cur_txt in off_list + blank_list:
            emp = p["employee_no"]
            my_s = _person_usual_shift(p, usual_map, pool)
            c_nm, c_btn = st.columns([1.2, 1.3], vertical_alignment="center", wrap=False)
            badge = f":orange-badge[{cur_txt}]" if cur_txt else ":gray[唔返]"
            c_nm.markdown(f"**{_short_person_name(p)}** {badge}")
            if c_btn.button(f"改返 {my_s}", width="stretch", key=f"mob-dchk-add-{emp}-{iso}"):
                pending = [_make_shift_entry(p, picked_d, shop_code, pool, my_s)]
                auto_notes, warn_notes = _save_with_cover(
                    cal_y, cal_m, shop_code, pool, shop_people, raw_by_key, by_key, usual_map, pending
                )
                suffix = f"（{'；'.join(auto_notes)}）" if auto_notes else ""
                st.toast(f"✅ {_short_person_name(p)} 改返 {my_s}{suffix}")
                for wn in warn_notes[:2]:
                    st.toast(f"⚠️ {wn}")
                st.rerun()


def _render_jpeg_save_tab(shop_code, shop_name, pool, cal_y, cal_m, month_people, eff_shifts, usual_map):
    """Tab 3: 🖼️ 存圖 — iPhone Camera Roll JPEG-only hub (Monthly Roster, Weekly Roster, HR Rest-Day Calendar)."""
    pic_kind = st.segmented_control(
        "圖片類型",
        options=["monthly", "weekly", "calendar"],
        default="monthly",
        format_func=lambda k: {"monthly": "📅 全月更表", "weekly": "🗓️ 每週更表", "calendar": "🏖️ HR 休假月曆"}[k],
        label_visibility="collapsed",
        width="stretch",
        key=f"mob-exp-kind-{shop_code}",
    ) or "monthly"

    st.caption("📱 **iPhone 存圖：** 長按下方圖片 → 選「儲存到相片」直接存入相簿。")

    if pic_kind == "monthly":
        jpg_bytes = render_monthly_roster_jpeg(cal_y, cal_m, shop_code, month_people, eff_shifts)
        st.download_button(
            f"🖼️ 儲存 {cal_m}月全月更表 (JPEG)",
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
        monday = valid_days[0] - timedelta(days=valid_days[0].weekday())
        wk_dates = full_week_dates(monday)
        span_str = f"{wk_dates[0].month}月{wk_dates[0].day}日-{wk_dates[-1].month}月{wk_dates[-1].day}日"
        raw_wk = load_shifts(wk_dates[0].isoformat(), wk_dates[-1].isoformat(), pool=pool)
        wk_shifts = _filter_shop_shifts(raw_wk, shop_code, {p["employee_no"] for p in month_people})
        wk_by_key = {(r["employee_no"], r["work_date"]): r for r in wk_shifts}
        # Synthesize FT default working shifts for any blank days in this week (incl. current month)
        for p in month_people:
            if p.get("is_pt"):
                continue
            emp = p["employee_no"]
            my_s = _person_usual_shift(p, usual_map, pool)
            for d in wk_dates:
                if not _is_employed_on(p, d):
                    continue
                if (emp, d.isoformat()) not in wk_by_key:
                    wk_shifts.append(_make_shift_entry(p, d, shop_code, pool, my_s))
        wk_jpg = render_roster_week_jpeg(
            month_people,
            wk_dates,
            wk_shifts,
            focus_shop=shop_code,
            title_override=f"{shop_name} · 每週更表",
        )
        st.download_button(
            f"🖼️ 儲存第 {w_idx + 1} 週更表 (JPEG)",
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

    # HR Rest-Day Calendar JPEG (FT default + 1-tap PT toggle + compact monthly leave summary)
    inc_pt = st.toggle(
        "包含兼職 (PT)",
        value=bool(st.session_state.get("mob-include-pt-val", False)),
        key="mob-exp-pt-toggle",
    )
    st.session_state["mob-include-pt-val"] = inc_pt
    scope_tag = "全員" if inc_pt else "全職"
    cal_jpg = render_monthly_leave_calendar_jpeg(
        cal_y, cal_m, shop_code, month_people, eff_shifts, include_pt=inc_pt
    )
    st.download_button(
        f"🖼️ 儲存 {cal_m}月 HR 休假月曆 (JPEG)",
        data=cal_jpg,
        file_name=f"{shop_name}_{cal_y}年{cal_m:02d}月_{scope_tag}休假月曆.jpg",
        mime="image/jpeg",
        type="primary",
        width="stretch",
        on_click="ignore",
        key=f"mob-exp-hjpg-{shop_code}-{cal_y}-{cal_m}-{inc_pt}",
    )
    st.image(cal_jpg, width="stretch", alt=f"{shop_name} {cal_y}年{cal_m}月 全員休假月曆")

    sum_rows = summarize_month_roster(cal_y, cal_m, shop_code, month_people, eff_shifts, include_pt=inc_pt)
    if sum_rows:
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "同事": r["name"],
                        "休假": r["rest"],
                        "年假": r["al"],
                        "病假": r["sick"],
                        "勞工假": r["sh"],
                        "合計假": r["total_off"],
                        "上班": r["work_days"],
                    }
                    for r in sum_rows
                ]
            ),
            hide_index=True,
            width="stretch",
            alt=f"{shop_name} {cal_y}年{cal_m}月 假期統計",
        )


def render_scoped_manager_roster(mgr_shops, staff_df, info):
    """Main entrypoint for scoped `roster_manager` ultra-clean iPhone workspace."""
    del info
    if not mgr_shops:
        st.error("尚未為此帳戶設定可管理分店，請聯絡管理員。")
        return

    if len(mgr_shops) > 1:
        shop_code = st.segmented_control(
            "分店",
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

    if "mob-cal-ym" not in st.session_state:
        st.session_state["mob-cal-ym"] = _default_schedule_ym()
    cal_y, cal_m = st.session_state["mob-cal-ym"]

    # Ultra-compact single-row top header + Month Navigator (clear of translucent mobile header!)
    st.space("small")
    with st.container(horizontal=True, horizontal_alignment="distribute", vertical_alignment="center", wrap=False):
        if st.button("◀", width="content", key="mob-ym-prev", help="上一個月"):
            st.session_state["mob-cal-ym"] = _month_shift_ym(cal_y, cal_m, -1)
            st.rerun()
        st.markdown(f"**🥖 {shop_name} · {cal_y}年{cal_m}月**")
        if st.button("▶", width="content", key="mob-ym-next", help="下一個月"):
            st.session_state["mob-cal-ym"] = _month_shift_ym(cal_y, cal_m, 1)
            st.rerun()

    # Load full-month staff + shifts + fixed shifts once, with FT default-working synthesized cleanly
    raw_month_shifts = load_month_shifts(cal_y, cal_m, pool=pool)
    month_people = _load_shop_people_for_month(staff_df, shop_code, pool, cal_y, cal_m, raw_month_shifts)
    month_emp_set = {p["employee_no"] for p in month_people}
    month_shifts = _filter_shop_shifts(raw_month_shifts, shop_code, month_emp_set)
    raw_by_key = {(r["employee_no"], r["work_date"]): r for r in month_shifts}
    usual_map = infer_usual_shifts_for_shop(
        shop_code, month_people, ref_year=cal_y, ref_month=cal_m, lookback_months=2
    )
    presets = _shop_presets(pool, usual_map)
    eff_shifts, eff_by_key = _effective_month_shifts(
        cal_y, cal_m, shop_code, pool, month_people, month_shifts, usual_map
    )

    # Flat 3-tab navigation (ZERO nested tabs!)
    tab = st.segmented_control(
        "功能",
        options=["tap", "sheet", "export"],
        default="tap",
        format_func=lambda k: {"tap": "👆 點假排更", "sheet": "📊 全月總表", "export": "🖼️ 存圖"}[k],
        label_visibility="collapsed",
        width="stretch",
        key="mob-main-tab",
    ) or "tap"

    if tab == "tap":
        _render_tap_schedule_tab(shop_code, pool, cal_y, cal_m, month_people, raw_by_key, eff_by_key, usual_map, presets)
    elif tab == "sheet":
        _render_sheet_and_daily_tab(shop_code, pool, cal_y, cal_m, month_people, raw_by_key, eff_by_key, usual_map, presets)
    else:
        _render_jpeg_save_tab(shop_code, shop_name, pool, cal_y, cal_m, month_people, eff_shifts, usual_map)
