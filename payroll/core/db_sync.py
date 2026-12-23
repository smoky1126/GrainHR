"""Automatic cross-machine SQLite coherence via Google Drive (safe atomic copy, never locks on Drive).

Local SQLite databases (`staff.db`, `roster.db`) MUST stay on local disk because Google Drive mounts
do not support POSIX/Windows SQLite file locks. To keep every machine (VM, desktop, backup host)
automatically coherent without manual syncing:

1. **Pull-before-open (`pull_if_newer`)**: Throttled every ~20s per DB; reads a ~200-byte JSON
   watermark (`PAYROLL_HOME/data/sync/<name>_latest.json`, with fallback to `<name>_db_backups/`).
   If remote has a strictly newer content watermark than local, copies to a local temp file,
   verifies `PRAGMA integrity_check == 'ok'`, and atomically swaps it into place.
2. **Push-after-write (`schedule_push` / `push_now`)**: Debounced background upload using
   `sqlite3.backup()` -> local temp file -> atomic replace on Drive. Refuses to overwrite Drive if
   remote already has a strictly newer content watermark (prevents stale machines from clobbering
   newer live edits!).

Automatically disabled for unit tests (`_tmp`, `GRAINHR_DB`, `GRAINHR_ROSTER_DB`, `GRAINHR_SYNC_DISABLED=1`).
"""

from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import threading
import time

from payroll.core.config import CODE_ROOT, home as payroll_home

_LOCK = threading.Lock()
_LAST_PULL = {}  # (name, str(local_path)) -> monotonic timestamp
_PENDING_TIMERS = {}  # (name, str(local_path)) -> threading.Timer
_IN_SYNC = threading.local()


def _is_test_isolated(local_path, env_overrides=()):
    """Never touch Google Drive during unit tests or explicit DB overrides."""
    if os.environ.get("GRAINHR_SYNC_DISABLED", "").strip() in {"1", "true", "yes"}:
        return True
    for var in env_overrides:
        if os.environ.get(var, "").strip():
            return True
    try:
        Path(local_path).resolve().relative_to((CODE_ROOT / "_tmp").resolve())
        return True
    except ValueError:
        pass
    try:
        payroll_home().resolve().relative_to((CODE_ROOT / "_tmp").resolve())
        return True
    except ValueError:
        pass
    return False


def _default_sync_dir():
    return payroll_home() / "data" / "sync"


def _meta_path(sync_dir, name):
    return Path(sync_dir) / f"{name}_latest.json"


def _db_remote_path(sync_dir, name):
    return Path(sync_dir) / f"{name}_latest.db"


def _read_remote_meta(sync_dir, name):
    mp = _meta_path(sync_dir, name)
    if not mp.is_file():
        return None
    try:
        data = json.loads(mp.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("watermark") is not None:
            return data
    except (OSError, ValueError):
        return None
    return None


def _compare_key(watermark, revision=0):
    return (str(watermark or "").strip(), int(revision or 0))


def _integrity_ok(sqlite_path):
    try:
        with closing(sqlite3.connect(str(sqlite_path), timeout=5.0)) as conn:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            return bool(row and str(row[0]).lower() == "ok")
    except sqlite3.Error:
        return False


def _safe_watermark(path, watermark_fn):
    if not Path(path).is_file():
        return ("", 0, 0)
    try:
        res = watermark_fn(Path(path))
        if isinstance(res, tuple) and len(res) >= 3:
            return (str(res[0] or "").strip(), int(res[1] or 0), int(res[2] or 0))
        if isinstance(res, tuple) and len(res) == 2:
            return (str(res[0] or "").strip(), int(res[1] or 0), 0)
        return (str(res or "").strip(), 0, 0)
    except Exception:
        return ("", 0, 0)


def _atomic_replace_local_db(src_tmp, local_path):
    local_path = Path(local_path)
    local_path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("-wal", "-shm"):
        side = Path(str(local_path) + suffix)
        try:
            if side.exists():
                side.unlink()
        except OSError:
            pass
    os.replace(str(src_tmp), str(local_path))


def _pull_file_verified(remote_db, local_path, watermark_fn, local_key):
    """Copy remote DB to a local temp file, verify SQLite integrity & newer watermark, then swap."""
    local_path = Path(local_path)
    local_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_local = local_path.with_name(f"{local_path.name}.sync_pull_{os.getpid()}.tmp")
    try:
        shutil.copy2(str(remote_db), str(tmp_local))
        if not _integrity_ok(tmp_local):
            return False
        rem_wm, rem_rev, rem_rows = _safe_watermark(tmp_local, watermark_fn)
        rem_key = _compare_key(rem_wm, rem_rev)
        # Never replace a populated local DB with an empty or older DB
        if rem_rows == 0 and local_key[0]:
            return False
        if rem_key <= local_key:
            return False
        _atomic_replace_local_db(tmp_local, local_path)
        return True
    except (OSError, sqlite3.Error):
        return False
    finally:
        try:
            if tmp_local.exists():
                tmp_local.unlink()
        except OSError:
            pass


def pull_if_newer(
    name,
    local_path,
    watermark_fn,
    *,
    fallback_backup_dir=None,
    fallback_glob="",
    min_interval_s=20.0,
    sync_dir=None,
    env_overrides=(),
    force=False,
):
    """Pull a strictly newer shared copy from Drive onto `local_path` if available.

    Returns True iff `local_path` was updated from Drive.
    """
    if getattr(_IN_SYNC, "busy", False):
        return False
    if sync_dir is None and _is_test_isolated(local_path, env_overrides=env_overrides):
        return False

    local_path = Path(local_path)
    key = (str(name), str(local_path))
    now_m = time.monotonic()
    with _LOCK:
        last = _LAST_PULL.get(key, 0.0)
        if not force and local_path.exists() and (now_m - last) < float(min_interval_s):
            return False
        _LAST_PULL[key] = now_m

    _IN_SYNC.busy = True
    try:
        sdir = Path(sync_dir) if sync_dir is not None else _default_sync_dir()
        loc_wm, loc_rev, _loc_rows = _safe_watermark(local_path, watermark_fn)
        loc_key = _compare_key(loc_wm, loc_rev)

        # 1. Check canonical Drive sync pointer (<name>_latest.json + <name>_latest.db)
        meta = _read_remote_meta(sdir, name)
        rem_db = _db_remote_path(sdir, name)
        if meta and rem_db.is_file():
            rem_key = _compare_key(meta.get("watermark"), meta.get("revision"))
            if rem_key > loc_key:
                return _pull_file_verified(rem_db, local_path, watermark_fn, loc_key)
            return False

        # 2. Bootstrap fallback: if no canonical sync file exists yet, inspect newest daily backup
        if fallback_backup_dir and fallback_glob:
            bdir = Path(fallback_backup_dir)
            if bdir.is_dir():
                cands = sorted(
                    [p for p in bdir.glob(fallback_glob) if p.is_file()],
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
                if cands:
                    return _pull_file_verified(cands[0], local_path, watermark_fn, loc_key)
        return False
    except Exception:
        return False
    finally:
        _IN_SYNC.busy = False


def push_now(
    name,
    local_path,
    watermark_fn,
    *,
    updated_by="",
    sync_dir=None,
    env_overrides=(),
):
    """Push a clean SQLite backup of `local_path` to Drive sync dir unless remote is already newer.

    Returns True iff Drive was updated.
    """
    if getattr(_IN_SYNC, "busy", False):
        return False
    if sync_dir is None and _is_test_isolated(local_path, env_overrides=env_overrides):
        return False

    local_path = Path(local_path)
    if not local_path.is_file():
        return False

    _IN_SYNC.busy = True
    tmp_local = local_path.with_name(f"{local_path.name}.sync_push_{os.getpid()}.tmp")
    try:
        sdir = Path(sync_dir) if sync_dir is not None else _default_sync_dir()
        sdir.mkdir(parents=True, exist_ok=True)

        # Create clean, self-contained SQLite snapshot on local disk first (zero Drive locking!)
        with closing(sqlite3.connect(str(local_path), timeout=15.0)) as src_conn:
            with closing(sqlite3.connect(str(tmp_local), timeout=15.0)) as dst_conn:
                src_conn.backup(dst_conn)

        loc_wm, loc_rev, loc_rows = _safe_watermark(tmp_local, watermark_fn)
        loc_key = _compare_key(loc_wm, loc_rev)
        if not loc_wm and loc_rows == 0:
            return False

        # Stale-overwrite guard: never clobber a strictly newer remote DB on Drive!
        meta = _read_remote_meta(sdir, name)
        if meta:
            rem_key = _compare_key(meta.get("watermark"), meta.get("revision"))
            if rem_key > loc_key:
                return False

        rem_db = _db_remote_path(sdir, name)
        rem_db_tmp = sdir / f"{name}_latest.{os.getpid()}.tmp"
        shutil.copy2(str(tmp_local), str(rem_db_tmp))
        os.replace(str(rem_db_tmp), str(rem_db))

        payload = {
            "db_name": str(name),
            "watermark": loc_wm,
            "revision": int(loc_rev),
            "row_count": int(loc_rows),
            "synced_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "updated_by": str(updated_by or ""),
            "host": socket.gethostname(),
        }
        mp = _meta_path(sdir, name)
        mp_tmp = sdir / f"{name}_latest.{os.getpid()}.json.tmp"
        mp_tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(str(mp_tmp), str(mp))
        return True
    except (OSError, sqlite3.Error):
        return False
    finally:
        _IN_SYNC.busy = False
        try:
            if tmp_local.exists():
                tmp_local.unlink()
        except OSError:
            pass


def schedule_push(
    name,
    local_path,
    watermark_fn,
    *,
    delay_s=1.0,
    updated_by="",
    sync_dir=None,
    env_overrides=(),
):
    """Debounced background push so rapid UI edits stay instant and upload one clean snapshot."""
    if sync_dir is None and _is_test_isolated(local_path, env_overrides=env_overrides):
        return
    key = (str(name), str(Path(local_path)))

    def _run():
        with _LOCK:
            _PENDING_TIMERS.pop(key, None)
        push_now(
            name,
            local_path,
            watermark_fn,
            updated_by=updated_by,
            sync_dir=sync_dir,
            env_overrides=env_overrides,
        )

    with _LOCK:
        old = _PENDING_TIMERS.pop(key, None)
        if old is not None:
            old.cancel()
        timer = threading.Timer(float(delay_s), _run)
        timer.daemon = True
        _PENDING_TIMERS[key] = timer
        timer.start()
