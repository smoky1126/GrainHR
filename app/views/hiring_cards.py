"""Little Sun–inspired rich HTML scorecards and playbook renderers for GrainHR Hiring Studio.

All user and AI text is strictly HTML-escaped before interpolation.
"""

from html import escape

from payroll.hiring.rubrics import template_for

_CSS = """
<style>
.ls-card {
  background: #ffffff;
  border: 1.5px solid #e5dfd5;
  border-radius: 14px;
  padding: 15px 17px;
  margin: 8px 0 12px;
  color: #2c2620;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang HK", "Microsoft JhengHei", sans-serif;
  line-height: 1.55;
}
.ls-soft {
  background: #faf8f4;
  border: 1px solid #e8e2d8;
  border-radius: 10px;
  padding: 10px 12px;
  margin-top: 9px;
  font-size: 13px;
}
.ls-accent {
  background: #f3f7f4;
  border: 1px solid #cde2d4;
  border-radius: 10px;
  padding: 10px 12px;
  margin-top: 10px;
  font-size: 13px;
}
.ls-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}
.ls-badges {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
}
.ls-badge {
  display: inline-block;
  padding: 3px 9px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 700;
  line-height: 1.35;
}
.ls-b-green { background: #e4f4ec; color: #1f6b4e; }
.ls-b-blue  { background: #e9ecfc; color: #3448a8; }
.ls-b-amber { background: #fcefe4; color: #a6562b; }
.ls-b-red   { background: #fdecec; color: #b93838; }
.ls-b-gray  { background: #f2efe9; color: #5f574e; border: 1px solid #e2dbd0; }
.ls-dim-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(175px, 1fr));
  gap: 8px 12px;
  margin-top: 8px;
}
.ls-dim-item {
  background: #faf8f4;
  border: 1px solid #e8e2d8;
  border-radius: 9px;
  padding: 7px 10px;
}
.ls-bar-track {
  width: 100%;
  height: 6px;
  border-radius: 999px;
  background: #eae4da;
  overflow: hidden;
  margin-top: 4px;
}
.ls-bar-fill {
  height: 100%;
  border-radius: 999px;
}
.ls-details {
  margin-top: 10px;
  border: 1px solid #e5dfd5;
  border-radius: 10px;
  background: #faf8f4;
  padding: 9px 12px;
}
.ls-details summary {
  cursor: pointer;
  font-weight: 700;
  font-size: 13.4px;
  color: #2c2620;
  list-style: none;
}
.ls-details summary::-webkit-details-marker { display: none; }
.ls-q-card {
  padding: 8px 10px;
  border-radius: 9px;
  background: #ffffff;
  border: 1px solid #e8e2d8;
  margin-top: 7px;
  font-size: 13px;
}
.ls-safety-safe {
  border-left: 4px solid #2e8b57;
  background: #faf8f4;
  border-top: 1px solid #e8e2d8;
  border-right: 1px solid #e8e2d8;
  border-bottom: 1px solid #e8e2d8;
  border-radius: 10px;
  padding: 10px 12px;
  margin-bottom: 8px;
  font-size: 13px;
}
.ls-safety-avoid {
  border-left: 4px solid #c94a4a;
  background: #fdf7f7;
  border-top: 1px solid #f0d7d7;
  border-right: 1px solid #f0d7d7;
  border-bottom: 1px solid #f0d7d7;
  border-radius: 10px;
  padding: 10px 12px;
  margin-bottom: 8px;
  font-size: 13px;
}
.ls-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12.8px;
}
.ls-table th {
  text-align: left;
  padding: 7px 8px;
  border-bottom: 1.5px solid #dfd8cc;
  color: #6b6157;
  font-weight: 700;
  white-space: nowrap;
}
.ls-table td {
  padding: 8px;
  border-bottom: 1px solid #eee9e0;
  vertical-align: middle;
}
.ls-cite {
  margin-top: 9px;
  font-size: 12px;
  color: #6e655c;
  line-height: 1.5;
}
</style>
"""


def _esc(val):
    return escape(str(val or ""))


def _clamp(val):
    try:
        return max(0, min(100, int(round(float(val)))))
    except (TypeError, ValueError):
        return 0


def _score_hex(score):
    if score >= 80:
        return "#2E8B57"
    if score >= 65:
        return "#D99B26"
    return "#C94A4A"


def _dim_bars_html(pairs):
    cells = []
    for label, raw in pairs:
        v = _clamp(raw)
        col = "#2E8B57" if v >= 80 else ("#D99B26" if v >= 60 else "#C94A4A")
        cells.append(
            f'<div class="ls-dim-item">'
            f'<div class="ls-row" style="font-size:12px;"><span>{_esc(label)}</span><strong>{v}</strong></div>'
            f'<div class="ls-bar-track"><div class="ls-bar-fill" style="width:{v}%; background:{col};"></div></div>'
            f"</div>"
        )
    return f'<div class="ls-dim-grid">{"".join(cells)}</div>'


def _jobsdb_triage_pills(cand, job):
    pills = []
    exp = cand.get("expected_salary")
    fit = cand.get("salary_fit") or ""
    cap = job.get("salary_max")
    if exp is not None:
        if fit == "in_budget":
            pills.append(f'<span class="ls-badge ls-b-green">💰 預算內 ${exp:,}</span>')
        elif fit == "over_budget":
            cap_note = f"（上限 ${int(cap):,}）" if cap else ""
            pills.append(f'<span class="ls-badge ls-b-red">💸 超預算 ${exp:,}{cap_note}</span>')
        else:
            pills.append(f'<span class="ls-badge ls-b-blue">💰 期望 ${exp:,}</span>')
    else:
        pills.append('<span class="ls-badge ls-b-gray">💰 薪金未寫</span>')

    hk = cand.get("hk_work_auth") or "unknown"
    if hk == "local":
        pills.append('<span class="ls-badge ls-b-green">🪪 香港本地</span>')
    elif hk == "visa_needed":
        pills.append('<span class="ls-badge ls-b-red">🛂 需工作簽證</span>')
    else:
        pills.append('<span class="ls-badge ls-b-gray">🪪 HKID 未列明</span>')

    ho = cand.get("hands_on_fit") or ""
    if ho == "strong":
        pills.append('<span class="ls-badge ls-b-green">💪 獨立落手：強</span>')
    elif ho == "mixed":
        pills.append('<span class="ls-badge ls-b-amber">💪 獨立落手：一般</span>')
    elif ho == "weak":
        pills.append('<span class="ls-badge ls-b-red">🏢 偏大公司分工</span>')

    san = cand.get("cv_sanity") or ""
    if san == "normal":
        pills.append('<span class="ls-badge ls-b-green">✅ 履歷正常</span>')
    elif san == "minor_issues":
        pills.append('<span class="ls-badge ls-b-amber">⚠️ 履歷有小瑕疵</span>')
    elif san == "suspicious":
        pills.append('<span class="ls-badge ls-b-red">🚩 履歷異常</span>')

    notice = str(cand.get("notice_period") or "").strip()
    if notice and notice not in {"未列明", "未知"}:
        pills.append(f'<span class="ls-badge ls-b-blue">📅 上班：{_esc(notice)}</span>')
    return f'<div class="ls-badges" style="margin:6px 0 8px;">{"".join(pills)}</div>'


def render_workflow_banner_html(job_title):
    return (
        _CSS
        + f"""
        <div class="ls-accent" style="margin-top:0; margin-bottom:10px;">
          <strong style="display:block; color:#1f6b4e; margin-bottom:4px; font-size:13.5px;">
            🧭 「{_esc(job_title)}」篩選與面試 4 步曲（照跟就唔會漏！）
          </strong>
          <div>1️⃣ <strong>初篩履歷</strong>：一次拖 1–20 份 JobsDB PDF／DOCX／截圖，AI 秒抓薪金預算、HKID 資格、獨立落手能力與紅旗</div>
          <div>2️⃣ <strong>面試提問</strong>：打開候選人的「🎯 5 條專屬面試追問」或「📋 實戰攻略」5 分鐘防造假題，識破空話背稿</div>
          <div>3️⃣ <strong>輕鬆留紀錄</strong>：面試完不用寫長文——剔 5 項行為核實＋寫幾句實話（或用 iPhone 語音備忘錄口述 1–2 分鐘 .m4a）</div>
          <div>4️⃣ <strong>AI 實話復盤</strong>：按「🔬 復盤面試」交叉比對履歷 vs 真人表現，自動按 <strong>35% 履歷 + 65% 面試</strong> 排高低！</div>
        </div>
        """
    )


def render_cv_card_html(cand, job, expand_questions=True):
    cv = cand.get("cv_data") or {}
    if not cv:
        return ""
    score = _clamp(cv.get("overallScore", cand.get("cv_score", 0)))
    col = _score_hex(score)
    verdict = cv.get("verdictBadge") or cand.get("verdict") or ""
    sc = cv.get("scores") or {}
    ep = cv.get("extractedProfile") or {}

    dims_html = _dim_bars_html([
        ("🎯 職位技能吻合", sc.get("roleSkillFit", 0)),
        ("📈 穩定度與實績", sc.get("stabilityAndTrackRecord", 0)),
        ("🛠️ 實戰複雜度", sc.get("executionComplexity", 0)),
        ("✍️ 履歷呈現清晰", sc.get("communicationAndPresentation", 0)),
        ("🛡️ 低風險指數", sc.get("redFlagSafety", 0)),
    ])

    # Profile snapshot
    snap_lines = []
    if ep.get("experienceYears") or ep.get("currentOrLastRole"):
        snap_lines.append(f"• 經驗：{_esc(ep.get('experienceYears', '—'))} ｜ 最近職位：{_esc(ep.get('currentOrLastRole', '—'))}")
    if ep.get("longestTenure") or ep.get("expectedSalaryAndNotice"):
        snap_lines.append(f"• 最長任期：{_esc(ep.get('longestTenure', '—'))} ｜ 期望薪金／通知期：{_esc(ep.get('expectedSalaryAndNotice', '未列明'))}")
    if ep.get("keyToolsAndSkills"):
        snap_lines.append(f"• 核心工具與技能：{_esc(ep['keyToolsAndSkills'])}")
    if ep.get("portfolioOrWorkHighlights"):
        snap_lines.append(f"• 作品／代表實績：{_esc(ep['portfolioOrWorkHighlights'])}")
    if cv.get("soloHandsOnNote"):
        snap_lines.append(f"• 💪 獨立落手評估：{_esc(cv['soloHandsOnNote'])}")
    if cv.get("cvSanityNote"):
        snap_lines.append(f"• 🔍 履歷正常度：{_esc(cv['cvSanityNote'])}")
    if cv.get("hkWorkNote"):
        snap_lines.append(f"• 🪪 香港工作資格：{_esc(cv['hkWorkNote'])}")
    snap_html = (
        '<div class="ls-soft"><strong>📋 AI 履歷重點整理：</strong>'
        + "".join(f"<div>{line}</div>" for line in snap_lines)
        + "</div>"
        if snap_lines
        else ""
    )

    # Green flags
    greens = cv.get("greenFlags") or []
    green_html = (
        '<div style="margin-top:11px;"><strong style="font-size:13.4px; color:#2E8B57;">'
        f"🟢 亮點與加分項 ({len(greens)})</strong>"
        '<ul style="margin:5px 0 0; padding-left:20px; font-size:13px;">'
        + "".join(f'<li style="margin-bottom:3px;">{_esc(g)}</li>' for g in greens)
        + "</ul></div>"
        if greens
        else ""
    )

    # Red flags
    reds = cv.get("redFlags") or []
    red_items = []
    for rf in reds:
        sev = str(rf.get("severity") or "medium").lower()
        sev_pill = (
            '<span class="ls-badge ls-b-red">🚩 高風險</span>'
            if sev == "high"
            else ('<span class="ls-badge ls-b-amber">⚠️ 須核實</span>' if sev == "medium" else '<span class="ls-badge ls-b-gray">💡 小提醒</span>')
        )
        red_items.append(
            f'<div class="ls-soft" style="margin-top:6px;">'
            f'<div class="ls-row"><strong>{_esc(rf.get("flag", ""))}</strong>{sev_pill}</div>'
            f'<div style="color:#5f574e; margin-top:3px;">{_esc(rf.get("whyItMatters", ""))}</div>'
            f"</div>"
        )
    red_html = (
        '<div style="margin-top:11px;"><strong style="font-size:13.4px; color:#B93838;">'
        f"🚩 潛在風險與必查疑點 ({len(reds)})</strong>{''.join(red_items)}</div>"
        if reds
        else ""
    )

    # Custom 5 interview questions
    iqs = cv.get("customInterviewQuestions") or []
    q_open = " open" if expand_questions else ""
    q_html = (
        f'<details class="ls-details"{q_open}>'
        f"<summary>🎯 針對此候選人的 {len(iqs)} 條專屬面試追問（點我展開／收合）</summary>"
        + "".join(
            f'<div class="ls-q-card">'
            f'<div style="font-weight:700; color:#1f6b4e;">{idx}. {_esc(q.get("question", ""))}</div>'
            f'<div style="color:#5f574e; margin-top:3px;">👂 <strong>聽咩重點：</strong>{_esc(q.get("whatToListenFor", ""))}</div>'
            f"</div>"
            for idx, q in enumerate(iqs, 1)
        )
        + "</details>"
        if iqs
        else ""
    )

    # Reference check script
    rqs = cv.get("referenceCheckQuestions") or []
    ref_html = (
        '<details class="ls-details">'
        f"<summary>📞 聯絡前僱主核實話術（{len(rqs)} 條）</summary>"
        '<ul style="margin:7px 0 0; padding-left:20px; font-size:13px;">'
        + "".join(f'<li style="margin-bottom:4px;">{_esc(rq)}</li>' for rq in rqs)
        + "</ul></details>"
        if rqs
        else ""
    )

    advice_html = (
        f'<div class="ls-accent"><strong>💡 AI 顧問最終建議：</strong>{_esc(cv["finalAdvice"])}</div>'
        if cv.get("finalAdvice")
        else ""
    )

    cites = cv.get("citations") or []
    cite_html = (
        f'<div class="ls-cite">📚 <strong>實證與法規依據：</strong>{" · ".join(_esc(c) for c in cites[:4])}</div>'
        if cites
        else ""
    )

    return (
        _CSS
        + f"""
        <div class="ls-card" style="border-color:{col}; border-width:2px;">
          <div class="ls-row" style="margin-bottom:6px;">
            <div class="ls-badges">
              <span class="ls-badge ls-b-gray">💼 {_esc(job.get('title', '寫字樓職位'))}</span>
              <strong style="font-size:16.5px;">{_esc(cand.get('name', cv.get('candidateName', '未命名候選人')))}</strong>
            </div>
            <span class="ls-badge" style="background:{col}; color:#ffffff; font-size:13px;">
              {score} / 100 · {_esc(verdict)}
            </span>
          </div>
          {_jobsdb_triage_pills(cand, job)}
          <div style="font-size:14px; font-weight:700; margin:4px 0 8px;">{_esc(cv.get('oneLineVerdict', ''))}</div>
          {dims_html}
          {snap_html}
          {green_html}
          {red_html}
          {q_html}
          {ref_html}
          {advice_html}
          {cite_html}
        </div>
        """
    )


def render_debrief_card_html(cand):
    db = cand.get("interview_data") or {}
    if not db:
        return ""
    score = _clamp(db.get("postInterviewScore", cand.get("interview_score", 0)))
    rec = str(db.get("hireRecommendation") or "CAUTION").upper()
    col = {"HIRE": "#2E8B57", "VERIFY": "#3B7DDD", "CAUTION": "#D99B26", "WALK_AWAY": "#C94A4A"}.get(rec, "#D99B26")

    pm = db.get("interviewPerformanceMetrics") or {}
    dims_html = _dim_bars_html([
        ("🎯 STAR 具體實證度", pm.get("specificityScore", 0)),
        ("🤝 當責不推諉 (Accountability)", pm.get("accountabilityScore", 0)),
        ("🛠️ 專業實戰深度", pm.get("roleCompetenceScore", 0)),
        ("🌱 可教導性 (Coachability)", pm.get("coachabilityScore", 0)),
    ]) if pm else ""

    # Leaving reasons audit
    audits = db.get("leavingReasonsAudit") or []
    audit_html = ""
    if audits:
        blocks = []
        for lr in audits:
            risk = str(lr.get("riskLevel") or "low").lower()
            rbadge = (
                '<span class="ls-badge ls-b-red">🚩 高風險</span>'
                if risk == "high"
                else ('<span class="ls-badge ls-b-amber">⚠️ 須留意</span>' if risk == "medium" else '<span class="ls-badge ls-b-green">🟢 合理</span>')
            )
            blocks.append(
                f'<div class="ls-soft" style="margin-top:6px;">'
                f'<div class="ls-row"><strong>{_esc(lr.get("employerOrPeriod", ""))}</strong>{rbadge}</div>'
                f'<div>💬 口述原因：{_esc(lr.get("statedReason", ""))}</div>'
                f'<div style="color:#5f574e; margin-top:2px;">🧠 行為解讀：{_esc(lr.get("behavioralInterpretation", ""))}</div>'
                f"</div>"
            )
        audit_html = (
            '<div style="margin-top:10px;"><strong style="font-size:13.2px;">🕵️ 離職原因行為拆解（過去行為預測未來）</strong>'
            + "".join(blocks)
            + "</div>"
        )

    # CV vs Reality
    findings = db.get("cvVsRealityFindings") or []
    find_html = ""
    if findings:
        fblocks = []
        for f in findings:
            a = str(f.get("assessment") or "").lower()
            if a == "verified":
                ab = '<span class="ls-badge ls-b-green">✅ 核實一致</span>'
            elif a == "positive_surprise":
                ab = '<span class="ls-badge ls-b-blue">🌟 意外加分</span>'
            elif a == "contradiction":
                ab = '<span class="ls-badge ls-b-red">⚡ 履歷矛盾</span>'
            else:
                ab = '<span class="ls-badge ls-b-red">🚩 新發現紅燈</span>'
            fblocks.append(
                f'<div class="ls-soft" style="margin-top:6px;">'
                f'<div class="ls-row"><strong>{_esc(f.get("topic", ""))}</strong>{ab}</div>'
                f'<div style="color:#6e655c;">📄 履歷／預期：{_esc(f.get("cvClaimOrExpectation", ""))}</div>'
                f'<div style="margin-top:2px;">🎙️ 實際表現：{_esc(f.get("interviewReality", ""))}</div>'
                f"</div>"
            )
        find_html = (
            '<div style="margin-top:10px;"><strong style="font-size:13.2px;">⚖️ 履歷包裝 vs. 面試實話交叉核對</strong>'
            + "".join(fblocks)
            + "</div>"
        )

    # Audio & communication
    ac = db.get("audioAndCommunicationAnalysis") or {}
    ac_lines = []
    if ac.get("communicationClarity"):
        ac_lines.append(f"• 溝通清晰度：{_esc(ac['communicationClarity'])}")
    if ac.get("toneAndHesitationSignals"):
        ac_lines.append(f"• 語氣與遲疑訊號：{_esc(ac['toneAndHesitationSignals'])}")
    if ac.get("coachabilityRead"):
        ac_lines.append(f"• 可教導性：{_esc(ac['coachabilityRead'])}")
    quotes = ac.get("keyQuotesOrMoments") or []
    quotes_html = (
        '<div style="margin-top:5px;"><strong>關鍵原話／瞬間：</strong><ul style="margin:3px 0 0; padding-left:18px;">'
        + "".join(f"<li>{_esc(q)}</li>" for q in quotes[:4])
        + "</ul></div>"
        if quotes
        else ""
    )
    ac_html = (
        f'<div class="ls-soft"><strong>{"🎙️ 錄音語氣與猶豫訊號分析" if ac.get("analyzedAudio") else "🗣️ 溝通與可教導性解讀"}</strong>'
        + "".join(f"<div>{line}</div>" for line in ac_lines)
        + quotes_html
        + "</div>"
        if (ac_lines or quotes)
        else ""
    )

    delta_html = (
        f'<div style="font-size:13px; font-weight:700; color:{col}; margin-bottom:5px;">📊 {_esc(db["scoreDeltaNote"])}</div>'
        if db.get("scoreDeltaNote")
        else ""
    )
    next_html = (
        f'<div class="ls-accent"><strong>👉 建議下一步：</strong>{_esc(db["nextStepAction"])}</div>'
        if db.get("nextStepAction")
        else ""
    )
    cites = db.get("citations") or []
    cite_html = (
        f'<div class="ls-cite">📚 <strong>實證與法規依據：</strong>{" · ".join(_esc(c) for c in cites[:4])}</div>'
        if cites
        else ""
    )

    comb = cand.get("combined_score")
    comb_txt = f" · 綜合 {comb}" if comb is not None else ""

    return (
        _CSS
        + f"""
        <div class="ls-card" style="border-color:{col}; border-width:2px;">
          <div class="ls-row" style="margin-bottom:6px;">
            <strong style="font-size:15px;">🔬 面試後實話復盤結果</strong>
            <span class="ls-badge" style="background:{col}; color:#ffffff; font-size:12.6px;">
              實話評分 {score}/100{comb_txt} · {_esc(db.get('verdictBadge', ''))}
            </span>
          </div>
          {delta_html}
          <div style="font-size:13.5px; margin-bottom:8px;">{_esc(db.get('executiveSummary', ''))}</div>
          {dims_html}
          {audit_html}
          {find_html}
          {ac_html}
          {next_html}
          {cite_html}
        </div>
        """
    )


def render_ranking_table_html(candidates, job, checklist_keys):
    status_pills = {
        "screened": ("📋 待決定", "ls-b-gray"),
        "invite": ("📅 待面試", "ls-b-blue"),
        "interviewed": ("🎙️ 已面試", "ls-b-blue"),
        "shortlisted": ("⭐ 候選入圍", "ls-b-blue"),
        "offer": ("✅ 擬錄用", "ls-b-green"),
        "hired": ("✅ 已入職", "ls-b-green"),
        "rejected": ("❌ 淘汰", "ls-b-amber"),
    }
    rows_html = []
    for idx, c in enumerate(candidates, 1):
        cv_sc = c.get("cv_score")
        iv_sc = c.get("interview_score")
        comb = c.get("combined_score") if c.get("combined_score") is not None else cv_sc
        comb_col = _score_hex(comb) if comb is not None else "#6e655c"
        rating = int(c.get("interview_rating") or 0)
        stars = f"<br><small>{'⭐' * rating}</small>" if rating > 0 else ""

        exp = c.get("expected_salary")
        fit = c.get("salary_fit") or ""
        if exp is None:
            sal_html = '<span style="color:#8a8076;">未寫</span>'
        elif fit == "over_budget":
            sal_html = f'<strong style="color:#B93838;">${exp:,} 超</strong>'
        elif fit == "in_budget":
            sal_html = f'<span style="color:#1f6b4e;">${exp:,} ✓</span>'
        else:
            sal_html = f"${exp:,}"

        hk = c.get("hk_work_auth") or "unknown"
        hk_html = (
            '<span class="ls-badge ls-b-green">本地</span>'
            if hk == "local"
            else ('<span class="ls-badge ls-b-red">需簽證</span>' if hk == "visa_needed" else '<span style="color:#8a8076;">未寫</span>')
        )

        chk = c.get("checklist") or {}
        done_chk = sum(1 for k, lbl in checklist_keys if chk.get(lbl) or chk.get(k))
        st_lbl, st_cls = status_pills.get(c.get("status"), ("📋 待決定", "ls-b-gray"))
        dim_style = ' style="opacity:0.55;"' if c.get("status") == "rejected" else ""
        cv_cell = f"{cv_sc}/100" if cv_sc is not None else "—"
        iv_cell = f"<strong>{iv_sc}/100</strong>" if iv_sc is not None else '<small style="color:#8a8076;">待面試</small>'
        comb_sub = '<br><small style="color:#8a8076;">暫僅履歷</small>' if (iv_sc is None and cv_sc is not None) else ""
        comb_cell = f'<strong style="color:{comb_col}; font-size:14px;">{comb}</strong>{comb_sub}' if comb is not None else "—"
        rows_html.append(
            f"<tr{dim_style}>"
            f"<td><strong>{idx}</strong></td>"
            f"<td><strong>{_esc(c['name'])}</strong>{stars}</td>"
            f"<td>{cv_cell}</td>"
            f"<td>{iv_cell}</td>"
            f"<td>{comb_cell}</td>"
            f"<td>{sal_html}</td>"
            f"<td>{hk_html}</td>"
            f"<td>{done_chk}/5</td>"
            f'<td><span class="ls-badge {st_cls}">{st_lbl}</span></td>'
            f"</tr>"
        )

    cap_txt = f" ｜ 預算上限 HK${int(job['salary_max']):,}" if job.get("salary_max") else ""
    return (
        _CSS
        + f"""
        <div class="ls-card" style="padding:12px 14px;">
          <div style="font-weight:700; font-size:14px; margin-bottom:8px;">
            🏆 「{_esc(job['title'])}」自動排名總表（{len(candidates)} 位｜綜合分 = 35% 履歷 + 65% 面試{cap_txt}）
          </div>
          <div style="overflow-x:auto;">
            <table class="ls-table">
              <thead>
                <tr>
                  <th>#</th><th>候選人</th><th>📄 履歷分</th><th>🎙️ 面試分</th><th>🏆 綜合分</th>
                  <th>💰 期望薪金</th><th>🪪 資格</th><th>核實</th><th>狀態</th>
                </tr>
              </thead>
              <tbody>{"".join(rows_html)}</tbody>
            </table>
          </div>
        </div>
        """
    )


def render_playbook_html(job):
    tpl = template_for(job.get("role_key"))
    script_cards = "".join(
        f"""
        <div class="ls-q-card">
          <div class="ls-row" style="margin-bottom:3px;">
            <strong style="color:#1f6b4e;">{_esc(title)}</strong>
            <span class="ls-badge ls-b-gray">⏱️ {_esc(timing)}</span>
          </div>
          <div style="font-weight:700;">{_esc(prompt_text)}</div>
          <div style="color:#5f574e; font-size:12.4px; margin-top:3px;">🤖 <strong>AI 捕捉重點：</strong>{_esc(why)}</div>
        </div>
        """
        for timing, title, prompt_text, why in tpl["script"]
    )

    greens = [
        ("💪 獨立落手實幹紀錄（Solo-Post 勝任度）", "過往在中小企或精簡團隊一手包辦日常執行，回答講得出具體工具、細節與防錯方法，而非只講高層概念。"),
        ("📈 穩定任期與合理轉工脈絡", "最近兩份工有 1.5–3 年以上穩定任期，能坦承講出真實離職原因與當時學到的教訓，不抱怨前僱主。"),
        ("💰 期望薪金貼近預算 ＋ 具香港本地工作資格", "期望薪金落在公司預算範圍內、無需辦理複雜簽證，通知期清晰（即時至 1 個月）。"),
        ("🤝 坦承小失誤＋低自我中心（Coachable）", "被問到曾犯過的錯時能舉具體例子及後續補救 Checklist；面對修改意見態度務實。"),
    ]
    reds = [
        ("🚩 只做大公司分工螺絲釘／純管理不落手", "習慣靠下屬或外判執行、自己答不出實際操作步驟——進到單人寫字樓崗位極易水土不服。"),
        ("🚩 頻繁短跳（半年換幾份工）或履歷時間軸斷層", "多段工作不足半年又無法給出合理說明，或把每份工離職都推卸給『前公司好混亂／上司好難頂』。"),
        ("🚩 期望薪金遠超預算或答『我從來冇犯錯過』", "薪金預期高過預算 25%+ 就算勉強入職都極易騎牛搵馬；聲稱從不出錯屬於高防禦、低當責訊號。"),
        ("🚩 履歷排版混亂／海量亂投無關職位", "連基本文件細節都粗心、完全沒看過公司背景就直接來面試，反映對日常細節與誠意不足。"),
    ]

    ref_script = [
        "1. 「請問佢當時喺你團隊實際獨立負責邊幾樣日常工作？同履歷寫嘅一樣嗎？」",
        "2. 「如果以 10 分計，佢嘅細心度、準時交貨同獨立解難能力，你會俾幾分？點解？」",
        "3. 「佢喺你哋公司最需要上司提點或者改善嘅 1 個地方係咩？」",
        "4. 「如果今日你有合適空缺，你會唔會願意再請返佢？（關鍵問題——聽對方停頓同語氣！）」",
    ]

    return (
        _CSS
        + render_workflow_banner_html(job.get("title") or tpl["label"])
        + f"""
        <div class="ls-card">
          <strong style="font-size:15px; display:block; margin-bottom:6px;">⏱️ 5 分鐘防造假面試提問卡（{_esc(tpl['label'])}）</strong>
          <div class="ls-soft" style="margin-top:0; margin-bottom:8px;">
            <strong>🎬 開場白（10 秒 · 如需錄音合符香港 PDPO）：</strong>
            <div style="color:#1f6b4e; font-weight:700; margin-top:2px;">
              「為咗確保我唔會記錯你嘅重點，介唔介意我錄低呢幾分鐘對話只作內部面試參考？招聘完會即刻刪除。」
            </div>
          </div>
          {script_cards}
          <div style="font-size:12.4px; color:#5f574e; margin-top:8px;">
            💡 沒有錄音也沒關係：面試完直接到「⭐ 候選名單 → 🎙️ 面試後 AI 錄音／實話復盤」剔 5 項行為核實＋寫幾句實話（或口述 1 分鐘語音備忘錄 .m4a）即可重新計分！
          </div>
        </div>

        <div class="ls-card">
          <strong style="display:block; font-size:14.5px; color:#2E8B57; margin-bottom:8px;">🟢 必看加分綠燈（香港中小企單人崗位高勝率訊號）</strong>
          {"".join(f'<div class="ls-safety-safe"><strong>{t}</strong><div style="color:#5f574e; margin-top:2px;">{d}</div></div>' for t, d in greens)}

          <strong style="display:block; font-size:14.5px; color:#B93838; margin:14px 0 8px;">🚩 高危紅燈（早點篩走省大麻煩）</strong>
          {"".join(f'<div class="ls-safety-avoid"><strong>{t}</strong><div style="color:#5f574e; margin-top:2px;">{d}</div></div>' for t, d in reds)}

          <details class="ls-details" open>
            <summary>📞 聯絡前僱主核實話術（4 條防假推薦人 TORC）</summary>
            <ul style="margin:7px 0 0; padding-left:20px; font-size:13px;">
              {"".join(f'<li style="margin-bottom:4px;">{s}</li>' for s in ref_script)}
            </ul>
          </details>
        </div>
        """
    )
