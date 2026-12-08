"""Who has GrainHR open. One small file per person in the shared data folder."""

import json
import os
import time
from datetime import datetime, timedelta

WINDOW = timedelta(minutes=3)
KEEP = timedelta(days=1)


def _folder():
    """Store presence on local SSD next to the database instead of the slow Drive mount."""
    try:
        from payroll.ingest.store import db_path
        folder = db_path().parent / "presence"
        folder.mkdir(parents=True, exist_ok=True)
        return folder
    except Exception:
        from payroll.core.config import home
        folder = home() / "presence"
        folder.mkdir(parents=True, exist_ok=True)
        return folder


def _safe(user):
    cleaned = "".join(ch for ch in str(user) if ch.isalnum() or ch in "._@-")
    return cleaned or "user"


def _who(user=None):
    if user:
        return user
    from app.auth import current_user
    return current_user() or os.environ.get("USERNAME") or os.environ.get("USER") or "user"


_BEAT = {}
_ACTIVE = {"at": 0.0, "rows": []}


def beat(page, month, user=None):
    """Record that this person is on a page. A fragment calls this about once a minute."""
    from payroll.core.settings import display_name, role_for

    user = _who(user)
    now = time.time()
    previous = _BEAT.get(user)
    if previous and now - previous[0] < 55 and previous[1] == (page or "", month or ""):
        return previous[2]
    where = "網頁" if os.environ.get("GRAINHR_SERVER") == "1" else (
        os.environ.get("COMPUTERNAME") or os.environ.get("HOSTNAME") or "電腦"
    )
    payload = {
        "user": user,
        "name": display_name(user),
        "role": role_for(user),
        "page": page or "",
        "month": month or "",
        "where": where,
        "time": datetime.now().isoformat(timespec="seconds"),
    }
    path = _folder() / f"{_safe(user)}.json"
    temp = path.with_name(f".{_safe(user)}.tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(temp, path)
    _purge()
    _BEAT[user] = (now, (page or "", month or ""), payload)
    _ACTIVE["at"] = 0.0
    return payload


def active(window=None):
    """People whose file was written inside the window, newest first."""
    window = WINDOW if window is None else window
    if window == WINDOW and time.time() - _ACTIVE["at"] < 30:
        return list(_ACTIVE["rows"])
    now = datetime.now()
    rows = []
    folder = _folder()
    for path in folder.glob("*.json"):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            when = datetime.fromisoformat(payload["time"])
        except (OSError, json.JSONDecodeError, KeyError, ValueError):
            continue
        if now - when <= window:
            payload["when"] = when
            rows.append(payload)
    rows.sort(key=lambda row: row["when"], reverse=True)
    if window == WINDOW:
        _ACTIVE["at"] = time.time()
        _ACTIVE["rows"] = rows
    return rows


def leave(user=None):
    """Remove this person's file. Called on logout."""
    user = _who(user)
    path = _folder() / f"{_safe(user)}.json"
    path.unlink(missing_ok=True)
    _BEAT.pop(user, None)
    _ACTIVE["at"] = 0.0


def _purge():
    cutoff = datetime.now() - KEEP
    folder = _folder()
    for path in list(folder.glob("*.json")) + list(folder.glob(".*.tmp")):
        try:
            modified = datetime.fromtimestamp(path.stat().st_mtime)
        except OSError:
            continue
        if modified < cutoff:
            path.unlink(missing_ok=True)


def ago(when, now=None):
    """A short Chinese age, such as 剛剛 or 1 分鐘前."""
    now = now or datetime.now()
    minutes = int((now - when).total_seconds() // 60)
    if minutes <= 0:
        return "剛剛"
    if minutes < 60:
        return f"{minutes} 分鐘前"
    return f"{minutes // 60} 小時前"
