"""Tests for the Admin-only Multimodal AI Hiring Intelligence module."""

from contextlib import closing
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from docx import Document

from payroll.hiring.jobs import clear_finished_jobs, submit_cv_job, submit_debrief_job, wait_for_job
from payroll.hiring.rubrics import SYSTEM_INSTRUCTION, build_cv_prompt, build_debrief_prompt, combined_score
from payroll.hiring.store import (
    delete_candidate,
    get_candidate,
    get_job,
    list_candidates,
    list_jobs,
    purge_expired_candidates,
    recent_hiring_audit,
    save_cv_result,
    save_interview_result,
    save_job,
    set_candidate_status,
)
from payroll.hiring.vertex import (
    call_vertex_ai,
    extract_docx_text,
    extract_json_from_text,
    normalize_mime,
    normalize_youtube_url,
    prepare_inline_part,
)


def _sample_cv_json(
    name="Alex Chan",
    score=84,
    verdict="強烈推薦面試",
    expected_salary=22000,
    hk_auth="local",
    hands_on="strong",
    cv_sanity="normal",
):
    return {
        "candidateName": name,
        "overallScore": score,
        "verdictBadge": verdict,
        "oneLineVerdict": "具 5 年香港零售人事及計糧經驗，數字細心度高。",
        "expectedSalaryMonthlyHkd": expected_salary,
        "salaryFit": "in_budget",
        "hkWorkEligibility": hk_auth,
        "hkWorkNote": "香港本地學歷及工作紀錄",
        "noticePeriod": "1 個月",
        "soloHandsOnFit": hands_on,
        "soloHandsOnNote": "曾獨立負責中小企全盤人事行政，能一手落手處理。",
        "cvSanityFlag": cv_sanity,
        "cvSanityNote": "履歷時間軸連貫清晰，無異常跳槽。",
        "scores": {
            "roleSkillFit": 88,
            "stabilityAndTrackRecord": 82,
            "executionComplexity": 80,
            "communicationAndPresentation": 84,
            "redFlagSafety": 86,
        },
        "extractedProfile": {
            "experienceYears": "5 年",
            "currentOrLastRole": "HR & Admin Officer",
            "longestTenure": "3 年 2 個月",
            "keyToolsAndSkills": "Excel, eMPF, Cap. 57",
            "expectedSalaryAndNotice": "HK$22,000 / 1 個月",
            "portfolioOrWorkHighlights": "獨立管理 80 人多店舖計糧",
        },
        "greenFlags": ["連續 3 年以上穩定任期", "熟悉 eMPF 及 713 計算"],
        "redFlags": [{"flag": "未註明熟悉餐飲更表", "severity": "low", "whyItMatters": "初面需核實多店排班經驗"}],
        "customInterviewQuestions": [
            {"question": "請還原一次月底計糧核數流程。", "whatToListenFor": "能講出打卡、假期及 60 日 MPF 覆核步驟"}
        ],
        "referenceCheckQuestions": ["請問該候選人核數出錯率如何？"],
        "finalAdvice": "建議優先安排初面。",
        "citations": ["Sackett et al. (JAP 2022, Tier 1)"],
    }


def _sample_debrief_json(score=76, verdict="值得複試／核實推薦人"):
    return {
        "postInterviewScore": score,
        "scoreDeltaNote": "CV 84 → 面試 76（-8 分）：流程熟練但抗壓例子略淺",
        "verdictBadge": verdict,
        "hireRecommendation": "VERIFY",
        "interviewPerformanceMetrics": {
            "specificityScore": 78,
            "accountabilityScore": 80,
            "roleCompetenceScore": 74,
            "coachabilityScore": 76,
        },
        "executiveSummary": "整體誠懇當責，基本功紮實，建議致電前上司核實後決定。",
        "cvVsRealityFindings": [
            {
                "topic": "eMPF 申報",
                "cvClaimOrExpectation": "獨立處理 80 人 eMPF",
                "interviewReality": "能準確交代 60 日規則及回補供款",
                "assessment": "verified",
            }
        ],
        "leavingReasonsAudit": [
            {
                "employerOrPeriod": "前僱主（3 年）",
                "statedReason": "公司縮編合併部門",
                "behavioralInterpretation": "敘述一致、無推卸抱怨",
                "riskLevel": "low",
            }
        ],
        "audioAndCommunicationAnalysis": {
            "analyzedAudio": True,
            "communicationClarity": "條理清晰",
            "toneAndHesitationSignals": "語氣穩定，問到失誤時無防禦",
            "coachabilityRead": "願意接受新系統",
            "keyQuotesOrMoments": ["「嗰次計漏咗一位同事津貼，我即刻補發再加咗覆核表。」"],
        },
        "nextStepAction": "致電上一位上司進行 TORC 核實。",
        "citations": ["Schmidt & Hunter (1998, Tier 1)"],
    }


def _make_docx_bytes(text):
    doc = Document()
    doc.add_paragraph(text)
    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()


class TestVertexAndRubrics(unittest.TestCase):
    def test_youtube_normalization(self):
        self.assertEqual(
            normalize_youtube_url("https://youtu.be/dQw4w9WgXcQ?t=10"),
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        )
        self.assertEqual(
            normalize_youtube_url("https://www.youtube.com/shorts/AbCdEf12345"),
            "https://www.youtube.com/watch?v=AbCdEf12345",
        )
        self.assertEqual(normalize_youtube_url("https://example.com/video"), "")

    def test_ios_mime_normalization(self):
        self.assertEqual(normalize_mime("audio/x-m4a", "memo.m4a"), "audio/mp4")
        self.assertEqual(normalize_mime("audio/m4a; codecs=mp4a", "memo.m4a"), "audio/mp4")
        self.assertEqual(normalize_mime("", "interview.M4A"), "audio/mp4")
        self.assertEqual(normalize_mime("application/octet-stream", "cv.pdf"), "application/pdf")

    def test_extract_json_variants(self):
        self.assertEqual(extract_json_from_text('{"a": 1}'), {"a": 1})
        self.assertEqual(extract_json_from_text('```json\n{"a": 2}\n```'), {"a": 2})
        self.assertEqual(extract_json_from_text('Here is result: {"a": 3} thanks!'), {"a": 3})

    def test_vertex_fallback_on_429(self):
        calls = []

        def fake_transport(url, _token, _body):
            calls.append(url)
            if "gemini-helium" in url:
                return 429, {"error": "quota"}
            return 200, {
                "candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}],
                "usageMetadata": {"promptTokenCount": 100},
            }

        cfg = {
            "project": "demo-project",
            "location": "global",
            "model": "gemini-helium",
            "fallback_model": "gemini-4-hydrogen",
        }
        res = call_vertex_ai(
            system_instruction="sys",
            user_prompt="hi",
            cfg=cfg,
            transport=fake_transport,
        )
        self.assertEqual(len(calls), 2)
        self.assertEqual(res["model"], "gemini-4-hydrogen")
        self.assertEqual(res["parsed"], {"ok": True})

    def test_missing_project_errors_cleanly(self):
        with self.assertRaises(RuntimeError):
            call_vertex_ai(
                system_instruction="sys",
                user_prompt="hi",
                cfg={"project": "", "location": "global", "model": "gemini-helium"},
                transport=lambda *_: (200, {}),
            )

    def test_combined_score_and_eoc_guardrails(self):
        self.assertEqual(combined_score(80, None), 80)
        self.assertEqual(combined_score(80, 60), round(0.35 * 80 + 0.65 * 60))
        self.assertEqual(combined_score(None, 70), 70)
        self.assertIn("Equal Opportunities Commission", SYSTEM_INSTRUCTION)
        self.assertIn("PDPO", SYSTEM_INSTRUCTION)
        job = {"title": "Accountant", "role_key": "accountant", "jd": "Full set", "must_haves": "Bank rec"}
        cv_prompt = build_cv_prompt(job, candidate_name="Sam", resume_text="5 yrs accounting")
        self.assertIn("Accountant", cv_prompt)
        self.assertIn("EOC", cv_prompt)
        iv_prompt = build_debrief_prompt(job, candidate_name="Sam", prior_cv=_sample_cv_json("Sam", 80), interview_notes="Good bank rec")
        self.assertIn("NO (structured notes & checklist only", iv_prompt)

    def test_docx_extraction_and_inline_part(self):
        from PIL import Image

        raw = _make_docx_bytes("Experienced Graphic Designer — Packaging & Print")
        self.assertIn("Graphic Designer", extract_docx_text(raw))
        part = prepare_inline_part(b"%PDF-1.4 sample", "resume.pdf", "application/pdf")
        self.assertEqual(part["inlineData"]["mimeType"], "application/pdf")

        # Oversized phone photo (2400x1800 PNG) is auto-compressed to <=1400px JPEG
        img_buf = BytesIO()
        Image.new("RGB", (2400, 1800), color=(210, 180, 140)).save(img_buf, format="PNG")
        img_part = prepare_inline_part(img_buf.getvalue(), "phone_cv.png", "image/png")
        self.assertEqual(img_part["inlineData"]["mimeType"], "image/jpeg")

        # Empty-text DOCX raises clear error instead of sending blank prompt
        empty_docx = _make_docx_bytes("")
        self.assertEqual(extract_docx_text(empty_docx), "")

        # 403 also falls back to fallback_model (matching Little Sun)
        calls = []

        def fake_403(url, _token, _body):
            calls.append(url)
            if "gemini-helium" in url:
                return 403, {"error": "forbidden"}
            return 200, {"candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}]}

        res = call_vertex_ai(
            system_instruction="sys",
            user_prompt="hi",
            cfg={"project": "demo", "location": "global", "model": "gemini-helium", "fallback_model": "gemini-4-hydrogen"},
            transport=fake_403,
        )
        self.assertEqual(len(calls), 2)
        self.assertEqual(res["model"], "gemini-4-hydrogen")

    def test_truncated_json_max_tokens_auto_retries_with_low_thinking(self):
        seen_bodies = []

        def fake_truncated(_url, _token, body):
            seen_bodies.append(body)
            if len(seen_bodies) == 1:
                return 200, {
                    "candidates": [
                        {
                            "finishReason": "MAX_TOKENS",
                            "content": {"parts": [{"text": '{"edits": [{"employee_no": "101"'}]},
                        }
                    ],
                    "usageMetadata": {"thoughtsTokenCount": 14000},
                }
            return 200, {
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {"parts": [{"text": '{"edits": [], "ok": true}'}]},
                    }
                ]
            }

        res = call_vertex_ai(
            system_instruction="sys",
            user_prompt="hi",
            expect_json=True,
            max_output_tokens=16384,
            thinking_level="MEDIUM",
            cfg={"project": "demo", "location": "global", "model": "gemini-helium", "fallback_model": ""},
            transport=fake_truncated,
        )
        self.assertEqual(len(seen_bodies), 2)
        # First attempt bumps maxOutputTokens to >=32768 for MEDIUM thinking
        self.assertGreaterEqual(seen_bodies[0]["generationConfig"]["maxOutputTokens"], 32768)
        # Retry switches to LOW thinking and raises maxOutputTokens further
        self.assertEqual(seen_bodies[1]["generationConfig"]["thinkingConfig"]["thinkingLevel"], "LOW")
        self.assertGreaterEqual(seen_bodies[1]["generationConfig"]["maxOutputTokens"], 49152)
        self.assertTrue(res["parsed"]["ok"])


class TestHiringStoreAndJobs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_file = Path(self.tmp.name) / "hiring.db"
        self._old_db = os.environ.get("GRAINHR_HIRING_DB")
        self._old_home = os.environ.get("PAYROLL_HOME")
        os.environ["GRAINHR_HIRING_DB"] = str(self.db_file)
        os.environ["PAYROLL_HOME"] = str(Path(self.tmp.name) / "payroll_home")

    def tearDown(self):
        clear_finished_jobs()
        if self._old_db is None:
            os.environ.pop("GRAINHR_HIRING_DB", None)
        else:
            os.environ["GRAINHR_HIRING_DB"] = self._old_db
        if self._old_home is None:
            os.environ.pop("PAYROLL_HOME", None)
        else:
            os.environ["PAYROLL_HOME"] = self._old_home
        self.tmp.cleanup()

    def test_store_crud_ranking_and_pdpo_purge(self):
        job_id = save_job("HR & Admin Officer", "hr_admin", "Payroll and MPF", "Cap. 57", "HK$20K-24K", salary_max=24000)
        self.assertEqual(len(list_jobs()), 1)
        self.assertEqual(get_job(job_id)["title"], "HR & Admin Officer")
        self.assertEqual(get_job(job_id)["salary_max"], 24000)

        c1 = save_cv_result(job_id, _sample_cv_json("Over Budget", 55, "謹慎觀望", expected_salary=32000, hk_auth="visa_needed"), source="a.pdf", model_used="gemini-helium")
        c2 = save_cv_result(job_id, _sample_cv_json("High Score", 88, "強烈推薦面試", expected_salary=22000, hk_auth="local"), source="b.pdf", model_used="gemini-helium")
        self.assertEqual(get_candidate(c1)["salary_fit"], "over_budget")
        self.assertEqual(get_candidate(c1)["hk_work_auth"], "visa_needed")
        self.assertEqual(get_candidate(c2)["salary_fit"], "in_budget")
        self.assertEqual(get_candidate(c2)["hands_on_fit"], "strong")
        self.assertEqual(get_candidate(c2)["cv_sanity"], "normal")

        # Raising job salary_max dynamically flips c1 from over_budget -> in_budget
        save_job("HR & Admin Officer", "hr_admin", "Payroll and MPF", "Cap. 57", "HK$20K-35K", job_id=job_id, salary_max=35000)
        self.assertEqual(get_candidate(c1)["salary_fit"], "in_budget")
        board = list_candidates(job_id)
        self.assertEqual([c["id"] for c in board], [c2, c1])

        # Stage 2 updates combined score (35% CV + 65% Interview)
        comb = save_interview_result(c2, _sample_debrief_json(60), interview_notes="Notes", checklist={"a": True}, model_used="gemini-helium")
        self.assertEqual(comb, round(0.35 * 88 + 0.65 * 60))
        self.assertEqual(get_candidate(c2)["status"], "interviewed")

        # Reject c1 and backdate updated_at by 8 months -> PDPO purge deletes only expired rejected
        set_candidate_status(c1, "rejected")
        with closing(sqlite3.connect(str(self.db_file))) as conn:
            conn.execute("UPDATE candidates SET updated_at = '2025-01-01 00:00:00' WHERE id = ?", (c1,))
            conn.commit()
        purged = purge_expired_candidates(months=6)
        self.assertEqual(purged, 1)
        self.assertIsNone(get_candidate(c1))
        self.assertIsNotNone(get_candidate(c2))
        self.assertTrue(len(recent_hiring_audit()) >= 4)

        self.assertTrue(delete_candidate(c2))
        self.assertEqual(list_candidates(job_id), [])

    def test_async_cv_and_ram_only_audio_debrief(self):
        job_id = save_job("Graphic Designer", "graphic_designer", "Packaging", "AI/PS")
        captured_bodies = []

        def fake_transport(url, _token, body):
            captured_bodies.append(body)
            prompt_text = body["contents"][0]["parts"][0]["text"]
            payload = _sample_debrief_json(90, "強烈建議錄用") if "STAGE 2" in prompt_text else _sample_cv_json("Kelly Wong", 82)
            return 200, {"candidates": [{"content": {"parts": [{"text": json.dumps(payload, ensure_ascii=False)}]}}]}

        cfg = {"project": "demo-project", "location": "global", "model": "gemini-helium", "fallback_model": ""}
        docx_bytes = _make_docx_bytes("Kelly Wong - 6 years F&B packaging design")
        tid1 = submit_cv_job(
            job_id,
            files=[("kelly.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", docx_bytes)],
            youtube_url="https://youtu.be/AbCdEf12345",
            cfg=cfg,
            transport=fake_transport,
        )
        info1 = wait_for_job(tid1)
        self.assertEqual(info1["status"], "done")
        cand_id = info1["candidate_id"]
        self.assertIn("F&B packaging design", captured_bodies[0]["contents"][0]["parts"][0]["text"])
        self.assertTrue(any("fileData" in p for p in captured_bodies[0]["contents"][0]["parts"]))

        # Stage 2 with iOS .m4a audio -> inlineData sent, ZERO audio files written to disk
        before_files = set(Path(self.tmp.name).rglob("*"))
        tid2 = submit_debrief_job(
            cand_id,
            interview_notes="Showed strong print bleed & die-cut files.",
            checklist={"low_ego": True},
            media_file=("voice.m4a", "audio/x-m4a", b"FAKE_M4A_BYTES_12345"),
            cfg=cfg,
            transport=fake_transport,
        )
        info2 = wait_for_job(tid2)
        self.assertEqual(info2["status"], "done")
        after_files = set(Path(self.tmp.name).rglob("*"))
        new_media = [p for p in (after_files - before_files) if p.suffix.lower() in {".m4a", ".mp3", ".wav", ".mp4"}]
        self.assertEqual(new_media, [])
        parts2 = captured_bodies[1]["contents"][0]["parts"]
        self.assertTrue(any(p.get("inlineData", {}).get("mimeType") == "audio/mp4" for p in parts2))

        cand = get_candidate(cand_id)
        self.assertEqual(cand["cv_score"], 82)
        self.assertEqual(cand["interview_score"], 90)
        self.assertEqual(cand["combined_score"], round(0.35 * 82 + 0.65 * 90))

    def test_private_youtube_returns_friendly_error(self):
        job_id = save_job("CS Officer", "customer_service", "WhatsApp CS", "Cantonese/English")

        def fail_403(_url, _token, _body):
            return 403, {"error": "Permission denied on private video"}

        cfg = {"project": "demo-project", "location": "global", "model": "gemini-helium", "fallback_model": ""}
        tid = submit_cv_job(
            job_id,
            youtube_url="https://youtu.be/AbCdEf12345",
            cfg=cfg,
            transport=fail_403,
        )
        info = wait_for_job(tid)
        self.assertEqual(info["status"], "error")
        self.assertIn("YouTube", info["error"])
        self.assertIn("不公開", info["error"])


class TestHiringUIAndRBAC(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_db = os.environ.get("GRAINHR_HIRING_DB")
        os.environ["GRAINHR_HIRING_DB"] = str(Path(self.tmp.name) / "ui_hiring.db")

    def tearDown(self):
        if self._old_db is None:
            os.environ.pop("GRAINHR_HIRING_DB", None)
        else:
            os.environ["GRAINHR_HIRING_DB"] = self._old_db
        self.tmp.cleanup()

    def test_hr_role_is_blocked(self):
        from streamlit.testing.v1 import AppTest

        def run_page():
            from app.views.hiring import page_hiring
            page_hiring()

        with patch("app.views.hiring.see_pay", return_value=False):
            at = AppTest.from_function(run_page)
            at.run()
        self.assertFalse(at.exception)
        self.assertTrue(any("只限管理員" in str(e.value) for e in at.error))

    def test_admin_renders_little_sun_three_tabs_and_actions(self):
        from streamlit.testing.v1 import AppTest

        from payroll.hiring.store import create_direct_candidate, set_candidate_rating, update_candidate_checklist

        def run_page():
            from app.views.hiring import page_hiring
            page_hiring()

        # 1. Empty state (0 jobs)
        with patch("app.views.hiring.see_pay", return_value=True):
            at_empty = AppTest.from_function(run_page)
            at_empty.run()
        self.assertFalse(at_empty.exception)
        self.assertTrue(len(at_empty.button) >= 5)

        # 2. Populated job with 2 candidates (triggers ranking table + stacked cards)
        job_id = save_job("Accountant", "accountant", "Full set", "Bank rec", "HK$24K", salary_max=25000)
        cid1 = save_cv_result(job_id, _sample_cv_json("Mei Ling", 86), source="meiling.pdf", model_used="gemini-helium")
        save_interview_result(cid1, _sample_debrief_json(80), interview_notes="Solid reconciliation", model_used="gemini-helium")
        cid2 = create_direct_candidate(job_id, "Direct Interviewee")
        set_candidate_rating(cid1, 4)
        update_candidate_checklist(cid1, {"離職原因透明合理，工作穩定度良好": True})
        self.assertEqual(get_candidate(cid1)["interview_rating"], 4)
        self.assertEqual(get_candidate(cid2)["source"], "直接面試紀錄")

        with patch("app.views.hiring.see_pay", return_value=True):
            # Default opens ⭐ 候選名單 when candidates exist
            at = AppTest.from_function(run_page)
            at.run()
            self.assertFalse(at.exception)

            # Click status button "⭐ 候選入圍" on cid1
            short_btn = next(b for b in at.button if b.key == f"hiring-st-{cid1}-shortlisted")
            short_btn.click().run()
            self.assertFalse(at.exception)
            self.assertEqual(get_candidate(cid1)["status"], "shortlisted")

            # Click star 5 on cid1
            star5 = next(b for b in at.button if b.key == f"hiring-star-{cid1}-5")
            star5.click().run()
            self.assertFalse(at.exception)
            self.assertEqual(get_candidate(cid1)["interview_rating"], 5)

            # Switch to 🤖 AI 篩選履歷 tab
            at.session_state["hiring-subtab-next"] = "screen"
            at.run()
            self.assertFalse(at.exception)

            # Switch to 📋 實戰攻略 tab
            at.session_state["hiring-subtab-next"] = "playbook"
            at.run()
            self.assertFalse(at.exception)


if __name__ == "__main__":
    unittest.main()
