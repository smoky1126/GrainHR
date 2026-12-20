"""Admin-only Multimodal AI Hiring Intelligence UI for office roles.

Two-stage workflow:
- Stage 1 (Primary): Single or batch CV / portfolio shortlisting for 1st interview.
- Stage 2 (Optional): Post-interview truth debrief (notes + 5-point checklist, plus optional RAM-only audio/video).
"""

import pandas as pd
import streamlit as st

from app.access import see_pay
from app.components.cards import kpi, page_header
from payroll.core.settings import ai_config
from payroll.hiring.jobs import (
    clear_finished_jobs,
    has_running_jobs,
    list_jobs_for_opening,
    submit_cv_job,
    submit_debrief_job,
)
from payroll.hiring.rubrics import ROLE_TEMPLATES, template_for
from payroll.hiring.store import (
    STATUS_LABELS,
    STATUS_OPTIONS,
    delete_candidate,
    get_candidate,
    list_candidates,
    list_jobs,
    purge_expired_candidates,
    recent_hiring_audit,
    save_job,
    set_candidate_status,
)

_CV_SCORE_LABELS = (
    ("roleSkillFit", "職位技能吻合"),
    ("stabilityAndTrackRecord", "穩定度與履歷實績"),
    ("executionComplexity", "實戰複雜度"),
    ("communicationAndPresentation", "表達與履歷呈現"),
    ("redFlagSafety", "風險安全度"),
)

_STAR_SCORE_LABELS = (
    ("specificityScore", "具體度 (Specificity)"),
    ("accountabilityScore", "當責度 (Accountability)"),
    ("roleCompetenceScore", "專業實戰 (Competence)"),
    ("coachabilityScore", "可教導性 (Coachability)"),
)

_FINDING_BADGES = {
    "verified": ("已核實", "green"),
    "positive_surprise": ("加分驚喜", "blue"),
    "contradiction": ("與履歷不符", "orange"),
    "new_red_flag": ("新風險", "red"),
}

_AUDIT_LABELS = {
    "create_job": "新增職位",
    "update_job": "更新職位",
    "cv_screen": "履歷評分",
    "interview_debrief": "面試分析",
    "status": "更改狀態",
    "delete_candidate": "刪除候選人",
    "pdpo_purge": "PDPO 清理",
}

_QUICK_ROLES = ("hr_admin", "graphic_designer", "customer_service", "accountant")


def _verdict_color(verdict):
    text = str(verdict or "")
    if any(w in text for w in ("強烈推薦", "強烈建議錄用", "HIRE")):
        return "green"
    if any(w in text for w in ("值得", "VERIFY")):
        return "blue"
    if any(w in text for w in ("謹慎", "風險", "CAUTION")):
        return "orange"
    if any(w in text for w in ("略過", "淘汰", "WALK_AWAY")):
        return "red"
    return "gray"


def _clamp_pct(value):
    try:
        return max(0, min(100, int(round(float(value)))))
    except (TypeError, ValueError):
        return 0


def _score_bars(scores_dict, label_pairs):
    cols = st.columns(len(label_pairs))
    for col, (key, label) in zip(cols, label_pairs):
        val = _clamp_pct((scores_dict or {}).get(key, 0))
        with col:
            st.caption(f"{label}：**{val}**")
            st.progress(val / 100.0)


@st.dialog("職位設定", width="large")
def _job_dialog(existing=None, preset_role=None):
    role_keys = list(ROLE_TEMPLATES.keys())
    default_role = (existing or {}).get("role_key") or preset_role or "hr_admin"
    if default_role not in role_keys:
        default_role = "custom_office"

    role_key = st.selectbox(
        "職位範本（決定預設 JD 與防造假面試清單）",
        role_keys,
        index=role_keys.index(default_role),
        format_func=lambda k: ROLE_TEMPLATES[k]["label"],
        key="hiring-dlg-role",
    )
    tpl = template_for(role_key)

    # Refresh template defaults when switching template during "create new job"
    prev_role = st.session_state.get("hiring-dlg-prev-role")
    if existing is None and prev_role != role_key:
        st.session_state["hiring-dlg-prev-role"] = role_key
        st.session_state["hiring-dlg-title"] = "" if role_key == "custom_office" else tpl["label"].split("（")[0]
        st.session_state["hiring-dlg-jd"] = tpl["default_jd"]
        st.session_state["hiring-dlg-must"] = tpl["must_haves"]

    title_default = (existing or {}).get("title") or st.session_state.get("hiring-dlg-title", "")
    jd_default = (existing or {}).get("jd") if existing else st.session_state.get("hiring-dlg-jd", tpl["default_jd"])
    must_default = (existing or {}).get("must_haves") if existing else st.session_state.get("hiring-dlg-must", tpl["must_haves"])
    sal_default = (existing or {}).get("salary_range", "")

    with st.form("hiring-job-form"):
        c1, c2 = st.columns([2, 1])
        title = c1.text_input("職位名稱", value=title_default, placeholder="例如：HR & Admin Officer / Senior Graphic Designer")
        salary_range = c2.text_input("預算月薪範圍（選填）", value=sal_default, placeholder="例如：HK$18,000 - $24,000")
        jd = st.text_area("職位說明（JD）", value=jd_default, height=120, placeholder="貼上工作職責與日常任務…")
        must_haves = st.text_area("核心必備條件（AI 評分重點）", value=must_default, height=120)
        status = "open"
        if existing is not None:
            status = st.segmented_control(
                "招聘狀態",
                options=["open", "closed"],
                default=existing.get("status") or "open",
                format_func=lambda s: "招聘中" if s == "open" else "已關閉",
            ) or "open"
        submitted = st.form_submit_button("儲存職位", type="primary", icon=":material/save:", width="stretch")

    if submitted:
        if not title.strip():
            st.error("請輸入職位名稱。")
            return
        new_id = save_job(
            title=title.strip(),
            role_key=role_key,
            jd=jd.strip(),
            must_haves=must_haves.strip(),
            salary_range=salary_range.strip(),
            job_id=existing["id"] if existing else None,
            status=status,
        )
        st.session_state["hiring-selected-job"] = new_id
        st.session_state.pop("hiring-dlg-prev-role", None)
        st.toast("已儲存職位設定。")
        st.rerun()


def _render_job_tracker(job_id):
    """Auto-polling background job tracker (only polls while jobs are active)."""
    running = has_running_jobs(job_id)

    @st.fragment(run_every="2s" if running else None)
    def _tracker_body():
        tasks = list_jobs_for_opening(job_id)
        if not tasks:
            return
        still_running = [t for t in tasks if t["status"] == "running"]
        done_tasks = [t for t in tasks if t["status"] == "done"]
        err_tasks = [t for t in tasks if t["status"] == "error"]

        # Trigger full page refresh once the last running job finishes so leaderboard updates immediately
        prev_running = st.session_state.get(f"hiring-was-running-{job_id}", False)
        st.session_state[f"hiring-was-running-{job_id}"] = bool(still_running)
        if prev_running and not still_running:
            st.rerun(scope="app")

        with st.container(border=True):
            h1, h2 = st.columns([4, 1], vertical_alignment="center")
            if still_running:
                h1.markdown(
                    f":material/progress_activity: **AI 正在背景分析 {len(still_running)} 項任務**（完成 {len(done_tasks)} · 失敗 {len(err_tasks)}）"
                )
            else:
                h1.markdown(
                    f":material/task_alt: **背景分析已完成**（成功 {len(done_tasks)} · 失敗 {len(err_tasks)}）"
                )
            if not still_running and h2.button("清除提示", key=f"hiring-clear-jobs-{job_id}", width="stretch"):
                clear_finished_jobs(job_id)
                st.rerun(scope="app")

            for t in tasks[:12]:
                if t["status"] == "running":
                    st.caption(f":material/hourglass_top: 分析中：{t['label']}…")
                elif t["status"] == "done":
                    res = t.get("result") or {}
                    if t["kind"] == "cv":
                        st.caption(
                            f":material/check_circle: {res.get('name', t['label'])} — CV **{res.get('cv_score', '—')} 分**（{res.get('verdict', '')}）"
                        )
                    else:
                        st.caption(
                            f":material/check_circle: {res.get('name', t['label'])} — 面試 **{res.get('interview_score', '—')} 分** · 綜合 **{res.get('combined_score', '—')} 分**"
                        )
                else:
                    st.error(f"{t['label']}：{t['error']}")

    _tracker_body()


def _render_candidate_scorecard(cand):
    cv = cand.get("cv_data") or {}
    iv = cand.get("interview_data") or {}

    with st.container(border=True):
        top_left, top_right = st.columns([3, 2], vertical_alignment="center")
        with top_left:
            st.subheader(cand["name"], anchor=False)
            chips = []
            if cand.get("cv_score") is not None:
                chips.append(f"CV {cand['cv_score']} 分")
            if cand.get("interview_score") is not None:
                chips.append(f"面試 {cand['interview_score']} 分")
            if cand.get("combined_score") is not None:
                chips.append(f"綜合 {cand['combined_score']} 分")
            if cand.get("source"):
                chips.append(f"來源：{cand['source']}")
            if cand.get("model_used"):
                chips.append(f"模型：{cand['model_used']}")
            st.caption(" · ".join(chips))
            if cand.get("verdict"):
                st.badge(cand["verdict"], color=_verdict_color(cand["verdict"]))

        with top_right:
            status_keys = [k for k, _ in STATUS_OPTIONS]
            cur_status = cand.get("status") if cand.get("status") in STATUS_LABELS else "screened"
            s_col, d_col = st.columns([3, 1], vertical_alignment="bottom")
            picked_status = s_col.selectbox(
                "跟進狀態",
                status_keys,
                index=status_keys.index(cur_status),
                format_func=lambda k: STATUS_LABELS[k],
                key=f"hiring-status-{cand['id']}",
            )
            if picked_status != cur_status:
                set_candidate_status(cand["id"], picked_status)
                st.toast(f"已更新為「{STATUS_LABELS[picked_status]}」。")
                st.rerun()
            if d_col.button("刪除", icon=":material/delete:", key=f"hiring-del-{cand['id']}", width="stretch"):
                delete_candidate(cand["id"])
                st.session_state.pop("hiring-selected-cand", None)
                st.toast("已刪除候選人紀錄。")
                st.rerun()

        # --- Stage 2 Interview Debrief (shown first when available) ---
        if iv:
            st.divider()
            st.markdown("#### :material/record_voice_over: Stage 2：面試真相評核")
            if iv.get("scoreDeltaNote"):
                st.info(iv["scoreDeltaNote"], title=f"綜合評分：{cand.get('combined_score', '—')} / 100（35% 履歷 + 65% 面試）")
            if iv.get("executiveSummary"):
                st.write(iv["executiveSummary"])

            _score_bars(iv.get("interviewPerformanceMetrics"), _STAR_SCORE_LABELS)

            findings = iv.get("cvVsRealityFindings") or []
            if findings:
                st.markdown("**履歷 vs 面試實況交叉比對**")
                for item in findings:
                    label, color = _FINDING_BADGES.get(item.get("assessment"), ("核對", "gray"))
                    st.badge(f"{label} · {item.get('topic', '')}", color=color)
                    st.caption(
                        f"履歷聲稱：{item.get('cvClaimOrExpectation', '—')}  \n"
                        f"面試實況：{item.get('interviewReality', '—')}"
                    )

            audits = iv.get("leavingReasonsAudit") or []
            if audits:
                st.markdown("**離職原因真實性審視**")
                for item in audits:
                    risk = str(item.get("riskLevel") or "low").lower()
                    color = "red" if risk == "high" else ("orange" if risk == "medium" else "green")
                    st.badge(f"{item.get('employerOrPeriod', '過往職位')}（風險：{risk}）", color=color)
                    st.caption(
                        f"候選人說法：{item.get('statedReason', '—')}  \n"
                        f"行為解讀：{item.get('behavioralInterpretation', '—')}"
                    )

            audio_info = iv.get("audioAndCommunicationAnalysis") or {}
            if any(audio_info.get(k) for k in ("communicationClarity", "toneAndHesitationSignals", "coachabilityRead", "keyQuotesOrMoments")):
                st.markdown("**表達、語氣與關鍵原話**")
                c_a, c_b = st.columns(2)
                c_a.caption(f"溝通清晰度：{audio_info.get('communicationClarity', '—')}")
                c_a.caption(f"語氣與猶豫訊號：{audio_info.get('toneAndHesitationSignals', '—')}")
                c_b.caption(f"可教導性觀察：{audio_info.get('coachabilityRead', '—')}")
                quotes = audio_info.get("keyQuotesOrMoments") or []
                if quotes:
                    c_b.markdown("\n".join(f"> {q}" for q in quotes[:4]))

            if iv.get("nextStepAction"):
                st.success(iv["nextStepAction"], title="建議下一步")

        # --- Stage 1 CV Screening Scorecard ---
        if cv:
            st.divider()
            st.markdown("#### :material/description: Stage 1：履歷初選報告")
            if cv.get("oneLineVerdict"):
                st.write(f"**核心判斷：** {cv['oneLineVerdict']}")

            _score_bars(cv.get("scores"), _CV_SCORE_LABELS)

            profile = cv.get("extractedProfile") or {}
            if profile:
                p_cols = st.columns(3)
                p_cols[0].caption(f"**年資：** {profile.get('experienceYears', '—')}  \n**最近職位：** {profile.get('currentOrLastRole', '—')}")
                p_cols[1].caption(f"**最長任期：** {profile.get('longestTenure', '—')}  \n**期望薪金／通知期：** {profile.get('expectedSalaryAndNotice', '未列明')}")
                p_cols[2].caption(f"**核心工具／技能：** {profile.get('keyToolsAndSkills', '—')}  \n**作品／亮點：** {profile.get('portfolioOrWorkHighlights', '—')}")

            g_col, r_col = st.columns(2)
            with g_col:
                st.markdown("**加分亮點 (Green Flags)**")
                greens = cv.get("greenFlags") or []
                if greens:
                    for g in greens:
                        st.markdown(f"- :green[{g}]")
                else:
                    st.caption("暫無特別標記。")
            with r_col:
                st.markdown("**風險警號 (Red Flags)**")
                reds = cv.get("redFlags") or []
                if reds:
                    for r in reds:
                        sev = str(r.get("severity") or "medium").lower()
                        color = "red" if sev == "high" else ("orange" if sev == "medium" else "gray")
                        st.badge(f"{sev.upper()} · {r.get('flag', '')}", color=color)
                        if r.get("whyItMatters"):
                            st.caption(r["whyItMatters"])
                else:
                    st.caption("未發現明顯紅旗。")

            questions = cv.get("customInterviewQuestions") or []
            if questions:
                q_exp = st.expander(f"為 {cand['name']} 度身訂造的 5 條初面 STAR 問題", expanded=not bool(iv), on_change="rerun")
                if q_exp.open:
                    with q_exp:
                        for idx, q in enumerate(questions, 1):
                            st.markdown(f"**{idx}. {q.get('question', '')}**")
                            if q.get("whatToListenFor"):
                                st.caption(f"留意重點：{q['whatToListenFor']}")

            ref_qs = cv.get("referenceCheckQuestions") or []
            if ref_qs:
                r_exp = st.expander("推薦人核實問題 (TORC Reference Check)", on_change="rerun")
                if r_exp.open:
                    with r_exp:
                        for idx, rq in enumerate(ref_qs, 1):
                            st.markdown(f"{idx}. {rq}")

            if cv.get("finalAdvice") and not iv:
                st.info(cv["finalAdvice"], title="初面約見建議")

            cites = (iv.get("citations") if iv else None) or cv.get("citations") or []
            if cites:
                st.caption("評核依據：" + " ｜ ".join(str(c) for c in cites[:4]))

        if not iv:
            st.divider()
            if st.button(
                f"為 {cand['name']} 填寫 Stage 2 面試評分（選填）",
                icon=":material/arrow_forward:",
                key=f"hiring-goto-s2-{cand['id']}",
            ):
                st.session_state["hiring-s2-target"] = cand["id"]
                st.session_state.pop(f"hiring-s2-select-{cand['job_id']}", None)
                st.session_state["hiring-tab-next"] = "stage2"
                st.rerun()


def _render_leaderboard(job, candidates):
    if not candidates:
        st.info(
            "此職位暫未有候選人。切換至「Stage 1：履歷篩選」上傳單份或多份履歷，系統會自動評分並按高低分排序。",
            title="尚未有初選名單",
        )
        return

    rows = []
    for idx, c in enumerate(candidates, 1):
        rows.append(
            {
                "排名": idx,
                "候選人": c["name"],
                "CV 分": c["cv_score"] if c["cv_score"] is not None else None,
                "面試分": c["interview_score"] if c["interview_score"] is not None else None,
                "綜合分": c["combined_score"] if c["combined_score"] is not None else c["cv_score"],
                "AI 建議": c.get("verdict") or "—",
                "跟進狀態": STATUS_LABELS.get(c.get("status"), c.get("status") or ""),
                "更新時間": str(c.get("updated_at") or "")[:16],
            }
        )
    frame = pd.DataFrame(rows)
    st.caption("點選名單中的任何一行，即可展開該候選人的完整評分報告、紅綠燈分析及初面問題。")
    event = st.dataframe(
        frame,
        hide_index=True,
        width="stretch",
        on_select="rerun",
        selection_mode="single-row",
        key=f"hiring-board-{job['id']}",
        alt=f"{job['title']} 候選人初選排行榜",
        column_config={
            "排名": st.column_config.NumberColumn(width="small"),
            "CV 分": st.column_config.ProgressColumn(min_value=0, max_value=100, format="%d"),
            "面試分": st.column_config.ProgressColumn(min_value=0, max_value=100, format="%d"),
            "綜合分": st.column_config.ProgressColumn(min_value=0, max_value=100, format="%d"),
        },
    )

    selected_rows = event.selection.rows if event and hasattr(event, "selection") else []
    if selected_rows:
        picked = candidates[selected_rows[0]]
        st.session_state["hiring-selected-cand"] = picked["id"]
    else:
        saved_id = st.session_state.get("hiring-selected-cand")
        picked = next((c for c in candidates if c["id"] == saved_id), candidates[0])

    _render_candidate_scorecard(picked)


def _render_stage1_upload(job):
    mode = st.segmented_control(
        "上傳模式",
        options=["batch", "single"],
        default="batch",
        format_func=lambda m: "批次多份履歷快篩（最多 20 份）" if m == "batch" else "單一候選人（可附作品集／連結／備註）",
        key="hiring-s1-mode",
    ) or "batch"

    if mode == "batch":
        st.caption("一次拖曳多份 PDF、Word（.docx）或截圖履歷；AI 會以 3 線程背景並行分析，每份獨立評分並自動排入排行榜。")
        with st.form(f"hiring-batch-form-{job['id']}", clear_on_submit=True):
            batch_files = st.file_uploader(
                "選擇多份履歷檔案（PDF / DOCX / JPG / PNG / WEBP）",
                type=["pdf", "docx", "jpg", "jpeg", "png", "webp"],
                accept_multiple_files=True,
                key=f"hiring-batch-files-{job['id']}",
            )
            batch_notes = st.text_input("統一備註（選填，例如：JobsDB 12 月批次）", placeholder="選填")
            go = st.form_submit_button("開始批次 AI 篩選", type="primary", icon=":material/auto_awesome:", width="stretch")

        if go:
            if not batch_files:
                st.warning("請先選擇至少 1 份履歷檔案。")
                return
            if len(batch_files) > 20:
                st.warning("單次最多上傳 20 份履歷，請分批上傳。")
                return
            started = 0
            errors = []
            for up in batch_files:
                try:
                    raw = up.getvalue()
                    submit_cv_job(
                        job["id"],
                        notes=batch_notes,
                        files=[(up.name, up.type or "", raw)],
                        source=up.name,
                    )
                    started += 1
                except Exception as exc:
                    errors.append(f"{up.name}：{exc}")
            if started:
                st.toast(f"已提交 {started} 份履歷至背景分析，排行榜將自動更新。")
            for err in errors:
                st.error(err)
            if started:
                st.rerun()
        return

    # Single candidate mode (supports up to 3 files + portfolio/YouTube + text + notes)
    st.caption("適合需要一併分析履歷＋作品集（例如 Graphic Designer）、WhatsApp 文字申請或自我介紹影片連結的候選人。")
    with st.form(f"hiring-single-form-{job['id']}", clear_on_submit=True):
        c1, c2 = st.columns(2)
        cand_name = c1.text_input("候選人姓名（留空則由 AI 從履歷擷取）", placeholder="例如：Chan Mei Ling")
        yt_url = c2.text_input("YouTube 自我介紹／作品影片連結（選填，須為公開或不公開）", placeholder="https://youtu.be/...")
        single_files = st.file_uploader(
            "上傳履歷／作品集檔案（最多 3 份：PDF / DOCX / JPG / PNG / WEBP / MP4）",
            type=["pdf", "docx", "jpg", "jpeg", "png", "webp", "mp4", "mov"],
            accept_multiple_files=True,
            key=f"hiring-single-files-{job['id']}",
        )
        resume_text = st.text_area(
            "貼上履歷／求職信／WhatsApp 訊息文字（選填）",
            height=130,
            placeholder="如有文字版履歷、作品集連結（Behance / Dribbble / 網站說明）或補充背景，可直接貼上…",
        )
        notes = st.text_input("HR 備註（期望薪金、最早到職日、聯絡印象等）", placeholder="例如：期望 $22K、1 個月通知期")
        go = st.form_submit_button("開始 AI 履歷評分", type="primary", icon=":material/auto_awesome:", width="stretch")

    if go:
        if single_files and len(single_files) > 3:
            st.warning("單一候選人最多附加 3 份檔案。")
            return
        file_payload = [(f.name, f.type or "", f.getvalue()) for f in (single_files or [])]
        try:
            submit_cv_job(
                job["id"],
                candidate_name=cand_name,
                resume_text=resume_text,
                notes=notes,
                youtube_url=yt_url,
                files=file_payload,
            )
        except Exception as exc:
            st.error(str(exc))
            return
        st.toast("已開始背景分析，完成後將自動顯示於排行榜。")
        st.rerun()


def _render_stage2_debrief(job, candidates):
    if not candidates:
        st.info("請先在「Stage 1：履歷篩選」建立候選人，再進行面試評分。", title="尚未有候選人")
        return

    tpl = template_for(job.get("role_key"))
    id_list = [c["id"] for c in candidates]
    by_id = {c["id"]: c for c in candidates}
    target_id = st.session_state.get("hiring-s2-target")
    default_idx = id_list.index(target_id) if target_id in id_list else 0

    picked_id = st.selectbox(
        "選擇面試候選人",
        id_list,
        index=default_idx,
        format_func=lambda cid: (
            f"{by_id[cid]['name']}（CV {by_id[cid]['cv_score'] or '—'} 分"
            + (f" · 面試 {by_id[cid]['interview_score']} 分" if by_id[cid].get("interview_score") is not None else " · 待面試")
            + "）"
        ),
        key=f"hiring-s2-select-{job['id']}",
    )
    cand = get_candidate(picked_id) or by_id[picked_id]
    cv_data = cand.get("cv_data") or {}

    # Collapsible 5-minute Anti-Faking STAR + TORC Interview Script
    script_exp = st.expander(f"5 分鐘防造假面試提問腳本（{tpl['label']}）", on_change="rerun")
    if script_exp.open:
        with script_exp:
            st.caption("全開放式行為題（零是非題）＋ 推薦人真理測試（TORC）。")
            for timing, title, prompt_text, why in tpl["script"]:
                st.markdown(f"**{timing} · {title}**  \n{prompt_text}")
                st.caption(f"判別重點：{why}")
            custom_qs = cv_data.get("customInterviewQuestions") or []
            if custom_qs:
                st.divider()
                st.markdown(f"**針對 {cand['name']} 履歷生成的追問**")
                for idx, q in enumerate(custom_qs, 1):
                    st.markdown(f"{idx}. {q.get('question', '')}")

    st.info(
        "香港《個人資料（私隱）條例》（PDPO Cap. 486）：如需附加面試錄音／影片，請先獲候選人明確同意。"
        "所有錄音／影片只會於伺服器記憶體即時交由 AI 分析並立即丟棄，**絕不儲存在硬碟或 Google Drive**；"
        "沒有錄音亦可單靠「行為核對表 ＋ 面試筆記」完成評分。",
        title="沒有錄音也能分析 · 私隱與零落地保證",
    )

    saved_chk = cand.get("checklist") or {}
    with st.form(f"hiring-s2-form-{cand['id']}"):
        st.markdown("**5 項客觀行為核對（面試中實際觀察到才剔選）**")
        checklist_values = {}
        for key, label in tpl["checklist"]:
            checklist_values[label] = st.checkbox(
                label,
                value=bool(saved_chk.get(label) or saved_chk.get(key)),
                key=f"hiring-chk-{cand['id']}-{key}",
            )

        interview_notes = st.text_area(
            "面試實錄筆記（候選人實際講咗咩具體例子、離職原因、對失誤嘅反應、期望薪金等）",
            value=cand.get("interview_notes") or "",
            height=150,
            placeholder="例如：講到銀行對數差額好具體，能講出切點同卡機結算時差；承認前公司曾漏計 accrual 並建咗 checklist；期望 $24K…",
        )
        reference_notes = st.text_area(
            "推薦人核實筆記（Reference Check，選填）",
            value=cand.get("reference_notes") or "",
            height=80,
            placeholder="如有致電前上司／HR，可填寫關鍵回饋…",
        )

        m1, m2 = st.columns(2)
        media_up = m1.file_uploader(
            "面試錄音／影片（選填，≤ 14 MB，僅記憶體分析不存檔）",
            type=["m4a", "mp3", "wav", "ogg", "webm", "aac", "mp4", "mov"],
            key=f"hiring-s2-media-{cand['id']}",
        )
        yt_url = m2.text_input(
            "或貼上 YouTube 面試影片連結（選填）",
            placeholder="https://youtu.be/...",
            key=f"hiring-s2-yt-{cand['id']}",
        )

        submit = st.form_submit_button(
            "開始 AI 面試真相分析（更新綜合分）",
            type="primary",
            icon=":material/psychology:",
            width="stretch",
        )

    if submit:
        media_tuple = (media_up.name, media_up.type or "", media_up.getvalue()) if media_up is not None else None
        try:
            submit_debrief_job(
                cand["id"],
                interview_notes=interview_notes,
                reference_notes=reference_notes,
                checklist=checklist_values,
                youtube_url=yt_url,
                media_file=media_tuple,
            )
        except Exception as exc:
            st.error(str(exc))
            return
        st.session_state["hiring-selected-cand"] = cand["id"]
        st.toast(f"已提交 {cand['name']} 的面試分析，完成後將自動更新綜合排名。")
        st.rerun()


def _render_compliance_footer():
    exp = st.expander("PDPO 資料保留清理及操作紀錄", on_change="rerun")
    if not exp.open:
        return
    with exp:
        c1, c2 = st.columns([3, 1], vertical_alignment="center")
        c1.caption("依據香港私隱專員公署（PCPD）招聘指引，未錄用申請人資料不應保留超過 6–12 個月。按右方按鈕可即時清理超過 6 個月的「不合適」紀錄。")
        if c2.button("清理超過 6 個月未錄用資料", icon=":material/cleaning_services:", width="stretch"):
            removed = purge_expired_candidates(months=6)
            st.toast(f"已清理 {removed} 筆逾期未錄用候選人資料。" if removed else "沒有超過 6 個月的未錄用資料。")
            st.rerun()

        logs = recent_hiring_audit(limit=50)
        if logs:
            rows = [
                {
                    "時間": str(item.get("time") or "")[:16],
                    "操作者": item.get("user") or "",
                    "動作": _AUDIT_LABELS.get(item.get("action"), item.get("action") or ""),
                    "摘要": item.get("detail") or "",
                }
                for item in logs
            ]
            st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch", alt="招聘篩選操作紀錄")


def page_hiring():
    if not see_pay("admin"):
        st.error("沒有權限。此功能只限管理員使用。")
        return

    page_header(
        "招聘篩選",
        "AI 寫字樓招聘",
        purpose="先批量篩選履歷排出初面名單（Stage 1），面試後按需要補充筆記或錄音交叉核對（Stage 2）。嚴格遵守香港平機會（EOC）及私隱條例（PDPO）。",
    )

    cfg = ai_config()
    if not cfg.get("project"):
        st.warning(
            "尚未在 `company.toml` 設定 `[ai]` 區段的 `project`（GCP 專案編號）。你仍可先建立職位與查閱紀錄；設定完成後即可執行 AI 履歷與面試分析。",
            title="AI 分析尚未連線",
        )

    show_closed = st.session_state.get("hiring-show-closed", False)
    jobs = list_jobs(include_closed=show_closed)

    if not jobs:
        with st.container(border=True):
            st.subheader("建立第一個寫字樓招聘職位", anchor=False)
            st.caption("選擇常用職位範本即可自動帶入職位說明（JD）、評分重點與防造假面試腳本，亦可完全自訂。")
            cols = st.columns(len(_QUICK_ROLES) + 1)
            for col, rk in zip(cols, _QUICK_ROLES):
                short = ROLE_TEMPLATES[rk]["label"].split("（")[0]
                if col.button(short, icon=":material/add:", key=f"hiring-quick-{rk}", width="stretch"):
                    st.session_state.pop("hiring-dlg-prev-role", None)
                    _job_dialog(existing=None, preset_role=rk)
            if cols[-1].button("自訂職位", icon=":material/edit_note:", key="hiring-quick-custom", width="stretch"):
                st.session_state.pop("hiring-dlg-prev-role", None)
                _job_dialog(existing=None, preset_role="custom_office")
        _render_compliance_footer()
        return

    # Job opening selector bar
    job_ids = [j["id"] for j in jobs]
    by_id = {j["id"]: j for j in jobs}
    cur_job_id = st.session_state.get("hiring-selected-job")
    if cur_job_id not in by_id:
        cur_job_id = job_ids[0]

    b1, b2, b3, b4 = st.columns([4, 1.1, 1.1, 1.2], vertical_alignment="bottom")
    selected_job_id = b1.selectbox(
        "目前職位",
        job_ids,
        index=job_ids.index(cur_job_id),
        format_func=lambda jid: (
            f"{by_id[jid]['title']}（{by_id[jid]['candidate_count']} 人"
            + (" · 已關閉" if by_id[jid]["status"] == "closed" else "")
            + "）"
        ),
        key="hiring-job-select",
    )
    st.session_state["hiring-selected-job"] = selected_job_id
    job = by_id[selected_job_id]

    if b2.button("新增職位", icon=":material/add:", width="stretch"):
        st.session_state.pop("hiring-dlg-prev-role", None)
        _job_dialog(existing=None, preset_role="hr_admin")
    if b3.button("編輯 JD", icon=":material/edit:", width="stretch"):
        _job_dialog(existing=job)
    b4.toggle("顯示已關閉", key="hiring-show-closed")

    candidates = list_candidates(job["id"])
    shortlist_count = sum(1 for c in candidates if (c.get("cv_score") or 0) >= 75 and c.get("status") != "rejected")
    interviewed_count = sum(1 for c in candidates if c.get("interview_score") is not None)
    top_score = max((c.get("combined_score") or c.get("cv_score") or 0 for c in candidates), default=0)

    k1, k2, k3, k4 = st.columns(4)
    with k1:
        kpi("候選人數", str(len(candidates)), job.get("salary_range") or template_for(job.get("role_key"))["label"], "info")
    with k2:
        kpi("建議約見 (CV ≥ 75)", str(shortlist_count), "優先安排初面", "ok" if shortlist_count else "muted")
    with k3:
        kpi("已完成面試", str(interviewed_count), "已更新 35/65 綜合分", "info")
    with k4:
        kpi("最高分", f"{top_score} 分" if candidates else "—", "綜合／履歷最高分", "ok" if top_score >= 80 else "info")

    _render_job_tracker(job["id"])

    if "hiring-tab-next" in st.session_state:
        st.session_state["hiring-tab-picker"] = st.session_state.pop("hiring-tab-next")
    elif "hiring-tab-picker" not in st.session_state:
        st.session_state["hiring-tab-picker"] = "board"

    active_tab = st.segmented_control(
        "功能分頁",
        options=["board", "stage1", "stage2"],
        format_func=lambda t: {
            "board": f"初選排行榜（{len(candidates)}）",
            "stage1": "Stage 1：履歷篩選",
            "stage2": "Stage 2：面試評分（選填）",
        }[t],
        label_visibility="collapsed",
        key="hiring-tab-picker",
    ) or "board"

    if active_tab == "board":
        _render_leaderboard(job, candidates)
    elif active_tab == "stage1":
        _render_stage1_upload(job)
    else:
        _render_stage2_debrief(job, candidates)

    st.divider()
    _render_compliance_footer()
