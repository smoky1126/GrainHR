"""Daily operations board: live attendance KPIs, shop distribution, and unified lookup."""

import html
from datetime import date, datetime, timedelta

import pandas as pd
import streamlit as st

from app.components.cards import kpi
from app.components.tables import style_days
from app.components.theme import inject, show_logo
from payroll.attendance.today import (
    expected, for_board, google_sheets_present, load_day, location_for, missed, roster_files,
)
from payroll.core.config import roster_sources
from payroll.core.settings import locations as location_rows, lunch_alert_minutes
from payroll.daka.daka_inbox import read_status


def _banner():
    import os
    if os.environ.get("PAYROLL_DEMO") == "1":
        st.info("示範模式：資料為十月副本，改動不影響真實資料。", icon=":material/science:")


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
            notice = f"已是最新（匯出時間 {exported}）。"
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
        st.session_state["daka_notice"] = f"已更新（匯出時間 {exported}）。"
        st.rerun(scope="app")


def _watch_daka():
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


def _minutes(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0
    return 0 if pd.isna(number) else number


def _lunch_info(row, limit=None):
    from payroll.attendance.daka import extra_lunch_minutes, is_office_shift, lunch_span

    if limit is None:
        limit = lunch_alert_minutes()
    if is_office_shift(
        row.get("Chosen shop"),
        row.get("DAKA in place") or row.get("DAKA place"),
        row.get("Rosters"),
        row.get("DAKA out place"),
    ):
        return "", "", 0, False
    clocks = row.get("DAKA clocks")
    clocks_text = "" if (clocks is None or (isinstance(clocks, float) and pd.isna(clocks))) else str(clocks).strip()
    if clocks_text:
        l_out, l_in, mins = lunch_span(clocks_text)
    else:
        mins = int(_minutes(row.get("Lunch mins")))
        lunch_text = str(row.get("Lunch") or "").strip()
        if mins > 0 and "–" in lunch_text:
            l_out, l_in = [part.strip() for part in lunch_text.split("–", 1)]
        else:
            l_out, l_in, mins = "", "", 0
    extra_m = extra_lunch_minutes(row.get("Chosen shop"), row.get("Roster cell"))
    return l_out, l_in, mins, mins > (limit + extra_m)


def _analyze_frame(frame, day):
    """Single-pass classification for KPIs, buckets, and per-location chart."""
    if frame is None or not len(frame):
        empty = frame if frame is not None else pd.DataFrame()
        return {
            "due": empty, "here": empty, "late": empty, "miss": empty, "lunch": empty,
            "counts": (0, 0, 0, 0, 0),
            "shop_df": pd.DataFrame(),
            "locations": [],
        }
    limit = lunch_alert_minutes()
    n = len(frame)
    due_mask = [False] * n
    miss_mask = [False] * n
    here_mask = [False] * n
    late_mask = [False] * n
    lunch_mask = [False] * n
    ot_count = 0
    shop_stats = {}
    row_places = []

    late_vals = pd.to_numeric(frame["Late"], errors="coerce").fillna(0).tolist() if "Late" in frame.columns else [0] * n
    ot_vals = pd.to_numeric(frame["OT"], errors="coerce").fillna(0).tolist() if "OT" in frame.columns else [0] * n

    for idx, (_, row) in enumerate(frame.iterrows()):
        is_due = bool(expected(row))
        is_miss = bool(missed(row, day))
        is_here = is_due and not is_miss
        is_late = late_vals[idx] > 0
        is_lunch = _lunch_info(row, limit=limit)[3]
        due_mask[idx] = is_due
        miss_mask[idx] = is_miss
        here_mask[idx] = is_here
        late_mask[idx] = is_late
        lunch_mask[idx] = is_lunch
        if ot_vals[idx] > 0:
            ot_count += 1
        places = location_for(row.get("Chosen shop"))
        row_places.append(places)
        if is_due:
            for place in places:
                stat = shop_stats.setdefault(place, [0, 0, 0])
                if is_miss:
                    stat[2] += 1
                elif is_late:
                    stat[1] += 1
                else:
                    stat[0] += 1

    shop_rows = []
    ordered_places = []
    for label, _codes in location_rows():
        has_any = any(label in places for places in row_places)
        if has_any:
            ordered_places.append(label)
        if label in shop_stats:
            on_t, lt, ab = shop_stats[label]
            shop_rows.append({"地點": label, "準時": on_t, "遲到": lt, "缺勤": ab})

    return {
        "due": frame.iloc[[i for i, flag in enumerate(due_mask) if flag]],
        "here": frame.iloc[[i for i, flag in enumerate(here_mask) if flag]],
        "late": frame.iloc[[i for i, flag in enumerate(late_mask) if flag]],
        "miss": frame.iloc[[i for i, flag in enumerate(miss_mask) if flag]],
        "lunch": frame.iloc[[i for i, flag in enumerate(lunch_mask) if flag]],
        "counts": (sum(due_mask), sum(here_mask), sum(late_mask), sum(miss_mask), ot_count),
        "shop_df": pd.DataFrame(shop_rows),
        "locations": ordered_places,
        "row_places": row_places,
    }


_WEEKDAYS = ("一", "二", "三", "四", "五", "六", "日")


def _chinese_date(day):
    return f"{day.year}年{day.month}月{day.day}日（星期{_WEEKDAYS[day.weekday()]}）"


def _greeting():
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
    return text, tone, when.strftime("%Y-%m-%d %H:%M")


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
    chips_html = []
    for label, when in items:
        text, tone, exact = _relative(when)
        kind = tone if tone in {"ok", "warn", "bad", "muted"} else "muted"
        chips_html.append(
            f'<span class="gh-badge gh-badge-{kind}" title="{html.escape(str(exact or ""), quote=True)}">'
            f'{html.escape(str(label))} · {html.escape(str(text))}</span>'
        )
    if exported:
        chips_html.append(f'<span class="gh-badge gh-badge-muted">匯出 · {html.escape(str(exported))}</span>')
    st.markdown(f'<div class="gh-strip">{"".join(chips_html)}</div>', unsafe_allow_html=True)


def _sort_attendance(frame):
    if frame is None or not len(frame):
        return frame
    shown = frame.copy()
    shown["_miss"] = shown["Status"].astype(str).str.contains("缺卡") if "Status" in shown.columns else False
    shown["_in"] = shown["DAKA in"].astype(str) if "DAKA in" in shown.columns else ""
    shown = shown.sort_values(["_miss", "_in"], ascending=[False, True])
    return shown.drop(columns=["_miss", "_in"])


@st.fragment
def _board_explorer(frame, missing, picked):
    """Executive KPI row, ECharts distribution, and one unified filterable roster table."""
    from app.components.charts import attendance_ring, shop_attendance_bars

    stats = _analyze_frame(frame, picked)
    due_n, here_n, late_n, miss_n, ot_n = stats["counts"]
    on_time = max(here_n - late_n, 0)
    lunch_n = len(stats["lunch"])

    # Clean 5-card KPI row
    cards = (
        ("應出勤", due_n, "今日排班", "info"),
        ("已到", here_n, f"準時 {on_time} 人", "ok" if here_n else "muted"),
        ("遲到", late_n, "需要留意" if late_n else "全部準時", "warn" if late_n else "muted"),
        ("缺勤", miss_n, "未有打卡" if miss_n else "無缺勤", "block" if miss_n else "muted"),
        ("午膳超時", lunch_n, f"超過 {lunch_alert_minutes()} 分鐘", "block" if lunch_n else "muted"),
    )
    cols = st.columns(5, gap="small")
    for col, (label, val, note, tone) in zip(cols, cards):
        with col:
            kpi(label, val, note, tone)

    if due_n:
        st.space("small")
        shop_df = stats["shop_df"]
        chart_h = max(250, len(shop_df) * 28 + 56) if len(shop_df) else 250
        charts = st.columns([1.0, 1.6], gap="medium")
        with charts[0]:
            with st.container(border=True):
                st.markdown("**今日準時率**")
                attendance_ring(on_time, late_n, miss_n, height=chart_h)
                st.caption(f"準時 {on_time} · 遲到 {late_n} · 缺勤 {miss_n} · 加班 {ot_n}")
        with charts[1]:
            with st.container(border=True):
                st.markdown("**各地點出勤分佈**")
                if len(shop_df):
                    shop_attendance_bars(shop_df, height=chart_h)
                else:
                    st.info("各地點未有應出勤紀錄。")

    none_found = len(missing) == len(roster_sources())
    if none_found and google_sheets_present(picked):
        st.info(
            f"{picked.month}月更表尚未匯出副本，暫未能判斷缺勤。請等待定時複製或執行 copyRosters。",
            title="未有更表副本",
        )
    elif none_found:
        st.info("尚未找到更表副本，暫未能判斷缺勤。")

    # Single unified attendance list (replaces the old duplicate stacked tables)
    st.space("small")
    bucket_defs = [
        ("due", f"應出勤 ({due_n})"),
        ("here", f"已到 ({here_n})"),
        ("late", f"遲到 ({late_n})"),
        ("miss", f"缺勤 ({miss_n})"),
        ("lunch", f"午膳超時 ({lunch_n})"),
        ("all", f"全部 ({len(frame)})"),
    ]
    bucket_keys = [k for k, _ in bucket_defs]
    bucket_labels = dict(bucket_defs)
    picked_bucket = st.segmented_control(
        "分類",
        bucket_keys,
        format_func=lambda k: bucket_labels[k],
        default="late" if late_n else ("miss" if miss_n else "due"),
        required=True,
        key="today-bucket",
        label_visibility="collapsed",
    ) or "due"

    base_df = frame if picked_bucket == "all" else stats[picked_bucket]

    filter_cols = st.columns([1.2, 2.0], vertical_alignment="bottom")
    place_options = ["全部地點", *stats["locations"]]
    with filter_cols[0]:
        picked_place = st.selectbox(
            "地點",
            place_options,
            key="today-place-filter",
            label_visibility="collapsed",
        )
    with filter_cols[1]:
        query = (
            st.text_input(
                "搜尋姓名",
                key="today-query",
                type="search",
                live=True,
                placeholder="輸入姓名即時篩選…",
                label_visibility="collapsed",
            )
            or ""
        ).strip()

    shown = base_df
    if picked_place != "全部地點" and len(shown):
        keep = shown["Chosen shop"].map(lambda shop: picked_place in location_for(shop))
        shown = shown.loc[keep]
    if query and len(shown):
        shown = shown[shown["Name"].astype(str).str.contains(query, case=False, regex=False)]

    if not none_found and picked_place != "全部地點":
        absent_files = [name for name in missing if _file_place(name) == picked_place]
        for name in absent_files:
            st.caption(f"找不到更表：{name}")

    if shown is None or not len(shown):
        if picked_bucket == "lunch":
            st.info(f"這一天沒有午膳超過 {lunch_alert_minutes()} 分鐘的紀錄（可按上方「昨天」或到「出勤紀錄 → 午膳紀錄」查看任何時段）。")
        else:
            st.info("這個篩選條件下沒有紀錄。")
        return
    if picked_bucket == "lunch":
        from payroll.core.settings import shop_label
        lunch_rows = []
        for _, row in shown.iterrows():
            l_out, l_in, l_mins, _over = _lunch_info(row)
            shop = str(row.get("Chosen shop") or "").strip()
            place = str(row.get("DAKA in place") or row.get("DAKA place") or "").strip()
            lunch_rows.append({
                "姓名": str(row.get("Name") or "").strip() or "—",
                "地點": shop_label(shop) if shop else (place or "—"),
                "午膳時段": f"{l_out}–{l_in}" if l_out and l_in else "—",
                "午膳分鐘": int(l_mins),
                "超出 1 小時": max(0, int(l_mins) - 60),
                "全日打卡": str(row.get("DAKA clocks") or ""),
            })
        lunch_df = pd.DataFrame(lunch_rows).sort_values("午膳分鐘", ascending=False)
        st.dataframe(
            lunch_df,
            hide_index=True,
            width="stretch",
            alt="今日午膳超時名單",
            column_config={
                "姓名": st.column_config.TextColumn("姓名", width="medium", pinned=True),
                "地點": st.column_config.TextColumn("地點", width="medium"),
                "午膳時段": st.column_config.TextColumn("午膳時段", width="small"),
                "午膳分鐘": st.column_config.NumberColumn("午膳分鐘", format="%d 分"),
                "超出 1 小時": st.column_config.NumberColumn("超出 1 小時", format="+%d 分"),
                "全日打卡": st.column_config.TextColumn("全日打卡", width="large"),
            },
        )
        return
    st.dataframe(
        style_days(_sort_attendance(shown)),
        hide_index=True,
        width="stretch",
        alt=f"{bucket_labels[picked_bucket]}出勤名單",
    )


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
    head = st.columns([1.2, 1.8], vertical_alignment="bottom")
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
            sync_action = st.menu_button(
                "同步",
                options=["同步 DAKA 打卡", "更新本月更表"],
                icon=":material/sync:",
                key="today-sync-menu",
            )
            if sync_action == "同步 DAKA 打卡":
                st.session_state["today-force"] = True
                st.rerun()
            elif sync_action == "更新本月更表":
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
    frame, missing = _load_board(picked)
    _board_explorer(frame, missing, picked)


def _file_place(file_name):
    from payroll.core.settings import file_places
    rules = file_places()
    for token, label in rules:
        if token in file_name:
            return label
    return ""
