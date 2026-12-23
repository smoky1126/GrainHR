"""High-resolution, staff-friendly weekly roster JPEG renderer for WhatsApp sharing."""

from datetime import datetime
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from payroll.core.holidays import GENERAL, STATUTORY
from payroll.core.settings import shop_label
from payroll.documents.slip_model import FONT as BUNDLED_CJK_FONT
from payroll.roster.store import is_leave_text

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


def _short_display_name(person, all_people=None):
    """Short, easy-to-read roster nickname (e.g. 'Sherry', 'Eudora', 'Annie', '劉海洋') instead of full legal name."""
    import re

    def _raw_nick(p):
        hint = str(p.get("roster_hint") or "").strip()
        zh = str(p.get("name_zh") or "").strip()
        if hint:
            # Handle slash forms like "婷/Yuki" or "熙/Jeremy"
            if "/" in hint:
                parts = [x.strip() for x in hint.split("/") if x.strip()]
                eng = next((x for x in parts if x.isascii() and len(x) >= 2), "")
                return eng or parts[-1]
            # Handle mixed Chinese + English like "彭燕 Annie" or "甄丹丹 Olivia"
            m_en = re.search(r"([A-Za-z][A-Za-z\-]{1,14})$", hint)
            if m_en and any(ord(ch) > 127 for ch in hint):
                return m_en.group(1)
            return hint
        return zh or str(p.get("name_en") or p.get("roster_name") or p.get("employee_no") or "").strip()

    nick = _raw_nick(person)
    if all_people:
        # If two staff in the same poster share the same short nickname (e.g. two Kellys), keep surname + nickname
        dups = sum(1 for other in all_people if other.get("employee_no") != person.get("employee_no") and _raw_nick(other).lower() == nick.lower())
        if dups > 0:
            zh = str(person.get("name_zh") or "").strip()
            if zh and zh != nick:
                return f"{zh[0]}·{nick}"
    return nick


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
    split_end = row.get("split_end") or ""
    pretty_time = txt.replace("-", " - ")

    if focus_shop:
        if shop == focus_shop:
            is_visitor = bool(home_shop and home_shop != focus_shop)
            if split_shop:
                sub = f"下午轉 {_short_shop(split_shop)}-{split_end}" if split_end else f"下午轉 {_short_shop(split_shop)}"
                return _STYLE_SPLIT, pretty_time, sub, True
            if is_visitor:
                return _STYLE_LOAN_IN, pretty_time, f"支援（原{_short_shop(home_shop)}）", True
            return _STYLE_WORK, pretty_time, _visible_note(row), True
        if split_shop == focus_shop:
            parts = txt.split("-")
            start_2 = parts[1].strip() if len(parts) > 1 else ""
            span = f"{start_2} - {split_end}" if (start_2 and split_end) else (split_end or pretty_time)
            return _STYLE_SPLIT, span, f"半日由{_short_shop(shop)}轉來", True
        if home_shop == focus_shop:
            return _STYLE_LOAN_OUT, f"去 {_short_shop(shop)}", pretty_time, False
        return _STYLE_EMPTY, "—", "", False

    # All-shops overview mode
    s_name = _short_shop(shop)
    is_loan = bool(home_shop and shop and shop != home_shop)
    if split_shop:
        return _STYLE_SPLIT, f"{s_name} {txt}", f"→ {_short_shop(split_shop)}-{split_end}", True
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
):
    """Build a crisp, mobile-readable PIL Image weekly roster poster for staff WhatsApp groups."""
    valid_dates = [d for d in week_dates if d is not None]
    if not valid_dates:
        raise ValueError("沒有有效的日期可匯出。")

    title = title_override or (f"{shop_label(focus_shop) or focus_shop} · 每週更表" if focus_shop else "每週更表總覽")
    date_span = f"{valid_dates[0].year}年{valid_dates[0].month}月{valid_dates[0].day}日（一）至 {valid_dates[-1].month}月{valid_dates[-1].day}日（日）"
    stamp = updated_text or f"更新時間：{datetime.now():%Y-%m-%d %H:%M}"

    # Layout dimensions (1640px wide -> super sharp on iPhone & Android WhatsApp)
    pad = 36
    name_col_w = 264
    day_col_w = 186
    table_w = name_col_w + day_col_w * 7
    width = table_w + pad * 2

    header_h = 122
    legend_h = 54
    th_h = 74
    row_h = 86
    foot_h = 62
    bottom_h = 54

    display_people = list(people)
    body_rows = max(1, len(display_people))
    height = pad + header_h + legend_h + th_h + body_rows * row_h + foot_h + bottom_h + pad

    img = Image.new("RGB", (width, height), _BG)
    draw = ImageDraw.Draw(img)

    f_title = _load_font(34, bold=True)
    f_sub = _load_font(22)
    f_small = _load_font(17)
    f_th = _load_font(21, bold=True)
    f_th_date = _load_font(18)
    f_name = _load_font(24)
    f_tag = _load_font(15)
    f_cell = _load_font(21)
    f_cell_bold = _load_font(21, bold=True)
    f_cell_sub = _load_font(15)
    f_foot = _load_font(21, bold=True)

    # 1. Header Banner
    hx0, hy0, hx1, hy1 = pad, pad, width - pad, pad + header_h
    draw.rounded_rectangle([hx0, hy0, hx1, hy1], radius=18, fill=_HEADER_BG, outline=_BORDER_STRONG, width=2)
    draw.text((hx0 + 28, hy0 + 20), title, font=f_title, fill=_INK)
    draw.text((hx0 + 28, hy0 + 74), date_span, font=f_sub, fill="#554B40")
    sw, _sh = _text_size(draw, stamp, f_small)
    draw.text((hx1 - sw - 26, hy0 + 78), stamp, font=f_small, fill=_MUTED)

    # 2. Color Legend Strip
    ly = hy1 + 14
    lx = pad + 4
    lx = _draw_pill(draw, lx, ly, "正常上班", f_small, *_STYLE_WORK) + 12
    lx = _draw_pill(draw, lx, ly, "他店支援", f_small, *_STYLE_LOAN_IN) + 12
    lx = _draw_pill(draw, lx, ly, "調去他店 / 半日轉店", f_small, *_STYLE_LOAN_OUT) + 12
    lx = _draw_pill(draw, lx, ly, "休假", f_small, *_STYLE_REST) + 12
    _draw_pill(draw, lx, ly, "年假 / 勞工假", f_small, *_STYLE_AL)

    # 3. Table Frame
    tx0 = pad
    ty0 = hy1 + legend_h
    tx1 = tx0 + table_w
    ty_foot = ty0 + th_h + body_rows * row_h
    ty_end = ty_foot + foot_h
    draw.rounded_rectangle([tx0, ty0, tx1, ty_end], radius=14, fill=_WHITE, outline=_BORDER_STRONG, width=2)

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
        _draw_centered(draw, (cx0, ty0 + 8, cx1, ty0 + 40), _WEEKDAYS_ZH[d.weekday()], f_th, wd_fg)
        _draw_centered(draw, (cx0, ty0 + 40, cx1, ty0 + th_h - 6), date_txt, f_th_date, date_fg)
    draw.line([tx0, ty0 + th_h, tx1, ty0 + th_h], fill=_BORDER_STRONG, width=2)

    # Index shifts
    by_key = {(r["employee_no"], r["work_date"]): r for r in shifts}
    day_counts = [0] * 7

    # 4. Staff Rows
    if not display_people:
        _draw_centered(draw, (tx0, ty0 + th_h, tx1, ty_foot), "本週暫未有排班紀錄", f_sub, _MUTED)
    else:
        for r_idx, person in enumerate(display_people):
            ry0 = ty0 + th_h + r_idx * row_h
            ry1 = ry0 + row_h
            emp = person["employee_no"]
            home = person["home_shop"]

            # Alternating subtle tint on name column
            name_bg = "#FDFBF8" if r_idx % 2 == 0 else "#F8F4ED"
            draw.rectangle([tx0 + 1, ry0, tx0 + name_col_w, ry1], fill=name_bg)

            # Name + small role/origin tag
            tags = []
            if person.get("is_pt"):
                tags.append("兼職")
            if focus_shop and home and home != focus_shop:
                tags.append(f"支援·原{_short_shop(home)}")
            elif not focus_shop and home:
                tags.append(_short_shop(home))

            name_text = _short_display_name(person, display_people)
            if len(name_text) > 13:
                name_text = name_text[:12] + "…"
            if tags:
                draw.text((tx0 + 18, ry0 + 16), name_text, font=f_name, fill=_INK)
                tag_str = " · ".join(tags)
                _draw_pill(draw, tx0 + 18, ry0 + 50, tag_str, f_tag, "#EFEAE1", "#DCD4C7", "#5B5248", pad_x=8, pad_y=2)
            else:
                draw.text((tx0 + 18, ry0 + 28), name_text, font=f_name, fill=_INK)

            # 7 Day Cells
            for i, d in enumerate(valid_dates[:7]):
                cx0 = tx0 + name_col_w + i * day_col_w
                cx1 = cx0 + day_col_w
                srow = by_key.get((emp, d.isoformat()))
                style, main_line, sub_line, is_working = _classify_cell(srow, focus_shop, home)
                if is_working:
                    day_counts[i] += 1
                c_bg, c_bd, c_fg = style

                # Inset soft-rounded cell pill for ultra-clean readability
                m = 6
                draw.rounded_rectangle([cx0 + m, ry0 + m, cx1 - m, ry1 - m], radius=10, fill=c_bg, outline=c_bd, width=2)
                main_font = f_cell_bold if is_leave_text(main_line) else f_cell
                if sub_line:
                    if len(sub_line) > 13:
                        sub_line = sub_line[:12] + "…"
                    _draw_centered(draw, (cx0 + m, ry0 + 12, cx1 - m, ry0 + 48), main_line, main_font, c_fg)
                    _draw_centered(draw, (cx0 + m, ry0 + 46, cx1 - m, ry1 - 10), sub_line, f_cell_sub, c_fg)
                else:
                    _draw_centered(draw, (cx0 + m, ry0 + m, cx1 - m, ry1 - m), main_line, main_font, c_fg)

            draw.line([tx0, ry1, tx1, ry1], fill=_BORDER, width=1)

    # 5. Daily Headcount Footer Row
    draw.rectangle([tx0 + 2, ty_foot, tx1 - 2, ty_end - 2], fill=_FOOT_BG)
    draw.line([tx0, ty_foot, tx1, ty_foot], fill=_BORDER_STRONG, width=2)
    foot_lbl = "當日上班人數"
    _draw_centered(draw, (tx0, ty_foot, tx0 + name_col_w, ty_end), foot_lbl, f_foot, _INK, stroke_width=1)
    for i in range(7):
        cx0 = tx0 + name_col_w + i * day_col_w
        cx1 = cx0 + day_col_w
        draw.line([cx0, ty_foot, cx0, ty_end], fill=_BORDER, width=1)
        cnt = day_counts[i]
        col = "#18593B" if cnt >= 2 else ("#9A5610" if cnt == 1 else "#A82C2C")
        _draw_centered(draw, (cx0, ty_foot, cx1, ty_end), f"{cnt} 人", f_foot, col, stroke_width=1)

    # Redraw crisp outer frame over corner fills
    draw.rounded_rectangle([tx0, ty0, tx1, ty_end], radius=14, outline=_BORDER_STRONG, width=2)

    # 6. Friendly Staff Notice Footer
    note_txt = "※ 請各位同事核對上班分店及時間；如有疑問或需要調更，請盡快通知主管。"
    draw.text((pad + 4, ty_end + 18), note_txt, font=f_small, fill=_MUTED)
    return img


def render_roster_week_jpeg(
    people,
    week_dates,
    shifts,
    *,
    focus_shop=None,
    title_override="",
    updated_text="",
):
    """Render a crisp, mobile-readable JPEG weekly roster poster for staff WhatsApp groups."""
    img = _render_roster_week_image(
        people,
        week_dates,
        shifts,
        focus_shop=focus_shop,
        title_override=title_override,
        updated_text=updated_text,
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
):
    """Render ONE combined high-res poster showing ALL selected shops grouped neatly for Mom/manager review."""
    valid_dates = [d for d in week_dates if d is not None]
    if not valid_dates:
        raise ValueError("沒有有效的日期可匯出。")

    codes = [c for c in shop_codes if c]
    if not codes:
        return _render_roster_week_image(people, valid_dates, shifts, focus_shop=None, title_override=title_override, updated_text=updated_text)

    title = title_override or f"零售全 {len(codes)} 店 · 每週更表總覽（審閱版）"
    date_span = f"{valid_dates[0].year}年{valid_dates[0].month}月{valid_dates[0].day}日（一）至 {valid_dates[-1].month}月{valid_dates[-1].day}日（日）"
    stamp = updated_text or f"更新時間：{datetime.now():%Y-%m-%d %H:%M}"

    by_key = {(r["employee_no"], r["work_date"]): r for r in shifts}
    sections = []
    for sc in codes:
        sp = _shop_roster_people(people, shifts, sc)
        sections.append((sc, sp))

    notes_clean = [str(x).strip() for x in (summary_notes or []) if str(x).strip()][:10]

    pad = 36
    name_col_w = 264
    day_col_w = 186
    table_w = name_col_w + day_col_w * 7
    width = table_w + pad * 2

    header_h = 116
    legend_h = 52
    th_h = 70
    shop_hdr_h = 52
    row_h = 78
    section_gap = 18
    notes_h = (52 + len(notes_clean) * 28 + 20) if notes_clean else 0
    bottom_h = 46

    total_sections_h = sum(shop_hdr_h + max(1, len(sp)) * row_h + section_gap for _sc, sp in sections)
    height = pad + header_h + legend_h + th_h + total_sections_h + notes_h + bottom_h + pad

    img = Image.new("RGB", (width, height), _BG)
    draw = ImageDraw.Draw(img)

    f_title = _load_font(34, bold=True)
    f_sub = _load_font(21)
    f_small = _load_font(17)
    f_th = _load_font(20, bold=True)
    f_th_date = _load_font(17)
    f_shop = _load_font(22, bold=True)
    f_name = _load_font(23)
    f_tag = _load_font(14)
    f_cell = _load_font(20)
    f_cell_bold = _load_font(20, bold=True)
    f_cell_sub = _load_font(14)

    # 1. Header Banner
    hx0, hy0, hx1, hy1 = pad, pad, width - pad, pad + header_h
    draw.rounded_rectangle([hx0, hy0, hx1, hy1], radius=18, fill=_HEADER_BG, outline=_BORDER_STRONG, width=2)
    draw.text((hx0 + 26, hy0 + 18), title, font=f_title, fill=_INK)
    draw.text((hx0 + 26, hy0 + 70), date_span, font=f_sub, fill="#554B40")
    sw, _sh = _text_size(draw, stamp, f_small)
    draw.text((hx1 - sw - 26, hy0 + 74), stamp, font=f_small, fill=_MUTED)

    # 2. Color Legend Strip
    ly = hy1 + 12
    lx = pad + 4
    lx = _draw_pill(draw, lx, ly, "正常上班", f_small, *_STYLE_WORK) + 12
    lx = _draw_pill(draw, lx, ly, "他店支援", f_small, *_STYLE_LOAN_IN) + 12
    lx = _draw_pill(draw, lx, ly, "調去他店 / 半日轉店", f_small, *_STYLE_LOAN_OUT) + 12
    lx = _draw_pill(draw, lx, ly, "休假", f_small, *_STYLE_REST) + 12
    _draw_pill(draw, lx, ly, "年假 / 勞工假", f_small, *_STYLE_AL)

    # 3. Shared Weekday Header Bar
    tx0 = pad
    ty = hy1 + legend_h
    tx1 = tx0 + table_w
    draw.rounded_rectangle([tx0, ty, tx1, ty + th_h], radius=12, fill=_TH_BG, outline=_BORDER_STRONG, width=2)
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
        draw.rectangle([cx0 + 1, ty + 2, cx1 - 2, ty + th_h - 2], fill=bg)
        draw.line([cx0, ty, cx0, ty + th_h], fill=_BORDER, width=1)
        _draw_centered(draw, (cx0, ty + 6, cx1, ty + 38), _WEEKDAYS_ZH[d.weekday()], f_th, wd_fg)
        _draw_centered(draw, (cx0, ty + 38, cx1, ty + th_h - 4), date_txt, f_th_date, date_fg)
    draw.rounded_rectangle([tx0, ty, tx1, ty + th_h], radius=12, outline=_BORDER_STRONG, width=2)
    ty += th_h + 10

    # 4. Per-shop stacked cards
    for sc, sp in sections:
        rows_cnt = max(1, len(sp))
        sec_h = shop_hdr_h + rows_cnt * row_h
        sy0, sy1 = ty, ty + sec_h
        draw.rounded_rectangle([tx0, sy0, tx1, sy1], radius=12, fill=_WHITE, outline=_BORDER_STRONG, width=2)

        # Compute daily headcount for this shop first so we display it right on the shop header bar!
        shop_counts = [0] * 7
        for p in sp:
            for i, d in enumerate(valid_dates[:7]):
                srow = by_key.get((p["employee_no"], d.isoformat()))
                _, _, _, is_w = _classify_cell(srow, sc, p["home_shop"])
                if is_w:
                    shop_counts[i] += 1

        # Shop Header Bar
        draw.rectangle([tx0 + 2, sy0 + 2, tx1 - 2, sy0 + shop_hdr_h], fill="#EFE4D2")
        s_title = f"{shop_label(sc) or sc}"
        draw.text((tx0 + 18, sy0 + 12), s_title, font=f_shop, fill=_INK)
        for i in range(7):
            cx0 = tx0 + name_col_w + i * day_col_w
            cx1 = cx0 + day_col_w
            draw.line([cx0, sy0, cx0, sy1], fill=_BORDER, width=1)
            cnt = shop_counts[i]
            col = "#18593B" if cnt >= 2 else ("#9A5610" if cnt == 1 else "#A82C2C")
            _draw_centered(draw, (cx0, sy0, cx1, sy0 + shop_hdr_h), f"{cnt} 人", f_th, col)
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
                    tags.append(f"支援·原{_short_shop(home)}")
                name_text = _short_display_name(person, people)
                if len(name_text) > 13:
                    name_text = name_text[:12] + "…"
                if tags:
                    draw.text((tx0 + 16, ry0 + 12), name_text, font=f_name, fill=_INK)
                    _draw_pill(draw, tx0 + 16, ry0 + 44, " · ".join(tags), f_tag, "#EFEAE1", "#DCD4C7", "#5B5248", pad_x=7, pad_y=2)
                else:
                    draw.text((tx0 + 16, ry0 + 24), name_text, font=f_name, fill=_INK)

                for i, d in enumerate(valid_dates[:7]):
                    cx0 = tx0 + name_col_w + i * day_col_w
                    cx1 = cx0 + day_col_w
                    srow = by_key.get((emp, d.isoformat()))
                    style, main_line, sub_line, _is_w = _classify_cell(srow, sc, home)
                    c_bg, c_bd, c_fg = style
                    m = 5
                    draw.rounded_rectangle([cx0 + m, ry0 + m, cx1 - m, ry1 - m], radius=9, fill=c_bg, outline=c_bd, width=2)
                    main_font = f_cell_bold if is_leave_text(main_line) else f_cell
                    if sub_line:
                        if len(sub_line) > 13:
                            sub_line = sub_line[:12] + "…"
                        _draw_centered(draw, (cx0 + m, ry0 + 9, cx1 - m, ry0 + 42), main_line, main_font, c_fg)
                        _draw_centered(draw, (cx0 + m, ry0 + 42, cx1 - m, ry1 - 8), sub_line, f_cell_sub, c_fg)
                    else:
                        _draw_centered(draw, (cx0 + m, ry0 + m, cx1 - m, ry1 - m), main_line, main_font, c_fg)
                draw.line([tx0, ry1, tx1, ry1], fill=_BORDER, width=1)

        draw.rounded_rectangle([tx0, sy0, tx1, sy1], radius=12, outline=_BORDER_STRONG, width=2)
        ty = sy1 + section_gap

    # 5. Optional Cross-Shop / Manager Summary Box
    if notes_clean:
        ny0, ny1 = ty, ty + notes_h - 10
        draw.rounded_rectangle([tx0, ny0, tx1, ny1], radius=12, fill="#FBF5EA", outline=_BORDER_STRONG, width=2)
        draw.text((tx0 + 20, ny0 + 14), "本週跨店支援及重點備註（管理層審閱）", font=f_th, fill="#6A3E10")
        for idx_n, line in enumerate(notes_clean):
            draw.text((tx0 + 24, ny0 + 48 + idx_n * 28), f"• {line}", font=f_small, fill=_INK)
        ty = ny1 + 14

    draw.text((pad + 4, ty + 4), "※ 管理層總覽版：此表包含全部所選分店及跨店支援，方便主管一頁核對；發給員工時建議按各分店獨立圖片發送。", font=f_small, fill=_MUTED)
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
):
    """Render ONE single crisp A4-proportioned PDF page containing ALL selected stores for instant review & printing."""
    overview = _render_all_shops_overview_image(
        people,
        week_dates,
        shifts,
        shop_codes,
        title_override=title_override,
        summary_notes=summary_notes,
        updated_text=updated_text,
    ).convert("RGB")
    buf = BytesIO()
    overview.save(buf, format="PDF", resolution=150.0)
    return buf.getvalue()
