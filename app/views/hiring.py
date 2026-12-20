"""Admin-only Multimodal AI Hiring Intelligence UI — streamlined solo-owner workspace.

Designed for a single decision-maker:
- One-click unified upload (drop 1 or up to 20 CVs/portfolios at once, no mode switching).
- Master-detail split: ranked shortlist on the left, live candidate scorecard on the right.
- 1-click triage decisions (約面試 / 候選 / 錄用 / 略過) and inline Stage 2 interview debrief right on the card.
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
    delete_candidate,
    get_candidate,
    list_candidates,
    list_jobs,
    purge_expired_candidates,
    save_job,
    set_candidate_status,
)

_CV_SCORE_LABELS = (
    ("roleSkillFit", "技能吻合"),
    ("stabilityAndTrackRecord", "穩定實績"),
    ("executionComplexity", "實戰深度"),
    ("communicationAndPresentation", "履歷呈現"),
    ("redFlagSafety", "風險安全"),
)

_STAR_SCORE_LABELS = (
    ("specificityScore", "具體度"),
    ("accountabilityScore", "當責度"),
    ("roleCompetenceScore", "專業實戰"),
    ("coachabilityScore", "可教導性"),
)

_FINDING_BADGES = {
    "verified": ("已核實", "green"),
    "positive_surprise": ("加分驚喜", "blue"),
    "contradiction": ("與履歷不符", "orange"),
    "new_red_flag": ("新風險", "red"),
}

_QUICK_DECISIONS = (
    ("invite", "約面試", ":material/event:"),
    ("shortlisted", "候選", ":material/star:"),
    ("offer", "錄用", ":material/verified:"),
    ("rejected", "略過", ":material/close:"),
)

_SHORT_STATUS = {
    "screened": "待看",
    "invite": "約面試",
    "interviewed": "已面試",
    "shortlisted": "候選",
    "offer": "錄用",
    "hired": "已入職",
    "rejected": "略過",
}

_QUICK_ROLES = ("hr_admin", "graphic_designer", "customer_service", "accountant")

_HK_AUTH_SHORT = {"local": "本地", "visa_needed": "需簽證", "unknown": "未寫"}
_HK_AUTH_BADGE = {
    "local": ("香港資格：本地", "green"),
    "visa_needed": ("需工作簽證", "red"),
    "unknown": ("HKID 未列明", "gray"),
}
_HANDS_ON_BADGE = {
    "strong": ("獨立落手：強", "green"),
    "mixed": ("獨立落手：一般", "orange"),
    "weak": ("偏大公司分工", "red"),
}
_SANITY_BADGE = {
    "normal": ("履歷正常", "green"),
    "minor_issues": ("履歷有小瑕疵", "orange"),
    "suspicious": ("履歷異常", "red"),
}


def _fmt_salary_cell(cand):
    exp = cand.get("expected_salary")
    fit = cand.get("salary_fit") or ""
    if exp is None:
        return "未寫"
    label = f"${exp / 1000:.1f}K".replace(".0K", "K") if exp >= 1000 else f"${exp}"
    if fit == "in_budget":
        return f"{label} ✓"
    if fit == "over_budget":
        return f"{label} 超"
    return label


def _salary_badge_md(cand, job):
    exp = cand.get("expected_salary")
    fit = cand.get("salary_fit") or ""
    cap = job.get("salary_max")
    if exp is None:
        return ":gray-badge[薪金未寫]"
    label = f"${exp:,}"
    if fit == "in_budget":
        return f":green-badge[預算內 {label}]"
    if fit == "over_budget":
        cap_txt = f"（上限 ${int(cap):,}）" if cap else ""
        return f":red-badge[超預算 {label}{cap_txt}]"
    return f":blue-badge[期望 {label}]"


def _score_color(score):
    if score is None:
        return "gray"
    if score >= 80:
        return "green"
    if score >= 65:
        return "blue"
    if score >= 50:
        return "orange"
    return "red"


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
            st.caption(f"{label} **{val}**")
            st.progress(val / 100.0)


@st.dialog("職位設定", width="large")
def _job_dialog(existing=None, preset_role=None):
    role_keys = list(ROLE_TEMPLATES.keys())
    default_role = (existing or {}).get("role_key") or preset_role or "hr_admin"
    if default_role not in role_keys:
        default_role = "custom_office"

    role_key = st.selectbox(
        "職位範本（自動帶入 JD 與防造假面試清單）",
        role_keys,
        index=role_keys.index(default_role),
        format_func=lambda k: ROLE_TEMPLATES[k]["label"],
        key="hiring-dlg-role",
    )
    tpl = template_for(role_key)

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
    cap_default = int((existing or {}).get("salary_max") or 0)

    with st.form("hiring-job-form"):
        c1, c2, c3 = st.columns([2, 1, 1])
        title = c1.text_input("職位名稱", value=title_default, placeholder="例如：HR & Admin Officer / Graphic Designer")
        salary_max = c2.number_input("月薪上限 HK$（0＝不限）", min_value=0, max_value=500000, step=1000, value=cap_default)
        salary_range = c3.text_input("預算備註（選填）", value=sal_default, placeholder="例如：$18K - $24K")
        jd = st.text_area("職位說明（JD）", value=jd_default, height=110)
        must_haves = st.text_area("AI 評分重點（必備條件）", value=must_default, height=110)
        status = "open"
        if existing is not None:
            status = st.segmented_control(
                "狀態",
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
            salary_max=int(salary_max) if salary_max else None,
            job_id=existing["id"] if existing else None,
            status=status,
        )
        st.session_state["hiring-selected-job"] = new_id
        st.session_state.pop("hiring-dlg-prev-role", None)
        st.toast("已儲存職位。")
        st.rerun()


def _upload_form_body(job, form_key):
    """Unified upload form: drop 1 file (or 2-20 files in batch), or paste text / YouTube."""
    st.caption("直接拖曳 1 份或多份履歷（最多 20 份 PDF / DOCX / 截圖）即可自動並行評分；如為同一位候選人的「履歷＋作品集」，請勾選下方合併分析。")
    with st.form(form_key, clear_on_submit=True):
        files = st.file_uploader(
            "拖曳履歷或作品集檔案（PDF / DOCX / JPG / PNG / WEBP / MP4）",
            type=["pdf", "docx", "jpg", "jpeg", "png", "webp", "mp4", "mov"],
            accept_multiple_files=True,
            key=f"{form_key}-files",
        )
        merge_one = st.checkbox(
            "全部檔案屬於同一位候選人（例如：履歷＋作品集，最多 3 份）",
            value=False,
            key=f"{form_key}-merge",
        )
        extra = st.expander("補充資料（候選人姓名、文字履歷、YouTube 連結或薪金備註 — 選填）")
        with extra:
            c1, c2 = st.columns(2)
            cand_name = c1.text_input("候選人姓名（留空則由 AI 自動擷取）", placeholder="例如：Chan Mei Ling")
            yt_url = c2.text_input("YouTube 自我介紹／作品連結", placeholder="https://youtu.be/...")
            resume_text = st.text_area("貼上履歷／WhatsApp 文字／作品集連結", height=100)
            notes = st.text_input("備註（期望薪金、通知期、來源）", placeholder="例如：JobsDB · 期望 $22K · 1 個月通知期")

        go = st.form_submit_button("開始 AI 評分", type="primary", icon=":material/auto_awesome:", width="stretch")

    if not go:
        return False

    file_list = list(files or [])
    has_single_extras = bool(cand_name.strip() or resume_text.strip() or yt_url.strip())

    if not file_list and not has_single_extras:
        st.warning("請拖曳至少 1 份履歷檔案，或於「補充資料」貼上文字／影片連結。")
        return False

    if len(file_list) > 20:
        st.warning("單次最多上傳 20 份檔案，請分批上傳。")
        return False

    # Single candidate mode: 0-1 file, OR explicitly merged (resume + portfolio), OR extra text/name/video provided
    if merge_one or len(file_list) <= 1 or has_single_extras:
        if len(file_list) > 3:
            st.warning("單一候選人最多合併 3 份檔案；如為不同候選人請取消勾選「同一位候選人」並留空姓名。")
            return False
        payload = [(f.name, f.type or "", f.getvalue()) for f in file_list]
        try:
            submit_cv_job(
                job["id"],
                candidate_name=cand_name,
                resume_text=resume_text,
                notes=notes,
                youtube_url=yt_url,
                files=payload,
            )
        except Exception as exc:
            st.error(str(exc))
            return False
        st.toast("已開始 AI 分析，數秒後自動顯示結果。")
        return True

    # Batch mode: 2..20 independent resumes
    started = 0
    errors = []
    for up in file_list:
        try:
            submit_cv_job(
                job["id"],
                notes=notes,
                files=[(up.name, up.type or "", up.getvalue())],
                source=up.name,
            )
            started += 1
        except Exception as exc:
            errors.append(f"{up.name}：{exc}")
    for err in errors:
        st.error(err)
    if started:
        st.toast(f"已提交 {started} 份履歷至背景並行分析。")
        return True
    return False


@st.dialog("上傳履歷分析", width="large")
def _upload_dialog(job):
    if _upload_form_body(job, f"hiring-dlg-upload-{job['id']}"):
        st.rerun()


def _render_job_tracker(job_id):
    """Lightweight live tracker; only polls while AI jobs are running."""
    running = has_running_jobs(job_id)

    @st.fragment(run_every="2s" if running else None)
    def _tracker_body():
        tasks = list_jobs_for_opening(job_id)
        if not tasks:
            return
        still_running = [t for t in tasks if t["status"] == "running"]
        done_tasks = [t for t in tasks if t["status"] == "done"]
        err_tasks = [t for t in tasks if t["status"] == "error"]

        prev_running = st.session_state.get(f"hiring-was-running-{job_id}", False)
        st.session_state[f"hiring-was-running-{job_id}"] = bool(still_running)
        if prev_running and not still_running:
            if done_tasks and done_tasks[0].get("candidate_id"):
                st.session_state["hiring-selected-cand"] = done_tasks[0]["candidate_id"]
            st.rerun(scope="app")

        with st.container(border=True):
            h1, h2 = st.columns([5, 1], vertical_alignment="center")
            if still_running:
                h1.markdown(
                    f":material/progress_activity: **AI 分析中（剩餘 {len(still_running)} 份 · 已完成 {len(done_tasks)}）**"
                )
            else:
                h1.markdown(
                    f":material/task_alt: **分析完成**（成功 {len(done_tasks)}"
                    + (f" · 失敗 {len(err_tasks)}" if err_tasks else "")
                    + "）"
                )
            if not still_running and h2.button("關閉", key=f"hiring-clear-jobs-{job_id}", width="stretch"):
                clear_finished_jobs(job_id)
                st.rerun(scope="app")

            for t in tasks[:8]:
                if t["status"] == "running":
                    st.caption(f":material/hourglass_top: {t['label']}…")
                elif t["status"] == "done":
                    res = t.get("result") or {}
                    if t["kind"] == "cv":
                        st.caption(f":material/check_circle: {res.get('name', t['label'])} — CV **{res.get('cv_score', '—')} 分**（{res.get('verdict', '')}）")
                    else:
                        st.caption(f":material/check_circle: {res.get('name', t['label'])} — 面試 **{res.get('interview_score', '—')} 分** · 綜合 **{res.get('combined_score', '—')} 分**")
                else:
                    st.error(f"{t['label']}：{t['error']}")

    _tracker_body()


def _render_interview_form(cand, job):
    """Inline Stage 2 interview debrief form right inside the candidate's own card."""
    tpl = template_for(job.get("role_key"))
    saved_chk = cand.get("checklist") or {}

    with st.form(f"hiring-s2-inline-{cand['id']}"):
        st.caption("沒有錄音也能分析：剔選觀察到的行為＋寫幾句筆記即可更新綜合分（35% 履歷 + 65% 面試）。")
        checklist_values = {}
        for key, label in tpl["checklist"]:
            checklist_values[label] = st.checkbox(
                label,
                value=bool(saved_chk.get(label) or saved_chk.get(key)),
                key=f"hiring-chk-{cand['id']}-{key}",
            )

        interview_notes = st.text_area(
            "面試重點筆記",
            value=cand.get("interview_notes") or "",
            height=120,
            placeholder="寫下候選人的真實例子、離職原因、對失誤的反應、期望薪金或令你猶豫的地方…",
        )
        reference_notes = st.text_input(
            "推薦人回饋（Reference Check，選填）",
            value=cand.get("reference_notes") or "",
            placeholder="選填",
        )

        m1, m2 = st.columns(2)
        media_up = m1.file_uploader(
            "面試錄音／影片（選填，≤ 14 MB）",
            type=["m4a", "mp3", "wav", "ogg", "webm", "aac", "mp4", "mov"],
            key=f"hiring-s2-media-{cand['id']}",
        )
        yt_url = m2.text_input(
            "或 YouTube 影片連結（選填）",
            placeholder="https://youtu.be/...",
            key=f"hiring-s2-yt-{cand['id']}",
        )
        st.caption("PDPO 私隱保證：錄音須先獲候選人同意，僅於記憶體即時分析並立即丟棄，絕不留存硬碟。")

        submit = st.form_submit_button(
            "分析面試並更新綜合分",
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
        st.toast(f"正在分析 {cand['name']} 的面試表現…")
        st.rerun()


def _render_candidate_card(cand, job):
    """Focused, scannable candidate scorecard with 1-click decisions and inline Stage 2."""
    cand = get_candidate(cand["id"]) or cand
    cv = cand.get("cv_data") or {}
    iv = cand.get("interview_data") or {}
    tpl = template_for(job.get("role_key"))

    with st.container(border=True):
        # 1. Hero header + inline score badges
        head_l, head_r = st.columns([3, 2], vertical_alignment="center")
        with head_l:
            st.subheader(cand["name"], anchor=False)
            badges = []
            if cand.get("combined_score") is not None and cand.get("interview_score") is not None:
                badges.append(f":{_score_color(cand['combined_score'])}-badge[綜合 {cand['combined_score']}]")
            if cand.get("cv_score") is not None:
                badges.append(f":{_score_color(cand['cv_score'])}-badge[CV {cand['cv_score']}]")
            if cand.get("interview_score") is not None:
                badges.append(f":{_score_color(cand['interview_score'])}-badge[面試 {cand['interview_score']}]")
            if cand.get("verdict"):
                badges.append(f":{_verdict_color(cand['verdict'])}-badge[{cand['verdict']}]")
            if badges:
                st.markdown(" ".join(badges))

        # 2. One-click decision buttons (solo-owner fast triage)
        with head_r:
            cur_status = cand.get("status") or "screened"
            with st.container(horizontal=True, horizontal_alignment="right", gap="small"):
                for status_key, label, icon in _QUICK_DECISIONS:
                    is_active = cur_status == status_key
                    if st.button(
                        label,
                        icon=icon,
                        type="primary" if is_active else "secondary",
                        key=f"hiring-dec-{cand['id']}-{status_key}",
                    ):
                        next_st = "screened" if is_active else status_key
                        set_candidate_status(cand["id"], next_st)
                        st.toast(f"{cand['name']} → {STATUS_LABELS[next_st]}")
                        st.rerun()

        # 3. JobsDB fast-triage badges (Budget / HKID / Solo hands-on / CV sanity / Notice)
        triage_badges = [_salary_badge_md(cand, job)]
        hk_key = cand.get("hk_work_auth") or "unknown"
        hk_lbl, hk_col = _HK_AUTH_BADGE.get(hk_key, ("HKID 未列明", "gray"))
        triage_badges.append(f":{hk_col}-badge[{hk_lbl}]")
        ho_key = cand.get("hands_on_fit") or ""
        if ho_key in _HANDS_ON_BADGE:
            ho_lbl, ho_col = _HANDS_ON_BADGE[ho_key]
            triage_badges.append(f":{ho_col}-badge[{ho_lbl}]")
        san_key = cand.get("cv_sanity") or ""
        if san_key in _SANITY_BADGE:
            san_lbl, san_col = _SANITY_BADGE[san_key]
            triage_badges.append(f":{san_col}-badge[{san_lbl}]")
        if cand.get("notice_period") and cand["notice_period"] not in {"未列明", "未知"}:
            triage_badges.append(f":blue-badge[上班：{cand['notice_period']}]")
        st.markdown(" ".join(triage_badges))

        # 4. Executive verdict + at-a-glance facts
        summary_line = iv.get("executiveSummary") or cv.get("oneLineVerdict") or ""
        if summary_line:
            st.markdown(f"**{summary_line}**")

        extra_notes = [
            f"獨立落手：{cv['soloHandsOnNote']}" if cv.get("soloHandsOnNote") else "",
            f"履歷檢視：{cv['cvSanityNote']}" if cv.get("cvSanityNote") else "",
            f"工作資格：{cv['hkWorkNote']}" if cv.get("hkWorkNote") else "",
        ]
        note_line = " ｜ ".join(n for n in extra_notes if n)
        if note_line:
            st.caption(note_line)

        profile = cv.get("extractedProfile") or {}
        fact_parts = [
            f"年資：{profile.get('experienceYears')}" if profile.get("experienceYears") else "",
            f"現職：{profile.get('currentOrLastRole')}" if profile.get("currentOrLastRole") else "",
            f"最長任期：{profile.get('longestTenure')}" if profile.get("longestTenure") else "",
            f"期望薪金／通知期：{profile.get('expectedSalaryAndNotice')}" if profile.get("expectedSalaryAndNotice") else "",
            f"核心技能：{profile.get('keyToolsAndSkills')}" if profile.get("keyToolsAndSkills") else "",
        ]
        facts = " · ".join(p for p in fact_parts if p)
        if facts:
            st.caption(facts)
        if profile.get("portfolioOrWorkHighlights"):
            st.caption(f"作品／亮點：{profile['portfolioOrWorkHighlights']}")

        # 4. Stage 2 Interview Truth Report (if completed, show front and center)
        if iv:
            st.space("small")
            st.markdown("##### :material/record_voice_over: 面試真相報告")
            if iv.get("scoreDeltaNote"):
                st.caption(iv["scoreDeltaNote"])
            _score_bars(iv.get("interviewPerformanceMetrics"), _STAR_SCORE_LABELS)

            findings = iv.get("cvVsRealityFindings") or []
            if findings:
                for item in findings:
                    label, color = _FINDING_BADGES.get(item.get("assessment"), ("核對", "gray"))
                    st.markdown(
                        f":{color}-badge[{label}] **{item.get('topic', '')}** — "
                        f"履歷：{item.get('cvClaimOrExpectation', '—')} ｜ 面試：{item.get('interviewReality', '—')}"
                    )

            audio_info = iv.get("audioAndCommunicationAnalysis") or {}
            quotes = audio_info.get("keyQuotesOrMoments") or []
            notes_bits = [
                audio_info.get("communicationClarity"),
                audio_info.get("toneAndHesitationSignals"),
                audio_info.get("coachabilityRead"),
            ]
            notes_line = " · ".join(str(x) for x in notes_bits if x)
            if notes_line:
                st.caption(notes_line)
            if quotes:
                st.markdown("\n".join(f"> {q}" for q in quotes[:3]))

            if iv.get("nextStepAction"):
                st.success(iv["nextStepAction"], title="下一步建議")

        # 5. Green Flags vs Red Flags (2-column instant scan)
        if cv:
            st.space("small")
            g_col, r_col = st.columns(2)
            with g_col:
                st.markdown("**亮點**")
                greens = cv.get("greenFlags") or []
                if greens:
                    for g in greens:
                        st.markdown(f"- :green[{g}]")
                else:
                    st.caption("暫無特別標記")
            with r_col:
                st.markdown("**留意／紅旗**")
                reds = cv.get("redFlags") or []
                if reds:
                    for r in reds:
                        sev = str(r.get("severity") or "medium").lower()
                        color = "red" if sev == "high" else ("orange" if sev == "medium" else "gray")
                        why = f" — {r['whyItMatters']}" if r.get("whyItMatters") else ""
                        st.markdown(f"- :{color}-badge[{sev.upper()}] **{r.get('flag', '')}**{why}")
                else:
                    st.caption("未見明顯紅旗")

        # 6. Actionable drawers right inside the card (no tab-switching!)
        st.space("small")
        questions = cv.get("customInterviewQuestions") or []
        q_exp = st.expander(
            f"初面問什麼？（{len(questions)} 條度身問題 ＋ 5 分鐘防造假腳本）",
            expanded=False,
            on_change="rerun",
        )
        if q_exp.open:
            with q_exp:
                if questions:
                    st.markdown("**針對這份履歷必問**")
                    for idx, q in enumerate(questions, 1):
                        st.markdown(f"**{idx}. {q.get('question', '')}**")
                        if q.get("whatToListenFor"):
                            st.caption(f"留意：{q['whatToListenFor']}")
                st.markdown(f"**{tpl['label']} 通用 5 分鐘防造假題**")
                for timing, title, prompt_text, why in tpl["script"]:
                    st.markdown(f"- **{timing} {title}**：{prompt_text}")
                    st.caption(f"判別：{why}")

        s2_label = "更新面試筆記／重新分析" if iv else "面試後評分（寫筆記或上傳錄音 — 選填）"
        s2_exp = st.expander(s2_label, expanded=False, on_change="rerun")
        if s2_exp.open:
            with s2_exp:
                _render_interview_form(cand, job)

        more_exp = st.expander("詳細分數、推薦人問題 (TORC) 及刪除", expanded=False, on_change="rerun")
        if more_exp.open:
            with more_exp:
                if cv.get("scores"):
                    _score_bars(cv.get("scores"), _CV_SCORE_LABELS)
                audits = iv.get("leavingReasonsAudit") or []
                if audits:
                    st.markdown("**離職原因審視**")
                    for a in audits:
                        st.caption(f"• {a.get('employerOrPeriod', '')}：{a.get('statedReason', '')} → {a.get('behavioralInterpretation', '')}")
                ref_qs = cv.get("referenceCheckQuestions") or []
                if ref_qs:
                    st.markdown("**推薦人核實問題 (TORC)**")
                    for idx, rq in enumerate(ref_qs, 1):
                        st.markdown(f"{idx}. {rq}")
                meta = [
                    f"來源：{cand['source']}" if cand.get("source") else "",
                    f"模型：{cand['model_used']}" if cand.get("model_used") else "",
                    f"更新：{str(cand.get('updated_at') or '')[:16]}",
                ]
                st.caption(" · ".join(m for m in meta if m))
                if st.button("刪除此候選人", icon=":material/delete:", key=f"hiring-del-{cand['id']}"):
                    delete_candidate(cand["id"])
                    st.session_state.pop("hiring-selected-cand", None)
                    st.toast(f"已刪除 {cand['name']}。")
                    st.rerun()


def page_hiring():
    if not see_pay("admin"):
        st.error("沒有權限。此功能只限管理員使用。")
        return

    page_header(
        "招聘篩選",
        "寫字樓 AI 初選",
        purpose="拖曳履歷自動排序出初面名單；點選候選人即可一鍵標記、看初面問題、補面試筆記或錄音。",
    )

    cfg = ai_config()
    if not cfg.get("project"):
        st.warning(
            "尚未在 `company.toml` 的 `[ai]` 區段設定 `project`，目前暫未能呼叫 AI。",
            title="AI 分析尚未連線",
        )

    show_closed = st.session_state.get("hiring-show-closed", False)
    jobs = list_jobs(include_closed=show_closed)

    if not jobs:
        with st.container(border=True):
            st.subheader("先選一個你要請人的寫字樓職位", anchor=False)
            st.caption("已預置香港寫字樓常用的 JD、評分重點與防造假面試腳本，按一下即可開始。")
            with st.container(horizontal=True, gap="small"):
                for rk in _QUICK_ROLES:
                    short = ROLE_TEMPLATES[rk]["label"].split("（")[0]
                    if st.button(short, icon=":material/add:", key=f"hiring-quick-{rk}"):
                        st.session_state.pop("hiring-dlg-prev-role", None)
                        _job_dialog(existing=None, preset_role=rk)
                if st.button("自訂其他職位", icon=":material/edit_note:", key="hiring-quick-custom"):
                    st.session_state.pop("hiring-dlg-prev-role", None)
                    _job_dialog(existing=None, preset_role="custom_office")
        return

    # Compact top command bar
    job_ids = [j["id"] for j in jobs]
    by_id = {j["id"]: j for j in jobs}
    cur_job_id = st.session_state.get("hiring-selected-job")
    if cur_job_id not in by_id:
        cur_job_id = job_ids[0]

    b1, b2, b3, b4 = st.columns([4, 1.5, 1.1, 0.9], vertical_alignment="bottom")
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

    if b2.button("上傳履歷", type="primary", icon=":material/upload_file:", width="stretch"):
        _upload_dialog(job)
    if b3.button("新職位", icon=":material/add:", width="stretch"):
        st.session_state.pop("hiring-dlg-prev-role", None)
        _job_dialog(existing=None, preset_role="hr_admin")
    with b4.popover("管理", icon=":material/tune:", width="stretch"):
        if st.button("編輯職位 JD／評分重點", icon=":material/edit:", width="stretch"):
            _job_dialog(existing=job)
        st.toggle("顯示已關閉職位", key="hiring-show-closed")
        if st.button("清理 6 個月前已略過資料（PDPO）", icon=":material/cleaning_services:", width="stretch"):
            removed = purge_expired_candidates(months=6)
            st.toast(f"已清理 {removed} 筆逾期資料。" if removed else "沒有超過 6 個月的已略過資料。")
            st.rerun()

    candidates = list_candidates(job["id"])
    active_cands = [c for c in candidates if c.get("status") != "rejected"]
    in_budget_cands = [c for c in active_cands if c.get("salary_fit") != "over_budget" and c.get("hk_work_auth") != "visa_needed"]
    shortlist_count = sum(1 for c in active_cands if (c.get("cv_score") or 0) >= 75 and c.get("salary_fit") != "over_budget")
    picked_count = sum(1 for c in active_cands if c.get("status") in {"invite", "interviewed", "shortlisted", "offer", "hired"})
    top_score = max((c.get("combined_score") or c.get("cv_score") or 0 for c in active_cands), default=0)
    cap_label = f"上限 ${int(job['salary_max']):,}" if job.get("salary_max") else (job.get("salary_range") or "未設預算上限")

    k1, k2, k3, k4 = st.columns(4)
    with k1:
        kpi("進行中候選人", str(len(active_cands)), f"符合預算及資格 {len(in_budget_cands)} 人", "info")
    with k2:
        kpi("建議約見", str(shortlist_count), "CV ≥ 75 且未超預算", "ok" if shortlist_count else "muted")
    with k3:
        kpi("已約／候選", str(picked_count), "跟進名單", "info")
    with k4:
        kpi("最高分", f"{top_score} 分" if active_cands else "—", cap_label, "ok" if top_score >= 80 else "info")

    _render_job_tracker(job["id"])

    # Zero candidates yet -> show unified dropzone directly inline (zero extra clicks!)
    if not candidates:
        with st.container(border=True):
            st.subheader(f"上傳「{job['title']}」的履歷", anchor=False)
            if _upload_form_body(job, f"hiring-inline-upload-{job['id']}"):
                st.rerun()
        return

    # Quick filter pill
    filter_key = f"hiring-filter-{job['id']}"
    if filter_key not in st.session_state:
        st.session_state[filter_key] = "active"
    flt = st.segmented_control(
        "名單篩選",
        options=["active", "fit", "shortlist", "all", "rejected"],
        format_func=lambda v: {
            "active": f"進行中（{len(active_cands)}）",
            "fit": f"預算內＋本地（{len(in_budget_cands)}）",
            "shortlist": f"已約／候選（{picked_count}）",
            "all": f"全部（{len(candidates)}）",
            "rejected": f"已略過（{len(candidates) - len(active_cands)}）",
        }[v],
        label_visibility="collapsed",
        key=filter_key,
    ) or "active"

    if flt == "active":
        shown = active_cands
    elif flt == "fit":
        shown = in_budget_cands
    elif flt == "shortlist":
        shown = [c for c in active_cands if c.get("status") in {"invite", "interviewed", "shortlisted", "offer", "hired"}]
    elif flt == "rejected":
        shown = [c for c in candidates if c.get("status") == "rejected"]
    else:
        shown = candidates

    if not shown:
        st.caption("這個篩選下暫無候選人，可切換至「全部」或按右上角「上傳履歷」。")
        return

    # Master-Detail Workspace: Left shortlist table, Right live scorecard
    left_col, right_col = st.columns([1.2, 1.8], gap="medium")

    with left_col:
        rows = []
        for idx, c in enumerate(shown, 1):
            rows.append(
                {
                    "#": idx,
                    "候選人": c["name"],
                    "綜合": c["combined_score"] if c["combined_score"] is not None else c["cv_score"],
                    "期望薪金": _fmt_salary_cell(c),
                    "資格": _HK_AUTH_SHORT.get(c.get("hk_work_auth") or "unknown", "未寫"),
                    "狀態": _SHORT_STATUS.get(c.get("status"), c.get("status") or ""),
                }
            )
        event = st.dataframe(
            pd.DataFrame(rows),
            hide_index=True,
            width="stretch",
            on_select="rerun",
            selection_mode="single-row",
            key=f"hiring-board-{job['id']}-{flt}",
            alt=f"{job['title']} 候選人排行榜",
            column_config={
                "#": st.column_config.NumberColumn(width="small"),
                "綜合": st.column_config.ProgressColumn(min_value=0, max_value=100, format="%d"),
            },
        )
        st.caption("點選任何一行即可在右側查看完整評估、問什麼、以及填寫面試筆記。")

    selected_rows = event.selection.rows if event and hasattr(event, "selection") else []
    if selected_rows and selected_rows[0] < len(shown):
        picked = shown[selected_rows[0]]
        st.session_state["hiring-selected-cand"] = picked["id"]
    else:
        saved_id = st.session_state.get("hiring-selected-cand")
        picked = next((c for c in shown if c["id"] == saved_id), shown[0])
        st.session_state["hiring-selected-cand"] = picked["id"]

    with right_col:
        _render_candidate_card(picked, job)
