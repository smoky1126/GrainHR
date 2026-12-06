"""Several people can edit one month. Old lock files are only cleared on logout."""

from datetime import datetime


def _path(info):
    return info["system"] / "使用中.txt"


def _user():
    from app.auth import active_user
    return active_user()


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
