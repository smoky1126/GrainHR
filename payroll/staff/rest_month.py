"""Rest days already written on this month's roster.

A day that is still blank is not counted. One rest day on 1 December is 1,
even when the rest of the month is not planned yet.
"""

from pathlib import Path

import pandas as pd

from payroll.staff.staff import _as_date, _text

_CACHE = {}


def known_rest(info):
    """Employee number to how many 休假 days this month's roster already has."""
    from payroll.ingest.store import revision
    key = str(info.get("key") or "")
    stamp = ("db", revision(), key)
    hit = _CACHE.get(key)
    if hit and hit[0] == stamp:
        return hit[1]
    counted = _build(info)
    _CACHE[key] = (stamp, counted)
    return counted


def rest_on_grid(rows, year, month):
    """Count 休假 under each dated column. The date row sits above the Name row."""
    found = {}
    previous = None
    header = None
    reading = False
    for row in rows:
        values = list(row)
        first = _text(values[0]) if values else ""
        if first == "Name" and previous is not None:
            header = previous
            reading = True
            previous = values
            continue
        if reading:
            if not first:
                reading = False
            else:
                days = found.setdefault(first, set())
                for index, label in enumerate(header or []):
                    day = _as_date(label)
                    if day is None or day.year != int(year) or day.month != int(month):
                        continue
                    if index < len(values) and "休假" in _text(values[index]):
                        days.add(day)
        previous = values
    return {name: len(days) for name, days in found.items()}


def _build(info):
    by_name = _from_facts(info) or _from_rosters(info)
    if not by_name:
        return {}
    return _by_employee(by_name)


def _from_facts(info):
    from payroll.ingest.store import get_frame

    frame = get_frame("facts", info["key"])
    path = info["system"] / "daily_facts.xlsx"
    if frame is None:
        if not path.exists():
            return {}
        frame = pd.read_excel(path, engine="openpyxl")
    if "name" not in frame.columns or "rest_day" not in frame.columns:
        return {}
    found = {}
    for _, row in frame.iterrows():
        name = _text(row.get("name"))
        if not name:
            continue
        days = found.setdefault(name, set())
        try:
            marked = float(row.get("rest_day") or 0)
        except (TypeError, ValueError):
            marked = 0
        if marked:
            day = _as_date(row.get("date"))
            days.add(day or len(days))
    return found


def _from_rosters(info):
    found = {}
    for path in _roster_files(info):
        try:
            rows = _sheet_rows(path, info["sheet"])
        except OSError:
            continue
        for name, count in rest_on_grid(rows, info["year"], info["month"]).items():
            found[name] = found.get(name, 0) + count
    return {name: set(range(count)) for name, count in found.items()}


def _sheet_rows(path, sheet_name):
    from openpyxl import load_workbook

    book = load_workbook(path, read_only=True, data_only=True)
    try:
        if sheet_name not in book.sheetnames:
            return []
        return [tuple(row) for row in book[sheet_name].iter_rows(values_only=True)]
    finally:
        book.close()


def _roster_files(info):
    from payroll.attendance.rosters import locate_roster, roster_copy_dirs
    from payroll.core.config import ROSTER_SOURCES

    year, token = info["year"], info["month_token"]
    files = []
    roots = roster_copy_dirs()
    for _folder, pattern, shop in ROSTER_SOURCES:
        file_name = pattern.format(year=year, mon=token)
        chosen = locate_roster(shop, file_name, roots, [info["rosters"] / shop])
        if chosen is not None:
            files.append(chosen)
    return files


def _by_employee(name_days):
    from payroll.staff.carry import _links

    frame = pd.DataFrame({"Name": list(name_days)})
    links = _links(frame) if len(frame) else {}
    found = {}
    for name, days in name_days.items():
        number = links.get(name)
        if not number:
            continue
        bucket = found.setdefault(number, set())
        bucket.update(days)
    return {number: len(days) for number, days in found.items()}


def _stamp(info):
    paths = [info["system"] / "daily_facts.xlsx", info["system"] / "days.xlsx"]
    try:
        paths.extend(_roster_files(info))
    except OSError:
        pass
    found = []
    for path in paths:
        try:
            stat = path.stat()
        except OSError:
            found.append((str(path), 0, 0))
        else:
            found.append((str(path), stat.st_mtime_ns, stat.st_size))
    return tuple(found)
