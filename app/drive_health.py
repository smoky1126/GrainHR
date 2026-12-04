"""Whether the Google Drive mount can be read. A page checks this at most once a minute."""

import threading
import time

NOTE = "Google Drive 暫時連不上，顯示上次的資料。"

_CACHE = {"at": 0.0, "ok": True}


def probe(check, timeout=2):
    """False when check raises, or when it is still running after timeout."""
    outcome = {"ok": True}

    def run():
        try:
            check()
        except OSError:
            outcome["ok"] = False

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        return False
    return outcome["ok"]


def drive_ok():
    """True on a PC, and on the server when the mount answers within two seconds."""
    import os
    from pathlib import Path

    now = time.monotonic()
    if now - _CACHE["at"] < 60:
        return _CACHE["ok"]
    if os.name == "nt" or os.environ.get("PAYROLL_DEMO") == "1":
        _CACHE.update(at=now, ok=True)
        return True
    from payroll.core.settings import server_settings
    root = str((server_settings().get("linux_root") or "")).strip()
    if not root:
        _CACHE.update(at=now, ok=True)
        return True
    ok = probe(lambda: Path(root).stat())
    _CACHE.update(at=now, ok=ok)
    return ok


def notice():
    """The banner text, or '' when the mount is readable."""
    if drive_ok():
        return ""
    return NOTE


def reset():
    """Forget the last check. Tests use this."""
    _CACHE.update(at=0.0, ok=True)
