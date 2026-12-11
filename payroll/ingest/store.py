"""grainhr.db, next to the staff database. Pages read it. The worker writes it."""

import json
import os
import pickle
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path


class Busy(RuntimeError):
    """Another update is already running."""


def db_path():
    override = os.environ.get("GRAINHR_DATA", "").strip()
    if override:
        return Path(override)
    from payroll.staff.store import db_path as staff_db

    return staff_db().with_name("grainhr.db")


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


_local = threading.local()
_schema_ready = set()


class _Held:
    """A connection kept for this thread. close() leaves it open for the next call."""

    def __init__(self, db):
        self._db = db

    def close(self):
        return None

    def __getattr__(self, name):
        return getattr(self._db, name)


def _connect(create=True):
    path = db_path()
    key = str(path)
    held = getattr(_local, "conn", None)
    if held is not None and getattr(_local, "key", None) == key:
        return _Held(held)
    if held is not None:
        try:
            held.close()
        except sqlite3.Error:
            pass
        _local.conn = None
    if not create and not path.exists():
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA busy_timeout=30000")
    if key not in _schema_ready:
        _schema(db)
        _schema_ready.add(key)
    _local.conn = db
    _local.key = key
    return _Held(db)


def _schema(db):
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS files (
            path TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            size INTEGER NOT NULL,
            mtime_ns INTEGER NOT NULL,
            ingested_at TEXT NOT NULL
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS punches (
            month TEXT NOT NULL,
            name TEXT NOT NULL,
            day TEXT NOT NULL,
            payload TEXT NOT NULL,
            PRIMARY KEY (month, name, day)
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS punch_names (
            month TEXT NOT NULL,
            name TEXT NOT NULL,
            PRIMARY KEY (month, name)
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS roster_cells (
            month TEXT NOT NULL,
            shop TEXT NOT NULL,
            name TEXT NOT NULL,
            day TEXT NOT NULL,
            roster TEXT NOT NULL,
            PRIMARY KEY (month, shop, name, day)
        )
        """
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS roster_day ON roster_cells(month, day)"
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS pay_rows (
            month TEXT NOT NULL,
            employee_no TEXT NOT NULL,
            payload TEXT NOT NULL,
            PRIMARY KEY (month, employee_no)
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS leave_taken (
            year INTEGER NOT NULL,
            month INTEGER NOT NULL,
            name TEXT NOT NULL,
            days REAL NOT NULL,
            through_month INTEGER NOT NULL,
            PRIMARY KEY (year, month, name)
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS blobs (
            kind TEXT NOT NULL,
            month TEXT NOT NULL,
            book TEXT NOT NULL DEFAULT '',
            payload BLOB NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (kind, month, book)
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS adjustment_meta (
            path TEXT PRIMARY KEY,
            month TEXT NOT NULL,
            book TEXT NOT NULL,
            payload TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS adjustment_lines (
            path TEXT NOT NULL,
            staff_id TEXT NOT NULL,
            payload TEXT NOT NULL,
            PRIMARY KEY (path, staff_id)
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS adjustment_dirty (
            path TEXT PRIMARY KEY,
            month TEXT NOT NULL,
            book TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_rows (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            payload TEXT NOT NULL,
            exported INTEGER NOT NULL DEFAULT 0
        )
        """
    )


def meta_get(key):
    db = _connect(create=False)
    if db is None:
        return ""
    try:
        row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    finally:
        db.close()
    return "" if row is None else str(row["value"])


def meta_set(key, value):
    db = _connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, "" if value is None else str(value)),
        )
        db.execute("COMMIT")
    except BaseException:
        try:
            db.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        db.close()


def meta_keys(prefix):
    db = _connect(create=False)
    if db is None:
        return []
    try:
        rows = db.execute("SELECT key FROM meta WHERE key LIKE ? ESCAPE '\\'", (
            prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%",
        )).fetchall()
    finally:
        db.close()
    return [str(row["key"]) for row in rows]


def meta_delete(key):
    db = _connect(create=False)
    if db is None:
        return
    try:
        db.execute("DELETE FROM meta WHERE key = ?", (key,))
    finally:
        db.close()


def revision():
    return meta_get("revision") or "0"


def bump():
    current = int(revision() or "0")
    meta_set("revision", str(current + 1))
    return current + 1


def save_json(key, value):
    meta_set(key, json.dumps(value, ensure_ascii=False))


def load_json(key):
    text = meta_get(key)
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def checked_age():
    """Seconds since the worker last finished. None when it has never run."""
    text = meta_get("checked_at") or meta_get("worker_at")
    if not text:
        return None
    try:
        when = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return (datetime.now() - when).total_seconds()


def file_stamp(path):
    target = Path(path)
    try:
        stat = target.stat()
    except OSError:
        return None
    return (int(stat.st_mtime_ns), int(stat.st_size))


def file_changed(path):
    """True when the file is new or its size or save time changed."""
    stamp = file_stamp(path)
    if stamp is None:
        return False
    db = _connect(create=False)
    if db is None:
        return True
    try:
        row = db.execute(
            "SELECT size, mtime_ns FROM files WHERE path = ?", (str(Path(path)),)
        ).fetchone()
    finally:
        db.close()
    if row is None:
        return True
    return (int(row["mtime_ns"]), int(row["size"])) != stamp


def mark_file(path, kind):
    stamp = file_stamp(path)
    if stamp is None:
        return
    mtime_ns, size = stamp
    db = _connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            """
            INSERT INTO files(path, kind, size, mtime_ns, ingested_at)
            VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET
                kind = excluded.kind,
                size = excluded.size,
                mtime_ns = excluded.mtime_ns,
                ingested_at = excluded.ingested_at
            """,
            (str(Path(path)), kind, size, mtime_ns, _now()),
        )
        db.execute("COMMIT")
    except BaseException:
        try:
            db.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        db.close()


def _ready(key):
    return meta_get(key) == "1"


def _mark_ready(key):
    meta_set(key, "1")


def save_punches(month, punches):
    names = sorted(str(name) for name in (punches.get("__names__") or ()) if str(name))
    rows = []
    for key, value in punches.items():
        if not isinstance(key, tuple) or len(key) != 2:
            continue
        rows.append((month, str(key[0]), str(key[1]), json.dumps(value, ensure_ascii=False)))
    db = _connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM punches WHERE month = ?", (month,))
        db.execute("DELETE FROM punch_names WHERE month = ?", (month,))
        db.executemany(
            "INSERT INTO punches(month, name, day, payload) VALUES(?, ?, ?, ?)", rows
        )
        db.executemany(
            "INSERT INTO punch_names(month, name) VALUES(?, ?)",
            [(month, name) for name in names],
        )
        db.execute(
            "INSERT INTO meta(key, value) VALUES(?, '1') ON CONFLICT(key) DO UPDATE SET value = '1'",
            (f"punch_ready:{month}",),
        )
        db.execute("COMMIT")
    except BaseException:
        try:
            db.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        db.close()


def punches_ready(month):
    return _ready(f"punch_ready:{month}")


def punches_include_clocks(month):
    """False when saved punches predate the full clock list and should be read again."""
    if not punches_ready(month):
        return False
    db = _connect(create=False)
    if db is None:
        return False
    try:
        row = db.execute(
            "SELECT payload FROM punches WHERE month = ? LIMIT 1", (month,)
        ).fetchone()
    finally:
        db.close()
    if row is None:
        return True
    try:
        payload = json.loads(row["payload"])
    except json.JSONDecodeError:
        return False
    return isinstance(payload, dict) and "clocks" in payload


def punches_for(month):
    """The load_daka shape, or None when this month has not been imported."""
    if not punches_ready(month):
        return None
    db = _connect(create=False)
    if db is None:
        return None
    try:
        found = {}
        for row in db.execute(
            "SELECT name, day, payload FROM punches WHERE month = ?", (month,)
        ):
            try:
                payload = json.loads(row["payload"])
            except json.JSONDecodeError:
                payload = {}
            found[(row["name"], row["day"])] = payload
        names = {row["name"] for row in db.execute(
            "SELECT name FROM punch_names WHERE month = ?", (month,)
        )}
    finally:
        db.close()
    found["__names__"] = names
    return found


def punch_stamp_matches(month, path):
    if not punches_ready(month):
        return False
    stamp = file_stamp(path)
    if stamp is None:
        return False
    db = _connect(create=False)
    if db is None:
        return False
    try:
        row = db.execute(
            "SELECT size, mtime_ns FROM files WHERE path = ?", (str(Path(path)),)
        ).fetchone()
    finally:
        db.close()
    if row is None:
        return False
    return (int(row["mtime_ns"]), int(row["size"])) == stamp


def save_roster(month, rows):
    payload = [
        (month, str(row.get("shop") or ""), str(row.get("name") or ""),
         str(row.get("date") or ""), str(row.get("roster") or ""))
        for row in rows
        if row.get("name") and row.get("date")
    ]
    db = _connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM roster_cells WHERE month = ?", (month,))
        db.executemany(
            """
            INSERT INTO roster_cells(month, shop, name, day, roster)
            VALUES(?, ?, ?, ?, ?)
            """,
            payload,
        )
        db.execute(
            "INSERT INTO meta(key, value) VALUES(?, '1') ON CONFLICT(key) DO UPDATE SET value = '1'",
            (f"roster_ready:{month}",),
        )
        db.execute("COMMIT")
    except BaseException:
        try:
            db.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        db.close()


def roster_ready(month):
    return _ready(f"roster_ready:{month}")


def load_roster(month):
    """Every stored roster cell for the month, or None when this month was never imported."""
    if not roster_ready(month):
        return None
    db = _connect(create=False)
    if db is None:
        return None
    try:
        rows = db.execute(
            """
            SELECT shop, name, day, roster FROM roster_cells
            WHERE month = ?
            """,
            (month,),
        ).fetchall()
    finally:
        db.close()
    return [
        {"shop": row["shop"], "name": row["name"], "date": row["day"], "roster": row["roster"]}
        for row in rows
    ]


def roster_day(month, day):
    """Cells for one date. Empty when that date has no shift. None when not imported."""
    if not roster_ready(month):
        return None
    db = _connect(create=False)
    if db is None:
        return None
    try:
        rows = db.execute(
            """
            SELECT shop, name, day, roster FROM roster_cells
            WHERE month = ? AND day = ?
            """,
            (month, day),
        ).fetchall()
    finally:
        db.close()
    return [
        {"shop": row["shop"], "name": row["name"], "date": row["day"], "roster": row["roster"]}
        for row in rows
    ]


def save_pay(month, found):
    db = _connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM pay_rows WHERE month = ?", (month,))
        db.executemany(
            "INSERT INTO pay_rows(month, employee_no, payload) VALUES(?, ?, ?)",
            [
                (month, str(number), json.dumps(item, ensure_ascii=False))
                for number, item in found.items()
            ],
        )
        db.execute(
            "INSERT INTO meta(key, value) VALUES(?, '1') ON CONFLICT(key) DO UPDATE SET value = '1'",
            (f"pay_ready:{month}",),
        )
        db.execute("COMMIT")
    except BaseException:
        try:
            db.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        db.close()


def load_pay(month):
    if not _ready(f"pay_ready:{month}"):
        return None
    db = _connect(create=False)
    if db is None:
        return None
    try:
        rows = db.execute(
            "SELECT employee_no, payload FROM pay_rows WHERE month = ?", (month,)
        ).fetchall()
    finally:
        db.close()
    found = {}
    for row in rows:
        try:
            found[row["employee_no"]] = json.loads(row["payload"])
        except json.JSONDecodeError:
            continue
    return found


def save_leave(year, month, totals, through):
    db = _connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "DELETE FROM leave_taken WHERE year = ? AND month = ?", (int(year), int(month))
        )
        db.executemany(
            """
            INSERT INTO leave_taken(year, month, name, days, through_month)
            VALUES(?, ?, ?, ?, ?)
            """,
            [
                (int(year), int(month), str(name), float(days), int(through))
                for name, days in totals.items()
            ],
        )
        ready = f"leave_ready:{int(year)}-{int(month):02d}"
        db.execute(
            "INSERT INTO meta(key, value) VALUES(?, '1') ON CONFLICT(key) DO UPDATE SET value = '1'",
            (ready,),
        )
        db.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (f"leave_through:{int(year)}-{int(month):02d}", str(int(through))),
        )
        db.execute("COMMIT")
    except BaseException:
        try:
            db.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        db.close()


def load_leave(year, month):
    """(name to days, last month in the workbook), or None when not imported."""
    if not _ready(f"leave_ready:{int(year)}-{int(month):02d}"):
        return None
    db = _connect(create=False)
    if db is None:
        return None
    try:
        rows = db.execute(
            """
            SELECT name, days, through_month FROM leave_taken
            WHERE year = ? AND month = ?
            """,
            (int(year), int(month)),
        ).fetchall()
    finally:
        db.close()
    if not rows:
        text = meta_get(f"leave_through:{int(year)}-{int(month):02d}")
        return {}, int(text or 0)
    through = int(rows[0]["through_month"] or 0)
    return {row["name"]: float(row["days"]) for row in rows}, through


def has_leave(year, month):
    return _ready(f"leave_ready:{int(year)}-{int(month):02d}")


def put_frame(kind, month, frame, book=""):
    blob = pickle.dumps(frame, protocol=4)
    db = _connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            """
            INSERT INTO blobs(kind, month, book, payload, updated_at)
            VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(kind, month, book) DO UPDATE SET
                payload = excluded.payload,
                updated_at = excluded.updated_at
            """,
            (kind, month, book or "", sqlite3.Binary(blob), _now()),
        )
        db.execute("COMMIT")
    except BaseException:
        try:
            db.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        db.close()


def has_frame(kind, month, book=""):
    db = _connect(create=False)
    if db is None:
        return False
    try:
        row = db.execute(
            "SELECT 1 FROM blobs WHERE kind = ? AND month = ? AND book = ?",
            (kind, month, book or ""),
        ).fetchone()
    finally:
        db.close()
    return row is not None


_FRAMES = {}


def cached_frame(kind, month, book=""):
    """The stored table. The same object is returned until the database revision changes."""
    book = book or ""
    rev = revision()
    key = (kind, str(month), book, rev)
    if key in _FRAMES:
        return _FRAMES[key]
    frame = get_frame(kind, month, book)
    for old in list(_FRAMES):
        if old[-1] != rev:
            _FRAMES.pop(old, None)
    _FRAMES[key] = frame
    return frame


def get_frame(kind, month, book=""):
    db = _connect(create=False)
    if db is None:
        return None
    try:
        row = db.execute(
            "SELECT payload FROM blobs WHERE kind = ? AND month = ? AND book = ?",
            (kind, month, book or ""),
        ).fetchone()
    finally:
        db.close()
    if row is None:
        return None
    frame = pickle.loads(row["payload"])
    if hasattr(frame, "copy"):
        return frame.copy()
    return frame


def _acquire(handle, block):
    if os.name == "nt":
        import msvcrt
        try:
            handle.seek(0)
            if handle.read(1) != b"1":
                handle.seek(0)
                handle.write(b"1")
                handle.flush()
        except OSError:
            pass
        handle.seek(0)
        mode = msvcrt.LK_LOCK if block else msvcrt.LK_NBLCK
        try:
            msvcrt.locking(handle.fileno(), mode, 1)
        except OSError as error:
            if block:
                raise
            raise Busy() from error
        return
    import fcntl
    flags = fcntl.LOCK_EX
    if not block:
        flags |= fcntl.LOCK_NB
    try:
        fcntl.flock(handle.fileno(), flags)
    except OSError as error:
        if block:
            raise
        raise Busy() from error


def _release(handle):
    if os.name == "nt":
        import msvcrt
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        return
    import fcntl
    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _adjustment_key(path):
    return str(Path(path).resolve())


def _json_cell(value):
    if value is None:
        return ""
    try:
        if value != value:
            return ""
    except TypeError:
        pass
    if hasattr(value, "item"):
        try:
            value = value.item()
        except (ValueError, AttributeError):
            pass
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def _payload(row):
    return json.dumps(
        {str(key): _json_cell(value) for key, value in row.to_dict().items()},
        ensure_ascii=False,
    )


def load_adjustments(path):
    """(lines, meta, updated_at) or None when this file has never been stored."""
    key = _adjustment_key(path)
    db = _connect(create=False)
    if db is None:
        return None
    try:
        meta = db.execute(
            "SELECT payload, updated_at FROM adjustment_meta WHERE path = ?", (key,),
        ).fetchone()
        if meta is None:
            return None
        rows = db.execute(
            "SELECT staff_id, payload FROM adjustment_lines WHERE path = ? ORDER BY staff_id",
            (key,),
        ).fetchall()
    finally:
        db.close()
    import pandas as pd
    records = [json.loads(row["payload"]) for row in rows]
    lines = pd.DataFrame(records) if records else pd.DataFrame(columns=["staff_id"])
    meta_rows = json.loads(meta["payload"])
    return lines, pd.DataFrame(meta_rows), str(meta["updated_at"])


def save_adjustments(path, month, book, lines, meta, dirty=True, updated_at=None):
    """Replace the stored lines. A dirty file is copied to Excel by the worker."""
    import pandas as pd
    key = _adjustment_key(path)
    when = f"{time.time():.6f}" if updated_at is None else str(updated_at)
    if not isinstance(lines, pd.DataFrame):
        lines = pd.DataFrame(lines)
    if not isinstance(meta, pd.DataFrame):
        meta = pd.DataFrame(meta)
    meta_payload = json.dumps(
        [{str(name): _json_cell(value) for name, value in row.items()} for row in meta.to_dict("records")],
        ensure_ascii=False,
    )
    db = _connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM adjustment_lines WHERE path = ?", (key,))
        seen = set()
        for index, row in lines.iterrows():
            staff_id = "" if row.get("staff_id") is None else str(row.get("staff_id")).strip()
            if staff_id.endswith(".0") and staff_id[:-2].lstrip("-").isdigit():
                staff_id = staff_id[:-2]
            if not staff_id or staff_id.lower() == "nan":
                staff_id = f"blank-{index}"
            if staff_id in seen:
                staff_id = f"{staff_id}-{index}"
            seen.add(staff_id)
            db.execute(
                "INSERT INTO adjustment_lines(path, staff_id, payload) VALUES(?, ?, ?)",
                (key, staff_id, _payload(row)),
            )
        db.execute(
            """
            INSERT INTO adjustment_meta(path, month, book, payload, updated_at)
            VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET
                month = excluded.month,
                book = excluded.book,
                payload = excluded.payload,
                updated_at = excluded.updated_at
            """,
            (key, month or "", book or "", meta_payload, when),
        )
        if dirty:
            db.execute(
                """
                INSERT INTO adjustment_dirty(path, month, book, updated_at)
                VALUES(?, ?, ?, ?)
                ON CONFLICT(path) DO UPDATE SET
                    month = excluded.month,
                    book = excluded.book,
                    updated_at = excluded.updated_at
                """,
                (key, month or "", book or "", when),
            )
        db.execute("COMMIT")
    except BaseException:
        try:
            db.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        db.close()
    return when


def adjustment_pending(path):
    """True while a save to these lines has not been copied out to Excel yet."""
    db = _connect(create=False)
    if db is None:
        return False
    try:
        row = db.execute(
            "SELECT 1 FROM adjustment_dirty WHERE path = ?", (_adjustment_key(path),),
        ).fetchone()
    finally:
        db.close()
    return row is not None


def dirty_adjustments():
    db = _connect(create=False)
    if db is None:
        return []
    try:
        rows = db.execute(
            "SELECT path, month, book, updated_at FROM adjustment_dirty"
        ).fetchall()
    finally:
        db.close()
    return [(row["path"], row["month"], row["book"], str(row["updated_at"])) for row in rows]


def finish_adjustment_export(path, updated_at):
    """Drop the dirty mark only if nothing newer was saved while the file was written."""
    key = _adjustment_key(path)
    now = f"{time.time():.6f}"
    db = _connect(create=False)
    if db is None:
        return
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "UPDATE adjustment_meta SET updated_at = ? WHERE path = ? AND updated_at = ?",
            (now, key, str(updated_at)),
        )
        db.execute(
            "DELETE FROM adjustment_dirty WHERE path = ? AND updated_at = ?",
            (key, str(updated_at)),
        )
        db.execute("COMMIT")
    except BaseException:
        try:
            db.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        db.close()


def append_audit(rows):
    if not rows:
        return
    db = _connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        db.executemany(
            "INSERT INTO audit_rows(payload, exported) VALUES(?, 0)",
            [(json.dumps(row, ensure_ascii=False),) for row in rows],
        )
        db.execute("COMMIT")
    except BaseException:
        try:
            db.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        db.close()


def pending_audit():
    db = _connect(create=False)
    if db is None:
        return []
    try:
        rows = db.execute(
            "SELECT id, payload FROM audit_rows WHERE exported = 0 ORDER BY id"
        ).fetchall()
    finally:
        db.close()
    return [(int(row["id"]), json.loads(row["payload"])) for row in rows]


def recent_audit(limit=2000):
    """Return audit rows stored in SQLite (both pending and recently exported), newest first."""
    db = _connect(create=False)
    if db is None:
        return []
    try:
        rows = db.execute(
            "SELECT payload FROM audit_rows ORDER BY id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        db.close()
    out = []
    for row in rows:
        try:
            out.append(json.loads(row["payload"]))
        except (TypeError, ValueError):
            continue
    return out


def mark_audit(ids):
    if not ids:
        return
    db = _connect(create=False)
    if db is None:
        return
    try:
        db.executemany("UPDATE audit_rows SET exported = 1 WHERE id = ?", [(item,) for item in ids])
    finally:
        db.close()


def snapshot_if_due():
    """Copy grainhr.db into the payroll data folder at most once a day."""
    try:
        _snapshot_if_due()
    except (OSError, sqlite3.Error):
        return None


def _snapshot_if_due():
    from payroll.core.config import home
    folder = home() / "data" / "grainhr_db_backups"
    folder.mkdir(parents=True, exist_ok=True)
    copies = [path for path in folder.glob("grainhr_*.db") if path.is_file()]
    if copies:
        newest = max(copies, key=lambda item: item.stat().st_mtime)
        if time.time() - newest.stat().st_mtime < 24 * 60 * 60:
            return newest
    dest = folder / f"grainhr_{date.today():%Y%m%d}.db"
    if dest.exists():
        dest = folder / f"grainhr_{datetime.now():%Y%m%d_%H%M%S}.db"
    source = sqlite3.connect(db_path())
    target = sqlite3.connect(dest)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    copies = sorted(
        [path for path in folder.glob("grainhr_*.db") if path.is_file()],
        key=lambda item: item.stat().st_mtime,
    )
    while len(copies) > 30:
        copies.pop(0).unlink(missing_ok=True)
    return dest


@contextmanager
def exclusive(block=True):
    """One update at a time. A page that cannot wait gets Busy."""
    path = db_path().with_name("grainhr.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    try:
        _acquire(handle, block)
        try:
            yield
        finally:
            try:
                _release(handle)
            except OSError:
                pass
    finally:
        handle.close()
