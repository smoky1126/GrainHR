"""Several people can edit one month. Old lock files are only cleared on logout."""

import os
from datetime import datetime, timedelta

IDLE = timedelta(minutes=20)
_REFRESH = timedelta(minutes=10)


def _path(info):
    return info["system"] / "使用中.txt"


def _user():
    from app.auth import current_user
    return current_user() or os.environ.get("USERNAME") or os.environ.get("USER") or "user"


def read_lock(info):
    path = _path(info)
    if not path.exists():
        return "", None
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return "", None
    owner = lines[0].strip() if lines else ""
    when = None
    if len(lines) > 1:
        try:
            when = datetime.fromisoformat(lines[1].strip())
        except ValueError:
            when = None
    return owner, when


def _fresh(when):
    return when is not None and datetime.now() - when < IDLE


def _write(path, user):
    """Create the lock only if it is absent, so two people cannot both take it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = f"{user}\n{datetime.now().isoformat(timespec='minutes')}\n"
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
    except OSError:
        path.unlink(missing_ok=True)
        return False
    return True


def _replace(path, user):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(".使用中.tmp")
    temp.write_text(
        f"{user}\n{datetime.now().isoformat(timespec='minutes')}\n",
        encoding="utf-8",
    )
    os.replace(temp, path)


def claim(info, take_over=False):
    """Several people can edit the same month. A paid month is stopped elsewhere."""
    del info, take_over
    return True, _user()


def ensure_owner(info):
    """A save is not refused because someone else also has this month open."""
    del info
    return


def release(info, user=None):
    path = _path(info)
    if not path.exists():
        return
    owner, _when = read_lock(info)
    if owner == (user or _user()):
        path.unlink(missing_ok=True)


def release_all(user=None):
    """Drop every month lock this person still holds. Used on logout."""
    from payroll.core.config import home
    user = user or _user()
    root = home() / "months"
    if not root.exists():
        return
    for path in root.glob("*/_system/使用中.txt"):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        if lines and lines[0].strip() == user:
            path.unlink(missing_ok=True)
