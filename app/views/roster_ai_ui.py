"""Mom-friendly dialogs for Retail AI Smart Roster Scheduling, Shop Base Rules, and Live OT/Rest Balances."""

from datetime import date, timedelta
import time

import pandas as pd
import streamlit as st

from app.views.roster_board import short_shop_name
from payroll.core.settings import shop_label
from payroll.roster.ai_scheduler import (
    apply_ai_schedule,
    build_locked_cells,
    clear_roster_ai_job,
    default_ai_shops,
    extract_pt_offers,
    get_roster_ai_job,
    submit_roster_ai_job,
)
from payroll.roster.history import build_staff_profiles, compute_retail_balances, week_holiday_context
from payroll.roster.image import render_all_shops_overview_jpeg, render_all_shops_overview_pdf
from payroll.roster.store import (
    append_week_feedback_history,
    bulk_save_ot_adjustments,
    bulk_save_ot_baselines,
    clear_week_feedback_history,
    clear_week_shifts,
    delete_ot_day_override,
    is_leave_text,
    load_avoid_pairs,
    load_shifts,
    load_shop_rules,
    load_week_feedback_history,
    load_week_note,
    normalize_shift_text,
    save_avoid_pairs,
    save_shop_rule,
    save_week_note,
    shift_polarity,
    upsert_ot_day_override,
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


def _render_preview_table(result, week_dates, pool_people, pool_shop_list, *, pool="retail"):
    shifts = result.get("shifts") or []
    deltas = result.get("staff_deltas") or {}
    daily_cov = result.get("daily_coverage") or {}
    by_key = {(s["employee_no"], s["work_date"]): s for s in shifts}
    day_cols = [f"週{_WEEKDAYS_ZH[d.weekday()]} {d.month}/{d.day}" for d in week_dates]
    is_prod = str(pool or "").strip().lower() == "production"

    # 1. Compact daily coverage strip
    cov_rows = []
    for sc, _lbl in pool_shop_list:
        rec = {"分店": short_shop_name(sc)}
        for col, d in zip(day_cols, week_dates):
            c = daily_cov.get(f"{sc}|{d.isoformat()}") or {}
            cnt = int(c.get("count") or 0)
            target = int(c.get("min_target") or 0)
            if is_prod:
                early = int(c.get("early") or 0)
                sen = int(c.get("senior") or 0)
                ok = cnt >= target
                icon = "✅" if ok else "⚠️"
                extra_bits = []
                if early:
                    extra_bits.append(f"{early}早06:00")
                if sen:
                    extra_bits.append(f"{sen}師傅")
                rec[col] = f"{icon} {cnt}人" + (f"（{'·'.join(extra_bits)}）" if extra_bits else "")
            else:
                am = int(c.get("am") or 0)
                pm = int(c.get("pm") or 0)
                lng = int(c.get("long") or 0)
                ok = cnt >= target and (am + lng) >= 1 and (pm + lng) >= 1
                icon = "✅" if ok else "⚠️"
                detail = f"{am}早{pm}夜" + (f"{lng}長" if lng else "")
                rec[col] = f"{icon} {cnt}人（{detail}）"
        cov_rows.append(rec)
    if cov_rows:
        st.markdown(f"**🏪 {len(cov_rows)} 店每日{'餅房' if is_prod else '開關舖'}人手一覽**")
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
        format_func=lambda c: f"全部 {len(shop_codes)} 店" if c == "ALL" else short_shop_name(c),
        key=f"ai-prev-shop-{pool}-{week_dates[0].isoformat()}",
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


def render_roster_ai_panel(week_dates, pool_people, pool_shop_list, staff_df, *, pool="retail", panel_key="roster-ai-panel-open"):
    """Inline full-width AI scheduling panel for Retail (5 shops) or Production (4 shop bakeries; 3F untouched)."""
    pool_norm = str(pool or "retail").strip().lower()
    is_prod = pool_norm == "production"
    week_start = week_dates[0]
    week_end = week_dates[-1]
    task_key = f"roster-ai-task-{pool_norm}-{week_start.isoformat()}" if is_prod else f"roster-ai-task-{week_start.isoformat()}"
    last_req_key = f"roster-ai-last-req-{pool_norm}-{week_start.isoformat()}"
    cached_imgs_key = f"roster-ai-cached-imgs-{pool_norm}-{week_start.isoformat()}"
    notes_key = f"ai-notes-{pool_norm}-{week_start.isoformat()}"
    note_storage_key = f"production:{week_start.isoformat()}" if is_prod else week_start.isoformat()

    # For production, strictly scope AI scheduling to the 4 shop bakeries (3F central kitchen & pastry untouched!)
    if is_prod:
        allowed_prod = set(default_ai_shops("production"))
        ai_shop_list = [(c, lbl) for c, lbl in pool_shop_list if c in allowed_prod] or list(pool_shop_list)
        ai_shop_set = {c for c, _ in ai_shop_list}
        ai_people = [p for p in pool_people if p.get("home_shop") in ai_shop_set]
    else:
        ai_shop_list = list(pool_shop_list)
        ai_people = list(pool_people)

    dept_short = "生產門市餅房" if is_prod else "零售"

    with st.container(border=True):
        hdr_l, hdr_r = st.columns([5, 1], vertical_alignment="center")
        h_ctx = week_holiday_context(week_dates, pool=pool_norm)
        ph_labels = [
            f"{d['date'][5:]} {d['label']}"
            for d in h_ctx["days"]
            if d["day_type"] == "PH" or "平安夜" in d["label"] or "除夕" in d["label"]
        ]
        span_txt = f"{week_start.month}月{week_start.day}日（一）– {week_end.month}月{week_end.day}日（日）"
        title_scope = (
            f"生產 {len(ai_shop_list)} 間門市餅房 · {span_txt} · 3/F 維持手動"
            if is_prod
            else f"零售全 {len(ai_shop_list)} 店 · {span_txt}"
        )
        hdr_l.markdown(
            f"### ✨ AI 智能排班（{title_scope}）"
            + (f"　🎉 {'、'.join(ph_labels)}" if ph_labels else "")
        )
        if hdr_r.button("✖️ 收起", key=f"ai-close-{pool_norm}-{week_start.isoformat()}", width="stretch"):
            st.session_state[panel_key] = False
            st.rerun()

        balances = compute_retail_balances(ai_people, week_dates, pool=pool_norm, staff_df=staff_df)
        ot_highlights = []
        rest_highlights = []
        for p in ai_people:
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
                    stage = cur.get("stage") or f"正在呼叫 Google Vertex AI (gemini-helium) 編排{dept_short}更表…"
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

        # Result summary (auto-applied for normal runs; confirmation/clarification gate for photo edits & Plan B)
        if job and job["status"] == "done" and job.get("result"):
            res = job["result"]
            auto_applied = bool(res.get("auto_applied"))
            applied_cnt = int(res.get("applied_count") or 0)
            unclear_items = res.get("unclear_items") or []
            pending_confirm = bool(res.get("pending_confirmation")) and not auto_applied
            if auto_applied and res.get("refine_mode"):
                hdr_badge = f"✅ 已基於原更表精準微調 {int(res.get('changed_cell_count') or 0)} 格（共 {applied_cnt} 格已更新）"
            elif auto_applied:
                hdr_badge = f"✅ 已自動套用到下方更表（共 {applied_cnt} 格）"
            elif unclear_items:
                hdr_badge = f"❓ 圖片有 {len(unclear_items)} 處唔夠清晰，尚未套用（請先確認以下問題，AI 沒有亂估）"
            elif pending_confirm:
                hdr_badge = "👀 圖片識別完成（尚未套用，請核對下方改動後按「確認套用」）"
            else:
                hdr_badge = "📋 Plan B 預演完成（尚未覆蓋主更表）"

            if unclear_items:
                st.warning(
                    f"**{hdr_badge}**（引擎：`{res.get('model', '')}`）\n\n{res.get('summary_zh') or '請先確認圖片中不清晰的位置，確認後 AI 會立即按你的回覆準確更新更表。'}"
                )
            else:
                st.success(
                    f"**{hdr_badge}**（引擎：`{res.get('model', '')}`"
                    + (" · 已自動補位修復" if res.get("retried") else "")
                    + f"）\n\n{res.get('summary_zh') or f'已完成{dept_short}下星期更表編排。'}"
                )

            img_changes = res.get("image_changes_zh") or []
            if img_changes:
                chg_title = (
                    f"🔄 本輪 AI 微調改動明細（共 {len(img_changes)} 項）"
                    if res.get("refine_mode")
                    else f"📸 AI 從圖片識別到的修改（共 {len(img_changes)} 項）"
                )
                st.info(
                    "\n".join(f"- {ln}" for ln in img_changes),
                    title=chg_title,
                )

            # Interactive Clarification / Correction box whenever AI has unclear items OR photo confirmation is pending
            last_req = st.session_state.get(last_req_key) or {}
            if unclear_items or pending_confirm:
                with st.container(border=True):
                    if unclear_items:
                        st.markdown("#### ❓ AI 睇唔清楚以下項目（請逐項回覆或說明，唔使重新上載圖片）")
                        answers = []
                        for u_idx, u_it in enumerate(unclear_items):
                            tag_parts = [x for x in (u_it.get("staff_label"), u_it.get("work_date")) if x]
                            hdr_u = f"**{' · '.join(tag_parts)}**：" if tag_parts else f"**項目 {u_idx + 1}**："
                            st.markdown(f"{hdr_u}{u_it.get('question_zh') or ''}")
                            if u_it.get("what_ai_saw"):
                                st.caption(f"AI 睇到：{u_it['what_ai_saw']}")
                            ans = st.text_input(
                                f"你的確認回覆（項目 {u_idx + 1}）",
                                placeholder="例如：改做休假 / 維持原班 / 調去荃灣 12:15-21:45",
                                key=f"ai-clarify-{task_id}-{u_idx}",
                            )
                            if ans.strip():
                                label_prefix = f"{' '.join(tag_parts)}：" if tag_parts else ""
                                answers.append(f"{label_prefix}{ans.strip()}")
                    else:
                        answers = []
                        st.markdown("**✏️ 核對上方識別結果——如果有讀錯／漏改，可直接喺度補充叫 AI 再修正（唔使重新上載圖片）**")
                    extra_fix = st.text_input(
                        "額外補充／更正說明（可選）",
                        placeholder="例如：陳小姐紅筆寫嘅係 Eudora 放週五唔係週四；Carol 唔使去 TW",
                        key=f"ai-clarify-extra-{task_id}",
                    )
                    if extra_fix.strip():
                        answers.append(extra_fix.strip())
                    attached_ref_imgs = last_req.get("reference_images") or st.session_state.get(cached_imgs_key) or []
                    if attached_ref_imgs:
                        st.caption(
                            f"📎 會自動帶同剛才上載嘅 {len(attached_ref_imgs)} 份原圖一齊重新核對（唔使重新上載），並由原本未套用嘅更表重新改起，唔會疊加錯嘅草稿。"
                        )
                    if st.button(
                        "🔁 帶住以上回覆，再請 AI 精準修改",
                        type="primary" if unclear_items else "secondary",
                        width="stretch",
                        disabled=not answers,
                        key=f"ai-clarify-rerun-{task_id}",
                    ):
                        prev_note = str(last_req.get("user_instructions") or "").strip()
                        clarify_block = "【用戶確認及更正】\n" + "\n".join(f"- {a}" for a in answers)
                        clean_combined_note = (prev_note + "\n" + clarify_block).strip() if prev_note else clarify_block
                        if img_changes:
                            prev_draft_block = (
                                "【上一輪草稿 AI 識別結果（請重新核對原圖，並按下方用戶更正修正錯誤部分，切勿重犯）】\n"
                                + "\n".join(f"- {ln}" for ln in img_changes[:20])
                            )
                            ai_prompt_note = "\n".join(
                                p for p in (prev_note, prev_draft_block, clarify_block) if p
                            )
                        else:
                            ai_prompt_note = clean_combined_note
                        save_week_note(note_storage_key, clean_combined_note)
                        st.session_state[f"ai-notes-{pool_norm}-{week_start.isoformat()}"] = clean_combined_note
                        clear_roster_ai_job(task_id)
                        new_id = submit_roster_ai_job(
                            week_dates,
                            ai_people,
                            pool=pool_norm,
                            staff_df=staff_df,
                            user_instructions=ai_prompt_note,
                            reference_images=attached_ref_imgs or None,
                            image_mode=last_req.get("image_mode") or "rebalance",
                            refine_existing=bool(last_req.get("refine_existing", True)),
                            feedback_history=load_week_feedback_history(note_storage_key),
                            note_storage_key=note_storage_key,
                            keep_existing_work=bool(last_req.get("keep_existing_work", False)),
                            keep_regular_rest=bool(last_req.get("keep_regular_rest", True)),
                            selected_shops=last_req.get("selected_shops") or list(res.get("selected_shops") or []),
                            auto_fill_pt=False,
                            flexible_pt=bool(last_req.get("flexible_pt", True)),
                            auto_apply=True,
                        )
                        st.session_state[last_req_key] = {
                            **last_req,
                            "user_instructions": clean_combined_note,
                            "reference_images": attached_ref_imgs or None,
                        }
                        st.session_state[task_key] = new_id
                        st.rerun()

            skipped_inactive = res.get("skipped_inactive") or []
            if skipped_inactive:
                sk_lines = "、".join(f"**{x['display_name']}**（{x['reason']}）" for x in skipped_inactive)
                st.info(f"⏸️ **已自動跳過暫停排班同事**：{sk_lines}（如需提前返工，直接於主表格填入該日班次即可）")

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
            excl_set = set(res.get("excluded_employees") or []) | {x["employee_no"] for x in skipped_inactive}
            excl_names = res.get("excluded_names") or []
            preview_shops = (
                [(c, lbl) for c, lbl in ai_shop_list if c in set(sel_shops)]
                if sel_shops
                else ai_shop_list
            )
            preview_people = [
                p for p in ai_people
                if p["employee_no"] not in excl_set and (not sel_shops or p["home_shop"] in set(sel_shops))
            ]
            plan_tag = f" · Plan B（不計 {'、'.join(excl_names)}）" if excl_names else ""
            fname_plan = "_PlanB" if excl_names else ""
            if not auto_applied:
                st.markdown(f"**📋 預覽已選 {len(preview_shops)} 店新更表{plan_tag}**")
                _render_preview_table(res, week_dates, preview_people, preview_shops, pool=pool_norm)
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
            pv_rules = load_shop_rules(pool_norm, shop_codes=pv_codes)
            e1, e2 = st.columns(2)
            e1.download_button(
                f"🖼️ 下載全 {len(pv_codes)} 店審閱總圖{(' (Plan B JPEG)' if excl_names else ' (JPEG · WhatsApp 審閱)')}",
                data=lambda: render_all_shops_overview_jpeg(
                    preview_people,
                    week_dates,
                    res.get("shifts") or [],
                    pv_codes,
                    title_override=f"{dept_short} {len(pv_codes)} 店 · {'Plan B 備案更表（不計 ' + '、'.join(excl_names) + '）' if excl_names else '每週更表總覽（審閱版）'}",
                    summary_notes=pv_notes,
                    balances=balances,
                    rules_by_shop=pv_rules,
                ),
                file_name=f"{dept_short}{len(pv_codes)}店{fname_plan}_審閱總圖_{span_tag}.jpg",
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
                    title_override=f"{dept_short} {len(pv_codes)} 店 · {'Plan B 備案更表（不計 ' + '、'.join(excl_names) + '）' if excl_names else '每週更表總覽（審閱版）'}",
                    summary_notes=pv_notes,
                    balances=balances,
                    rules_by_shop=pv_rules,
                ),
                file_name=f"{dept_short}{len(pv_codes)}店{fname_plan}_一頁總表_{span_tag}.pdf",
                mime="application/pdf",
                width="stretch",
                on_click="ignore",
                key=f"ai-dl-pdf-{task_id}",
            )

            a1, a2 = st.columns([1.8, 1.0])
            if auto_applied:
                if a1.button("✅ 完成並收起面板", type="primary", width="stretch", key=f"ai-done-close-{task_id}"):
                    clear_roster_ai_job(task_id)
                    save_week_note(note_storage_key, "")
                    st.session_state.pop(notes_key, None)
                    st.session_state.pop(task_key, None)
                    st.session_state[panel_key] = False
                    st.rerun()
            else:
                apply_lbl = (
                    "⚠️ 忽略未明項目，直接套用目前預覽"
                    if unclear_items
                    else ("✅ 確認圖片識別無誤，套用到下星期更表" if pending_confirm else "✅ 改用此 Plan B 套用到下星期更表")
                )
                if a1.button(
                    apply_lbl,
                    type="secondary" if unclear_items else "primary",
                    width="stretch",
                    key=f"ai-apply-{task_id}",
                ):
                    count = apply_ai_schedule(res)
                    if pending_confirm:
                        try:
                            append_week_feedback_history(
                                res.get("note_storage_key") or note_storage_key,
                                {
                                    "mode": "refine" if res.get("refine_mode") else (res.get("image_mode") or "solve"),
                                    "note": str(res.get("user_instructions") or "")[:300],
                                    "image_count": int(res.get("image_count") or 0),
                                    "changes_zh": list(res.get("image_changes_zh") or [])[:12],
                                },
                            )
                        except Exception:
                            pass
                    save_week_note(note_storage_key, "")
                    st.session_state.pop(notes_key, None)
                    clear_roster_ai_job(task_id)
                    st.session_state.pop(task_key, None)
                    st.session_state.pop(last_req_key, None)
                    st.session_state[panel_key] = False
                    st.toast(f"✅ 已套用 {count} 格更表！可直接點擊格子微調或下載圖片。")
                    st.rerun()
            if a2.button("🔄 重新生成", width="stretch", key=f"ai-regen-{task_id}"):
                clear_roster_ai_job(task_id)
                if auto_applied:
                    save_week_note(note_storage_key, "")
                    st.session_state.pop(notes_key, None)
                st.session_state.pop(task_key, None)
                st.rerun()

            # Auto-generated Plan B card whenever < 1 month newcomers are detected by join_date
            plan_b = res.get("plan_b")
            if isinstance(plan_b, dict) and plan_b.get("shifts"):
                pb_excl_set = set(plan_b.get("excluded_employees") or []) | {x["employee_no"] for x in skipped_inactive}
                pb_excl_names = plan_b.get("excluded_names") or []
                pb_people = [
                    p for p in ai_people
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
                            title_override=f"{dept_short} {len(pv_codes)} 店 · Plan B 備案（不計 {'、'.join(pb_excl_names)}）",
                            summary_notes=pb_notes,
                            balances=balances,
                            rules_by_shop=pv_rules,
                        ),
                        file_name=f"{dept_short}{len(pv_codes)}店_PlanB_一頁總表_{span_tag}.pdf",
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
                            title_override=f"{dept_short} {len(pv_codes)} 店 · Plan B 備案（不計 {'、'.join(pb_excl_names)}）",
                            summary_notes=pb_notes,
                            balances=balances,
                            rules_by_shop=pv_rules,
                        ),
                        file_name=f"{dept_short}{len(pv_codes)}店_PlanB_審閱總圖_{span_tag}.jpg",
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
        shop_codes = [c for c, _ in ai_shop_list]
        picked_shops = st.pills(
            "🏪 選擇今次要排班的分店（未交更的分店可先取消勾選，系統唔會郁佢）",
            options=shop_codes,
            default=shop_codes,
            format_func=lambda c: short_shop_name(c),
            selection_mode="multi",
            key=f"ai-shops-{pool_norm}-{week_start.isoformat()}",
        ) or []

        if is_prod:
            # Show auto-detected long-leave / expired-contract staff right up front for transparency
            prod_profs = build_staff_profiles(ai_people, week_dates, pool="production", staff_df=staff_df)
            inactive_prev = [p for p in prod_profs if p.get("inactive_reason")]
            if inactive_prev:
                inact_txt = "、".join(f"**{p['display_name']}**（{p['inactive_reason']}）" for p in inactive_prev)
                st.caption(f"⏸️ 暫不自動排班：{inact_txt}（續約／復工後會自動恢復，或可直接在主表格手動排班）。")

        st.caption("💡 主表格手動填入的特別假期，以及每輪已套用的意見都會自動存入「本週 AI 修正紀錄」；新一輪直接輸入新改動即可，唔使重複打。")

        # Photo / marked-up roster import (e.g. printed or screenshot roster with red-pen edits from manager)
        with st.container(border=True):
            uploaded_imgs = st.file_uploader(
                "📸 上載已標註更表圖片／PDF（可選 · 支援手寫紅筆修改、截圖或多張分店相片）",
                type=["png", "jpg", "jpeg", "webp", "pdf"],
                accept_multiple_files=True,
                key=f"ai-ref-imgs-{pool_norm}-{week_start.isoformat()}",
                help="把之前版本印出來或喺電話畫咗紅筆修改嘅更表上載，AI 會自動識別手寫改動並按你揀嘅模式更新更表。",
            ) or []
            cached_imgs = st.session_state.get(cached_imgs_key) or []
            if uploaded_imgs:
                active_ref_payload = [
                    {
                        "bytes": uf.getvalue(),
                        "filename": str(getattr(uf, "name", "") or "roster.jpg"),
                        "mime_type": str(getattr(uf, "type", "") or ""),
                    }
                    for uf in uploaded_imgs
                ]
            else:
                active_ref_payload = list(cached_imgs)
                if active_ref_payload:
                    ci_l, ci_r = st.columns([4, 1], vertical_alignment="center")
                    cached_names = "、".join(str(x.get("filename") or "roster.jpg") for x in active_ref_payload[:4])
                    ci_l.caption(
                        f"📎 已自動保留上一輪上載嘅 {len(active_ref_payload)} 份原圖（{cached_names}）— 今輪會繼續帶同原圖核對。"
                    )
                    if ci_r.button(
                        "🗑️ 唔用舊圖",
                        key=f"ai-clear-cached-img-{pool_norm}-{week_start.isoformat()}",
                        width="stretch",
                    ):
                        st.session_state.pop(cached_imgs_key, None)
                        st.rerun()

            img_mode = "rebalance"
            if active_ref_payload:
                thumb_imgs = []
                pdf_names = []
                for item in active_ref_payload:
                    uname = str(item.get("filename") or "roster.jpg")
                    umime = str(item.get("mime_type") or "").lower()
                    if umime == "application/pdf" or uname.lower().endswith(".pdf"):
                        pdf_names.append(uname)
                    else:
                        thumb_imgs.append((item["bytes"], uname))
                if thumb_imgs:
                    with st.container(horizontal=True):
                        for raw_b, uname in thumb_imgs[:4]:
                            st.image(
                                raw_b,
                                caption=uname,
                                alt=f"Uploaded marked-up roster image {uname}",
                                width=200 if uploaded_imgs else 150,
                            )
                    if len(thumb_imgs) > 4:
                        st.caption(f"另有 {len(thumb_imgs) - 4} 張圖片已加入今次 AI 分析。")
                if pdf_names:
                    st.caption("📄 已上載 PDF：" + "、".join(pdf_names))

                img_mode_opts = ("rebalance", "exact_image")
                img_mode_labels = {
                    "rebalance": "按圖片修改＋自動重排平衡（推薦）",
                    "exact_image": "完全跟圖片版本匯入（連手寫修改，不自動重排）",
                }
                img_mode = st.segmented_control(
                    "圖片修改模式",
                    options=img_mode_opts,
                    default="rebalance",
                    format_func=lambda k: img_mode_labels[k],
                    key=f"ai-img-mode-{pool_norm}-{week_start.isoformat()}",
                ) or "rebalance"
                if img_mode == "rebalance":
                    st.caption("✅ AI 會鎖定圖片上的手寫／標註修改，再自動幫各店補位及平衡連休與人手。")
                else:
                    st.caption("📋 AI 會完整照圖片入面的版本（連同手寫修改）直接匯入更表，唔會自動重排其他格子，同時幫你檢查有無唔夠人或夜轉早。")

        # Show accumulated per-week feedback history so iterative corrections never forget earlier rounds!
        fb_history = load_week_feedback_history(note_storage_key)
        if fb_history:
            with st.expander(f"📝 本週 AI 修正紀錄（已記住 {len(fb_history)} 輪意見 · 唔會忘記上輪改動）", expanded=False):
                for h_item in fb_history:
                    r_no = h_item.get("round", "?")
                    ts = h_item.get("ts", "")
                    m_lbl = {"refine": "微調", "exact_image": "圖片匯入", "rebalance": "圖片重排"}.get(h_item.get("mode", ""), "排班")
                    bits = [f"**第 {r_no} 輪**（{ts} · {m_lbl}）"]
                    if h_item.get("image_count"):
                        bits.append(f"附 {h_item['image_count']} 張圖片")
                    if h_item.get("note"):
                        bits.append(f"備註：{h_item['note']}")
                    st.markdown(" — ".join(bits))
                    for ch_ln in (h_item.get("changes_zh") or [])[:5]:
                        st.caption(f"• {ch_ln}")
                if st.button("🧹 清除本週修正紀錄（重新開始）", key=f"ai-clear-hist-{pool_norm}-{week_start.isoformat()}"):
                    clear_week_feedback_history(note_storage_key)
                    st.toast("已清除本週 AI 修正紀錄。")
                    st.rerun()

        if notes_key not in st.session_state:
            saved_draft = load_week_note(note_storage_key)
            recorded_notes = {str(h.get("note") or "").strip()[:300] for h in fb_history if str(h.get("note") or "").strip()}
            if saved_draft and saved_draft.strip()[:300] in recorded_notes:
                save_week_note(note_storage_key, "")
                st.session_state[notes_key] = ""
            else:
                st.session_state[notes_key] = saved_draft
        notes_label = (
            f"🗣️ 本輪新要求／陳小姐新意見（過往 {len(fb_history)} 輪已存於上方紀錄，呢度直接輸入今輪新改動）"
            if fb_history
            else "🗣️ 本輪特別要求／陳小姐意見（套用後會自動存入修正紀錄，唔會遺失）"
        )
        notes = st.text_area(
            notes_label,
            placeholder=(
                "例如：星期三張師傅想放假；星期五灣仔餅房加多 1 個幫手；星期六楊師傅返半日 07:00-11:30…"
                if is_prod
                else "例如：陳小姐話 Eudora 改放三四五，Carol 唔好返週日早更，其餘照舊…"
            ),
            height=90,
            key=notes_key,
        )

        selected_emps = {p["employee_no"] for p in ai_people if p["home_shop"] in set(picked_shops)}
        existing_week = [
            r for r in load_shifts(week_start.isoformat(), week_end.isoformat(), pool=pool_norm)
            if r.get("employee_no") in selected_emps
        ]
        existing_work_cnt = sum(1 for r in existing_week if r.get("shift_text") and not is_leave_text(r["shift_text"]))
        if existing_work_cnt > 0:
            mode_opts = ("refine_existing", "fresh_all", "keep_all_leaves", "fill_blanks")
            mode_labels = {
                "refine_existing": "🔄 基於現有更表微調（推薦 · 唔成張重洗）",
                "fresh_all": "整週從頭重排（只保留年假／病假）",
                "keep_all_leaves": "重排上班（保留全部休假／年假）",
                "fill_blanks": "只補空白格（保留已填班次及假期）",
            }
            default_mode = "refine_existing"
        else:
            mode_opts = ("fill_blanks", "keep_all_leaves", "fresh_all")
            mode_labels = {
                "fill_blanks": "只補空白格（保留已填班次及假期）",
                "keep_all_leaves": "重排上班（保留全部休假／年假）",
                "fresh_all": "整週從頭重排（只保留年假／病假）",
            }
            default_mode = "fill_blanks"
        mode = st.segmented_control(
            "排班模式",
            options=mode_opts,
            default=default_mode,
            format_func=lambda k: mode_labels[k],
            key=f"ai-mode-{pool_norm}-{week_start.isoformat()}",
        ) or default_mode
        if existing_work_cnt > 0 and mode == "refine_existing":
            st.caption(f"🔄 偵測到本週已有 {existing_work_cnt} 格班次：將直接在現有更表上按今輪意見／圖片做**最小幅度微調**（記住過往修正紀錄，其餘已確認班次全部保留）。")
        elif existing_work_cnt > 0 and mode == "fresh_all":
            st.caption(f"♻️ 「整週從頭重排」會由零重新運算全週更表（只保留年假／病假／勞工假，仍會參考本週修正紀錄）。")
        elif existing_work_cnt > 0 and mode == "fill_blanks":
            st.warning(f"⚠️ 所選分店下星期已有 {existing_work_cnt} 格上班班次——「只補空白格」不會覆蓋舊班次。")

        has_pt_in_scope = any(p.get("is_pt") for p in ai_people)
        if not is_prod or has_pt_in_scope:
            flexible_pt = st.toggle(
                "彈性選用已報更兼職（優先全用幫全職放假，重疊過剩才省回；未報更兼職不會自動排班）",
                value=True,
                key=f"ai-flex-pt-{pool_norm}-{week_start.isoformat()}",
                help="系統只會使用你已在表格或備註填寫的已報更兼職，絕不會幫未報更的兼職自動排班。開啟彈性選用時，已報更兼職會優先全數採用，只在同日多餘重疊時才省回；關閉則強制鎖定每格已填兼職更。",
            )
        else:
            flexible_pt = False

        # Persistent Avoid-Pairing soft rules (saved locally in roster.db; never affects store staffing minimums)
        cur_avoid = load_avoid_pairs(pool_norm)
        by_emp_all = {p["employee_no"]: p for p in ai_people}
        avoid_label = (
            f"🤝 避免同{'店' if is_prod else '更'}配對（已設定 {len(cur_avoid)} 組 · 非必要盡量唔排一齊）"
            if cur_avoid
            else f"🤝 避免同{'店' if is_prod else '更'}配對（可選 · 設定盡量唔好排一齊返嘅同事）"
        )
        with st.expander(avoid_label, expanded=False):
            st.caption(
                "屬於軟性規矩：系統會盡量避免將兩人排喺同日同一餅房；若人手緊缺仍會優先確保夠人開工。"
                if is_prod
                else "屬於軟性規矩：兩位同事可以返同一間店（例如一早一夜），系統只會盡量避免將兩人排喺同店同更（如一齊返早更或一齊返夜更）；若人手真係緊缺仍會優先確保夠人開舖。"
            )
            if cur_avoid:
                for p_idx, (ea, eb) in enumerate(cur_avoid):
                    na = by_emp_all[ea]["display_name"] if ea in by_emp_all else ea
                    nb = by_emp_all[eb]["display_name"] if eb in by_emp_all else eb
                    ac1, ac2 = st.columns([4, 1], vertical_alignment="center")
                    ac1.markdown(f"- **{na}** × **{nb}**")
                    if ac2.button("移除", key=f"avoid-rm-{pool_norm}-{p_idx}-{ea}-{eb}"):
                        next_pairs = [pair for i_p, pair in enumerate(cur_avoid) if i_p != p_idx]
                        save_avoid_pairs(pool_norm, next_pairs)
                        st.rerun()
            ft_opts = [p["employee_no"] for p in ai_people if not p.get("is_pt")]
            if len(ft_opts) >= 2:
                ap1, ap2, ap3 = st.columns([2, 2, 1], vertical_alignment="bottom")
                pick_a = ap1.selectbox(
                    "同事 A",
                    options=ft_opts,
                    format_func=lambda e: f"{by_emp_all[e]['display_name']}（{short_shop_name(by_emp_all[e]['home_shop'])}）",
                    key=f"avoid-a-{pool_norm}-{week_start.isoformat()}",
                )
                pick_b = ap2.selectbox(
                    "同事 B",
                    options=[e for e in ft_opts if e != pick_a],
                    format_func=lambda e: f"{by_emp_all[e]['display_name']}（{short_shop_name(by_emp_all[e]['home_shop'])}）",
                    key=f"avoid-b-{pool_norm}-{week_start.isoformat()}",
                )
                if ap3.button("➕ 加入", width="stretch", key=f"avoid-add-{pool_norm}-{week_start.isoformat()}"):
                    save_avoid_pairs(pool_norm, [*cur_avoid, (pick_a, pick_b)])
                    st.toast("已儲存避免同場配對規則！")
                    st.rerun()

        # Show exact reported manual PT shifts & locked leaves right inside the generation box so there is zero confusion!
        by_emp_map = {p["employee_no"]: p for p in ai_people}
        pt_emp_set = {p["employee_no"] for p in ai_people if p.get("is_pt") and p["home_shop"] in set(picked_shops)}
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

        go_label = (
            f"📸 讀取 {len(active_ref_payload)} 份圖片並開始 AI {'微調' if mode == 'refine_existing' else '修改'}更表"
            if active_ref_payload
            else (
                "🔄 按今輪意見基於現有更表微調"
                if mode == "refine_existing"
                else "✨ 開始 AI 智能排班"
            )
        )
        if st.button(
            go_label,
            type="primary",
            width="stretch",
            disabled=not picked_shops,
            key=f"ai-go-{pool_norm}-{week_start.isoformat()}",
        ):
            save_week_note(note_storage_key, notes)
            ref_payload = list(active_ref_payload)
            if ref_payload:
                st.session_state[cached_imgs_key] = ref_payload
            req_kwargs = {
                "user_instructions": notes,
                "reference_images": ref_payload or None,
                "image_mode": img_mode,
                "refine_existing": (mode == "refine_existing"),
                "keep_existing_work": (mode == "fill_blanks"),
                "keep_regular_rest": (mode != "fresh_all"),
                "selected_shops": list(picked_shops),
                "flexible_pt": flexible_pt,
            }
            st.session_state[last_req_key] = req_kwargs
            new_id = submit_roster_ai_job(
                week_dates,
                ai_people,
                pool=pool_norm,
                staff_df=staff_df,
                user_instructions=notes,
                reference_images=ref_payload or None,
                image_mode=img_mode,
                refine_existing=(mode == "refine_existing"),
                feedback_history=fb_history,
                note_storage_key=note_storage_key,
                keep_existing_work=(mode == "fill_blanks"),
                keep_regular_rest=(mode != "fresh_all"),
                selected_shops=list(picked_shops),
                auto_fill_pt=False,
                flexible_pt=flexible_pt,
                auto_apply=True,
            )
            st.session_state[task_key] = new_id
            st.rerun()


def render_retail_ai_panel(week_dates, pool_people, pool_shop_list, staff_df, panel_key="roster-ai-panel-open"):
    """Backwards-compatible wrapper for retail AI panel."""
    return render_roster_ai_panel(week_dates, pool_people, pool_shop_list, staff_df, pool="retail", panel_key=panel_key)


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

    is_prod_rules = str(pool or "").strip().lower() == "production"
    c1, c2, c3, c4 = st.columns(4)
    if is_prod_rules:
        min_wd = c1.number_input("平日最少人數", min_value=1.0, max_value=12.0, step=0.5, format="%.1f", value=float(rule["min_weekday"]), key=f"r-mwd-{picked}")
        min_sat = c2.number_input("週六最少人數", min_value=1.0, max_value=12.0, step=0.5, format="%.1f", value=float(rule["min_sat"]), key=f"r-msat-{picked}")
        min_sun = c3.number_input("週日最少人數", min_value=1.0, max_value=12.0, step=0.5, format="%.1f", value=float(rule["min_sun"]), key=f"r-msun-{picked}")
        min_ph = c4.number_input("公眾假最少人數", min_value=1.0, max_value=12.0, step=0.5, format="%.1f", value=float(rule["min_ph"]), key=f"r-mph-{picked}")
        t1, t2, t3, t4 = st.columns(4)
        tgt_wd = t1.number_input("平日目標人數", min_value=float(min_wd), max_value=12.0, step=0.5, format="%.1f", value=max(float(min_wd), float(rule.get("target_weekday") or min_wd)), key=f"r-twd-{picked}")
        tgt_sat = t2.number_input("週六目標人數", min_value=float(min_sat), max_value=12.0, step=0.5, format="%.1f", value=max(float(min_sat), float(rule.get("target_sat") or min_sat)), key=f"r-tsat-{picked}")
        tgt_sun = t3.number_input("週日目標人數", min_value=float(min_sun), max_value=12.0, step=0.5, format="%.1f", value=max(float(min_sun), float(rule.get("target_sun") or min_sun)), key=f"r-tsun-{picked}")
        tgt_ph = t4.number_input("公眾假目標人數", min_value=float(min_ph), max_value=12.0, step=0.5, format="%.1f", value=max(float(min_ph), float(rule.get("target_ph") or min_ph)), key=f"r-tph-{picked}")
    else:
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
        def _hc_num(v):
            n = round(float(v) * 2.0) / 2.0
            return int(n) if n.is_integer() else n
        payload_rule = {
            "min_weekday": _hc_num(min_wd) if is_prod_rules else int(min_wd),
            "min_sat": _hc_num(min_sat) if is_prod_rules else int(min_sat),
            "min_sun": _hc_num(min_sun) if is_prod_rules else int(min_sun),
            "min_ph": _hc_num(min_ph) if is_prod_rules else int(min_ph),
            "weekday_slots": _text_to_slots(wd_txt),
            "sat_slots": _text_to_slots(sat_txt),
            "sun_slots": _text_to_slots(sun_txt),
            "ph_slots": _text_to_slots(ph_txt),
            "comp_shifts": _text_to_slots(comp_txt),
            "ot_delta_overrides": _text_to_overrides(ov_txt),
            "extra_notes": extra_notes.strip(),
        }
        if is_prod_rules:
            payload_rule.update({
                "target_weekday": _hc_num(tgt_wd),
                "target_sat": _hc_num(tgt_sat),
                "target_sun": _hc_num(tgt_sun),
                "target_ph": _hc_num(tgt_ph),
            })
        save_shop_rule(pool, picked, payload_rule)
        st.toast(f"✅ 已儲存 {short_shop_name(picked)} 排班規矩。")
        st.rerun()


_STATUS_LABELS = {
    "confirmed": "✅ 已確認",
    "matched": "✅ 更表與打卡吻合",
    "daka_adjusted": "⚠️ 已按打卡調整（待確認）",
    "review": "⚠️ 異常待核對",
    "incomplete": "⚠️ 打卡不全（沿用更表）",
    "scheduled": "🗓️ 預計更表",
    "roster_only": "📋 僅按更表",
    "leave": "休假",
}


@st.dialog("⏱️ 待補鐘對數中心 & 剩餘休假一覽", width="large")
def open_balances_dialog(week_dates, pool_people, staff_df, *, pool="retail"):
    balances = compute_retail_balances(pool_people, week_dates, pool=pool, staff_df=staff_df)
    ft_people = [p for p in pool_people if not p["is_pt"]]
    if not ft_people:
        st.info("目前沒有全職同事。")
        return

    wk_key = week_dates[0].isoformat()
    total_unreviewed = sum(int((balances.get(p["employee_no"]) or {}).get("ot_unreviewed_count") or 0) for p in ft_people)
    default_cutoff = week_dates[0] - timedelta(days=1)

    tab_opts = [
        "📊 全員補鐘總覽 & 基準鎖定",
        f"🔎 逐日更表 vs 打卡明細（待核對 {total_unreviewed}）" if total_unreviewed else "🔎 逐日更表 vs 打卡明細",
    ]
    active_tab = st.segmented_control(
        "補鐘分頁",
        options=tab_opts,
        default=tab_opts[0],
        label_visibility="collapsed",
        key=f"bal-tab-{pool}-{wk_key}",
    ) or tab_opts[0]

    if active_tab == tab_opts[0]:
        sample_close = next((balances[p["employee_no"]]["close_month"] for p in ft_people if p["employee_no"] in balances), "")
        locked_cnt = sum(1 for p in ft_people if (balances.get(p["employee_no"]) or {}).get("ot_baseline_date"))
        st.caption(
            f"已鎖定基準：{locked_cnt}/{len(ft_people)} 人｜系統結轉檔：**{sample_close}**｜"
            f"截至 **{default_cutoff.isoformat()}** 已自動結合「更表 + 實際 DAKA 打卡」核對。"
            "正數（`+`）= 公司欠同事補鐘；負數（`-`）= 同事欠時數。"
        )
        if total_unreviewed:
            st.warning(
                f"目前有 **{total_unreviewed}** 筆「更表 vs 實際打卡」差異尚未人手確認，請切換到「🔎 逐日更表 vs 打卡明細」一鍵確認。",
                title="待核對打卡差異",
            )

        rows = []
        emp_order = []
        for p in ft_people:
            emp = p["employee_no"]
            b = balances.get(emp) or {}
            emp_order.append(emp)
            unrev = int(b.get("ot_unreviewed_count") or 0)
            bl_dt = str(b.get("ot_baseline_date") or "")
            bl_note = str(b.get("ot_baseline_note") or "")
            ot_detail = f"{bl_note}｜{b.get('ot_breakdown', '')}" if bl_note else str(b.get("ot_breakdown") or "")
            rows.append(
                {
                    "同事": f"{p['display_name']} ({emp})",
                    "常駐店": short_shop_name(p["home_shop"]),
                    "基準日": bl_dt or f"結轉({b.get('close_month', '')})",
                    "基準結餘(h)": float(b.get("ot_opening") or 0.0),
                    "基準後累計(h)": float(b.get("ot_month_delta") or 0.0),
                    "待核對": f"⚠️ {unrev}日" if unrev else "✓",
                    "手動微調(h)": float(b.get("ot_manual_offset") or 0.0),
                    "調整備註": str(b.get("ot_manual_note") or ""),
                    "最新待補鐘(h)": float(b.get("ot_balance") or 0.0),
                    "補鐘來源說明": ot_detail,
                    "剩餘休假(日)": float(b.get("rest_remaining") or 0.0),
                    "休假計算明細": str(b.get("rest_breakdown") or ""),
                }
            )

        df = pd.DataFrame(rows)
        edited = st.data_editor(
            df,
            hide_index=True,
            num_rows="fixed",
            disabled=[
                "同事", "常駐店", "基準日", "基準結餘(h)", "基準後累計(h)",
                "待核對", "最新待補鐘(h)", "補鐘來源說明", "剩餘休假(日)", "休假計算明細",
            ],
            column_config={
                "基準結餘(h)": st.column_config.NumberColumn("基準結餘(h)", format="%+.2f"),
                "基準後累計(h)": st.column_config.NumberColumn("基準後累計(h)", format="%+.2f"),
                "手動微調(h)": st.column_config.NumberColumn("手動微調(h)", step=0.25, format="%+.2f"),
                "最新待補鐘(h)": st.column_config.NumberColumn("最新待補鐘(h)", format="%+.2f"),
                "剩餘休假(日)": st.column_config.NumberColumn("剩餘休假(日)", format="%.1f"),
            },
            width="stretch",
            height=min(440, 44 + len(rows) * 36),
            alt="全員待補鐘與剩餘休假總覽",
            key=f"bal-editor-{pool}-{wk_key}",
        )

        c_save, c_lock = st.columns(2, vertical_alignment="bottom")
        with c_save:
            if st.button("💾 儲存手動微調", type="primary", width="stretch", key=f"bal-save-{pool}-{wk_key}"):
                updates = []
                for idx, emp in enumerate(emp_order):
                    updates.append(
                        {
                            "employee_no": emp,
                            "offset_hours": float(edited.iloc[idx]["手動微調(h)"] or 0.0),
                            "note": str(edited.iloc[idx]["調整備註"] or "").strip(),
                        }
                    )
                bulk_save_ot_adjustments(updates)
                st.toast("✅ 已更新待補鐘手動微調。")
                st.rerun()

        with c_lock:
            lock_exp = st.expander("🔒 鎖定核對基準（避免舊表變動影響）", expanded=False, on_change="rerun")
            if lock_exp.open:
                st.caption("核對好所有同事結餘後，可鎖定截至指定日期的基準結餘；之後系統只會計算該日期**之後**的新班次與打卡。")
                bl_date_val = st.date_input(
                    "基準截止日期（含當日）",
                    value=default_cutoff,
                    key=f"bl-date-{pool}-{wk_key}",
                )
                bl_note_val = st.text_input(
                    "鎖定備註",
                    value=f"核對基準 ({bl_date_val.isoformat()})",
                    key=f"bl-note-{pool}-{wk_key}",
                )
                bl_rows = [
                    {
                        "同事": f"{p['display_name']} ({p['employee_no']})",
                        "鎖定結餘(h)": float((balances.get(p["employee_no"]) or {}).get("ot_balance") or 0.0),
                    }
                    for p in ft_people
                ]
                bl_edited = st.data_editor(
                    pd.DataFrame(bl_rows),
                    hide_index=True,
                    num_rows="fixed",
                    disabled=["同事"],
                    column_config={
                        "鎖定結餘(h)": st.column_config.NumberColumn("鎖定結餘(h)", step=0.25, format="%+.2f"),
                    },
                    width="stretch",
                    height=min(320, 44 + len(bl_rows) * 35),
                    alt="鎖定基準編輯表",
                    key=f"bl-editor-{pool}-{wk_key}",
                )
                if st.button("🔒 確認鎖定以上全部同事基準", type="primary", width="stretch", key=f"bl-commit-{pool}-{wk_key}"):
                    bl_payload = []
                    zero_adj = []
                    for idx, emp in enumerate(emp_order):
                        bl_payload.append(
                            {
                                "employee_no": emp,
                                "as_of_date": bl_date_val.isoformat(),
                                "balance_hours": float(bl_edited.iloc[idx]["鎖定結餘(h)"] or 0.0),
                                "note": bl_note_val.strip(),
                            }
                        )
                        zero_adj.append({"employee_no": emp, "offset_hours": 0.0, "note": ""})
                    bulk_save_ot_baselines(bl_payload)
                    bulk_save_ot_adjustments(zero_adj)
                    st.toast(f"✅ 已鎖定 {len(bl_payload)} 位同事截至 {bl_date_val.isoformat()} 的補鐘基準！")
                    st.rerun()
        return

    # Tab 2: Day-by-day Roster vs DAKA reconciliation ledger
    # Sort staff with unreviewed anomalies to the top so HR sees issues first
    sorted_ft = sorted(
        ft_people,
        key=lambda p: (-int((balances.get(p["employee_no"]) or {}).get("ot_unreviewed_count") or 0), p["home_shop"], p["employee_no"]),
    )
    emp_labels = []
    label_to_emp = {}
    for p in sorted_ft:
        emp = p["employee_no"]
        b = balances.get(emp) or {}
        u = int(b.get("ot_unreviewed_count") or 0)
        lbl = f"{'⚠️ ' if u else ''}{p['display_name']} ({short_shop_name(p['home_shop'])}) — 結餘 {float(b.get('ot_balance') or 0):+g}h" + (f"｜待核對 {u}日" if u else "")
        emp_labels.append(lbl)
        label_to_emp[lbl] = emp

    c_pick, c_filt = st.columns([3, 1.4], vertical_alignment="bottom")
    with c_pick:
        picked_lbl = st.selectbox("選擇同事查看逐日更表與打卡對照", options=emp_labels, key=f"ledger-emp-{pool}-{wk_key}")
    with c_filt:
        only_interesting = st.toggle("只看有異常／加減", value=True, key=f"ledger-filt-{pool}-{wk_key}")

    sel_emp = label_to_emp[picked_lbl]
    sel_b = balances.get(sel_emp) or {}
    bl_date_sel = str(sel_b.get("ot_baseline_date") or "")
    bl_hrs_sel = sel_b.get("ot_baseline_hours")
    bl_note_sel = str(sel_b.get("ot_baseline_note") or "")
    close_open = float(sel_b.get("ot_close_opening") or 0.0)
    close_lbl = str(sel_b.get("close_month") or "")
    st.caption(
        f"計算明細：**{sel_b.get('ot_breakdown', '')}**"
        + (f"｜鎖定說明：{bl_note_sel}" if bl_note_sel else "")
    )

    all_days = list(sel_b.get("ot_ledger_days") or [])
    pre_days = [d for d in all_days if d.get("pre_baseline")]
    post_days = [d for d in all_days if not d.get("pre_baseline")]

    def _is_interesting(d):
        return (
            d.get("needs_review")
            or d.get("status") == "confirmed"
            or abs(float(d.get("roster_delta") or 0)) >= 0.05
            or abs(float(d.get("daka_delta") or 0)) >= 0.05
            or abs(float(d.get("effective_delta") or 0)) >= 0.05
            or bool(d.get("flag_reason"))
        )

    table_rows = []
    # 1. Opening carry-over from previous month close (always show if non-zero so users see where +10.5h / +2.5h came from!)
    running = round(close_open * 4) / 4.0
    if abs(close_open) >= 0.05:
        table_rows.append(
            {
                "日期": f"{close_lbl} 結轉",
                "分店": "—",
                "更表班次": "上月結轉結餘",
                "實際打卡": "—",
                "打卡地點": "—",
                "更表加減": 0.0,
                "打卡建議": 0.0,
                "採用加減": close_open,
                "累計結餘": running,
                "狀態": "📌 上月結轉",
                "說明": f"來自 {close_lbl} 出糧結轉檔",
            }
        )

    # 2. Pre-baseline historical days (full +/- audit trail leading up to the locked baseline!)
    for d in pre_days:
        eff_v = float(d.get("effective_delta") or 0.0)
        running = round((running + eff_v) * 4) / 4.0
        if only_interesting and not _is_interesting(d):
            continue
        raw_st = _STATUS_LABELS.get(d.get("status"), str(d.get("status") or ""))
        table_rows.append(
            {
                "日期": d["date"],
                "分店": short_shop_name(d.get("shop_code") or ""),
                "更表班次": d.get("roster_text") or "—",
                "實際打卡": d.get("daka_text") or "—",
                "打卡地點": d.get("daka_places") or "—",
                "更表加減": float(d.get("roster_delta") or 0.0),
                "打卡建議": float(d.get("daka_delta") or 0.0),
                "採用加減": eff_v,
                "累計結餘": running,
                "狀態": f"歷史・{raw_st.replace('⚠️ ', '').replace('✅ ', '')}",
                "說明": d.get("flag_reason") or "",
            }
        )

    # 3. Locked baseline checkpoint row (shows exact hand-off into the live locked balance!)
    if bl_date_sel and bl_hrs_sel is not None:
        bl_val = round(float(bl_hrs_sel) * 4) / 4.0
        diff_vs_hist = round((bl_val - running) * 4) / 4.0
        running = bl_val
        note_bits = [bl_note_sel] if bl_note_sel else ["已鎖定核對基準"]
        if abs(diff_vs_hist) >= 0.05:
            note_bits.append(f"對數調整 {diff_vs_hist:+g}h")
        table_rows.append(
            {
                "日期": f"{bl_date_sel} 🔒",
                "分店": "—",
                "更表班次": "🔒 核對基準鎖定",
                "實際打卡": "—",
                "打卡地點": "—",
                "更表加減": 0.0,
                "打卡建議": 0.0,
                "採用加減": diff_vs_hist,
                "累計結餘": running,
                "狀態": "🔒 基準鎖定線",
                "說明": "｜".join(note_bits),
            }
        )

    # 4. Post-baseline live days (actually counted toward current balance & current week!)
    shown_post = []
    for d in post_days:
        eff_v = float(d.get("effective_delta") or 0.0)
        running = round((running + eff_v) * 4) / 4.0
        if only_interesting and not _is_interesting(d):
            continue
        shown_post.append(d)
        st_lbl = _STATUS_LABELS.get(d.get("status"), str(d.get("status") or ""))
        if d.get("in_current_week"):
            st_lbl = f"本週・{st_lbl}"
        table_rows.append(
            {
                "日期": d["date"],
                "分店": short_shop_name(d.get("shop_code") or ""),
                "更表班次": d.get("roster_text") or "—",
                "實際打卡": d.get("daka_text") or "—",
                "打卡地點": d.get("daka_places") or "—",
                "更表加減": float(d.get("roster_delta") or 0.0),
                "打卡建議": float(d.get("daka_delta") or 0.0),
                "採用加減": eff_v,
                "累計結餘": running,
                "狀態": st_lbl,
                "說明": d.get("flag_reason") or "",
            }
        )

    if not table_rows:
        st.success("此同事目前沒有任何超時／補鐘加減或打卡異常紀錄（可關閉右上角「只看有異常／加減」查看全部日子）。")
        return

    st.dataframe(
        pd.DataFrame(table_rows),
        hide_index=True,
        width="stretch",
        height=min(400, 44 + len(table_rows) * 35),
        column_config={
            "更表加減": st.column_config.NumberColumn("更表(h)", format="%+.2f"),
            "打卡建議": st.column_config.NumberColumn("打卡(h)", format="%+.2f"),
            "採用加減": st.column_config.NumberColumn("採用(h)", format="%+.2f"),
            "累計結餘": st.column_config.NumberColumn("累計結餘(h)", format="%+.2f"),
        },
        alt="逐日更表與實際打卡補鐘對照表",
    )

    editable_days = shown_post or post_days
    if not editable_days:
        st.caption("目前沒有基準日之後的排班紀錄可供單日覆寫；如需修改基準日結餘，請切回「📊 全員補鐘總覽 & 基準鎖定」。")
        return

    # 1-click day confirmation / override bar (for live post-baseline days)
    with st.container(border=True):
        st.markdown("**✏️ 單日確認／修正（僅針對基準日之後的日期，儲存後永久鎖定該日補鐘）**")
        day_opts = [
            f"{d['date']}｜更表 {float(d.get('roster_delta') or 0):+g}h｜打卡 {float(d.get('daka_delta') or 0):+g}h"
            + (f"｜{d.get('flag_reason')}" if d.get("flag_reason") else "")
            for d in editable_days
        ]
        # Default to first needs_review day if present
        def_idx = next((i for i, d in enumerate(editable_days) if d.get("needs_review")), 0)
        picked_day_lbl = st.selectbox("選擇日期", options=day_opts, index=def_idx, key=f"ledger-day-{sel_emp}-{wk_key}")
        day_obj = editable_days[day_opts.index(picked_day_lbl)]
        d_iso = day_obj["date"]

        b1, b2, b3, b4 = st.columns([1.2, 1.2, 1.4, 1.2], vertical_alignment="bottom")
        with b1:
            if st.button(
                f"✅ 採用打卡 ({float(day_obj.get('daka_delta') or 0):+g}h)",
                type="primary",
                width="stretch",
                key=f"ov-daka-{sel_emp}-{d_iso}",
            ):
                upsert_ot_day_override(
                    sel_emp,
                    d_iso,
                    delta_hours=float(day_obj.get("daka_delta") or 0.0),
                    source_choice="daka",
                    reason=f"已確認採用打卡 ({day_obj.get('daka_text') or ''})",
                )
                st.toast(f"✅ 已鎖定 {d_iso} 採用打卡 {float(day_obj.get('daka_delta') or 0):+g}h。")
                st.rerun()
        with b2:
            if st.button(
                f"📋 維持更表 ({float(day_obj.get('roster_delta') or 0):+g}h)",
                width="stretch",
                key=f"ov-roster-{sel_emp}-{d_iso}",
            ):
                upsert_ot_day_override(
                    sel_emp,
                    d_iso,
                    delta_hours=float(day_obj.get("roster_delta") or 0.0),
                    source_choice="roster",
                    reason=f"已確認維持更表 ({day_obj.get('roster_text') or ''})",
                )
                st.toast(f"✅ 已鎖定 {d_iso} 維持更表 {float(day_obj.get('roster_delta') or 0):+g}h。")
                st.rerun()
        with b3:
            custom_h = st.number_input(
                "自訂時數 (h)",
                value=float(day_obj.get("effective_delta") or 0.0),
                step=0.25,
                format="%.2f",
                key=f"ov-custom-val-{sel_emp}-{d_iso}",
            )
        with b4:
            if st.button("💾 儲存自訂", width="stretch", key=f"ov-custom-btn-{sel_emp}-{d_iso}"):
                upsert_ot_day_override(
                    sel_emp,
                    d_iso,
                    delta_hours=float(custom_h),
                    source_choice="manual",
                    reason="人手核對自訂",
                )
                st.toast(f"✅ 已鎖定 {d_iso} 為 {float(custom_h):+g}h。")
                st.rerun()

        if day_obj.get("status") == "confirmed":
            if st.button("↩️ 清除該日鎖定（回復自動比對）", key=f"ov-del-{sel_emp}-{d_iso}"):
                delete_ot_day_override(sel_emp, d_iso)
                st.toast(f"已清除 {d_iso} 手動鎖定。")
                st.rerun()
