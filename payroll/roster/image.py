"""High-resolution, staff-friendly weekly roster JPEG renderer for WhatsApp sharing."""

from datetime import datetime
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from payroll.core.settings import shop_label
from payroll.documents.slip_model import FONT as BUNDLED_CJK_FONT
from payroll.roster.store import is_leave_text

_WEEKDAYS_ZH = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")

# Warm, high-contrast bakery palette designed for mobile WhatsApp readability
_BG = "#FAF7F2"
_WHITE = "#FFFFFF"
_HEADER_BG = "#F3E9DA"
_TH_BG = "#F6F1E8"
_TH_WKND_BG = "#FCEAD7"
_FOOT_BG = "#F6F1E8"
_BORDER = "#DED6C8"
_BORDER_STRONG = "#C9BEA9"
_INK = "#2B2520"
_MUTED = "#6F665D"

# Cell semantic fills: (bg, border, text_color)
_STYLE_WORK = ("#EDF7F1", "#BFE0CC", "#184E35")
_STYLE_LOAN_OUT = ("#FFF3E3", "#E9B97A", "#8F4A0E")
_STYLE_LOAN_IN = ("#EBF3FD", "#ADC9EC", "#1A4A8A")
_STYLE_SPLIT = ("#FFF4E6", "#E5B472", "#8A460B")
_STYLE_REST = ("#F3F0EB", "#DFD9CE", "#6E655C")
_STYLE_AL = ("#E6F5F4", "#B2DCD9", "#145F59")
_STYLE_SICK = ("#FEF6DE", "#EBD087", "#8A5E0F")
_STYLE_UNPAID = ("#FDEEEE", "#EAB5B5", "#A82C2C")
_STYLE_EMPTY = ("#FFFFFF", "#ECE6DC", "#BDB5AA")


def _short_shop(code):
    lbl = shop_label(code) or code
    for suffix in ("零售", "生產"):
        if lbl.endswith(suffix) and len(lbl) > len(suffix):
            return lbl[: -len(suffix)]
    return lbl


def _load_font(size):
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


def _text_size(draw, text, font, stroke_width=0):
    box = draw.textbbox((0, 0), str(text), font=font, stroke_width=stroke_width)
    return box[2] - box[0], box[3] - box[1]


def _draw_centered(draw, box, text, font, fill, *, stroke_width=0):
    x0, y0, x1, y1 = box
    w, h = _text_size(draw, text, font, stroke_width=stroke_width)
    x = x0 + (x1 - x0 - w) / 2
    y = y0 + (y1 - y0 - h) / 2 - 2
    draw.text((x, y), str(text), font=font, fill=fill, stroke_width=stroke_width, stroke_fill=fill)


def _draw_pill(draw, x, y, text, font, bg, border, fg, *, pad_x=12, pad_y=5, stroke_width=0):
    w, h = _text_size(draw, text, font, stroke_width=stroke_width)
    x1 = x + w + pad_x * 2
    y1 = y + h + pad_y * 2
    draw.rounded_rectangle([x, y, x1, y1], radius=10, fill=bg, outline=border, width=2)
    draw.text((x + pad_x, y + pad_y - 2), str(text), font=font, fill=fg, stroke_width=stroke_width, stroke_fill=fg)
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
            return _STYLE_WORK, pretty_time, row.get("note") or "", True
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

    f_title = _load_font(36)
    f_sub = _load_font(22)
    f_small = _load_font(17)
    f_th = _load_font(21)
    f_th_date = _load_font(18)
    f_name = _load_font(24)
    f_tag = _load_font(15)
    f_cell = _load_font(21)
    f_cell_sub = _load_font(15)
    f_foot = _load_font(21)

    # 1. Header Banner
    hx0, hy0, hx1, hy1 = pad, pad, width - pad, pad + header_h
    draw.rounded_rectangle([hx0, hy0, hx1, hy1], radius=18, fill=_HEADER_BG, outline=_BORDER_STRONG, width=2)
    draw.text((hx0 + 28, hy0 + 20), title, font=f_title, fill=_INK, stroke_width=1, stroke_fill=_INK)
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
    _draw_pill(draw, lx, ly, "年假 / 病假", f_small, *_STYLE_AL)

    # 3. Table Frame
    tx0 = pad
    ty0 = hy1 + legend_h
    tx1 = tx0 + table_w
    ty_foot = ty0 + th_h + body_rows * row_h
    ty_end = ty_foot + foot_h
    draw.rounded_rectangle([tx0, ty0, tx1, ty_end], radius=14, fill=_WHITE, outline=_BORDER_STRONG, width=2)

    # Table Header Row
    draw.rectangle([tx0 + 2, ty0 + 2, tx0 + name_col_w, ty0 + th_h], fill=_TH_BG)
    _draw_centered(draw, (tx0, ty0, tx0 + name_col_w, ty0 + th_h), "同事姓名", f_th, _INK, stroke_width=1)
    for i, d in enumerate(valid_dates[:7]):
        cx0 = tx0 + name_col_w + i * day_col_w
        cx1 = cx0 + day_col_w
        bg = _TH_WKND_BG if i >= 5 else _TH_BG
        draw.rectangle([cx0, ty0 + 2, cx1 - 2, ty0 + th_h], fill=bg)
        draw.line([cx0, ty0, cx0, ty_end], fill=_BORDER, width=1)
        _draw_centered(draw, (cx0, ty0 + 8, cx1, ty0 + 40), _WEEKDAYS_ZH[i], f_th, "#8A460B" if i >= 5 else _INK, stroke_width=1)
        _draw_centered(draw, (cx0, ty0 + 40, cx1, ty0 + th_h - 6), f"{d.month}/{d.day}", f_th_date, _MUTED)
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

            name_text = person.get("display_name") or person.get("roster_name") or emp
            if len(name_text) > 13:
                name_text = name_text[:12] + "…"
            if tags:
                draw.text((tx0 + 18, ry0 + 16), name_text, font=f_name, fill=_INK, stroke_width=1, stroke_fill=_INK)
                tag_str = " · ".join(tags)
                _draw_pill(draw, tx0 + 18, ry0 + 50, tag_str, f_tag, "#EFEAE1", "#DCD4C7", "#5B5248", pad_x=8, pad_y=2)
            else:
                draw.text((tx0 + 18, ry0 + 28), name_text, font=f_name, fill=_INK, stroke_width=1, stroke_fill=_INK)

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
                if sub_line:
                    if len(sub_line) > 13:
                        sub_line = sub_line[:12] + "…"
                    _draw_centered(draw, (cx0 + m, ry0 + 12, cx1 - m, ry0 + 48), main_line, f_cell, c_fg, stroke_width=1)
                    _draw_centered(draw, (cx0 + m, ry0 + 46, cx1 - m, ry1 - 10), sub_line, f_cell_sub, c_fg)
                else:
                    sw_flag = 1 if main_line != "—" else 0
                    _draw_centered(draw, (cx0 + m, ry0 + m, cx1 - m, ry1 - m), main_line, f_cell, c_fg, stroke_width=sw_flag)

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

    buf = BytesIO()
    img.save(buf, format="JPEG", quality=92, optimize=True)
    return buf.getvalue()
