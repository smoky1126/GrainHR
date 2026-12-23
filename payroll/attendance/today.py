"""One day of who should be at each shop, and the punches that actually happened.

Salary is not calculated. The attendance rules stay in payroll.attendance.days.
"""

from datetime import date, datetime

import pandas as pd

from payroll.core.config import parse_month, roster_sheet_dir, roster_sources
from payroll.core.settings import locations as location_rows
from payroll.core.settings import punch_places
from payroll.attendance.days import SHIFT, classify, fold_roster_aliases, merge_days, shop_code
from payroll.attendance.daka import format_clocks, load_daka, lunch_span
from payroll.core.names import chinese
from payroll.attendance.rosters import _matches

def location_for(shop):
    """Retail and production at the same site are different cards."""
    found = []
    for part in str(shop or "").split("、"):
        part = part.strip()
        for label, code in location_rows():
            if part == code or part.startswith(code + "_") or part.startswith(code):
                if label not in found:
                    found.append(label)
    return found


def place_names(shop):
    found = location_for(shop)
    if found:
        return found
    code = shop_code(shop)
    places = punch_places()
    label = places.get(code) or places.get(str(shop or "").strip())
    return [label] if label else []


def _text(value):
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except TypeError:
        pass
    text = str(value).strip()
    return "" if text.lower() == "nan" else text


def _cell_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if hasattr(value, "to_pydatetime"):
        try:
            return value.to_pydatetime().date()
        except (TypeError, ValueError, OSError):
            return None
    return None


def _one_file(folder, file_name):
    from payroll.attendance.rosters import newest_roster
    return newest_roster(_matches(folder, file_name), file_name)


def google_sheets_present(day):
    """The live rosters are Google Sheet shortcuts. The app cannot read those cells."""
    info = parse_month(f"{day.year}-{day.month:02d}")
    root = roster_sheet_dir()
    found = 0
    for folder, pattern, _shop in roster_sources():
        file_name = pattern.format(year=info["year"], mon=info["month_token"])
        shortcut = root / folder / f"{file_name}.gsheet"
        if shortcut.exists():
            found += 1
    return found


def roster_files(day):
    """Excel copies for that month. Every inbox is searched, then the month folder."""
    from payroll.attendance.rosters import locate_roster, roster_copy_dirs
    from payroll.core.history import archived_roster

    info = parse_month(f"{day.year}-{day.month:02d}")
    roots = roster_copy_dirs()
    found, missing = [], []
    for _folder, pattern, shop in roster_sources():
        file_name = pattern.format(year=info["year"], mon=info["month_token"])
        extras = [info["rosters"] / shop]
        archive = archived_roster(info["year"], info["month"], shop)
        if archive is not None:
            extras.append(archive)
        path = locate_roster(shop, file_name, roots, extras)
        if path is None:
            missing.append(file_name)
        else:
            found.append((shop, path, info["sheet"]))
    return info, found, missing


def cells_from_book(path, sheet, shop, day=None):
    """Roster cells for one date, or for every date when day is omitted."""
    from payroll.core.excel_io import read_excel
    from payroll.core.timing import step

    with step(f"roster-read {shop}"):
        frame = read_excel(path, sheet_name=sheet, header=None)
    records = frame.values.tolist()
    blocks = []
    for index, row in enumerate(records):
        columns = []
        for column, value in enumerate(row):
            found = _cell_date(value)
            if found is None or (day is not None and found != day):
                continue
            columns.append((column, found))
        if not columns:
            continue
        nxt = records[index + 1] if index + 1 < len(records) else []
        if _text(nxt[0] if nxt else "") != "Name":
            continue
        blocks.append((index, columns))
    rows = []
    for pos, (index, columns) in enumerate(blocks):
        stop = blocks[pos + 1][0] if pos + 1 < len(blocks) else len(records)
        for person in records[index + 2:stop]:
            name = _text(person[0] if person else "")
            if not name or name == "Name":
                continue
            if any("營業時間" in _text(cell) for cell in person[1:4]):
                break
            for column, found in columns:
                if column >= len(person):
                    continue
                roster = _text(person[column])
                if not roster or roster in {"0", "0.0"}:
                    continue
                rows.append({
                    "shop": shop,
                    "name": name,
                    "date": found.isoformat(),
                    "roster": roster,
                })
    return rows


def facts_from_book(path, sheet, shop, day):
    """The roster cell for one date. Late and overtime are not decided here."""
    return cells_from_book(path, sheet, shop, day)


def _punch(name, when, punch):
    clocks = punch.get("clocks") or []
    l_out, l_in, l_mins = lunch_span(clocks)
    return {
        "Name": name,
        "Date": when,
        "Rosters": "",
        "Chosen shop": punch.get("in_code") or punch.get("code") or "",
        "Roster cell": "",
        "DAKA in": punch.get("in") or "",
        "DAKA out": punch.get("out") or "",
        "DAKA clocks": format_clocks(clocks),
        "DAKA count": len(clocks),
        "Lunch": f"{l_out}–{l_in}" if l_mins else "",
        "Lunch mins": int(l_mins) if l_mins else 0,
        "DAKA place": punch.get("place") or "",
        "DAKA in place": punch.get("in_place") or punch.get("place") or "",
        "DAKA out place": punch.get("out_place") or "",
        "Status": "無排班但有打卡",
        "Late": 0,
        "Early": 0,
        "OT": 0,
        "Leave kind": "",
    }


def _alias_punches(punches, roster_names):
    """Copy a punch onto the roster spelling when only the character form differs."""
    if not punches:
        return punches
    linked = {}
    for key in punches:
        if isinstance(key, tuple) and len(key) == 2:
            linked.setdefault(chinese(key[0]), []).append(key)
    names = set(punches.get("__names__", ()))
    for roster_name in roster_names:
        norm = chinese(roster_name)
        if not norm:
            continue
        keys = linked.get(norm, [])
        daka_names = {key[0] for key in keys}
        if not daka_names or roster_name in daka_names or len(daka_names) != 1:
            continue
        names.add(roster_name)
        for name, when in keys:
            punches[(roster_name, when)] = punches[(name, when)]
    from payroll.core.settings import name_aliases
    aliases = name_aliases()
    if aliases:
        by_target = {}
        for source, target in aliases.items():
            by_target.setdefault(target, set()).add(source)
        for roster_name in roster_names:
            sources = set(by_target.get(roster_name, ()))
            target = aliases.get(roster_name, "")
            if target:
                sources.update(by_target.get(target, ()))
            for source in sources:
                if not source or source == roster_name:
                    continue
                for key, punch in list(punches.items()):
                    if not isinstance(key, tuple) or len(key) != 2 or key[0] != source:
                        continue
                    dest = (roster_name, key[1])
                    if dest not in punches:
                        punches[dest] = punch
                        names.add(roster_name)
    punches["__names__"] = names
    return punches


def _with_unrostered(evidence, punches, day):
    stamp = day.isoformat()
    have = set(evidence["Name"].astype(str)) if len(evidence) else set()
    have_norm = {chinese(name) for name in have}
    extra = []
    for key, punch in punches.items():
        if not isinstance(key, tuple) or len(key) != 2:
            continue
        name, when = key
        if when != stamp or str(name) in have or chinese(name) in have_norm:
            continue
        if not punch.get("in") and not punch.get("out"):
            continue
        extra.append(_punch(name, when, punch))
    if not extra:
        return evidence
    added = pd.DataFrame(extra)
    if not len(evidence):
        return added
    return pd.concat([evidence, added], ignore_index=True)


def _stored_day(day):
    """Rows already imported for this date. None when this month is not imported yet."""
    from payroll.ingest.store import load_json, punches_for, roster_day, roster_ready

    key = f"{day.year}-{day.month:02d}"
    if not roster_ready(key):
        return None
    facts = roster_day(key, day.isoformat()) or []
    punches = punches_for(key) or {"__names__": set()}
    report = load_json(f"roster_report:{key}") or {}
    missing = list(report.get("files") or [])
    frame = pd.DataFrame(facts)
    if len(frame):
        frame = fold_roster_aliases(frame, daka_names=punches.get("__names__", set()))
    punches = _alias_punches(punches, sorted({_text(n) for n in frame["name"] if _text(n)}) if len(frame) else [])
    _summaries, evidence = merge_days(frame, punches) if len(frame) else ({}, pd.DataFrame())
    evidence = _with_unrostered(evidence, punches, day)
    return evidence, missing


def load_day(day, punches=None, files=None):
    """Rows for one date, plus roster filenames that could not be opened.

    `punches` and `files` are for tests. The page leaves them empty.
    """
    if punches is None and files is None:
        stored = _stored_day(day)
        if stored is not None:
            return stored
    info, found, missing = roster_files(day)
    if files is not None:
        found, missing = files, []
    facts = []
    for shop, path, sheet in found:
        try:
            facts.extend(facts_from_book(path, sheet, shop, day))
        except (OSError, ValueError, KeyError):
            missing.append(path.name)
    if punches is None:
        punches = {}
        if info["daka"].exists():
            try:
                punches = load_daka(info["daka"])
            except SystemExit:
                punches = {}
    frame = pd.DataFrame(facts)
    if len(frame):
        frame = fold_roster_aliases(frame, daka_names=punches.get("__names__", set()))
    punches = _alias_punches(punches, sorted({_text(n) for n in frame["name"] if _text(n)}) if len(frame) else [])
    _summaries, evidence = merge_days(frame, punches) if len(frame) else ({}, pd.DataFrame())
    evidence = _with_unrostered(evidence, punches, day)
    return evidence, missing


# Production & cross-shop rosters sometimes mark a shift with a period word instead of HH:MM-HH:MM
# (e.g. JD_Bread: "早上" + WC_Bread: "下午"). Treat these as expected working shifts on the live board.
_SHIFT_WORD_STARTS = (
    ("早上", 7 * 60),
    ("上午", 7 * 60),
    ("早更", 7 * 60),
    ("全日", 7 * 60),
    ("下午", 12 * 60),
    ("中更", 12 * 60),
    ("晚上", 15 * 60),
    ("夜更", 15 * 60),
)


def _word_shift_start(cell):
    kind, text = classify(cell)
    if kind != "marker":
        return None
    for word, mins in _SHIFT_WORD_STARTS:
        if word in text:
            return mins
    return None


def expected(row):
    cell = row.get("Roster cell")
    return classify(cell)[0] == "shift" or _word_shift_start(cell) is not None


def _clocked_in(row):
    return bool(_text(row.get("DAKA in")))


def _clocked_out(row):
    return bool(_text(row.get("DAKA out")))


def _start_minutes(row):
    cell = _text(row.get("Roster cell"))
    match = SHIFT.search(cell)
    if not match:
        return _word_shift_start(cell)
    start = match.group(0).split("-")[0].strip().replace("：", ":")
    parts = start.split(":")
    if len(parts) < 2 or not parts[0].isdigit() or not parts[1].isdigit():
        return None
    return int(parts[0]) * 60 + int(parts[1])


def missed(row, day, now=None):
    """A person is absent only when the shift has started and they have not clocked in.

    Clock-in without clock-out means they are still at work. It is not a missed shift.
    """
    now = now or datetime.now()
    if not expected(row) or _clocked_in(row):
        return False
    if day > now.date():
        return False
    if day < now.date():
        return True
    start = _start_minutes(row)
    if start is None:
        return True
    return now.hour * 60 + now.minute >= start


def board_status(row, day, now=None):
    now = now or datetime.now()
    if expected(row) and _clocked_in(row) and not _clocked_out(row) and day == now.date():
        return "在工作"
    if expected(row) and not _clocked_in(row) and day == now.date():
        if not missed(row, day, now):
            return "未上班"
        from payroll.core.labels import STATUS
        return STATUS["missing punch"] if not _clocked_out(row) else _text(row.get("Status"))
    return _text(row.get("Status"))


def _resigned_name_keys(day, staff_df=None):
    """Return (exact_lower_set, zh_norm_set) of names belonging strictly to staff resigned before `day`.

    Never includes any name shared with a currently active staff member.
    """
    try:
        if staff_df is None:
            from payroll.staff.staff import load_staff
            staff_df = load_staff()
    except Exception:
        return set(), set()
    if staff_df is None or getattr(staff_df, "empty", True):
        return set(), set()

    from payroll.core.coerce import as_date as _as_date
    from payroll.core.settings import name_aliases

    def _keys_for_row(rec):
        exact = set()
        zh = set()
        for col in ("name_zh", "roster_hint", "name_en", "employee_no"):
            val = _text(rec.get(col))
            if not val:
                continue
            exact.add(val.lower())
            cn = chinese(val)
            if cn:
                zh.add(cn)
        return exact, zh

    active_exact, active_zh = set(), set()
    resigned_exact, resigned_zh = set(), set()
    resigned_emps = set()
    active_emps = set()

    for _, rec in staff_df.iterrows():
        emp = _text(rec.get("employee_no"))
        status = _text(rec.get("status"))
        leave_dt = _as_date(rec.get("leave_date"))
        is_resigned = (leave_dt is not None and leave_dt < day) or ("離職" in status and leave_dt is None)
        ex, zn = _keys_for_row(rec)
        if is_resigned:
            resigned_exact.update(ex)
            resigned_zh.update(zn)
            if emp:
                resigned_emps.add(emp)
        else:
            active_exact.update(ex)
            active_zh.update(zn)
            if emp:
                active_emps.add(emp)

    # Also honor configured [name_aliases] pointing to a resigned employee_no or "已離職"
    for alias, target in (name_aliases() or {}).items():
        al = _text(alias)
        tg = _text(target)
        if not al:
            continue
        if tg == "已離職" or (tg in resigned_emps and tg not in active_emps):
            resigned_exact.add(al.lower())
            cn = chinese(al)
            if cn:
                resigned_zh.add(cn)

    return resigned_exact - active_exact, resigned_zh - active_zh


def _is_resigned_no_punch(row, resigned_exact, resigned_zh):
    if _clocked_in(row) or _clocked_out(row):
        return False
    name = _text(row.get("Name"))
    if not name:
        return False
    if name.lower() in resigned_exact:
        return True
    cn = chinese(name)
    return bool(cn and cn in resigned_zh)


def for_board(frame, day, now=None, *, staff_df=None):
    if frame is None or not len(frame):
        return frame
    shown = frame.copy()
    resigned_exact, resigned_zh = _resigned_name_keys(day, staff_df=staff_df)
    if resigned_exact or resigned_zh:
        keep_mask = [not _is_resigned_no_punch(row, resigned_exact, resigned_zh) for _, row in shown.iterrows()]
        shown = shown.loc[keep_mask].reset_index(drop=True)
    shown["Status"] = [board_status(row, day, now) for _, row in shown.iterrows()]
    return shown
