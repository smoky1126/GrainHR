"""Background async job runner for Stage 1 CV screening (single & batch) and Stage 2 interview debrief.

Raw uploaded audio/video bytes stay strictly inside the worker closure in RAM and
are dropped immediately in `finally` — zero raw media persistence on disk.
"""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import threading
import time
import uuid

from payroll.core.settings import actor
from payroll.hiring.rubrics import SYSTEM_INSTRUCTION, build_cv_prompt, build_debrief_prompt
from payroll.hiring.store import get_candidate, get_job, save_cv_result, save_interview_result, snapshot_if_due
from payroll.hiring.vertex import (
    CV_ALLOWED_MIMES,
    MAX_DOC_BYTES,
    MAX_MEDIA_BYTES,
    MEDIA_ALLOWED_MIMES,
    call_vertex_ai,
    extract_docx_text,
    normalize_mime,
    normalize_youtube_url,
    prepare_inline_part,
)

_EXECUTOR = ThreadPoolExecutor(max_workers=3, thread_name_prefix="grainhr-hiring")
_LOCK = threading.Lock()
_JOBS = {}
_JOB_TTL_SECONDS = 1800


def _prune_locked():
    cutoff = time.time() - _JOB_TTL_SECONDS
    stale = [jid for jid, item in _JOBS.items() if item.get("status") != "running" and item.get("updated_at", 0) < cutoff]
    for jid in stale:
        _JOBS.pop(jid, None)


def _friendly_error(exc, has_youtube=False):
    msg = str(exc or "分析失敗，請稍後重試。")
    low = msg.lower()
    if has_youtube and any(code in low for code in ("http 400", "http 403", "http 404", "permission", "private", "not found")):
        return "YouTube 影片無法讀取：請確認影片已設為「公開」或「不公開（Unlisted）」，非私人影片。"
    return msg


def _record_job(job_id, kind, label, candidate_id=None):
    jid = uuid.uuid4().hex[:12]
    now = time.time()
    entry = {
        "id": jid,
        "job_id": int(job_id),
        "kind": kind,
        "label": str(label or "分析任務"),
        "status": "running",
        "candidate_id": candidate_id,
        "result": None,
        "error": "",
        "started_at": now,
        "updated_at": now,
    }
    with _LOCK:
        _prune_locked()
        _JOBS[jid] = entry
    return jid


def _finish_job(jid, *, status, candidate_id=None, result=None, error=""):
    with _LOCK:
        item = _JOBS.get(jid)
        if not item:
            return
        item["status"] = status
        if candidate_id is not None:
            item["candidate_id"] = candidate_id
        item["result"] = result
        item["error"] = str(error or "")
        item["updated_at"] = time.time()


def submit_cv_job(
    job_id,
    *,
    candidate_name="",
    resume_text="",
    notes="",
    youtube_url="",
    files=(),
    source="",
    candidate_id=None,
    cfg=None,
    transport=None,
):
    """Queue a Stage 1 CV/portfolio screening job (supports PDF, DOCX, JPG/PNG/WEBP, MP4, YouTube, text)."""
    job = get_job(job_id)
    if not job:
        raise ValueError("找不到該職位設定。")

    file_list = list(files or [])
    clean_yt = normalize_youtube_url(youtube_url)
    if youtube_url and not clean_yt:
        raise ValueError("YouTube 連結格式無效，請貼上標準 YouTube 網址（例如 https://youtu.be/... 或 watch?v=...）。")
    if not resume_text.strip() and not file_list and not clean_yt:
        raise ValueError("請上傳履歷檔案（PDF/DOCX/圖檔）、貼上文字或附上影片連結。")

    default_label = candidate_name.strip() or (file_list[0][0] if file_list else "履歷分析")
    task_id = _record_job(job_id, "cv", default_label, candidate_id=candidate_id)
    who = actor() or "user"

    def _worker():
        nonlocal file_list
        try:
            inline_parts = []
            docx_chunks = []
            attachment_names = []
            has_video = False

            for filename, mime_type, raw_bytes in file_list[:3]:
                attachment_names.append(filename)
                ext = Path(str(filename or "")).suffix.lower()
                if ext == ".txt" or str(mime_type or "").lower().startswith("text/plain"):
                    text_body = raw_bytes.decode("utf-8", errors="replace").strip()
                    if text_body:
                        docx_chunks.append(f"[TXT: {filename}]\n{text_body}")
                    continue
                if ext == ".docx" or "wordprocessingml" in str(mime_type or "").lower():
                    extracted = extract_docx_text(raw_bytes)
                    if not extracted:
                        raise ValueError(f"檔案 {filename} 沒有可讀取的文字（可能全為圖片），請轉存為 PDF 或截圖後再上傳。")
                    docx_chunks.append(f"[DOCX: {filename}]\n{extracted}")
                    continue
                mime = normalize_mime(mime_type, filename)
                if mime.startswith("video/"):
                    has_video = True
                inline_parts.append(
                    prepare_inline_part(
                        raw_bytes,
                        filename,
                        mime,
                        allowed_mimes=CV_ALLOWED_MIMES,
                        max_bytes=MAX_DOC_BYTES,
                    )
                )

            if clean_yt:
                has_video = True
                inline_parts.append({"fileData": {"mimeType": "video/mp4", "fileUri": clean_yt}})

            combined_text = "\n\n".join(part for part in [resume_text.strip(), *docx_chunks] if part).strip()
            prompt = build_cv_prompt(
                job,
                candidate_name=candidate_name.strip(),
                resume_text=combined_text,
                notes=notes.strip(),
                has_video=has_video,
                youtube_url=clean_yt,
                attachment_names=attachment_names,
            )

            # Drop raw uploaded bytes before awaiting network I/O
            file_list = []

            res = call_vertex_ai(
                system_instruction=SYSTEM_INSTRUCTION,
                user_prompt=prompt,
                inline_parts=inline_parts,
                expect_json=True,
                temperature=0.3,
                cfg=cfg,
                transport=transport,
            )
            inline_parts.clear()
            parsed = res["parsed"]
            if candidate_name.strip() and not parsed.get("candidateName"):
                parsed["candidateName"] = candidate_name.strip()
            src_label = source or (", ".join(attachment_names) if attachment_names else ("YouTube" if clean_yt else "文字輸入"))
            saved_id = save_cv_result(
                job_id,
                parsed,
                source=src_label,
                model_used=res["model"],
                candidate_id=candidate_id,
                who=who,
            )
            snapshot_if_due()
            _finish_job(
                task_id,
                status="done",
                candidate_id=saved_id,
                result={
                    "name": parsed.get("candidateName") or default_label,
                    "cv_score": parsed.get("overallScore"),
                    "verdict": parsed.get("verdictBadge") or "",
                    "model": res["model"],
                },
            )
        except Exception as exc:
            _finish_job(task_id, status="error", error=_friendly_error(exc, has_youtube=bool(clean_yt)))
        finally:
            file_list = []

    _EXECUTOR.submit(_worker)
    return task_id


def submit_debrief_job(
    candidate_id,
    *,
    interview_notes="",
    reference_notes="",
    checklist=None,
    youtube_url="",
    media_file=None,
    cfg=None,
    transport=None,
):
    """Queue a Stage 2 post-interview truth debrief job. Audio/video lives strictly in RAM."""
    cand = get_candidate(candidate_id)
    if not cand:
        raise ValueError("找不到該候選人紀錄。")
    job = get_job(cand["job_id"])
    if not job:
        raise ValueError("找不到對應的職位設定。")

    clean_yt = normalize_youtube_url(youtube_url)
    if youtube_url and not clean_yt:
        raise ValueError("YouTube 連結格式無效，請貼上標準 YouTube 網址。")
    checked_count = sum(1 for v in (checklist or {}).values() if v)
    if not interview_notes.strip() and not reference_notes.strip() and not media_file and not clean_yt and checked_count == 0:
        raise ValueError("請至少輸入面試筆記、勾選行為評核表，或附加錄音／影片。")

    task_id = _record_job(cand["job_id"], "debrief", f"{cand['name']}（面試分析）", candidate_id=int(candidate_id))
    who = actor() or "user"

    def _worker():
        nonlocal media_file
        try:
            inline_parts = []
            has_audio = False
            has_video = False

            if media_file is not None:
                filename, mime_type, raw_bytes = media_file
                mime = normalize_mime(mime_type, filename)
                if mime.startswith("video/"):
                    has_video = True
                else:
                    has_audio = True
                inline_parts.append(
                    prepare_inline_part(
                        raw_bytes,
                        filename,
                        mime,
                        allowed_mimes=MEDIA_ALLOWED_MIMES,
                        max_bytes=MAX_MEDIA_BYTES,
                    )
                )
            if clean_yt:
                has_video = True
                inline_parts.append({"fileData": {"mimeType": "video/mp4", "fileUri": clean_yt}})

            # Immediately drop raw audio/video reference before awaiting API call (RAM-only hygiene)
            media_file = None

            prompt = build_debrief_prompt(
                job,
                candidate_name=cand["name"],
                prior_cv=cand.get("cv_data"),
                behavioral_checks=checklist or {},
                interview_notes=interview_notes.strip(),
                reference_notes=reference_notes.strip(),
                has_audio=has_audio,
                has_video=has_video,
                youtube_url=clean_yt,
            )
            res = call_vertex_ai(
                system_instruction=SYSTEM_INSTRUCTION,
                user_prompt=prompt,
                inline_parts=inline_parts,
                expect_json=True,
                temperature=0.25,
                cfg=cfg,
                transport=transport,
            )
            inline_parts.clear()
            parsed = res["parsed"]
            comb = save_interview_result(
                candidate_id,
                parsed,
                interview_notes=interview_notes.strip(),
                reference_notes=reference_notes.strip(),
                checklist=checklist or {},
                model_used=res["model"],
                who=who,
            )
            snapshot_if_due()
            _finish_job(
                task_id,
                status="done",
                candidate_id=int(candidate_id),
                result={
                    "name": cand["name"],
                    "interview_score": parsed.get("postInterviewScore"),
                    "combined_score": comb,
                    "verdict": parsed.get("verdictBadge") or "",
                    "model": res["model"],
                },
            )
        except Exception as exc:
            _finish_job(task_id, status="error", error=_friendly_error(exc, has_youtube=bool(clean_yt)))
        finally:
            media_file = None

    _EXECUTOR.submit(_worker)
    return task_id


def get_job_status(task_id):
    with _LOCK:
        item = _JOBS.get(task_id)
        return dict(item) if item else None


def list_jobs_for_opening(job_id=None):
    with _LOCK:
        _prune_locked()
        items = list(_JOBS.values())
    if job_id is not None:
        items = [it for it in items if it.get("job_id") == int(job_id)]
    items.sort(key=lambda it: it.get("started_at", 0), reverse=True)
    return [dict(it) for it in items]


def has_running_jobs(job_id=None):
    return any(it.get("status") == "running" for it in list_jobs_for_opening(job_id))


def clear_finished_jobs(job_id=None):
    with _LOCK:
        to_remove = [
            jid
            for jid, it in _JOBS.items()
            if it.get("status") != "running" and (job_id is None or it.get("job_id") == int(job_id))
        ]
        for jid in to_remove:
            _JOBS.pop(jid, None)


def wait_for_job(task_id, timeout=10.0):
    """Test helper: wait until a submitted task finishes or times out."""
    deadline = time.time() + float(timeout)
    while time.time() < deadline:
        info = get_job_status(task_id)
        if not info or info["status"] != "running":
            return info
        time.sleep(0.02)
    return get_job_status(task_id)
