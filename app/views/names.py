"""Link an unmatched roster or DAKA spelling to one employee, with fuzzy auto-suggestions."""

from datetime import date

import streamlit as st

from app.context import _text
from payroll.attendance.daka import active_daka_names, load_daka
from payroll.attendance.lateness import link_groups
from payroll.attendance.matching import suggest_matches, unmatched_names
from payroll.core.aliases import LEFT, drop_name_alias, ignore_left_name, set_name_alias
from payroll.core.excel_io import read_table
from payroll.core.settings import name_aliases, shop_label
from payroll.staff.staff import _as_date, pay_table_path


def _tables():
    found = {}
    for book in ("bg", "md", "admin"):
        path = pay_table_path(book)
        frame = read_table(path)
        if frame is not None:
            found[book] = frame
    return found


def _days(info):
    """Saved attendance rows. A Drive file that is still copying is skipped."""
    from payroll.ingest.store import cached_frame

    stored = cached_frame("days", info["key"])
    if stored is not None and "Name" in getattr(stored, "columns", []):
        return stored
    days = read_table(info["system"] / "days.xlsx")
    if days is None or "Name" not in getattr(days, "columns", []):
        return None
    return days


def _roster_names(days):
    if days is None:
        return []
    return sorted({_text(name) for name in days["Name"] if _text(name)})


def name_sources(days, punches):
    """Shop names from the roster, and DAKA places, for each spelling."""
    roster = {}
    if days is not None:
        for _, row in days.iterrows():
            name = _text(row.get("Name"))
            if not name:
                continue
            roster.setdefault(name, set())
            shop = shop_label(_text(row.get("Chosen shop")))
            if shop:
                roster[name].add(shop)
    daka = {}
    for key, punch in (punches or {}).items():
        if not isinstance(key, tuple) or len(key) != 2:
            continue
        name = _text(key[0])
        if not name:
            continue
        daka.setdefault(name, set())
        place = _text((punch or {}).get("in_place") or (punch or {}).get("place"))
        if place:
            daka[name].add(place)
    return roster, daka


def where_found(name, roster, daka):
    """Where this month's spelling was seen, including which shop roster."""
    parts = []
    if name in roster:
        shops = "、".join(sorted(roster.get(name) or []))
        parts.append("更表：" + (shops or "未記店鋪"))
    if name in daka:
        places = "、".join(sorted(place for place in daka.get(name) or [] if place))
        parts.append("DAKA" + (f"：{places}" if places else ""))
    return "；".join(parts)


def _left_this_month(record, info):
    left = _as_date(record.get("leave_date"))
    if left is None:
        return False
    start = date(int(info["year"]), int(info["month"]), 1)
    end = date(int(info["year"]), int(info["month"]), int(info["days"]))
    return start <= left <= end


def _active_records(staff, info):
    """Current staff, plus people whose resignation date is in this month."""
    records = []
    for record in staff.to_dict("records"):
        number = _text(record.get("employee_no"))
        if not number:
            continue
        resigned = _text(record.get("status")) == "已離職"
        if resigned and not _left_this_month(record, info):
            continue
        records.append(record)
    return records


def _people(records, info=None):
    if info is not None and hasattr(records, "to_dict"):
        records = _active_records(records, info)
    rows = []
    for record in records:
        number = _text(record.get("employee_no"))
        name = _text(record.get("name_zh")) or _text(record.get("name_en")) or number
        label = f"{number} {name}"
        if _text(record.get("status")) == "已離職":
            label = f"{label}（本月離職）"
        rows.append((number, label))
    return rows


def _invalidate_names_cache(info):
    try:
        from payroll.ingest.store import meta_delete
        meta_delete(f"names_status:{info['key']}")
    except Exception:
        pass


def _ignored(info, roster_names, daka_list, roster_shops, daka_places, readonly):
    aliases = name_aliases()
    names = sorted({name for name in list(roster_names) + list(daka_list) if aliases.get(name) == LEFT})
    if not names:
        return
    box = st.expander(f"已忽略的離職名字（{len(names)}）", on_change="rerun")
    if not box.open:
        return
    with box:
        for name in names:
            found = where_found(name, roster_shops, daka_places)
            label = name + (f" · {found}" if found else "")
            if readonly:
                st.write(label)
                continue
            if st.button(f"恢復 {label}", key=f"alias-restore-{name}"):
                try:
                    drop_name_alias(name)
                except SystemExit as error:
                    st.error(str(error))
                else:
                    _invalidate_names_cache(info)
                    st.toast(f"已恢復 {name}")
                    st.rerun()


def render_names_panel(info, staff, readonly):
    """Inline unmatched-name resolver with automatic fuzzy suggestions."""
    days = _days(info)
    roster_names = _roster_names(days)
    punches = load_daka(info["daka"]) if info["daka"].exists() else {}
    roster_shops, daka_places = name_sources(days, punches)
    part_time = []
    if staff is not None and "part_time" in getattr(staff, "columns", []):
        part_time = staff[staff["part_time"].fillna(False).astype(bool)].to_dict("records")
    seen_daka = active_daka_names(punches)
    spellings = sorted(set(roster_names) | {_text(name) for name in seen_daka if _text(name)})
    if not roster_names and not seen_daka:
        st.info("這個月尚未有更表或打卡資料，暫無名字需要配對。")
        return
    links = link_groups(spellings, staff, _tables(), part_time)
    roster_left, daka_left = unmatched_names(roster_names, seen_daka, links)
    roster_set = set(roster_left)
    daka_set = set(daka_left)
    unique_names = list(dict.fromkeys(roster_left + daka_left))
    pending = []
    for name in unique_names:
        if name in roster_set and name in daka_set:
            kind = "更表＋DAKA"
        elif name in roster_set:
            kind = "更表"
        else:
            kind = "DAKA"
        pending.append((kind, name))
    if not pending:
        st.success("全部更表及 DAKA 名字已自動配對完成。", icon=":material/check_circle:")
        _ignored(info, roster_names, seen_daka, roster_shops, daka_places, readonly)
        return

    st.caption(f"待配對：{len(pending)} 個名字（儲存後往後月份會自動沿用）")
    labels = []
    for kind, name in pending:
        found = where_found(name, roster_shops, daka_places)
        labels.append(f"{kind} · {name}" + (f" · {found}" if found else ""))

    records = _active_records(staff, info) if staff is not None else []
    people = _people(records)
    person_labels = [label for _number, label in people]

    with st.container(border=True):
        picked = st.selectbox("待配對名字", labels, key="alias-name")
        source = pending[labels.index(picked)][1] if picked in labels else pending[0][1]
        hints = set(roster_shops.get(source) or set()) | set(daka_places.get(source) or set())
        suggestions = suggest_matches(source, records, shop_hints=hints, limit=3)

        if suggestions and not readonly:
            st.caption("系統建議配對（按一下即可套用）：")
            with st.container(horizontal=True):
                for item in suggestions:
                    btn_label = f"{item['label']}（{item['reason']}）"
                    if st.button(
                        btn_label,
                        key=f"alias-sug-{source}-{item['employee_no']}",
                        icon=":material/auto_fix_high:",
                    ):
                        try:
                            set_name_alias(source, item["employee_no"])
                        except SystemExit as error:
                            st.error(str(error))
                        else:
                            _invalidate_names_cache(info)
                            st.toast(f"已將 {source} 配對至 {item['employee_no']}")
                            st.rerun()

        chosen = None
        if person_labels:
            default_idx = 0
            if suggestions:
                top_emp = suggestions[0]["employee_no"]
                for idx, (num, _lbl) in enumerate(people):
                    if num == top_emp:
                        default_idx = idx
                        break
            chosen = st.selectbox("手動指定員工", person_labels, index=default_idx, key="alias-person")
        else:
            st.info("沒有可配對的在職員工。如屬離職試工同事，可按下方標記忽略。")

        if readonly:
            st.caption("這個月已出糧，配對只供查看。")
        else:
            with st.container(horizontal=True):
                if person_labels and st.button("儲存配對", type="primary", icon=":material/link:", key="alias-save"):
                    number = people[person_labels.index(chosen)][0] if chosen in person_labels else people[0][0]
                    try:
                        set_name_alias(source, number)
                    except SystemExit as error:
                        st.error(str(error))
                    else:
                        _invalidate_names_cache(info)
                        st.toast(f"已配對 {source} → {number}")
                        st.rerun()
                if st.button("已離職，不用配對", key="alias-ignore"):
                    try:
                        ignore_left_name(source)
                    except SystemExit as error:
                        st.error(str(error))
                    else:
                        _invalidate_names_cache(info)
                        st.toast(f"已忽略 {source}")
                        st.rerun()

    _ignored(info, roster_names, seen_daka, roster_shops, daka_places, readonly)
