"""The first screen: one day, one card per shop."""

import html
from datetime import date, datetime, timedelta

import pandas as pd
import streamlit as st

from app.components.tables import style_days
from app.components.theme import inject, show_logo
from payroll.core.config import roster_sources
from payroll.daka.daka_inbox import read_status
from payroll.attendance.today import (
    expected, for_board, google_sheets_present, load_day, location_for, missed, roster_files,
)
from payroll.core.settings import locations as location_rows

def _banner():
    import os
    if os.environ.get("PAYROLL_DEMO") == "1":
        st.markdown(
            '<div class="payroll-banner">示範模式：資料是十月副本，改動不影響真實資料</div>',
            unsafe_allow_html=True,
        )


def _health():
    from app.state import data_warnings
    for note in data_warnings():
        st.warning(note)


def _export_time(status):
    server = status.get("server") or {}
    return server.get("time") or ""


def _notice():
    from app.context import _pull_daka
    forced = st.session_state.pop("today-force", False)
    if forced:
        st.session_state["daka_notice"] = _pull_daka(force=True)
        try:
            from payroll.ingest.worker import run_once
            run_once(force=True)
        except Exception as error:
            st.session_state["daka_notice"] = str(error)
    else:
        from payroll.ingest.worker import ensure
        picked = st.session_state.get("board-date")
        month = ""
        if hasattr(picked, "year"):
            month = f"{picked.year}-{picked.month:02d}"
        ensure(month or None)
    status = read_status()
    notice = st.session_state.get("daka_notice") or ""
    if forced and not notice and not st.session_state.get("daka_requested"):
        exported = _export_time(status)
        if exported:
            notice = f"已是最新。這份匯出是 {exported}，在這之後的打卡還未包括。"
            st.session_state["daka_notice"] = notice
    if not notice and status and status.get("ok") is False:
        notice = status.get("message") or ""
    return status.get("pulled_at") or "未同步", _export_time(status), notice


@st.fragment(run_every=15)
def _wait_for_export():
    """Watch for the export a shared-drive request asked for, then reload the page."""
    asked = st.session_state.get("daka_requested")
    if not asked:
        return
    exported = _export_time(read_status())
    if exported and exported >= asked:
        from payroll.ingest.worker import run_once
        try:
            run_once(force=True)
        except Exception:
            pass
        st.session_state.pop("daka_requested", None)
        st.session_state["daka_notice"] = f"已更新。這份匯出是 {exported}。"
        st.rerun(scope="app")


def _watch_daka():
    """Remember the latest attendance revision. The today panel refreshes on its own timer."""
    from payroll.ingest.store import revision

    st.session_state["ingest_rev"] = revision()


def _board_stamp(day):
    """Cheap fingerprint of the roster copies and the DAKA file. Excel is not opened."""
    from payroll.ingest.store import revision, roster_ready

    key = f"{day.year}-{day.month:02d}"
    if roster_ready(key):
        return ("db", key, day.isoformat(), revision())
    info, found, missing = roster_files(day)
    marks = []
    daka = info["daka"]
    if daka.exists():
        marks.append(daka.stat().st_mtime_ns)
    for _shop, path, _sheet in found:
        try:
            marks.append(path.stat().st_mtime_ns)
        except OSError:
            marks.append(0)
    return (day.isoformat(), tuple(missing), tuple(marks))


def _load_board(day):
    """Read the day's roster and punches once, then reuse them until a file changes."""
    stamp = _board_stamp(day)
    cached = st.session_state.get("today-cache")
    if cached and cached[0] == stamp:
        evidence, missing = cached[1], cached[2]
    else:
        evidence, missing = load_day(day)
        st.session_state["today-cache"] = (stamp, evidence, missing)
    return for_board(evidence, day), missing


def _rows(frame, place):
    if not len(frame):
        return frame
    keep = frame["Chosen shop"].map(lambda shop: place in location_for(shop))
    shown = frame.loc[keep].copy()
    if not len(shown):
        return shown
    shown["_miss"] = shown["Status"].astype(str).str.contains("缺卡")
    shown["_in"] = shown["DAKA in"].astype(str)
    shown = shown.sort_values(["_miss", "_in"], ascending=[False, True])
    return shown.drop(columns=["_miss", "_in"])


def _minutes(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0
    return 0 if pd.isna(number) else number


def _counts(frame, day):
    if not len(frame):
        return 0, 0, 0, 0
    due = int(frame.apply(expected, axis=1).sum())
    late = int((pd.to_numeric(frame["Late"], errors="coerce").fillna(0) > 0).sum())
    overtime = int((pd.to_numeric(frame["OT"], errors="coerce").fillna(0) > 0).sum())
    absent = int(frame.apply(lambda row: missed(row, day), axis=1).sum())
    return due, late, overtime, absent


def _match(frame, test):
    if frame is None or not len(frame):
        return frame
    return frame[frame.apply(test, axis=1)]


def _lunch_info(row):
    from payroll.attendance.daka import LUNCH_ALERT_MINUTES, is_office_shift, lunch_span

    if is_office_shift(
        row.get("Chosen shop"),
        row.get("DAKA in place") or row.get("DAKA place"),
        row.get("Rosters"),
    ):
        return "", "", 0, False
    mins = int(_minutes(row.get("Lunch mins")))
    lunch_text = str(row.get("Lunch") or "").strip()
    if mins > 0 and "–" in lunch_text:
        l_out, l_in = [part.strip() for part in lunch_text.split("–", 1)]
    else:
        l_out, l_in, mins = lunch_span(row.get("DAKA clocks") or "")
    return l_out, l_in, mins, mins > LUNCH_ALERT_MINUTES


def _buckets(frame, day):
    """The KPI cards. Each one opens the names, roster facts, and punch evidence."""
    due = _match(frame, expected)
    absent = _match(frame, lambda row: missed(row, day))
    arrived = _match(frame, lambda row: expected(row) and not missed(row, day))
    late = _match(frame, lambda row: _minutes(row.get("Late")) > 0)
    long_lunch = _match(frame, lambda row: _lunch_info(row)[3])
    return (
        ("due", "應出勤", due, "info"),
        ("here", "已到", arrived, "ok"),
        ("late", "遲到", late, "block"),
        ("miss", "缺勤", absent, "block"),
        ("lunch", "午膳超時", long_lunch, "block"),
    )


def _fact(row):
    from payroll.core.settings import shop_label
    shop = shop_label(row.get("Chosen shop"))
    roster = str(row.get("Roster cell") or "").strip()
    listed = str(row.get("Rosters") or "").strip()
    fact = " · ".join(part for part in (shop, roster) if part and part.lower() != "nan")
    if listed and listed.lower() != "nan" and listed not in fact:
        fact = f"{fact}（{listed}）" if fact else listed
    return fact or "—"


def _evidence(row):
    parts = []
    clock_in = str(row.get("DAKA in") or "").strip()
    clock_out = str(row.get("DAKA out") or "").strip()
    in_place = str(row.get("DAKA in place") or "").strip()
    out_place = str(row.get("DAKA out place") or "").strip()
    if clock_in and clock_in.lower() != "nan":
        parts.append(f"上班 {clock_in}" + (f" {in_place}" if in_place and in_place.lower() != "nan" else ""))
    if clock_out and clock_out.lower() != "nan":
        parts.append(f"下班 {clock_out}" + (f" {out_place}" if out_place and out_place.lower() != "nan" else ""))
    late = _minutes(row.get("Late"))
    if late:
        parts.append(f"遲到 {int(late)} 分鐘")
    early = _minutes(row.get("Early"))
    if early:
        parts.append(f"早退 {int(early)} 分鐘")
    overtime = _minutes(row.get("OT"))
    if overtime:
        parts.append(f"加班 {overtime:g} 小時")
    l_out, l_in, l_mins, l_over = _lunch_info(row)
    if l_over:
        parts.append(f"午膳超時 {l_mins} 分鐘（{l_out}–{l_in}）")
    status = str(row.get("Status") or "").strip()
    if status and status.lower() != "nan" and status not in " ".join(parts):
        parts.append(status)
    return "；".join(parts) or "沒有打卡"


def _evidence_table(people):
    rows = [
        {"姓名": row.get("Name") or "—", "更表": _fact(row), "打卡紀錄": _evidence(row)}
        for _, row in people.iterrows()
    ]
    return pd.DataFrame(rows)


_WEEKDAYS = ("一", "二", "三", "四", "五", "六", "日")


def _chinese_date(day):
    return f"{day.year}年{day.month}月{day.day}日（星期{_WEEKDAYS[day.weekday()]}）"


def _show_bucket(people, label=""):
    if people is None or not len(people):
        st.info("這個分類沒有人。")
        return
    st.dataframe(
        _evidence_table(people),
        hide_index=True,
        width="stretch",
        alt=f"{label or '今日出勤'}名單",
        column_config={
            "姓名": st.column_config.TextColumn("姓名", width="medium", pinned=True),
            "更表": st.column_config.TextColumn("更表", width="large"),
            "打卡紀錄": st.column_config.TextColumn("打卡紀錄", width="large"),
        },
    )


def _kpi_tabs(frame, day):
    buckets = _buckets(frame, day)
    known = {code for code, _label, _people, _tone in buckets}
    choice = st.session_state.get("today-bucket", "due")
    if choice not in known:
        choice = "due"
    with st.container(horizontal=True):
        for code, label, people, tone in buckets:
            count = 0 if people is None else len(people)
            kind = tone if count else "muted"
            marked = " gh-kpi-on" if choice == code else ""
            with st.container():
                st.markdown(
                    f'<div class="pay-kpi pay-kpi-{kind} gh-kpi-face{marked}">'
                    f'<span class="pay-kpi-label">{html.escape(str(label))}</span>'
                    f'<span class="pay-kpi-value">{count}</span></div>',
                    unsafe_allow_html=True,
                )
                if st.button(label, key=f"today-kpi-{code}", width="stretch") and choice != code:
                    st.session_state["today-bucket"] = code
                    st.rerun()
    return next((label, people) for code, label, people, _tone in buckets if code == choice)


def _shop_breakdown(frame, day):
    rows = []
    for label, _codes in location_rows():
        people = _rows(frame, label)
        if not len(people):
            continue
        due, late, _ot, absent = _counts(people, day)
        if not due:
            continue
        arrived = max(due - absent, 0)
        on_time = max(arrived - late, 0)
        rows.append({"地點": label, "準時": on_time, "遲到": late, "缺勤": absent})
    return pd.DataFrame(rows)


def _greeting():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from app.auth import active_user
    from payroll.core.settings import display_name, timezone_name

    try:
        hour = datetime.now(ZoneInfo(timezone_name())).hour
    except Exception:
        hour = datetime.now().hour
    hello = "早晨" if hour < 12 else "午安" if hour < 18 else "晚安"
    return f"{hello}，{display_name(active_user())}"


def _relative(when):
    from datetime import datetime
    if when is None:
        return "未同步", "muted", ""
    delta = datetime.now() - when
    minutes = int(delta.total_seconds() // 60)
    if minutes < 1:
        text = "剛剛"
    elif minutes < 60:
        text = f"{minutes} 分鐘前"
    else:
        text = f"{minutes // 60} 小時前"
    if delta > timedelta(hours=24):
        tone = "bad"
    elif delta > timedelta(hours=2):
        tone = "warn"
    else:
        tone = "ok"
    exact = when.strftime("%Y-%m-%d %H:%M")
    return text, tone, exact


_ROSTER_SCAN = {"folder": "", "at": 0.0, "when": None}


def _newest_roster(folder):
    """The newest roster file. The folder walk is reused for a minute."""
    import time
    now = time.time()
    key = str(folder)
    if _ROSTER_SCAN["folder"] == key and now - _ROSTER_SCAN["at"] < 60:
        return _ROSTER_SCAN["when"]
    newest = None
    files = [path for path in folder.rglob("*") if path.is_file() and not path.name.startswith("~$")]
    if files:
        newest = datetime.fromtimestamp(max(path.stat().st_mtime for path in files))
    _ROSTER_SCAN.update(folder=key, at=now, when=newest)
    return newest


def _freshness(updated, exported):
    from datetime import datetime
    from pathlib import Path

    from payroll.core.config import roster_copy_dir
    from payroll.staff.store import last_updated

    def _parsed(text):
        text = str(text or "").strip()
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
            try:
                return datetime.strptime(text, fmt)
            except ValueError:
                continue
        return None

    items = [("DAKA", _parsed(updated))]
    newest = None
    folder = roster_copy_dir()
    if folder and Path(folder).exists():
        newest = _newest_roster(Path(folder))
    items.append(("更表", newest))
    items.append(("員工檔", last_updated()))
    chips = []
    for label, when in items:
        text, tone, exact = _relative(when)
        kind = tone if tone in {"ok", "warn", "bad", "muted"} else "muted"
        chips.append(
            f'<span class="gh-badge gh-badge-{kind}" title="{html.escape(str(exact or ""), quote=True)}">'
            f'{html.escape(str(label))} · {html.escape(str(text))}</span>'
        )
    if exported:
        chips.append(f'<span class="gh-badge gh-badge-muted">匯出 · {html.escape(str(exported))}</span>')
    st.markdown(f'<div class="gh-strip">{"".join(chips)}</div>', unsafe_allow_html=True)


def _month_progress():
    from app.state import chosen_month, month_choices, month_progress
    from payroll.core.config import parse_month
    import os

    if os.environ.get("PAYROLL_DEMO") == "1":
        key = "2026-10"
    else:
        options, suggested = month_choices()
        key = chosen_month(options, suggested, st.session_state.get("payroll-month"))
    try:
        info = parse_month(key)
        rows = month_progress(info)
    except (OSError, SystemExit):
        return
    year, month = key.split("-")
    parts = [f'<span class="gh-ribbon-title">{year}年{int(month)}月 出糧進度</span>']
    found_todo = False
    for index, (label, done) in enumerate(rows):
        if index:
            parts.append('<span class="gh-step-sep">›</span>')
        if done:
            cls, mark = "gh-step-done", "✓"
        elif not found_todo:
            cls, mark = "gh-step-todo", "●"
            found_todo = True
        else:
            cls, mark = "gh-step-wait", "○"
        parts.append(f'<span class="gh-step {cls}">{mark} {html.escape(str(label))}</span>')
    st.markdown(f'<div class="gh-ribbon">{"".join(parts)}</div>', unsafe_allow_html=True)


@st.fragment
def _board_explorer(frame, missing, picked):
    """Interactive KPI cards, ECharts visual row, live search, and per-shop roster tables."""
    from app.components.charts import attendance_ring, shop_attendance_bars

    _due, late, overtime, absent = _counts(frame, picked)
    arrived = max(_due - absent, 0)
    on_time = max(arrived - late, 0)

    bucket_label, selected = _kpi_tabs(frame, picked)

    if _due:
        st.write("")
        shop_df = _shop_breakdown(frame, picked)
        chart_h = max(260, len(shop_df) * 28 + 56) if len(shop_df) else 260
        charts = st.columns([1.0, 1.55], gap="medium")
        with charts[0]:
            with st.container(border=True):
                st.markdown("**今日準時率**")
                attendance_ring(on_time, late, absent, height=chart_h)
                st.caption(f"準時 {on_time} 人 · 遲到 {late} 人 · 缺勤 {absent} 人 · 加班 {overtime} 人")
        with charts[1]:
            with st.container(border=True):
                st.markdown("**各地點出勤分佈**")
                if len(shop_df):
                    shop_attendance_bars(shop_df, height=chart_h)
                else:
                    st.info("各地點未有應出勤紀錄。")

    st.write("")
    search_col, count_col = st.columns([2.2, 1.0], vertical_alignment="center")
    with search_col:
        query = (
            st.text_input(
                "搜尋姓名",
                key="today-query",
                type="search",
                live=True,
                placeholder="輸入同事姓名即時篩選…",
                label_visibility="collapsed",
            )
            or ""
        ).strip()
    filtered = frame
    if query and len(frame):
        filtered = frame[frame["Name"].astype(str).str.contains(query, case=False, regex=False)]
        if selected is not None and len(selected):
            selected = selected[selected["Name"].astype(str).str.contains(query, case=False, regex=False)]
    shown_count = 0 if selected is None else len(selected)
    with count_col:
        st.caption(f"目前分類：**{bucket_label}**（{shown_count} 人）")

    _show_bucket(selected, bucket_label)

    none_found = len(missing) == len(roster_sources())
    if none_found and google_sheets_present(picked):
        st.info(
            f"{picked.month}月的更表在 Google 試算表裡。程式只能讀 Excel 副本，所以還不能判斷誰缺勤。"
            "請到 script.google.com 執行一次 copyRosters，等 Drive 同步後再打開這一頁。"
        )
    elif none_found:
        st.info("更表副本還沒有，不能判斷誰缺勤。")

    places = []
    for label, _codes in location_rows():
        people = _rows(filtered, label)
        absent_files = [] if none_found else [name for name in missing if _file_place(name) == label]
        if not len(people) and not absent_files:
            continue
        if query and not len(people):
            continue
        places.append((label, people, absent_files))
    if places:
        st.markdown("**各地點出勤名單**")
        options = [f"{label} ({len(people)})" for label, people, _files in places]
        choice = st.segmented_control(
            "地點",
            options,
            default=options[0],
            required=True,
            key="today-place",
            label_visibility="collapsed",
        ) or options[0]
        label, people, absent_files = places[options.index(choice)] if choice in options else places[0]
        for name in absent_files:
            st.caption(f"找不到更表 {name}")
        if len(people):
            st.dataframe(style_days(people), hide_index=True, width="stretch", alt=f"{label}出勤名單")
        else:
            st.info(f"{label} 沒有人。")


def render():
    inject()
    show_logo()
    _banner()
    _health()
    today = date.today()
    if "board-date" not in st.session_state:
        st.session_state["board-date"] = today
    updated, exported, notice = _notice()
    st.session_state["daka_shown"] = exported
    if st.session_state.get("daka_requested"):
        _wait_for_export()
    else:
        _watch_daka()

    picked = st.session_state.get("board-date", today)
    head = st.columns([1.25, 1.75], vertical_alignment="bottom")
    with head[0]:
        st.markdown(
            f'<h1 class="gh-greet">{html.escape(_greeting())}</h1>'
            f'<p class="gh-date">{_chinese_date(picked)} · 今日出勤</p>',
            unsafe_allow_html=True,
        )
    with head[1]:
        with st.container(horizontal=True, vertical_alignment="bottom", horizontal_alignment="right"):
            if st.button("今天", key="today-now"):
                st.session_state["board-date"] = today
                st.rerun()
            if st.button("昨天", key="today-yesterday"):
                st.session_state["board-date"] = today - timedelta(days=1)
                st.rerun()
            picked = st.date_input("日期", key="board-date", format="YYYY-MM-DD", label_visibility="collapsed")
            if st.button("同步 DAKA", key="today-refresh", icon=":material/sync:"):
                st.session_state["today-force"] = True
                st.rerun()
            if st.button("更新更表", key="today-roster", icon=":material/calendar_month:"):
                from app.context import refresh_rosters
                from payroll.core.config import parse_month
                month = parse_month(f"{picked.year}-{picked.month:02d}")
                if refresh_rosters(month):
                    st.rerun()

    if notice:
        st.warning(notice)
    from app.views.cctv import home_panel
    home_panel()
    _freshness(updated, exported)
    _month_progress()
    frame, missing = _load_board(picked)
    _board_explorer(frame, missing, picked)


def _file_place(file_name):
    from payroll.core.settings import file_places
    rules = file_places()
    for token, label in rules:
        if token in file_name:
            return label
    return ""
