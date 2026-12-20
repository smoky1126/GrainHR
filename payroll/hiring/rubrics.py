"""Office hiring role templates, anti-faking STAR/TORC scripts, HK EOC guardrails, and prompt builders."""

import json

COMBINED_CV_WEIGHT = 0.35
COMBINED_INTERVIEW_WEIGHT = 0.65

ROLE_TEMPLATES = {
    "hr_admin": {
        "label": "HR & Admin（人事及行政）",
        "default_jd": (
            "負責香港多店舖零售及生產團隊日常人事及行政：考勤核對、出糧準備、強積金/eMPF 申報、"
            "僱傭合約及入離職手續、假期紀錄、勞工處法例合規（《僱傭條例》第 57 章）及辦公室行政支援。"
            "要求細心準確、保密意識高、熟習 Excel 及中英文書寫。"
        ),
        "must_haves": (
            "1. 熟悉香港《僱傭條例》（Cap. 57）及 MPF / eMPF 供款規則\n"
            "2. 具實際計糧／考勤／人事行政經驗，數字準確度高\n"
            "3. 嚴守薪酬及個人資料保密（PDPO Cap. 486）\n"
            "4. 熟練 Excel（VLOOKUP/SUMIFS/樞紐表）及良好中英文書寫\n"
            "5. 能冷靜應對多店舖經理及前線員工查詢"
        ),
        "rubric_focus": (
            "Verify real hands-on HK payroll / MPF / Cap. 57 experience (not just filing/reception), "
            "numerical precision, confidentiality discipline, Excel proficiency, and multi-site operational calm."
        ),
        "checklist": [
            ("honest_leaving", "離職原因清晰誠實，無迴避或推卸前僱主"),
            ("concrete_process", "能具體講出處理計糧／MPF／出錯補救的實際步驟（非空泛口號）"),
            ("accountability", "坦承曾犯過的行政／數字小錯，並能講出建立什麼檢查機制避免再錯"),
            ("hk_law_fluency", "對香港勞工法例（418/468、713、有薪年假、MPF 60日）反應準確"),
            ("coachability", "面對新系統／上司指出做法差異時，態度開放願跟 SOP"),
        ],
        "script": [
            (
                "0:00 – 1:00",
                "Q1 離職真相 × 上份工最大壓力",
                "「請逐一講下最近兩份工做咗幾耐、真正點解離開，以及上一位上司最嚴格或者曾經提點過你邊一樣嘢？」",
                "拆穿美化離職原因；留意是否抱怨前上司／同事或無法講出真實磨擦點。",
            ),
            (
                "1:00 – 2:00",
                "Q2 實戰流程還原（無稿測試）",
                "「假設月底要幫 60 個前線同事計糧同交 eMPF，請由頭到尾講一次你由收集更表到核數出糧會點排先後同點防錯。」",
                "真做過計糧的人會自然講出核對打卡、假期、新入職 60 日、覆核總數；只做過支援的會非常含糊。",
            ),
            (
                "2:00 – 3:00",
                "Q3 失誤當責壓力測試 (Accountability)",
                "「講一次你喺人事、合約或者數字上真係計錯／做漏嘢嘅真實經歷——當時點發現、你點同上司同同事處理？」",
                "高誠信者會坦承具體失誤及補救；答『我從來冇計錯過』屬高危防禦訊號。",
            ),
            (
                "3:00 – 4:00",
                "Q4 勞工法例 × 情緒降溫實戰",
                "「如果前線同事突然質疑自己糧單扣錯錢、語氣好激動，同時你發現其實係店長漏填更表，你當刻第一步至第三步會點做？」",
                "測試保密界線、對事不對人、查核證據及對內溝通分寸。",
            ),
            (
                "4:00 – 5:00",
                "Q5 推薦人真理測試 (TORC) × 反問",
                "「如果我今晚打俾你上一位上司做 Reference Check，你覺得佢會話你最大嘅 1 個弱點係咩？另外你對呢個位有咩想問我哋？」",
                "TORC 壓力下最易露出真實自我認知；真心求職者會反問團隊結構、工具與預期。",
            ),
        ],
    },
    "graphic_designer": {
        "label": "Graphic Designer（平面設計）",
        "default_jd": (
            "負責烘焙品牌全線視覺設計：產品包裝、門市海報／餐牌／燈箱、社交媒體（IG/FB/小紅書）視覺、"
            "節日禮盒及推廣活動物料。要求具商業審美與排版功力、熟悉印刷完稿（CMYK/出血/刀模）、"
            "高效率交付及願意按商業目標迭代修改。"
        ),
        "must_haves": (
            "1. 作品集展示真實商業品味、字體排版、色彩及品牌一致性（非純學生作業）\n"
            "2. 熟練 Adobe Illustrator / Photoshop / InDesign（懂短片剪輯或 AI 輔助加分）\n"
            "3. 熟悉實體印刷及包裝完稿規範（出血、專色、刀模、材質）\n"
            "4. 具快節奏零售／餐飲／電商出圖節奏與準時交付紀錄\n"
            "5. 低自我中心（Low Ego），接受商業修改意見而不抗拒"
        ),
        "rubric_focus": (
            "Critically evaluate visual portfolio quality (if images/PDF/links attached: typography, hierarchy, "
            "F&B/retail commercial appeal, packaging craft), print-production readiness, turnaround speed, "
            "and coachability under commercial feedback (low ego)."
        ),
        "checklist": [
            ("honest_leaving", "離職原因清晰誠實，能客觀談論過往團隊協作"),
            ("ownership_clarity", "能清楚分清作品集中邊部分係自己獨立完成、邊部分係團隊／模板"),
            ("print_and_craft", "對印刷完稿（出血/CMYK/刀模）及品牌規範講解具體準確"),
            ("feedback_ego", "面對老闆／市場部大幅改稿要求時態度務實，無藝術家脾氣"),
            ("speed_process", "能具體描述緊迫 Deadline 下點排優先次序與交付標準"),
        ],
        "script": [
            (
                "0:00 – 1:00",
                "Q1 作品真實歸屬 × 離職原因",
                "「你作品集入面邊一個項目最代表你自己？入面嘅概念、排版、影相、完稿邊幾部分係你 100% 親手做？另外上一份工真正點解離開？」",
                "即時分清『真主導』定『掛名參與』，並驗證過往工作穩定度。",
            ),
            (
                "1:00 – 2:00",
                "Q2 商業改稿 × 低自我中心測試 (Ego / Coachability)",
                "「講一次你花咗好多心機設計嘅作品，但老闆或客睇完要求大改甚至推翻你覺得靚嘅方向——你當時點反應、最後點收科？」",
                "平面設計最大伏位係『唔肯聽商業意見』；高質設計師能平衡美感與商業目標。",
            ),
            (
                "2:00 – 3:00",
                "Q3 印刷／交付失誤復盤 (Accountability)",
                "「有冇試過出街海報或包裝印出嚟發現錯字、偏色或者刀模錯位？當時點補救，之後加咗咩 Checklist？」",
                "驗證真實商業印刷經驗與細心度，以及犯錯後的當責態度。",
            ),
            (
                "3:00 – 4:00",
                "Q4 快節奏多任務排序",
                "「假設聽日要出新麵包節日推廣：同時要交門市海報、IG Post 同包裝貼紙，但產品相下晝 3 點先影好，你會點安排時間？」",
                "測試真實落地效率、提前準備版型思維，而非等齊料先開工。",
            ),
            (
                "4:00 – 5:00",
                "Q5 推薦人真理測試 (TORC) × 品牌觀察",
                "「如果問你上一位上司，佢會話你喺速度、細心度定溝通上最需要改善？另外你有冇睇過我哋品牌，覺得視覺上邊度可以做得更好？」",
                "檢驗誠實度＋有否做功課（沒看過公司品牌就直接來面試屬明顯扣分）。",
            ),
        ],
    },
    "customer_service": {
        "label": "Customer Service（客戶服務）",
        "default_jd": (
            "負責處理客人 WhatsApp / 電話 / 社交媒體查詢、預訂蛋糕及節日禮盒跟單、門市協調及客訴處理。"
            "要求中英文書寫禮貌清晰、反應敏捷、情緒穩定、高同理心且嚴格遵守訂單及退款流程。"
        ),
        "must_haves": (
            "1. 廣東話及書面中文自然禮貌，具基本英文書寫及溝通能力\n"
            "2. 具處理客訴、高壓對話降溫（De-escalation）及同理心經驗\n"
            "3. 細心處理訂單細節（日期、分店、忌口、款項核對），零粗心錯單\n"
            "4. 懂得跨部門與門市／工場協調解決問題\n"
            "5. 情緒穩定、抗壓能力強、不與客人爭辯"
        ),
        "rubric_focus": (
            "Evaluate written clarity and warmth, de-escalation under angry customer stress, "
            "order/booking accuracy, multi-channel responsiveness (WhatsApp/IG/phone), and emotional resilience."
        ),
        "checklist": [
            ("honest_leaving", "離職原因合理誠實，對過往工作無強烈怨氣"),
            ("deescalation", "面對無禮／憤怒客人時懂得先安撫情緒再按規矩解決，不硬碰硬"),
            ("order_accuracy", "有清晰覆核訂單細節（日期/分店/款項）防錯習慣"),
            ("accountability", "能坦承一次曾處理失當的客訴或落錯單經歷及補救"),
            ("communication", "語氣親切有禮、表達精準無冗長混亂"),
        ],
        "script": [
            (
                "0:00 – 1:00",
                "Q1 高壓客服穩定度 × 離職真相",
                "「之前做 CS 每日大約處理幾多條查詢或電話？最近兩份工做咗幾耐、真正點解離開？」",
                "核實真實工作量耐受力及是否因抗壓不足頻繁跳槽。",
            ),
            (
                "1:00 – 2:00",
                "Q2 棘手客訴實戰 (STAR)",
                "「講一次你遇過最激動、甚至鬧人或者威脅上網投訴嘅客人——當時發生咩事、你第一句講咗咩、最後點解決？」",
                "聽出真實 EQ 與降溫技巧（先同理、核實事實、給選項），而非『推俾上司』或怪客人。",
            ),
            (
                "2:00 – 3:00",
                "Q3 錯單／漏跟進當責測試",
                "「講一次你曾經落錯單、記錯取貨分店或者覆慢咗客人嘅真實經歷——你當時點發現同點補鑊？」",
                "測試細心度與誠信；觀察是否推卸給系統或門市同事。",
            ),
            (
                "3:00 – 4:00",
                "Q4 即場情境題（零準備反應）",
                "「如果客人訂咗今日 5 點尖沙咀拎生日蛋糕，4 點半門市發現送錯去灣仔，客人好嬲，你由第 1 分鐘起會點處理？」",
                "檢驗跨店應變速度、主動聯絡、透明溝通與補救思維。",
            ),
            (
                "4:00 – 5:00",
                "Q5 推薦人真理測試 (TORC) × 反問",
                "「如果我打俾你上一位主管，佢會話你邊一方面最幫到手，邊一方面仲要多提點？你對我哋份工有咩問題？」",
                "檢驗自我覺察與真實求職誠意。",
            ),
        ],
    },
    "accountant": {
        "label": "Accountant（會計／財務）",
        "default_jd": (
            "負責多間門市及附屬公司日常入帳（AP/AR/銀行對帳）、月結報表、供應商付款核對、"
            "POS 營業額對數、薪金及開支入帳、配合核數師審計及報稅準備。"
            "要求會計基礎紮實、極高準確度、誠信可靠及熟練 Excel／會計軟件。"
        ),
        "must_haves": (
            "1. 具 LCC&I / HKICPA / ACCA 相關學歷或實際全盤／半盤會計經驗\n"
            "2. 熟習 AP/AR、銀行對帳（Bank Rec）、月結及審計配合\n"
            "3. 具零售／餐飲多店舖 POS 對數或存貨／成本核對經驗加分\n"
            "4. 熟練會計軟件（如 Xero / QuickBooks / MYOB / Flex）及 Excel 核對公式\n"
            "5. 嚴格遵守截數死線、高度誠信及極強查錯敏感度"
        ),
        "rubric_focus": (
            "Evaluate hands-on full-set/partial-set accounting depth (not just data entry), "
            "bank/POS reconciliation discipline, Excel/accounting software mastery, audit readiness, "
            "deadline reliability, and financial integrity."
        ),
        "checklist": [
            ("honest_leaving", "離職原因透明合理，工作穩定度良好"),
            ("reconciliation", "能具體講出處理銀行／POS 對數不符時的逐步查帳方法"),
            ("accountability", "坦承曾發現或犯過的入帳／截數失誤及事後內部監控改進"),
            ("deadline_ownership", "熟悉月結與核數時間表，能主動推進而非被動等催"),
            ("integrity_detail", "數字邏輯嚴謹、對異常單據及審批流程具高度警覺性"),
        ],
        "script": [
            (
                "0:00 – 1:00",
                "Q1 實戰範圍 × 離職原因",
                "「上一份工你係負責全盤定半盤？有幾多間公司／門市帳、用咩會計軟件，同埋真正點解離開？」",
                "釐清真實獨立處理能力（Full-set vs 純入單）及離職真實原因。",
            ),
            (
                "1:00 – 2:00",
                "Q2 對數查錯流程還原 (無稿測試)",
                "「假設月尾做 Bank Rec 或者門市 POS 營業額對數，發現現金／八達通／信用卡差咗 $1,850，你會由邊步查起、點搵到原因？」",
                "真會計會講出切點核對、未入帳支票/卡機結算時差、退款單、手續費及逐日比對。",
            ),
            (
                "2:00 – 3:00",
                "Q3 錯誤當責與內控思維 (Accountability)",
                "「講一次你曾經入錯帳、漏計 Accrual 或者差啲趕唔切月結／審計嘅經歷——當時點處理同點改進流程？」",
                "高質會計重視內控覆核與透明匯報，絕不隱瞞帳目差異。",
            ),
            (
                "3:00 – 4:00",
                "Q4 異常單據與誠信界線",
                "「如果發現有部門同事交嚟嘅報銷單據冇齊發票或者金額可疑，但對方催得好急要即日過數，你會點處理？」",
                "檢驗財務誠信、堅持審批原則同時保持專業溝通。",
            ),
            (
                "4:00 – 5:00",
                "Q5 推薦人真理測試 (TORC) × 反問",
                "「如果問你上一位會計主管或核數師，佢會點評價你嘅準確度同效率？佢最常提點你邊一樣嘢？你對我哋公司帳務有咩問題？」",
                "檢驗自我認知、誠信及對商業運作的實際興趣。",
            ),
        ],
    },
    "custom_office": {
        "label": "其他寫字樓職位（自訂 JD）",
        "default_jd": "",
        "must_haves": (
            "1. 與職位說明高度吻合的實戰工作經驗及可驗證成果\n"
            "2. 過往工作穩定度合理、能清楚交代轉工原因\n"
            "3. 高當責度（Accountability）、細心度及跨部門溝通能力\n"
            "4. 願意學習新流程及接受建設性意見（Coachability）"
        ),
        "rubric_focus": (
            "Score strictly against the provided custom Job Description and non-negotiables: "
            "verified achievements, role complexity, tenure stability, communication clarity, and red-flag safety."
        ),
        "checklist": [
            ("honest_leaving", "離職原因清晰誠實，無推卸責任"),
            ("concrete_examples", "回答能舉出具體情境、行動與可量化結果（STAR）"),
            ("accountability", "能坦承過往工作失誤並講出具體補救與學習"),
            ("role_fit", "核心專業能力與本職位要求直接吻合"),
            ("coachability", "溝通清晰、態度開放、具團隊協作與主動反問"),
        ],
        "script": [
            (
                "0:00 – 1:00",
                "Q1 離職真相 × 上份工最大挑戰",
                "「請講下最近兩份工做咗幾耐、真正點解離開，以及上一位上司對你最嚴格或者曾經提點過你邊樣嘢？」",
                "拆穿表面理由，驗證穩定度與自我認知。",
            ),
            (
                "1:00 – 2:00",
                "Q2 核心工作實戰還原 (STAR)",
                "「請揀一個你喺上一份工最親手主導、最複雜嘅項目或日常任務，由頭到尾講一次你實際點做、遇到咩阻滯同結果係點。」",
                "分辨真正落手執行者與只講大話／概念的人。",
            ),
            (
                "2:00 – 3:00",
                "Q3 失誤當責壓力測試 (Accountability)",
                "「講一次你喺工作上真係做錯決定或者出咗紕漏嘅真實經歷——當時點補救，之後有咩改變？」",
                "高誠信者敢承認小錯並展示改進；推卸責任或說從不出錯屬高危。",
            ),
            (
                "3:00 – 4:00",
                "Q4 協作與被糾正反應 (Coachability)",
                "「如果上司或合作部門對你交出嚟嘅成果提出大方向修改，甚至你原本唔係太認同，你實際會點處理？」",
                "檢驗低自我中心與跨部門協作成熟度。",
            ),
            (
                "4:00 – 5:00",
                "Q5 推薦人真理測試 (TORC) × 反問",
                "「如果我今晚打俾你上一位上司做 Reference Check，佢會話你邊 1 個弱點最需要留意？另外你對呢個位有咩想問？」",
                "TORC 壓力測試提升誠實度，並檢驗求職動機。",
            ),
        ],
    },
}


def template_for(role_key):
    return ROLE_TEMPLATES.get(role_key) or ROLE_TEMPLATES["custom_office"]


def combined_score(cv_score, interview_score):
    """Compute weighted combined score: CV alone prior to interview; 35% CV + 65% Interview after."""
    cv = _clamp_score(cv_score)
    iv = _clamp_score(interview_score)
    if iv is None:
        return cv
    if cv is None:
        return iv
    return int(round(COMBINED_CV_WEIGHT * cv + COMBINED_INTERVIEW_WEIGHT * iv))


def _clamp_score(value):
    if value is None or value == "":
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return max(0, min(100, int(round(num))))


SYSTEM_INSTRUCTION = """You are a senior Hong Kong I/O Psychology & Commercial HR Hiring Specialist evaluating office job candidates for a multi-shop Hong Kong bakery & F&B group.

MANDATORY SCIENTIFIC & LEGAL GUARDRAILS:
1. Evidence-Based I/O Psychology: Anchor every evaluation in Sackett et al. (Journal of Applied Psychology, 2022) and Schmidt & Hunter (Psychological Bulletin, 1998) — past verifiable job performance, concrete behavioral specificity (STAR), work-sample/portfolio quality, and integrity (TORC) far outweigh polished resume buzzwords or generic promises.
2. Hong Kong Equal Opportunities Commission (EOC) Compliance (SDO Cap. 480, DDO Cap. 487, FSDO Cap. 527, RDO Cap. 602): NEVER score, penalize, or comment negatively based on age, gender, marital status, pregnancy, family status, race, nationality, or disability. Evaluate STRICTLY on job-relevant skills, verifiable track record, work/portfolio quality, reliability, and behavioral evidence.
3. Hong Kong PDPO (Cap. 486): Do not echo sensitive ID numbers (HKID/passport/full home address) in your JSON summary.
4. Language & Tone: Write crisp, candid Hong Kong Traditional Chinese (with exact English technical/HR/legal terms where natural). Never fabricate citations or DOIs. Return ONLY valid JSON matching the requested schema."""


def build_cv_prompt(job, *, candidate_name="", resume_text="", notes="", has_video=False, youtube_url="", attachment_names=()):
    tpl = template_for(job.get("role_key"))
    files_desc = ", ".join(attachment_names) if attachment_names else "None"
    video_note = (
        f"YES — YouTube video ({youtube_url}) attached. Watch and listen carefully for spoken clarity, authenticity vs reading a script, and professionalism."
        if youtube_url
        else ("YES — Video file attached. Watch and listen carefully." if has_video else "None")
    )
    cap = job.get("salary_max")
    budget_parts = []
    if job.get("salary_range"):
        budget_parts.append(str(job["salary_range"]))
    if cap:
        budget_parts.append(f"HARD MONTHLY MAX CAP: HK${int(cap):,}/month")
    budget_line = " | ".join(budget_parts) if budget_parts else "(Not specified)"

    return f"""[STAGE 1: HONG KONG SME OFFICE RESUME / PORTFOLIO SCREENING — JOBSDB SHORTLISTING]
- Job Title: {job.get('title') or tpl['label']}
- Role Category: {tpl['label']}
- Salary Budget: {budget_line}
- Team Context: Lean Hong Kong SME office — this is a HANDS-ON SOLO POST where the hire must execute end-to-end independently (not a narrow big-corporate silo or pure delegation role).
- Job Description:
{job.get('jd') or tpl['default_jd'] or '(Not specified)'}
- Required Must-Haves / Non-Negotiables:
{job.get('must_haves') or tpl['must_haves']}
- Role Evaluation Focus: {tpl['rubric_focus']}
- Candidate Name Provided: {candidate_name or '(Extract from resume/attachments if visible)'}
- Attached Files: {files_desc}
- Video / Portfolio Link Attached: {video_note}
- Recruiter's Extra Notes / Expected Salary / Notice Period: {notes or 'None'}
- Resume / Application Text:
{resume_text or '(Read directly from the attached PDF/image/portfolio files!)'}

INSTRUCTIONS:
1. Carefully read ALL attached PDFs, images, portfolio samples, videos, AND text above. Extract verifiable employment dates, tenure, software/tools, expected monthly salary in HKD, availability/notice period, and portfolio craft (if Graphic Designer).
2. Evaluate 4 critical Hong Kong SME JobsDB triage signals explicitly:
   - **Salary Budget Fit**: Extract `expectedSalaryMonthlyHkd` as an integer monthly HKD figure (if a range like 20K-24K is given, use the lower bound; if annual, divide by 12; if not stated, use `null`). Compare against the job's hard monthly max cap if set (`in_budget` / `over_budget` / `unknown`). If clearly over budget, call it out as a red flag!
   - **HK Right to Work (`hkWorkEligibility`)**: Check whether the CV indicates HK Permanent Resident / HKID / locally based with HK work history (`local`), overseas applicant or explicitly needing work visa/IANG sponsorship (`visa_needed`), or not stated (`unknown`).
   - **Solo-Post Hands-On Readiness (`soloHandsOnFit`)**: Assess whether the candidate shows practical can-do, end-to-end hands-on ownership suitable for a solo SME office post (`strong`), mixed (`mixed`), or only narrow big-corp/manager-only background unlikely to roll up their sleeves (`weak`).
   - **CV Sanity Check (`cvSanityFlag`)**: Assess whether the CV looks normal, coherent, and relevant (`normal`), has minor issues like formatting mess or unexplained short gap (`minor_issues`), or looks suspicious/spammy/irrelevant mass-apply/frequent 3-month hopping (`suspicious`).
3. Score strictly on job-relevant merit (0–100) across 5 objective dimensions, obeying HK EOC anti-discrimination rules.
4. Generate 5 sharp, non-yes/no STAR behavioral questions tailored specifically to probe THIS candidate's exact claims, gaps, or portfolio pieces during their 1st interview, plus 3 TORC reference-check questions.
5. Return ONLY valid JSON matching this exact schema:
{{
  "candidateName": "string (extracted or provided name)",
  "overallScore": 0,
  "verdictBadge": "強烈推薦面試 | 值得約見核實 | 謹慎觀望 | 建議略過",
  "oneLineVerdict": "string (1 crisp evidence-based sentence explaining why to shortlist or pass for 1st interview)",
  "expectedSalaryMonthlyHkd": null,
  "salaryFit": "in_budget | over_budget | unknown",
  "hkWorkEligibility": "local | visa_needed | unknown",
  "hkWorkNote": "string (short note, e.g. 本地工作紀錄 / 需申請工作簽證 / 履歷未列明)",
  "noticePeriod": "string (e.g. 即時 / 1 個月 / 未列明)",
  "soloHandsOnFit": "strong | mixed | weak",
  "soloHandsOnNote": "string (1 concise sentence on hands-on solo-post readiness)",
  "cvSanityFlag": "normal | minor_issues | suspicious",
  "cvSanityNote": "string (1 concise sentence on CV coherence/normality)",
  "scores": {{
    "roleSkillFit": 0,
    "stabilityAndTrackRecord": 0,
    "executionComplexity": 0,
    "communicationAndPresentation": 0,
    "redFlagSafety": 0
  }},
  "extractedProfile": {{
    "experienceYears": "string",
    "currentOrLastRole": "string",
    "longestTenure": "string",
    "keyToolsAndSkills": "string",
    "expectedSalaryAndNotice": "string (or 未列明)",
    "portfolioOrWorkHighlights": "string"
  }},
  "greenFlags": ["string"],
  "redFlags": [
    {{ "flag": "string", "severity": "high | medium | low", "whyItMatters": "string" }}
  ],
  "customInterviewQuestions": [
    {{ "question": "string (targeted STAR behavioral question for 1st interview)", "whatToListenFor": "string (concrete high-performer vs red-flag answer rubric)" }}
  ],
  "referenceCheckQuestions": ["string (3 sharp TORC questions tailored to this candidate)"],
  "finalAdvice": "string (clear next-step recommendation for 1st interview)",
  "citations": ["string (real I/O psychology or HK statutory benchmarks used, with Tier 1/2 tag)"]
}}""".strip()


def build_debrief_prompt(
    job,
    *,
    candidate_name,
    prior_cv=None,
    behavioral_checks=None,
    interview_notes="",
    reference_notes="",
    has_audio=False,
    has_video=False,
    youtube_url="",
):
    tpl = template_for(job.get("role_key"))
    prior_score = f"{prior_cv.get('overallScore')}/100" if isinstance(prior_cv, dict) and prior_cv.get("overallScore") is not None else "No prior CV score"
    prior_snapshot = (
        json.dumps(
            {
                "overallScore": prior_cv.get("overallScore"),
                "oneLineVerdict": prior_cv.get("oneLineVerdict"),
                "extractedProfile": prior_cv.get("extractedProfile"),
                "greenFlags": prior_cv.get("greenFlags"),
                "redFlags": prior_cv.get("redFlags"),
            },
            ensure_ascii=False,
        )
        if isinstance(prior_cv, dict)
        else "No prior CV uploaded — evaluate directly from interview evidence."
    )
    media_status = (
        f"YES — YouTube video ({youtube_url}) attached! Watch and listen carefully for communication clarity, authenticity vs rehearsed script, hesitations, and exact quotes."
        if youtube_url
        else (
            "YES — Interview video file attached! Watch and listen carefully for communication clarity, hesitations, defensive vs coachable tone, and exact quotes."
            if has_video
            else (
                "YES — Interview audio recording attached! Listen carefully to spoken clarity, hesitations before sensitive questions, defensive vs coachable tone, and pull 2–4 exact key quotes/moments."
                if has_audio
                else "NO (structured notes & checklist only — do NOT penalize the candidate for missing audio; analyze strictly from the interviewer's notes and checklist)."
            )
        )
    )
    return f"""[STAGE 2: POST-INTERVIEW EVIDENCE-BASED TRUTH DEBRIEF & SCORING]
- Job Title: {job.get('title') or tpl['label']} ({tpl['label']})
- Role Must-Haves:
{job.get('must_haves') or tpl['must_haves']}
- Candidate: {candidate_name}
- Prior Stage 1 CV Score & Snapshot: {prior_score} | {prior_snapshot}
- Objective 5-Point Behavioral Checklist Ticked by Interviewer: {json.dumps(behavioral_checks or {}, ensure_ascii=False)}
- Interviewer's Notes (What Candidate Actually Answered / Disclosed):
{interview_notes or '(See attached interview audio/video recording!)'}
- Reference Check Notes (if any):
{reference_notes or 'Not completed yet'}
- Audio / Video Attached: {media_status}

INSTRUCTIONS:
1. Apply Structured Behavioral Interview Science (Sackett et al., JAP 2022; Schmidt & Hunter 1998; Levashina et al., Personnel Psychology 2014; Brad Smart TORC): Ignore generic promises and grade strictly on observable behavioral evidence:
   - Specificity (concrete steps, metrics, tools vs vague buzzwords)
   - Accountability (owns mistakes & improvements vs blaming former boss/team or claiming "never make mistakes")
   - Role & Domain Competence (real hands-on depth matching the JD)
   - Coachability & Ego (responds constructively to feedback/correction and asks thoughtful questions)
2. Cross-examine Stage 1 CV claims against actual Stage 2 interview reality — explicitly highlight any contradictions, inflated CV claims, or pleasant surprises!
3. Obey HK EOC anti-discrimination rules strictly (zero scoring on protected attributes).
4. Return ONLY valid JSON matching this exact schema:
{{
  "postInterviewScore": 0,
  "scoreDeltaNote": "string (e.g. CV 80 → 面試 62，下調 -18 分：實操細節偏空泛)",
  "verdictBadge": "強烈建議錄用 | 值得複試／核實推薦人 | 風險偏高・謹慎觀望 | 明確建議淘汰",
  "hireRecommendation": "HIRE | VERIFY | CAUTION | WALK_AWAY",
  "interviewPerformanceMetrics": {{
    "specificityScore": 0,
    "accountabilityScore": 0,
    "roleCompetenceScore": 0,
    "coachabilityScore": 0
  }},
  "executiveSummary": "string (candid 2-3 sentence evidence-based hiring verdict)",
  "cvVsRealityFindings": [
    {{ "topic": "string", "cvClaimOrExpectation": "string", "interviewReality": "string", "assessment": "verified | contradiction | new_red_flag | positive_surprise" }}
  ],
  "leavingReasonsAudit": [
    {{ "employerOrPeriod": "string", "statedReason": "string", "behavioralInterpretation": "string", "riskLevel": "high | medium | low" }}
  ],
  "audioAndCommunicationAnalysis": {{
    "analyzedAudio": {"true" if (has_audio or has_video) else "false"},
    "communicationClarity": "string",
    "toneAndHesitationSignals": "string",
    "coachabilityRead": "string",
    "keyQuotesOrMoments": ["string"]
  }},
  "nextStepAction": "string (exact concrete next step: e.g. 發 Offer / 安排實操測試 / 致電前上司核實 / 禮貌婉拒)",
  "citations": ["string (exact I/O psychology or HK statutory references used, with Tier 1/2 tag)"]
}}""".strip()
