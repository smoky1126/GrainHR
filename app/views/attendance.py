"""Attendance for a chosen range, and who was late in the payroll month."""

import html
import re
from datetime import date, timedelta
from io import BytesIO

import pandas as pd
import streamlit as st

from app.components.cards import empty_state, kpi, page_header
from app.components.chips import chips, legend
from app.components.tables import style_days as _day_style
from app.context import (
    DEMO, _context, _daka_chip, _month_label, _pull_daka, _text,
    cached_step_status, clear_directory_cache, clear_pt_cache, refresh_rosters,
)
from app.state import roster_report, unmatched_names_status
from payroll.attendance.lateness import (
    add_punch_counts, department_choices, late_summary, link_groups, rows_in_department, shops_by_name,
)
from payroll.core.config import parse_month
from payroll.core.money import LATE_GRACE_MINUTES
from payroll.core.settings import locations as location_rows
from payroll.staff.directory import GROUPS
from payroll.staff.staff import pay_table_path
_LATE_LABELS = {
    "group_label": "組別",
    "employee_no": "員工編號",
    "name": "姓名",
    "times": "遲到次數",
    "minutes": "遲到分鐘",
    "over_grace": f"超過{LATE_GRACE_MINUTES}分鐘",
    "dates": "遲到日期",
    "affects_bonus": "勤工獎",
    "ot_hours": "加班時數",
    "ot_dates": "加班日期",
}


def step_daka(info, status, demo, readonly, staff=None):
    from payroll.core.history import is_issued
    if is_issued(info["key"]):
        return
    daka = info["daka"]
    fresh, missing = roster_report(info, demo)
    with st.container(border=True):
        left, right = st.columns([2.2, 1.0], vertical_alignment="center")
        with left:
            if status["daka"] == "done":
                st.badge("出勤已核對", icon=":material/check_circle:", color="green")
            elif not daka.exists():
                st.badge("尚未同步 DAKA", icon=":material/pending:", color="orange")
            elif missing:
                st.badge(missing[0], icon=":material/warning:", color="orange")
            elif st.session_state.get("check_error"):
                st.badge(st.session_state["check_error"], icon=":material/error:", color="red")
            else:
                st.badge("背景更新中", icon=":material/sync:", color="blue")
            st.caption(fresh)
        with right:
            with st.container(horizontal=True, horizontal_alignment="right"):
                action = st.menu_button(
                    "同步與更新",
                    options=["更新更表", "立即同步 DAKA", "重新核對出勤"],
                    icon=":material/sync:",
                    disabled=readonly,
                    key="attendance-sync-menu",
                )
                if action == "更新更表":
                    if refresh_rosters(info):
                        st.rerun()
                elif action == "立即同步 DAKA":
                    msg = _pull_daka(force=True)
                    if msg:
                        st.toast(msg)
                    st.rerun()
                elif action == "重新核對出勤":
                    from payroll.ingest.worker import run_once
                    try:
                        with st.spinner("正在重新核對出勤"):
                            run_once(months=[info["key"]], force=True)
                    except PermissionError:
                        st.error("請先關閉 Excel 中的考勤核對表，然後再試。")
                    except (SystemExit, OSError) as error:
                        st.session_state["check_error"] = str(error)
                        st.error(str(error))
                    else:
                        st.session_state["check_error"] = ""
                        st.session_state.pop("draft", None)
                        st.session_state.pop("drafts", None)
                        st.session_state.pop("draft_stamps", None)
                        clear_pt_cache()
                        clear_directory_cache()
                        st.session_state["dirty"] = True
                        st.toast("已重新核對出勤")
                        st.rerun()
        if missing and len(missing) > 1:
            st.caption("；".join(missing[1:]))
        _daka_chip()
    grey = [] if staff is None else list(staff.attrs.get("grey_active") or [])
    if grey:
        names = "、".join(item["name"] for item in grey)
        st.warning(f"員工檔有 {len(grey)} 人標記灰色但狀態仍在職：{names}，請在員工總表更新離職日期。")


def _days_frame(info):
    from payroll.ingest.store import cached_frame

    stored = cached_frame("days", info["key"])
    if stored is not None:
        return stored
    path = info["system"] / "days.xlsx"
    if not path.exists():
        return None
    from payroll.core.excel_io import read_excel
    return read_excel(path)


def _days_for(info, roster_name):
    if not _text(roster_name):
        return None
    frame = _days_frame(info)
    if frame is None or "Name" not in frame.columns:
        return None
    groups = frame.attrs.get("by_name")
    if groups is None:
        groups = {
            name: rows for name, rows in frame.groupby(frame["Name"].astype(str), sort=False)
        }
        frame.attrs["by_name"] = groups
    return groups.get(str(roster_name))


def _month_starts(start, end):
    cursor = date(start.year, start.month, 1)
    stop = date(end.year, end.month, 1)
    months = []
    while cursor <= stop:
        months.append(cursor)
        if cursor.month == 12:
            cursor = date(cursor.year + 1, 1, 1)
        else:
            cursor = date(cursor.year, cursor.month + 1, 1)
    return months


def _range_bounds(picked, fallback):
    if isinstance(picked, (tuple, list)):
        dates = [item for item in picked if item is not None]
    elif picked is None:
        dates = []
    else:
        dates = [picked]
    if len(dates) >= 2:
        start, end = dates[0], dates[-1]
    elif len(dates) == 1:
        start = end = dates[0]
    else:
        start = end = fallback
    if start > end:
        start, end = end, start
    return start, end


def _with_archive(view):
    """Use the saved punch export and roster folder when this month was not run in GrainHR."""
    from pathlib import Path

    from payroll.core.history import archive_folder, month_punches

    view = dict(view)
    punches = month_punches(view)
    if punches is not None:
        view["daka"] = punches
    if not Path(view["rosters"]).exists():
        folder = archive_folder(view["year"], view["month"])
        shops = None if folder is None else folder / "店鋪數據"
        if shops is not None and shops.exists():
            view["rosters"] = shops
    return view


def _load_month_days(info, view, demo):
    """The open month uses its saved table. A paid month is built once from the archive."""
    import zipfile
    from contextlib import nullcontext
    from pathlib import Path

    from payroll.core.excel_io import read_table
    from payroll.core.history import is_issued

    from payroll.ingest.store import cached_frame
    stored_days = cached_frame("days", view["key"])
    if stored_days is not None:
        return stored_days, None
    days_path = Path(view["system"]) / "days.xlsx"
    saved = read_table(days_path)
    if saved is not None:
        return saved, None
    if days_path.exists():
        try:
            days_path.unlink()
        except OSError:
            return None, f"{view['month']}月的出勤檔讀不到。請改到月份紀錄查看糧單。"
    issued = is_issued(view["key"])
    if view["key"] == info["key"] and not issued:
        return None, f"{view['month']}月還沒有出勤紀錄。DAKA 還沒有同步。"
    if demo:
        return None, f"示範只有十月的副本，沒有 {view['month']}月。請用薪酬系統查真實出勤。"
    view = _with_archive(view)
    if not Path(view["daka"]).exists():
        if issued:
            return None, f"{view['month']}月已出糧，但找不到打卡檔。檔案應在出勤封存的 Time_in_data。"
        return None, f"{view['month']}月還沒有 DAKA。等同步之後再看。系統只核對出勤，不會出糧。"
    if not Path(view["rosters"]).exists():
        return None, f"{view['month']}月還沒有更表，所以暫時不能核對。"
    from payroll.attendance.attendance import run_attendance
    from payroll.attendance.daka import load_daka
    from payroll.attendance.days import merge_days

    label = f"第一次打開{view['month']}月，正在整理出勤，大約半分鐘"
    try:
        spinner = st.spinner(label)
    except Exception:
        spinner = nullcontext()
    try:
        with spinner:
            view["system"].mkdir(parents=True, exist_ok=True)
            facts = run_attendance(
                view["daka"], view["rosters"], view["sheet"],
                view["system"] / f"{view['sheet']}考勤核對表.xlsx",
                view["system"] / "daily_facts.xlsx",
            )
            _summaries, days = merge_days(facts, load_daka(view["daka"]))
            days.to_excel(days_path, index=False, engine="openpyxl")
    except (OSError, ValueError, zipfile.BadZipFile):
        return None, f"{view['month']}月的出勤檔讀不到。請改到月份紀錄查看糧單。"
    return days, None


def _days_for_range(info, start, end, whole, demo):
    if whole:
        return _load_month_days(info, info, demo)
    frames = []
    notes = []
    for month_start in _month_starts(start, end):
        key = f"{month_start.year}-{month_start.month:02d}"
        view = info if key == info["key"] else parse_month(key)
        frame, note = _load_month_days(info, view, demo)
        if note:
            notes.append(note)
        if frame is not None and len(frame):
            frames.append(frame)
    if not frames:
        return None, notes[0] if notes else "沒有出勤紀錄。"
    days = pd.concat(frames, ignore_index=True)
    if "Date" in days.columns:
        dates = pd.to_datetime(days["Date"], errors="coerce")
        days = days[(dates.dt.date >= start) & (dates.dt.date <= end)]
    note = " ".join(dict.fromkeys(notes)) if notes else None
    return days, note


def _day_counts(shown):
    status = shown["Status"].astype(str) if "Status" in shown.columns else pd.Series([""] * len(shown), index=shown.index)
    late_minutes = pd.to_numeric(shown["Late"], errors="coerce").fillna(0) if "Late" in shown.columns else pd.Series(0, index=shown.index)
    late = int((late_minutes > 0).sum())
    late_over = int((late_minutes > LATE_GRACE_MINUTES).sum())
    early = int((pd.to_numeric(shown["Early"], errors="coerce").fillna(0) > 0).sum()) if "Early" in shown.columns else 0
    absent = int(status.str.contains("全天缺卡").sum())
    missing = int(status.str.contains("缺卡").sum()) - absent
    return late, late_over, early, max(missing, 0), absent


def _empty(title, detail):
    st.markdown(
        f'<div class="gh-empty"><strong>{html.escape(title)}</strong>{html.escape(detail)}</div>',
        unsafe_allow_html=True,
    )


def _choose(key, options, default):
    """Keep a widget value only when it is still one of the options."""
    if not options:
        return default
    if st.session_state.get(key) not in options:
        st.session_state[key] = default if default in options else options[0]
    return st.session_state[key]


def _with_hours(shown):
    """工時 is the roster length, plus overtime, minus early leave."""
    from payroll.attendance.days import day_hours

    labels = []
    for _, row in shown.iterrows():
        status = _text(row.get("Status"))
        labels.append(day_hours(
            row.get("Roster cell"), row.get("OT"), row.get("Early"),
            row.get("DAKA in"), row.get("DAKA out"), status,
        ))
    stamped = shown.copy()
    stamped["工時"] = labels
    if "DAKA clocks" in shown.columns:
        stamped["全部打卡"] = [
            "、".join(dict.fromkeys(re.findall(r"\d{1,2}:\d{2}", _text(text)))) for text in shown["DAKA clocks"]
        ]
    return stamped


def _page_rows(frame, key):
    size = 100
    if len(frame) <= size:
        return frame
    pages = (len(frame) - 1) // size + 1
    page = int(st.number_input("頁", min_value=1, max_value=pages, value=1, step=1, key=key))
    start = (page - 1) * size
    st.caption(f"第 {page} / {pages} 頁，每頁 {size} 行。")
    return frame.iloc[start:start + size]


def _day_table(frame):
    st.dataframe(
        _day_style(frame),
        hide_index=True,
        width="stretch",
        alt="出勤日期、更表和打卡時間",
        column_config={
            "姓名": st.column_config.TextColumn("姓名", width="medium", pinned=True),
            "日期": st.column_config.TextColumn("日期", width="small", pinned=True),
            "更表": st.column_config.TextColumn("更表", width="medium"),
            "採用店鋪": st.column_config.TextColumn("採用店鋪", width="small"),
            "更表內容": st.column_config.TextColumn("更表內容", width="medium"),
            "上班": st.column_config.TextColumn("上班", width="small"),
            "下班": st.column_config.TextColumn("下班", width="small"),
            "工時": st.column_config.TextColumn(
                "工時", width="medium",
                help="平常是更表時數加加班，減早退。休息日有打卡則按上班到下班計算。",
            ),
            "全部打卡": st.column_config.TextColumn(
                "全部打卡", width="medium", help="DAKA 當日每一次打卡。",
            ),
            "遲到": st.column_config.NumberColumn("遲到", width="small"),
            "早退": st.column_config.NumberColumn("早退", width="small"),
            "加班": st.column_config.NumberColumn("加班", width="small"),
        },
    )


@st.fragment
def _daily_record(info, status, staff, readonly):
    yesterday = date.today() - timedelta(days=1)
    with st.container(border=True):
        controls = st.columns([1, 3], vertical_alignment="bottom")
        whole = controls[0].checkbox("整月", key="attendance-whole")
        picked = controls[1].date_input(
            "查看日期", value=(yesterday, yesterday), disabled=whole, key="attendance-range",
            format="YYYY-MM-DD",
        )
    start, end = _range_bounds(picked, yesterday)
    step_daka(info, status, DEMO, readonly, staff)
    days, note = _days_for_range(info, start, end, whole, DEMO)
    if days is None:
        from app.components.cards import empty_state
        from payroll.core.history import is_issued
        if is_issued(info["key"]):
            empty_state(
                "這個月沒有出勤紀錄",
                note or "已出糧，只供查看。",
                "前往出糧下載檔案",
                "screens/payout.py",
            )
        else:
            empty_state("沒有出勤紀錄", note or "DAKA 還沒有同步。")
        return
    if note:
        st.info(note)
    if "Name" not in days.columns or not len(days):
        _empty("沒有出勤紀錄", "這段日期還沒有打卡，或 DAKA 還沒有同步。")
        return
    places = department_choices(location_rows())
    place_labels = [label for label, _code in places]
    with st.container(border=True):
        picked_filters = st.columns(2)
        _choose("attendance-dept", place_labels, place_labels[0])
        dept_label = picked_filters[0].selectbox("部門", place_labels, key="attendance-dept")
        dept_code = dict(places)[dept_label]
        in_dept = rows_in_department(days, dept_code)
        names = ["全部", *sorted({_text(name) for name in in_dept["Name"] if _text(name)})]
        _choose("attendance-person", names, "全部")
        chosen = picked_filters[1].selectbox("員工", names, key="attendance-person")
    shown = in_dept if chosen == "全部" else in_dept[in_dept["Name"].astype(str) == chosen]
    late, late_over, early, missing, absent = _day_counts(shown)
    if late_over:
        late_tone = "block"
    elif late:
        late_tone = "todo"
    else:
        late_tone = "muted"
    chips([
        (f"遲到 {late}", late_tone),
        (f"早退 {early}", "block" if early else "muted"),
        (f"缺卡 {missing}", "todo" if missing else "muted"),
        (f"缺勤 {absent}", "block" if absent else "muted"),
    ])
    legend()
    if not len(shown):
        _empty("沒有符合的出勤", "試下改日期、部門或員工。")
        return
    if whole and not dept_code and chosen == "全部":
        st.caption(f"整月全部員工，共 {len(shown)} 行。")
    _day_table(_with_hours(_page_rows(shown, "attendance-page")))


def _pay_tables():
    token = []
    paths = []
    for book in ("bg", "md", "admin"):
        path = pay_table_path(book)
        paths.append((book, path))
        token.append(path.stat().st_mtime_ns if path.exists() else 0)
    token = tuple(token)
    cache = st.session_state.get("late-pay-tables")
    if cache and cache[0] == token:
        return cache[1]
    tables = {}
    for book, path in paths:
        if path.exists():
            from payroll.core.excel_io import read_excel
            tables[book] = read_excel(path, dtype={"employee_no": str, "roster_name": str})
    st.session_state["late-pay-tables"] = (token, tables)
    return tables


def _part_time_people(staff):
    if staff is None or "part_time" not in staff.columns:
        return []
    people = staff[staff["part_time"].fillna(False).astype(bool)]
    return people.to_dict("records")


def _group_choice(summary):
    counts = summary["group"].value_counts().to_dict() if len(summary) else {}
    keys = ["all"]
    options = [f"全部 {len(summary)}"]
    for key, label in GROUPS:
        count = int(counts.get(key, 0))
        if not count:
            continue
        keys.append(key)
        options.append(f"{label} {count}")
    other = int(counts.get("", 0))
    if other:
        keys.append("")
        options.append(f"未分類 {other}")
    if len(options) < 2:
        st.session_state["late-group-key"] = "all"
        return "all"
    saved = st.session_state.get("late-group-key", "all")
    if saved not in keys:
        saved = "all"
    label = options[keys.index(saved)]
    if st.session_state.get("late-group") not in options:
        st.session_state["late-group"] = label
    picked = st.segmented_control("組別", options, key="late-group") or label
    choice = keys[options.index(picked)] if picked in options else "all"
    st.session_state["late-group-key"] = choice
    return choice


def _paint_bonus(frame):
    def paint(row):
        styles = [""] * len(row)
        if _text(row.get("勤工獎")) == "影響勤工獎" and "勤工獎" in row.index:
            styles[list(row.index).index("勤工獎")] = "color: #C0392B; font-weight: 700"
        return styles
    return frame.style.apply(paint, axis=1)


def _late_bytes(shown):
    from payroll.core.excel_io import safe_frame
    view = safe_frame(shown.drop(columns=["group", "roster_names"], errors="ignore").rename(columns=_LATE_LABELS))
    buffer = BytesIO()
    with pd.ExcelWriter(buffer, engine="xlsxwriter") as writer:
        view.to_excel(writer, index=False, sheet_name="遲到統計")
        ws = writer.sheets["遲到統計"]
        wrap_fmt = writer.book.add_format({"text_wrap": True, "valign": "top"})
        for idx, col in enumerate(view.columns):
            if col in {"遲到日期", "加班日期"}:
                ws.set_column(idx, idx, 72, wrap_fmt)
            else:
                ws.set_column(idx, idx, max(12, min(22, len(str(col)) * 2 + 4)))
    return buffer.getvalue()


def _export_late(shown, month_key):
    st.download_button(
        "下載遲到統計",
        data=lambda: _late_bytes(shown),
        file_name=f"遲到統計_{month_key}.xlsx",
        key="late-export",
        on_click="ignore",
    )


def _person_label(row, index):
    return " ".join(part for part in (_text(row["employee_no"]), _text(row["name"])) if part) or f"{index}"


def _show_late_notes(dates):
    """One block per late day. The sentence wraps, and the four clocks sit on the next line."""
    blocks = [block.strip() for block in _text(dates).split("\n\n") if block.strip()]
    if not blocks:
        return
    notes = []
    for block in blocks:
        lines = [line.strip() for line in block.split("\n") if line.strip()]
        body = f"<div>{html.escape(lines[0])}</div>"
        for line in lines[1:]:
            body += f'<div class="gh-late-next">{html.escape(line)}</div>'
        notes.append(f'<div class="gh-late-note">{body}</div>')
    st.markdown("".join(notes), unsafe_allow_html=True)


def _late_checked(info):
    path = info["system"] / "late_checked.txt"
    if path.exists():
        st.caption(f"上次核對：{path.read_text(encoding='utf-8').strip()}")
    if st.button("已核對遲到", key="late-checked"):
        from app.state import mark_late_checked
        mark_late_checked(info)
        st.toast("已記錄本月的遲到核對。")
        st.rerun()


@st.cache_data(ttl=3600, max_entries=4, show_spinner=False)
def _counted_days(days, daka, daka_stamp):
    from payroll.attendance.daka import punch_logs
    del daka_stamp
    logs = punch_logs(daka)
    return add_punch_counts(days, {key: len(value) for key, value in logs.items()}, logs)


@st.cache_data(ttl=3600, max_entries=8, show_spinner=False)
def _late_table(days, links, hide):
    return late_summary(days, links, hide_within_grace=hide)


@st.fragment
def _late_report(info, staff):
    days, note = _load_month_days(info, info, DEMO)
    if days is None:
        from payroll.core.history import is_issued
        if is_issued(info["key"]):
            empty_state(
                "這個月沒有出勤紀錄",
                note or "已出糧，只供查看。",
                "前往出糧下載檔案",
                "screens/payout.py",
            )
        else:
            empty_state("沒有出勤紀錄", note or "DAKA 還沒有同步。")
        return
    if note:
        st.info(note)
    if "Name" not in days.columns or not len(days):
        _empty("這個月沒有出勤紀錄", "DAKA 同步之後，這裡會列出遲到的同事。")
        return
    top_bar = st.columns([2.2, 1.0], vertical_alignment="center")
    with top_bar[0]:
        _late_checked(info)
    with top_bar[1]:
        with st.container(horizontal=True, horizontal_alignment="right"):
            with st.popover("計分規則", icon=":material/help:"):
                st.caption(
                    f"單次遲到超過 {LATE_GRACE_MINUTES} 分鐘影響勤工獎；{LATE_GRACE_MINUTES} 分鐘內保留。"
                    "寫字樓、兼職及內地勞工不設勤工獎。打卡少於 4 次或打滿 4 次遲到會顯示完整時段方便核對。"
                )
    if info["daka"].exists():
        days = _counted_days(days, info["daka"], info["daka"].stat().st_mtime_ns)
    late_names = sorted({
        _text(name) for name, minutes in zip(days["Name"], pd.to_numeric(days["Late"], errors="coerce").fillna(0))
        if _text(name) and minutes > 0
    })
    links = link_groups(late_names, staff, _pay_tables(), _part_time_people(staff), shops_by_name(days))
    # The toggle and the search already wrote their values before this run.
    hide = bool(st.session_state.get("late-hide-small"))
    summary = _late_table(days, links, hide)
    with st.container(border=True):
        choice = _group_choice(summary)
        with st.container(horizontal=True, vertical_alignment="bottom"):
            st.toggle(f"隱藏 {LATE_GRACE_MINUTES} 分鐘或以下", key="late-hide-small")
            st.text_input(
                "搜尋姓名或員工編號",
                key="late-query",
                type="search",
                live=True,
                placeholder="輸入姓名或編號即時搜尋…",
                width="stretch",
            )
    query = _text(st.session_state.get("late-query"))
    if choice != "all":
        summary = summary[summary["group"].astype(str).eq(choice)]
    needle = _text(query).lower()
    if needle:
        summary = summary[summary.apply(
            lambda row: needle in f"{row['employee_no']} {row['name']}".lower(), axis=1,
        )]
    people = len(summary)
    times = int(summary["times"].sum()) if people else 0
    minutes = int(summary["minutes"].sum()) if people else 0
    over = int(summary["affects_bonus"].astype(str).eq("影響勤工獎").sum()) if people else 0
    cards = (
        ("遲到人數", people, "有遲到的同事", "todo" if people else "ok"),
        ("遲到次數", times, "一人一日計一次", "info"),
        ("遲到分鐘", minutes, "全部加起來", "info"),
        (f"逾{LATE_GRACE_MINUTES}分鐘", over, "單次超過會沒有勤工獎", "block" if over else "ok"),
    )
    columns = st.columns(4)
    for column, (label, value, note_text, tone) in zip(columns, cards):
        with column:
            kpi(label, value, note_text, tone)
    if not people:
        _empty("沒有符合的遲到", "可以改組別，或關掉「隱藏 5 分鐘或以下」。")
        return
    if choice == "all" and len(summary["group"].unique()) > 1:
        from app.components.charts import lateness_group_bars
        label_map = {key: label for key, label in GROUPS}
        by_group = (
            summary.groupby("group", as_index=False)["minutes"].sum()
            .sort_values("minutes", ascending=False)
        )
        by_group["組別"] = by_group["group"].map(lambda g: label_map.get(g, "未分類"))
        by_group = by_group.rename(columns={"minutes": "遲到分鐘"})[["組別", "遲到分鐘"]]
        st.write("")
        with st.container(border=True):
            st.markdown("**各組別遲到總分鐘**")
            lateness_group_bars(by_group, height=max(190, min(300, 42 * len(by_group) + 60)))
    st.write("")
    view = summary.drop(columns=["group", "roster_names", "dates", "ot_dates"]).rename(columns=_LATE_LABELS)
    peak = max(int(summary["minutes"].max()), 1)
    st.dataframe(
        _paint_bonus(view),
        hide_index=True,
        width="stretch",
        alt="各員工本月遲到次數和分鐘",
        column_config={
            "姓名": st.column_config.TextColumn("姓名", pinned=True),
            "員工編號": st.column_config.TextColumn("員工編號", width="small"),
            "遲到分鐘": st.column_config.ProgressColumn(
                "遲到分鐘", min_value=0, max_value=peak, format="%d", color="#C8963E", width="medium",
            ),
            "加班時數": st.column_config.NumberColumn(
                "加班時數", width="small", format="%.1f",
                help="零售同事本月的加班。遲到和早退可以用這些時間補鐘。",
            ),
            "勤工獎": st.column_config.TextColumn(
                "勤工獎", width="small",
                help=f"兼職、內地勞工和寫字樓沒有勤工獎。其他人單次超過 {LATE_GRACE_MINUTES} 分鐘就沒有。",
            ),
        },
    )
    _export_late(summary, info["key"])
    labels = []
    seen = {}
    for index, row in summary.iterrows():
        label = _person_label(row, index)
        if label in seen:
            label = f"{label} {len(seen)}"
        seen[label] = index
        labels.append(label)
    _choose("late-person", labels, labels[0])
    picked_person = st.selectbox("查看一人", labels, key="late-person")
    person = summary.loc[seen[picked_person]]
    st.caption(f"{_text(person['name'])} 的遲到日期。一句太長會換到下一行；打滿 4 次時，四個時間在下一行。")
    _show_late_notes(person["dates"])
    if _text(person.get("group")) == "bg_retail" and _text(person.get("ot_dates")):
        st.caption("這位零售同事本月有加班。遲到和早退可以用這些時間補鐘。")
        _show_late_notes(person["ot_dates"])


def page_attendance():
    info, readonly, draft, staff, _table = _context(steps=True, edit=True, build=False)
    status = cached_step_status(info, draft, staff, _table)
    page_header("出勤紀錄", _month_label(info["key"]), purpose="核對每日打卡、遲到統計，以及自動名字配對。")
    from app.views.cctv import month_alert
    from payroll.core.history import is_issued
    issued = is_issued(info["key"])
    if not issued:
        month_alert(draft)
    roster_left, daka_left, _has_any = unmatched_names_status(info)
    unmatched = list(dict.fromkeys(roster_left + daka_left))
    unmatched_n = len(unmatched)
    if unmatched_n and not issued:
        sample = "、".join(unmatched[:5])
        more = f" 等共 {unmatched_n} 個" if unmatched_n > 5 else ""
        st.warning(
            f"系統自動配對後仍有未識別名字：{sample}{more}。請切換至「名字配對」分頁確認。",
            title=f"有 {unmatched_n} 個名字尚未配對",
            icon=":material/link_off:",
        )
    names_tab_label = f"名字配對 ({unmatched_n})" if unmatched_n else "名字配對"
    daily, late, names_tab = st.tabs(
        ["每日紀錄", "遲到統計", names_tab_label],
        on_change="rerun",
        key="attendance-tabs",
    )
    if daily.open:
        with daily:
            _daily_record(info, status, staff, readonly)
    if late.open:
        with late:
            _late_report(info, staff)
    if names_tab.open:
        with names_tab:
            from app.views.names import render_names_panel
            render_names_panel(info, staff, readonly)
