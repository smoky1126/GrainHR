import pandas as pd

from payroll.attendance.daka import extra_lunch_minutes, is_office_shift, lunch_span
from payroll.core.money import LATE_GRACE_MINUTES
from payroll.core.settings import lunch_alert_minutes, roster_rules_config, shop_label


def _lunch_cell(row):
    if is_office_shift(
        row.get("Chosen shop"),
        row.get("DAKA in place") or row.get("DAKA place"),
        row.get("Rosters"),
        row.get("DAKA out place"),
    ):
        return "", 0
    clocks = row.get("DAKA clocks")
    clocks_text = "" if (clocks is None or (isinstance(clocks, float) and pd.isna(clocks))) else str(clocks).strip()
    if clocks_text:
        l_out, l_in, mins = lunch_span(clocks_text)
    else:
        raw = row.get("Lunch mins")
        try:
            mins = int(float(raw)) if raw is not None and not pd.isna(raw) else 0
        except (TypeError, ValueError):
            mins = 0
        lunch_text = str(row.get("Lunch") or "").strip()
        if mins > 0 and "–" in lunch_text:
            l_out, l_in = [p.strip() for p in lunch_text.split("–", 1)]
        else:
            l_out, l_in, mins = "", "", 0
    if mins <= 0:
        return "", 0
    return f"{l_out}–{l_in} ({mins}分)", int(mins)


def style_days(days):
    """Colour clock-in, clock-out, and lunch. Office shifts leave lunch blank."""
    names = {
        "Name": "姓名", "Date": "日期", "Rosters": "更表", "Chosen shop": "採用店鋪",
        "Roster cell": "更表內容", "DAKA in": "上班", "DAKA out": "下班",
        "DAKA in place": "上班地點", "DAKA out place": "下班地點",
        "DAKA place": "打卡地點", "Status": "情況",
    }
    shown = days.loc[:, [column for column in names if column in days.columns]].rename(columns=names)
    shown.attrs = {}
    if "工時" in days.columns and "下班" in shown.columns:
        shown.insert(shown.columns.get_loc("下班") + 1, "工時", list(days["工時"]))
    elif "工時" in days.columns:
        shown["工時"] = list(days["工時"])
    lunch_mins_list = []
    lunch_extra_list = []
    rules_map = roster_rules_config()
    if "DAKA clocks" in days.columns or "Lunch" in days.columns:
        lunch_labels = []
        for _, row in days.iterrows():
            lbl, mins = _lunch_cell(row)
            lunch_labels.append(lbl)
            lunch_mins_list.append(mins)
            lunch_extra_list.append(extra_lunch_minutes(row.get("Chosen shop"), row.get("Roster cell"), rules_by_shop=rules_map))
        after = "工時" if "工時" in shown.columns else "下班"
        at = shown.columns.get_loc(after) + 1 if after in shown.columns else len(shown.columns)
        shown.insert(at, "午膳", lunch_labels)
    if "全部打卡" in days.columns:
        after = "午膳" if "午膳" in shown.columns else ("工時" if "工時" in shown.columns else "下班")
        at = shown.columns.get_loc(after) + 1 if after in shown.columns else len(shown.columns)
        shown.insert(at, "全部打卡", list(days["全部打卡"]))
    if "採用店鋪" in shown.columns:
        shown["採用店鋪"] = shown["採用店鋪"].map(lambda value: shop_label(value) or value)
    shown["遲到"] = list(days["Late"]) if "Late" in days.columns else [0] * len(shown)
    shown["早退"] = list(days["Early"]) if "Early" in days.columns else [0] * len(shown)
    shown["加班"] = list(days["OT"]) if "OT" in days.columns else [0] * len(shown)

    lunch_limit = lunch_alert_minutes()
    lunch_by_idx = dict(zip(shown.index, lunch_mins_list)) if lunch_mins_list else {}
    lunch_extra_by_idx = dict(zip(shown.index, lunch_extra_list)) if lunch_extra_list else {}

    def _number(value):
        try:
            number = float(value)
        except (TypeError, ValueError):
            return 0
        return 0 if pd.isna(number) else number

    def paint(row):
        styles = [""] * len(row)
        index = {name: list(row.index).index(name) for name in row.index}
        red = "color: #C00000; font-weight: 700"
        amber = "color: #C65911; font-weight: 700"
        blue = "color: #2F5496; font-weight: 700"
        if "上班" in index and _number(row.get("遲到")) > LATE_GRACE_MINUTES:
            styles[index["上班"]] = red
        elif "上班" in index and _number(row.get("遲到")) > 0:
            styles[index["上班"]] = amber
        if "下班" in index and _number(row.get("早退")) > 0:
            styles[index["下班"]] = red
        elif "下班" in index and _number(row.get("加班")) > 0:
            styles[index["下班"]] = blue
        if "午膳" in index and lunch_by_idx.get(row.name, 0) > (lunch_limit + lunch_extra_by_idx.get(row.name, 0)):
            styles[index["午膳"]] = red
        return styles

    return shown.style.apply(paint, axis=1)
