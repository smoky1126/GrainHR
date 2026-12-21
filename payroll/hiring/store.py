"""Local SQLite store for AI Hiring Intelligence (never stored on Google Drive).

Raw audio/video is NEVER persisted here — only structured scores, JSON summaries,
job openings, and audit logs. Daily snapshot copies to data/hiring_db_backups/.
"""

from contextlib import closing
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import sqlite3

from payroll.core.config import home
from payroll.core.settings import actor
from payroll.hiring.rubrics import combined_score

STATUS_OPTIONS = (
    ("screened", "待約見"),
    ("invite", "邀請初面"),
    ("interviewed", "已面試"),
    ("shortlisted", "複試／候選"),
    ("offer", "擬錄用"),
    ("hired", "已入職"),
    ("rejected", "不合適"),
)
STATUS_LABELS = dict(STATUS_OPTIONS)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    role_key TEXT NOT NULL DEFAULT 'custom_office',
    jd TEXT NOT NULL DEFAULT '',
    must_haves TEXT NOT NULL DEFAULT '',
    salary_range TEXT NOT NULL DEFAULT '',
    salary_max INTEGER,
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    created_by TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS candidates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'screened',
    cv_score INTEGER,
    interview_score INTEGER,
    combined_score INTEGER,
    verdict TEXT NOT NULL DEFAULT '',
    expected_salary INTEGER,
    salary_fit TEXT NOT NULL DEFAULT '',
    hk_work_auth TEXT NOT NULL DEFAULT '',
    hands_on_fit TEXT NOT NULL DEFAULT '',
    cv_sanity TEXT NOT NULL DEFAULT '',
    notice_period TEXT NOT NULL DEFAULT '',
    interview_rating INTEGER NOT NULL DEFAULT 0,
    cv_json TEXT NOT NULL DEFAULT '',
    interview_json TEXT NOT NULL DEFAULT '',
    interview_notes TEXT NOT NULL DEFAULT '',
    reference_notes TEXT NOT NULL DEFAULT '',
    checklist_json TEXT NOT NULL DEFAULT '',
    model_used TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    updated_by TEXT NOT NULL DEFAULT '',
    FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS hiring_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    time TEXT NOT NULL,
    user TEXT NOT NULL,
    job_id INTEGER,
    candidate_id INTEGER,
    action TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_candidates_job ON candidates(job_id, combined_score DESC);
CREATE INDEX IF NOT EXISTS idx_hiring_audit_time ON hiring_audit(id DESC);
"""


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def db_path():
    forced = os.environ.get("GRAINHR_HIRING_DB", "").strip()
    if forced:
        return Path(forced)
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "GrainHR"
    else:
        base = Path.home() / ".local" / "share" / "grainhr"
    return base / "hiring.db"


def _ensure_migrations(db):
    job_cols = {r["name"] for r in db.execute("PRAGMA table_info(jobs)").fetchall()}
    if "salary_max" not in job_cols:
        db.execute("ALTER TABLE jobs ADD COLUMN salary_max INTEGER")
    cand_cols = {r["name"] for r in db.execute("PRAGMA table_info(candidates)").fetchall()}
    for col, ddl in (
        ("expected_salary", "INTEGER"),
        ("salary_fit", "TEXT NOT NULL DEFAULT ''"),
        ("hk_work_auth", "TEXT NOT NULL DEFAULT ''"),
        ("hands_on_fit", "TEXT NOT NULL DEFAULT ''"),
        ("cv_sanity", "TEXT NOT NULL DEFAULT ''"),
        ("notice_period", "TEXT NOT NULL DEFAULT ''"),
        ("interview_rating", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if col not in cand_cols:
            db.execute(f"ALTER TABLE candidates ADD COLUMN {col} {ddl}")


def _connect():
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path), timeout=20.0)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript(_SCHEMA)
    _ensure_migrations(db)
    return db


def _log(db, job_id, candidate_id, action, detail="", who=""):
    db.execute(
        "INSERT INTO hiring_audit(time, user, job_id, candidate_id, action, detail) VALUES(?, ?, ?, ?, ?, ?)",
        (_now(), who or actor() or "user", job_id, candidate_id, action, str(detail or "")[:400]),
    )


def snapshot_if_due():
    """Copy hiring.db once per day into PAYROLL_HOME/data/hiring_db_backups/ (keeps 30 days)."""
    src = db_path()
    if not src.exists():
        return None
    try:
        dest_dir = home() / "data" / "hiring_db_backups"
        dest_dir.mkdir(parents=True, exist_ok=True)
        stamp = date.today().strftime("%Y%m%d")
        target = dest_dir / f"hiring_{stamp}.db"
        if target.exists():
            return target
        tmp = dest_dir / f"hiring_{stamp}._new.db"
        with closing(sqlite3.connect(str(src), timeout=10.0)) as conn:
            with closing(sqlite3.connect(str(tmp))) as dst:
                conn.backup(dst)
        os.replace(tmp, target)
        cutoff = date.today() - timedelta(days=30)
        for item in dest_dir.glob("hiring_*.db"):
            stem = item.stem.replace("hiring_", "")
            if len(stem) == 8 and stem.isdigit():
                try:
                    if datetime.strptime(stem, "%Y%m%d").date() < cutoff:
                        item.unlink(missing_ok=True)
                except ValueError:
                    continue
        return target
    except Exception:
        return None


def list_jobs(include_closed=False):
    db = _connect()
    try:
        where = "" if include_closed else "WHERE j.status = 'open'"
        rows = db.execute(
            f"""
            SELECT j.*,
                   COUNT(c.id) AS candidate_count,
                   SUM(CASE WHEN c.interview_score IS NOT NULL THEN 1 ELSE 0 END) AS interviewed_count,
                   MAX(c.combined_score) AS top_score
            FROM jobs j
            LEFT JOIN candidates c ON c.job_id = j.id
            {where}
            GROUP BY j.id
            ORDER BY CASE WHEN j.status = 'open' THEN 0 ELSE 1 END, j.updated_at DESC
            """
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        db.close()


def get_job(job_id):
    db = _connect()
    try:
        row = db.execute("SELECT * FROM jobs WHERE id = ?", (int(job_id),)).fetchone()
        return dict(row) if row else None
    finally:
        db.close()


def _clean_int(value):
    if value is None or value == "":
        return None
    try:
        num = int(round(float(value)))
    except (TypeError, ValueError):
        return None
    return num if num > 0 else None


def save_job(title, role_key, jd, must_haves, salary_range="", job_id=None, status="open", salary_max=None):
    title = str(title or "").strip()
    if not title:
        raise ValueError("請輸入職位名稱。")
    cap = _clean_int(salary_max)
    now = _now()
    who = actor() or "user"
    db = _connect()
    try:
        if job_id is None:
            cur = db.execute(
                """
                INSERT INTO jobs(title, role_key, jd, must_haves, salary_range, salary_max, status, created_at, updated_at, created_by)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (title, role_key or "custom_office", jd or "", must_haves or "", salary_range or "", cap, status or "open", now, now, who),
            )
            new_id = int(cur.lastrowid)
            _log(db, new_id, None, "create_job", title)
            db.commit()
            return new_id
        db.execute(
            """
            UPDATE jobs
            SET title = ?, role_key = ?, jd = ?, must_haves = ?, salary_range = ?, salary_max = ?, status = ?, updated_at = ?
            WHERE id = ?
            """,
            (title, role_key or "custom_office", jd or "", must_haves or "", salary_range or "", cap, status or "open", now, int(job_id)),
        )
        # Re-evaluate salary_fit on existing candidates when job budget cap changes
        if cap is not None:
            db.execute(
                """
                UPDATE candidates
                SET salary_fit = CASE
                    WHEN expected_salary IS NULL THEN 'unknown'
                    WHEN expected_salary <= ? THEN 'in_budget'
                    ELSE 'over_budget'
                END
                WHERE job_id = ?
                """,
                (cap, int(job_id)),
            )
        _log(db, int(job_id), None, "update_job", f"{title} ({status})")
        db.commit()
        return int(job_id)
    finally:
        db.close()


def _parse_json(text):
    if not text:
        return None
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def _hydrate_candidate(row):
    item = dict(row)
    item["cv_data"] = _parse_json(item.get("cv_json"))
    item["interview_data"] = _parse_json(item.get("interview_json"))
    item["checklist"] = _parse_json(item.get("checklist_json")) or {}
    return item


def list_candidates(job_id):
    db = _connect()
    try:
        rows = db.execute(
            """
            SELECT * FROM candidates
            WHERE job_id = ?
            ORDER BY
                CASE WHEN status = 'rejected' THEN 1 ELSE 0 END,
                COALESCE(combined_score, cv_score, -1) DESC,
                updated_at DESC
            """,
            (int(job_id),),
        ).fetchall()
        return [_hydrate_candidate(r) for r in rows]
    finally:
        db.close()


def get_candidate(candidate_id):
    db = _connect()
    try:
        row = db.execute("SELECT * FROM candidates WHERE id = ?", (int(candidate_id),)).fetchone()
        return _hydrate_candidate(row) if row else None
    finally:
        db.close()


def _extract_triage_fields(cv_parsed, salary_max=None):
    data = cv_parsed or {}
    expected = _clean_int(data.get("expectedSalaryMonthlyHkd"))
    raw_fit = str(data.get("salaryFit") or "").strip().lower()
    if salary_max is not None and expected is not None:
        salary_fit = "in_budget" if expected <= salary_max else "over_budget"
    elif raw_fit in {"in_budget", "over_budget", "unknown"}:
        salary_fit = raw_fit
    else:
        salary_fit = "unknown"

    hk_auth = str(data.get("hkWorkEligibility") or "").strip().lower()
    if hk_auth not in {"local", "visa_needed", "unknown"}:
        hk_auth = "unknown"

    hands_on = str(data.get("soloHandsOnFit") or "").strip().lower()
    if hands_on not in {"strong", "mixed", "weak"}:
        hands_on = ""

    cv_sanity = str(data.get("cvSanityFlag") or "").strip().lower()
    if cv_sanity not in {"normal", "minor_issues", "suspicious"}:
        cv_sanity = ""

    notice = str(data.get("noticePeriod") or "").strip()[:40]
    return expected, salary_fit, hk_auth, hands_on, cv_sanity, notice


def save_cv_result(job_id, cv_parsed, *, source="", model_used="", candidate_id=None, who=""):
    name = str((cv_parsed or {}).get("candidateName") or "未命名候選人").strip()[:80]
    cv_score = cv_parsed.get("overallScore")
    try:
        cv_score = max(0, min(100, int(round(float(cv_score)))))
    except (TypeError, ValueError):
        cv_score = 0
    verdict = str((cv_parsed or {}).get("verdictBadge") or "").strip()
    now = _now()
    user = who or actor() or "user"
    payload = json.dumps(cv_parsed, ensure_ascii=False)

    db = _connect()
    try:
        job_row = db.execute("SELECT salary_max FROM jobs WHERE id = ?", (int(job_id),)).fetchone()
        cap = _clean_int(job_row["salary_max"]) if job_row else None
        expected, salary_fit, hk_auth, hands_on, cv_sanity, notice = _extract_triage_fields(cv_parsed, cap)

        if candidate_id is not None:
            existing = db.execute("SELECT interview_score, status FROM candidates WHERE id = ?", (int(candidate_id),)).fetchone()
            iv_score = existing["interview_score"] if existing else None
            comb = combined_score(cv_score, iv_score)
            db.execute(
                """
                UPDATE candidates
                SET name = ?, source = ?, cv_score = ?, combined_score = ?, verdict = ?,
                    expected_salary = ?, salary_fit = ?, hk_work_auth = ?, hands_on_fit = ?,
                    cv_sanity = ?, notice_period = ?,
                    cv_json = ?, model_used = ?, updated_at = ?, updated_by = ?
                WHERE id = ?
                """,
                (
                    name, source, cv_score, comb, verdict,
                    expected, salary_fit, hk_auth, hands_on, cv_sanity, notice,
                    payload, model_used, now, user, int(candidate_id),
                ),
            )
            _log(db, int(job_id), int(candidate_id), "cv_screen", f"{name} · CV {cv_score} ({verdict})", who=user)
            db.commit()
            return int(candidate_id)

        cur = db.execute(
            """
            INSERT INTO candidates(
                job_id, name, source, status, cv_score, interview_score, combined_score,
                verdict, expected_salary, salary_fit, hk_work_auth, hands_on_fit,
                cv_sanity, notice_period, cv_json, model_used, created_at, updated_at, updated_by
            ) VALUES(?, ?, ?, 'screened', ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(job_id), name, source, cv_score, cv_score,
                verdict, expected, salary_fit, hk_auth, hands_on,
                cv_sanity, notice, payload, model_used, now, now, user,
            ),
        )
        new_id = int(cur.lastrowid)
        _log(db, int(job_id), new_id, "cv_screen", f"{name} · CV {cv_score} ({verdict})", who=user)
        db.commit()
        return new_id
    finally:
        db.close()


def save_interview_result(
    candidate_id,
    interview_parsed,
    *,
    interview_notes="",
    reference_notes="",
    checklist=None,
    model_used="",
    who="",
):
    iv_score = (interview_parsed or {}).get("postInterviewScore")
    try:
        iv_score = max(0, min(100, int(round(float(iv_score)))))
    except (TypeError, ValueError):
        iv_score = 0
    verdict = str((interview_parsed or {}).get("verdictBadge") or "").strip()
    now = _now()
    user = who or actor() or "user"
    payload = json.dumps(interview_parsed, ensure_ascii=False)
    chk_json = json.dumps(checklist or {}, ensure_ascii=False)

    db = _connect()
    try:
        row = db.execute("SELECT job_id, name, cv_score, status FROM candidates WHERE id = ?", (int(candidate_id),)).fetchone()
        if not row:
            raise ValueError("找不到該候選人紀錄。")
        comb = combined_score(row["cv_score"], iv_score)
        new_status = row["status"]
        if new_status in {"screened", "invite"}:
            new_status = "interviewed"
        db.execute(
            """
            UPDATE candidates
            SET interview_score = ?, combined_score = ?, verdict = ?, status = ?,
                interview_json = ?, interview_notes = ?, reference_notes = ?,
                checklist_json = ?, model_used = ?, updated_at = ?, updated_by = ?
            WHERE id = ?
            """,
            (
                iv_score, comb, verdict, new_status,
                payload, interview_notes or "", reference_notes or "",
                chk_json, model_used, now, user, int(candidate_id),
            ),
        )
        _log(
            db, int(row["job_id"]), int(candidate_id), "interview_debrief",
            f"{row['name']} · 面試 {iv_score} / 綜合 {comb} ({verdict})",
            who=user,
        )
        db.commit()
        return comb
    finally:
        db.close()


def set_candidate_status(candidate_id, status):
    if status not in STATUS_LABELS:
        raise ValueError(f"無效狀態：{status}")
    db = _connect()
    try:
        row = db.execute("SELECT job_id, name, status FROM candidates WHERE id = ?", (int(candidate_id),)).fetchone()
        if not row:
            return
        if row["status"] == status:
            return
        db.execute(
            "UPDATE candidates SET status = ?, updated_at = ?, updated_by = ? WHERE id = ?",
            (status, _now(), actor() or "user", int(candidate_id)),
        )
        _log(
            db, int(row["job_id"]), int(candidate_id), "status",
            f"{row['name']}：{STATUS_LABELS.get(row['status'], row['status'])} → {STATUS_LABELS[status]}",
        )
        db.commit()
    finally:
        db.close()


def set_candidate_rating(candidate_id, rating):
    val = max(0, min(5, int(rating or 0)))
    db = _connect()
    try:
        db.execute(
            "UPDATE candidates SET interview_rating = ?, updated_at = ?, updated_by = ? WHERE id = ?",
            (val, _now(), actor() or "user", int(candidate_id)),
        )
        db.commit()
    finally:
        db.close()


def update_candidate_checklist(candidate_id, checklist):
    payload = json.dumps(checklist or {}, ensure_ascii=False)
    db = _connect()
    try:
        db.execute(
            "UPDATE candidates SET checklist_json = ?, updated_at = ?, updated_by = ? WHERE id = ?",
            (payload, _now(), actor() or "user", int(candidate_id)),
        )
        db.commit()
    finally:
        db.close()


def create_direct_candidate(job_id, name):
    """Create a candidate directly for Stage 2 interview debrief (without prior CV upload)."""
    clean_name = str(name or "").strip()[:80]
    if not clean_name:
        raise ValueError("請輸入候選人姓名。")
    now = _now()
    user = actor() or "user"
    db = _connect()
    try:
        cur = db.execute(
            """
            INSERT INTO candidates(
                job_id, name, source, status, cv_score, interview_score, combined_score,
                verdict, created_at, updated_at, updated_by
            ) VALUES(?, ?, '直接面試紀錄', 'invite', NULL, NULL, NULL, '', ?, ?, ?)
            """,
            (int(job_id), clean_name, now, now, user),
        )
        new_id = int(cur.lastrowid)
        _log(db, int(job_id), new_id, "create_direct", clean_name, who=user)
        db.commit()
        return new_id
    finally:
        db.close()


def delete_candidate(candidate_id):
    db = _connect()
    try:
        row = db.execute("SELECT job_id, name FROM candidates WHERE id = ?", (int(candidate_id),)).fetchone()
        if not row:
            return False
        db.execute("DELETE FROM candidates WHERE id = ?", (int(candidate_id),))
        _log(db, int(row["job_id"]), int(candidate_id), "delete_candidate", row["name"])
        db.commit()
        return True
    finally:
        db.close()


def purge_expired_candidates(months=6):
    """HK PDPO Cap. 486 retention purge: delete rejected candidates older than N months."""
    cutoff = (datetime.now() - timedelta(days=int(months) * 30)).strftime("%Y-%m-%d %H:%M:%S")
    db = _connect()
    try:
        rows = db.execute(
            "SELECT id, job_id, name FROM candidates WHERE status = 'rejected' AND updated_at < ?",
            (cutoff,),
        ).fetchall()
        if not rows:
            return 0
        ids = [(int(r["id"]),) for r in rows]
        db.executemany("DELETE FROM candidates WHERE id = ?", ids)
        _log(db, None, None, "pdpo_purge", f"清理 {len(rows)} 筆超過 {months} 個月之未錄用候選人資料")
        db.commit()
        return len(rows)
    finally:
        db.close()


def recent_hiring_audit(limit=100):
    db = _connect()
    try:
        rows = db.execute(
            "SELECT * FROM hiring_audit ORDER BY id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        db.close()
