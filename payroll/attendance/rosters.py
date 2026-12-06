"""Copy the month's shop rosters from the Excel folder the Apps Script fills."""

import re
import zipfile
from pathlib import Path

from openpyxl import load_workbook

from payroll.core.config import roster_copy_dir, roster_sources


class RosterProblem(Exception):
    def __init__(self, messages):
        super().__init__("\n".join(messages))
        self.messages = messages


def _has_month_sheet(path, sheet_name):
    try:
        book = load_workbook(path, read_only=True)
    except (OSError, KeyError, ValueError, zipfile.BadZipFile):
        return False
    try:
        return any(name.strip() == sheet_name for name in book.sheetnames)
    finally:
        book.close()


def _compact(text):
    """Spaces and underscores are not part of the roster name."""
    return re.sub(r"[\s_]+", "", str(text)).casefold()


def roster_copy_dirs():
    """Every roster inbox that exists. company.toml may list more than one."""
    from payroll.core.settings import paths_for

    found = [Path(path) for path in paths_for("roster_copies")]
    if found:
        return found
    copy_dir = roster_copy_dir()
    if copy_dir:
        return [Path(copy_dir)]
    return []


def _empty(path):
    """A Google export that failed half way leaves a 0-byte Excel. Treat it as missing."""
    try:
        return path.stat().st_size == 0
    except OSError:
        return True


def _matches(shop_dir, file_name):
    folder = Path(shop_dir)
    if not folder.exists() or not folder.is_dir():
        return []
    want = _compact(file_name)
    found = []
    for path in folder.glob("*.xlsx"):
        if path.name.startswith("~$") or _empty(path):
            continue
        stem = path.stem
        if stem == file_name or stem.startswith(file_name + " "):
            found.append(path)
            continue
        got = _compact(stem)
        if got == want or got.startswith(want):
            found.append(path)
    return found


def _candidate_dirs(roots, shop, extras=()):
    """Shop subfolder and loose files at the top of each inbox, then extra folders."""
    folders = []
    for root in roots:
        if root is None:
            continue
        root = Path(root)
        folders.append(root / shop)
        folders.append(root)
    for folder in extras:
        if folder is not None:
            folders.append(Path(folder))
    return folders


def matching_rosters(folders, file_name):
    found = []
    seen = set()
    for folder in folders:
        for path in _matches(folder, file_name):
            key = str(path).lower()
            if key in seen:
                continue
            seen.add(key)
            found.append(path)
    return found


def newest_roster(matches, file_name):
    """The latest file. An exact name wins when two files were saved together."""
    if not matches:
        return None

    def rank(path):
        try:
            modified = path.stat().st_mtime
        except OSError:
            modified = 0
        exact = 1 if path.stem == file_name else 0
        return (modified, exact)

    return max(matches, key=rank)


def locate_roster(shop, file_name, roots, extras=()):
    return newest_roster(matching_rosters(_candidate_dirs(roots, shop, extras), file_name), file_name)


def _search_roots(source):
    if source is not None:
        return [Path(source)]
    return roster_copy_dirs()


def copy_rosters(info, source=None, destination=None):
    """Copy the shop rosters into the month folder. Stop with every problem listed."""
    roots = _search_roots(source)
    destination = Path(destination) if destination else info["rosters"]
    if not any(root.exists() for root in roots):
        shown = roots[0] if roots else roster_copy_dir()
        raise SystemExit(
            f"找不到更表副本：{shown}。請先在 script.google.com 貼上 google/copy_rosters.gs，"
            "按執行並允許一次，然後等待 Drive 同步。"
        )
    stamped = False
    for root in roots:
        stamp = root / "_copied_at.txt"
        if stamp.exists():
            print(stamp.read_text(encoding="utf-8").strip())
            stamped = True
            break
    if not stamped and roots:
        print(f"{roots[0]} 沒有複製時間。如果更表看起來舊了，請再執行 google/copy_rosters.gs。")
    year, token = info["year"], info["month_token"]
    problems = []
    planned = []
    for folder, pattern, shop in roster_sources():
        file_name = pattern.format(year=year, mon=token)
        chosen = locate_roster(shop, file_name, roots)
        if chosen is None:
            problems.append(f"{shop}：找不到更表 {file_name}")
            continue
        if not _has_month_sheet(chosen, info["sheet"]):
            problems.append(f"{shop}：{file_name} 沒有工作表 {info['sheet']}")
            continue
        planned.append((shop, chosen, destination / shop / f"{file_name}.xlsx"))
    if problems:
        raise RosterProblem(problems)
    saved = []
    for shop, source_file, target in planned:
        target.parent.mkdir(parents=True, exist_ok=True)
        for old in target.parent.glob("*.xlsx"):
            if not old.name.startswith("~$"):
                old.unlink()
        from payroll.core.excel_io import copy_file
        copy_file(source_file, target)
        saved.append(target)
    return saved


def roster_status(info, source=None):
    """What the app shows before Check copies the files."""
    roots = _search_roots(source)
    copied = ""
    for root in roots:
        stamp = root / "_copied_at.txt"
        if not stamp.exists():
            continue
        lines = stamp.read_text(encoding="utf-8").splitlines()
        copied = lines[0] if lines else ""
        break
    rows = []
    if not any(root.exists() for root in roots):
        for folder, pattern, shop in roster_sources():
            rows.append({"店鋪": shop, "狀態": "缺少", "檔案": "未有副本資料夾"})
        return copied, rows
    year, token = info["year"], info["month_token"]
    for folder, pattern, shop in roster_sources():
        file_name = pattern.format(year=year, mon=token)
        chosen = locate_roster(shop, file_name, roots)
        if chosen is None:
            state = "缺少"
        elif not _has_month_sheet(chosen, info["sheet"]):
            state = "沒有月份工作表"
        else:
            state = "已找到"
        rows.append({"店鋪": shop, "狀態": state, "檔案": file_name})
    return copied, rows


def oldest_roster_file(source=None):
    """When the inbox Excel was last written. 更新更表 copies this file, not the Google sheet."""
    roots = _search_roots(source)
    times = []
    for root in roots:
        if not root.exists():
            continue
        for path in root.rglob("*.xlsx"):
            if path.name.startswith("~$"):
                continue
            times.append(path.stat().st_mtime)
    if not times:
        return None
    from datetime import datetime
    return datetime.fromtimestamp(min(times))
