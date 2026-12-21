"""Color-coded visual HTML boards for GrainHR Roster Scheduling (cross-shop & single-shop views)."""

from html import escape

from payroll.core.settings import shop_label
from payroll.roster.io import short_shop_token
from payroll.roster.store import is_leave_text, shift_hours

_WEEKDAYS_ZH = ("一", "二", "三", "四", "五", "六", "日")

_SHOP_PALETTE = (
    ("#E6F0FA", "#1E4E8C", "#B9D4F0"),  # blue
    ("#E5F4EC", "#1D6847", "#B8DEC9"),  # green
    ("#F1EAFA", "#5C3594", "#D5C1F0"),  # purple
    ("#FEF1E2", "#9A5214", "#F5D2A8"),  # amber/orange
    ("#FCEAF1", "#9B2959", "#F0BDD3"),  # pink
    ("#F2EDE4", "#5F492F", "#DCD0BD"),  # warm brown
    ("#E4F5F5", "#196366", "#B3DFDF"),  # teal
)

_CSS = """
<style>
.rb-wrap {
  background: #ffffff;
  border: 1.5px solid #e6dfd5;
  border-radius: 14px;
  padding: 12px 14px;
  margin: 6px 0 12px;
  overflow-x: auto;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang HK", "Microsoft JhengHei", sans-serif;
  color: #2c2620;
}
.rb-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12.4px;
  min-width: 780px;
}
.rb-table th {
  background: #f6f1e8;
  color: #4f463e;
  font-weight: 700;
  padding: 8px 6px;
  border-bottom: 1.5px solid #dfd6c7;
  text-align: center;
  white-space: nowrap;
}
.rb-table th:first-child { text-align: left; padding-left: 10px; }
.rb-table td {
  padding: 6px 5px;
  border-bottom: 1px solid #eee8de;
  vertical-align: middle;
  text-align: center;
}
.rb-table td:first-child {
  text-align: left;
  padding-left: 10px;
  white-space: nowrap;
  background: #fdfcfa;
  position: sticky;
  left: 0;
}
.rb-pill {
  display: inline-block;
  padding: 3px 7px;
  border-radius: 8px;
  font-size: 11.6px;
  font-weight: 700;
  line-height: 1.35;
  white-space: nowrap;
}
.rb-loan {
  box-shadow: 0 0 0 1.5px rgba(44,38,32,0.22);
}
.rb-leave-rest { background: #f2efe9; color: #6a6258; border: 1px solid #e2dbd0; }
.rb-leave-al   { background: #e3f4f1; color: #16665b; border: 1px solid #b5ded6; }
.rb-leave-sick { background: #fef5dc; color: #8c6111; border: 1px solid #f2da99; }
.rb-leave-unp  { background: #fdecec; color: #b93838; border: 1px solid #f2bcbc; }
.rb-empty      { color: #c7bfb4; font-size: 13px; }
.rb-sub        { font-size: 10.8px; color: #7a7066; display: block; margin-top: 1px; }
.rb-legend     { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 9px; align-items: center; font-size: 11.8px; }
.rb-cov-grid {
  display: grid;
  grid-template-columns: repeat(7, minmax(105px, 1fr));
  gap: 8px;
  margin-bottom: 10px;
}
.rb-cov-card {
  background: #faf8f4;
  border: 1.5px solid #e6dfd5;
  border-radius: 10px;
  padding: 8px 9px;
}
.rb-cov-warn { background: #fff7eb; border-color: #ebb973; }
.rb-cov-low  { background: #fdf0f0; border-color: #e9a7a7; }
.rb-cov-item {
  background: #ffffff;
  border: 1px solid #eae4da;
  border-radius: 7px;
  padding: 4px 6px;
  margin-top: 5px;
  font-size: 11.6px;
  text-align: left;
}
</style>
"""


def _esc(val):
    return escape(str(val or ""))


def shop_color_map(shop_codes):
    """Deterministic soft color palette per shop code in the current pool."""
    mapping = {}
    for idx, code in enumerate(shop_codes):
        mapping[code] = _SHOP_PALETTE[idx % len(_SHOP_PALETTE)]
    return mapping


def _shop_pill_html(code, text, colors, *, is_loan=False, sub_text=""):
    bg, fg, bd = colors.get(code, ("#f2efe9", "#4f463e", "#dcd4c8"))
    loan_cls = " rb-loan" if is_loan else ""
    sub = f'<span class="rb-sub" style="color:{fg};">{_esc(sub_text)}</span>' if sub_text else ""
    return f'<span class="rb-pill{loan_cls}" style="background:{bg}; color:{fg}; border:1px solid {bd};">{_esc(text)}{sub}</span>'


def _leave_pill_html(text):
    if "休假" in text:
        cls, icon = "rb-leave-rest", "🛋️"
    elif "年假" in text or "生日" in text or "勞工" in text:
        cls, icon = "rb-leave-al", "🌴"
    elif "病假" in text:
        cls, icon = "rb-leave-sick", "🤒"
    else:
        cls, icon = "rb-leave-unp", "🔴"
    return f'<span class="rb-pill {cls}">{icon} {_esc(text)}</span>'


def render_cross_shop_week_html(people, week_dates, shifts, month_stats, pool_shop_list):
    """Render color-coded Mon–Sun schedule grid across all shops in the selected pool."""
    shop_codes = [code for code, _lbl in pool_shop_list]
    colors = shop_color_map(shop_codes)

    # Index shifts by (employee_no, work_date)
    by_key = {(r["employee_no"], r["work_date"]): r for r in shifts}

    # Legend bar
    legend_chips = [
        _shop_pill_html(code, f"{short_shop_token(code)} {lbl}", colors)
        for code, lbl in pool_shop_list
    ]
    legend_html = (
        '<div class="rb-legend"><strong>店舖色標：</strong>'
        + "".join(legend_chips)
        + '<span class="rb-pill rb-loan" style="background:#fff; border:1px dashed #6a6258;">🔄 粗框＝跨店調配</span>'
        + "</div>"
    )

    # Table headers
    day_headers = []
    for idx, d in enumerate(week_dates):
        wd = _WEEKDAYS_ZH[idx]
        if d is None:
            day_headers.append(f'<th style="opacity:0.45;">週{wd}<br><small>—</small></th>')
        else:
            wknd = ' style="background:#f9efe2;"' if idx >= 5 else ""
            day_headers.append(f"<th{wknd}>週{wd}<br><small>{d.month}/{d.day}</small></th>")

    rows_html = []
    for person in people:
        emp = person["employee_no"]
        home = person["home_shop"]
        home_tok = short_shop_token(home)
        pt_tag = ' <span class="rb-pill rb-leave-rest" style="font-size:10px; padding:1px 5px;">PT</span>' if person["is_pt"] else ""
        home_badge = _shop_pill_html(home, home_tok, colors) if home else ""

        week_hrs = 0.0
        day_cells = []
        for d in week_dates:
            if d is None:
                day_cells.append('<td style="background:#faf8f4;"><span class="rb-empty">·</span></td>')
                continue
            row = by_key.get((emp, d.isoformat()))
            if not row or not str(row.get("shift_text") or "").strip():
                day_cells.append('<td><span class="rb-empty">—</span></td>')
                continue
            txt = str(row["shift_text"]).strip()
            if is_leave_text(txt):
                day_cells.append(f"<td>{_leave_pill_html(txt)}</td>")
                continue
            shop = row.get("shop_code") or home
            split_shop = row.get("split_shop") or ""
            split_end = row.get("split_end") or ""
            hrs = shift_hours(txt, split_end)
            week_hrs = round(week_hrs + hrs, 1)
            is_loan = bool(home and shop and shop != home)
            tok = short_shop_token(shop)
            prefix = f"🔄 {tok} " if is_loan else (f"{tok} " if len(shop_codes) > 1 else "")
            sub = f"→ {short_shop_token(split_shop)}-{split_end}" if split_shop else (row.get("note") or "")
            day_cells.append(f"<td>{_shop_pill_html(shop, f'{prefix}{txt}', colors, is_loan=is_loan or bool(split_shop), sub_text=sub)}</td>")

        st = month_stats.get(emp, {})
        rest_days = st.get("rest_days", 0)
        loan_days = st.get("loan_days", 0)
        rest_txt = f"{rest_days} 日" if person["is_pt"] else f"{rest_days}/8 日"
        rest_col = "#1f6b4e" if (not person["is_pt"] and rest_days >= 8) else ("#a6562b" if (not person["is_pt"] and rest_days < 4) else "#4f463e")
        loan_sub = f'<span class="rb-sub">🔄 調店 {loan_days}日</span>' if loan_days else ""
        rows_html.append(
            "<tr>"
            f"<td>{home_badge} <strong>{_esc(person['display_name'])}</strong>{pt_tag}"
            f'<span class="rb-sub">{_esc(emp)}</span></td>'
            + "".join(day_cells)
            + f"<td><strong>{week_hrs:g}h</strong></td>"
            + f'<td><strong style="color:{rest_col};">{rest_txt}</strong>{loan_sub}</td>'
            + "</tr>"
        )

    if not rows_html:
        rows_html.append('<tr><td colspan="10" style="padding:20px; color:#7a7066;">此篩選下暫無在職員工。</td></tr>')

    return (
        _CSS
        + f"""
        <div class="rb-wrap">
          {legend_html}
          <table class="rb-table">
            <thead>
              <tr>
                <th>員工（主店）</th>
                {"".join(day_headers)}
                <th>本週工時</th>
                <th>本月休假</th>
              </tr>
            </thead>
            <tbody>{"".join(rows_html)}</tbody>
          </table>
        </div>
        """
    )


def render_single_shop_week_html(shop_code, week_dates, shifts, pool_shop_list, min_headcount=2):
    """Render single-shop Mon–Sun daily staffing cards, flagging understaffed days & cross-shop loans."""
    colors = shop_color_map([code for code, _lbl in pool_shop_list])
    by_date = {}
    for row in shifts:
        txt = str(row.get("shift_text") or "").strip()
        if not txt or is_leave_text(txt):
            continue
        wd = row["work_date"]
        shop = row.get("shop_code") or ""
        split_shop = row.get("split_shop") or ""
        name = row.get("roster_name") or row["employee_no"]
        home = row.get("home_shop") or ""
        if shop == shop_code:
            is_loan = bool(home and home != shop_code)
            tag = f"🔄 來自 {short_shop_token(home)}" if is_loan else "🏠 本店"
            extra = f" → {short_shop_token(split_shop)}-{row.get('split_end', '')}" if split_shop else ""
            by_date.setdefault(wd, []).append((txt + extra, name, tag, is_loan, home or shop_code))
        elif split_shop == shop_code:
            parts = txt.split("-")
            start_2 = parts[1].strip() if len(parts) > 1 else ""
            end_2 = row.get("split_end") or ""
            span = f"{start_2}-{end_2}" if (start_2 and end_2) else (end_2 or txt)
            by_date.setdefault(wd, []).append((span, name, f"⚡ 半日轉來←{short_shop_token(shop)}", True, shop))

    cards = []
    for idx, d in enumerate(week_dates):
        wd_zh = _WEEKDAYS_ZH[idx]
        if d is None:
            cards.append(f'<div class="rb-cov-card" style="opacity:0.4;"><strong>週{wd_zh}</strong><div class="rb-sub">非本月</div></div>')
            continue
        items = sorted(by_date.get(d.isoformat(), []), key=lambda x: x[0])
        cnt = len(items)
        card_cls = "rb-cov-card rb-cov-low" if cnt == 0 else ("rb-cov-card rb-cov-warn" if cnt < min_headcount else "rb-cov-card")
        cnt_badge = (
            '<span class="rb-pill rb-leave-unp">⚠️ 0 人</span>'
            if cnt == 0
            else (f'<span class="rb-pill rb-leave-sick">⚠️ {cnt} 人</span>' if cnt < min_headcount else f'<span class="rb-pill rb-leave-al">✅ {cnt} 人</span>')
        )
        rows = []
        for span, name, tag, is_loan, src_code in items:
            bg, fg, bd = colors.get(src_code, ("#f2efe9", "#4f463e", "#dcd4c8"))
            tag_html = f'<span style="color:{fg}; background:{bg}; border:1px solid {bd}; border-radius:5px; padding:0 4px; font-size:10px; font-weight:700;">{_esc(tag)}</span>'
            rows.append(
                f'<div class="rb-cov-item">'
                f"<div><strong>{_esc(name)}</strong></div>"
                f'<div style="color:#4f463e; font-weight:600;">{_esc(span)}</div>'
                f'<div style="margin-top:2px;">{tag_html}</div>'
                f"</div>"
            )
        cards.append(
            f'<div class="{card_cls}">'
            f'<div style="display:flex; justify-content:space-between; align-items:center;">'
            f'<strong>週{wd_zh} {d.month}/{d.day}</strong>{cnt_badge}'
            f"</div>"
            + ("".join(rows) if rows else '<div class="rb-sub" style="margin-top:8px;">暫未排班</div>')
            + "</div>"
        )

    title = shop_label(shop_code) or shop_code
    return (
        _CSS
        + f"""
        <div class="rb-wrap">
          <div style="font-weight:700; font-size:14px; margin-bottom:9px;">
            🏠 {_esc(title)} — 本週每日人手分佈（含他店調配與半日轉場）
          </div>
          <div class="rb-cov-grid">{"".join(cards)}</div>
        </div>
        """
    )
