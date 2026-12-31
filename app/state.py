"""Plain answers the payroll page needs. No browser here, so tests can call them."""

import re
from datetime import date, datetime

import pandas as pd

from payroll.core.coerce import as_text as _text
from payroll.core.settings import shop_label

_MONTHS = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def month_choices(today=None):
    """Payroll months on this computer, and the one HR should open."""
    from payroll.core.config import home
    from payroll.core.history import is_issued
    from payroll.core.listings import remember

    today = today or date.today()
    folder = home() / "months"

    def build():
        options = []
        if folder.exists():
            options = [
                path.name.replace("_", "-")
                for path in folder.iterdir()
                if path.is_dir() and len(path.name) == 7 and path.name[4] == "_"
            ]
        options.extend(f"{today.year}-{month:02d}" for month in range(1, today.month + 1))
        current = last_month(today)
        options.append(current)
        options = sorted(set(options))
        open_months = [key for key in options if not is_issued(key)]
        if open_months:
            current = open_months[-1]
        return options, current

    return remember(("month-choices", str(folder), today.isoformat()), folder, build)


_PROGRESS = {}


def _progress_stamp(info):
    from payroll.ingest.store import meta_get, revision

    if meta_get("updated_at"):
        return ("db", revision(), info["key"])
    return _file_progress_stamp(info)


def _file_progress_stamp(info):
    from pathlib import Path
    from payroll.attendance.rosters import roster_copy_dirs
    from payroll.core.config import book_info
    paths = [
        info["daka"],
        info["system"] / "daily_facts.xlsx",
        info["system"] / "late_checked.txt",
        info["folder"] / "payroll_draft.xlsx",
    ]
    for root in roster_copy_dirs():
        paths.append(Path(root))
        paths.append(Path(root) / "_copied_at.txt")
        if not Path(root).exists():
            continue
        for child in Path(root).iterdir():
            if child.is_dir():
                paths.append(child)
        for path in Path(root).rglob("*.xlsx"):
            if not path.name.startswith("~$"):
                paths.append(path)
    for book in ("bg", "md", "admin"):
        booked = book_info(info, book)
        paths.extend((booked["slip_output"], booked["slip_legacy"]))
    stamps = []
    for path in paths:
        try:
            stat = Path(path).stat()
            stamps.append((str(path), stat.st_mtime_ns, stat.st_size))
        except OSError:
            stamps.append((str(path), 0, 0))
    return tuple(stamps)


def month_progress(info):
    """The six checks HR finishes before a month is paid."""
    stamp = _progress_stamp(info)
    hit = _PROGRESS.get(info["key"])
    if hit and hit[0] == stamp:
        return list(hit[1])
    rows = _month_progress(info)
    _PROGRESS[info["key"]] = (stamp, rows)
    return list(rows)


def _month_progress(info):
    from payroll.core.config import book_info

    daka_ready = info["daka"].exists()
    try:
        from payroll.ingest.store import load_json
        report = load_json(f"roster_report:{info['key']}")
        if report is not None:
            missing_files = list(report.get("files") or [])
            rosters_ready = not report.get("missing") and not missing_files
        else:
            from datetime import date as _date
            from payroll.attendance.today import roster_files
            _info, _found, missing_files = roster_files(_date(info["year"], info["month"], 1))
            rosters_ready = not missing_files
    except SystemExit:
        missing_files = []
        rosters_ready = False
    except Exception:
        missing_files = []
        rosters_ready = False
    try:
        from payroll.ingest.store import load_json
        names_info = load_json(f"names_status:{info['key']}")
        if isinstance(names_info, dict) and "ready" in names_info:
            names_ready = bool(names_info["ready"])
        else:
            names_ready = _names_ready(info)
    except SystemExit:
        names_ready = False
    except Exception:
        names_ready = False
    from payroll.core.config import made_slips
    slips = [made_slips(book_info(info, book)) is not None for book in ("bg", "md", "admin")]
    roster_label = "更表已找到"
    if missing_files:
        roster_label = "更表已找到：缺 " + "、".join(_roster_gap(info, missing_files))
    return [
        ("DAKA 已上傳", daka_ready),
        (roster_label, rosters_ready),
        ("名字已配對", names_ready),
        ("遲到已核對", (info["system"] / "late_checked.txt").exists()),
        ("糧單已計算", (info["folder"] / "payroll_draft.xlsx").exists()),
        ("糧單已製作", all(slips)),
    ]


def _roster_gap(info, missing_files):
    """Shop code plus the file name, for the checklist line."""
    from payroll.core.config import roster_sources

    labels = []
    for file_name in missing_files:
        shop = ""
        for _folder, pattern, code in roster_sources():
            expected = pattern.format(year=info["year"], mon=info["month_token"])
            if expected == file_name:
                shop = code
                break
        labels.append(f"{shop}（{file_name}）" if shop else str(file_name))
    return labels


def data_warnings():
    """Folders that are configured but missing, and DAKA exports left unfiled."""
    from payroll.core.settings import configured_paths
    from payroll.daka.daka_inbox import inbox_dirs

    notes = []
    labels = {"roster_copies": "更表資料夾", "daka_inbox": "DAKA 資料夾"}
    for name, label in labels.items():
        for path, exists in configured_paths(name):
            if not exists:
                notes.append(f"{label}不存在：{path}")
    cutoff = datetime.now().timestamp() - 2 * 60 * 60
    for folder in inbox_dirs():
        if not folder.exists():
            continue
        stale = []
        for path in sorted(folder.glob("*.csv")):
            try:
                if path.stat().st_mtime < cutoff:
                    stale.append(path.name)
            except OSError:
                continue
        if stale:
            shown = "、".join(stale[:3])
            notes.append(f"DAKA 匯出超過兩小時未存入月份（{folder}）：{shown}")
    try:
        from payroll.ingest.store import checked_age, meta_get
        error = meta_get("last_error")
        if error:
            notes.append(f"資料更新失敗：{error}")
        age = checked_age()
        if age is not None and age > 10 * 60:
            notes.append("背景更新已停超過 10 分鐘。頁面仍顯示上次的資料。")
    except Exception:
        pass
    return notes


def _names_ready(info):
    """True when every roster and DAKA spelling is already linked to a person.

    A spelling saved last month counts. A new month does not start the list again.
    """
    roster_left, daka_left, has_any = unmatched_names_status(info, use_cache=False)
    return has_any and not roster_left and not daka_left


def unmatched_names_status(info, use_cache=True):
    """Return (roster_left, daka_left, has_any_names). Reads grainhr.db cache first when available."""
    if use_cache:
        try:
            from payroll.ingest.store import load_json
            stored = load_json(f"names_status:{info['key']}")
            if isinstance(stored, dict) and "roster_left" in stored and "daka_left" in stored:
                roster_left = list(stored.get("roster_left") or [])
                daka_left = list(stored.get("daka_left") or [])
                has_any = bool(stored.get("ready") or roster_left or daka_left)
                return roster_left, daka_left, has_any
        except Exception:
            pass
    from payroll.attendance.daka import active_daka_names, load_daka
    from payroll.attendance.lateness import link_groups
    from payroll.attendance.matching import unmatched_names
    from payroll.core.excel_io import read_excel
    from payroll.ingest.store import cached_frame
    from payroll.staff.staff import load_staff, pay_table_path

    roster = []
    frame = cached_frame("days", info["key"])
    if frame is None:
        days = info["system"] / "days.xlsx"
        if days.exists():
            frame = read_excel(days)
    if frame is not None and "Name" in getattr(frame, "columns", []):
        roster = sorted({_text(name) for name in frame["Name"] if _text(name)})
    punches = load_daka(info["daka"]) if info["daka"].exists() else {}
    seen = {_text(name) for name in active_daka_names(punches) if _text(name)}
    if not roster and not seen:
        return [], [], False
    try:
        staff = load_staff()
    except SystemExit:
        staff = None
    part = []
    if staff is not None and "part_time" in getattr(staff, "columns", []):
        part = staff[staff["part_time"].fillna(False).astype(bool)].to_dict("records")
    tables = []
    for book in ("bg", "md", "admin"):
        path = pay_table_path(book)
        if path.exists():
            tables.append(read_excel(path))
    links = link_groups(sorted(set(roster) | seen), staff, tables, part)
    roster_left, daka_left = unmatched_names(roster, seen, links)
    return roster_left, daka_left, True


def mark_late_checked(info):
    from datetime import datetime

    from payroll.core.settings import actor

    path = info["system"] / "late_checked.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{datetime.now():%Y-%m-%d %H:%M} {actor()}\n", encoding="utf-8")
    return path


def chosen_month(options, suggested, remembered):
    """The month on screen. A choice stays until it is no longer in the list."""
    if remembered in options:
        return remembered
    if suggested in options:
        return suggested
    return options[-1] if options else suggested


def saved_month(who):
    """The month this person last chose. A browser refresh starts a new visit."""
    from payroll.ingest.store import meta_get
    text = meta_get(f"month:{who or 'user'}").strip()
    return "" if text.lower() == "nan" else text


def remember_month(who, key):
    from payroll.ingest.store import meta_get, meta_set
    stored = f"month:{who or 'user'}"
    if not key or meta_get(stored) == key:
        return
    meta_set(stored, key)


def last_month(today=None):
    today = today or date.today()
    year, month = today.year, today.month - 1
    if month == 0:
        year, month = year - 1, 12
    return f"{year:04d}-{month:02d}"


def format_pay_date(value):
    return f"{value.day} {_MONTHS[value.month]} {value.year}"


def parse_pay_date(text):
    raw = _text(text)
    if not raw:
        return None
    for fmt in ("%d %b %Y", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    try:
        parsed = pd.to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if pd.isna(parsed):
        return None
    return parsed.date()


def _remaining_clock_minutes(text, cctv_raw):
    """Total detected minutes excluding days already confirmed as 0 (on time) via CCTV."""
    from payroll.pay.notes import _minute_parts, parse_cctv

    marks = parse_cctv(cctv_raw)
    if not marks:
        return None
    parts = _minute_parts(text)
    if not parts:
        return 0
    return sum(mins for label, mins in parts if marks.get(label) != 0)


def problem_people(draft):
    if draft is None or len(draft) == 0 or "review" not in draft.columns:
        return draft.iloc[0:0] if draft is not None else draft
    text = draft["review"].astype(str).str.strip()
    mask = text.ne("") & text.str.lower().ne("nan")
    if "ot_hours_detected" in draft.columns:
        hours = pd.to_numeric(draft["ot_hours_detected"], errors="coerce").fillna(0)
        mask = mask | (hours > 0)
    if "ot_suggest" in draft.columns and "ot_text" in draft.columns:
        from payroll.pay.notes import has_unconfirmed_ot
        refused_col = draft["ot_refused"] if "ot_refused" in draft.columns else pd.Series("", index=draft.index)
        pending = pd.Series(
            [
                has_unconfirmed_ot(s, t, r)
                for s, t, r in zip(draft["ot_suggest"].tolist(), draft["ot_text"].tolist(), refused_col.tolist())
            ],
            index=draft.index,
        )
        mask = mask | pending
    from payroll.core.money import LATE_GRACE_MINUTES
    if "late_mins_detected" in draft.columns:
        late = pd.to_numeric(draft["late_mins_detected"], errors="coerce").fillna(0)
        if "late_text" in draft.columns and "cctv_late" in draft.columns:
            adjusted = []
            for idx, raw_mins in late.items():
                rem = _remaining_clock_minutes(draft.at[idx, "late_text"], draft.at[idx, "cctv_late"])
                adjusted.append(raw_mins if rem is None else rem)
            late = pd.Series(adjusted, index=draft.index)
        noted = late > LATE_GRACE_MINUTES
        if "book" in draft.columns:
            noted = noted & ~draft["book"].astype(str).eq("admin")
        mask = mask | noted
    if "early_mins_detected" in draft.columns:
        early = pd.to_numeric(draft["early_mins_detected"], errors="coerce").fillna(0)
        if "early_text" in draft.columns and "cctv_early" in draft.columns:
            adjusted = []
            for idx, raw_mins in early.items():
                rem = _remaining_clock_minutes(draft.at[idx, "early_text"], draft.at[idx, "cctv_early"])
                adjusted.append(raw_mins if rem is None else rem)
            early = pd.Series(adjusted, index=draft.index)
        mask = mask | (early > 0)
    if "pay_this" in draft.columns:
        mask = mask & draft["pay_this"].astype(bool)
    from payroll.pay.payroll import owner_rows
    mask = mask & ~owner_rows(draft)
    return draft[mask].copy()


def new_joiners(staff, pay_table, info=None):
    from payroll.staff.staff import employed_in, paid_numbers
    paid = paid_numbers()
    if pay_table is not None and "employee_no" in pay_table.columns:
        paid.update(_text(value) for value in pay_table["employee_no"])
    paid.discard("")
    if info is None:
        people = staff[staff["active"] & ~staff["part_time"]]
    else:
        people = staff[employed_in(staff, info) & ~staff["part_time"]]
    from payroll.staff.staff import _as_date
    end = None if info is None else date(info["year"], info["month"], info["days"])
    from payroll.core.settings import no_monthly_pay
    outside = no_monthly_pay()
    found = []
    for _, record in people.iterrows():
        number = _text(record["employee_no"])
        if number in paid or number in outside or _text(record.get("status")) == "已離職":
            continue
        left = _as_date(record.get("leave_date"))
        if left is not None and (end is None or left <= end):
            continue
        found.append(record)
    return found


def default_scheme(record):
    """內地勞工 are housed by the company, so the form starts on rent."""
    return "rent" if _text(record.get("sheet")) == "內地勞工" else "mpf"


def unlinked_roster_names(info, pay_table=None):
    facts_path = info["system"] / "daily_facts.xlsx"
    if not facts_path.exists():
        return []
    from payroll.core.excel_io import read_excel
    facts = read_excel(facts_path)
    if "name" not in facts.columns:
        return []
    names = {_text(value) for value in facts["name"]}
    names.discard("")
    from payroll.staff.staff import pay_table_path
    linked = set()
    for book in ("bg", "md", "admin"):
        path = pay_table_path(book)
        if not path.exists():
            continue
        table = read_excel(path)
        if "roster_name" in table.columns:
            linked.update(_text(value) for value in table["roster_name"])
    if pay_table is not None and "roster_name" in pay_table.columns:
        linked.update(_text(value) for value in pay_table["roster_name"])
    linked.discard("")
    return sorted(names - linked)


def roster_report(info, demo=False):
    """Chinese lines for the 12 shops, and whether every roster is ready."""
    from payroll.attendance.rosters import roster_status
    from payroll.ingest.store import load_json

    if not demo:
        stored = load_json(f"roster_report:{info['key']}")
        if stored is not None:
            return _freshness(stored.get("copied") or "", demo, not stored.get("missing")), list(stored.get("missing") or [])

    source = info["rosters"] if demo else None
    copied, rows = roster_status(info, source=source)
    missing = []
    for row in rows:
        if row["狀態"] == "已找到":
            continue
        missing.append(f"{shop_label(row['店鋪']) or row['店鋪']}：缺少更表")
    return _freshness(copied, demo, not missing), missing


def _freshness(copied, demo, ready):
    if demo and ready:
        return "示範使用已儲存的十月更表。"
    match = re.search(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})", copied or "")
    if not match:
        return "未有更表複製時間。請先執行一次更表複製。"
    when = datetime.strptime(f"{match.group(1)} {match.group(2)}", "%Y-%m-%d %H:%M")
    minutes = int((datetime.now() - when).total_seconds() // 60)
    if minutes < 1:
        return "更表最後更新：剛剛"
    if minutes < 60:
        return f"更表最後更新：{minutes} 分鐘前"
    return f"更表最後更新：{minutes // 60} 小時前"


def _daka_done(info):
    from payroll.ingest.store import has_frame

    if has_frame("facts", info["key"]):
        return True
    daka = info["daka"]
    facts = info["system"] / "daily_facts.xlsx"
    return daka.exists() and facts.exists() and facts.stat().st_mtime >= daka.stat().st_mtime


def step_status(info, draft=None, staff=None, pay_table=None, slips_ready=False):
    """done, todo, or wait for each of the four steps."""
    daka_done = _daka_done(info)
    joiners = []
    if daka_done and staff is not None and pay_table is not None:
        joiners = new_joiners(staff, pay_table, info)
    if not daka_done:
        joiner_state = "wait"
    elif joiners:
        joiner_state = "todo"
    else:
        joiner_state = "done"
    problems = None if draft is None else problem_people(draft)
    problems_reason = ""
    if joiner_state != "done":
        problem_state = "wait"
        problems_reason = "daka" if not daka_done else "joiners"
    elif problems is None:
        # The attendance page skips the salary calculation. That is not an unfinished earlier step.
        problem_state = "todo"
        problems_reason = "draft"
    else:
        approved = problems["approved"].astype(str).str.strip().str.upper().isin(["Y", "是"]) if len(problems) else []
        problem_state = "done" if len(problems) == 0 or (len(approved) and bool(approved.all())) else "todo"
    pay_reason = ""
    if joiner_state != "done":
        pay_state = "wait"
        pay_reason = "daka" if not daka_done else "joiners"
    elif slips_ready:
        pay_state = "done"
    else:
        pay_state = "todo"
    late_done = (info["system"] / "late_checked.txt").exists()
    if not daka_done:
        late_state = "wait"
    elif late_done:
        late_state = "done"
    else:
        late_state = "todo"
    if joiner_state != "done":
        salary_state = "wait"
    elif draft is not None:
        salary_state = "done"
    else:
        salary_state = "todo"
    return {
        "daka": "done" if daka_done else "todo",
        "late": late_state,
        "joiners": joiner_state,
        "joiner_count": len(joiners),
        "problems": problem_state,
        "problems_reason": problems_reason,
        "problem_count": 0 if problems is None else len(problems),
        "people": problems,
        "salary": salary_state,
        "pay": pay_state,
        "pay_reason": pay_reason,
    }


def pipeline_notes(info):
    """When each month file was last saved, and whether an earlier file is newer."""
    from datetime import datetime
    from payroll.core.config import book_info

    def saved(path):
        try:
            return datetime.fromtimestamp(path.stat().st_mtime)
        except OSError:
            return None

    daka = saved(info["daka"])
    facts = saved(info["system"] / "daily_facts.xlsx")
    late = saved(info["system"] / "late_checked.txt")
    adjustments = saved(info["adjustments"])
    from payroll.core.config import made_slips
    slips = [made_slips(book_info(info, book)) for book in ("bg", "md", "admin")]
    slips = [saved(path) for path in slips if path is not None]
    slips = [item for item in slips if item]
    newest_slip = max(slips) if slips else None

    def text(when, earlier):
        if when is None:
            return "未有"
        label = when.strftime("%m-%d %H:%M")
        if earlier is not None and earlier > when:
            return f"{label} 需更新"
        return label

    return {
        "daka": text(facts or daka, None),
        "late": text(late, facts),
        "joiners": text(adjustments, facts),
        "problems": text(adjustments, facts),
        "salary": text(adjustments, facts),
        "pay": text(newest_slip, adjustments),
    }
