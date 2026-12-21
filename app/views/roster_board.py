"""Simple, high-readability weekly schedule board designed for effortless weekly scheduling."""

from html import escape

from payroll.core.settings import shop_label
from payroll.roster.store import is_leave_text, shift_hours

_WEEKDAYS_ZH = ("一", "二", "三", "四", "五", "六", "日")

_SHOP_PALETTE = (
    ("#E6F0FA", "#1E4E8C", "#B9D4F0"),  # blue
    ("#E5F4EC", "#1D6847", "#B8DEC9"),  # green
    ("#F1EAFA", "#5C3594", "#D5C1F0"),  # purple
    ("#FEF1E2", "#9A5214", "#F5D2A8"),  # amber
    ("#FCEAF1", "#9B2959", "#F0BDD3"),  # pink
    ("#F2EDE4", "#5F492F", "#DCD0BD"),  # brown
    ("#E4F5F5", "#196366", "#B3DFDF"),  # teal
)

_CSS = """
<style>
.mb-wrap {
  background: #ffffff;
  border: 1.5px solid #e6dfd5;
  border-radius: 16px;
  padding: 14px 16px;
  margin: 8px 0 14px;
  overflow-x: auto;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang HK", "Microsoft JhengHei", sans-serif;
  color: #2c2620;
}
.mb-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13.5px;
  min-width: 780px;
}
.mb-table th {
  background: #f6f1e8;
  color: #3f3831;
  font-weight: 700;
  padding: 10px 6px;
  border-bottom: 2px solid #dfd6c7;
  text-align: center;
  white-space: nowrap;
}
.mb-table th:first-child { text-align: left; padding-left: 12px; }
.mb-table td {
  padding: 9px 6px;
  border-bottom: 1px solid #eee8de;
  vertical-align: middle;
  text-align: center;
}
.mb-table td:first-child {
  text-align: left;
  padding-left: 12px;
  white-space: nowrap;
  background: #fdfcfa;
  position: sticky;
  left: 0;
}
.mb-table tfoot td {
  background: #faf6ef;
  border-top: 2px solid #dfd6c7;
  border-bottom: none;
  font-weight: 700;
  padding: 9px 6px;
}
.mb-pill {
  display: inline-block;
  padding: 4px 8px;
  border-radius: 9px;
  font-size: 12.6px;
  font-weight: 700;
  line-height: 1.35;
  white-space: nowrap;
}
.mb-loan {
  box-shadow: 0 0 0 1.8px rgba(44,38,32,0.28);
}
.mb-leave-rest { background: #f2efe9; color: #6a6258; border: 1px solid #e2dbd0; }
.mb-leave-al   { background: #e3f4f1; color: #16665b; border: 1px solid #b5ded6; }
.mb-leave-sick { background: #fef5dc; color: #8c6111; border: 1px solid #f2da99; }
.mb-leave-unp  { background: #fdecec; color: #b93838; border: 1px solid #f2bcbc; }
.mb-empty      { color: #c7bfb4; font-size: 14px; }
.mb-sub        { font-size: 11.4px; color: #7a7066; display: block; margin-top: 2px; }
.mb-cnt-ok     { background: #e4f4ec; color: #1f6b4e; }
.mb-cnt-warn   { background: #fef3dc; color: #9a5a12; }
.mb-cnt-zero   { background: #fdecec; color: #b93838; }
</style>
"""


def _esc(val):
    return escape(str(val or ""))


def shop_color_map(shop_codes):
    return {code: _SHOP_PALETTE[idx % len(_SHOP_PALETTE)] for idx, code in enumerate(shop_codes)}


def _shop_pill(code, text, colors, *, is_loan=False, sub_text=""):
    bg, fg, bd = colors.get(code, ("#f2efe9", "#4f463e", "#dcd4c8"))
    loan_cls = " mb-loan" if is_loan else ""
    sub = f'<span class="mb-sub" style="color:{fg}; font-weight:600;">{_esc(sub_text)}</span>' if sub_text else ""
    return f'<span class="mb-pill{loan_cls}" style="background:{bg}; color:{fg}; border:1px solid {bd};">{_esc(text)}{sub}</span>'


def _leave_pill(text):
    if "休假" in text:
        cls, icon = "mb-leave-rest", "🛋️"
    elif "年假" in text or "生日" in text or "勞工" in text:
        cls, icon = "mb-leave-al", "🌴"
    elif "病假" in text:
        cls, icon = "mb-leave-sick", "🤒"
    else:
        cls, icon = "mb-leave-unp", "🔴"
    return f'<span class="mb-pill {cls}">{icon} {_esc(text)}</span>'


def _short_shop_name(code):
    lbl = shop_label(code) or code
    for suffix in ("零售", "生產"):
        if lbl.endswith(suffix) and len(lbl) > len(suffix):
            return lbl[: -len(suffix)]
    return lbl


def render_mom_week_board_html(people, week_dates, shifts, month_stats, pool_shop_list, *, focus_shop=None, min_headcount=2):
    """Render one big, super-clear weekly table with shop colors and daily headcount footer."""
    shop_codes = [c for c, _ in pool_shop_list]
    colors = shop_color_map(shop_codes)
    by_key = {(r["employee_no"], r["work_date"]): r for r in shifts}

    # Day headers (Mon .. Sun)
    headers = []
    for idx, d in enumerate(week_dates):
        wd = _WEEKDAYS_ZH[idx]
        wknd = ' style="background:#f9efe2;"' if idx >= 5 else ""
        headers.append(f"<th{wknd}>週{wd}<br><span style=\"font-size:12px; font-weight:600;\">{d.month}/{d.day}</span></th>")

    # Daily headcount tracker (if focus_shop is set -> count people at focus_shop; else total working in pool)
    day_counts = [0] * len(week_dates)

    rows_html = []
    for person in people:
        emp = person["employee_no"]
        home = person["home_shop"]
        pt_tag = ' <span class="mb-pill mb-leave-rest" style="font-size:10.5px; padding:1px 5px;">兼職</span>' if person["is_pt"] else ""
        visitor_tag = ""
        if focus_shop and home and home != focus_shop:
            visitor_tag = f' <span class="mb-pill mb-leave-sick" style="font-size:10.5px; padding:1px 5px;">原{_esc(_short_shop_name(home))}</span>'

        home_chip = _shop_pill(home, _short_shop_name(home), colors) if (not focus_shop and home and len(shop_codes) > 1) else ""

        day_cells = []
        week_hrs = 0.0
        for idx, d in enumerate(week_dates):
            row = by_key.get((emp, d.isoformat()))
            if not row or not str(row.get("shift_text") or "").strip():
                day_cells.append('<td><span class="mb-empty">—</span></td>')
                continue

            txt = str(row["shift_text"]).strip()
            if is_leave_text(txt):
                # If viewing a single shop and this person is a visitor from another shop, leave on another day is blank here
                if focus_shop and home != focus_shop:
                    day_cells.append('<td><span class="mb-empty">·</span></td>')
                else:
                    day_cells.append(f"<td>{_leave_pill(txt)}</td>")
                continue

            shop = row.get("shop_code") or home
            split_shop = row.get("split_shop") or ""
            split_end = row.get("split_end") or ""
            hrs = shift_hours(txt, split_end)

            if focus_shop:
                if shop == focus_shop:
                    day_counts[idx] += 1
                    week_hrs = round(week_hrs + hrs, 1)
                    is_visitor = bool(home and home != focus_shop)
                    label_txt = f"🔄 {txt}" if is_visitor else txt
                    sub = f"→ 去{_short_shop_name(split_shop)}-{split_end}" if split_shop else (row.get("note") or "")
                    day_cells.append(f"<td>{_shop_pill(focus_shop, label_txt, colors, is_loan=is_visitor or bool(split_shop), sub_text=sub)}</td>")
                elif split_shop == focus_shop:
                    day_counts[idx] += 1
                    parts = txt.split("-")
                    start_2 = parts[1].strip() if len(parts) > 1 else ""
                    span = f"{start_2}-{split_end}" if (start_2 and split_end) else (split_end or txt)
                    day_cells.append(f"<td>{_shop_pill(focus_shop, f'⚡ {span}', colors, is_loan=True, sub_text=f'半日由{_short_shop_name(shop)}轉來')}</td>")
                else:
                    # Home staff loaned out to another shop today!
                    if home == focus_shop:
                        day_cells.append(f"<td>{_shop_pill(shop, f'🔄 去{_short_shop_name(shop)}', colors, is_loan=True, sub_text=txt)}</td>")
                    else:
                        day_cells.append('<td><span class="mb-empty">·</span></td>')
            else:
                day_counts[idx] += 1
                week_hrs = round(week_hrs + hrs, 1)
                is_loan = bool(home and shop and shop != home)
                s_name = _short_shop_name(shop)
                prefix = f"🔄 {s_name} " if is_loan else (f"{s_name} " if len(shop_codes) > 1 else "")
                sub = f"→ {_short_shop_name(split_shop)}-{split_end}" if split_shop else (row.get("note") or "")
                day_cells.append(f"<td>{_shop_pill(shop, f'{prefix}{txt}', colors, is_loan=is_loan or bool(split_shop), sub_text=sub)}</td>")

        st = month_stats.get(emp, {})
        rest_days = st.get("rest_days", 0)
        rest_txt = f"休 {rest_days} 日" if person["is_pt"] else f"休 {rest_days}/8 日"
        rows_html.append(
            "<tr>"
            f"<td>{home_chip} <strong>{_esc(person['display_name'])}</strong>{pt_tag}{visitor_tag}"
            f'<span class="mb-sub">{rest_txt} · 本週 {week_hrs:g}h</span></td>'
            + "".join(day_cells)
            + "</tr>"
        )

    if not rows_html:
        rows_html.append('<tr><td colspan="8" style="padding:22px; color:#7a7066; text-align:center;">這間分店目前未有排班，可按上方「📋 照抄上星期更表」或在下方開始排更。</td></tr>')

    # Footer row: daily headcount (instant visual check!)
    foot_cells = []
    for cnt in day_counts:
        if focus_shop:
            cls = "mb-cnt-zero" if cnt == 0 else ("mb-cnt-warn" if cnt < min_headcount else "mb-cnt-ok")
            icon = "⚠️ " if cnt < min_headcount else "✅ "
            foot_cells.append(f'<td><span class="mb-pill {cls}">{icon}{cnt} 人</span></td>')
        else:
            foot_cells.append(f'<td><span class="mb-pill mb-cnt-ok">{cnt} 人</span></td>')

    foot_label = f"當日{_short_shop_name(focus_shop)}人數" if focus_shop else "當日總上班人數"

    return (
        _CSS
        + f"""
        <div class="mb-wrap">
          <table class="mb-table">
            <thead>
              <tr>
                <th>同事（本月休假／本週工時）</th>
                {"".join(headers)}
              </tr>
            </thead>
            <tbody>{"".join(rows_html)}</tbody>
            <tfoot>
              <tr>
                <td>👥 {_esc(foot_label)}</td>
                {"".join(foot_cells)}
              </tr>
            </tfoot>
          </table>
        </div>
        """
    )
