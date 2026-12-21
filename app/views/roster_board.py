"""Compact live daily headcount strip shown directly above the editable weekly roster grid."""

from html import escape

from payroll.core.settings import shop_label
from payroll.roster.store import is_leave_text

_WEEKDAYS_ZH = ("一", "二", "三", "四", "五", "六", "日")

_CSS = """
<style>
.hc-bar {
  display: grid;
  grid-template-columns: repeat(7, minmax(92px, 1fr));
  gap: 8px;
  margin: 4px 0 10px;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang HK", "Microsoft JhengHei", sans-serif;
}
.hc-card {
  background: #ffffff;
  border: 1.5px solid #e6dfd5;
  border-radius: 10px;
  padding: 7px 9px;
  text-align: center;
}
.hc-ok   { border-color: #b7dec8; background: #f3faf6; }
.hc-warn { border-color: #ebb973; background: #fff8ec; }
.hc-zero { border-color: #ebb0b0; background: #fdf2f2; }
.hc-day  { font-size: 12px; color: #5f574e; font-weight: 700; }
.hc-num  { font-size: 15px; font-weight: 800; margin-top: 2px; }
.hc-sub  { font-size: 11px; color: #7a7066; margin-top: 1px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
</style>
"""


def _esc(val):
    return escape(str(val or ""))


def short_shop_name(code):
    lbl = shop_label(code) or code
    for suffix in ("零售", "生產"):
        if lbl.endswith(suffix) and len(lbl) > len(suffix):
            return lbl[: -len(suffix)]
    return lbl


def render_headcount_strip_html(week_dates, shifts, *, focus_shop=None, min_headcount=2):
    """Render a compact 7-day headcount summary strip above the editable schedule grid."""
    by_day = {d.isoformat(): [] for d in week_dates}
    for row in shifts:
        txt = str(row.get("shift_text") or "").strip()
        wd = row.get("work_date")
        if not txt or is_leave_text(txt) or wd not in by_day:
            continue
        shop = row.get("shop_code") or ""
        split_shop = row.get("split_shop") or ""
        name = row.get("roster_name") or row["employee_no"]
        if focus_shop:
            if shop == focus_shop or split_shop == focus_shop:
                by_day[wd].append(name)
        else:
            by_day[wd].append(name)

    cards = []
    for idx, d in enumerate(week_dates):
        names = by_day[d.isoformat()]
        cnt = len(names)
        if focus_shop:
            cls = "hc-zero" if cnt == 0 else ("hc-warn" if cnt < min_headcount else "hc-ok")
            num_col = "#b93838" if cnt == 0 else ("#9a5a12" if cnt < min_headcount else "#1f6b4e")
            icon = "⚠️ " if cnt < min_headcount else "✅ "
        else:
            cls = "hc-ok" if cnt > 0 else "hc-card"
            num_col = "#1f6b4e" if cnt > 0 else "#7a7066"
            icon = ""
        sub_txt = "、".join(n.split(" ")[0] for n in names[:3]) + (f" +{cnt - 3}" if cnt > 3 else "") if names else "未排班"
        cards.append(
            f'<div class="hc-card {cls}">'
            f'<div class="hc-day">週{_WEEKDAYS_ZH[idx]} {d.month}/{d.day}</div>'
            f'<div class="hc-num" style="color:{num_col};">{icon}{cnt} 人</div>'
            f'<div class="hc-sub">{_esc(sub_txt)}</div>'
            f"</div>"
        )
    return _CSS + f'<div class="hc-bar">{"".join(cards)}</div>'
