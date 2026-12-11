"""Human-readable audit trail of approvals, CCTV checks, absence confirmations, and edits."""

import pandas as pd

from payroll.core.access import visible_audit
from payroll.core.coerce import as_text as _text
from payroll.core.config import home
from payroll.core.excel_io import read_table
from payroll.core.settings import display_name
from payroll.pay.notes import CCTV_COVER, CCTV_UNSURE, parse_absence_choices, parse_cctv
from payroll.staff.staff import pay_table_path

_FIELD_META = {
    "approved": ("已批准", "全職批准"),
    "cctv_late": ("CCTV 核對", "CCTV 上班核對"),
    "cctv_early": ("CCTV 核對", "CCTV 下班核對"),
    "absence_choices": ("缺勤確認", "缺勤確認"),
    "worked_time": ("缺勤確認", "缺勤工時"),
    "ot_choice": ("加班設定", "加班處理"),
    "ot_hours_paid": ("加班設定", "加班支薪時數"),
    "ot_refused": ("加班設定", "加班日子"),
    "ot_text": ("加班設定", "加班備註"),
    "slip_late": ("其他調整", "寫字樓遲到決定"),
    "time_choice": ("其他調整", "遲到確認"),
    "bonus_override": ("其他調整", "獎金調整"),
    "bonus_leaver": ("其他調整", "離職勤工獎"),
    "basic_override": ("其他調整", "本月月薪調整"),
    "manual_delta": ("其他調整", "其他金額調整"),
    "salary_deduct_days": ("其他調整", "扣薪日數"),
    "salary_deduct_minutes": ("其他調整", "扣薪分鐘"),
    "unpaid_days": ("其他調整", "無薪假"),
    "sick_days": ("其他調整", "病假"),
    "sick_hours": ("其他調整", "病假時數"),
    "annual_taken": ("其他調整", "年假"),
    "birthday_days": ("其他調整", "生日假"),
    "taken_rest": ("其他調整", "已休假"),
    "statutory_days": ("其他調整", "法定假日"),
    "note": ("其他調整", "備註"),
    "salary_reference": ("其他調整", "個人交易編號"),
    "pay_this": ("其他調整", "本月出糧"),
    "rate": ("其他調整", "兼職時薪"),
    "extra_hours": ("其他調整", "兼職額外時數"),
    "extra_amount": ("其他調整", "兼職額外金額"),
    "extra_note": ("其他調整", "兼職備註"),
}


def _format_cctv_diff(old_raw, new_raw, side):
    old_map = parse_cctv(old_raw)
    new_map = parse_cctv(new_raw)
    word = "遲到" if side == "late" else "早走"
    parts = []
    for day, val in new_map.items():
        if old_map.get(day) == val:
            continue
        if val == CCTV_UNSURE:
            parts.append(f"{day} 不確定")
        elif val == CCTV_COVER:
            parts.append(f"{day} 補鐘")
        elif val == 0:
            parts.append(f"{day} 準時 (0分)")
        else:
            parts.append(f"{day} {word} {val} 分鐘")
    for day in old_map:
        if day not in new_map:
            parts.append(f"{day} 已清除")
    return "、".join(parts) if parts else (_text(new_raw) or "已清除")


def _format_absence_diff(old_raw, new_raw):
    old_map = parse_absence_choices(old_raw)
    new_map = parse_absence_choices(new_raw)
    labels = {"worked": "有上班", "unpaid": "無薪假", "sick": "病假"}
    parts = []
    for day, val in new_map.items():
        if old_map.get(day) == val:
            continue
        parts.append(f"{day} {labels.get(val, val)}")
    return "、".join(parts) if parts else (_text(new_raw) or "已更新")


def format_audit_entry(field, old_val, new_val, month_key=""):
    """Translate raw audit (field, old, new) into (category, item_label, detail_text)."""
    field = _text(field)
    old_s = _text(old_val)
    new_s = _text(new_val)

    if field.startswith("pt_check:"):
        day_part = field.split(":", 1)[1]
        mon = str(int(month_key.split("-")[1])) if "-" in str(month_key) else ""
        stamp = f"{day_part}/{mon}" if mon else f"{day_part}日"
        return "兼職核對", f"兼職工時 ({stamp})", new_s or "已更新"

    category, label = _FIELD_META.get(field, ("其他調整", field))

    if field == "approved":
        detail = "已批准" if new_s.upper() in {"Y", "是"} else "取消批准"
        return category, label, detail
    if field == "cctv_late":
        return category, label, _format_cctv_diff(old_s, new_s, "late")
    if field == "cctv_early":
        return category, label, _format_cctv_diff(old_s, new_s, "early")
    if field == "absence_choices":
        return category, label, _format_absence_diff(old_s, new_s)
    if field == "ot_choice":
        mapping = {"Pay": "支薪", "Exchange": "補鐘", "支薪": "支薪", "補鐘": "補鐘"}
        return category, label, mapping.get(new_s, new_s or "補鐘")
    if field == "ot_hours_paid":
        return category, label, f"{new_s} 小時" if new_s else "清除支薪時數"
    if field == "ot_refused":
        return category, label, f"不批：{new_s}" if new_s else "全部加班日子已批准"
    if field == "ot_text":
        first = new_s.splitlines()[0] if new_s else "已清空"
        return category, label, first[:42] + ("…" if len(first) > 42 else "")
    if field == "slip_late":
        mapping = {"yes": "印在糧單", "no": "不印糧單", "": "未決定"}
        return category, label, mapping.get(new_s, new_s)
    if field == "time_choice":
        mapping = {"real": "真的遲到", "forgot": "忘記打上班卡", "": "未確認"}
        return category, label, mapping.get(new_s, new_s)
    if field == "bonus_leaver":
        mapping = {"pay": "發放勤工獎", "skip": "不發放勤工獎"}
        return category, label, mapping.get(new_s, new_s)

    if old_s and new_s:
        return category, label, f"{old_s} → {new_s}"
    return category, label, new_s or "已清空"


def _name_index(draft=None, staff=None):
    """Map staff_id and employee_no to display names."""
    names = {}
    if staff is not None and len(staff):
        for rec in staff.to_dict("records"):
            emp = _text(rec.get("employee_no"))
            label = _text(rec.get("name_zh")) or _text(rec.get("name_en"))
            if emp and label:
                names[emp] = label
    for book in ("bg", "md", "admin"):
        path = pay_table_path(book)
        tbl = read_table(path) if path.exists() else None
        if tbl is None or not len(tbl):
            continue
        for rec in tbl.to_dict("records"):
            sid = _text(rec.get("staff_id"))
            emp = _text(rec.get("employee_no"))
            label = _text(rec.get("slip_name")) or names.get(emp, "")
            if sid and label:
                names[sid] = label
            if emp and label and emp not in names:
                names[emp] = label
    if draft is not None and len(draft):
        for rec in draft.to_dict("records"):
            sid = _text(rec.get("staff_id"))
            emp = _text(rec.get("employee_no"))
            label = _text(rec.get("slip_name")) or _text(rec.get("name_zh"))
            if sid and label:
                names[sid] = label
            if emp and label and emp not in names:
                names[emp] = label
    return names


def _office_ids():
    ids = set()
    path = pay_table_path("admin")
    tbl = read_table(path) if path.exists() else None
    if tbl is not None and len(tbl):
        for col in ("staff_id", "employee_no"):
            if col in tbl.columns:
                ids.update(_text(v) for v in tbl[col] if _text(v))
    return ids


def _raw_audit_rows(month_key=""):
    """Combine persisted Excel audit and live SQLite audit_rows, deduplicated."""
    rows = []
    excel_path = home() / "data" / "payroll_audit.xlsx"
    if excel_path.exists():
        frame = read_table(excel_path)
        if frame is not None and len(frame):
            rows.extend(frame.to_dict("records"))
    try:
        from payroll.ingest.store import recent_audit
        rows.extend(recent_audit(limit=3000))
    except Exception:
        pass

    seen = set()
    unique = []
    for rec in rows:
        mon = _text(rec.get("month"))
        if month_key and mon != month_key:
            continue
        key = (
            _text(rec.get("time")),
            _text(rec.get("user")),
            mon,
            _text(rec.get("staff_id")),
            _text(rec.get("field")),
            _text(rec.get("old")),
            _text(rec.get("new")),
        )
        if key in seen or not key[0]:
            continue
        seen.add(key)
        unique.append({
            "time": key[0],
            "user": key[1],
            "month": key[2],
            "staff_id": key[3],
            "field": key[4],
            "old": key[5],
            "new": key[6],
        })
    return unique


def load_month_audit(month_key, role, draft=None, staff=None):
    """Return RBAC-filtered, plain-Chinese audit DataFrame for one payroll month (newest first)."""
    cols = ["time", "who", "employee", "staff_id", "category", "item", "detail"]
    raw = _raw_audit_rows(month_key)
    if not raw:
        return pd.DataFrame(columns=cols)
    frame = visible_audit(pd.DataFrame(raw), role, _office_ids())
    if frame is None or not len(frame):
        return pd.DataFrame(columns=cols)

    names = _name_index(draft=draft, staff=staff)
    out = []
    for rec in frame.to_dict("records"):
        sid = _text(rec.get("staff_id"))
        who_raw = _text(rec.get("user"))
        who = display_name(who_raw) if who_raw else "系統"
        cat, item, detail = format_audit_entry(
            rec.get("field"), rec.get("old"), rec.get("new"), month_key=month_key,
        )
        t_str = _text(rec.get("time"))
        out.append({
            "time": t_str[:16] if len(t_str) >= 16 else t_str,
            "who": who,
            "employee": names.get(sid) or sid or "—",
            "staff_id": sid,
            "category": cat,
            "item": item,
            "detail": detail,
            "_sort": t_str,
        })
    result = pd.DataFrame(out).sort_values("_sort", ascending=False).drop(columns=["_sort"]).reset_index(drop=True)
    return result[cols]


def latest_for_staff(audit_df, staff_id, employee_no=""):
    """Short 1-line caption of the most recent audit action for one employee."""
    if audit_df is None or not len(audit_df):
        return ""
    targets = {t for t in (_text(staff_id), _text(employee_no)) if t}
    if not targets:
        return ""
    hits = audit_df[audit_df["staff_id"].astype(str).isin(targets)]
    if not len(hits):
        return ""
    top = hits.iloc[0]
    stamp = _text(top.get("time"))
    short_time = stamp[5:16] if len(stamp) >= 16 else stamp
    return f"最近紀錄：{top['who']} 於 {short_time} · {top['item']}（{top['detail']}）"
