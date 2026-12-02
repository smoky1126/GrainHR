"""grainhr.db, next to the staff database. Pages read it. The worker writes it."""

import json
import os
import pickle
import sqlite3
from contextlib import contextmanager
from datetime import datetime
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


def _connect(create=True):
    path = db_path()
    if not create and not path.exists():
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA busy_timeout=30000")
    _schema(db)
    return db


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
