"""High-resolution, staff-friendly weekly/monthly roster and HR rest-day calendar renderers."""

import calendar
from datetime import date, datetime
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from payroll.core.holidays import GENERAL, STATUTORY
from payroll.core.settings import shop_label
from payroll.documents.slip_model import FONT as BUNDLED_CJK_FONT
from payroll.roster.store import effective_shift_hours, is_leave_text, month_weeks, parse_shift_legs, shift_hours, shift_ot_delta

_WEEKDAYS_ZH = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")
_INTERNAL_NOTES = {"ai", "pt-offer"}
_FIXED_HOLIDAY_SHORT = {
    (1, 1): "元旦",
    (5, 1): "勞動節",
    (7, 1): "回歸",
    (10, 1): "國慶",
    (12, 25): "聖誕",
    (12, 26): "節禮日",
}

# Warm, high-contrast bakery palette designed for mobile WhatsApp & PDF readability
_BG = "#FAF7F2"
_WHITE = "#FFFFFF"
_HEADER_BG = "#F3E9DA"
_TH_BG = "#F6F1E8"
_TH_WKND_BG = "#FCEAD7"
_TH_HOLIDAY_BG = "#FDECEC"
_FOOT_BG = "#F6F1E8"
_BORDER = "#DED6C8"
_BORDER_STRONG = "#C9BEA9"
_INK = "#2B2520"
_MUTED = "#6F665D"
_HOLIDAY_RED = "#C62828"

# Cell semantic fills: (bg, border, text_color)
_STYLE_WORK = ("#EDF7F1", "#BFE0CC", "#184E35")
_STYLE_LOAN_OUT = ("#FFF3E3", "#E9B97A", "#8F4A0E")
_STYLE_LOAN_IN = ("#EBF3FD", "#ADC9EC", "#1A4A8A")
_STYLE_SPLIT = ("#FFF4E6", "#E5B472", "#8A460B")
_STYLE_REST = ("#FFF4F4", "#F2C6C6", "#C62828")
_STYLE_AL = ("#FDE8E8", "#E9A5A5", "#B71C1C")
_STYLE_SICK = ("#FEF6DE", "#EBD087", "#9A4B00")
_STYLE_UNPAID = ("#FDEEEE", "#EAB5B5", "#A82C2C")
_STYLE_EMPTY = ("#FFFFFF", "#ECE6DC", "#BDB5AA")


def _visible_note(row):
    """Hide internal scheduler tags (e.g. 'ai', 'pt-offer') from exported posters/PDFs."""
    note = str((row or {}).get("note") or "").strip()
    if not note or note.lower() in _INTERNAL_NOTES:
        return ""
    return note


def _public_holiday_label(d):
    """Short Chinese label if `d` is an HK statutory/general public holiday, else ''."""
    if d is None:
        return ""
    if d in STATUTORY.get(d.year, ()) or d in GENERAL.get(d.year, ()):
        return _FIXED_HOLIDAY_SHORT.get((d.month, d.day), "紅日")
    return ""


def _short_shop(code):
    lbl = shop_label(code) or code
    for suffix in ("零售", "生產"):
        if lbl.endswith(suffix) and len(lbl) > len(suffix):
            return lbl[: -len(suffix)]
    return lbl


def _load_font(size, *, bold=False):
    if bold:
        candidates = [
            Path(r"C:\Windows\Fonts\msjhbd.ttc"),
            Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"),
            Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc"),
            BUNDLED_CJK_FONT,
            Path(r"C:\Windows\Fonts\msjh.ttc"),
            Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        ]
    else:
        candidates = [
            BUNDLED_CJK_FONT,
            Path(r"C:\Windows\Fonts\msjh.ttc"),
            Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        ]
    for path in candidates:
        try:
            if path and Path(path).is_file():
                return ImageFont.truetype(str(path), size=size)
        except Exception:
            continue
    return ImageFont.load_default()


def _full_display_name(person):
    """Clean full name for roster posters/PDFs, e.g. '麥愛媚 (Sherry)', '甄丹丹 (Olivia)', '劉海洋'."""
    import re

    zh = str(person.get("name_zh") or "").strip()
    hint = str(person.get("roster_hint") or "").strip()
    if zh and hint:
        if hint == zh:
            return zh
        # Deduplicate hints that already repeat the Chinese name, e.g. "彭燕 Annie" -> "彭燕 (Annie)"
        if hint.startswith(zh):
            rest = hint[len(zh) :].strip(" /·-()")
            return f"{zh} ({rest})" if rest else zh
        if "/" in hint:
            parts = [x.strip() for x in hint.split("/") if x.strip()]
            eng = next((x for x in parts if x.isascii() and len(x) >= 2), "")
            if eng:
                return f"{zh} ({eng})"
        m_en = re.search(r"([A-Za-z][A-Za-z\-]{1,14})$", hint)
        if m_en and any(ord(ch) > 127 for ch in hint):
            return f"{zh} ({m_en.group(1)})"
        return f"{zh} ({hint})"
    return str(person.get("display_name") or zh or hint or person.get("roster_name") or person.get("employee_no") or "").strip()


def _fit_font(draw, text, max_w, base_size, *, min_size=16, bold=False):
    """Return the largest font <= base_size so `text` fits cleanly inside `max_w` without truncation."""
    for sz in range(base_size, min_size - 1, -1):
        f = _load_font(sz, bold=bold)
        w, _h = _text_size(draw, text, f)
        if w <= max_w:
            return f
    return _load_font(min_size, bold=bold)


def _text_size(draw, text, font, stroke_width=0):
    box = draw.textbbox((0, 0), str(text), font=font)
    return box[2] - box[0], box[3] - box[1]


def _draw_centered(draw, box, text, font, fill, *, stroke_width=0):
    x0, y0, x1, y1 = box
    w, h = _text_size(draw, text, font)
    x = x0 + (x1 - x0 - w) / 2
    y = y0 + (y1 - y0 - h) / 2 - 2
    draw.text((x, y), str(text), font=font, fill=fill)


def _draw_pill(draw, x, y, text, font, bg, border, fg, *, pad_x=12, pad_y=5, stroke_width=0):
    w, h = _text_size(draw, text, font)
    x1 = x + w + pad_x * 2
    y1 = y + h + pad_y * 2
    draw.rounded_rectangle([x, y, x1, y1], radius=10, fill=bg, outline=border, width=2)
    draw.text((x + pad_x, y + pad_y - 2), str(text), font=font, fill=fg)
    return x1


def _cell_hours_for_row(row, focus_shop, home_shop, *, rules_by_shop=None):
    """Scheduled net working hours displayed on this row's cell (matching `_classify_cell` 1-to-1).

    - Home staff rows (and all-shops overview rows) count the staff member's net shift hours
      (deducting any configured extra lunch break, e.g. 12:00-21:45 with +15m lunch -> 9.5h).
    - Visiting staff rows count only the hours worked at `focus_shop` (e.g. second leg of an arriving split).
    """
    if not row or not str(row.get("shift_text") or "").strip():
        return 0.0
    txt = str(row["shift_text"]).strip()
    if is_leave_text(txt):
        return 0.0
    shop = row.get("shop_code") or home_shop
    split_end = row.get("split_end") or ""

    if not focus_shop or home_shop == focus_shop:
        return effective_shift_hours(txt, shop_code=shop, split_end=split_end, rules_by_shop=rules_by_shop)

    # Visiting staff row at `focus_shop` — sum hours of all legs worked at `focus_shop`
    legs = parse_shift_legs(row)
    if len(legs) == 1 and legs[0][0] == focus_shop:
        return effective_shift_hours(txt, shop_code=shop, split_end="", rules_by_shop=rules_by_shop)
    if legs:
        tot = 0.0
        for l_shop, l_start, l_end in legs:
            if l_shop == focus_shop and l_start and l_end:
                tot += shift_hours(f"{l_start}-{l_end}")
        return round(tot, 2)
    return 0.0


def _fmt_hours(hours):
    h = round(float(hours or 0.0), 2)
    if h <= 0:
        return "0h"
    return f"{int(h)}h" if h == int(h) else f"{h:g}h"


def _daily_hours_tag(row, focus_shop, home_shop, *, rules_by_shop=None):
    """Crisp daily net total-hours tag for a working cell (e.g. '9.5h', '12.75h', or '本店 3h / 共 9.5h')."""
    if not row or not str(row.get("shift_text") or "").strip():
        return ""
    txt = str(row["shift_text"]).strip()
    if is_leave_text(txt):
        return ""
    shop = row.get("shop_code") or home_shop
    total_day_h = effective_shift_hours(txt, shop_code=shop, split_end=row.get("split_end") or "", rules_by_shop=rules_by_shop)
    if total_day_h <= 0:
        return ""
    shop_h = _cell_hours_for_row(row, focus_shop, home_shop, rules_by_shop=rules_by_shop)
    if focus_shop and home_shop and home_shop != focus_shop and shop_h > 0 and abs(shop_h - total_day_h) >= 0.05:
        return f"本店 {_fmt_hours(shop_h)} / 共 {_fmt_hours(total_day_h)}"
    return _fmt_hours(total_day_h)


def _draw_shift_cell_content(draw, box, style, main_line, sub_line, day_h_tag, *, main_sz, sub_sz, multi_sz, min_sz=11):
    """Draw one day cell's shift text + crisp daily total working hours without clipping."""
    x0, y0, x1, y1 = box
    max_w = max(40, (x1 - x0) - 10)
    _c_bg, _c_bd, c_fg = style
    sub_lines = [ln for ln in str(sub_line or "").split("\n") if ln]
    all_lines = [main_line] + sub_lines
    is_multi_leg = (
        len(all_lines) >= 3
        or style == _STYLE_SPLIT
        or (style == _STYLE_LOAN_OUT and len(all_lines) == 2 and "-" in all_lines[0] and "-" in all_lines[1])
    )

    if not day_h_tag:
        if len(all_lines) >= 2:
            mid_y = (y0 + y1) / 2
            f_top = _fit_font(draw, all_lines[0], max_w, main_sz, min_size=min_sz, bold=is_leave_text(all_lines[0]))
            f_bot = _fit_font(draw, all_lines[1], max_w, sub_sz, min_size=min_sz)
            _draw_centered(draw, (x0, y0, x1, mid_y + 1), all_lines[0], f_top, c_fg)
            _draw_centered(draw, (x0, mid_y - 1, x1, y1), all_lines[1], f_bot, c_fg)
        else:
            mf = _fit_font(draw, main_line, max_w, main_sz, min_size=min_sz, bold=is_leave_text(main_line))
            _draw_centered(draw, (x0, y0, x1, y1), main_line, mf, c_fg)
        return

    # Working shift with daily hours tag
    if is_multi_leg:
        total_lbl = day_h_tag if "共 " in day_h_tag else f"共 {day_h_tag}"
        render_lines = all_lines + [total_lbl]
        inner_top = y0 + 2
        inner_h = max(20, (y1 - 2) - inner_top)
        slot_h = inner_h / len(render_lines)
        leg_sz = min(multi_sz, max(min_sz, int(slot_h * 0.78)))
        for li, ltxt in enumerate(render_lines):
            is_tot = li == len(render_lines) - 1
            lf = _fit_font(draw, ltxt, max_w, leg_sz, min_size=max(10, min_sz - 1), bold=is_tot)
            _draw_centered(draw, (x0, inner_top + li * slot_h, x1, inner_top + (li + 1) * slot_h), ltxt, lf, c_fg)
        return

    if len(all_lines) == 1:
        # Clean 2-row layout: bold shift time on top, crisp daily hours underneath
        split_y = y0 + (y1 - y0) * 0.57
        f_top = _fit_font(draw, main_line, max_w, main_sz, min_size=min_sz)
        f_hrs = _fit_font(draw, day_h_tag, max_w, sub_sz, min_size=min_sz, bold=True)
        _draw_centered(draw, (x0, y0 + 2, x1, split_y + 1), main_line, f_top, c_fg)
        _draw_centered(draw, (x0, split_y - 2, x1, y1 - 2), day_h_tag, f_hrs, c_fg)
        return

    # 2-line non-split cell (loan-out '去 荃灣' / '08:45 - 18:15', or shift + note/shop)
    if main_line.startswith(("去 ", "調 ")):
        top_txt = f"{main_line} ({day_h_tag})"
        bot_txt = all_lines[1]
    else:
        top_txt = main_line
        bot_txt = f"{all_lines[1]} · {day_h_tag}"
    mid_y = (y0 + y1) / 2
    f_top = _fit_font(draw, top_txt, max_w, main_sz - 1, min_size=min_sz, bold=main_line.startswith(("去 ", "調 ")))
    f_bot = _fit_font(draw, bot_txt, max_w, sub_sz, min_size=min_sz)
    _draw_centered(draw, (x0, y0 + 2, x1, mid_y + 1), top_txt, f_top, c_fg)
    _draw_centered(draw, (x0, mid_y - 1, x1, y1 - 2), bot_txt, f_bot, c_fg)


def _fmt_signed_h(val):
    v = round(float(val or 0.0) * 4) / 4.0
    if abs(v) < 0.05:
        return "0h"
    s = f"{int(abs(v))}" if abs(v) == int(abs(v)) else f"{abs(v):g}"
    return f"+{s}h" if v > 0 else f"-{s}h"


def _compute_ot_before_after(emp, shifts, valid_iso_set, balances, rules_by_shop=None):
    """Return (ot_before, ot_after) for an FT employee if `balances` has an entry, else None."""
    if not balances or emp not in balances:
        return None
    b = balances.get(emp) or {}
    if b.get("ot_balance") is None:
        return None
    ot_before = round(float(b.get("ot_balance") or 0.0) * 4) / 4.0
    ledger_wk = {
        ld["date"]: float(ld.get("effective_delta") or 0.0)
        for ld in (b.get("ot_ledger_days") or [])
        if ld.get("in_current_week") and ld.get("status") in {"confirmed", "daka_adjusted"}
    }
    wk_delta = 0.0
    for row in shifts or []:
        wdate = row.get("work_date")
        if row.get("employee_no") != emp or wdate not in valid_iso_set:
            continue
        if wdate in ledger_wk:
            wk_delta += ledger_wk[wdate]
            continue
        txt = str(row.get("shift_text") or "").strip()
        if not txt or is_leave_text(txt):
            continue
        wk_delta += shift_ot_delta(
            txt,
            shop_code=row.get("shop_code") or "",
            split_end=row.get("split_end") or "",
            rules_by_shop=rules_by_shop,
        )
    ot_after = round((ot_before + wk_delta) * 4) / 4.0
    return ot_before, ot_after


def _compute_rest_after(emp, shifts, valid_iso_set, balances):
    """Return projected remaining rest days after this week's `休假` shifts, or None."""
    if not balances or emp not in balances:
        return None
    b = balances.get(emp) or {}
    if b.get("rest_remaining") is None:
        return None
    wk_rest = sum(
        1 for row in (shifts or [])
        if row.get("employee_no") == emp and row.get("work_date") in valid_iso_set
        and is_leave_text(row.get("shift_text") or "") and "休假" in str(row.get("shift_text") or "")
    )
    return round(float(b["rest_remaining"]) - wk_rest, 1)


def _format_ot_cell(ot_pair):
    """Return (text, hex_color) for the dedicated `累計補鐘` column on management overviews."""
    if ot_pair is None:
        return "—", _MUTED
    before, after = ot_pair
    b_s = _fmt_signed_h(before).rstrip("h")
    a_s = _fmt_signed_h(after)
    txt = f"{b_s} -> {a_s}" if abs(before - after) >= 0.05 else a_s
    if after > 0.05:
        col = "#18593B" if after < before - 0.05 else "#9A5610"
    elif after < -0.05:
        col = "#1A4A8A"
    else:
        col = "#18593B"
    return txt, col


def _format_rest_cell(rest_after):
    """Return (text, hex_color) for the dedicated `剩餘休假` column on management overviews."""
    if rest_after is None:
        return "—", _MUTED
    r = round(float(rest_after), 1)
    txt = f"{int(r)}日" if r == int(r) else f"{r:g}日"
    if r >= 3.0:
        return txt, "#9A5610"
    if r < 0:
        return txt, "#A82C2C"
    return txt, "#18593B"


def _classify_cell(row, focus_shop, home_shop):
    """Return (style_tuple, main_line, sub_line, counts_as_working)."""
    if not row or not str(row.get("shift_text") or "").strip():
        return _STYLE_EMPTY, "—", "", False
    txt = str(row["shift_text"]).strip()
    if is_leave_text(txt):
        if focus_shop and home_shop != focus_shop:
            return _STYLE_EMPTY, "—", "", False
        if "休假" in txt:
            return _STYLE_REST, txt, "", False
        if "年假" in txt or "生日" in txt or "勞工" in txt:
            return _STYLE_AL, txt, "", False
        if "病假" in txt:
            return _STYLE_SICK, txt, "", False
        return _STYLE_UNPAID, txt, "", False

    shop = row.get("shop_code") or home_shop
    split_shop = row.get("split_shop") or ""
    legs = parse_shift_legs(row)
    pretty_time = txt.replace("-", " - ")

    # Multi-leg split shifts (2-leg or 3-leg): ALWAYS list every leg literally in chronological order
    # ("西環 11:15-14:30" / "灣仔 14:30-17:30" / "西環 17:30-20:45") — zero mental math!
    if len(legs) >= 2:
        leg_lines = [
            f"{_short_shop(ls)} {la}-{lb}" if (la and lb) else f"{_short_shop(ls)} {la or lb}".strip()
            for ls, la, lb in legs
        ]
        main_l = leg_lines[0]
        sub_l = "\n".join(leg_lines[1:])
        if focus_shop:
            works_here = any(ls == focus_shop for ls, _, _ in legs)
            if works_here:
                return _STYLE_SPLIT, main_l, sub_l, True
            if home_shop == focus_shop:
                return _STYLE_LOAN_OUT, main_l, sub_l, False
            return _STYLE_EMPTY, "—", "", False
        return _STYLE_SPLIT, main_l, sub_l, True

    if focus_shop:
        if shop == focus_shop:
            is_visitor = bool(home_shop and home_shop != focus_shop)
            if is_visitor:
                return _STYLE_LOAN_IN, pretty_time, _visible_note(row), True
            return _STYLE_WORK, pretty_time, _visible_note(row), True
        if home_shop == focus_shop:
            return _STYLE_LOAN_OUT, f"去 {_short_shop(shop)}", pretty_time, False
        return _STYLE_EMPTY, "—", "", False

    # All-shops overview mode (single-leg shift)
    s_name = _short_shop(shop)
    is_loan = bool(home_shop and shop and shop != home_shop)
    if is_loan:
        return _STYLE_LOAN_OUT, f"調 {s_name}", pretty_time, True
    return _STYLE_WORK, pretty_time, s_name, True


def _render_roster_week_image(
    people,
    week_dates,
    shifts,
    *,
    focus_shop=None,
    title_override="",
    updated_text="",
    balances=None,
    rules_by_shop=None,
):
    """Build a crisp, edge-to-edge mobile-readable JPEG poster for individual shop WhatsApp groups.

    Privacy invariant: Individual shop posters display ONLY each staff member's 7 days + weekly total
    hours (`本週時數`), strictly excluding private rollover OT hours and remaining holiday balances.
    """
    valid_dates = [d for d in week_dates if d is not None]
    if not valid_dates:
        raise ValueError("沒有有效的日期可匯出。")

    title = title_override or (f"{shop_label(focus_shop) or focus_shop} · 每週更表" if focus_shop else "每週更表總覽")
    date_span = f"{valid_dates[0].year}年{valid_dates[0].month}月{valid_dates[0].day}日（一）至 {valid_dates[-1].month}月{valid_dates[-1].day}日（日）"
    stamp = updated_text or f"更新：{datetime.now():%m-%d %H:%M}"

    # Tight, edge-to-edge layout (1792px wide -> maximum legibility on phone screens with zero wasted space)
    pad = 16
    name_col_w = 260
    day_col_w = 198
    hrs_col_w = 114
    table_w = name_col_w + day_col_w * 7 + hrs_col_w
    width = table_w + pad * 2

    header_h = 84
    legend_h = 42
    th_h = 70
    row_h = 88
    foot_h = 56
    bottom_h = 34

    display_people = list(people)
    body_rows = max(1, len(display_people))
    height = pad + header_h + legend_h + th_h + body_rows * row_h + foot_h + bottom_h + pad

    img = Image.new("RGB", (width, height), _BG)
    draw = ImageDraw.Draw(img)

    f_title = _load_font(34, bold=True)
    f_sub = _load_font(22)
    f_small = _load_font(17)
    f_th = _load_font(22, bold=True)
    f_th_date = _load_font(19)
    f_tag = _load_font(15)
    f_cell = _load_font(23)
    f_cell_bold = _load_font(23, bold=True)
    f_cell_sub = _load_font(16)
    f_foot = _load_font(22, bold=True)

    # 1. Compact Header Banner
    hx0, hy0, hx1, hy1 = pad, pad, width - pad, pad + header_h
    draw.rounded_rectangle([hx0, hy0, hx1, hy1], radius=14, fill=_HEADER_BG, outline=_BORDER_STRONG, width=2)
    draw.text((hx0 + 22, hy0 + 12), title, font=f_title, fill=_INK)
    sw_d, _ = _text_size(draw, date_span, f_sub)
    sw_s, _ = _text_size(draw, stamp, f_small)
    draw.text((hx1 - sw_d - 22, hy0 + 14), date_span, font=f_sub, fill="#554B40")
    draw.text((hx1 - sw_s - 22, hy0 + 50), stamp, font=f_small, fill=_MUTED)

    # 2. Slim Color Legend Strip
    ly = hy1 + 7
    lx = pad + 2
    lx = _draw_pill(draw, lx, ly, "正常上班", f_small, *_STYLE_WORK, pad_x=10, pad_y=3) + 10
    lx = _draw_pill(draw, lx, ly, "跨店調動", f_small, *_STYLE_LOAN_IN, pad_x=10, pad_y=3) + 10
    lx = _draw_pill(draw, lx, ly, "調去他店 / 半日轉店", f_small, *_STYLE_LOAN_OUT, pad_x=10, pad_y=3) + 10
    lx = _draw_pill(draw, lx, ly, "休假", f_small, *_STYLE_REST, pad_x=10, pad_y=3) + 10
    _draw_pill(draw, lx, ly, "年假 / 勞工假", f_small, *_STYLE_AL, pad_x=10, pad_y=3)

    # 3. Table Frame
    tx0 = pad
    ty0 = hy1 + legend_h
    tx1 = tx0 + table_w
    ty_foot = ty0 + th_h + body_rows * row_h
    ty_end = ty_foot + foot_h
    draw.rounded_rectangle([tx0, ty0, tx1, ty_end], radius=12, fill=_WHITE, outline=_BORDER_STRONG, width=2)

    # Table Header Row
    draw.rectangle([tx0 + 2, ty0 + 2, tx0 + name_col_w, ty0 + th_h], fill=_TH_BG)
    _draw_centered(draw, (tx0, ty0, tx0 + name_col_w, ty0 + th_h), "同事姓名", f_th, _INK)
    for i, d in enumerate(valid_dates[:7]):
        cx0 = tx0 + name_col_w + i * day_col_w
        cx1 = cx0 + day_col_w
        ph_lbl = _public_holiday_label(d)
        is_red_day = bool(ph_lbl) or d.weekday() == 6
        bg = _TH_HOLIDAY_BG if is_red_day else (_TH_WKND_BG if d.weekday() == 5 else _TH_BG)
        wd_fg = _HOLIDAY_RED if is_red_day else ("#8A460B" if d.weekday() == 5 else _INK)
        date_fg = _HOLIDAY_RED if is_red_day else _MUTED
        date_txt = f"{d.month}/{d.day} {ph_lbl}" if ph_lbl else f"{d.month}/{d.day}"
        draw.rectangle([cx0, ty0 + 2, cx1 - 2, ty0 + th_h], fill=bg)
        draw.line([cx0, ty0, cx0, ty_end], fill=_BORDER, width=1)
        _draw_centered(draw, (cx0, ty0 + 6, cx1, ty0 + 38), _WEEKDAYS_ZH[d.weekday()], f_th, wd_fg)
        _draw_centered(draw, (cx0, ty0 + 38, cx1, ty0 + th_h - 4), date_txt, f_th_date, date_fg)
    hx_col0 = tx0 + name_col_w + 7 * day_col_w
    draw.rectangle([hx_col0, ty0 + 2, tx1 - 2, ty0 + th_h], fill="#EFE6D7")
    draw.line([hx_col0, ty0, hx_col0, ty_end], fill=_BORDER_STRONG, width=2)
    _draw_centered(draw, (hx_col0, ty0, tx1, ty0 + th_h), "本週時數", f_th, "#5A3812")
    draw.line([tx0, ty0 + th_h, tx1, ty0 + th_h], fill=_BORDER_STRONG, width=2)

    # Index shifts
    by_key = {(r["employee_no"], r["work_date"]): r for r in shifts}
    day_counts = [0] * 7
    total_table_hours = 0.0

    # 4. Staff Rows
    if not display_people:
        _draw_centered(draw, (tx0, ty0 + th_h, tx1, ty_foot), "本週暫未有排班紀錄", f_sub, _MUTED)
    else:
        for r_idx, person in enumerate(display_people):
            ry0 = ty0 + th_h + r_idx * row_h
            ry1 = ry0 + row_h
            emp = person["employee_no"]
            home = person["home_shop"]

            name_bg = "#FDFBF8" if r_idx % 2 == 0 else "#F8F4ED"
            draw.rectangle([tx0 + 1, ry0, tx0 + name_col_w, ry1], fill=name_bg)

            tags = []
            if person.get("is_pt"):
                tags.append("兼職")
            if focus_shop and home and home != focus_shop:
                tags.append(f"原{_short_shop(home)}")
            elif not focus_shop and home:
                tags.append(_short_shop(home))

            name_text = _full_display_name(person)
            name_font = _fit_font(draw, name_text, name_col_w - 24, 25)
            if tags:
                draw.text((tx0 + 14, ry0 + 14), name_text, font=name_font, fill=_INK)
                tag_str = " · ".join(tags)
                _draw_pill(draw, tx0 + 14, ry0 + 50, tag_str, f_tag, "#EFEAE1", "#DCD4C7", "#5B5248", pad_x=8, pad_y=2)
            else:
                draw.text((tx0 + 14, ry0 + 28), name_text, font=name_font, fill=_INK)

            # 7 Day Cells + Weekly Total Hours ONLY (no private rollover/holiday balances!)
            row_hours = 0.0
            for i, d in enumerate(valid_dates[:7]):
                cx0 = tx0 + name_col_w + i * day_col_w
                cx1 = cx0 + day_col_w
                srow = by_key.get((emp, d.isoformat()))
                style, main_line, sub_line, is_working = _classify_cell(srow, focus_shop, home)
                if is_working:
                    day_counts[i] += 1
                row_hours += _cell_hours_for_row(srow, focus_shop, home, rules_by_shop=rules_by_shop)
                c_bg, c_bd, c_fg = style

                m = 5
                draw.rounded_rectangle([cx0 + m, ry0 + m, cx1 - m, ry1 - m], radius=9, fill=c_bg, outline=c_bd, width=2)
                day_h_tag = _daily_hours_tag(srow, focus_shop, home, rules_by_shop=rules_by_shop) if style != _STYLE_EMPTY else ""
                _draw_shift_cell_content(
                    draw,
                    (cx0 + m, ry0 + m, cx1 - m, ry1 - m),
                    style,
                    main_line,
                    sub_line,
                    day_h_tag,
                    main_sz=22,
                    sub_sz=17,
                    multi_sz=18,
                    min_sz=12,
                )

            total_table_hours += row_hours
            hrs_bg = "#FAF5EC" if r_idx % 2 == 0 else "#F4EDE0"
            draw.rectangle([hx_col0 + 1, ry0, tx1 - 2, ry1], fill=hrs_bg)
            is_visitor_row = bool(focus_shop and home and home != focus_shop)
            if is_visitor_row:
                _draw_centered(draw, (hx_col0, ry0 + 14, tx1, ry0 + 50), _fmt_hours(row_hours), f_cell_bold, "#1A4A8A")
                _draw_centered(draw, (hx_col0, ry0 + 48, tx1, ry1 - 8), "本店", f_cell_sub, _MUTED)
            else:
                _draw_centered(draw, (hx_col0, ry0, tx1, ry1), _fmt_hours(row_hours), f_cell_bold, "#5A3812" if row_hours > 0 else _MUTED)

            draw.line([tx0, ry1, tx1, ry1], fill=_BORDER, width=1)

    # 5. Daily Headcount Footer Row
    draw.rectangle([tx0 + 2, ty_foot, tx1 - 2, ty_end - 2], fill=_FOOT_BG)
    draw.line([tx0, ty_foot, tx1, ty_foot], fill=_BORDER_STRONG, width=2)
    _draw_centered(draw, (tx0, ty_foot, tx0 + name_col_w, ty_end), "當日上班人數", f_foot, _INK, stroke_width=1)
    for i in range(7):
        cx0 = tx0 + name_col_w + i * day_col_w
        cx1 = cx0 + day_col_w
        draw.line([cx0, ty_foot, cx0, ty_end], fill=_BORDER, width=1)
        cnt = day_counts[i]
        col = "#18593B" if cnt >= 2 else ("#9A5610" if cnt == 1 else "#A82C2C")
        _draw_centered(draw, (cx0, ty_foot, cx1, ty_end), f"{cnt} 人", f_foot, col, stroke_width=1)
    draw.line([hx_col0, ty_foot, hx_col0, ty_end], fill=_BORDER_STRONG, width=2)
    _draw_centered(draw, (hx_col0, ty_foot, tx1, ty_end), _fmt_hours(total_table_hours), f_foot, "#5A3812", stroke_width=1)

    draw.rounded_rectangle([tx0, ty0, tx1, ty_end], radius=12, outline=_BORDER_STRONG, width=2)

    # 6. Compact Staff Notice Footer
    note_txt = "※ 請各位同事核對上班分店及時間；如有疑問或需要調更，請盡快通知主管。"
    draw.text((pad + 2, ty_end + 10), note_txt, font=f_small, fill=_MUTED)
    return img


def render_roster_week_jpeg(
    people,
    week_dates,
    shifts,
    *,
    focus_shop=None,
    title_override="",
    updated_text="",
    balances=None,
    rules_by_shop=None,
):
    """Render a crisp, edge-to-edge JPEG weekly roster poster for staff WhatsApp groups (weekly hours only)."""
    img = _render_roster_week_image(
        people,
        week_dates,
        shifts,
        focus_shop=focus_shop,
        title_override=title_override,
        updated_text=updated_text,
        balances=None,
        rules_by_shop=rules_by_shop,
    )
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=92, optimize=True)
    return buf.getvalue()


def _shop_roster_people(people, shifts, shop_code):
    """Return ordered list of home staff + visiting/split staff for one shop."""
    week_worked_pt = {
        r["employee_no"]
        for r in shifts
        if r.get("shift_text") and not is_leave_text(r["shift_text"])
        and (r.get("shop_code") == shop_code or r.get("split_shop") == shop_code)
    }
    loaned_in = {
        r["employee_no"]
        for r in shifts
        if r.get("shift_text") and not is_leave_text(r["shift_text"])
        and (r.get("shop_code") == shop_code or r.get("split_shop") == shop_code)
    }
    selected = [
        p for p in people
        if (p.get("home_shop") == shop_code and (not p.get("is_pt") or p["employee_no"] in week_worked_pt))
        or (p.get("home_shop") != shop_code and p["employee_no"] in loaned_in)
    ]
    selected.sort(key=lambda p: (0 if p.get("home_shop") == shop_code else 1, bool(p.get("is_pt")), p["employee_no"]))
    return selected


def _render_all_shops_overview_image(
    people,
    week_dates,
    shifts,
    shop_codes,
    *,
    title_override="",
    summary_notes=None,
    updated_text="",
    balances=None,
    rules_by_shop=None,
    fit_a4=True,
):
    """Render ONE full-A4-proportioned high-res management overview showing ALL selected shops
    with 3 separate summary columns in order: `本週時數` | `累計補鐘` | `剩餘休假`.
    """
    valid_dates = [d for d in week_dates if d is not None]
    if not valid_dates:
        raise ValueError("沒有有效的日期可匯出。")

    codes = [c for c in shop_codes if c]
    if not codes:
        return _render_roster_week_image(
            people,
            valid_dates,
            shifts,
            focus_shop=None,
            title_override=title_override,
            updated_text=updated_text,
        )

    title = title_override or f"零售全 {len(codes)} 店 · 每週更表總覽（審閱版）"
    date_span = f"{valid_dates[0].year}年{valid_dates[0].month}月{valid_dates[0].day}日（一）至 {valid_dates[-1].month}月{valid_dates[-1].day}日（日）"
    stamp = updated_text or f"更新：{datetime.now():%m-%d %H:%M}"

    valid_iso_set = {d.isoformat() for d in valid_dates[:7]}
    by_key = {(r["employee_no"], r["work_date"]): r for r in shifts}
    sections = []
    for sc in codes:
        sp = _shop_roster_people(people, shifts, sc)
        sections.append((sc, sp))

    notes_clean = [str(x).strip() for x in (summary_notes or []) if str(x).strip()][:8]

    # Exact A4 portrait canvas width (1754px x 2480px @ 212.15 DPI = 210mm x 297mm, zero wasted space!)
    pad = 16
    name_col_w = 236
    day_col_w = 164
    hrs_col_w = 100
    ot_col_w = 144
    rest_col_w = 94
    table_w = name_col_w + day_col_w * 7 + hrs_col_w + ot_col_w + rest_col_w  # 1722px
    width = table_w + pad * 2  # 1754px
    a4_target_h = 2480

    header_h = 74
    legend_h = 38
    th_h = 60
    bottom_h = 28
    notes_line_h = 24
    notes_h = (40 + len(notes_clean) * notes_line_h + 12) if notes_clean else 0

    total_rows = sum(max(1, len(sp)) for _sc, sp in sections)
    n_sec = len(sections)
    fixed_h = pad * 2 + header_h + legend_h + th_h + 8 + notes_h + bottom_h

    # Dynamically size row_h / shop_hdr_h / section_gap to utilize the full A4 height crisply!
    if fit_a4:
        avail = max(400, a4_target_h - fixed_h)
        shop_hdr_h = 42 if total_rows <= 26 else 36
        section_gap = 10 if total_rows <= 26 else 7
        rem_for_rows = avail - n_sec * (shop_hdr_h + section_gap)
        row_h = max(56, min(88, rem_for_rows // max(1, total_rows)))
        # If even at min row_h it overflows 2480 (e.g. 35+ rows), grow height cleanly without clipping
        content_h = fixed_h + n_sec * (shop_hdr_h + section_gap) + total_rows * row_h
        height = max(a4_target_h, content_h) if total_rows >= 8 else content_h
    else:
        shop_hdr_h = 44
        section_gap = 12
        row_h = 74
        height = fixed_h + n_sec * (shop_hdr_h + section_gap) + total_rows * row_h

    img = Image.new("RGB", (width, height), _BG)
    draw = ImageDraw.Draw(img)

    cell_sz = 20 if row_h >= 70 else (18 if row_h >= 62 else 17)
    sub_sz = 14 if row_h >= 70 else 13
    name_sz = 22 if row_h >= 70 else (20 if row_h >= 62 else 18)

    f_title = _load_font(30, bold=True)
    f_sub = _load_font(20)
    f_small = _load_font(16)
    f_th = _load_font(19, bold=True)
    f_th_date = _load_font(16)
    f_shop = _load_font(20, bold=True)
    f_tag = _load_font(13)
    f_cell = _load_font(cell_sz)
    f_cell_bold = _load_font(cell_sz, bold=True)
    f_cell_sub = _load_font(sub_sz)

    # 1. Compact Header Banner
    hx0, hy0, hx1, hy1 = pad, pad, width - pad, pad + header_h
    draw.rounded_rectangle([hx0, hy0, hx1, hy1], radius=12, fill=_HEADER_BG, outline=_BORDER_STRONG, width=2)
    draw.text((hx0 + 18, hy0 + 12), title, font=f_title, fill=_INK)
    sw_d, _ = _text_size(draw, date_span, f_sub)
    sw_s, _ = _text_size(draw, stamp, f_small)
    draw.text((hx1 - sw_d - 18, hy0 + 10), date_span, font=f_sub, fill="#554B40")
    draw.text((hx1 - sw_s - 18, hy0 + 44), stamp, font=f_small, fill=_MUTED)

    # 2. Slim Color Legend Strip
    ly = hy1 + 6
    lx = pad + 2
    lx = _draw_pill(draw, lx, ly, "正常上班", f_small, *_STYLE_WORK, pad_x=9, pad_y=2) + 8
    lx = _draw_pill(draw, lx, ly, "跨店調動", f_small, *_STYLE_LOAN_IN, pad_x=9, pad_y=2) + 8
    lx = _draw_pill(draw, lx, ly, "調去他店 / 半日轉店", f_small, *_STYLE_LOAN_OUT, pad_x=9, pad_y=2) + 8
    lx = _draw_pill(draw, lx, ly, "休假", f_small, *_STYLE_REST, pad_x=9, pad_y=2) + 8
    _draw_pill(draw, lx, ly, "年假 / 勞工假", f_small, *_STYLE_AL, pad_x=9, pad_y=2)

    # 3. Shared Weekday + 3 Summary Columns Header Bar
    tx0 = pad
    ty = hy1 + legend_h
    tx1 = tx0 + table_w
    hrs_x0 = tx0 + name_col_w + 7 * day_col_w
    ot_x0 = hrs_x0 + hrs_col_w
    rest_x0 = ot_x0 + ot_col_w

    draw.rounded_rectangle([tx0, ty, tx1, ty + th_h], radius=10, fill=_TH_BG, outline=_BORDER_STRONG, width=2)
    _draw_centered(draw, (tx0, ty, tx0 + name_col_w, ty + th_h), "分店 / 同事", f_th, _INK)
    for i, d in enumerate(valid_dates[:7]):
        cx0 = tx0 + name_col_w + i * day_col_w
        cx1 = cx0 + day_col_w
        ph_lbl = _public_holiday_label(d)
        is_red_day = bool(ph_lbl) or d.weekday() == 6
        bg = _TH_HOLIDAY_BG if is_red_day else (_TH_WKND_BG if d.weekday() == 5 else _TH_BG)
        wd_fg = _HOLIDAY_RED if is_red_day else ("#8A460B" if d.weekday() == 5 else _INK)
        date_fg = _HOLIDAY_RED if is_red_day else _MUTED
        date_txt = f"{d.month}/{d.day} {ph_lbl}" if ph_lbl else f"{d.month}/{d.day}"
        draw.rectangle([cx0 + 1, ty + 2, cx1 - 1, ty + th_h - 2], fill=bg)
        draw.line([cx0, ty, cx0, ty + th_h], fill=_BORDER, width=1)
        _draw_centered(draw, (cx0, ty + 4, cx1, ty + 32), _WEEKDAYS_ZH[d.weekday()], f_th, wd_fg)
        _draw_centered(draw, (cx0, ty + 32, cx1, ty + th_h - 4), date_txt, f_th_date, date_fg)

    # 3 Separate Right Columns: 1. 本週時數 | 2. 累計補鐘 | 3. 剩餘休假
    draw.rectangle([hrs_x0 + 1, ty + 2, tx1 - 2, ty + th_h - 2], fill="#EFE6D7")
    draw.line([hrs_x0, ty, hrs_x0, ty + th_h], fill=_BORDER_STRONG, width=2)
    draw.line([ot_x0, ty, ot_x0, ty + th_h], fill=_BORDER, width=1)
    draw.line([rest_x0, ty, rest_x0, ty + th_h], fill=_BORDER, width=1)
    _draw_centered(draw, (hrs_x0, ty, ot_x0, ty + th_h), "本週時數", f_th, "#5A3812")
    _draw_centered(draw, (ot_x0, ty, rest_x0, ty + th_h), "累計補鐘", f_th, "#5A3812")
    _draw_centered(draw, (rest_x0, ty, tx1, ty + th_h), "剩餘休假", f_th, "#5A3812")
    draw.rounded_rectangle([tx0, ty, tx1, ty + th_h], radius=10, outline=_BORDER_STRONG, width=2)
    ty += th_h + 8

    # 4. Per-shop stacked cards
    for sc, sp in sections:
        rows_cnt = max(1, len(sp))
        sec_h = shop_hdr_h + rows_cnt * row_h
        sy0, sy1 = ty, ty + sec_h
        draw.rounded_rectangle([tx0, sy0, tx1, sy1], radius=10, fill=_WHITE, outline=_BORDER_STRONG, width=2)

        shop_counts = [0] * 7
        shop_row_hours = {}
        shop_total_hours = 0.0
        for p in sp:
            r_hrs = 0.0
            for i, d in enumerate(valid_dates[:7]):
                srow = by_key.get((p["employee_no"], d.isoformat()))
                _, _, _, is_w = _classify_cell(srow, sc, p["home_shop"])
                if is_w:
                    shop_counts[i] += 1
                r_hrs += _cell_hours_for_row(srow, sc, p["home_shop"], rules_by_shop=rules_by_shop)
            shop_row_hours[p["employee_no"]] = r_hrs
            shop_total_hours += r_hrs

        # Shop Header Bar
        draw.rectangle([tx0 + 2, sy0 + 2, tx1 - 2, sy0 + shop_hdr_h], fill="#EFE4D2")
        draw.text((tx0 + 14, sy0 + max(6, (shop_hdr_h - 24) // 2)), f"{shop_label(sc) or sc}", font=f_shop, fill=_INK)
        for i in range(7):
            cx0 = tx0 + name_col_w + i * day_col_w
            cx1 = cx0 + day_col_w
            draw.line([cx0, sy0, cx0, sy1], fill=_BORDER, width=1)
            cnt = shop_counts[i]
            col = "#18593B" if cnt >= 2 else ("#9A5610" if cnt == 1 else "#A82C2C")
            _draw_centered(draw, (cx0, sy0, cx1, sy0 + shop_hdr_h), f"{cnt} 人", f_th, col)
        draw.line([hrs_x0, sy0, hrs_x0, sy1], fill=_BORDER_STRONG, width=2)
        draw.line([ot_x0, sy0, ot_x0, sy1], fill=_BORDER, width=1)
        draw.line([rest_x0, sy0, rest_x0, sy1], fill=_BORDER, width=1)
        _draw_centered(draw, (hrs_x0, sy0, ot_x0, sy0 + shop_hdr_h), _fmt_hours(shop_total_hours), f_th, "#5A3812")
        _draw_centered(draw, (ot_x0, sy0, rest_x0, sy0 + shop_hdr_h), "—", f_small, _MUTED)
        _draw_centered(draw, (rest_x0, sy0, tx1, sy0 + shop_hdr_h), "—", f_small, _MUTED)
        draw.line([tx0, sy0 + shop_hdr_h, tx1, sy0 + shop_hdr_h], fill=_BORDER_STRONG, width=2)

        # Staff Rows
        if not sp:
            _draw_centered(draw, (tx0, sy0 + shop_hdr_h, tx1, sy1), "本週暫無排班", f_small, _MUTED)
        else:
            for r_idx, person in enumerate(sp):
                ry0 = sy0 + shop_hdr_h + r_idx * row_h
                ry1 = ry0 + row_h
                emp = person["employee_no"]
                home = person["home_shop"]
                name_bg = "#FDFBF8" if r_idx % 2 == 0 else "#F8F4ED"
                draw.rectangle([tx0 + 2, ry0, tx0 + name_col_w, ry1 - 1], fill=name_bg)

                tags = []
                if person.get("is_pt"):
                    tags.append("兼職")
                if home and home != sc:
                    tags.append(f"原{_short_shop(home)}")
                name_text = _full_display_name(person)
                name_font = _fit_font(draw, name_text, name_col_w - 20, name_sz, min_size=14)
                if tags:
                    draw.text((tx0 + 12, ry0 + max(6, row_h // 7)), name_text, font=name_font, fill=_INK)
                    _draw_pill(draw, tx0 + 12, ry0 + max(30, int(row_h * 0.54)), " · ".join(tags), f_tag, "#EFEAE1", "#DCD4C7", "#5B5248", pad_x=6, pad_y=1)
                else:
                    _nh = _text_size(draw, name_text, name_font)[1]
                    draw.text((tx0 + 12, ry0 + max(6, (row_h - _nh) // 2 - 2)), name_text, font=name_font, fill=_INK)

                for i, d in enumerate(valid_dates[:7]):
                    cx0 = tx0 + name_col_w + i * day_col_w
                    cx1 = cx0 + day_col_w
                    srow = by_key.get((emp, d.isoformat()))
                    style, main_line, sub_line, _is_w = _classify_cell(srow, sc, home)
                    c_bg, c_bd, c_fg = style
                    m = 4
                    draw.rounded_rectangle([cx0 + m, ry0 + m, cx1 - m, ry1 - m], radius=8, fill=c_bg, outline=c_bd, width=2)
                    day_h_tag = _daily_hours_tag(srow, sc, home, rules_by_shop=rules_by_shop) if style != _STYLE_EMPTY else ""
                    _draw_shift_cell_content(
                        draw,
                        (cx0 + m, ry0 + m, cx1 - m, ry1 - m),
                        style,
                        main_line,
                        sub_line,
                        day_h_tag,
                        main_sz=cell_sz,
                        sub_sz=sub_sz,
                        multi_sz=max(13, cell_sz - 2),
                        min_sz=11,
                    )

                # Right 3 Separate Columns: 1. 本週時數 | 2. 累計補鐘 | 3. 剩餘休假
                r_hrs = shop_row_hours.get(emp, 0.0)
                is_vis = bool(home and home != sc)
                is_pt = bool(person.get("is_pt"))
                hrs_bg = "#FAF5EC" if r_idx % 2 == 0 else "#F4EDE0"
                draw.rectangle([hrs_x0 + 1, ry0, tx1 - 2, ry1 - 1], fill=hrs_bg)
                draw.line([ot_x0, ry0, ot_x0, ry1], fill=_BORDER, width=1)
                draw.line([rest_x0, ry0, rest_x0, ry1], fill=_BORDER, width=1)

                # Col 1: 本週時數
                if is_vis:
                    mid_y = ry0 + int(row_h * 0.54)
                    _draw_centered(draw, (hrs_x0, ry0 + 4, ot_x0, mid_y), _fmt_hours(r_hrs), f_cell_bold, "#1A4A8A")
                    _draw_centered(draw, (hrs_x0, mid_y - 2, ot_x0, ry1 - 4), "本店", f_cell_sub, _MUTED)
                else:
                    _draw_centered(draw, (hrs_x0, ry0, ot_x0, ry1), _fmt_hours(r_hrs), f_cell_bold, "#5A3812" if r_hrs > 0 else _MUTED)

                # Col 2: 累計補鐘 (FT home staff only)
                if not is_vis and not is_pt and balances:
                    ot_txt, ot_col = _format_ot_cell(_compute_ot_before_after(emp, shifts, valid_iso_set, balances, rules_by_shop))
                    ot_f = _fit_font(draw, ot_txt, ot_col_w - 10, cell_sz - 1, min_size=13, bold=True)
                    _draw_centered(draw, (ot_x0, ry0, rest_x0, ry1), ot_txt, ot_f, ot_col)
                else:
                    _draw_centered(draw, (ot_x0, ry0, rest_x0, ry1), "—", f_small, _MUTED)

                # Col 3: 剩餘休假 (FT home staff only)
                if not is_vis and not is_pt and balances:
                    rest_txt, rest_col = _format_rest_cell(_compute_rest_after(emp, shifts, valid_iso_set, balances))
                    _draw_centered(draw, (rest_x0, ry0, tx1, ry1), rest_txt, f_cell_bold, rest_col)
                else:
                    _draw_centered(draw, (rest_x0, ry0, tx1, ry1), "—", f_small, _MUTED)

                draw.line([tx0, ry1, tx1, ry1], fill=_BORDER, width=1)

        draw.rounded_rectangle([tx0, sy0, tx1, sy1], radius=10, outline=_BORDER_STRONG, width=2)
        ty = sy1 + section_gap

    # 5. Optional Cross-Shop / Manager Summary Box
    if notes_clean:
        ny0, ny1 = ty, ty + notes_h - 8
        draw.rounded_rectangle([tx0, ny0, tx1, ny1], radius=10, fill="#FBF5EA", outline=_BORDER_STRONG, width=2)
        draw.text((tx0 + 16, ny0 + 10), "本週跨店調動及重點備註（管理層審閱）", font=f_th, fill="#6A3E10")
        for idx_n, line in enumerate(notes_clean):
            draw.text((tx0 + 20, ny0 + 38 + idx_n * notes_line_h), f"• {line}", font=f_small, fill=_INK)
        ty = ny1 + 8

    foot_ov = "※ 管理層審閱版：右方依序為「本週時數」「累計補鐘（結轉→本週後）」「剩餘休假（本週後預計）」；發給各分店之獨立圖片不含個人補鐘及餘假。"
    draw.text((pad + 2, min(ty + 2, height - pad - 20)), foot_ov, font=f_small, fill=_MUTED)
    return img


def render_all_shops_overview_jpeg(
    people,
    week_dates,
    shifts,
    shop_codes,
    *,
    title_override="",
    summary_notes=None,
    updated_text="",
    balances=None,
    rules_by_shop=None,
):
    """Render 1 crisp WhatsApp-friendly JPEG containing ALL selected stores grouped neatly for Mom's review."""
    img = _render_all_shops_overview_image(
        people,
        week_dates,
        shifts,
        shop_codes,
        title_override=title_override,
        summary_notes=summary_notes,
        updated_text=updated_text,
        balances=balances,
        rules_by_shop=rules_by_shop,
        fit_a4=True,
    )
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=92, optimize=True)
    return buf.getvalue()


def render_all_shops_overview_pdf(
    people,
    week_dates,
    shifts,
    shop_codes,
    *,
    title_override="",
    summary_notes=None,
    updated_text="",
    balances=None,
    rules_by_shop=None,
):
    """Render ONE crisp edge-to-edge A4 PDF page (210mm x 297mm) containing ALL selected stores."""
    overview = _render_all_shops_overview_image(
        people,
        week_dates,
        shifts,
        shop_codes,
        title_override=title_override,
        summary_notes=summary_notes,
        updated_text=updated_text,
        balances=balances,
        rules_by_shop=rules_by_shop,
        fit_a4=True,
    ).convert("RGB")
    # Compute exact DPI so PDF page width is literally 210mm (A4) with zero wasted print margin
    a4_dpi = round(overview.size[0] / (210.0 / 25.4), 2)
    buf = BytesIO()
    overview.save(buf, format="PDF", resolution=a4_dpi)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Full-Month Roster & 1-Page HR Rest-Day Calendar Renderers (v1.17.0)
# ---------------------------------------------------------------------------

# Distinct high-contrast badge styles for the HR Monthly Rest-Day Calendar
_CAL_LEAVE_STYLES = {
    "rest": ("#FFF3DC", "#E4B263", "#8A4A08", ""),        # 休假 — warm amber
    "al": ("#E7F6ED", "#8ECDA6", "#165937", "年"),         # 年假 — fresh green
    "sick": ("#FDEAEA", "#E7A1A1", "#B3261E", "病"),       # 病假 — soft rose
    "sh": ("#EBF3FD", "#96BCEB", "#1A4A8A", "勞"),         # 勞工假 — crisp blue
    "other": ("#F1EFF7", "#C2B9DA", "#4F4469", "假"),      # 其他假 — soft slate
}
_STYLE_OUT_OF_MONTH = ("#F4F1EC", "#E8E2D8", "#C8C0B4")
_STYLE_RESIGNED = ("#F6F3EE", "#E6E0D6", "#A9A096")


def _parse_iso_date(val):
    text = str(val or "").strip()[:10]
    if len(text) != 10:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _leave_category(shift_text):
    """Map leave text into one of ('rest', 'al', 'sick', 'sh', 'other'), or '' if not leave."""
    txt = str(shift_text or "").strip()
    if not txt or not is_leave_text(txt):
        return ""
    if "年假" in txt:
        return "al"
    if "病假" in txt:
        return "sick"
    if "勞工" in txt:
        return "sh"
    if "休假" in txt:
        return "rest"
    return "other"


def _calendar_short_name(person):
    """Compact name for calendar off-day pills (e.g. '陳大文', '李小花(PT)')."""
    zh = str(person.get("name_zh") or "").strip()
    base = zh or _full_display_name(person)
    if person.get("is_pt") and "(PT)" not in base:
        return f"{base}(PT)"
    return base


def _month_shop_people(year, month, shop_code, people, month_shifts, *, include_pt=True):
    """Ordered active staff for `(year, month)` at `shop_code`, excluding anyone who resigned
    before the 1st of the month and optionally excluding PT helpers."""
    first_day = date(int(year), int(month), 1)
    last_day = date(int(year), int(month), calendar.monthrange(int(year), int(month))[1])
    valid_prefix = f"{int(year):04d}-{int(month):02d}-"

    visiting_emps = {
        str(r.get("employee_no") or "").strip()
        for r in (month_shifts or [])
        if str(r.get("work_date") or "").startswith(valid_prefix)
        and str(r.get("shift_text") or "").strip()
        and not is_leave_text(r.get("shift_text") or "")
        and (r.get("shop_code") == shop_code or r.get("split_shop") == shop_code)
    }

    selected = []
    seen = set()
    for p in people or []:
        emp = str(p.get("employee_no") or "").strip()
        if not emp or emp in seen:
            continue
        leave_dt = _parse_iso_date(p.get("leave_date"))
        if leave_dt is not None and leave_dt < first_day:
            continue
        join_dt = _parse_iso_date(p.get("join_date"))
        if join_dt is not None and join_dt > last_day:
            continue
        if not include_pt and p.get("is_pt"):
            continue
        is_home = p.get("home_shop") == shop_code
        if not is_home and emp not in visiting_emps:
            continue
        seen.add(emp)
        selected.append(p)

    selected.sort(
        key=lambda p: (
            0 if p.get("home_shop") == shop_code else 1,
            bool(p.get("is_pt")),
            str(p.get("employee_no") or ""),
        )
    )
    return selected


def summarize_month_roster(year, month, shop_code, people, month_shifts, *, include_pt=True):
    """Compute canonical per-staff monthly work/leave stats for both UI tables and HR PDF/JPEG exports.

    Strictly respects each person's `leave_date` (days after `leave_date` are ignored).
    """
    y, m = int(year), int(month)
    last_day = calendar.monthrange(y, m)[1]
    shop_people = _month_shop_people(y, m, shop_code, people, month_shifts, include_pt=include_pt)
    by_key = {
        (str(r.get("employee_no") or "").strip(), str(r.get("work_date") or "").strip()[:10]): r
        for r in (month_shifts or [])
    }

    rows = []
    for p in shop_people:
        emp = p["employee_no"]
        home = p.get("home_shop") or ""
        leave_dt = _parse_iso_date(p.get("leave_date"))
        join_dt = _parse_iso_date(p.get("join_date"))
        rest_n = al_n = sick_n = sh_n = other_n = work_n = 0
        total_h = 0.0
        for day_num in range(1, last_day + 1):
            d = date(y, m, day_num)
            if leave_dt is not None and d > leave_dt:
                continue
            if join_dt is not None and d < join_dt:
                continue
            srow = by_key.get((emp, d.isoformat()))
            if not srow or not str(srow.get("shift_text") or "").strip():
                continue
            txt = str(srow["shift_text"]).strip()
            cat = _leave_category(txt)
            if cat:
                if home == shop_code or srow.get("shop_code") == shop_code:
                    if cat == "rest":
                        rest_n += 1
                    elif cat == "al":
                        al_n += 1
                    elif cat == "sick":
                        sick_n += 1
                    elif cat == "sh":
                        sh_n += 1
                    else:
                        other_n += 1
            else:
                _st, _ml, _sl, is_w = _classify_cell(srow, shop_code, home)
                if is_w:
                    work_n += 1
                total_h = round(total_h + _cell_hours_for_row(srow, shop_code, home), 2)
        rows.append(
            {
                "employee_no": emp,
                "name": _full_display_name(p),
                "short_name": _calendar_short_name(p),
                "is_pt": bool(p.get("is_pt")),
                "leave_date": p.get("leave_date") or "",
                "rest": rest_n,
                "al": al_n,
                "sick": sick_n,
                "sh": sh_n,
                "other": other_n,
                "total_off": rest_n + al_n + sick_n + sh_n + other_n,
                "work_days": work_n,
                "hours": total_h,
            }
        )
    return rows


def _draw_month_week_card(draw, tx0, ty0, table_w, name_col_w, day_col_w, hrs_col_w, week_idx, week, shop_code, shop_people, by_key, row_h, fonts):
    """Draw one Monday-to-Sunday week card inside a full-month roster image; return card bottom y."""
    banner_h = 40
    th_h = 54
    foot_h = 40
    body_rows = max(1, len(shop_people))
    card_h = banner_h + th_h + body_rows * row_h + foot_h
    tx1 = tx0 + table_w
    ty_th = ty0 + banner_h
    ty_body = ty_th + th_h
    ty_foot = ty_body + body_rows * row_h
    ty_end = ty_foot + foot_h
    hx_col0 = tx0 + name_col_w + 7 * day_col_w

    valid_days = [d for d in week if d is not None]
    span_lbl = (
        f"第 {week_idx + 1} 週：{valid_days[0].month}/{valid_days[0].day}（{_WEEKDAYS_ZH[valid_days[0].weekday()][-1]}）– "
        f"{valid_days[-1].month}/{valid_days[-1].day}（{_WEEKDAYS_ZH[valid_days[-1].weekday()][-1]}）"
        if valid_days
        else f"第 {week_idx + 1} 週"
    )

    draw.rounded_rectangle([tx0, ty0, tx1, ty_end], radius=10, fill=_WHITE, outline=_BORDER_STRONG, width=2)
    draw.rectangle([tx0 + 2, ty0 + 2, tx1 - 2, ty_th], fill="#EFE4D2")
    draw.text((tx0 + 16, ty0 + 8), span_lbl, font=fonts["shop"], fill=_INK)
    draw.line([tx0, ty_th, tx1, ty_th], fill=_BORDER_STRONG, width=2)

    # Column Header Row
    draw.rectangle([tx0 + 2, ty_th + 1, tx0 + name_col_w, ty_body], fill=_TH_BG)
    _draw_centered(draw, (tx0, ty_th, tx0 + name_col_w, ty_body), "同事姓名", fonts["th"], _INK)
    for i, d in enumerate(week[:7]):
        cx0 = tx0 + name_col_w + i * day_col_w
        cx1 = cx0 + day_col_w
        if d is None:
            draw.rectangle([cx0, ty_th + 1, cx1, ty_body], fill=_STYLE_OUT_OF_MONTH[0])
            draw.line([cx0, ty_th, cx0, ty_end], fill=_BORDER, width=1)
            _draw_centered(draw, (cx0, ty_th, cx1, ty_body), _WEEKDAYS_ZH[i], fonts["th_date"], _MUTED)
            continue
        ph_lbl = _public_holiday_label(d)
        is_red = bool(ph_lbl) or d.weekday() == 6
        bg = _TH_HOLIDAY_BG if is_red else (_TH_WKND_BG if d.weekday() == 5 else _TH_BG)
        wd_fg = _HOLIDAY_RED if is_red else ("#8A460B" if d.weekday() == 5 else _INK)
        dt_fg = _HOLIDAY_RED if is_red else _MUTED
        dt_txt = f"{d.month}/{d.day} {ph_lbl}" if ph_lbl else f"{d.month}/{d.day}"
        draw.rectangle([cx0, ty_th + 1, cx1, ty_body], fill=bg)
        draw.line([cx0, ty_th, cx0, ty_end], fill=_BORDER, width=1)
        _draw_centered(draw, (cx0, ty_th + 3, cx1, ty_th + 29), _WEEKDAYS_ZH[d.weekday()], fonts["th"], wd_fg)
        _draw_centered(draw, (cx0, ty_th + 29, cx1, ty_body - 3), dt_txt, fonts["th_date"], dt_fg)

    draw.rectangle([hx_col0, ty_th + 1, tx1 - 2, ty_body], fill="#EFE6D7")
    draw.line([hx_col0, ty_th, hx_col0, ty_end], fill=_BORDER_STRONG, width=2)
    _draw_centered(draw, (hx_col0, ty_th, tx1, ty_body), "週時數", fonts["th"], "#5A3812")
    draw.line([tx0, ty_body, tx1, ty_body], fill=_BORDER_STRONG, width=2)

    day_counts = [0] * 7
    week_total_h = 0.0

    if not shop_people:
        _draw_centered(draw, (tx0, ty_body, tx1, ty_foot), "本週暫無在職同事", fonts["small"], _MUTED)
    else:
        for r_idx, person in enumerate(shop_people):
            ry0 = ty_body + r_idx * row_h
            ry1 = ry0 + row_h
            emp = person["employee_no"]
            home = person.get("home_shop") or ""
            leave_dt = _parse_iso_date(person.get("leave_date"))
            join_dt = _parse_iso_date(person.get("join_date"))

            name_bg = "#FDFBF8" if r_idx % 2 == 0 else "#F8F4ED"
            draw.rectangle([tx0 + 2, ry0, tx0 + name_col_w, ry1], fill=name_bg)
            tags = []
            if person.get("is_pt"):
                tags.append("兼職")
            if home and home != shop_code:
                tags.append(f"原{_short_shop(home)}")
            if leave_dt is not None:
                tags.append(f"{leave_dt.month}/{leave_dt.day}離職")
            name_txt = _full_display_name(person)
            name_f = _fit_font(draw, name_txt, name_col_w - 20, fonts["name_sz"], min_size=14)
            if tags:
                draw.text((tx0 + 12, ry0 + max(4, row_h // 10)), name_txt, font=name_f, fill=_INK)
                _draw_pill(draw, tx0 + 12, ry0 + max(32, int(row_h * 0.56)), " · ".join(tags), fonts["tag"], "#EFEAE1", "#DCD4C7", "#5B5248", pad_x=6, pad_y=1)
            else:
                _nh = _text_size(draw, name_txt, name_f)[1]
                draw.text((tx0 + 12, ry0 + max(4, (row_h - _nh) // 2 - 2)), name_txt, font=name_f, fill=_INK)

            row_h_sum = 0.0
            for i, d in enumerate(week[:7]):
                cx0 = tx0 + name_col_w + i * day_col_w
                cx1 = cx0 + day_col_w
                m = 4
                if d is None:
                    c_bg, c_bd, c_fg = _STYLE_OUT_OF_MONTH
                    draw.rounded_rectangle([cx0 + m, ry0 + m, cx1 - m, ry1 - m], radius=7, fill=c_bg, outline=c_bd, width=1)
                    continue
                if (leave_dt is not None and d > leave_dt) or (join_dt is not None and d < join_dt):
                    c_bg, c_bd, c_fg = _STYLE_RESIGNED
                    draw.rounded_rectangle([cx0 + m, ry0 + m, cx1 - m, ry1 - m], radius=7, fill=c_bg, outline=c_bd, width=1)
                    lbl_inactive = "已離職" if (leave_dt is not None and d > leave_dt) else "未入職"
                    _draw_centered(draw, (cx0 + m, ry0 + m, cx1 - m, ry1 - m), lbl_inactive, fonts["cell_sub"], c_fg)
                    continue
                srow = by_key.get((emp, d.isoformat()))
                style, main_l, sub_l, is_w = _classify_cell(srow, shop_code, home)
                if is_w:
                    day_counts[i] += 1
                row_h_sum += _cell_hours_for_row(srow, shop_code, home)
                c_bg, c_bd, c_fg = style
                draw.rounded_rectangle([cx0 + m, ry0 + m, cx1 - m, ry1 - m], radius=7, fill=c_bg, outline=c_bd, width=2)
                all_lines = [main_l] + [ln for ln in str(sub_l or "").split("\n") if ln]
                if len(all_lines) >= 2:
                    mid_y = (ry0 + ry1) / 2
                    f_top = _fit_font(draw, all_lines[0], day_col_w - 12, fonts["cell_sz"] - 1, min_size=12, bold=is_leave_text(all_lines[0]))
                    f_bot = _fit_font(draw, " / ".join(all_lines[1:]), day_col_w - 12, fonts["sub_sz"], min_size=11)
                    _draw_centered(draw, (cx0 + m, ry0 + m, cx1 - m, mid_y + 1), all_lines[0], f_top, c_fg)
                    _draw_centered(draw, (cx0 + m, mid_y - 1, cx1 - m, ry1 - m), " / ".join(all_lines[1:]), f_bot, c_fg)
                else:
                    mf = _fit_font(draw, main_l, day_col_w - 14, fonts["cell_sz"], min_size=13, bold=is_leave_text(main_l))
                    _draw_centered(draw, (cx0 + m, ry0 + m, cx1 - m, ry1 - m), main_l, mf, c_fg)

            week_total_h += row_h_sum
            hrs_bg = "#FAF5EC" if r_idx % 2 == 0 else "#F4EDE0"
            draw.rectangle([hx_col0 + 1, ry0, tx1 - 2, ry1], fill=hrs_bg)
            _draw_centered(draw, (hx_col0, ry0, tx1, ry1), _fmt_hours(row_h_sum), fonts["cell_bold"], "#5A3812" if row_h_sum > 0 else _MUTED)
            draw.line([tx0, ry1, tx1, ry1], fill=_BORDER, width=1)

    # Daily Headcount Footer Row
    draw.rectangle([tx0 + 2, ty_foot, tx1 - 2, ty_end - 2], fill=_FOOT_BG)
    draw.line([tx0, ty_foot, tx1, ty_foot], fill=_BORDER_STRONG, width=2)
    _draw_centered(draw, (tx0, ty_foot, tx0 + name_col_w, ty_end), "當日上班人數", fonts["foot"], _INK)
    for i, d in enumerate(week[:7]):
        cx0 = tx0 + name_col_w + i * day_col_w
        cx1 = cx0 + day_col_w
        draw.line([cx0, ty_foot, cx0, ty_end], fill=_BORDER, width=1)
        if d is None:
            _draw_centered(draw, (cx0, ty_foot, cx1, ty_end), "—", fonts["small"], _MUTED)
        else:
            cnt = day_counts[i]
            col = "#18593B" if cnt >= 2 else ("#9A5610" if cnt == 1 else "#A82C2C")
            _draw_centered(draw, (cx0, ty_foot, cx1, ty_end), f"{cnt} 人", fonts["foot"], col)
    draw.line([hx_col0, ty_foot, hx_col0, ty_end], fill=_BORDER_STRONG, width=2)
    _draw_centered(draw, (hx_col0, ty_foot, tx1, ty_end), _fmt_hours(week_total_h), fonts["foot"], "#5A3812")
    draw.rounded_rectangle([tx0, ty0, tx1, ty_end], radius=10, outline=_BORDER_STRONG, width=2)
    return ty_end


def _draw_month_summary_box(draw, tx0, ty0, table_w, summary_rows, fonts):
    """Draw compact per-staff Monthly Summary table (`上班日數`, `休假／請假`, `本月總工時`); return bottom y."""
    title_h = 38
    th_h = 34
    r_h = 34
    two_col = len(summary_rows) > 8
    left_rows = summary_rows[: (len(summary_rows) + 1) // 2] if two_col else summary_rows
    right_rows = summary_rows[(len(summary_rows) + 1) // 2 :] if two_col else []
    n_display = max(1, len(left_rows))
    box_h = title_h + th_h + n_display * r_h + 6
    tx1 = tx0 + table_w
    ty_end = ty0 + box_h

    draw.rounded_rectangle([tx0, ty0, tx1, ty_end], radius=10, fill=_WHITE, outline=_BORDER_STRONG, width=2)
    draw.rectangle([tx0 + 2, ty0 + 2, tx1 - 2, ty0 + title_h], fill="#EFE4D2")
    draw.text((tx0 + 16, ty0 + 7), "全月工時及假期統計", font=fonts["shop"], fill=_INK)
    draw.line([tx0, ty0 + title_h, tx1, ty0 + title_h], fill=_BORDER_STRONG, width=2)

    def _render_half(hx0, hw, rows_sub):
        cols = [
            ("同事姓名", 0.34),
            ("類別", 0.11),
            ("上班日", 0.13),
            ("休假", 0.10),
            ("其他假", 0.13),
            ("本月總時數", 0.19),
        ]
        col_xs = [hx0]
        for _lbl, frac in cols[:-1]:
            col_xs.append(col_xs[-1] + int(hw * frac))
        col_xs.append(hx0 + hw)
        hy = ty0 + title_h
        draw.rectangle([hx0 + 1, hy + 1, hx0 + hw - 1, hy + th_h], fill=_TH_BG)
        for ci, (lbl, _f) in enumerate(cols):
            if ci > 0:
                draw.line([col_xs[ci], hy, col_xs[ci], ty_end - 2], fill=_BORDER, width=1)
            _draw_centered(draw, (col_xs[ci], hy, col_xs[ci + 1], hy + th_h), lbl, fonts["sum_th"], _INK)
        draw.line([hx0, hy + th_h, hx0 + hw, hy + th_h], fill=_BORDER_STRONG, width=1)

        for idx_r, r in enumerate(rows_sub):
            ry = hy + th_h + idx_r * r_h
            bg = "#FDFBF8" if idx_r % 2 == 0 else "#F7F3EC"
            draw.rectangle([hx0 + 1, ry + 1, hx0 + hw - 1, ry + r_h], fill=bg)
            other_off = r["al"] + r["sick"] + r["sh"] + r["other"]
            vals = [
                (r["name"], _INK, False),
                ("兼職" if r["is_pt"] else "全職", _MUTED, False),
                (f"{r['work_days']}日", "#18593B" if r["work_days"] else _MUTED, True),
                (f"{r['rest']}日" if r["rest"] else "—", "#8A4A08" if r["rest"] else _MUTED, False),
                (f"{other_off}日" if other_off else "—", "#1A4A8A" if other_off else _MUTED, False),
                (_fmt_hours(r["hours"]), "#5A3812" if r["hours"] > 0 else _MUTED, True),
            ]
            for ci, (vtxt, vcol, is_b) in enumerate(vals):
                vf = _fit_font(draw, vtxt, (col_xs[ci + 1] - col_xs[ci]) - 10, 17, min_size=12, bold=is_b)
                if ci == 0:
                    _vh = _text_size(draw, vtxt, vf)[1]
                    draw.text((col_xs[ci] + 10, ry + max(2, (r_h - _vh) // 2 - 1)), vtxt, font=vf, fill=vcol)
                else:
                    _draw_centered(draw, (col_xs[ci], ry, col_xs[ci + 1], ry + r_h), vtxt, vf, vcol)
            draw.line([hx0, ry + r_h, hx0 + hw, ry + r_h], fill=_BORDER, width=1)

    if two_col:
        mid_x = tx0 + table_w // 2
        _render_half(tx0 + 1, (table_w // 2) - 2, left_rows)
        draw.line([mid_x, ty0 + title_h, mid_x, ty_end - 2], fill=_BORDER_STRONG, width=2)
        _render_half(mid_x + 1, table_w - (table_w // 2) - 2, right_rows)
    else:
        _render_half(tx0 + 1, table_w - 2, left_rows)

    draw.rounded_rectangle([tx0, ty0, tx1, ty_end], radius=10, outline=_BORDER_STRONG, width=2)
    return ty_end


def _monthly_roster_fonts(row_h):
    cell_sz = 20 if row_h >= 60 else 18
    return {
        "title": _load_font(30, bold=True),
        "sub": _load_font(20),
        "small": _load_font(16),
        "shop": _load_font(20, bold=True),
        "th": _load_font(19, bold=True),
        "th_date": _load_font(16),
        "tag": _load_font(13),
        "cell_bold": _load_font(cell_sz, bold=True),
        "cell_sub": _load_font(14),
        "foot": _load_font(18, bold=True),
        "sum_th": _load_font(16, bold=True),
        "name_sz": 20 if row_h >= 60 else 18,
        "cell_sz": cell_sz,
        "sub_sz": 14,
    }


def _draw_month_header_and_legend(draw, pad, width, title, date_span, stamp, fonts):
    header_h = 74
    legend_h = 38
    hx0, hy0, hx1, hy1 = pad, pad, width - pad, pad + header_h
    draw.rounded_rectangle([hx0, hy0, hx1, hy1], radius=12, fill=_HEADER_BG, outline=_BORDER_STRONG, width=2)
    draw.text((hx0 + 20, hy0 + 14), title, font=fonts["title"], fill=_INK)
    sw_d, _ = _text_size(draw, date_span, fonts["sub"])
    sw_s, _ = _text_size(draw, stamp, fonts["small"])
    draw.text((hx1 - sw_d - 20, hy0 + 12), date_span, font=fonts["sub"], fill="#554B40")
    draw.text((hx1 - sw_s - 20, hy0 + 44), stamp, font=fonts["small"], fill=_MUTED)

    ly = hy1 + 6
    lx = pad + 2
    lx = _draw_pill(draw, lx, ly, "正常上班", fonts["small"], *_STYLE_WORK, pad_x=9, pad_y=2) + 8
    lx = _draw_pill(draw, lx, ly, "休假", fonts["small"], *_STYLE_REST, pad_x=9, pad_y=2) + 8
    lx = _draw_pill(draw, lx, ly, "年假 / 勞工假", fonts["small"], *_STYLE_AL, pad_x=9, pad_y=2) + 8
    lx = _draw_pill(draw, lx, ly, "病假", fonts["small"], *_STYLE_SICK, pad_x=9, pad_y=2) + 8
    _draw_pill(draw, lx, ly, "紅字 = 香港公眾假期", fonts["small"], _TH_HOLIDAY_BG, "#F2C6C6", _HOLIDAY_RED, pad_x=9, pad_y=2)
    return hy1 + legend_h + 6


def render_monthly_roster_image(year, month, shop_code, people, month_shifts, *, title_override="", updated_text=""):
    """Render a full-month multi-week roster poster (`PIL.Image`) for `shop_code`."""
    y, m = int(year), int(month)
    weeks = month_weeks(y, m)
    shop_people = _month_shop_people(y, m, shop_code, people, month_shifts, include_pt=True)
    summary_rows = summarize_month_roster(y, m, shop_code, people, month_shifts, include_pt=True)
    by_key = {
        (str(r.get("employee_no") or "").strip(), str(r.get("work_date") or "").strip()[:10]): r
        for r in (month_shifts or [])
    }

    title = title_override or f"{shop_label(shop_code) or shop_code} · {y}年{m}月 全月更表"
    last_day = calendar.monthrange(y, m)[1]
    date_span = f"{y}年{m}月1日 – {m}月{last_day}日（共 {len(weeks)} 週 · {len(shop_people)} 人）"
    stamp = updated_text or f"更新：{datetime.now():%m-%d %H:%M}"

    pad = 16
    name_col_w = 246
    day_col_w = 194
    hrs_col_w = 118
    table_w = name_col_w + day_col_w * 7 + hrs_col_w  # 1722px
    width = table_w + pad * 2  # 1754px (exact A4 width)
    row_h = 62 if len(shop_people) <= 14 else 54
    fonts = _monthly_roster_fonts(row_h)

    card_h = 40 + 54 + max(1, len(shop_people)) * row_h + 40
    two_col = len(summary_rows) > 8
    sum_rows_cnt = max(1, (len(summary_rows) + 1) // 2 if two_col else len(summary_rows))
    sum_h = 38 + 34 + sum_rows_cnt * 34 + 6
    gap = 16
    top_y = pad + 74 + 38 + 6
    total_h = top_y + len(weeks) * (card_h + gap) + sum_h + 36 + pad

    img = Image.new("RGB", (width, total_h), _BG)
    draw = ImageDraw.Draw(img)
    cur_y = _draw_month_header_and_legend(draw, pad, width, title, date_span, stamp, fonts)
    for w_idx, week in enumerate(weeks):
        cur_y = _draw_month_week_card(
            draw, pad, cur_y, table_w, name_col_w, day_col_w, hrs_col_w,
            w_idx, week, shop_code, shop_people, by_key, row_h, fonts,
        ) + gap
    cur_y = _draw_month_summary_box(draw, pad, cur_y, table_w, summary_rows, fonts)
    draw.text((pad + 2, cur_y + 10), "※ 全月更表由 GrainHR 自動生成並同步考勤系統；如有更動請通知主管。", font=fonts["small"], fill=_MUTED)
    return img


def render_monthly_roster_jpeg(year, month, shop_code, people, month_shifts, *, title_override="", updated_text=""):
    """Render full-month multi-week roster as high-res JPEG bytes."""
    img = render_monthly_roster_image(
        year, month, shop_code, people, month_shifts,
        title_override=title_override, updated_text=updated_text,
    )
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=92, optimize=True)
    return buf.getvalue()


def render_monthly_roster_pdf(year, month, shop_code, people, month_shifts, *, title_override="", updated_text=""):
    """Render print-ready paginated A4 Portrait PDF (`210mm x 297mm` per page) for the full month."""
    y, m = int(year), int(month)
    weeks = month_weeks(y, m)
    shop_people = _month_shop_people(y, m, shop_code, people, month_shifts, include_pt=True)
    summary_rows = summarize_month_roster(y, m, shop_code, people, month_shifts, include_pt=True)
    by_key = {
        (str(r.get("employee_no") or "").strip(), str(r.get("work_date") or "").strip()[:10]): r
        for r in (month_shifts or [])
    }

    base_title = title_override or f"{shop_label(shop_code) or shop_code} · {y}年{m}月 全月更表"
    last_day = calendar.monthrange(y, m)[1]
    date_span = f"{y}年{m}月1日 – {m}月{last_day}日（共 {len(weeks)} 週 · {len(shop_people)} 人）"
    stamp = updated_text or f"更新：{datetime.now():%m-%d %H:%M}"

    pad = 16
    name_col_w = 246
    day_col_w = 194
    hrs_col_w = 118
    table_w = name_col_w + day_col_w * 7 + hrs_col_w  # 1722px
    width = table_w + pad * 2  # 1754px
    page_h = 2480              # Exact A4 Portrait height @ 212.15 DPI
    row_h = 62 if len(shop_people) <= 14 else 52
    fonts = _monthly_roster_fonts(row_h)

    card_h = 40 + 54 + max(1, len(shop_people)) * row_h + 40
    two_col = len(summary_rows) > 8
    sum_rows_cnt = max(1, (len(summary_rows) + 1) // 2 if two_col else len(summary_rows))
    sum_h = 38 + 34 + sum_rows_cnt * 34 + 6
    gap = 16
    top_y = pad + 74 + 38 + 6
    usable_bottom = page_h - pad - 32

    # Dynamically pack week cards + final summary onto clean A4 pages (never clips!)
    page_plans = []
    cur_items = []
    cur_y = top_y
    for w_idx, week in enumerate(weeks):
        if cur_items and cur_y + card_h > usable_bottom:
            page_plans.append(cur_items)
            cur_items = []
            cur_y = top_y
        cur_items.append(("week", w_idx, week))
        cur_y += card_h + gap
    if cur_items and cur_y + sum_h > usable_bottom:
        page_plans.append(cur_items)
        page_plans.append([("summary", None, None)])
    else:
        cur_items.append(("summary", None, None))
        page_plans.append(cur_items)

    pages = []
    n_pages = len(page_plans)
    for p_idx, items in enumerate(page_plans):
        p_img = Image.new("RGB", (width, page_h), _BG)
        p_draw = ImageDraw.Draw(p_img)
        p_title = f"{base_title}（第 {p_idx + 1}/{n_pages} 頁）" if n_pages > 1 else base_title
        y_pos = _draw_month_header_and_legend(p_draw, pad, width, p_title, date_span, stamp, fonts)
        for kind, w_idx, week in items:
            if kind == "week":
                y_pos = _draw_month_week_card(
                    p_draw, pad, y_pos, table_w, name_col_w, day_col_w, hrs_col_w,
                    w_idx, week, shop_code, shop_people, by_key, row_h, fonts,
                ) + gap
            else:
                y_pos = _draw_month_summary_box(p_draw, pad, y_pos, table_w, summary_rows, fonts)
        p_draw.text(
            (pad + 2, page_h - pad - 22),
            f"※ 全月更表由 GrainHR 自動生成 · 第 {p_idx + 1} / {n_pages} 頁",
            font=fonts["small"],
            fill=_MUTED,
        )
        pages.append(p_img.convert("RGB"))

    a4_dpi = round(width / (210.0 / 25.4), 2)
    buf = BytesIO()
    pages[0].save(
        buf,
        format="PDF",
        resolution=a4_dpi,
        save_all=len(pages) > 1,
        append_images=pages[1:] if len(pages) > 1 else [],
    )
    return buf.getvalue()


def render_monthly_leave_calendar_image(
    year,
    month,
    shop_code,
    people,
    month_shifts,
    *,
    include_pt=False,
    title_override="",
    updated_text="",
):
    """Render a 1-page A4 Landscape visual Monthly Rest-Day Calendar (`2338 x 1654 px`) for HR.

    Shows every Mon-Sun day with HK Public Holidays in red, daily working headcount badge (`上班 X人`),
    color-coded off-day staff badges, and a compact bottom per-staff monthly leave summary table.
    """
    y, m = int(year), int(month)
    weeks = month_weeks(y, m)
    cal_people = _month_shop_people(y, m, shop_code, people, month_shifts, include_pt=include_pt)
    all_shop_people = _month_shop_people(y, m, shop_code, people, month_shifts, include_pt=True)
    summary_rows = summarize_month_roster(y, m, shop_code, people, month_shifts, include_pt=include_pt)
    by_key = {
        (str(r.get("employee_no") or "").strip(), str(r.get("work_date") or "").strip()[:10]): r
        for r in (month_shifts or [])
    }

    # Precompute daily working headcount (across shown scope, plus total when FT-only) & off-day badges
    cal_emp_map = {p["employee_no"]: p for p in cal_people}
    off_by_iso = {}
    work_cnt_by_iso = {}
    last_day = calendar.monthrange(y, m)[1]
    for day_num in range(1, last_day + 1):
        d = date(y, m, day_num)
        iso = d.isoformat()
        offs = []
        w_cnt = 0
        for p in all_shop_people:
            emp = p["employee_no"]
            leave_dt = _parse_iso_date(p.get("leave_date"))
            join_dt = _parse_iso_date(p.get("join_date"))
            if (leave_dt is not None and d > leave_dt) or (join_dt is not None and d < join_dt):
                continue
            srow = by_key.get((emp, iso))
            if not srow or not str(srow.get("shift_text") or "").strip():
                continue
            txt = str(srow["shift_text"]).strip()
            cat = _leave_category(txt)
            if cat:
                if emp in cal_emp_map and (p.get("home_shop") == shop_code or srow.get("shop_code") == shop_code):
                    offs.append((_calendar_short_name(p), cat))
            else:
                _st, _ml, _sl, is_w = _classify_cell(srow, shop_code, p.get("home_shop") or "")
                if is_w:
                    w_cnt += 1
        off_by_iso[iso] = offs
        work_cnt_by_iso[iso] = w_cnt

    # Exact A4 Landscape canvas (297mm x 210mm @ 200 DPI = 2338 x 1654 px)
    width = 2338
    height = 1654
    pad = 24
    usable_w = width - pad * 2  # 2290px

    scope_lbl = f"全職 + 兼職（{len(cal_people)} 人）" if include_pt else f"全職同事（{len(cal_people)} 人）"
    title = title_override or f"{shop_label(shop_code) or shop_code} · {y}年{m}月 全員休假月曆（交 HR）"
    stamp = updated_text or f"範圍：{scope_lbl} · 更新：{datetime.now():%m-%d %H:%M}"

    img = Image.new("RGB", (width, height), _BG)
    draw = ImageDraw.Draw(img)

    f_title = _load_font(32, bold=True)
    f_sub = _load_font(19)
    f_small = _load_font(16)
    f_wk = _load_font(20, bold=True)
    f_day = _load_font(24, bold=True)
    f_ph = _load_font(16, bold=True)
    f_hc = _load_font(15, bold=True)
    f_sum_title = _load_font(19, bold=True)
    f_sum_th = _load_font(16, bold=True)

    # 1. Header Banner
    header_h = 72
    hx0, hy0, hx1, hy1 = pad, pad, width - pad, pad + header_h
    draw.rounded_rectangle([hx0, hy0, hx1, hy1], radius=12, fill=_HEADER_BG, outline=_BORDER_STRONG, width=2)
    draw.text((hx0 + 20, hy0 + 16), title, font=f_title, fill=_INK)
    sw_s, _ = _text_size(draw, stamp, f_sub)
    draw.text((hx1 - sw_s - 20, hy0 + 24), stamp, font=f_sub, fill="#554B40")

    # 2. Color Legend Strip
    ly = hy1 + 8
    lx = pad + 2
    for label_txt, cat_key in (
        ("休假", "rest"),
        ("年假（·年）", "al"),
        ("病假（·病）", "sick"),
        ("勞工假（·勞）", "sh"),
        ("其他假（·假）", "other"),
    ):
        bg, bd, fg, _suf = _CAL_LEAVE_STYLES[cat_key]
        lx = _draw_pill(draw, lx, ly, label_txt, f_small, bg, bd, fg, pad_x=10, pad_y=3) + 10
    lx = _draw_pill(draw, lx, ly, "紅字 = 香港公眾假期", f_small, _TH_HOLIDAY_BG, "#F2C6C6", _HOLIDAY_RED, pad_x=10, pad_y=3) + 10
    _draw_pill(draw, lx, ly, "右上角 = 當日總上班人數", f_small, _STYLE_WORK[0], _STYLE_WORK[1], _STYLE_WORK[2], pad_x=10, pad_y=3)

    # 3. Compute exact geometry for Calendar Grid vs Bottom HR Summary Table
    two_col_sum = len(summary_rows) > 8
    n_sum_rows = max(1, (len(summary_rows) + 1) // 2 if two_col_sum else len(summary_rows))
    sum_row_h = 30 if n_sum_rows <= 7 else 26
    sum_hdr_h = 32
    sum_title_h = 34
    sum_h = sum_title_h + sum_hdr_h + n_sum_rows * sum_row_h + 6

    cal_top = ly + 38
    foot_note_h = 26
    sum_top = height - pad - foot_note_h - sum_h
    cal_bottom = sum_top - 14

    col_w = usable_w // 7
    grid_w = col_w * 7
    gx0 = pad + (usable_w - grid_w) // 2
    gx1 = gx0 + grid_w
    wk_hdr_h = 40
    n_weeks = max(4, len(weeks))
    cell_h = (cal_bottom - cal_top - wk_hdr_h) // n_weeks
    cal_actual_bottom = cal_top + wk_hdr_h + cell_h * n_weeks

    # 4. Draw Calendar Frame & Weekday Header
    draw.rounded_rectangle([gx0, cal_top, gx1, cal_actual_bottom], radius=12, fill=_WHITE, outline=_BORDER_STRONG, width=2)
    for i in range(7):
        cx0 = gx0 + i * col_w
        cx1 = cx0 + col_w
        bg = _TH_HOLIDAY_BG if i == 6 else (_TH_WKND_BG if i == 5 else _TH_BG)
        fg = _HOLIDAY_RED if i == 6 else ("#8A460B" if i == 5 else _INK)
        draw.rectangle([cx0 + (2 if i == 0 else 0), cal_top + 2, cx1 - (2 if i == 6 else 0), cal_top + wk_hdr_h], fill=bg)
        if i > 0:
            draw.line([cx0, cal_top, cx0, cal_actual_bottom], fill=_BORDER, width=1)
        _draw_centered(draw, (cx0, cal_top, cx1, cal_top + wk_hdr_h), _WEEKDAYS_ZH[i], f_wk, fg)
    draw.line([gx0, cal_top + wk_hdr_h, gx1, cal_top + wk_hdr_h], fill=_BORDER_STRONG, width=2)

    # 5. Draw Calendar Date Cells
    for w_idx, week in enumerate(weeks):
        ry0 = cal_top + wk_hdr_h + w_idx * cell_h
        ry1 = ry0 + cell_h
        if w_idx > 0:
            draw.line([gx0, ry0, gx1, ry0], fill=_BORDER, width=1)
        for d_idx, d in enumerate(week[:7]):
            cx0 = gx0 + d_idx * col_w
            cx1 = cx0 + col_w
            if d is None:
                draw.rectangle([cx0 + 1, ry0 + 1, cx1 - 1, ry1 - 1], fill="#F5F2EC")
                continue

            iso = d.isoformat()
            ph_lbl = _public_holiday_label(d)
            is_red = bool(ph_lbl) or d.weekday() == 6
            cell_bg = "#FFF9F9" if ph_lbl else ("#FFFDF8" if d.weekday() == 5 else _WHITE)
            draw.rectangle([cx0 + 1, ry0 + 1, cx1 - 1, ry1 - 1], fill=cell_bg)

            # Top row inside cell: day number (+ red PH label) on left, working headcount pill on right
            day_fg = _HOLIDAY_RED if is_red else ("#8A460B" if d.weekday() == 5 else _INK)
            day_str = f"{d.day}"
            draw.text((cx0 + 10, ry0 + 6), day_str, font=f_day, fill=day_fg)
            if ph_lbl:
                dw, _ = _text_size(draw, day_str, f_day)
                draw.text((cx0 + 16 + dw, ry0 + 12), ph_lbl, font=f_ph, fill=_HOLIDAY_RED)

            w_cnt = work_cnt_by_iso.get(iso, 0)
            hc_txt = f"上班 {w_cnt}人" if w_cnt > 0 else "未排班"
            hc_bg, hc_bd, hc_fg = _STYLE_WORK if w_cnt > 0 else ("#F4F1EC", "#DED8CE", _MUTED)
            hc_w, _ = _text_size(draw, hc_txt, f_hc)
            _draw_pill(draw, cx1 - hc_w - 22, ry0 + 7, hc_txt, f_hc, hc_bg, hc_bd, hc_fg, pad_x=7, pad_y=2)

            # Off-day staff badges wrapped cleanly inside the cell body
            offs = off_by_iso.get(iso, [])
            if offs:
                body_top = ry0 + 42
                body_bottom = ry1 - 8
                inner_x0 = cx0 + 10
                inner_x1 = cx1 - 12
                avail_h = max(30, body_bottom - body_top)
                pill_sz = 20 if (len(offs) <= 5 and avail_h >= 120) else (17 if len(offs) <= 8 else 14)
                f_pill = _load_font(pill_sz, bold=True)
                pad_px = 7 if pill_sz >= 17 else 5
                pad_py = 3 if pill_sz >= 17 else 2
                gap_x = 7
                gap_y = 6 if pill_sz >= 17 else 4

                px = inner_x0
                py = body_top
                row_step = _text_size(draw, "樣本名", f_pill)[1] + pad_py * 2 + gap_y
                for idx_o, (short_nm, cat) in enumerate(offs):
                    c_bg, c_bd, c_fg, suf = _CAL_LEAVE_STYLES.get(cat, _CAL_LEAVE_STYLES["other"])
                    b_txt = f"{short_nm}·{suf}" if suf else short_nm
                    bw, _bh = _text_size(draw, b_txt, f_pill)
                    pill_w = bw + pad_px * 2
                    if px > inner_x0 and px + pill_w > inner_x1:
                        px = inner_x0
                        py += row_step
                    if py + row_step - gap_y > body_bottom:
                        rem = len(offs) - idx_o
                        draw.text((inner_x0, body_bottom - 18), f"+{rem}人", font=f_small, fill=_MUTED)
                        break
                    px = _draw_pill(draw, px, py, b_txt, f_pill, c_bg, c_bd, c_fg, pad_x=pad_px, pad_y=pad_py) + gap_x
            else:
                if w_cnt > 0:
                    draw.text((cx0 + 12, ry0 + 46), "全員上班", font=f_small, fill="#A8B8AE")

    draw.rounded_rectangle([gx0, cal_top, gx1, cal_actual_bottom], radius=12, outline=_BORDER_STRONG, width=2)

    # 6. Bottom Compact HR Monthly Leave Summary Table
    sy0 = sum_top
    sy1 = sy0 + sum_h
    draw.rounded_rectangle([gx0, sy0, gx1, sy1], radius=10, fill=_WHITE, outline=_BORDER_STRONG, width=2)
    draw.rectangle([gx0 + 2, sy0 + 2, gx1 - 2, sy0 + sum_title_h], fill="#EFE4D2")
    draw.text((gx0 + 16, sy0 + 6), f"{y}年{m}月 全月假期統計表（HR 核對用）", font=f_sum_title, fill=_INK)
    draw.line([gx0, sy0 + sum_title_h, gx1, sy0 + sum_title_h], fill=_BORDER_STRONG, width=2)

    def _draw_cal_sum_table(tx0, tw, rows_sub):
        cols = [
            ("姓名", 0.25),
            ("類別", 0.09),
            ("休假", 0.09),
            ("年假", 0.09),
            ("病假", 0.09),
            ("勞工假", 0.10),
            ("其他", 0.08),
            ("合計假", 0.10),
            ("上班日", 0.11),
        ]
        cxs = [tx0]
        for _l, frac in cols[:-1]:
            cxs.append(cxs[-1] + int(tw * frac))
        cxs.append(tx0 + tw)
        hy = sy0 + sum_title_h
        draw.rectangle([tx0 + 1, hy + 1, tx0 + tw - 1, hy + sum_hdr_h], fill=_TH_BG)
        for ci, (lbl, _f) in enumerate(cols):
            if ci > 0:
                draw.line([cxs[ci], hy, cxs[ci], sy1 - 2], fill=_BORDER, width=1)
            _draw_centered(draw, (cxs[ci], hy, cxs[ci + 1], hy + sum_hdr_h), lbl, f_sum_th, _INK)
        draw.line([tx0, hy + sum_hdr_h, tx0 + tw, hy + sum_hdr_h], fill=_BORDER_STRONG, width=1)

        for idx_r, r in enumerate(rows_sub):
            ry = hy + sum_hdr_h + idx_r * sum_row_h
            bg = "#FDFBF8" if idx_r % 2 == 0 else "#F7F3EC"
            draw.rectangle([tx0 + 1, ry + 1, tx0 + tw - 1, ry + sum_row_h], fill=bg)
            vals = [
                (r["name"], _INK, False),
                ("兼職" if r["is_pt"] else "全職", _MUTED, False),
                (str(r["rest"]) if r["rest"] else "—", "#8A4A08" if r["rest"] else _MUTED, bool(r["rest"])),
                (str(r["al"]) if r["al"] else "—", "#165937" if r["al"] else _MUTED, bool(r["al"])),
                (str(r["sick"]) if r["sick"] else "—", "#B3261E" if r["sick"] else _MUTED, bool(r["sick"])),
                (str(r["sh"]) if r["sh"] else "—", "#1A4A8A" if r["sh"] else _MUTED, bool(r["sh"])),
                (str(r["other"]) if r["other"] else "—", "#4F4469" if r["other"] else _MUTED, bool(r["other"])),
                (f"{r['total_off']}日", "#5A3812" if r["total_off"] else _MUTED, True),
                (f"{r['work_days']}日", "#18593B" if r["work_days"] else _MUTED, True),
            ]
            base_sz = 16 if sum_row_h >= 29 else 14
            for ci, (vtxt, vcol, is_b) in enumerate(vals):
                vf = _fit_font(draw, vtxt, (cxs[ci + 1] - cxs[ci]) - 8, base_sz, min_size=11, bold=is_b)
                if ci == 0:
                    _vh = _text_size(draw, vtxt, vf)[1]
                    draw.text((cxs[ci] + 8, ry + max(1, (sum_row_h - _vh) // 2 - 1)), vtxt, font=vf, fill=vcol)
                else:
                    _draw_centered(draw, (cxs[ci], ry, cxs[ci + 1], ry + sum_row_h), vtxt, vf, vcol)
            draw.line([tx0, ry + sum_row_h, tx0 + tw, ry + sum_row_h], fill=_BORDER, width=1)

    if two_col_sum:
        mid_x = gx0 + grid_w // 2
        half_n = (len(summary_rows) + 1) // 2
        _draw_cal_sum_table(gx0 + 1, (grid_w // 2) - 2, summary_rows[:half_n])
        draw.line([mid_x, sy0 + sum_title_h, mid_x, sy1 - 2], fill=_BORDER_STRONG, width=2)
        _draw_cal_sum_table(mid_x + 1, grid_w - (grid_w // 2) - 2, summary_rows[half_n:])
    else:
        _draw_cal_sum_table(gx0 + 1, grid_w - 2, summary_rows)
    draw.rounded_rectangle([gx0, sy0, gx1, sy1], radius=10, outline=_BORDER_STRONG, width=2)

    draw.text(
        (gx0 + 2, sy1 + 6),
        "※ 本休假月曆由 GrainHR 自動彙整，只作更表及假期核對之用（不含薪金或補鐘等個人資料）。",
        font=f_small,
        fill=_MUTED,
    )
    return img


def render_monthly_leave_calendar_jpeg(
    year,
    month,
    shop_code,
    people,
    month_shifts,
    *,
    include_pt=False,
    title_override="",
    updated_text="",
):
    """Render 1-page HR Monthly Rest-Day Calendar as crisp JPEG bytes."""
    img = render_monthly_leave_calendar_image(
        year, month, shop_code, people, month_shifts,
        include_pt=include_pt, title_override=title_override, updated_text=updated_text,
    )
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=92, optimize=True)
    return buf.getvalue()


def render_monthly_leave_calendar_pdf(
    year,
    month,
    shop_code,
    people,
    month_shifts,
    *,
    include_pt=False,
    title_override="",
    updated_text="",
):
    """Render 1-page A4 Landscape PDF (`297mm x 210mm`) of the HR Monthly Rest-Day Calendar."""
    img = render_monthly_leave_calendar_image(
        year, month, shop_code, people, month_shifts,
        include_pt=include_pt, title_override=title_override, updated_text=updated_text,
    ).convert("RGB")
    # Exact DPI so PDF page width is literally 297mm (A4 Landscape: 297mm x 210mm)
    a4_land_dpi = round(img.size[0] / (297.0 / 25.4), 2)
    buf = BytesIO()
    img.save(buf, format="PDF", resolution=a4_land_dpi)
    return buf.getvalue()
