import csv
import os
from pathlib import Path

import pandas as pd
import streamlit as st

from app.components.chips import chip
from app.components.theme import inject, show_logo
from app.state import step_status
from payroll.core.coerce import as_text as _text
from payroll.core.config import book_info, parse_month
from payroll.core.labels import BOOKS, YES, show
from payroll.pay.payroll import owner_rows
from payroll.staff.staff import ensure_pay_table, load_staff, pay_table_path


DEMO = os.environ.get("PAYROLL_DEMO") == "1"

def _month_label(key):
    year, month = key.split("-")
    from payroll.core.history import is_issued
    state = "已出糧" if is_issued(key) else "進行中"
    return f"{year}年{int(month)}月 · {state}"

def ensure_month_state():
    """Silently initialize `payroll-month` in session state without rendering sidebar controls."""
    if DEMO:
        st.session_state["payroll-month"] = "2026-10"
        return "2026-10"
    from app.state import month_choices
    options, suggested = month_choices()
    if not options:
        return suggested
    ordered = list(reversed(options))
    current = st.session_state.get("payroll-month")
    if current not in ordered:
        st.session_state["payroll-month"] = suggested if suggested in ordered else ordered[0]
    return st.session_state["payroll-month"]


def choose_month():
    """One month box: always opens on the current active month (newest-first list),
    keeping manual picks within the current browser session."""
    if DEMO:
        st.sidebar.caption("示範月份：2026年10月")
        return "2026-10"
    from app.state import month_choices
    options, suggested = month_choices()
    if not options:
        return suggested
    ordered = list(reversed(options))
    current = st.session_state.get("payroll-month")
    if current not in ordered:
        st.session_state["payroll-month"] = suggested if suggested in ordered else ordered[0]
    choice = st.sidebar.selectbox(
        "月份", ordered, format_func=_month_label, key="payroll-month",
    )
    return choice

def _month_key(show):
    del show
    if DEMO:
        return "2026-10"
    from app.state import month_choices
    options, suggested = month_choices()
    session = st.session_state.get("payroll-month")
    if session in options:
        return session
    return suggested

def _file_stamp(path):
    try:
        stat = Path(path).stat()
        return (str(path), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return (str(path), 0, 0)


def _input_stamp(info):
    """Times of every file the draft is built from, so a new punch rebuilds it."""
    from payroll.staff.staff import pay_table_path
    from payroll.staff.store import revision
    paths = [
        info.get("adjustments"),
        info["system"] / "daily_facts.xlsx",
        info.get("daka"),
        pay_table_path(info.get("book", "bg")),
    ]
    system = info.get("system")
    if system:
        paths.append(Path(system) / "early_paid.xlsx")
    company = os.environ.get("PAYROLL_COMPANY", "")
    if company:
        paths.append(Path(company))
    stamps = [_file_stamp(path) for path in paths if path]
    stamps.append(("staff-db", revision()))
    return tuple(stamps)


def _remember(info, draft, stamp=None):
    book = info.get("book", "bg")
    if stamp is None:
        stamp = _input_stamp(info)
    st.session_state.setdefault("drafts", {})
    st.session_state["drafts"][book] = draft
    st.session_state.setdefault("draft_stamps", {})
    st.session_state["draft_stamps"][book] = (info["key"], stamp)


@st.cache_data(ttl=6 * 60 * 60, max_entries=18, show_spinner=False)
def _cached_book_draft(book, month_key, stamp):
    from payroll.core.config import book_info, parse_month
    from payroll.pay.run import _draft_from_facts
    del stamp
    return _draft_from_facts(book_info(parse_month(month_key), book))


def _stored_draft(info):
    """The draft the worker already built. None when this book is not stored yet."""
    from payroll.ingest.store import cached_frame, revision

    book = info.get("book", "bg")
    rev = revision()
    if rev in {"", "0"}:
        return None
    stamp = ("db", rev)
    saved = st.session_state.get("draft_stamps", {})
    if saved.get(book) == (info["key"], stamp) and book in st.session_state.get("drafts", {}):
        return st.session_state["drafts"][book], stamp
    frame = cached_frame("draft", info["key"], book)
    if frame is None:
        return None
    return frame, stamp


def _draft(info):
    book = info.get("book", "bg")
    stored = _stored_draft(info)
    if stored is not None:
        frame, stamp = stored
        saved = st.session_state.get("draft_stamps", {})
        if saved.get(book) == (info["key"], stamp) and book in st.session_state.get("drafts", {}):
            return st.session_state["drafts"][book]
        _remember(info, frame, stamp)
        return frame
    facts = info["system"] / "daily_facts.xlsx"
    if not facts.exists():
        return None
    stamp = _input_stamp(info)
    saved = st.session_state.get("draft_stamps", {})
    if saved.get(book) == (info["key"], stamp) and book in st.session_state.get("drafts", {}):
        return st.session_state["drafts"][book]
    draft = _cached_book_draft(book, info["key"], stamp)
    if draft is not None:
        _remember(info, draft, stamp)
    return draft

@st.cache_data(ttl="5m", max_entries=12, show_spinner=False)
def _cached_pt(month_key, staff_rev, ingest_rev, pt_stamp, early_stamp):
    del staff_rev, ingest_rev, pt_stamp, early_stamp
    from payroll.pay.part_time import build_pt

    info = parse_month(month_key)
    return build_pt(info, load_staff())


def pt_rows(info):
    """Cached part-time pay rows; invalidates automatically on staff, attendance, PT, or early-pay edits."""
    from payroll.core.excel_io import file_stamp
    from payroll.ingest.store import revision as ingest_rev
    from payroll.pay.part_time import pt_path
    from payroll.staff.store import revision as staff_rev

    pt_file = pt_path(info)
    early_file = info["system"] / "early_paid.xlsx"
    try:
        pt_stamp = file_stamp(pt_file) if pt_file.exists() else None
    except OSError:
        pt_stamp = None
    try:
        early_stamp = file_stamp(early_file) if early_file.exists() else None
    except OSError:
        early_stamp = None
    return _cached_pt(info["key"], staff_rev(), ingest_rev(), pt_stamp, early_stamp)


def clear_pt_cache():
    _cached_pt.clear()


@st.cache_data(ttl="5m", max_entries=12, show_spinner=False)
def _cached_directory(month_key, staff_rev, ingest_rev):
    del staff_rev, ingest_rev
    from payroll.staff.directory import staff_directory

    info = parse_month(month_key)
    return staff_directory(info, load_staff())


@st.cache_data(ttl="5m", max_entries=12, show_spinner=False)
def _cached_rest(month_key, ingest_rev):
    del ingest_rev
    from payroll.staff.rest_month import known_rest

    return known_rest(parse_month(month_key))


def cached_directory(info):
    from payroll.ingest.store import revision as ingest_rev
    from payroll.staff.store import revision as staff_rev

    return _cached_directory(info["key"], staff_rev(), ingest_rev())


def cached_rest(info):
    from payroll.ingest.store import revision as ingest_rev

    return _cached_rest(info["key"], ingest_rev())


def clear_directory_cache():
    _cached_directory.clear()
    _cached_rest.clear()


def _drafts(info):
    frames = []
    for book in BOOKS:
        if not pay_table_path(book).exists():
            continue
        one = _draft(book_info(info, book))
        if one is None:
            continue
        one = one.copy()
        one["book"] = book
        frames.append(one)
    if not frames:
        return None
    return pd.concat(frames, ignore_index=True)


def _known_drafts(info):
    """Drafts this session already built for the month. Never builds one, so it may be a little old."""
    saved = st.session_state.get("drafts") or {}
    stamps = st.session_state.get("draft_stamps") or {}
    frames = []
    for book in BOOKS:
        one = saved.get(book)
        if one is None or (stamps.get(book) or ("",))[0] != info["key"]:
            continue
        one = one.copy()
        one["book"] = book
        frames.append(one)
    if not frames:
        return None
    return pd.concat(frames, ignore_index=True)

def rerun_fragment():
    """Rerun the active @st.fragment when inside a fragment run; fall back to full rerun otherwise."""
    try:
        st.rerun(scope="fragment")
    except st.errors.StreamlitAPIException:
        st.rerun()


def _patch(draft, staff_id, book="bg", **changes):
    if draft is None or "staff_id" not in getattr(draft, "columns", []):
        return draft
    mask = draft["staff_id"].astype(str) == str(staff_id)
    if "book" in draft.columns:
        mask = mask & draft["book"].astype(str).eq(book)
    for key, value in changes.items():
        if key in draft.columns and not pd.api.types.is_object_dtype(draft[key].dtype):
            draft[key] = draft[key].astype("object")
        draft.loc[mask, key] = value
    return draft

def refresh_rosters(info):
    """Copy the latest roster files and check attendance again."""
    from payroll.core.history import is_issued

    if is_issued(info["key"]):
        st.info("這個月已經出糧，不會改更表。")
        return False

    try:
        with st.spinner("正在更新更表"):
            from payroll.ingest.worker import run_once
            run_once(months=[info["key"]], force=True)
    except PermissionError:
        st.error("請先關閉 Excel 中的考勤核對表，然後再試。")
        return False
    except (SystemExit, OSError) as error:
        st.error(str(error))
        return False
    st.session_state.pop("days_frame", None)
    st.session_state.pop("day_join", None)
    st.session_state.pop("draft", None)
    st.session_state.pop("drafts", None)
    st.session_state.pop("draft_stamps", None)
    clear_pt_cache()
    stamp = info["daka"].stat().st_mtime if info["daka"].exists() else None
    st.session_state["auto_checked"] = stamp
    st.toast("更表已更新")
    return True


def _pull_daka(force=False):
    """File the exports the DAKA server uploaded, at most every 2 minutes. The demo never connects.

    A forced pull asks the server for a fresh export. A PC on Tailscale asks directly
    and waits about a minute. Other PCs leave a request on the shared drive, and the
    home page checks for the answer.
    """
    if DEMO:
        return "示範模式不會連線" if force else ""
    import time
    last = st.session_state.get("daka_pull_at")
    if not force and last is not None and time.time() - last < 2 * 60:
        return ""
    st.session_state["daka_pull_at"] = time.time()
    from payroll.daka.daka_inbox import OFFLINE, export_now, file_inbox, request_export
    try:
        if force:
            with st.spinner("正在向 DAKA 伺服器取最新打卡，大約一分鐘"):
                message = export_now()
            if message == OFFLINE or (message and "已請" in str(message)):
                st.session_state["daka_requested"] = request_export()
                return "已請 DAKA 伺服器匯出最新打卡，大約兩至三分鐘。今日出勤頁會自動更新。"
            st.session_state.pop("daka_requested", None)
            return message
        file_inbox()
        return ""
    except (OSError, csv.Error):
        return "有一份 DAKA 檔案暫時讀不到，其他資料照常顯示。"

@st.fragment(run_every="2m")
def _daka_chip():
    from payroll.daka.daka_inbox import read_status
    status = read_status()
    when = status.get("pulled_at") or "未同步"
    ok = status.get("ok", True) if status else True
    chip(f"DAKA 自動更新：{when}", "done" if ok and status else "muted" if not status else "todo")
    if status and not ok and status.get("message"):
        st.warning(status["message"])

def _show_choice(mapping, value):
    text = _text(value)
    if mapping is YES and text in {"1", "1.0"}:
        return "是"
    if mapping is YES and text in {"0", "0.0"}:
        return "否"
    return show(mapping, text)

def _ot_pending(row):
    from payroll.pay.notes import has_unconfirmed_ot
    return has_unconfirmed_ot(row.get("ot_suggest"), row.get("ot_text"), row.get("ot_refused"))


def _absence_pending(row):
    return bool(_text(row.get("absence_pending")))


def _cctv_pending(row):
    return bool(_text(row.get("cctv_pending")))


def _office_late_pending(row):
    return bool(_text(row.get("office_late_pending")))


def _blocked(draft, book):
    if draft is None or "book" not in getattr(draft, "columns", []):
        return draft.iloc[0:0] if draft is not None else draft
    group = draft[draft["book"].astype(str).eq(book)]
    if group.empty or "pay_this" not in group.columns:
        return group.iloc[0:0]
    review = group["review"].astype(str).str.strip()
    needs = review.ne("") & review.str.lower().ne("nan")
    hard_pending = pd.Series(False, index=group.index)
    if "cctv_pending" in group.columns:
        hard_pending = hard_pending | group.apply(_cctv_pending, axis=1)
    if "absence_pending" in group.columns:
        hard_pending = hard_pending | group.apply(_absence_pending, axis=1)
    if "office_late_pending" in group.columns:
        hard_pending = hard_pending | group.apply(_office_late_pending, axis=1)
    if "ot_suggest" in group.columns:
        ot_p = group.apply(_ot_pending, axis=1)
        needs = needs | ot_p
        hard_pending = hard_pending | ot_p
    approved = group["approved"].astype(str).str.strip().str.upper().isin(["Y", "是"])
    return group[group["pay_this"].astype(bool) & ((needs & ~approved) | hard_pending) & ~owner_rows(group)]


def cached_step_status(info, draft=None, staff=None, table=None, slips_ready=None):
    """Reuse this rerun's computed step_status instead of calculating it twice per page."""
    if slips_ready is None:
        slips_ready = bool(st.session_state.get("slips_ready"))
    cached = st.session_state.get("pipeline-status")
    token = (info["key"], bool(slips_ready), id(draft))
    if cached and len(cached) == 3 and cached[0] == token:
        return cached[1]
    status = step_status(info, draft, staff, table, slips_ready=slips_ready)
    st.session_state["pipeline-status"] = (token, status, info["key"])
    return status


def _context(steps=False, edit=False, payroll=True, build=True):
    inject()
    from app.access import active_manager_view_shop
    from app.auth import active_user
    from payroll.core.history import is_issued
    from payroll.core.settings import role_for
    who = active_user()
    role = role_for(who)
    is_scoped_mgr = role == "roster_manager" or bool(active_manager_view_shop())
    if not is_scoped_mgr:
        show_logo()
    if DEMO:
        st.info("示範模式：資料為十月副本，改動不影響真實資料。", icon=":material/science:")
    info = parse_month(_month_key(steps))
    issued = is_issued(info["key"])
    readonly = issued
    if issued and not is_scoped_mgr:
        st.info("這個月已出糧，只供查看及下載，不會重新計算。", icon=":material/lock:")
    from payroll.core.timing import step
    if not DEMO and not is_scoped_mgr:
        import time as _time
        now_t = _time.monotonic()
        last_ensured = st.session_state.get("_ensured_month")
        if not last_ensured or last_ensured[0] != info["key"] or now_t - last_ensured[1] > 30:
            with step("ensure"):
                from payroll.ingest.worker import ensure
                ensure(info["key"])
            st.session_state["_ensured_month"] = (info["key"], now_t)
    with step("staff"):
        staff = load_staff()
    if payroll:
        with step("pay-table"):
            table = ensure_pay_table()
        with step("drafts"):
            draft = _drafts(info) if build else _known_drafts(info)
    else:
        table = None
        draft = None
    if steps:
        slips_ready = bool(st.session_state.get("slips_ready"))
        cached_step_status(info, draft, staff, table, slips_ready=slips_ready)
    if not DEMO and not is_scoped_mgr:
        from app.drive_health import notice
        from app.freshness import offer
        from payroll.core.timing import step as timed
        text = notice()
        if text:
            st.warning(text, icon=":material/cloud_off:")
        with timed("freshness"):
            offer(info["key"])
    if not is_scoped_mgr:
        from html import escape
        from payroll.core.settings import app_version, display_name
        roles = {"admin": "管理員", "hr": "HR"}
        st.sidebar.markdown(
            f'<div class="gh-footer">GrainHR v{escape(str(app_version()))} · '
            f'{escape(str(display_name(who)))}（{escape(roles.get(role, "HR"))}）</div>',
            unsafe_allow_html=True,
        )
    if edit and DEMO and not is_scoped_mgr:
        with st.sidebar:
            if st.button("重設示範", width="stretch"):
                from payroll.setup.demo import build_demo
                try:
                    build_demo(force=True)
                except OSError as error:
                    st.error(f"未能重設：{error}")
                else:
                    st.session_state.clear()
                    st.rerun()
    return info, readonly, draft, staff, table
