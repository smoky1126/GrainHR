"""One-page part-time salary slip PDF with daily time-in/time-out, hours, rate, MPF, and net pay."""

from io import BytesIO
from pathlib import Path
import re
import zipfile

from payroll.core.config import book_info
from payroll.documents.slip_model import (
    FONT,
    FOOTER,
    _company_name,
    _join_text,
    _logo_path,
    _money,
    _saved_pay_date,
)
from payroll.documents.slip_pdf import _autopay, _money_at, _split_pdf_pages, _text_at

_GREY = (95, 95, 95)
_MUTED_FILL = (244, 245, 247)
_HEADER_FILL = (236, 239, 244)
_BORDER = (180, 186, 196)
_ROW = 13.5


def _plain(value):
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text.lower() == "nan" else text


def _fmt_hours(value):
    number = float(value or 0)
    text = f"{number:.2f}".rstrip("0").rstrip(".")
    return text or "0"


def _staff_lookup(staff, employee_no):
    if staff is None or getattr(staff, "empty", True) or not employee_no:
        return {}
    if "employee_no" not in staff.columns:
        return {}
    hits = staff[staff["employee_no"].astype(str).str.strip() == str(employee_no).strip()]
    if hits.empty:
        return {}
    return hits.iloc[0].to_dict()


def pt_slip_file_name(row, info):
    """Clean, WhatsApp/Windows-safe filename for an individual PT salary slip."""
    ym = f"{int(info['year'])}{int(info['month']):02d}"
    emp = re.sub(r"[^A-Za-z0-9_-]", "", _plain(row.get("employee_no"))) or "PT"
    name = _plain(row.get("name_zh")) or _plain(row.get("name_en"))
    safe_name = re.sub(r'[\\/:*?"<>|]+', "", name).strip()
    if safe_name:
        return f"PT_Slip_{ym}_{emp}_{safe_name}.pdf"
    return f"PT_Slip_{ym}_{emp}.pdf"


def pt_slip_content(row, info, staff=None, reference="", pay_date=""):
    """Build structured content dict for one part-time salary slip."""
    bg_info = book_info(info, "bg") if isinstance(info, dict) and info.get("folder") else info
    person = _staff_lookup(staff, row.get("employee_no"))
    name_en = _plain(row.get("name_en")) or _plain(person.get("name_en"))
    name_zh = _plain(row.get("name_zh")) or _plain(person.get("name_zh"))
    display_name = " ".join(part for part in (name_en, name_zh) if part) or _plain(row.get("employee_no"))
    nickname = _plain(row.get("hint")) or _plain(person.get("roster_hint"))
    if nickname and nickname.lower() in display_name.lower():
        nickname = ""

    department = _plain(row.get("department")) or _plain(person.get("department")) or _plain(row.get("shop"))
    position = _plain(person.get("position")) or "Part-time 兼職"
    join_raw = row.get("join_date") or person.get("join_date")
    join_text = _join_text(join_raw) if join_raw else "—"

    year = int(info["year"])
    month = int(info["month"])
    month_days = int(info["days"])
    period = f"01/{month:02d}/{year} - {month_days:02d}/{month:02d}/{year}"

    days_map = row.get("days") or {}
    punches_map = row.get("day_punches") or {}
    all_days = sorted({int(d) for d in days_map if float(days_map[d] or 0) > 0} | {int(d) for d in punches_map})
    daily_rows = []
    for day in all_days:
        hrs = float(days_map.get(day, 0) or 0)
        punch = punches_map.get(day)
        ci = _plain(punch[0]) if isinstance(punch, (tuple, list)) and len(punch) >= 1 else ""
        co = _plain(punch[1]) if isinstance(punch, (tuple, list)) and len(punch) >= 2 else ""
        daily_rows.append({
            "date": f"{day:02d}/{month:02d}",
            "in": ci or "—",
            "out": co or "—",
            "hours": hrs,
        })

    resolved_pay_date = _plain(pay_date)
    if not resolved_pay_date and isinstance(bg_info, dict):
        try:
            resolved_pay_date = _saved_pay_date(bg_info)
        except Exception:
            resolved_pay_date = ""

    return {
        "company": _company_name(bg_info) if isinstance(bg_info, dict) else "Company",
        "logo": _logo_path(bg_info) if isinstance(bg_info, dict) else None,
        "employee_no": _plain(row.get("employee_no")),
        "name": display_name,
        "nickname": f"({nickname})" if nickname else "",
        "department": department or "—",
        "position": position,
        "join_date": join_text,
        "period": period,
        "daily_rows": daily_rows,
        "worked_days": sum(1 for item in daily_rows if item["hours"] > 0),
        "attendance_hours": float(row.get("hours") or 0),
        "extra_hours": float(row.get("extra_hours") or 0),
        "extra_amount": float(row.get("extra_amount") or 0),
        "extra_note": _plain(row.get("extra_note")),
        "total_hours": float(row.get("total_hours") or 0),
        "rate": float(row.get("rate") or 0),
        "subtotal": float(row.get("salary") or 0),
        "mpf_employee": float(row.get("employee_mpf") or 0),
        "mpf_employer": float(row.get("employer_mpf") or 0),
        "scheme": _plain(row.get("scheme")),
        "net": float(row.get("transfer") or 0),
        "pay_date": resolved_pay_date,
        "reference": _plain(reference),
    }


def _draw_pt_slip(pdf, content):
    left, right = 36, 559
    width = right - left
    mid = left + width / 2

    pdf.set_draw_color(0, 0, 0)
    pdf.set_text_color(0, 0, 0)
    pdf.set_line_width(0.6)

    # Header with company logo
    if content["logo"]:
        pdf.image(str(content["logo"]), x=right - 156, y=18, w=150)
        _text_at(pdf, left, 30, width - 160, 18, content["company"], 11, "C", bold=True)
    else:
        _text_at(pdf, left, 30, width, 18, content["company"], 11, "C", bold=True)

    y = 70
    _text_at(pdf, left, y, width, 16, "Part-Time Salary Slip 兼職薪酬單", 12, "C", bold=True)
    y += 24

    # Staff info box
    info_top = y
    pdf.set_draw_color(*_BORDER)
    info_rows = [
        ("Employee 員工:", f"{content['name']} {content['nickname']}".strip(), "Staff No. 員工編號:", content["employee_no"] or "—"),
        ("Department 部門:", content["department"], "Position 職位:", content["position"]),
        ("Join Date 入職日期:", content["join_date"], "Period 計薪周期:", content["period"]),
    ]
    for idx, (l_lbl, l_val, r_lbl, r_val) in enumerate(info_rows):
        row_y = info_top + idx * 16
        pdf.set_draw_color(0, 0, 0)
        _text_at(pdf, left + 6, row_y + 1, 86, 14, l_lbl, 8, "L", bold=True)
        _text_at(pdf, left + 92, row_y + 1, mid - left - 98, 14, l_val, 8, "L", fit=True)
        _text_at(pdf, mid + 6, row_y + 1, 86, 14, r_lbl, 8, "L", bold=True)
        _text_at(pdf, mid + 92, row_y + 1, right - mid - 98, 14, r_val, 8, "R", fit=True)
        if idx < len(info_rows) - 1:
            pdf.set_draw_color(*_BORDER)
            pdf.line(left, row_y + 16, right, row_y + 16)
    info_bottom = info_top + len(info_rows) * 16
    pdf.set_draw_color(0, 0, 0)
    pdf.rect(left, info_top, width, info_bottom - info_top)
    pdf.set_draw_color(*_BORDER)
    pdf.line(mid, info_top, mid, info_bottom)
    pdf.set_draw_color(0, 0, 0)
    y = info_bottom + 12

    # Attendance Details section (2-column side-by-side table so up to 31 days fit on 1 page)
    pdf.set_text_color(0, 0, 0)
    _text_at(pdf, left, y, width, 14, "Attendance & Hours Worked 打卡及工時明細", 9, "L", bold=True)
    y += 16

    daily = content["daily_rows"]
    half_w = width / 2
    # Split evenly between left and right columns (min 1 row if empty)
    left_count = max(1, (len(daily) + 1) // 2) if daily else 1
    left_items = daily[:left_count]
    right_items = daily[left_count:]
    n_rows = max(len(left_items), len(right_items), 1)
    row_h = _ROW if n_rows <= 16 else 12.2

    att_top = y
    # Header fill
    pdf.set_fill_color(*_HEADER_FILL)
    pdf.rect(left, att_top, width, 16, style="F")
    col_specs = [
        (4, 46, "Date 日期", "L"),
        (52, 62, "Time In 上班", "C"),
        (116, 66, "Time Out 下班", "C"),
        (184, half_w - 190, "Hours 工時", "R"),
    ]
    for base_x in (left, mid):
        for dx, cw, title, align in col_specs:
            _text_at(pdf, base_x + dx, att_top + 1, cw, 14, title, 7.5, align, bold=True)
    y = att_top + 16
    pdf.set_draw_color(0, 0, 0)
    pdf.line(left, y, right, y)

    if not daily:
        pdf.set_text_color(*_GREY)
        _text_at(pdf, left, y + 2, width, 14, "No daily punch records 沒有打卡紀錄", 8, "C")
        pdf.set_text_color(0, 0, 0)
        y += 18
    else:
        for i in range(n_rows):
            if i % 2 == 1:
                pdf.set_fill_color(*_MUTED_FILL)
                pdf.rect(left, y, width, row_h, style="F")
            for base_x, bucket in ((left, left_items), (mid, right_items)):
                if i >= len(bucket):
                    continue
                item = bucket[i]
                _text_at(pdf, base_x + 4, y + 0.5, 46, row_h - 1, item["date"], 7.5, "L")
                _text_at(pdf, base_x + 52, y + 0.5, 62, row_h - 1, item["in"], 7.5, "C")
                _text_at(pdf, base_x + 116, y + 0.5, 66, row_h - 1, item["out"], 7.5, "C")
                hrs_txt = f"{_fmt_hours(item['hours'])} hr" if item["hours"] > 0 else "0 hr"
                _text_at(pdf, base_x + 184, y + 0.5, half_w - 190, row_h - 1, hrs_txt, 7.5, "R")
            y += row_h
            if i < n_rows - 1:
                pdf.set_draw_color(*_BORDER)
                pdf.line(left, y, right, y)

    # Attendance summary strip
    pdf.set_draw_color(0, 0, 0)
    pdf.line(left, y, right, y)
    pdf.set_fill_color(*_HEADER_FILL)
    pdf.rect(left, y, width, 16, style="F")
    summary_left = f"Worked Days 上班日數: {content['worked_days']} day(s)   ·   Attendance Hours 打卡工時: {_fmt_hours(content['attendance_hours'])} hr"
    _text_at(pdf, left + 6, y + 1, width - 170, 14, summary_left, 7.8, "L", fit=True)
    _text_at(
        pdf, right - 166, y + 1, 160, 14,
        f"Total Hours 總工時: {_fmt_hours(content['total_hours'])} hr", 8, "R", bold=True,
    )
    y += 16

    if abs(content["extra_hours"]) > 0.001:
        pdf.line(left, y, right, y)
        sign = "+" if content["extra_hours"] > 0 else ""
        note_part = f" ({content['extra_note']})" if content["extra_note"] else ""
        _text_at(
            pdf, left + 6, y + 1, width - 12, 14,
            f"Adjustment 工時調整: {sign}{_fmt_hours(content['extra_hours'])} hr{note_part}", 7.8, "L", fit=True,
        )
        y += 16

    pdf.set_draw_color(0, 0, 0)
    pdf.rect(left, att_top, width, y - att_top)
    # Center divider across header & rows (not through summary strip)
    summary_strip_top = y - (32 if abs(content["extra_hours"]) > 0.001 else 16)
    pdf.line(mid, att_top, mid, summary_strip_top)
    y += 14

    # Salary Calculation & MPF Summary box
    _text_at(pdf, left, y, width, 14, "Salary Calculation 薪金計算", 9, "L", bold=True)
    y += 16

    calc_top = y
    rate_str = f"HKD$ {_money(content['rate'])} / hr"
    hours_pay = round(content["total_hours"] * content["rate"], 2)
    extra_amt = float(content.get("extra_amount") or 0)
    calc_rows = [
        ("Hourly Wage 時薪", rate_str, "", None),
        ("Total Hours Worked 計薪總工時", f"{_fmt_hours(content['total_hours'])} hr", "", None),
    ]
    if abs(extra_amt) > 0.001:
        calc_rows.append((
            f"Wages 工時薪金 ({_fmt_hours(content['total_hours'])} hr × ${_money(content['rate'])})",
            "",
            "",
            hours_pay,
        ))
        calc_rows.append((
            "Adjustment 額外金額",
            "",
            "+" if extra_amt > 0 else "-",
            abs(extra_amt),
        ))
        calc_rows.append(("Gross Salary 小計", "", "", content["subtotal"]))
    else:
        calc_rows.append((
            f"Gross Salary 小計 ({_fmt_hours(content['total_hours'])} hr × ${_money(content['rate'])})",
            "",
            "",
            content["subtotal"],
        ))
    show_mpf = content["mpf_employee"] > 0 or content["mpf_employer"] > 0
    if show_mpf:
        ee_rate = "5%" if content["mpf_employee"] > 0 else "Exempt (<$7,100)"
        calc_rows.append(("Employee MPF 強積金僱員供款", ee_rate, "-", content["mpf_employee"]))
        calc_rows.append(("Employer MPF 強積金僱主供款 (Employer Paid)", "5%", "+", content["mpf_employer"]))

    for label, mid_text, sign, amount in calc_rows:
        pdf.set_draw_color(0, 0, 0)
        _text_at(pdf, left + 6, y + 1, mid - left - 12, 15, label, 8.2, "L", fit=True)
        if amount is not None:
            if mid_text:
                _text_at(pdf, mid, y + 1, 130, 15, mid_text, 8.2, "C", fit=True)
            _money_at(pdf, right, y + 1, sign, amount, size=8.2, height=15)
        elif mid_text:
            _text_at(pdf, right - 166, y + 1, 160, 15, mid_text, 8.2, "R", fit=True)
        y += 17
        pdf.set_draw_color(*_BORDER)
        pdf.line(left, y, right, y)

    # Net Pay total row
    pdf.set_draw_color(0, 0, 0)
    pdf.line(left, y, right, y)
    pdf.set_fill_color(*_HEADER_FILL)
    pdf.rect(left, y, width, 24, style="F")
    _text_at(pdf, left + 6, y + 2, mid - left, 20, "Net Pay 實發薪金", 11, "L", bold=True)
    _money_at(pdf, right, y + 2, "", content["net"], size=11, bold=True, height=20)
    y += 24
    pdf.rect(left, calc_top, width, y - calc_top)

    # Autopay line
    y = _autopay(pdf, left, y + 8, right, content["pay_date"], content["reference"])

    # Remarks box (prints even when extra_hours == 0, e.g. backpay/reimbursement notes)
    if content["extra_note"]:
        y += 6
        rem_top = y
        pdf.set_draw_color(0, 0, 0)
        _text_at(pdf, left + 6, y + 2, width - 12, 12, "Remarks 備註", 8, "L", bold=True)
        y += 15
        pdf.set_font("slip", size=8)
        pdf.set_xy(left + 6, y)
        pdf.multi_cell(width - 12, 11, content["extra_note"])
        y = pdf.get_y() + 4
        pdf.set_draw_color(*_BORDER)
        pdf.rect(left, rem_top, width, y - rem_top)
        pdf.set_draw_color(0, 0, 0)

    # Footer
    pdf.set_text_color(*_GREY)
    _text_at(pdf, left, min(max(y + 18, 790), 808), width, 12, FOOTER, 7, "C")
    pdf.set_text_color(0, 0, 0)


def render_pt_slip_pdf(row, info, staff=None, reference="", pay_date=""):
    """Render one part-time employee's salary slip as PDF bytes."""
    from fpdf import FPDF

    pdf = FPDF(format="A4", unit="pt")
    pdf.set_auto_page_break(False)
    pdf.add_page()
    pdf.add_font("slip", "", str(FONT))
    _draw_pt_slip(pdf, pt_slip_content(row, info, staff=staff, reference=reference, pay_date=pay_date))
    return bytes(pdf.output())


def pt_slips_zip(rows, info, staff=None, reference="", pay_date=""):
    """Bundle individual part-time PDF salary slips into a fast single-pass ZIP."""
    from fpdf import FPDF

    payable = [r for r in (rows or []) if float(r.get("salary") or 0) > 0 and str(r.get("pay_this") or "Y") != "N"]
    if not payable:
        raise SystemExit("沒有需要出糧的兼職同事。")
    pdf = FPDF(format="A4", unit="pt")
    pdf.set_auto_page_break(False)
    pdf.add_font("slip", "", str(FONT))
    for row in payable:
        pdf.add_page()
        _draw_pt_slip(pdf, pt_slip_content(row, info, staff=staff, reference=reference, pay_date=pay_date))
    pages = _split_pdf_pages(bytes(pdf.output()))
    buf = BytesIO()
    used = set()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as bundle:
        for idx, row in enumerate(payable):
            fname = pt_slip_file_name(row, info)
            if fname in used:
                fname = fname[:-4] + f"_{idx + 1}.pdf"
            used.add(fname)
            page_bytes = pages[idx] if len(pages) == len(payable) else render_pt_slip_pdf(
                row, info, staff=staff, reference=reference, pay_date=pay_date,
            )
            bundle.writestr(fname, page_bytes)
    return buf.getvalue()


def write_pt_slips_zip(path, rows, info, staff=None, reference="", pay_date=""):
    """Save the PT slips ZIP atomically to disk."""
    import os

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    data = pt_slips_zip(rows, info, staff=staff, reference=reference, pay_date=pay_date)
    temp = target.with_name(target.stem + "._new.zip")
    temp.write_bytes(data)
    os.replace(temp, target)
    return target
