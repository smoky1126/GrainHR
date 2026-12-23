"""Mom-friendly dialogs for Retail AI Smart Roster Scheduling, Shop Base Rules, and Live OT/Rest Balances."""

from datetime import timedelta
import time

import pandas as pd
import streamlit as st

from app.views.roster_board import short_shop_name
from payroll.core.settings import shop_label
from payroll.roster.ai_scheduler import (
    apply_ai_schedule,
    build_locked_cells,
    clear_roster_ai_job,
    extract_pt_offers,
    get_roster_ai_job,
    submit_roster_ai_job,
)
from payroll.roster.history import compute_retail_balances, week_holiday_context
from payroll.roster.image import render_all_shops_overview_jpeg, render_all_shops_overview_pdf
from payroll.roster.store import (
    bulk_save_ot_adjustments,
    clear_week_shifts,
    is_leave_text,
    load_avoid_pairs,
    load_shifts,
    load_shop_rules,
    load_week_note,
    normalize_shift_text,
    save_avoid_pairs,
    save_shop_rule,
    save_week_note,
    shift_polarity,
)

_WEEKDAYS_ZH = ("一", "二", "三", "四", "五", "六", "日")


def _slots_to_text(slots):
    lines = []
    for s in slots or []:
        if isinstance(s, dict):
            t = str(s.get("time") or "").strip()
            if not t:
                continue
            tags = []
            if s.get("prefer_pt"):
                tags.append("PT優先")
            if s.get("ot_delta_override") is not None:
                tags.append(f"OT={float(s['ot_delta_override']):g}h")
            if s.get("note"):
                tags.append(str(s["note"]))
            lines.append(f"{t} | {' · '.join(tags)}" if tags else t)
        elif str(s).strip():
            lines.append(str(s).strip())
    return "\n".join(lines)


def _text_to_slots(raw_text):
    out = []
    for raw_line in str(raw_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split("|", 1)]
        t = normalize_shift_text(parts[0])
        if not t or "-" not in t:
            continue
        slot = {"role": (shift_polarity(t) or "am").lower(), "time": t}
        if len(parts) > 1 and parts[1]:
            meta = parts[1]
            if "PT" in meta.upper():
                slot["prefer_pt"] = True
            slot["note"] = meta
        out.append(slot)
    return out


def _overrides_to_text(overrides):
    lines = []
    for k, v in (overrides or {}).items():
        lines.append(f"{k} = {float(v):g}")
    return "\n".join(lines)


def _text_to_overrides(raw_text):
    out = {}
    for raw_line in str(raw_text or "").splitlines():
        line = raw_line.strip()
        if not line or "=" not in line:
            continue
        left, right = line.split("=", 1)
        key = normalize_shift_text(left.strip())
        val_txt = right.strip().lower().replace("h", "").strip()
        try:
            out[key] = round(float(val_txt), 2)
        except ValueError:
            continue
    return out


def _render_preview_table(result, week_dates, pool_people, pool_shop_list):
    shifts = result.get("shifts") or []
    deltas = result.get("staff_deltas") or {}
    daily_cov = result.get("daily_coverage") or {}
    by_key = {(s["employee_no"], s["work_date"]): s for s in shifts}
    day_cols = [f"週{_WEEKDAYS_ZH[d.weekday()]} {d.month}/{d.day}" for d in week_dates]

    # 1. Compact 5-shop daily opening/closing coverage strip so every shop's AM/PM is crystal clear at a glance
    cov_rows = []
    for sc, _lbl in pool_shop_list:
        rec = {"分店": short_shop_name(sc)}
        for col, d in zip(day_cols, week_dates):
            c = daily_cov.get(f"{sc}|{d.isoformat()}") or {}
            cnt = int(c.get("count") or 0)
            target = int(c.get("min_target") or 0)
            am = int(c.get("am") or 0)
            pm = int(c.get("pm") or 0)
            lng = int(c.get("long") or 0)
            ok = cnt >= target and (am + lng) >= 1 and (pm + lng) >= 1
            icon = "✅" if ok else "⚠️"
            detail = f"{am}早{pm}夜" + (f"{lng}長" if lng else "")
            rec[col] = f"{icon} {cnt}人（{detail}）"
        cov_rows.append(rec)
    if cov_rows:
        st.markdown("**🏪 5 店每日開關舖人手一覽**")
        st.dataframe(
            pd.DataFrame(cov_rows),
            hide_index=True,
            width="stretch",
            height=min(240, 40 + len(cov_rows) * 35),
        )

    # 2. Shop filter pills (shows home staff + visiting cross-shop subs together per shop!)
    shop_codes = [c for c, _ in pool_shop_list]
    picked_shop = st.segmented_control(
        "按分店預覽（含跨店支援同事）",
        options=["ALL", *shop_codes],
        default="ALL",
        format_func=lambda c: "全部 5 店" if c == "ALL" else short_shop_name(c),
        key=f"ai-prev-shop-{week_dates[0].isoformat()}",
    ) or "ALL"
    focus_sc = None if picked_shop == "ALL" else picked_shop

    if focus_sc:
        visiting = {
            s["employee_no"]
            for s in shifts
            if not is_leave_text(s.get("shift_text") or "")
            and (s.get("shop_code") == focus_sc or s.get("split_shop") == focus_sc)
        }
        shown = [p for p in pool_people if p["home_shop"] == focus_sc or p["employee_no"] in visiting]
        shown.sort(key=lambda p: (0 if p["home_shop"] == focus_sc else 1, p["is_pt"], p["employee_no"]))
    else:
        shown = pool_people

    rows = []
    for p in shown:
        emp = p["employee_no"]
        d_info = deltas.get(emp) or {}
        home = p["home_shop"]
        if focus_sc and home != focus_sc:
            tag = f"原{short_shop_name(home)}" + ("·兼職" if p["is_pt"] else "")
        else:
            tag = "兼職" if p["is_pt"] else short_shop_name(home)
        rec = {"同事": f"{p['display_name']} [{tag}]"}
        for col, d in zip(day_cols, week_dates):
            s = by_key.get((emp, d.isoformat()))
            if not s or not s.get("shift_text"):
                rec[col] = ""
            elif is_leave_text(s["shift_text"]):
                rec[col] = "" if (focus_sc and home != focus_sc) else s["shift_text"]
            else:
                sc = s.get("shop_code") or home
                sp_sc = s.get("split_shop") or ""
                sp_end = s.get("split_end") or ""
                sp_suffix = f"/{short_shop_name(sp_sc)}-{sp_end}" if (sp_sc and sp_end) else ""
                if focus_sc:
                    if sc == focus_sc:
                        base = f"🔄 {s['shift_text']}" if home != focus_sc else s["shift_text"]
                        rec[col] = f"{base}{sp_suffix}"
                    elif sp_sc == focus_sc:
                        parts = s["shift_text"].split("-")
                        start2 = parts[1].strip() if len(parts) > 1 else ""
                        span = f"{start2}-{sp_end}" if (start2 and sp_end) else (sp_end or s["shift_text"])
                        rec[col] = f"⚡半日←{short_shop_name(sc)} {span}"
                    else:
                        rec[col] = f"🔄 去{short_shop_name(sc)} {s['shift_text']}{sp_suffix}"
                else:
                    prefix = f"🔄{short_shop_name(sc)} " if (home and sc != home) else f"{short_shop_name(sc)} "
                    rec[col] = f"{prefix}{s['shift_text']}{sp_suffix}"
        if p["is_pt"]:
            rec["OT／休假變化"] = f"{d_info.get('week_hours', 0):g}h"
        else:
            ot_a = d_info.get("ot_after", 0.0)
            ot_d = d_info.get("week_ot_delta", 0.0)
            r_a = d_info.get("rest_after")
            r_txt = f"剩{r_a:g}休" if r_a is not None else ""
            ot_txt = f"OT {ot_a:+g}h" + (f" ({ot_d:+g}h)" if ot_d else "")
            rec["OT／休假變化"] = " · ".join(x for x in (r_txt, ot_txt) if x)
        rows.append(rec)

    if rows:
        st.dataframe(
            pd.DataFrame(rows),
            hide_index=True,
            width="stretch",
            height=min(420, 42 + len(rows) * 35),
        )


def render_retail_ai_panel(week_dates, pool_people, pool_shop_list, staff_df, panel_key="roster-ai-panel-open"):
    """Inline full-width AI scheduling panel (never disappears on rerun or fragment polling)."""
    week_start = week_dates[0]
    week_end = week_dates[-1]
    task_key = f"roster-ai-task-{week_start.isoformat()}"

    with st.container(border=True):
        hdr_l, hdr_r = st.columns([5, 1], vertical_alignment="center")
        h_ctx = week_holiday_context(week_dates)
        ph_labels = [
            f"{d['date'][5:]} {d['label']}"
            for d in h_ctx["days"]
            if d["day_type"] == "PH" or "平安夜" in d["label"] or "除夕" in d["label"]
        ]
        span_txt = f"{week_start.month}月{week_start.day}日（一）– {week_end.month}月{week_end.day}日（日）"
        hdr_l.markdown(
            f"### ✨ AI 智能排班（零售全 5 店 · {span_txt}）"
            + (f"　🎉 {'、'.join(ph_labels)}" if ph_labels else "")
        )
        if hdr_r.button("✖️ 收起", key=f"ai-close-{week_start.isoformat()}", width="stretch"):
            st.session_state[panel_key] = False
            st.rerun()

        balances = compute_retail_balances(pool_people, week_dates, staff_df=staff_df)
        ot_highlights = []
        rest_highlights = []
        for p in pool_people:
            if p["is_pt"]:
                continue
            b = balances.get(p["employee_no"]) or {}
            if float(b.get("ot_balance") or 0) >= 1.0:
                ot_highlights.append(f"{p['display_name']} {b['ot_balance']:+g}h")
            if b.get("rest_remaining") is not None and float(b["rest_remaining"]) >= 3.0:
                rest_highlights.append(f"{p['display_name']} 剩{b['rest_remaining']:g}日")

        if ot_highlights or rest_highlights:
            bits = []
            if ot_highlights:
                bits.append(f"⏱️ **待補鐘**：{'、'.join(ot_highlights[:6])}")
            if rest_highlights:
                bits.append(f"🌴 **餘假較多**：{'、'.join(rest_highlights[:6])}")
            st.info("　｜　".join(bits) + "\n\n*（優先確保各店每日足夠人手，下星期補唔切嘅鐘或休假會自動順延結轉。）*")

        task_id = st.session_state.get(task_key)
        job = get_roster_ai_job(task_id) if task_id else None

        # Live polling block when AI job is running
        if job and job["status"] == "running":
            @st.fragment(run_every=1.5)
            def _poll_running():
                cur = get_roster_ai_job(task_id)
                if not cur:
                    st.rerun(scope="app")
                    return
                if cur["status"] == "running":
                    elapsed = int(max(0, time.time() - cur["started_at"]))
                    stage = cur.get("stage") or "正在呼叫 Google Vertex AI (gemini-helium) 編排全 5 店更表…"
                    st.status(f"🤖 {stage}（已用 {elapsed} 秒）", state="running", expanded=False)
                    if st.button("取消等待", key=f"ai-cancel-{task_id}"):
                        clear_roster_ai_job(task_id)
                        st.session_state.pop(task_key, None)
                        st.rerun(scope="app")
                else:
                    st.rerun(scope="app")

            _poll_running()
            return

        # Error display
        if job and job["status"] == "error":
            st.error(f"AI 排班未能完成：{job['error']}")
            if st.button("🔄 返回重試", key=f"ai-err-reset-{task_id}"):
                clear_roster_ai_job(task_id)
                st.session_state.pop(task_key, None)
                st.rerun()
            return

        # Result summary (auto-applied for normal runs; preview-first for Plan B simulations)
        if job and job["status"] == "done" and job.get("result"):
            res = job["result"]
            auto_applied = bool(res.get("auto_applied"))
            applied_cnt = int(res.get("applied_count") or 0)
            hdr_badge = (
                f"✅ 已自動套用到下方更表（共 {applied_cnt} 格）"
                if auto_applied
                else "📋 Plan B 預演完成（尚未覆蓋主更表）"
            )
            st.success(
                f"**{hdr_badge}**（引擎：`{res.get('model', '')}`"
                + (" · 已自動套用 AI 微調優化" if res.get("retried") else "")
                + f"）\n\n{res.get('summary_zh') or '已完成全 5 店下星期更表編排。'}"
            )

            review = res.get("ai_review")
            if isinstance(review, dict) and (review.get("verdict_zh") or review.get("score") is not None):
                with st.container(border=True):
                    score_txt = f"　**最優化評分：{review['score']} / 100**" if review.get("score") is not None else ""
                    st.markdown(f"**🧠 Google AI 最優化覆核分析**{score_txt}")
                    if review.get("verdict_zh"):
                        st.write(review["verdict_zh"])
                    r1, r2 = st.columns(2)
                    with r1:
                        if review.get("strengths_zh"):
                            st.markdown("**✅ 做得好的地方**")
                            for s in review["strengths_zh"]:
                                st.markdown(f"- {s}")
                        if review.get("applied_tweaks"):
                            st.markdown("**✨ AI 已自動優化調整**")
                            for tw in review["applied_tweaks"]:
                                st.markdown(f"- {tw}")
                    with r2:
                        if review.get("suggestions_zh"):
                            st.markdown("**💡 實務微調建議**")
                            for sg in review["suggestions_zh"]:
                                st.markdown(f"- {sg}")
                        if review.get("rejected_tweaks"):
                            st.caption("已自動攔截不合規建議：" + "；".join(review["rejected_tweaks"]))

            c1, c2 = st.columns(2)
            with c1:
                if res.get("cross_shop_summary"):
                    st.markdown("**🔄 跨店支援**")
                    for line in res["cross_shop_summary"]:
                        st.markdown(f"- {line}")
                if res.get("rest_balance_summary"):
                    st.markdown("**🌴 休假餘額分配**")
                    for line in res["rest_balance_summary"]:
                        st.markdown(f"- {line}")
            with c2:
                if res.get("ot_adjustments_summary"):
                    st.markdown("**⏱️ 補鐘／加班安排**")
                    for line in res["ot_adjustments_summary"]:
                        st.markdown(f"- {line}")

            crit = res.get("critical_violations") or []
            warns = [*(res.get("warnings") or []), *(res.get("ai_warnings") or [])]
            if crit:
                st.error("⚠️ 以下硬性規則仍需留意（套用後請直接點擊表格微調）：\n" + "\n".join(f"- {x}" for x in crit))
            elif warns:
                st.warning("💡 軟性提醒（套用後可按需要微調）：\n" + "\n".join(f"- {x}" for x in warns[:8]))
            else:
                st.caption("✅ 所有硬性規則（零撞更、保留鎖定假期、早夜更連續不亂轉、每店開關舖人手）全部通過！")

            sel_shops = res.get("selected_shops")
            excl_set = set(res.get("excluded_employees") or [])
            excl_names = res.get("excluded_names") or []
            preview_shops = (
                [(c, lbl) for c, lbl in pool_shop_list if c in set(sel_shops)]
                if sel_shops
                else pool_shop_list
            )
            preview_people = [
                p for p in pool_people
                if p["employee_no"] not in excl_set and (not sel_shops or p["home_shop"] in set(sel_shops))
            ]
            plan_tag = f" · Plan B（不計 {'、'.join(excl_names)}）" if excl_names else ""
            fname_plan = "_PlanB" if excl_names else ""
            if not auto_applied:
                st.markdown(f"**📋 預覽已選 {len(preview_shops)} 店新更表{plan_tag}**")
                _render_preview_table(res, week_dates, preview_people, preview_shops)
            else:
                st.caption("👇 新更表已自動更新到下方主表格，可直接點擊任何一格微調，或按以下按鈕匯出單頁 PDF／圖片。")

            # One-click Manager/Mom Review Exports
            pv_codes = [c for c, _ in preview_shops]
            pv_notes = list(res.get("cross_shop_summary") or [])[:6]
            if excl_names:
                pv_notes.insert(0, f"Plan B 備案：假設 {'、'.join(excl_names)} 本週未返工（不影響員工檔案）")
            if res.get("pt_usage_summary"):
                pv_notes.insert(0, res["pt_usage_summary"])
            span_tag = f"{week_dates[0].month}月{week_dates[0].day}日-{week_dates[-1].month}月{week_dates[-1].day}日"
            e1, e2 = st.columns(2)
            e1.download_button(
                f"🖼️ 下載全 {len(pv_codes)} 店審閱總圖{(' (Plan B JPEG)' if excl_names else ' (JPEG · 俾媽媽 WhatsApp 睇)')}",
                data=lambda: render_all_shops_overview_jpeg(
                    preview_people,
                    week_dates,
                    res.get("shifts") or [],
                    pv_codes,
                    title_override=f"零售全 {len(pv_codes)} 店 · {'Plan B 備案更表（不計 ' + '、'.join(excl_names) + '）' if excl_names else '每週更表總覽（審閱版）'}",
                    summary_notes=pv_notes,
                ),
                file_name=f"零售全{len(pv_codes)}店{fname_plan}_審閱總圖_{span_tag}.jpg",
                mime="image/jpeg",
                width="stretch",
                on_click="ignore",
                key=f"ai-dl-jpg-{task_id}",
            )
            e2.download_button(
                f"📄 下載全 {len(pv_codes)} 店一頁總表{(' (Plan B PDF)' if excl_names else ' (PDF · 單頁審閱／列印)')}",
                data=lambda: render_all_shops_overview_pdf(
                    preview_people,
                    week_dates,
                    res.get("shifts") or [],
                    pv_codes,
                    title_override=f"零售全 {len(pv_codes)} 店 · {'Plan B 備案更表（不計 ' + '、'.join(excl_names) + '）' if excl_names else '每週更表總覽（審閱版）'}",
                    summary_notes=pv_notes,
                ),
                file_name=f"零售全{len(pv_codes)}店{fname_plan}_一頁總表_{span_tag}.pdf",
                mime="application/pdf",
                width="stretch",
                on_click="ignore",
                key=f"ai-dl-pdf-{task_id}",
            )

            a1, a2 = st.columns([1.8, 1.0])
            if auto_applied:
                if a1.button("✅ 完成並收起面板", type="primary", width="stretch", key=f"ai-done-close-{task_id}"):
                    clear_roster_ai_job(task_id)
                    st.session_state.pop(task_key, None)
                    st.session_state[panel_key] = False
                    st.rerun()
            else:
                if a1.button("✅ 改用此 Plan B 套用到下星期更表", type="primary", width="stretch", key=f"ai-apply-{task_id}"):
                    count = apply_ai_schedule(res)
                    clear_roster_ai_job(task_id)
                    st.session_state.pop(task_key, None)
                    st.session_state[panel_key] = False
                    st.toast(f"✅ 已套用 {count} 格 Plan B 更表！可直接點擊格子微調或下載圖片。")
                    st.rerun()
            if a2.button("🔄 重新生成", width="stretch", key=f"ai-regen-{task_id}"):
                clear_roster_ai_job(task_id)
                st.session_state.pop(task_key, None)
                st.rerun()

            # Auto-generated Plan B card whenever < 1 month newcomers are detected by join_date
            plan_b = res.get("plan_b")
            if isinstance(plan_b, dict) and plan_b.get("shifts"):
                pb_excl_set = set(plan_b.get("excluded_employees") or [])
                pb_excl_names = plan_b.get("excluded_names") or []
                pb_people = [
                    p for p in pool_people
                    if p["employee_no"] not in pb_excl_set and (not sel_shops or p["home_shop"] in set(sel_shops))
                ]
                pb_notes = [f"Plan B 備案：假設未滿一個月新人 {'、'.join(pb_excl_names)} 未返工"] + list(plan_b.get("cross_shop_summary") or [])[:5]
                with st.container(border=True):
                    st.markdown(f"**🛡️ 自動備案 Plan B（系統偵測到入職未滿一個月新人：{'、'.join(pb_excl_names)}）**")
                    st.caption("萬一新同事下星期未能繼續返工，已同時為你預排好無新人備案（不影響員工資料）：")
                    p1, p2, p3 = st.columns(3)
                    p1.download_button(
                        f"📄 下載 Plan B 一頁總表 (PDF)",
                        data=lambda: render_all_shops_overview_pdf(
                            pb_people,
                            week_dates,
                            plan_b["shifts"],
                            pv_codes,
                            title_override=f"零售全 {len(pv_codes)} 店 · Plan B 備案（不計 {'、'.join(pb_excl_names)}）",
                            summary_notes=pb_notes,
                        ),
                        file_name=f"零售全{len(pv_codes)}店_PlanB_一頁總表_{span_tag}.pdf",
                        mime="application/pdf",
                        width="stretch",
                        on_click="ignore",
                        key=f"ai-pb-pdf-{task_id}",
                    )
                    p2.download_button(
                        f"🖼️ 下載 Plan B 審閱總圖 (JPEG)",
                        data=lambda: render_all_shops_overview_jpeg(
                            pb_people,
                            week_dates,
                            plan_b["shifts"],
                            pv_codes,
                            title_override=f"零售全 {len(pv_codes)} 店 · Plan B 備案（不計 {'、'.join(pb_excl_names)}）",
                            summary_notes=pb_notes,
                        ),
                        file_name=f"零售全{len(pv_codes)}店_PlanB_審閱總圖_{span_tag}.jpg",
                        mime="image/jpeg",
                        width="stretch",
                        on_click="ignore",
                        key=f"ai-pb-jpg-{task_id}",
                    )
                    if p3.button("🔄 一鍵改用 Plan B", width="stretch", key=f"ai-pb-apply-{task_id}"):
                        pb_cnt = apply_ai_schedule(plan_b)
                        clear_roster_ai_job(task_id)
                        st.session_state.pop(task_key, None)
                        st.session_state[panel_key] = False
                        st.toast(f"✅ 已切換套用 Plan B 更表（共 {pb_cnt} 格，不計 {'、'.join(pb_excl_names)}）！")
                        st.rerun()
            return

        # Input step (before running AI)
        shop_codes = [c for c, _ in pool_shop_list]
        picked_shops = st.pills(
            "🏪 選擇今次要排班的分店（未交更的分店可先取消勾選，系統唔會郁佢）",
            options=shop_codes,
            default=shop_codes,
            format_func=lambda c: short_shop_name(c),
            selection_mode="multi",
            key=f"ai-shops-{week_start.isoformat()}",
        ) or []

        st.caption("💡 主表格手動填入的兼職更與特別假期，以及下方特別要求都會自動記住，重新生成唔使重打。")
        notes_key = f"ai-notes-{week_start.isoformat()}"
        if notes_key not in st.session_state:
            st.session_state[notes_key] = load_week_note(week_start.isoformat())
        notes = st.text_area(
            "🗣️ 本週特別要求／兼職已報更（自動儲存，重新生成唔使重打）",
            placeholder="例如：兼職同事只返星期一二四 08:30-21:15；星期五六假期分店 A 要多 1 個幫手；陳小明想星期二放假…",
            height=90,
            key=notes_key,
        )

        selected_emps = {p["employee_no"] for p in pool_people if p["home_shop"] in set(picked_shops)}
        existing_week = [
            r for r in load_shifts(week_start.isoformat(), week_end.isoformat(), pool="retail")
            if r.get("employee_no") in selected_emps
        ]
        existing_work_cnt = sum(1 for r in existing_week if r.get("shift_text") and not is_leave_text(r["shift_text"]))
        mode_opts = ("fill_blanks", "keep_all_leaves", "fresh_all")
        mode_labels = {
            "fill_blanks": "只補空白格（保留已填班次及假期）",
            "keep_all_leaves": "重排上班（保留全部休假／年假）",
            "fresh_all": "整週重新排班（只保留年假／病假）",
        }
        default_mode = "fresh_all" if existing_work_cnt > 0 else "fill_blanks"
        mode = st.segmented_control(
            "排班模式",
            options=mode_opts,
            default=default_mode,
            format_func=lambda k: mode_labels[k],
            key=f"ai-mode-{week_start.isoformat()}",
        ) or default_mode
        if existing_work_cnt > 0 and mode == "fresh_all":
            st.caption(f"🔄 偵測到所選分店下星期已有 {existing_work_cnt} 格舊班次，已切換為「整週重新排班」（自動重排例假休假，仍強制保留年假／病假／勞工假）。")
        elif existing_work_cnt > 0 and mode == "fill_blanks":
            st.warning(f"⚠️ 所選分店下星期已有 {existing_work_cnt} 格上班班次——「只補空白格」不會覆蓋舊班次。")

        flexible_pt = st.toggle(
            "彈性選用已報更兼職（優先全用幫全職放假，重疊過剩才省回；未報更兼職不會自動排班）",
            value=True,
            key=f"ai-flex-pt-{week_start.isoformat()}",
            help="系統只會使用你已在表格或備註填寫的已報更兼職，絕不會幫未報更的兼職自動排班。開啟彈性選用時，已報更兼職會優先全數採用，只在同日多餘重疊時才省回；關閉則強制鎖定每格已填兼職更。",
        )

        # Persistent Avoid-Pairing soft rules (saved locally in roster.db; never affects store staffing minimums)
        cur_avoid = load_avoid_pairs("retail")
        by_emp_all = {p["employee_no"]: p for p in pool_people}
        avoid_label = (
            f"🤝 避免同更配對（已設定 {len(cur_avoid)} 組 · 可同店一早一夜，非必要盡量唔排同更）"
            if cur_avoid
            else "🤝 避免同更配對（可選 · 設定盡量唔好排同更一齊返嘅同事）"
        )
        with st.expander(avoid_label, expanded=False):
            st.caption("屬於軟性規矩：兩位同事可以返同一間店（例如一早一夜），系統只會盡量避免將兩人排喺同店同更（如一齊返早更或一齊返夜更）；若人手真係緊缺仍會優先確保夠人開舖。")
            if cur_avoid:
                for p_idx, (ea, eb) in enumerate(cur_avoid):
                    na = by_emp_all[ea]["display_name"] if ea in by_emp_all else ea
                    nb = by_emp_all[eb]["display_name"] if eb in by_emp_all else eb
                    ac1, ac2 = st.columns([4, 1], vertical_alignment="center")
                    ac1.markdown(f"- **{na}** × **{nb}**")
                    if ac2.button("移除", key=f"avoid-rm-{p_idx}-{ea}-{eb}"):
                        next_pairs = [pair for i_p, pair in enumerate(cur_avoid) if i_p != p_idx]
                        save_avoid_pairs("retail", next_pairs)
                        st.rerun()
            ft_opts = [p["employee_no"] for p in pool_people if not p.get("is_pt")]
            if len(ft_opts) >= 2:
                ap1, ap2, ap3 = st.columns([2, 2, 1], vertical_alignment="bottom")
                pick_a = ap1.selectbox(
                    "同事 A",
                    options=ft_opts,
                    format_func=lambda e: f"{by_emp_all[e]['display_name']}（{short_shop_name(by_emp_all[e]['home_shop'])}）",
                    key=f"avoid-a-{week_start.isoformat()}",
                )
                pick_b = ap2.selectbox(
                    "同事 B",
                    options=[e for e in ft_opts if e != pick_a],
                    format_func=lambda e: f"{by_emp_all[e]['display_name']}（{short_shop_name(by_emp_all[e]['home_shop'])}）",
                    key=f"avoid-b-{week_start.isoformat()}",
                )
                if ap3.button("➕ 加入", width="stretch", key=f"avoid-add-{week_start.isoformat()}"):
                    save_avoid_pairs("retail", [*cur_avoid, (pick_a, pick_b)])
                    st.toast("已儲存避免同場配對規則！")
                    st.rerun()

        # Show exact reported manual PT shifts & locked leaves right inside the generation box so there is zero confusion!
        by_emp_map = {p["employee_no"]: p for p in pool_people}
        pt_emp_set = {p["employee_no"] for p in pool_people if p.get("is_pt") and p["home_shop"] in set(picked_shops)}
        preview_locked = build_locked_cells(
            existing_week,
            keep_existing_work=(mode == "fill_blanks"),
            keep_regular_rest=(mode != "fresh_all"),
            pt_emps=pt_emp_set,
            flexible_pt=flexible_pt,
        )
        preview_pt_offers = extract_pt_offers(existing_week, pt_emp_set) if flexible_pt else []
        if preview_locked or preview_pt_offers:
            locked_pt_tags = []
            locked_leave_tags = []
            locked_ft_work_cnt = 0
            for (emp, iso), cell in sorted(preview_locked.items(), key=lambda kv: (kv[0][1], kv[0][0])):
                person = by_emp_map.get(emp)
                pname = person["display_name"] if person else emp
                stxt = cell["shift_text"]
                wd_zh = _WEEKDAYS_ZH[pd.Timestamp(iso).weekday()]
                if is_leave_text(stxt):
                    locked_leave_tags.append(f"{pname} {iso[5:]}（週{wd_zh}）{stxt}")
                elif emp in pt_emp_set:
                    sname = short_shop_name(cell["shop_code"])
                    locked_pt_tags.append(f"{pname} {iso[5:]}（週{wd_zh}）{sname} {stxt}")
                else:
                    locked_ft_work_cnt += 1
            for off in sorted(preview_pt_offers, key=lambda o: (o["work_date"], o["employee_no"])):
                person = by_emp_map.get(off["employee_no"])
                pname = person["display_name"] if person else off["employee_no"]
                wd_zh = _WEEKDAYS_ZH[pd.Timestamp(off["work_date"]).weekday()]
                sname = short_shop_name(off["shop_code"])
                locked_pt_tags.append(f"{pname} {off['work_date'][5:]}（週{wd_zh}）{sname} {off['shift_text']}")
            parts = []
            if locked_pt_tags:
                pt_hdr = "👤 **已報更兼職（優先採用、過剩可省回）**" if flexible_pt else "👤 **已鎖定兼職更**"
                parts.append(f"{pt_hdr}：" + "、".join(locked_pt_tags[:12]) + (f" …共 {len(locked_pt_tags)} 格" if len(locked_pt_tags) > 12 else ""))
            if locked_leave_tags:
                parts.append("🌴 **已鎖定假期**：" + "、".join(locked_leave_tags[:12]) + (f" …共 {len(locked_leave_tags)} 格" if len(locked_leave_tags) > 12 else ""))
            if locked_ft_work_cnt:
                parts.append(f"📌 **已鎖定現有全職班次**：{locked_ft_work_cnt} 格")
            if parts:
                st.info("🔒 **今次排班已讀取以下項目（唔使重打）：**\n\n" + "\n\n".join(parts))
            if locked_pt_tags:
                if st.button(
                    f"🧹 清除所選分店本週全部 {len(locked_pt_tags)} 格兼職更（重新填已報更兼職）",
                    key=f"ai-clear-pt-{week_start.isoformat()}",
                ):
                    removed = clear_week_shifts(week_start.isoformat(), week_end.isoformat(), employee_nos=pt_emp_set)
                    st.toast(f"已清除本週 {removed} 格兼職更！可於主表格重新只填已報更的兼職。")
                    st.rerun()

        if st.button(
            "✨ 開始 AI 智能排班",
            type="primary",
            width="stretch",
            disabled=not picked_shops,
            key=f"ai-go-{week_start.isoformat()}",
        ):
            save_week_note(week_start.isoformat(), notes)
            new_id = submit_roster_ai_job(
                week_dates,
                pool_people,
                staff_df=staff_df,
                user_instructions=notes,
                keep_existing_work=(mode == "fill_blanks"),
                keep_regular_rest=(mode != "fresh_all"),
                selected_shops=list(picked_shops),
                auto_fill_pt=False,
                flexible_pt=flexible_pt,
                auto_apply=True,
            )
            st.session_state[task_key] = new_id
            st.rerun()


@st.dialog("⚙️ 編輯分店排班規矩（Base Rules）", width="large")
def open_shop_rules_dialog(pool, pool_shop_list):
    shop_codes = [c for c, _ in pool_shop_list]
    rules = load_shop_rules(pool, shop_codes=shop_codes)

    picked = st.segmented_control(
        "選擇分店",
        options=shop_codes,
        default=shop_codes[0],
        format_func=lambda c: short_shop_name(c),
        label_visibility="collapsed",
        key=f"rules-shop-{pool}",
    ) or shop_codes[0]

    rule = rules[picked]
    st.caption(f"設定 **{shop_label(picked) or picked}** 的預設班次、每日最少人手、補鐘短更及特殊規矩（儲存後即生效於 AI 排班）。")

    c1, c2, c3, c4 = st.columns(4)
    min_wd = c1.number_input("平日最少人數", min_value=1, max_value=12, value=int(rule["min_weekday"]), key=f"r-mwd-{picked}")
    min_sat = c2.number_input("週六最少人數", min_value=1, max_value=12, value=int(rule["min_sat"]), key=f"r-msat-{picked}")
    min_sun = c3.number_input("週日最少人數", min_value=1, max_value=12, value=int(rule["min_sun"]), key=f"r-msun-{picked}")
    min_ph = c4.number_input("公眾假最少人數", min_value=1, max_value=12, value=int(rule["min_ph"]), key=f"r-mph-{picked}")

    s1, s2 = st.columns(2)
    wd_txt = s1.text_area(
        "平日班次（每行一更，可加 `| PT優先`）",
        value=_slots_to_text(rule["weekday_slots"]),
        height=115,
        key=f"r-wd-{picked}",
    )
    sat_txt = s2.text_area(
        "週六班次（每行一更）",
        value=_slots_to_text(rule["sat_slots"]),
        height=115,
        key=f"r-sat-{picked}",
    )

    s3, s4 = st.columns(2)
    sun_txt = s3.text_area(
        "週日班次（每行一更）",
        value=_slots_to_text(rule["sun_slots"]),
        height=110,
        key=f"r-sun-{picked}",
    )
    ph_txt = s4.text_area(
        "公眾／勞工假班次（每行一更）",
        value=_slots_to_text(rule["ph_slots"]),
        height=110,
        key=f"r-ph-{picked}",
    )

    o1, o2 = st.columns(2)
    comp_txt = o1.text_area(
        "可用補鐘短更（每行一更，例如 09:45-17:00）",
        value=_slots_to_text(rule["comp_shifts"]),
        height=90,
        key=f"r-comp-{picked}",
    )
    ov_txt = o2.text_area(
        "特殊不計 OT 班次（格式：`時間 = 0`，例如補 15 分鐘午膳）",
        value=_overrides_to_text(rule.get("ot_delta_overrides")),
        height=90,
        key=f"r-ov-{picked}",
    )

    extra_notes = st.text_area(
        "分店特別備註（給 AI 參考的廣東話／中文規矩）",
        value=rule.get("extra_notes") or "",
        height=85,
        key=f"r-notes-{picked}",
    )

    if st.button(f"💾 儲存 {short_shop_name(picked)} 規矩", type="primary", width="stretch", key=f"r-save-{picked}"):
        save_shop_rule(
            pool,
            picked,
            {
                "min_weekday": int(min_wd),
                "min_sat": int(min_sat),
                "min_sun": int(min_sun),
                "min_ph": int(min_ph),
                "weekday_slots": _text_to_slots(wd_txt),
                "sat_slots": _text_to_slots(sat_txt),
                "sun_slots": _text_to_slots(sun_txt),
                "ph_slots": _text_to_slots(ph_txt),
                "comp_shifts": _text_to_slots(comp_txt),
                "ot_delta_overrides": _text_to_overrides(ov_txt),
                "extra_notes": extra_notes.strip(),
            },
        )
        st.toast(f"✅ 已儲存 {short_shop_name(picked)} 排班規矩。")
        st.rerun()


@st.dialog("⏱️ 零售待補鐘 & 剩餘休假一覽", width="large")
def open_balances_dialog(week_dates, pool_people, staff_df):
    balances = compute_retail_balances(pool_people, week_dates, staff_df=staff_df)
    ft_people = [p for p in pool_people if not p["is_pt"]]
    if not ft_people:
        st.info("目前沒有全職零售同事。")
        return

    sample_close = next((balances[p["employee_no"]]["close_month"] for p in ft_people if p["employee_no"] in balances), "")
    st.caption(
        f"自動由系統結轉檔（**{sample_close}**）計起，加減截至 **{week_dates[0] - timedelta(days=1)}** 的已排／實際更表、"
        "公眾假期及病假規則。如需額外調整補鐘結餘，可直接修改「手動調整 (h)」並儲存。"
    )

    rows = []
    emp_order = []
    for p in ft_people:
        emp = p["employee_no"]
        b = balances.get(emp) or {}
        emp_order.append(emp)
        rows.append(
            {
                "同事": f"{p['display_name']} ({emp})",
                "常駐店": short_shop_name(p["home_shop"]),
                "剩餘休假": b.get("rest_remaining", 0.0),
                "休假計算明細": b.get("rest_breakdown", ""),
                "上月結轉OT": b.get("ot_opening", 0.0),
                "本月累計OT": b.get("ot_month_delta", 0.0),
                "手動調整(h)": b.get("ot_manual_offset", 0.0),
                "調整備註": b.get("ot_manual_note", ""),
                "最新待補鐘": b.get("ot_balance", 0.0),
            }
        )

    df = pd.DataFrame(rows)
    edited = st.data_editor(
        df,
        hide_index=True,
        num_rows="fixed",
        disabled=["同事", "常駐店", "剩餘休假", "休假計算明細", "上月結轉OT", "本月累計OT", "最新待補鐘"],
        column_config={
            "剩餘休假": st.column_config.NumberColumn("剩餘休假(日)", format="%.1f"),
            "上月結轉OT": st.column_config.NumberColumn("上月OT(h)", format="%+.2f"),
            "本月累計OT": st.column_config.NumberColumn("本月累計(h)", format="%+.2f"),
            "手動調整(h)": st.column_config.NumberColumn("手動調整(h)", step=0.25, format="%+.2f"),
            "最新待補鐘": st.column_config.NumberColumn("最新待補鐘(h)", format="%+.2f"),
        },
        width="stretch",
        height=min(460, 44 + len(rows) * 36),
        key=f"bal-editor-{week_dates[0].isoformat()}",
    )

    if st.button("💾 儲存手動補鐘調整", type="primary", width="stretch", key=f"bal-save-{week_dates[0].isoformat()}"):
        updates = []
        for idx, emp in enumerate(emp_order):
            updates.append(
                {
                    "employee_no": emp,
                    "offset_hours": float(edited.iloc[idx]["手動調整(h)"] or 0.0),
                    "note": str(edited.iloc[idx]["調整備註"] or "").strip(),
                }
            )
        bulk_save_ot_adjustments(updates)
        st.toast("✅ 已更新待補鐘手動調整。")
        st.rerun()
