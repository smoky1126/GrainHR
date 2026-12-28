"""Local SQLite store for GrainHR Roster Scheduling (never stored on Google Drive).

Single source of truth per employee per calendar date:
- Prevents cross-shop double-booking across retail and production pools.
- Supports full-day cross-shop loans and mid-day split-shift transfers.
- Snapshots daily to PAYROLL_HOME/data/roster_db_backups/.
"""

import calendar
from contextlib import closing
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import re
import sqlite3

from payroll.core.config import HOUR_STANDARD, home
from payroll.core.settings import actor, locations, roster_avoid_pairs_config, roster_rules_config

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
        "06:30-16:00",
        "07:00-16:30",
        "07:30-17:00",
        "08:00-17:00",
        "08:30-17:00",
        "07:00-11:30",
        "07:30-13:00",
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

CREATE TABLE IF NOT EXISTS roster_rules (
    pool TEXT NOT NULL,
    shop_code TEXT NOT NULL,
    rules_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL DEFAULT '',
    updated_by TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (pool, shop_code)
);

CREATE TABLE IF NOT EXISTS ot_bank_adjustments (
    employee_no TEXT PRIMARY KEY,
    offset_hours REAL NOT NULL DEFAULT 0.0,
    note TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    updated_by TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS ot_baselines (
    employee_no TEXT PRIMARY KEY,
    as_of_date TEXT NOT NULL,
    balance_hours REAL NOT NULL DEFAULT 0.0,
    note TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    updated_by TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS ot_day_overrides (
    employee_no TEXT NOT NULL,
    work_date TEXT NOT NULL,
    delta_hours REAL NOT NULL DEFAULT 0.0,
    source_choice TEXT NOT NULL DEFAULT 'manual',
    reason TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    updated_by TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (employee_no, work_date)
);

CREATE TABLE IF NOT EXISTS roster_week_notes (
    week_start TEXT PRIMARY KEY,
    notes TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    updated_by TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS staff_default_shifts (
    shop_code TEXT NOT NULL,
    employee_no TEXT NOT NULL,
    default_shift TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    updated_by TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (shop_code, employee_no)
);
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


def _roster_watermark(path):
    """Return (max_updated_timestamp, 0, shift_row_count) for cross-machine roster coherence."""
    with closing(sqlite3.connect(str(path), timeout=10.0)) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "shifts" not in tables:
            return ("", 0, 0)
        max_ts = ""
        cnt = int(conn.execute("SELECT COUNT(*) FROM shifts").fetchone()[0] or 0)
        for tbl in ("shifts", "roster_rules", "ot_bank_adjustments", "ot_baselines", "ot_day_overrides", "roster_week_notes", "staff_default_shifts"):
            if tbl in tables:
                ts = conn.execute(f"SELECT COALESCE(MAX(updated_at), '') FROM {tbl}").fetchone()[0]
                if str(ts or "") > max_ts:
                    max_ts = str(ts)
        return (max_ts, 0, cnt)


def _connect():
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    from payroll.core.db_sync import pull_if_newer

    pull_if_newer(
        "roster",
        path,
        _roster_watermark,
        fallback_backup_dir=home() / "data" / "roster_db_backups",
        fallback_glob="roster_*.db",
        env_overrides=("GRAINHR_ROSTER_DB",),
    )
    db = sqlite3.connect(str(path), timeout=20.0)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(_SCHEMA)
    return db


def snapshot_if_due():
    """Push canonical Drive sync copy + backup roster.db once per day to PAYROLL_HOME/data/roster_db_backups/."""
    src = db_path()
    if not src.exists():
        return None
    try:
        from payroll.core.db_sync import schedule_push

        schedule_push(
            "roster",
            src,
            _roster_watermark,
            delay_s=1.5,
            updated_by=actor(),
            env_overrides=("GRAINHR_ROSTER_DB",),
        )
    except Exception:
        pass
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


def parse_shift_legs(row_or_text, *, shop_code="", split_shop="", split_end=""):
    """Parse a shift into ordered `(shop_code, start_hhmm, end_hhmm)` legs (supports 1-, 2-, and 3-leg shifts).

    3-leg shifts store the optional 3rd leg inside `split_end` as `'17:30|HKU_Retail:20:45'`,
    requiring zero SQLite schema changes while preserving full start/end times and exact hours.
    """
    if isinstance(row_or_text, dict):
        txt = str(row_or_text.get("shift_text") or "").strip()
        sc = str(row_or_text.get("shop_code") or row_or_text.get("home_shop") or "").strip()
        sp_shop = str(row_or_text.get("split_shop") or "").strip()
        sp_end = str(row_or_text.get("split_end") or "").strip()
    else:
        txt = str(row_or_text or "").strip()
        sc = str(shop_code or "").strip()
        sp_shop = str(split_shop or "").strip()
        sp_end = str(split_end or "").strip()

    if not txt or is_leave_text(txt):
        return []
    m = _SHIFT_RE.search(txt)
    if not m:
        return []
    s1 = f"{int(m.group(1)):02d}:{int(m.group(2)):02d}"
    e1 = f"{int(m.group(3)):02d}:{int(m.group(4)):02d}"
    legs = [(sc, s1, e1)]
    if not sp_shop:
        return legs

    extra_parts = [p.strip() for p in sp_end.split("|") if p.strip()] if sp_end else []
    leg2_raw = extra_parts[0] if extra_parts else ""
    tm2 = _TIME_RE.search(leg2_raw) if leg2_raw else None
    e2 = f"{int(tm2.group(1)):02d}:{int(tm2.group(2)):02d}" if tm2 else ""
    legs.append((sp_shop, e1, e2))

    prev_end = e2
    for seg in extra_parts[1:]:
        if ":" not in seg:
            continue
        # Format: 'SHOP_CODE:HH:MM'
        idx_colon = seg.find(":")
        s_next = seg[:idx_colon].strip()
        t_rest = seg[idx_colon + 1 :].strip()
        tm_n = _TIME_RE.search(t_rest)
        if s_next and tm_n:
            en = f"{int(tm_n.group(1)):02d}:{int(tm_n.group(2)):02d}"
            legs.append((s_next, prev_end, en))
            prev_end = en
    return legs


def shift_hours(shift_text, split_end=""):
    """Scheduled shift duration in hours (supports 2-leg and 3-leg mid-day split transfers)."""
    text = str(shift_text or "").strip()
    if not text or is_leave_text(text):
        return 0.0
    m = _SHIFT_RE.search(text)
    if not m:
        return 0.0
    start = _to_mins(m.group(1), m.group(2))
    end = _to_mins(m.group(3), m.group(4))
    if split_end:
        all_times = list(_TIME_RE.finditer(str(split_end)))
        if all_times:
            last_tm = all_times[-1]
            end = _to_mins(last_tm.group(1), last_tm.group(2))
    if end <= start:
        end += 24 * 60
    return round((end - start) / 60.0, 2)


def normalize_shift_text(shift_text):
    """Canonicalize '7:45 - 17:15' -> '07:45-17:15' for consistent matching and storage."""
    text = str(shift_text or "").strip()
    if not text or is_leave_text(text):
        return text
    m = _SHIFT_RE.search(text)
    if not m:
        return text
    return f"{int(m.group(1)):02d}:{int(m.group(2)):02d}-{int(m.group(3)):02d}:{int(m.group(4)):02d}"


def shift_polarity(shift_text, split_end=""):
    """Classify a working shift into 'AM', 'PM', or 'LONG' (full-day >= 11h).

    Returns '' for blank or leave cells.
    - Start >= 10:30 -> 'PM' (night/closing shift)
    - Start < 10:30 and duration >= 11.0h -> 'LONG' (full-day shift; compatible with either side)
    - Start < 10:30 -> 'AM' (morning/opening shift)
    """
    text = str(shift_text or "").strip()
    if not text or is_leave_text(text):
        return ""
    m = _SHIFT_RE.search(text)
    if not m:
        return ""
    start_mins = _to_mins(m.group(1), m.group(2))
    hrs = shift_hours(text, split_end)
    if start_mins >= 10 * 60 + 30:
        return "PM"
    if hrs >= 11.0:
        return "LONG"
    return "AM"


def shift_ot_delta(shift_text, *, shop_code="", split_end="", rules_by_shop=None, standard_hours=HOUR_STANDARD):
    """Signed OT delta (hours) for one full-time shift.

    Honors per-shop `ot_delta_overrides` (e.g. a 9.75h shift compensated by +15m extra lunch -> 0.0h)
    and returns positive hours for overtime or negative hours for early-off / late-start compensation.
    """
    text = str(shift_text or "").strip()
    if not text or is_leave_text(text):
        return 0.0
    canon = normalize_shift_text(text)
    if rules_by_shop and shop_code:
        rule = rules_by_shop.get(shop_code) or {}
        overrides = rule.get("ot_delta_overrides") or {}
        if isinstance(overrides, dict):
            for key, val in overrides.items():
                if normalize_shift_text(key) == canon and not split_end:
                    try:
                        return round(float(val), 2)
                    except (TypeError, ValueError):
                        break
        # Also check slot-level ot_delta_override definitions
        for slot_key in ("weekday_slots", "sat_slots", "sun_slots", "ph_slots", "comp_shifts"):
            for slot in rule.get(slot_key) or []:
                if isinstance(slot, dict) and slot.get("ot_delta_override") is not None and not split_end:
                    if normalize_shift_text(slot.get("time") or "") == canon:
                        try:
                            return round(float(slot["ot_delta_override"]), 2)
                        except (TypeError, ValueError):
                            break
    hrs = shift_hours(text, split_end)
    # Half-day shifts (< 6.0h, e.g. half-day leave) are not OT compensation debt
    if hrs < 6.0:
        return 0.0
    return round(hrs - float(standard_hours or HOUR_STANDARD), 2)


def shift_extra_lunch_minutes(shift_text, *, shop_code="", split_end="", rules_by_shop=None, standard_hours=HOUR_STANDARD):
    """Extra authorized lunch minutes when a shift's raw span exceeds `HOUR_STANDARD + ot_delta_override`
    (e.g. a 9.75h shift with `ot_delta_override = 0.0` includes +15 mins extra lunch -> 9.5h net work)."""
    text = str(shift_text or "").strip()
    if not text or is_leave_text(text) or split_end:
        return 0
    canon = normalize_shift_text(text)
    raw_h = shift_hours(canon)
    std_h = float(standard_hours or HOUR_STANDARD)
    if raw_h <= std_h:
        return 0
    rule_map = rules_by_shop if isinstance(rules_by_shop, dict) else roster_rules_config()
    rule = (rule_map or {}).get(str(shop_code or "").strip()) or {}
    override_delta = None
    overrides = rule.get("ot_delta_overrides") or {}
    if isinstance(overrides, dict):
        for key, val in overrides.items():
            if normalize_shift_text(key) == canon:
                try:
                    override_delta = float(val)
                except (TypeError, ValueError):
                    pass
                break
    if override_delta is None:
        for slot_key in ("weekday_slots", "sat_slots", "sun_slots", "ph_slots", "comp_shifts"):
            for slot in rule.get(slot_key) or []:
                if isinstance(slot, dict) and slot.get("ot_delta_override") is not None:
                    if normalize_shift_text(slot.get("time") or "") == canon:
                        try:
                            override_delta = float(slot["ot_delta_override"])
                        except (TypeError, ValueError):
                            pass
                        break
            if override_delta is not None:
                break
    if override_delta is None:
        return 0
    net_h = std_h + override_delta
    if raw_h > net_h:
        return int(round((raw_h - net_h) * 60))
    return 0


def effective_shift_hours(shift_text, *, shop_code="", split_end="", rules_by_shop=None, standard_hours=HOUR_STANDARD):
    """Net scheduled working hours after deducting any configured extra lunch break (e.g. 9.75h span - 15m extra lunch = 9.5h)."""
    raw_h = shift_hours(shift_text, split_end)
    if raw_h <= 0:
        return 0.0
    extra_mins = shift_extra_lunch_minutes(
        shift_text,
        shop_code=shop_code,
        split_end=split_end,
        rules_by_shop=rules_by_shop,
        standard_hours=standard_hours,
    )
    return round(max(0.0, raw_h - extra_mins / 60.0), 2)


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


def load_staff_default_shifts(shop_code):
    """Return saved `{employee_no: 'HH:MM-HH:MM'}` fixed default shifts for `shop_code`."""
    sc = str(shop_code or "").strip()
    if not sc:
        return {}
    db = _connect()
    try:
        rows = db.execute(
            "SELECT employee_no, default_shift FROM staff_default_shifts WHERE shop_code = ?",
            (sc,),
        ).fetchall()
        out = {}
        for r in rows:
            emp = str(r["employee_no"] or "").strip()
            val = normalize_shift_text(r["default_shift"] or "")
            if emp and val and not is_leave_text(val):
                out[emp] = val
        return out
    finally:
        db.close()


def save_staff_default_shifts(shop_code, mapping, *, who=""):
    """Persist `{employee_no: 'HH:MM-HH:MM'}` fixed default shifts for `shop_code` (blank deletes)."""
    sc = str(shop_code or "").strip()
    if not sc or not isinstance(mapping, dict):
        return 0
    now = _now()
    user = who or actor() or "user"
    upserts = []
    deletes = []
    for emp_raw, shift_raw in mapping.items():
        emp = str(emp_raw or "").strip()
        if not emp:
            continue
        val = normalize_shift_text(shift_raw or "")
        if not val or is_leave_text(val):
            deletes.append((sc, emp))
        else:
            upserts.append((sc, emp, val, now, user))
    db = _connect()
    try:
        if deletes:
            db.executemany(
                "DELETE FROM staff_default_shifts WHERE shop_code = ? AND employee_no = ?",
                deletes,
            )
        if upserts:
            db.executemany(
                """
                INSERT INTO staff_default_shifts(shop_code, employee_no, default_shift, updated_at, updated_by)
                VALUES(?, ?, ?, ?, ?)
                ON CONFLICT(shop_code, employee_no) DO UPDATE SET
                    default_shift = excluded.default_shift,
                    updated_at = excluded.updated_at,
                    updated_by = excluded.updated_by
                """,
                upserts,
            )
        db.commit()
    finally:
        db.close()
    snapshot_if_due()
    return len(upserts) + len(deletes)


def clear_week_shifts(start_iso, end_iso, *, employee_nos):
    """Delete all shifts in [start_iso, end_iso] for the given employee_nos (used on clean apply / PT reset)."""
    emps = [str(e).strip() for e in (employee_nos or []) if str(e).strip()]
    if not emps:
        return 0
    placeholders = ",".join("?" for _ in emps)
    db = _connect()
    try:
        cur = db.execute(
            f"DELETE FROM shifts WHERE work_date >= ? AND work_date <= ? AND employee_no IN ({placeholders})",
            [str(start_iso)[:10], str(end_iso)[:10], *emps],
        )
        db.commit()
        return cur.rowcount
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


def default_shop_rule(shop_code="", pool="retail"):
    """Generic default scheduling rule for any shop (no company-specific text)."""
    if str(pool or "").strip().lower() == "production":
        return {
            "shop_code": str(shop_code or "").strip(),
            "min_weekday": 2,
            "min_sat": 2,
            "min_sun": 2,
            "min_ph": 2,
            "target_weekday": 2,
            "target_sat": 2,
            "target_sun": 2,
            "target_ph": 2,
            "weekday_slots": [
                {"role": "am", "time": "07:00-16:30"},
                {"role": "am", "time": "07:00-16:30"},
            ],
            "sat_slots": [
                {"role": "am", "time": "07:00-16:30"},
                {"role": "am", "time": "07:00-16:30"},
            ],
            "sun_slots": [
                {"role": "am", "time": "07:00-16:30"},
                {"role": "am", "time": "07:00-16:30"},
            ],
            "ph_slots": [
                {"role": "am", "time": "07:00-16:30"},
                {"role": "am", "time": "07:00-16:30"},
            ],
            "comp_shifts": [],
            "ot_delta_overrides": {},
            "extra_notes": "",
        }
    return {
        "shop_code": str(shop_code or "").strip(),
        "min_weekday": 2,
        "min_sat": 2,
        "min_sun": 2,
        "min_ph": 2,
        "weekday_slots": [
            {"role": "am", "time": "08:00-17:30"},
            {"role": "pm", "time": "11:45-21:15"},
        ],
        "sat_slots": [
            {"role": "am", "time": "08:30-18:00"},
            {"role": "pm", "time": "11:45-21:15"},
        ],
        "sun_slots": [
            {"role": "am", "time": "08:30-18:00"},
            {"role": "pm", "time": "11:45-21:15"},
        ],
        "ph_slots": [
            {"role": "am", "time": "08:30-18:00"},
            {"role": "pm", "time": "11:45-21:15"},
        ],
        "comp_shifts": [],
        "ot_delta_overrides": {},
        "extra_notes": "",
    }


def _normalize_slots(raw_slots):
    out = []
    for item in raw_slots or []:
        if isinstance(item, str) and item.strip():
            t = normalize_shift_text(item.strip())
            role = (shift_polarity(t) or "am").lower()
            out.append({"role": role, "time": t})
        elif isinstance(item, dict) and str(item.get("time") or "").strip():
            t = normalize_shift_text(item["time"])
            slot = {
                "role": str(item.get("role") or (shift_polarity(t) or "am")).strip().lower(),
                "time": t,
            }
            if item.get("ot_delta_override") is not None and str(item.get("ot_delta_override")).strip() != "":
                try:
                    slot["ot_delta_override"] = round(float(item["ot_delta_override"]), 2)
                except (TypeError, ValueError):
                    pass
            if item.get("prefer_pt"):
                slot["prefer_pt"] = True
            if str(item.get("note") or "").strip():
                slot["note"] = str(item["note"]).strip()
            out.append(slot)
    return out


def normalize_shop_rule(shop_code, raw_rule, pool="retail"):
    """Merge a partial rule dict onto default_shop_rule with safe types."""
    base = default_shop_rule(shop_code, pool=pool)
    if not isinstance(raw_rule, dict):
        return base
    for key in ("min_weekday", "min_sat", "min_sun", "min_ph"):
        if key in raw_rule and raw_rule[key] is not None:
            try:
                base[key] = max(1, int(raw_rule[key]))
            except (TypeError, ValueError):
                pass
    for t_key, m_key in (
        ("target_weekday", "min_weekday"),
        ("target_sat", "min_sat"),
        ("target_sun", "min_sun"),
        ("target_ph", "min_ph"),
    ):
        if t_key in raw_rule and raw_rule[t_key] is not None:
            try:
                base[t_key] = max(base[m_key], int(raw_rule[t_key]))
            except (TypeError, ValueError):
                pass
        elif str(pool or "").strip().lower() == "production":
            base[t_key] = max(base[m_key], int(base.get(t_key) or base[m_key]))
    for key in ("weekday_slots", "sat_slots", "sun_slots", "ph_slots", "comp_shifts"):
        if key in raw_rule and raw_rule[key] is not None:
            base[key] = _normalize_slots(raw_rule[key])
    if isinstance(raw_rule.get("ot_delta_overrides"), dict):
        clean_ov = {}
        for k, v in raw_rule["ot_delta_overrides"].items():
            try:
                clean_ov[normalize_shift_text(k)] = round(float(v), 2)
            except (TypeError, ValueError):
                continue
        base["ot_delta_overrides"] = clean_ov
    if "extra_notes" in raw_rule and raw_rule["extra_notes"] is not None:
        base["extra_notes"] = str(raw_rule["extra_notes"]).strip()
    return base


def load_shop_rules(pool="retail", shop_codes=None):
    """Load effective per-shop rules: SQLite roster_rules > company.toml [roster_rules] > default."""
    codes = list(shop_codes) if shop_codes is not None else [c for c, _ in pool_shops(pool)]
    toml_rules = roster_rules_config()
    db_rules = {}
    db = _connect()
    try:
        rows = db.execute(
            "SELECT shop_code, rules_json FROM roster_rules WHERE pool = ?",
            (str(pool),),
        ).fetchall()
        for r in rows:
            try:
                db_rules[r["shop_code"]] = json.loads(r["rules_json"] or "{}")
            except json.JSONDecodeError:
                continue
    finally:
        db.close()

    out = {}
    for code in codes:
        if code in db_rules:
            out[code] = normalize_shop_rule(code, db_rules[code], pool=pool)
            out[code]["source"] = "db"
        elif code in toml_rules:
            out[code] = normalize_shop_rule(code, toml_rules[code], pool=pool)
            out[code]["source"] = "config"
        else:
            out[code] = default_shop_rule(code, pool=pool)
            out[code]["source"] = "default"
    return out


def save_shop_rule(pool, shop_code, rule_dict, *, who=""):
    """Persist one shop's normalized scheduling rule into local SQLite roster.db."""
    clean = normalize_shop_rule(shop_code, rule_dict, pool=pool)
    clean.pop("source", None)
    now = _now()
    user = who or actor() or "user"
    db = _connect()
    try:
        db.execute(
            """
            INSERT INTO roster_rules(pool, shop_code, rules_json, updated_at, updated_by)
            VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(pool, shop_code) DO UPDATE SET
                rules_json = excluded.rules_json,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by
            """,
            (str(pool), str(shop_code), json.dumps(clean, ensure_ascii=False), now, user),
        )
        db.commit()
    finally:
        db.close()
    snapshot_if_due()
    return clean


def load_ot_adjustments():
    """Return {employee_no: {offset_hours, note, updated_at, updated_by}} from roster.db."""
    db = _connect()
    try:
        rows = db.execute("SELECT * FROM ot_bank_adjustments").fetchall()
        return {
            r["employee_no"]: {
                "offset_hours": round(float(r["offset_hours"] or 0.0), 2),
                "note": str(r["note"] or ""),
                "updated_at": str(r["updated_at"] or ""),
                "updated_by": str(r["updated_by"] or ""),
            }
            for r in rows
        }
    finally:
        db.close()


def bulk_save_ot_adjustments(items, *, who=""):
    """Upsert manual OT bank adjustments (`employee_no`, `offset_hours`, `note`)."""
    if not items:
        return 0
    now = _now()
    user = who or actor() or "user"
    rows = []
    for item in items:
        emp = str(item.get("employee_no") or "").strip()
        if not emp:
            continue
        try:
            offset = round(float(item.get("offset_hours") or 0.0), 2)
        except (TypeError, ValueError):
            offset = 0.0
        note = str(item.get("note") or "").strip()
        rows.append((emp, offset, note, now, user))
    if not rows:
        return 0
    db = _connect()
    try:
        db.executemany(
            """
            INSERT INTO ot_bank_adjustments(employee_no, offset_hours, note, updated_at, updated_by)
            VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(employee_no) DO UPDATE SET
                offset_hours = excluded.offset_hours,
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
    return len(rows)


def load_week_note(week_start):
    """Return saved Cantonese weekly instruction note for `week_start` (e.g. '2026-12-28' or 'production:2026-12-28')."""
    key = str(week_start or "").strip()
    if not key:
        return ""
    db = _connect()
    try:
        row = db.execute(
            "SELECT notes FROM roster_week_notes WHERE week_start = ?",
            (key,),
        ).fetchone()
        return str(row["notes"] or "") if row else ""
    finally:
        db.close()


def save_week_note(week_start, notes, *, who=""):
    """Persist weekly AI scheduling note in roster.db so it survives regenerates & refreshes."""
    key = str(week_start or "").strip()
    if not key:
        return
    now = _now()
    user = who or actor() or "user"
    db = _connect()
    try:
        db.execute(
            """
            INSERT INTO roster_week_notes(week_start, notes, updated_at, updated_by)
            VALUES(?, ?, ?, ?)
            ON CONFLICT(week_start) DO UPDATE SET
                notes = excluded.notes,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by
            """,
            (key, str(notes or "").strip(), now, user),
        )
        db.commit()
    finally:
        db.close()
    snapshot_if_due()


def _history_key(note_key):
    return f"history:{str(note_key or '').strip()}"


def load_week_feedback_history(note_key):
    """Return chronological list of iterative AI modification rounds for a week."""
    raw = load_week_note(_history_key(note_key))
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [x for x in parsed if isinstance(x, dict)]
    except Exception:
        pass
    return []


def append_week_feedback_history(note_key, entry, *, who=""):
    """Append one round of manager feedback & applied changes (retaining latest 12 rounds)."""
    if not isinstance(entry, dict):
        return []
    hist = load_week_feedback_history(note_key)
    item = dict(entry)
    item["round"] = (int(hist[-1].get("round") or len(hist)) + 1) if hist else 1
    item.setdefault("ts", datetime.now().strftime("%m-%d %H:%M"))
    hist.append(item)
    hist = hist[-12:]
    save_week_note(_history_key(note_key), json.dumps(hist, ensure_ascii=False), who=who)
    return hist


def clear_week_feedback_history(note_key, *, who=""):
    """Clear iterative modification history for a week when starting fresh."""
    save_week_note(_history_key(note_key), "[]", who=who)


_AVOID_PAIRS_KEY = "__avoid_pairs__"


def load_avoid_pairs(pool="retail"):
    """Return merged list of (emp_a, emp_b) soft-avoidance pairs from company.toml + local roster.db."""
    seen = set()
    out = []
    for a, b in roster_avoid_pairs_config():
        key = tuple(sorted((a, b)))
        if key not in seen:
            seen.add(key)
            out.append(key)
    db = _connect()
    try:
        row = db.execute(
            "SELECT rules_json FROM roster_rules WHERE pool = ? AND shop_code = ?",
            (pool, _AVOID_PAIRS_KEY),
        ).fetchone()
    finally:
        db.close()
    if row and row["rules_json"]:
        try:
            saved = json.loads(row["rules_json"])
        except Exception:
            saved = []
        if isinstance(saved, list):
            for pair in saved:
                if isinstance(pair, (list, tuple)) and len(pair) == 2:
                    a, b = str(pair[0]).strip(), str(pair[1]).strip()
                    if a and b and a != b:
                        key = tuple(sorted((a, b)))
                        if key not in seen:
                            seen.add(key)
                            out.append(key)
    return out


def save_avoid_pairs(pool, pairs, *, who=""):
    """Persist custom soft-avoidance pairs in local roster.db (never overwrites company.toml)."""
    cleaned = []
    seen = set()
    for pair in pairs or []:
        if isinstance(pair, (list, tuple)) and len(pair) == 2:
            a, b = str(pair[0]).strip(), str(pair[1]).strip()
            if a and b and a != b:
                key = tuple(sorted((a, b)))
                if key not in seen:
                    seen.add(key)
                    cleaned.append([key[0], key[1]])
    now = _now()
    user = who or actor() or "user"
    db = _connect()
    try:
        db.execute(
            """
            INSERT INTO roster_rules(pool, shop_code, rules_json, updated_at, updated_by)
            VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(pool, shop_code) DO UPDATE SET
                rules_json = excluded.rules_json,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by
            """,
            (pool, _AVOID_PAIRS_KEY, json.dumps(cleaned, ensure_ascii=False), now, user),
        )
        db.commit()
    finally:
        db.close()
    snapshot_if_due()
    return [tuple(x) for x in cleaned]


_OFFICE_CFG_KEY = "__office_config__"


def load_office_schedule_config():
    """Return Office (11F) automatic Mon-Fri schedule settings (default shift + per-staff overrides)."""
    default = {"default_shift": "09:00-18:00", "staff_overrides": {}}
    db = _connect()
    try:
        row = db.execute(
            "SELECT rules_json FROM roster_rules WHERE pool = 'office' AND shop_code = ?",
            (_OFFICE_CFG_KEY,),
        ).fetchone()
    finally:
        db.close()
    if row and row["rules_json"]:
        try:
            saved = json.loads(row["rules_json"])
        except Exception:
            saved = {}
        if isinstance(saved, dict):
            ds = normalize_shift_text(saved.get("default_shift") or "") or "09:00-18:00"
            ov = {}
            for k, v in (saved.get("staff_overrides") or {}).items():
                ek = str(k or "").strip()
                ev = normalize_shift_text(v or "")
                if ek and ev:
                    ov[ek] = ev
            return {"default_shift": ds, "staff_overrides": ov}
    return default


def save_office_schedule_config(*, default_shift="09:00-18:00", staff_overrides=None, who=""):
    """Persist Office (11F) default Mon-Fri shift & per-staff hour overrides in roster.db."""
    ds = normalize_shift_text(default_shift or "") or "09:00-18:00"
    ov = {}
    for k, v in (staff_overrides or {}).items():
        ek = str(k or "").strip()
        ev = normalize_shift_text(v or "")
        if ek and ev and ev != ds:
            ov[ek] = ev
    payload = {"default_shift": ds, "staff_overrides": ov}
    now = _now()
    user = who or actor() or "user"
    db = _connect()
    try:
        db.execute(
            """
            INSERT INTO roster_rules(pool, shop_code, rules_json, updated_at, updated_by)
            VALUES('office', ?, ?, ?, ?)
            ON CONFLICT(pool, shop_code) DO UPDATE SET
                rules_json = excluded.rules_json,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by
            """,
            (_OFFICE_CFG_KEY, json.dumps(payload, ensure_ascii=False), now, user),
        )
        db.commit()
    finally:
        db.close()
    snapshot_if_due()
    return payload


def load_ot_baselines():
    """Return {employee_no: {as_of_date, balance_hours, note, updated_at, updated_by}}."""
    db = _connect()
    try:
        rows = db.execute("SELECT * FROM ot_baselines").fetchall()
    finally:
        db.close()
    return {
        str(r["employee_no"]): {
            "as_of_date": str(r["as_of_date"] or "")[:10],
            "balance_hours": float(r["balance_hours"] or 0.0),
            "note": str(r["note"] or ""),
            "updated_at": str(r["updated_at"] or ""),
            "updated_by": str(r["updated_by"] or ""),
        }
        for r in rows
    }


def bulk_save_ot_baselines(items, *, who=""):
    """Upsert locked OT baseline checkpoints (pass empty as_of_date to remove a baseline)."""
    now = _now()
    user = who or actor() or "user"
    db = _connect()
    try:
        for item in items or []:
            emp = str(item.get("employee_no") or "").strip()
            if not emp:
                continue
            as_of = str(item.get("as_of_date") or "").strip()[:10]
            bal = round(float(item.get("balance_hours") or 0.0), 2)
            note = str(item.get("note") or "").strip()
            if not as_of:
                db.execute("DELETE FROM ot_baselines WHERE employee_no = ?", (emp,))
            else:
                db.execute(
                    """
                    INSERT INTO ot_baselines(employee_no, as_of_date, balance_hours, note, updated_at, updated_by)
                    VALUES(?, ?, ?, ?, ?, ?)
                    ON CONFLICT(employee_no) DO UPDATE SET
                        as_of_date = excluded.as_of_date,
                        balance_hours = excluded.balance_hours,
                        note = excluded.note,
                        updated_at = excluded.updated_at,
                        updated_by = excluded.updated_by
                    """,
                    (emp, as_of, bal, note, now, user),
                )
        db.commit()
    finally:
        db.close()
    snapshot_if_due()


def load_ot_day_overrides(start_iso=None, end_iso=None):
    """Return {(employee_no, work_date): {delta_hours, source_choice, reason, updated_at, updated_by}}."""
    db = _connect()
    try:
        clauses, params = [], []
        if start_iso:
            clauses.append("work_date >= ?")
            params.append(str(start_iso)[:10])
        if end_iso:
            clauses.append("work_date <= ?")
            params.append(str(end_iso)[:10])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = db.execute(f"SELECT * FROM ot_day_overrides {where}", params).fetchall()
    finally:
        db.close()
    return {
        (str(r["employee_no"]), str(r["work_date"])[:10]): {
            "delta_hours": float(r["delta_hours"] or 0.0),
            "source_choice": str(r["source_choice"] or "manual"),
            "reason": str(r["reason"] or ""),
            "updated_at": str(r["updated_at"] or ""),
            "updated_by": str(r["updated_by"] or ""),
        }
        for r in rows
    }


def upsert_ot_day_override(employee_no, work_date, *, delta_hours, source_choice="manual", reason="", who=""):
    """Lock a confirmed OT delta (hours) for one employee on one specific date."""
    emp = str(employee_no or "").strip()
    iso = str(work_date or "").strip()[:10]
    if not emp or not iso:
        return
    now = _now()
    user = who or actor() or "user"
    db = _connect()
    try:
        db.execute(
            """
            INSERT INTO ot_day_overrides(employee_no, work_date, delta_hours, source_choice, reason, updated_at, updated_by)
            VALUES(?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(employee_no, work_date) DO UPDATE SET
                delta_hours = excluded.delta_hours,
                source_choice = excluded.source_choice,
                reason = excluded.reason,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by
            """,
            (emp, iso, round(float(delta_hours or 0.0), 2), str(source_choice or "manual"), str(reason or "").strip(), now, user),
        )
        db.commit()
    finally:
        db.close()
    snapshot_if_due()


def delete_ot_day_override(employee_no, work_date):
    emp = str(employee_no or "").strip()
    iso = str(work_date or "").strip()[:10]
    if not emp or not iso:
        return
    db = _connect()
    try:
        db.execute("DELETE FROM ot_day_overrides WHERE employee_no = ? AND work_date = ?", (emp, iso))
        db.commit()
    finally:
        db.close()
    snapshot_if_due()


def roster_month_stamp(year, month):
    """Lightweight fingerprint of `roster.db` for (year, month) so payroll ingest detects edits."""
    start = date(int(year), int(month), 1).isoformat()
    last = calendar.monthrange(int(year), int(month))[1]
    end = date(int(year), int(month), last).isoformat()
    db = _connect()
    try:
        srow = db.execute(
            "SELECT COUNT(*) AS cnt, COALESCE(MAX(updated_at), '') AS ts FROM shifts WHERE work_date >= ? AND work_date <= ?",
            (start, end),
        ).fetchone()
        orow = db.execute(
            "SELECT COALESCE(updated_at, '') AS ts FROM roster_rules WHERE pool = 'office' AND shop_code = ?",
            (_OFFICE_CFG_KEY,),
        ).fetchone()
    finally:
        db.close()
    cnt = int(srow["cnt"] or 0) if srow else 0
    ts = str(srow["ts"] or "") if srow else ""
    ots = str(orow["ts"] or "") if orow else ""
    return f"{cnt}|{ts}|{ots}"
