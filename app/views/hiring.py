"""Admin-only AI Hiring Studio — modeled directly on Little Sun's 3-tab card workflow.

Tabs:
1. 🤖 AI 篩選履歷 — Drop 1–20 JobsDB CVs (or paste text / YouTube) directly on the page; rich result card renders right below.
2. ⭐ 候選名單 — Auto-ranked comparison table + stacked candidate cards with status chips, 5-point behavioral checks, 1–5 star rating, and inline Stage 2 audio/notes debrief.
3. 📋 實戰攻略 — Role-specific 5-min anti-faking STAR script, Green/Red flags, and TORC reference check script.
"""

import streamlit as st

from app.access import see_pay
from app.components.cards import page_header
from app.views.hiring_cards import (
    render_cv_card_html,
    render_debrief_card_html,
    render_playbook_html,
    render_ranking_table_html,
    render_workflow_banner_html,
)
from payroll.core.settings import ai_config
from payroll.hiring.jobs import (
    clear_finished_jobs,
    get_job_status,
    has_running_jobs,
    list_jobs_for_opening,
    submit_cv_job,
    submit_debrief_job,
)
from payroll.hiring.rubrics import ROLE_TEMPLATES, template_for
from payroll.hiring.store import (
    create_direct_candidate,
    delete_candidate,
    get_candidate,
    list_candidates,
    list_jobs,
    purge_expired_candidates,
    save_job,
    set_candidate_rating,
    set_candidate_status,
    update_candidate_checklist,
)

_QUICK_ROLES = ("hr_admin", "graphic_designer", "customer_service", "accountant")

_CARD_STATUSES = (
    ("invite", "📅 待面試"),
    ("shortlisted", "⭐ 候選入圍"),
    ("offer", "✅ 已錄取"),
    ("rejected", "❌ 淘汰"),
)


def _model_display_name(model_id):
    text = str(model_id or "gemini-helium").strip()
    if "helium" in text.lower():
        return "Gemini Helium"
    if "hydrogen" in text.lower():
        return "Gemini Hydrogen"
    return text


@st.dialog("💼 職位設定", width="large")
def _job_dialog(existing=None, preset_role=None):
    role_keys = list(ROLE_TEMPLATES.keys())
    default_role = (existing or {}).get("role_key") or preset_role or "hr_admin"
    if default_role not in role_keys:
        default_role = "custom_office"

    role_key = st.selectbox(
        "職位範本（自動帶入 JD 與防造假面試腳本）",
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

    form_id = f"hiring-job-form-{existing['id']}" if existing else f"hiring-job-form-new-{role_key}"
    with st.form(form_id):
        c1, c2, c3 = st.columns([2, 1, 1])
        title = c1.text_input("職位名稱", value=title_default, placeholder="例如：HR & Admin Officer / Graphic Designer")
        salary_max = c2.number_input("💰 月薪上限 HK$（0＝不限）", min_value=0, max_value=500000, step=1000, value=cap_default)
        salary_range = c3.text_input("預算備註（選填）", value=sal_default, placeholder="例如：$18K - $24K")
        jd = st.text_area("職位說明（JD）", value=jd_default, height=110)
        must_haves = st.text_area("AI 評分重點（必備條件）", value=must_default, height=110)
        status = "open"
        if existing is not None:
            status = st.segmented_control(
                "招聘狀態",
                options=["open", "closed"],
                default=existing.get("status") or "open",
                format_func=lambda s: "招聘中" if s == "open" else "已關閉",
            ) or "open"
        submitted = st.form_submit_button("💾 儲存職位", type="primary", width="stretch")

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


@st.dialog("🎙️ 直接新增面試紀錄")
def _direct_candidate_dialog(job):
    st.caption("沒有先上傳履歷也可以直接新增候選人，然後展開面試復盤寫筆記或上傳 .m4a 錄音。")
    with st.form(f"hiring-direct-form-{job['id']}"):
        name = st.text_input("候選人姓名", placeholder="例如：Chan Mei Ling")
        go = st.form_submit_button("➕ 加入候選名單並展開復盤", type="primary", width="stretch")
    if go:
        if not name.strip():
            st.error("請輸入候選人姓名。")
            return
        new_id = create_direct_candidate(job["id"], name.strip())
        st.session_state["hiring-debrief-open"] = new_id
        st.toast(f"已加入 {name.strip()}。")
        st.rerun()


def _render_job_tracker(job_id):
    """Auto-polling progress bar while AI jobs run; updates result cards as soon as done."""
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
            st.rerun(scope="app")

        with st.container(border=True):
            h1, h2 = st.columns([5, 1], vertical_alignment="center")
            if still_running:
                h1.markdown(
                    f"⏳ **Gemini 正在背景深度分析 {len(still_running)} 份檔案…**（已完成 {len(done_tasks)} 份）"
                )
            else:
                h1.markdown(
                    f"✅ **背景分析完成**（成功 {len(done_tasks)}"
                    + (f" · 失敗 {len(err_tasks)}" if err_tasks else "")
                    + "）"
                )
            if not still_running and h2.button("清除", key=f"hiring-clear-jobs-{job_id}", width="stretch"):
                clear_finished_jobs(job_id)
                st.rerun(scope="app")

            for t in tasks[:10]:
                if t["status"] == "running":
                    st.caption(f"⏳ 審查中：{t['label']}…")
                elif t["status"] == "done":
                    res = t.get("result") or {}
                    if t["kind"] == "cv":
                        st.caption(f"✅ {res.get('name', t['label'])} — 📄 履歷 **{res.get('cv_score', '—')}/100**（{res.get('verdict', '')}）")
                    else:
                        st.caption(f"✅ {res.get('name', t['label'])} — 🎙️ 面試 **{res.get('interview_score', '—')}/100** · 🏆 綜合 **{res.get('combined_score', '—')}**")
                else:
                    st.error(f"❌ {t['label']}：{t['error']}")

    _tracker_body()


def _render_screen_tab(job, model_label):
    """Tab 1: 🤖 AI 篩選履歷 (direct on-page form + rich Little Sun result card right below)."""
    with st.container(border=True):
        h1, h2 = st.columns([4, 1.3], vertical_alignment="center")
        h1.markdown(f"### 🤖 AI 篩選「{job['title']}」履歷")
        h2.markdown(f"`{model_label} 多模態`")
        cap_hint = f"（已設月薪上限 **HK${int(job['salary_max']):,}**，AI 會自動標出超預算人選）" if job.get("salary_max") else ""
        st.caption(
            f"上傳 JobsDB 履歷 PDF / DOCX / 截圖（1 份或一次最多 20 份），或貼上文字／YouTube 影片——AI 自動分析勝任度、獨立落手能力、HKID 資格、紅綠燈並生成 5 條專屬面試追問{cap_hint}。"
        )

        gen_key = f"hiring-screen-gen-{job['id']}"
        gen = int(st.session_state.get(gen_key, 0))
        with st.form(f"hiring-screen-form-{job['id']}-{gen}", clear_on_submit=False):
            files = st.file_uploader(
                "📎 上傳履歷／作品集檔案（PDF / DOCX / TXT / JPG / PNG / WEBP / MP4，支援一次拖曳最多 20 份）",
                type=["pdf", "docx", "txt", "jpg", "jpeg", "png", "webp", "mp4", "mov"],
                accept_multiple_files=True,
                key=f"hiring-screen-files-{job['id']}-{gen}",
            )
            merge_one = st.checkbox(
                "📎 上方全部檔案屬於「同一位」候選人（例如：履歷 ＋ 作品集，最多 3 份）",
                value=False,
                key=f"hiring-screen-merge-{job['id']}-{gen}",
            )
            c1, c2 = st.columns(2)
            cand_name = c1.text_input("👤 候選人稱呼（選填，留空由 AI 自動從履歷擷取）", placeholder="例如：Chan Mei Ling")
            yt_url = c2.text_input("🎬 自我介紹／作品 YouTube 連結（選填，公開／不公開皆支援）", placeholder="https://youtu.be/...")
            resume_text = st.text_area(
                "📋 或貼上履歷文字／WhatsApp 介紹／作品集連結（可與上方檔案同時使用）",
                height=105,
                placeholder="貼上 JobsDB 文字內容、自我介紹、作品集網站或求職信…",
            )
            notes = st.text_input(
                "💭 你的觀察或備註（選填，例如期望薪金、通知期、來源）",
                placeholder="例如：JobsDB · 期望 $21K · 即時上班",
            )
            go = st.form_submit_button(
                f"✨ 用 {model_label} 深度分析履歷（完成後自動存進「⭐ 候選名單」）",
                type="primary",
                width="stretch",
            )

        if go:
            file_list = list(files or [])
            has_single_extras = bool(cand_name.strip() or resume_text.strip() or yt_url.strip())
            if not file_list and not has_single_extras:
                st.warning("請上傳至少 1 份履歷檔案，或貼上履歷文字／YouTube 連結。")
            elif len(file_list) > 20:
                st.warning("單次最多上傳 20 份履歷，請分批上傳。")
            elif merge_one or len(file_list) <= 1 or has_single_extras:
                if len(file_list) > 3:
                    st.warning("單一候選人最多合併 3 份檔案；如一次篩多位不同候選人，請取消勾選「同一位」並留空姓名。")
                else:
                    payload = [(f.name, f.type or "", f.getvalue()) for f in file_list]
                    try:
                        tid = submit_cv_job(
                            job["id"],
                            candidate_name=cand_name,
                            resume_text=resume_text,
                            notes=notes,
                            youtube_url=yt_url,
                            files=payload,
                        )
                        st.session_state[f"hiring-recent-tasks-{job['id']}"] = [tid]
                        st.session_state[gen_key] = gen + 1
                        st.toast("已開始 AI 深度審查，完成後結果會直接顯示在下方！")
                        st.rerun()
                    except Exception as exc:
                        st.error(str(exc))
            else:
                submitted_ids = []
                for up in file_list:
                    try:
                        tid = submit_cv_job(
                            job["id"],
                            notes=notes,
                            files=[(up.name, up.type or "", up.getvalue())],
                            source=up.name,
                        )
                        submitted_ids.append(tid)
                    except Exception as exc:
                        st.error(f"{up.name}：{exc}")
                if submitted_ids:
                    st.session_state[f"hiring-recent-tasks-{job['id']}"] = submitted_ids[:8]
                    st.session_state[gen_key] = gen + 1
                    st.toast(f"已提交 {len(submitted_ids)} 份履歷背景並行分析，完成後將顯示於下方與「⭐ 候選名單」。")
                    st.rerun()

    # Show most recently screened candidate card(s) right below the form (even if job finished in <1s!)
    recent_tids = st.session_state.get(f"hiring-recent-tasks-{job['id']}") or []
    recent_ids = []
    for tid in recent_tids:
        info = get_job_status(tid)
        if info and info.get("status") == "done" and info.get("candidate_id"):
            cid = info["candidate_id"]
            if cid not in recent_ids:
                recent_ids.append(cid)
    recent_cands = [get_candidate(cid) for cid in recent_ids]
    recent_cands = [c for c in recent_cands if c and c["job_id"] == job["id"] and c.get("cv_data")]
    if recent_cands:
        st.markdown("#### ✨ 剛完成分析的履歷報告（已自動儲存至「⭐ 候選名單」）")
        for c in recent_cands:
            st.html(render_cv_card_html(c, job, expand_questions=True))


def _render_candidate_list_card(cand, job, model_label):
    """One stacked Little Sun candidate card inside ⭐ 候選名單."""
    tpl = template_for(job.get("role_key"))
    cid = cand["id"]
    cv = cand.get("cv_data") or {}
    iv = cand.get("interview_data") or {}
    debrief_open = st.session_state.get("hiring-debrief-open") == cid

    with st.container(border=True):
        # Row 1: Name + score badges + Delete
        top_l, top_r = st.columns([5, 1], vertical_alignment="center")
        with top_l:
            cv_sc = cand.get("cv_score")
            iv_sc = cand.get("interview_score")
            comb = cand.get("combined_score")
            pills = []
            if cv_sc is not None:
                pills.append(f":blue-badge[📄 履歷 {cv_sc}]")
            if iv_sc is not None:
                iv_col = "green" if iv_sc >= 75 else ("orange" if iv_sc >= 60 else "red")
                pills.append(f":{iv_col}-badge[🎙️ 面試實話 {iv_sc}]")
            if comb is not None and iv_sc is not None:
                c_col = "green" if comb >= 80 else ("orange" if comb >= 65 else "red")
                pills.append(f":{c_col}-badge[🏆 綜合 {comb}]")
            if cand.get("expected_salary") is not None:
                sal_col = "red" if cand.get("salary_fit") == "over_budget" else "green"
                sal_tag = "超預算" if cand.get("salary_fit") == "over_budget" else "預算內"
                pills.append(f":{sal_col}-badge[💰 ${cand['expected_salary']:,} {sal_tag}]")
            if cand.get("hk_work_auth") == "local":
                pills.append(":green-badge[🪪 本地]")
            elif cand.get("hk_work_auth") == "visa_needed":
                pills.append(":red-badge[🛂 需簽證]")
            st.markdown(f"#### 💼 {cand['name']} &nbsp; {' '.join(pills)}")

        with top_r:
            if st.button("🗑️ 刪除", key=f"hiring-del-{cid}", width="stretch"):
                delete_candidate(cid)
                st.toast(f"已刪除 {cand['name']}。")
                st.rerun()

        # 1-line summary
        summary = iv.get("executiveSummary") or cv.get("oneLineVerdict") or "（直接新增的面試紀錄，按下方「🎙️ 面試後 AI 錄音／實話復盤」上傳錄音或寫筆記即可評分）"
        st.caption(summary)

        # Row 2: 4 Little Sun status chips
        cur_status = cand.get("status") or "screened"
        with st.container(horizontal=True, gap="small"):
            for st_key, st_label in _CARD_STATUSES:
                active = cur_status == st_key
                if st.button(
                    st_label,
                    type="primary" if active else "secondary",
                    key=f"hiring-st-{cid}-{st_key}",
                ):
                    set_candidate_status(cid, "screened" if active else st_key)
                    st.rerun()

        # Row 3: 5-Point Objective Behavioral Checklist pills (click toggles immediately!)
        saved_chk = cand.get("checklist") or {}
        all_labels = [lbl for _k, lbl in tpl["checklist"]]
        current_selected = [lbl for k, lbl in tpl["checklist"] if saved_chk.get(lbl) or saved_chk.get(k)]
        picked_labels = st.pills(
            f"📋 {tpl['label'].split('（')[0]} 專屬 5 項客觀行為核實：",
            options=all_labels,
            default=current_selected,
            selection_mode="multi",
            key=f"hiring-pills-{cid}",
        )
        if set(picked_labels) != set(current_selected):
            new_chk = {lbl: (lbl in picked_labels) for lbl in all_labels}
            update_candidate_checklist(cid, new_chk)
            st.rerun()

        # Row 4: 1–5 Star Rating + Stage 2 Debrief toggle button
        r_left, r_right = st.columns([2.2, 1.8], vertical_alignment="center")
        with r_left:
            cur_rating = int(cand.get("interview_rating") or 0)
            with st.container(horizontal=True, gap="small", vertical_alignment="center"):
                st.caption("**面試實感：**")
                for star in range(1, 6):
                    filled = cur_rating >= star
                    if st.button(
                        "⭐" if filled else "☆",
                        key=f"hiring-star-{cid}-{star}",
                        type="primary" if filled else "secondary",
                    ):
                        set_candidate_rating(cid, 0 if cur_rating == star else star)
                        st.rerun()
        with r_right:
            btn_lbl = "▲ 收合面試復盤" if debrief_open else ("🎙️ 重新錄音／筆記復盤" if iv else "🎙️ 面試後 AI 錄音／實話復盤")
            if st.button(
                btn_lbl,
                type="secondary" if debrief_open else "primary",
                key=f"hiring-toggle-db-{cid}",
                width="stretch",
            ):
                st.session_state["hiring-debrief-open"] = None if debrief_open else cid
                st.rerun()

        # Inline Stage 2 Debrief panel (exact Little Sun flow)
        if debrief_open:
            with st.container(border=True):
                st.markdown(f"**🎙️ Stage 2：面試實話與錄音復盤（{model_label}）**")
                st.caption(
                    "錄音／影片只在記憶體交由 AI 分析，**絕不儲存在硬碟**。📱 沒有現場錄音也完全沒問題——直接寫幾句面試實話，或面試後用 iPhone 語音備忘錄口述 1–2 分鐘重點上傳 .m4a 即可！"
                )
                with st.form(f"hiring-db-form-{cid}"):
                    yt_url = st.text_input(
                        "🎬 面試 YouTube 影片連結（選填，公開／不公開皆支援）",
                        placeholder="https://youtu.be/...",
                        key=f"hiring-db-yt-{cid}",
                    )
                    media_up = st.file_uploader(
                        "🎙️ 選擇面試錄音或短片（.m4a / .mp3 / .wav / .mp4，上限 14 MB，選填）",
                        type=["m4a", "mp3", "wav", "ogg", "webm", "aac", "mp4", "mov"],
                        key=f"hiring-db-media-{cid}",
                    )
                    interview_notes = st.text_area(
                        "🗣️ 面試中候選人實際說了什麼？（離職真相、實戰細節、對失誤的反應、期望薪金等）",
                        value=cand.get("interview_notes") or "",
                        height=110,
                        key=f"hiring-db-notes-{cid}",
                    )
                    reference_notes = st.text_area(
                        "📞 前僱主電話／WhatsApp 核實結果（Reference Check，選填）",
                        value=cand.get("reference_notes") or "",
                        height=75,
                        key=f"hiring-db-ref-{cid}",
                    )
                    run_db = st.form_submit_button(
                        f"🔬 用 {model_label} 復盤面試並重新評分",
                        type="primary",
                        width="stretch",
                    )
                if run_db:
                    media_tuple = (media_up.name, media_up.type or "", media_up.getvalue()) if media_up is not None else None
                    chk_dict = {lbl: (lbl in picked_labels) for lbl in all_labels}
                    try:
                        submit_debrief_job(
                            cid,
                            interview_notes=interview_notes,
                            reference_notes=reference_notes,
                            checklist=chk_dict,
                            youtube_url=yt_url,
                            media_file=media_tuple,
                        )
                        st.session_state["hiring-debrief-open"] = None
                        st.toast(f"正在復盤 {cand['name']} 的面試表現…")
                        st.rerun()
                    except Exception as exc:
                        st.error(str(exc))

        # Stage 2 Debrief Result Card (when available)
        if iv:
            st.html(render_debrief_card_html(cand))

        # Collapsible Stage 1 CV Analysis Card
        if cv:
            exp = st.expander(f"📄 展開 Stage 1 履歷初審報告與專屬 5 條面試追問（CV {cand.get('cv_score', '—')}/100）", on_change="rerun")
            if exp.open:
                with exp:
                    st.html(render_cv_card_html(cand, job, expand_questions=True))


def _render_shortlist_tab(job, candidates, model_label):
    """Tab 2: ⭐ 候選名單 (auto-ranked comparison table + stacked Little Sun candidate cards)."""
    tpl = template_for(job.get("role_key"))
    active_cands = [c for c in candidates if c.get("status") != "rejected"]
    fit_cands = [c for c in active_cands if c.get("salary_fit") != "over_budget" and c.get("hk_work_auth") != "visa_needed"]

    h1, h2 = st.columns([3.2, 2], vertical_alignment="center")
    h1.markdown(f"### ⭐ 「{job['title']}」候選名單（{len(candidates)}）")
    with h2:
        with st.container(horizontal=True, horizontal_alignment="right", gap="small"):
            if st.button("🎙️ 直接記面試", key=f"hiring-add-direct-{job['id']}"):
                _direct_candidate_dialog(job)
            if st.button("➕ 分析履歷", type="primary", key=f"hiring-go-screen-{job['id']}"):
                st.session_state["hiring-subtab-next"] = "screen"
                st.rerun()

    if not candidates:
        with st.container(border=True):
            st.markdown("#### 💼 暫未有候選人")
            st.caption("先按「🤖 AI 篩選履歷」上傳 JobsDB 履歷，或按上方「🎙️ 直接記面試」直接記錄面試復盤！")
            if st.button("🚀 立即分析第一位候選人", type="primary"):
                st.session_state["hiring-subtab-next"] = "screen"
                st.rerun()
        return

    # Quick filter pills
    flt_key = f"hiring-list-flt-{job['id']}"
    if flt_key not in st.session_state:
        st.session_state[flt_key] = "active"
    flt = st.segmented_control(
        "名單篩選",
        options=["active", "fit", "all", "rejected"],
        format_func=lambda v: {
            "active": f"進行中（{len(active_cands)}）",
            "fit": f"💰 預算內＋本地（{len(fit_cands)}）",
            "all": f"全部（{len(candidates)}）",
            "rejected": f"❌ 已淘汰（{len(candidates) - len(active_cands)}）",
        }[v],
        label_visibility="collapsed",
        key=flt_key,
    ) or "active"

    if flt == "active":
        shown = active_cands
    elif flt == "fit":
        shown = fit_cands
    elif flt == "rejected":
        shown = [c for c in candidates if c.get("status") == "rejected"]
    else:
        shown = candidates

    if not shown:
        st.caption("這個篩選條件下沒有候選人。")
        return

    # 🏆 Auto-ranked comparison table (when >= 2 candidates, just like Little Sun!)
    if len(shown) >= 2:
        st.html(render_ranking_table_html(shown, job, tpl["checklist"]))

    # Stacked Little Sun candidate cards
    for cand in shown:
        _render_candidate_list_card(cand, job, model_label)


def page_hiring():
    if not see_pay("admin"):
        st.error("沒有權限。此功能只限管理員使用。")
        return

    page_header(
        "招聘篩選",
        "AI 寫字樓招聘工作室",
        purpose="一鍵分析 JobsDB 履歷、自動排名候選名單、面試後錄音／實話復盤。",
    )

    cfg = ai_config()
    model_label = _model_display_name(cfg.get("model"))
    if not cfg.get("project"):
        st.warning(
            "尚未在 `company.toml` 的 `[ai]` 區段設定 `project`，目前暫未能呼叫 AI。",
            title="AI 分析尚未連線",
        )

    show_closed = st.session_state.get("hiring-show-closed", False)
    jobs = list_jobs(include_closed=show_closed)

    if not jobs:
        with st.container(border=True):
            st.markdown("### 💼 先建立第一個寫字樓招聘職位")
            st.caption("選擇常用職位範本即可自動帶入 JD、評分重點與防造假面試攻略，亦可自訂月薪上限。")
            with st.container(horizontal=True, gap="small"):
                for rk in _QUICK_ROLES:
                    short = ROLE_TEMPLATES[rk]["label"].split("（")[0]
                    if st.button(f"➕ {short}", key=f"hiring-quick-{rk}"):
                        st.session_state.pop("hiring-dlg-prev-role", None)
                        _job_dialog(existing=None, preset_role=rk)
                if st.button("✏️ 自訂其他職位", key="hiring-quick-custom"):
                    st.session_state.pop("hiring-dlg-prev-role", None)
                    _job_dialog(existing=None, preset_role="custom_office")
        return

    # Clean top job switcher bar
    job_ids = [j["id"] for j in jobs]
    by_id = {j["id"]: j for j in jobs}
    cur_job_id = st.session_state.get("hiring-selected-job")
    if cur_job_id not in by_id:
        cur_job_id = job_ids[0]

    j1, j2, j3 = st.columns([4.5, 1.1, 1.0], vertical_alignment="bottom")
    selected_job_id = j1.selectbox(
        "💼 目前招聘職位",
        job_ids,
        index=job_ids.index(cur_job_id),
        format_func=lambda jid: (
            f"{by_id[jid]['title']}（{by_id[jid]['candidate_count']} 位候選人"
            + (f" · 上限 ${int(by_id[jid]['salary_max']):,}" if by_id[jid].get("salary_max") else "")
            + (" · 已關閉" if by_id[jid]["status"] == "closed" else "")
            + "）"
        ),
        key="hiring-job-select",
    )
    st.session_state["hiring-selected-job"] = selected_job_id
    job = by_id[selected_job_id]

    if j2.button("➕ 新職位", width="stretch"):
        st.session_state.pop("hiring-dlg-prev-role", None)
        _job_dialog(existing=None, preset_role="hr_admin")
    with j3.popover("⚙️ 設定", width="stretch"):
        if st.button("✏️ 編輯職位 JD／月薪上限", width="stretch"):
            _job_dialog(existing=job)
        st.toggle("顯示已關閉職位", key="hiring-show-closed")
        if st.button("🧹 清理 6 個月前已淘汰資料（PDPO）", width="stretch"):
            removed = purge_expired_candidates(months=6)
            st.toast(f"已清理 {removed} 筆逾期資料。" if removed else "沒有超過 6 個月的已淘汰資料。")
            st.rerun()

    candidates = list_candidates(job["id"])

    # Live background progress tracker
    _render_job_tracker(job["id"])

    # Exact Little Sun 3-tab bar: 🤖 AI 篩選履歷 | ⭐ 候選名單 (N) | 📋 實戰攻略
    if "hiring-subtab-next" in st.session_state:
        st.session_state["hiring-subtab"] = st.session_state.pop("hiring-subtab-next")
    elif "hiring-subtab" not in st.session_state:
        st.session_state["hiring-subtab"] = "shortlist" if candidates else "screen"

    sub = st.segmented_control(
        "招聘功能",
        options=["screen", "shortlist", "playbook"],
        format_func=lambda t: {
            "screen": "🤖 AI 篩選履歷",
            "shortlist": f"⭐ 候選名單 ({len(candidates)})",
            "playbook": "📋 實戰攻略",
        }[t],
        label_visibility="collapsed",
        width="stretch",
        key="hiring-subtab",
    ) or "screen"

    if sub == "screen":
        st.html(render_workflow_banner_html(job["title"]))
        _render_screen_tab(job, model_label)
    elif sub == "shortlist":
        _render_shortlist_tab(job, candidates, model_label)
    else:
        st.html(render_playbook_html(job))
