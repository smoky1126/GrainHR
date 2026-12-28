"""High-resolution, staff-friendly weekly roster JPEG renderer for WhatsApp sharing."""

from datetime import datetime
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from payroll.core.holidays import GENERAL, STATUTORY
from payroll.core.settings import shop_label
from payroll.documents.slip_model import FONT as BUNDLED_CJK_FONT
from payroll.roster.store import is_leave_text, parse_shift_legs, shift_hours, shift_ot_delta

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


def _cell_hours_for_row(row, focus_shop, home_shop):
    """Scheduled working hours displayed on this row's cell (matching `_classify_cell` 1-to-1).

    - Home staff rows (and all-shops overview rows) count the staff member's full shift hours
      (including mid-day splits and loan-out shifts shown on their row).
    - Visiting staff rows count only the hours worked at `focus_shop` (e.g. second leg of an arriving split).
    """
    if not row or not str(row.get("shift_text") or "").strip():
        return 0.0
    txt = str(row["shift_text"]).strip()
    if is_leave_text(txt):
        return 0.0
    shop = row.get("shop_code") or home_shop
    split_shop = row.get("split_shop") or ""
    split_end = row.get("split_end") or ""

    if not focus_shop or home_shop == focus_shop:
        return shift_hours(txt, split_end)

    # Visiting staff row at `focus_shop` — sum hours of all legs worked at `focus_shop`
    legs = parse_shift_legs(row)
    if legs:
        tot = 0.0
        for l_shop, l_start, l_end in legs:
            if l_shop == focus_shop and l_start and l_end:
                tot += shift_hours(f"{l_start}-{l_end}")
        return round(tot, 2)
    return 0.0


def _fmt_hours(hours):
    h = round(float(hours or 0.0), 1)
    if h <= 0:
        return "0h"
    return f"{int(h)}h" if h == int(h) else f"{h:g}h"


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
                row_hours += _cell_hours_for_row(srow, focus_shop, home)
                c_bg, c_bd, c_fg = style

                m = 5
                draw.rounded_rectangle([cx0 + m, ry0 + m, cx1 - m, ry1 - m], radius=9, fill=c_bg, outline=c_bd, width=2)
                all_lines = [main_line] + [ln for ln in str(sub_line or "").split("\n") if ln]
                if len(all_lines) >= 3:
                    inner_top = ry0 + m + 3
                    inner_h = (ry1 - m - 3) - inner_top
                    slot_h = inner_h / len(all_lines)
                    for li, ltxt in enumerate(all_lines):
                        lf = _fit_font(draw, ltxt, day_col_w - 14, 17, min_size=12)
                        _draw_centered(draw, (cx0 + m, inner_top + li * slot_h, cx1 - m, inner_top + (li + 1) * slot_h), ltxt, lf, c_fg)
                elif len(all_lines) == 2:
                    is_multi_leg = style == _STYLE_SPLIT or (style == _STYLE_LOAN_OUT and "-" in all_lines[0] and "-" in all_lines[1])
                    top_sz = 19 if is_multi_leg else 22
                    bot_sz = 19 if is_multi_leg else 17
                    f_top = _fit_font(draw, all_lines[0], day_col_w - 14, top_sz, min_size=13, bold=is_leave_text(all_lines[0]))
                    f_bot = _fit_font(draw, all_lines[1], day_col_w - 14, bot_sz, min_size=12)
                    mid_y = (ry0 + ry1) / 2
                    _draw_centered(draw, (cx0 + m, ry0 + m + 2, cx1 - m, mid_y + 1), all_lines[0], f_top, c_fg)
                    _draw_centered(draw, (cx0 + m, mid_y - 1, cx1 - m, ry1 - m - 2), all_lines[1], f_bot, c_fg)
                else:
                    main_font = _fit_font(draw, main_line, day_col_w - 16, 22, min_size=14, bold=is_leave_text(main_line))
                    _draw_centered(draw, (cx0 + m, ry0 + m, cx1 - m, ry1 - m), main_line, main_font, c_fg)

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
        rules_by_shop=None,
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
                r_hrs += _cell_hours_for_row(srow, sc, p["home_shop"])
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
                    all_lines = [main_line] + [ln for ln in str(sub_line or "").split("\n") if ln]
                    if len(all_lines) >= 3:
                        inner_top = ry0 + m + 1
                        inner_h = (ry1 - m - 1) - inner_top
                        slot_h = inner_h / len(all_lines)
                        leg_sz = min(sub_sz, max(12, int(slot_h * 0.78)))
                        for li, ltxt in enumerate(all_lines):
                            lf = _fit_font(draw, ltxt, day_col_w - 12, leg_sz, min_size=10)
                            _draw_centered(draw, (cx0 + m, inner_top + li * slot_h, cx1 - m, inner_top + (li + 1) * slot_h), ltxt, lf, c_fg)
                    elif len(all_lines) == 2:
                        is_multi_leg = style == _STYLE_SPLIT or (style == _STYLE_LOAN_OUT and "-" in all_lines[0] and "-" in all_lines[1])
                        top_sz = max(13, cell_sz - 2) if is_multi_leg else cell_sz
                        bot_sz = max(13, cell_sz - 2) if is_multi_leg else sub_sz
                        f_top = _fit_font(draw, all_lines[0], day_col_w - 12, top_sz, min_size=11, bold=is_leave_text(all_lines[0]))
                        f_bot = _fit_font(draw, all_lines[1], day_col_w - 12, bot_sz, min_size=11)
                        mid_y = (ry0 + ry1) / 2
                        _draw_centered(draw, (cx0 + m, ry0 + m, cx1 - m, mid_y + 1), all_lines[0], f_top, c_fg)
                        _draw_centered(draw, (cx0 + m, mid_y - 1, cx1 - m, ry1 - m), all_lines[1], f_bot, c_fg)
                    else:
                        main_font = _fit_font(draw, main_line, day_col_w - 14, cell_sz, min_size=13, bold=is_leave_text(main_line))
                        _draw_centered(draw, (cx0 + m, ry0 + m, cx1 - m, ry1 - m), main_line, main_font, c_fg)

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
