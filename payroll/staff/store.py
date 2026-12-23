"""Staff records in a local SQLite file.

The live database is not on the shared drive. Drive mounts do not lock
SQLite safely. A daily snapshot is copied to the payroll data folder.
"""

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path


def db_path():
    """Where staff.db lives. GRAINHR_DB overrides it. Tests under _tmp stay there."""
    override = os.environ.get("GRAINHR_DB", "").strip()
    if override:
        return Path(override)
    from payroll.core.config import CODE_ROOT, home

    folder = home()
    try:
        folder.resolve().relative_to((CODE_ROOT / "_tmp").resolve())
    except ValueError:
        pass
    else:
        return folder / "staff.db"
    staff_override = os.environ.get("PAYROLL_STAFF", "").strip()
    if staff_override:
        staff_path = Path(staff_override)
        try:
            staff_path.resolve().relative_to((CODE_ROOT / "_tmp").resolve())
        except ValueError:
            pass
        else:
            return staff_path.with_name(staff_path.stem + ".staff.db")
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA", "").strip()
        root = Path(base) if base else Path.home()
        return root / "GrainHR" / "staff.db"
    return Path.home() / ".local" / "share" / "grainhr" / "staff.db"


def _staff_watermark(path):
    """Return (max_updated_timestamp, revision, staff_row_count) for cross-machine sync coherence."""
    db = sqlite3.connect(str(path), timeout=10.0)
    try:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "staff" not in tables:
            return ("", 0, 0)
        row = db.execute("SELECT COALESCE(MAX(updated_at), ''), COUNT(*) FROM staff").fetchone()
        max_ts = str(row[0] or "")
        cnt = int(row[1] or 0)
        if "changes" in tables:
            c_ts = db.execute("SELECT COALESCE(MAX(time), '') FROM changes").fetchone()[0]
            if str(c_ts or "") > max_ts:
                max_ts = str(c_ts)
        rev = 0
        if "meta" in tables:
            m = db.execute("SELECT value FROM meta WHERE key = 'revision'").fetchone()
            if m and m[0]:
                try:
                    rev = int(m[0])
                except (TypeError, ValueError):
                    rev = 0
        return (max_ts, rev, cnt)
    finally:
        db.close()


def _open():
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    from payroll.core.db_sync import pull_if_newer

    pulled = pull_if_newer(
        "staff",
        path,
        _staff_watermark,
        fallback_backup_dir=snapshot_dir(),
        fallback_glob="staff_*.db",
        env_overrides=("GRAINHR_DB", "PAYROLL_STAFF"),
    )
    if pulled:
        try:
            from payroll.staff.staff import clear_staff_cache
            clear_staff_cache()
        except Exception:
            pass
    db = sqlite3.connect(path, timeout=30, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA busy_timeout=30000")
    _schema(db)
    return db


@contextmanager
def connect():
    db = _open()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def immediate():
    """One writer at a time. A second save waits instead of overwriting."""
    db = _open()
    try:
        db.execute("BEGIN IMMEDIATE")
        try:
            yield db
            db.execute("COMMIT")
        except BaseException:
            try:
                db.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    finally:
        db.close()


def _schema(db):
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS staff (
            id INTEGER PRIMARY KEY,
            sheet TEXT NOT NULL,
            row_order INTEGER NOT NULL,
            employee_no TEXT NOT NULL,
            name_zh TEXT NOT NULL,
            data TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            updated_by TEXT NOT NULL
        )
        """
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS staff_person ON staff(employee_no, name_zh)"
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS columns (
            sheet TEXT NOT NULL,
            sort INTEGER NOT NULL,
            name TEXT NOT NULL,
            PRIMARY KEY (sheet, sort)
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS options (
            name TEXT NOT NULL,
            value TEXT NOT NULL,
            sort INTEGER NOT NULL,
            PRIMARY KEY (name, value)
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS changes (
            id INTEGER PRIMARY KEY,
            time TEXT NOT NULL,
            user TEXT NOT NULL,
            employee_no TEXT NOT NULL,
            name_zh TEXT NOT NULL,
            sheet TEXT NOT NULL,
            action TEXT NOT NULL,
            field TEXT NOT NULL,
            old TEXT NOT NULL,
            new TEXT NOT NULL
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )


def _meta(db, key):
    row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def _set_meta(db, key, value):
    db.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
        (key, "" if value is None else str(value)),
    )


def _imported_conn(db):
    if _meta(db, "imported_at"):
        return True
    count = db.execute("SELECT COUNT(*) AS n FROM staff").fetchone()["n"]
    return count > 0


def imported():
    if not db_path().exists():
        return False
    with connect() as db:
        return _imported_conn(db)


def revision():
    """A number that grows on every save. Callers use it as a cache key."""
    if not db_path().exists():
        return 0
    with connect() as db:
        value = _meta(db, "revision")
    return int(value) if value else 0


def bump(db):
    value = int(_meta(db, "revision") or 0) + 1
    _set_meta(db, "revision", value)
    return value


def ensure_imported():
    """Read the staff workbook once, the first time the database is empty."""
    if imported():
        return
    from payroll.staff.staff import latest_staff_file

    try:
        source = latest_staff_file()
    except SystemExit:
        return
    try:
        import_from_excel(source)
    except SystemExit as error:
        if "已經在系統裡" in str(error):
            return
        raise


def _stored(value):
    from payroll.staff.staff import _text

    if isinstance(value, bool):
        return _text(value)
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    try:
        import pandas as pd
        if not isinstance(value, (str, bytes, int)) and pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    if hasattr(value, "to_pydatetime") and not isinstance(value, (str, int, float)):
        try:
            return value.to_pydatetime().date().isoformat()
        except (TypeError, ValueError, OSError):
            pass
    return _text(value)


def _sheet_people(path, sheet):
    from payroll.core.excel_io import read_excel
    from payroll.staff.staff import _header_row, _text

    raw = read_excel(path, sheet_name=sheet, header=None)
    header_index = _header_row(raw)
    headers = []
    seen = {}
    for value in raw.iloc[header_index]:
        name = _text(value).rstrip("*")
        if name in seen:
            seen[name] += 1
            name = f"{name}_{seen[name]}"
        else:
            seen[name] = 0
        headers.append(name)
    from payroll.staff.staff import briefing_code

    people = []
    for _, row in raw.iloc[header_index + 1:].iterrows():
        values = row.tolist()
        data = {}
        for name, value in zip(headers, values):
            title = _text(name).rstrip("*")
            if not title:
                continue
            data[title] = _stored(value)
        code = briefing_code(headers, values)
        if code:
            data["簡介會"] = code
        if not _text(data.get("員工編號")):
            continue
        people.append(data)
    return [name for name in headers if name], people


def _options_from_sheet(path):
    from payroll.core.excel_io import read_excel
    from payroll.staff.staff import _OPTION_COLUMNS, _text

    found = {name: [] for name in _OPTION_COLUMNS.values()}
    try:
        raw = read_excel(path, sheet_name="Sheet2", header=None)
    except ValueError:
        return found
    for _, row in raw.iterrows():
        for index, name in _OPTION_COLUMNS.items():
            if index >= len(row):
                continue
            text = _text(row.iloc[index])
            if text and text not in found[name]:
                found[name].append(text)
    return found


def import_from_excel(path, force=False):
    """Copy one Staff_info workbook in. Refuses to run again unless force is set."""
    from payroll.staff.staff import STAFF_SHEETS, _text, clear_staff_cache, grey_but_employed

    path = Path(path)
    parsed = []
    for sheet in STAFF_SHEETS:
        try:
            parsed.append((sheet, _sheet_people(path, sheet)))
        except ValueError:
            continue
    if not parsed:
        raise SystemExit("員工檔沒有「員工編號」標題。")
    options = _options_from_sheet(path)
    try:
        grey = grey_but_employed(path)
    except OSError:
        grey = []
    when = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with immediate() as db:
        if not force and _imported_conn(db):
            raise SystemExit("員工資料已經在系統裡，不會再從 Excel 匯入。")
        if force:
            db.execute("DELETE FROM staff")
            db.execute("DELETE FROM columns")
            db.execute("DELETE FROM options")
        for sheet, (headers, people) in parsed:
            for sort, name in enumerate(headers):
                db.execute(
                    "INSERT OR REPLACE INTO columns(sheet, sort, name) VALUES(?, ?, ?)",
                    (sheet, sort, name),
                )
            for order, data in enumerate(people, start=1):
                db.execute(
                    """
                    INSERT INTO staff(
                        sheet, row_order, employee_no, name_zh, data, updated_at, updated_by
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sheet,
                        order,
                        _text(data.get("員工編號")),
                        _text(data.get("中文姓名")),
                        json.dumps(data, ensure_ascii=False),
                        when,
                        "",
                    ),
                )
        for name, values in options.items():
            for sort, value in enumerate(values):
                db.execute(
                    "INSERT OR REPLACE INTO options(name, value, sort) VALUES(?, ?, ?)",
                    (name, value, sort),
                )
        _set_meta(db, "imported_at", when)
        _set_meta(db, "imported_from", path.name)
        _set_meta(db, "grey_active", json.dumps(grey, ensure_ascii=False))
        bump(db)
    clear_staff_cache()
    snapshot_if_due()
    return path


def fill_briefings(path=None):
    """Copy 簡介會 from the staff workbook into mainland rows that do not have one yet."""
    if not imported():
        return 0
    with connect() as db:
        if _meta(db, "briefing_filled") == "1":
            return 0
    from payroll.staff.staff import _text, latest_staff_file

    if path is None:
        try:
            path = latest_staff_file()
        except SystemExit:
            return 0
    path = Path(path)
    if not path.exists():
        return 0
    try:
        _headers_row, people = _sheet_people(path, "內地勞工")
    except (OSError, ValueError):
        return 0
    found = {}
    for data in people:
        number = _text(data.get("員工編號"))
        code = _text(data.get("簡介會"))
        if number and code:
            found[number] = code
    updated = 0
    when = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with immediate() as db:
        if _meta(db, "briefing_filled") == "1":
            return 0
        rows = db.execute(
            "SELECT id, employee_no, data FROM staff WHERE sheet = ?",
            ("內地勞工",),
        ).fetchall()
        for row in rows:
            code = found.get(_text(row["employee_no"]))
            if not code:
                continue
            try:
                data = json.loads(row["data"] or "{}")
            except json.JSONDecodeError:
                data = {}
            if _text(data.get("簡介會")):
                continue
            data["簡介會"] = code
            db.execute(
                "UPDATE staff SET data = ?, updated_at = ? WHERE id = ?",
                (json.dumps(data, ensure_ascii=False), when, row["id"]),
            )
            updated += 1
        for sheet in ("BG & MD", "內地勞工"):
            _ensure_columns(db, sheet, ["個人電郵"])
        _ensure_columns(db, "內地勞工", ["簡介會"])
        _set_meta(db, "briefing_filled", "1")
        if updated:
            bump(db)
    if updated:
        from payroll.staff.staff import clear_staff_cache
        clear_staff_cache()
    return updated


def _person(row):
    if row is None:
        return None
    return {
        "id": row["id"],
        "sheet": row["sheet"],
        "employee_no": row["employee_no"],
        "name_zh": row["name_zh"],
        "data": json.loads(row["data"] or "{}"),
    }


def find_person(db, employee_no, name_zh, sheet=None):
    """The active row when this person has one, otherwise the earliest row."""
    from payroll.staff.staff import _text

    rows = db.execute(
        """
        SELECT id, sheet, employee_no, name_zh, data
        FROM staff
        WHERE employee_no=? AND name_zh=?
        ORDER BY CASE sheet WHEN 'BG & MD' THEN 0 WHEN '內地勞工' THEN 1 ELSE 2 END,
                 row_order, id
        """,
        (employee_no, name_zh),
    ).fetchall()
    people = [_person(row) for row in rows]
    if sheet:
        on_sheet = [item for item in people if item["sheet"] == sheet]
        if on_sheet:
            people = on_sheet
    active = [
        item for item in people
        if _text(item["data"].get("僱傭狀況")) in {"", "在職"}
    ]
    if active:
        return active[0]
    return people[0] if people else None


def _ensure_columns(db, sheet, names):
    existing = {
        row["name"]
        for row in db.execute("SELECT name FROM columns WHERE sheet=?", (sheet,))
    }
    sort = db.execute(
        "SELECT COALESCE(MAX(sort), -1) AS n FROM columns WHERE sheet=?",
        (sheet,),
    ).fetchone()["n"]
    for name in names:
        if not name or name in existing:
            continue
        sort += 1
        db.execute(
            "INSERT INTO columns(sheet, sort, name) VALUES(?, ?, ?)",
            (sheet, sort, name),
        )
        existing.add(name)


def write_person(db, action, sheet, employee_no, name_zh, clean, user, before):
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    user = user or ""
    if action == "add" or before is None:
        data = dict(clean)
        order = db.execute(
            "SELECT COALESCE(MAX(row_order), 0) + 1 AS n FROM staff WHERE sheet=?",
            (sheet,),
        ).fetchone()["n"]
        db.execute(
            """
            INSERT INTO staff(
                sheet, row_order, employee_no, name_zh, data, updated_at, updated_by
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sheet, order, employee_no, name_zh,
                json.dumps(data, ensure_ascii=False), now, user,
            ),
        )
        _ensure_columns(db, sheet, data.keys())
        return
    data = dict(before["data"])
    data.update(clean)
    db.execute(
        """
        UPDATE staff
        SET employee_no=?, name_zh=?, data=?, updated_at=?, updated_by=?
        WHERE id=?
        """,
        (
            employee_no, name_zh, json.dumps(data, ensure_ascii=False),
            now, user, before["id"],
        ),
    )
    _ensure_columns(db, before["sheet"], data.keys())


def write_changes(db, rows):
    db.executemany(
        """
        INSERT INTO changes(
            time, user, employee_no, name_zh, sheet, action, field, old, new
        ) VALUES (
            :time, :user, :employee_no, :name_zh, :sheet, :action, :field, :old, :new
        )
        """,
        rows,
    )


def records():
    if not db_path().exists():
        return []
    with connect() as db:
        rows = db.execute(
            """
            SELECT sheet, employee_no, name_zh, data, row_order
            FROM staff
            ORDER BY CASE sheet WHEN 'BG & MD' THEN 0 WHEN '內地勞工' THEN 1 ELSE 2 END,
                     row_order, id
            """
        ).fetchall()
    return [
        {
            "sheet": row["sheet"],
            "employee_no": row["employee_no"],
            "name_zh": row["name_zh"],
            "row_order": row["row_order"],
            "data": json.loads(row["data"] or "{}"),
        }
        for row in rows
    ]


def grey_rows():
    if not db_path().exists():
        return []
    with connect() as db:
        raw = _meta(db, "grey_active")
    if not raw:
        return []
    try:
        return list(json.loads(raw))
    except json.JSONDecodeError:
        return []


def option_map():
    """Dropdowns from Sheet2, plus any value already stored on a person."""
    from payroll.staff.staff import _OPTION_COLUMNS, _text

    names = list(_OPTION_COLUMNS.values())
    found = {name: [] for name in names}
    if not db_path().exists():
        return found
    with connect() as db:
        rows = db.execute(
            "SELECT name, value FROM options ORDER BY sort, value"
        ).fetchall()
    for row in rows:
        if row["name"] in found and row["value"] not in found[row["name"]]:
            found[row["name"]].append(row["value"])
    for item in records():
        data = item["data"]
        for name in names:
            text = _text(data.get(name))
            if text and text not in found[name]:
                found[name].append(text)
    return found


def change_rows(employee_no=None):
    if not db_path().exists():
        return []
    sql = (
        "SELECT time, user, employee_no, name_zh, sheet, action, field, old, new "
        "FROM changes"
    )
    parameters = ()
    if employee_no is not None:
        sql += " WHERE employee_no=?"
        parameters = (employee_no,)
    sql += " ORDER BY id"
    with connect() as db:
        rows = db.execute(sql, parameters).fetchall()
    return [dict(row) for row in rows]


def last_updated():
    if not db_path().exists():
        return None
    with connect() as db:
        row = db.execute("SELECT MAX(updated_at) AS t FROM staff").fetchone()
    if not row or not row["t"]:
        return None
    text = str(row["t"]).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _headers(db, sheet):
    rows = db.execute(
        "SELECT name FROM columns WHERE sheet=? ORDER BY sort",
        (sheet,),
    ).fetchall()
    names = [row["name"] for row in rows if row["name"]]
    return names or ["員工編號", "中文姓名"]


def export_workbook(role, group_of):
    """Staff_info bytes. Office bank details are blank for anyone who is not an admin."""
    from io import BytesIO

    from openpyxl import Workbook

    from payroll.core.access import can_see_person_pay, office_numbers
    from payroll.staff.staff import STAFF_SHEETS, _OPTION_COLUMNS

    people = records()
    office = office_numbers()
    with connect() as db:
        headers = {sheet: _headers(db, sheet) for sheet in STAFF_SHEETS}
        option_rows = db.execute(
            "SELECT name, value FROM options ORDER BY sort, value"
        ).fetchall()
    book = Workbook()
    first = True
    for sheet in STAFF_SHEETS:
        grid = book.active if first else book.create_sheet(sheet)
        first = False
        grid.title = sheet
        names = headers[sheet]
        grid.append(names)
        for person in people:
            if person["sheet"] != sheet:
                continue
            data = dict(person["data"])
            group = ""
            if group_of is not None:
                group = group_of(
                    data.get("部門", ""),
                    data.get("就業形式", ""),
                    data.get("職位", ""),
                    sheet,
                ) or ""
            number = str(person.get("employee_no") or data.get("員工編號") or "").strip()
            if not can_see_person_pay({"group": group, "employee_no": number}, role, office):
                data["銀行賬號"] = ""
                data["銀行名稱"] = ""
            grid.append([data.get(name, "") for name in names])
    lists = book.create_sheet("Sheet2")
    grouped = {name: [] for name in _OPTION_COLUMNS.values()}
    for row in option_rows:
        if row["name"] in grouped and row["value"] not in grouped[row["name"]]:
            grouped[row["name"]].append(row["value"])
    for index, name in _OPTION_COLUMNS.items():
        for offset, value in enumerate(grouped.get(name, [])):
            lists.cell(offset + 1, index + 1, value)
    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def snapshot_dir():
    from payroll.core.config import home
    return home() / "data" / "staff_db_backups"


def list_snapshots():
    folder = snapshot_dir()
    if not folder.is_dir():
        return []
    copies = [path for path in folder.glob("staff_*.db") if path.is_file()]
    return sorted(copies, key=lambda item: item.stat().st_mtime, reverse=True)


def snapshot_if_due():
    """Push canonical Drive sync copy + keep daily 30-day backups on the payroll drive."""
    try:
        from payroll.core.db_sync import schedule_push
        from payroll.core.settings import actor

        schedule_push(
            "staff",
            db_path(),
            _staff_watermark,
            delay_s=0.3,
            updated_by=actor(),
            env_overrides=("GRAINHR_DB", "PAYROLL_STAFF"),
        )
    except Exception:
        pass
    try:
        return _snapshot_if_due()
    except (OSError, sqlite3.Error):
        return None


def _snapshot_if_due():
    folder = snapshot_dir()
    folder.mkdir(parents=True, exist_ok=True)
    copies = [path for path in folder.glob("staff_*.db") if path.is_file()]
    if copies:
        newest = max(copies, key=lambda item: item.stat().st_mtime)
        if datetime.now().timestamp() - newest.stat().st_mtime < 24 * 60 * 60:
            return newest
    dest = folder / f"staff_{date.today():%Y%m%d}.db"
    if dest.exists():
        dest = folder / f"staff_{datetime.now():%Y%m%d_%H%M%S}.db"
    source = sqlite3.connect(db_path())
    target = sqlite3.connect(dest)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    _trim_snapshots(folder, 30)
    return dest


def _trim_snapshots(folder, keep):
    copies = sorted(
        [path for path in folder.glob("staff_*.db") if path.is_file()],
        key=lambda item: item.stat().st_mtime,
    )
    while len(copies) > keep:
        copies.pop(0).unlink(missing_ok=True)


def restore_snapshot(backup):
    """Replace the live database with one snapshot from the backup folder."""
    backup = Path(backup).resolve()
    folder = snapshot_dir().resolve()
    live = db_path()
    if (
        not backup.is_file()
        or folder not in backup.parents
        or backup.suffix.lower() != ".db"
        or not backup.name.startswith("staff_")
        or backup == live.resolve()
    ):
        raise SystemExit("只能還原系統裡的備份。")
    live.parent.mkdir(parents=True, exist_ok=True)
    source = sqlite3.connect(backup)
    target = sqlite3.connect(live)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    for suffix in ("-wal", "-shm"):
        Path(str(live) + suffix).unlink(missing_ok=True)
    with immediate() as db:
        bump(db)
    from payroll.staff.staff import clear_staff_cache
    clear_staff_cache()
    return live
