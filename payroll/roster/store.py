"""Local SQLite store for GrainHR Roster Scheduling (never stored on Google Drive).

Single source of truth per employee per calendar date:
- Prevents cross-shop double-booking across retail and production pools.
- Supports full-day cross-shop loans and mid-day split-shift transfers.
- Snapshots daily to PAYROLL_HOME/data/roster_db_backups/.
"""

import calendar
from contextlib import closing
from datetime import date, datetime, timedelta
import os
from pathlib import Path
import re
import sqlite3

from payroll.core.config import home
from payroll.core.settings import actor, locations

LEAVE_CODES = ("休假", "年假", "病假", "勞工假", "生日假", "無薪假", "病假 (AM)", "病假 (PM)")

DEFAULT_SHIFT_PRESETS = {
    "retail": (
        "07:45-17:15",
        "08:15-17:45",
        "08:45-18:15",
        "09:45-19:15",
        "11:30-21:00",
        "11:45-21:15",
        "12:00-21:45",
        "07:45-12:00",
        "12:00-17:45",
        "16:00-20:45",
    ),
    "production": (
        "05:30-15:00",
        "06:00-15:30",
        "07:00-16:30",
        "07:30-17:00",
        "08:00-17:00",
        "08:30-17:00",
        "07:00-11:30",
        "08:00-13:00",
    ),
    "office": (
        "09:00-18:00",
        "08:00-17:00",
        "09:00-13:00",
        "14:00-18:00",
    ),
}

_SHIFT_RE = re.compile(r"(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})")
_TIME_RE = re.compile(r"(\d{1,2}):(\d{2})")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS shifts (
    employee_no TEXT NOT NULL,
    work_date TEXT NOT NULL,
    roster_name TEXT NOT NULL DEFAULT '',
    pool TEXT NOT NULL DEFAULT '',
    home_shop TEXT NOT NULL DEFAULT '',
    shop_code TEXT NOT NULL DEFAULT '',
    shift_text TEXT NOT NULL DEFAULT '',
    split_shop TEXT NOT NULL DEFAULT '',
    split_end TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    updated_by TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (employee_no, work_date)
);

CREATE INDEX IF NOT EXISTS idx_shifts_date ON shifts(work_date);
CREATE INDEX IF NOT EXISTS idx_shifts_shop_date ON shifts(shop_code, work_date);
CREATE INDEX IF NOT EXISTS idx_shifts_pool_date ON shifts(pool, work_date);
"""


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def db_path():
    forced = os.environ.get("GRAINHR_ROSTER_DB", "").strip()
    if forced:
        return Path(forced)
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "GrainHR"
    else:
        base = Path.home() / ".local" / "share" / "grainhr"
    return base / "roster.db"


def _connect():
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path), timeout=20.0)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(_SCHEMA)
    return db


def snapshot_if_due():
    """Backup roster.db once per day to PAYROLL_HOME/data/roster_db_backups/ (keep 30 days)."""
    src = db_path()
    if not src.exists():
        return None
    try:
        dest_dir = home() / "data" / "roster_db_backups"
        dest_dir.mkdir(parents=True, exist_ok=True)
        stamp = date.today().strftime("%Y%m%d")
        target = dest_dir / f"roster_{stamp}.db"
        if target.exists():
            return target
        tmp = dest_dir / f"roster_{stamp}._new.db"
        with closing(sqlite3.connect(str(src), timeout=10.0)) as conn:
            with closing(sqlite3.connect(str(tmp))) as dst:
                conn.backup(dst)
        os.replace(tmp, target)
        cutoff = date.today() - timedelta(days=30)
        for item in dest_dir.glob("roster_*.db"):
            stem = item.stem.replace("roster_", "")
            if len(stem) == 8 and stem.isdigit():
                try:
                    if datetime.strptime(stem, "%Y%m%d").date() < cutoff:
                        item.unlink(missing_ok=True)
                except ValueError:
                    continue
        return target
    except Exception:
        return None


def pool_for_shop(shop_code):
    """Classify any configured location code into 'retail', 'production', or 'office'."""
    low = str(shop_code or "").strip().lower()
    if not low:
        return ""
    if "retail" in low or "shop" in low:
        return "retail"
    if "11f" in low or "office" in low or "admin" in low:
        return "office"
    return "production"


def pool_for_group(group_key):
    key = str(group_key or "").strip().lower()
    if key in {"bg_retail", "bg_pt"}:
        return "retail"
    if key == "admin":
        return "office"
    return "production"


def pool_for_staff(department, group_key, position="", employee_no=""):
    """Classify a staff member into 'retail', 'production', or 'office'.

    Department/position wins over broad PT groups so production part-timers
    (e.g. central kitchen / pastry PT) land in 'production', never 'retail'.
    """
    from payroll.core.settings import match_tokens

    dept = str(department or "").strip()
    dept_low = dept.lower()
    pos_low = str(position or "").strip().lower()
    grp = str(group_key or "").strip().lower()
    emp_up = str(employee_no or "").strip().upper()

    if "office" in dept_low or "administration" in dept_low or "11f" in dept_low or grp == "admin":
        return "office"
    if "retail" in dept_low or "shop" in dept_low:
        return "retail"
    if (
        "bread" in dept_low
        or "pastry" in dept_low
        or "kitchen" in dept_low
        or "production" in dept_low
        or "spk" in dept_low
        or "3f" in dept_low
        or any(tok and tok.lower() in dept_low for tok in match_tokens())
        or "baker" in pos_low
        or "生產" in pos_low
        or "麵包" in pos_low
        or "西餅" in pos_low
        or "甜點" in pos_low
    ):
        return "production"
    if grp == "bg_pt":
        return "retail" if emp_up.startswith("RPT") else "production"
    return pool_for_group(grp)


def pool_shops(pool):
    """Configured [(code, label)] locations belonging to the given pool."""
    out = []
    for label, code in locations():
        if not code:
            continue
        if pool_for_shop(code) == pool:
            out.append((code, label))
    return out


def is_leave_text(shift_text):
    text = str(shift_text or "").strip()
    if not text:
        return False
    return any(word in text for word in ("休假", "年假", "病假", "勞工假", "生日假", "無薪"))


def _to_mins(h, m):
    return int(h) * 60 + int(m)


def shift_hours(shift_text, split_end=""):
    """Scheduled shift duration in hours (supports mid-day split transfers)."""
    text = str(shift_text or "").strip()
    if not text or is_leave_text(text):
        return 0.0
    m = _SHIFT_RE.search(text)
    if not m:
        return 0.0
    start = _to_mins(m.group(1), m.group(2))
    end = _to_mins(m.group(3), m.group(4))
    if split_end:
        sm = _TIME_RE.search(str(split_end))
        if sm:
            end = _to_mins(sm.group(1), sm.group(2))
    if end <= start:
        end += 24 * 60
    return round((end - start) / 60.0, 2)


def month_weeks(year, month):
    """Return list of Monday-aligned 7-day weeks covering the month: [[date|None, ...], ...]."""
    first = date(int(year), int(month), 1)
    last_day = calendar.monthrange(int(year), int(month))[1]
    start_monday = first - timedelta(days=first.weekday())
    end_date = date(int(year), int(month), last_day)
    weeks = []
    cur = start_monday
    while cur <= end_date:
        week = []
        for offset in range(7):
            d = cur + timedelta(days=offset)
            week.append(d if d.month == int(month) else None)
        weeks.append(week)
        cur += timedelta(days=7)
    return weeks


def load_shifts(start_iso, end_iso, *, pool=None, shop_code=None):
    db = _connect()
    try:
        clauses = ["work_date >= ?", "work_date <= ?"]
        params = [str(start_iso), str(end_iso)]
        if pool:
            clauses.append("pool = ?")
            params.append(str(pool))
        if shop_code:
            clauses.append("(shop_code = ? OR split_shop = ?)")
            params.extend([str(shop_code), str(shop_code)])
        sql = f"SELECT * FROM shifts WHERE {' AND '.join(clauses)} ORDER BY work_date, employee_no"
        return [dict(r) for r in db.execute(sql, params).fetchall()]
    finally:
        db.close()


def load_month_shifts(year, month, *, pool=None):
    last_day = calendar.monthrange(int(year), int(month))[1]
    return load_shifts(f"{int(year):04d}-{int(month):02d}-01", f"{int(year):04d}-{int(month):02d}-{last_day:02d}", pool=pool)


def upsert_shift(
    employee_no,
    work_date,
    *,
    roster_name="",
    pool="",
    home_shop="",
    shop_code="",
    shift_text="",
    split_shop="",
    split_end="",
    note="",
    who="",
):
    bulk_upsert_shifts(
        [
            {
                "employee_no": employee_no,
                "work_date": work_date,
                "roster_name": roster_name,
                "pool": pool,
                "home_shop": home_shop,
                "shop_code": shop_code,
                "shift_text": shift_text,
                "split_shop": split_shop,
                "split_end": split_end,
                "note": note,
            }
        ],
        who=who,
    )


def bulk_upsert_shifts(entries, *, who=""):
    if not entries:
        return 0
    now = _now()
    user = who or actor() or "user"
    rows = []
    deletes = []
    for item in entries:
        emp = str(item.get("employee_no") or "").strip()
        wdate = str(item.get("work_date") or "").strip()[:10]
        if not emp or len(wdate) != 10:
            continue
        shift_text = str(item.get("shift_text") or "").strip()
        if not shift_text:
            deletes.append((emp, wdate))
            continue
        shop_code = str(item.get("shop_code") or "").strip()
        home_shop = str(item.get("home_shop") or shop_code).strip()
        pool = str(item.get("pool") or pool_for_shop(shop_code or home_shop)).strip()
        split_shop = str(item.get("split_shop") or "").strip()
        split_end = str(item.get("split_end") or "").strip()
        if is_leave_text(shift_text):
            split_shop = ""
            split_end = ""
            shop_code = home_shop or shop_code
        if split_shop == shop_code:
            split_shop = ""
            split_end = ""
        rows.append(
            (
                emp,
                wdate,
                str(item.get("roster_name") or "").strip(),
                pool,
                home_shop,
                shop_code,
                shift_text,
                split_shop,
                split_end,
                str(item.get("note") or "").strip(),
                now,
                user,
            )
        )

    db = _connect()
    try:
        if deletes:
            db.executemany("DELETE FROM shifts WHERE employee_no = ? AND work_date = ?", deletes)
        if rows:
            db.executemany(
                """
                INSERT INTO shifts(
                    employee_no, work_date, roster_name, pool, home_shop, shop_code,
                    shift_text, split_shop, split_end, note, updated_at, updated_by
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(employee_no, work_date) DO UPDATE SET
                    roster_name = excluded.roster_name,
                    pool = excluded.pool,
                    home_shop = excluded.home_shop,
                    shop_code = excluded.shop_code,
                    shift_text = excluded.shift_text,
                    split_shop = excluded.split_shop,
                    split_end = excluded.split_end,
                    note = excluded.note,
                    updated_at = excluded.updated_at,
                    updated_by = excluded.updated_by
                """,
                rows,
            )
        db.commit()
    finally:
        db.close()
    snapshot_if_due()
    return len(rows) + len(deletes)


def delete_shift(employee_no, work_date):
    db = _connect()
    try:
        db.execute("DELETE FROM shifts WHERE employee_no = ? AND work_date = ?", (str(employee_no), str(work_date)[:10]))
        db.commit()
    finally:
        db.close()


def copy_week(src_monday, dst_monday, *, pool=None, month_filter=None, overwrite=False, who=""):
    """Copy a 7-day Monday-to-Sunday block onto another week (only dates within month_filter if set)."""
    src_end = src_monday + timedelta(days=6)
    source = load_shifts(src_monday.isoformat(), src_end.isoformat(), pool=pool)
    if not source:
        return 0
    existing = {}
    if not overwrite:
        dst_end = dst_monday + timedelta(days=6)
        for row in load_shifts(dst_monday.isoformat(), dst_end.isoformat(), pool=pool):
            existing[(row["employee_no"], row["work_date"])] = True
    delta = dst_monday - src_monday
    to_write = []
    for row in source:
        orig_date = date.fromisoformat(row["work_date"])
        new_date = orig_date + delta
        if month_filter is not None and (new_date.year, new_date.month) != month_filter:
            continue
        if not overwrite and (row["employee_no"], new_date.isoformat()) in existing:
            continue
        item = dict(row)
        item["work_date"] = new_date.isoformat()
        to_write.append(item)
    return bulk_upsert_shifts(to_write, who=who)


def summarize_month_by_employee(shifts):
    """Return {employee_no: {hours, work_days, rest_days, leave_days, loan_days}}."""
    out = {}
    for row in shifts:
        emp = row["employee_no"]
        bucket = out.setdefault(emp, {"hours": 0.0, "work_days": 0, "rest_days": 0, "leave_days": 0, "loan_days": 0})
        txt = str(row.get("shift_text") or "").strip()
        if not txt:
            continue
        if is_leave_text(txt):
            if "休假" in txt:
                bucket["rest_days"] += 1
            else:
                bucket["leave_days"] += 1
        else:
            hrs = shift_hours(txt, row.get("split_end") or "")
            bucket["hours"] = round(bucket["hours"] + hrs, 2)
            bucket["work_days"] += 1
            if (row.get("home_shop") and row.get("shop_code") and row["shop_code"] != row["home_shop"]) or row.get("split_shop"):
                bucket["loan_days"] += 1
    return out
