"""One-page salary slip as a PDF, with the company logo at the top."""

import re
from pathlib import Path

from payroll.documents.slip_model import (
    FONT,
    FOOTER,
    _company_from_text as _company_from_text,
    _days,
    _money,
    _saved_pay_date as _saved_pay_date,
    _slip_order,
    _text,
    allowance_rows as allowance_rows,
    blank_rest_note as blank_rest_note,
    bonus_breakdown as bonus_breakdown,
    deduction_sequence as deduction_sequence,
    month_file_name as month_file_name,
    rest_taken_blank as rest_taken_blank,
    slip_content as slip_content,
    slip_file_name as slip_file_name,
)


def _document(row, info=None):
    from fpdf import FPDF

    pdf = FPDF(format="A4", unit="pt")
    pdf.set_auto_page_break(False)
    pdf.add_page()
    pdf.add_font("slip", "", str(FONT))
    _draw(pdf, slip_content(row, info))
    return pdf


def render_office_pdf(row, info=None):
    """The slip as PDF bytes, for a download button."""
    return bytes(_document(row, info).output())


def write_office_pdf(path, row, info=None):
    """Write one salary slip. The file is a PDF, not a spreadsheet."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    _document(row, info).output(str(target))
    return target


def month_rows(info, draft):
    """People on this month's slips, each with the transaction numbers and pay date to print.
    Anyone already paid early (pay_this False) has had their slip and is left out."""
    from payroll.documents.slip_model import _company_name
    from payroll.staff.staff import read_batch, read_refs

    rows = draft[draft["pay_this"].astype(bool)] if "pay_this" in draft.columns else draft
    salary_ref, allowance_ref = read_refs(info)
    booked = dict(info)
    booked["pay_date_override"] = _saved_pay_date(info)
    try:
        booked["batch_override"] = read_batch(info)
    except (OSError, KeyError, TypeError, ValueError):
        booked["batch_override"] = None
    booked["company_override"] = _company_name(info)
    shown = []
    for _, row in rows.iterrows():
        if not _text(row, "staff_id"):
            continue
        row = row.copy()
        row["salary_reference"] = _text(row, "salary_reference") or salary_ref
        row["allowance_reference"] = _text(row, "allowance_reference") or allowance_ref
        shown.append(row)
    shown.sort(key=_slip_order)
    for number, row in enumerate(shown, start=1):
        row["slip_seq"] = number
    return booked, shown


_OBJ_HDR = re.compile(rb"(\d+)\s+0\s+obj\r?\n")
_REF_RE = re.compile(rb"\b(\d+)\s+0\s+R\b")
_LEN_RE = re.compile(rb"/Length\s+(\d+)\b")


def _parse_pdf_objects(raw):
    """Parse indirect objects from an fpdf2 PDF, skipping binary streams by /Length."""
    objs = {}
    pos = 0
    total = len(raw)
    while pos < total:
        match = _OBJ_HDR.search(raw, pos)
        if not match:
            break
        num = int(match.group(1))
        body_start = match.end()
        end_idx = raw.find(b"endobj", body_start)
        if end_idx == -1:
            break
        stream_idx = raw.find(b"stream", body_start, end_idx)
        if stream_idx != -1:
            data_start = stream_idx + 6
            if raw[data_start:data_start + 2] == b"\r\n":
                data_start += 2
            elif raw[data_start:data_start + 1] == b"\n":
                data_start += 1
            length_m = _LEN_RE.search(raw[body_start:stream_idx])
            if length_m:
                endstream_idx = raw.find(b"endstream", data_start + int(length_m.group(1)))
            else:
                endstream_idx = raw.find(b"endstream", data_start)
            if endstream_idx == -1:
                break
            end_idx = raw.find(b"endobj", endstream_idx)
            if end_idx == -1:
                break
        objs[num] = raw[body_start:end_idx].rstrip(b"\r\n")
        pos = end_idx + 6
    return objs


def _refs_in(body):
    stream_idx = body.find(b"stream")
    head = body[:stream_idx] if stream_idx != -1 else body
    return [int(item) for item in _REF_RE.findall(head)]


def _rewrite_refs(body, mapping):
    stream_idx = body.find(b"stream")
    head = body[:stream_idx] if stream_idx != -1 else body
    tail = body[stream_idx:] if stream_idx != -1 else b""
    new_head = _REF_RE.sub(lambda m: f"{mapping[int(m.group(1))]} 0 R".encode(), head)
    return new_head + tail


def _split_pdf_pages(raw):
    """Split a multi-page fpdf2 PDF into standalone single-page PDFs in milliseconds."""
    objs = _parse_pdf_objects(raw)
    catalog_id = next((k for k, v in objs.items() if b"/Type /Catalog" in v), None)
    pages_id = next((k for k, v in objs.items() if b"/Type /Pages" in v), None)
    if catalog_id is None or pages_id is None:
        return []
    trailer_pos = raw.rfind(b"trailer")
    info_m = re.search(rb"/Info\s+(\d+)\s+0\s+R", raw[trailer_pos:]) if trailer_pos != -1 else None
    info_id = int(info_m.group(1)) if info_m else None
    kids_m = re.search(rb"/Kids\s*\[([^\]]+)\]", objs[pages_id])
    if not kids_m:
        return []
    page_ids = [int(item) for item in _REF_RE.findall(kids_m.group(1))]
    header = raw[:raw.find(b"\n") + 1]
    out_pages = []
    for pid in page_ids:
        custom = dict(objs)
        custom[pages_id] = re.sub(
            rb"/Count\s+\d+",
            b"/Count 1",
            re.sub(rb"/Kids\s*\[[^\]]+\]", f"/Kids [{pid} 0 R]".encode(), objs[pages_id]),
        )
        custom[catalog_id] = re.sub(
            rb"/OpenAction\s*\[[^\]]+\]",
            f"/OpenAction [{pid} 0 R /FitH null]".encode(),
            objs[catalog_id],
        )
        keep = set()
        queue = [catalog_id, pages_id, pid] + ([info_id] if info_id else [])
        while queue:
            cur = queue.pop()
            if cur in keep or cur not in custom:
                continue
            keep.add(cur)
            for ref in _refs_in(custom[cur]):
                if ref not in keep:
                    queue.append(ref)
        ordered = sorted(keep)
        mapping = {old: idx + 1 for idx, old in enumerate(ordered)}
        parts = [header, b"%\xe2\xe3\xcf\xd3\n"]
        offsets = [0]
        cur_len = sum(len(chunk) for chunk in parts)
        for old in ordered:
            offsets.append(cur_len)
            chunk = f"{mapping[old]} 0 obj\n".encode() + _rewrite_refs(custom[old], mapping) + b"\nendobj\n"
            parts.append(chunk)
            cur_len += len(chunk)
        xref_pos = cur_len
        xref = [f"xref\n0 {len(ordered) + 1}\n0000000000 65535 f \n".encode()]
        for off in offsets[1:]:
            xref.append(f"{off:010d} 00000 n \n".encode())
        parts.extend(xref)
        info_part = f" /Info {mapping[info_id]} 0 R" if info_id and info_id in mapping else ""
        trailer = (
            f"trailer\n<< /Size {len(ordered) + 1} /Root {mapping[catalog_id]} 0 R{info_part} >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode()
        parts.append(trailer)
        out_pages.append(b"".join(parts))
    return out_pages


def _combined_month_pdf_bytes(booked, rows):
    from fpdf import FPDF

    pdf = FPDF(format="A4", unit="pt")
    pdf.set_auto_page_break(False)
    pdf.add_font("slip", "", str(FONT))
    for row in rows:
        pdf.add_page()
        _draw(pdf, slip_content(row, booked))
    return bytes(pdf.output())


def write_month_pdf(path, draft, info):
    """Every slip in this payroll, one page each, in the same layout as an early payment."""
    booked, rows = month_rows(info, draft)
    if not rows:
        raise SystemExit("這份糧單沒有要出糧的同事。")
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(_combined_month_pdf_bytes(booked, rows))
    return target


def write_person_pdf(info, draft, staff_id):
    """One person's slip from this month's payroll, saved in 個別.

    draft is the whole payroll, so the slip number matches the month's slips.
    """
    booked, rows = month_rows(info, draft)
    rows = [row for row in rows if _text(row, "staff_id") == str(staff_id)]
    if not rows:
        raise SystemExit(f"找不到 {staff_id}，或已提前出糧。")
    row = rows[0]
    return write_office_pdf(info["output"] / "個別" / slip_file_name(row, booked), row, booked)


def month_zip(info, draft, prebuilt=None, source_pdf=None):
    """Every slip in this payroll as its own PDF, in one zip file.

    Splits the combined PDF (already on disk or built in one single font pass)
    into standalone single-page PDFs so 37+ slips zip in ~50 ms instead of minutes.
    """
    import io
    import zipfile

    booked, rows = prebuilt if prebuilt is not None else month_rows(info, draft)
    if not rows:
        raise SystemExit("這份糧單沒有要出糧的同事。")
    pages = []
    if source_pdf is not None:
        src = Path(source_pdf)
        if src.is_file():
            try:
                pages = _split_pdf_pages(src.read_bytes())
            except Exception:
                pages = []
    if len(pages) != len(rows):
        pages = _split_pdf_pages(_combined_month_pdf_bytes(booked, rows))
    buffer = io.BytesIO()
    used = set()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as bundle:
        for index, row in enumerate(rows):
            name = slip_file_name(row, booked)
            if name in used:
                name = name[:-4] + f"_{_text(row, 'staff_id')}.pdf"
            used.add(name)
            page_bytes = pages[index] if len(pages) == len(rows) else bytes(_document(row, booked).output())
            bundle.writestr(name, page_bytes)
    return buffer.getvalue()


def write_month_zip(path, draft, info, prebuilt=None, source_pdf=None):
    """Build and atomically save the individual-slips zip on disk."""
    import os

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    data = month_zip(info, draft, prebuilt=prebuilt, source_pdf=source_pdf)
    temp = target.with_name(target.stem + "._new.zip")
    temp.write_bytes(data)
    os.replace(temp, target)
    return target


_GREY = (90, 90, 90)
_ROW = 14
_LABEL = 112


def _draw(pdf, content):
    """Every box splits at the same middle line, and money sits in fixed columns, like the old slips."""
    left, right = 36, 559
    width = right - left
    mid = left + width / 2
    pdf.set_line_width(0.6)
    if content["logo"]:
        pdf.image(str(content["logo"]), x=right - 156, y=18, w=150)
        _text_at(pdf, left, 30, right - left - 160, 18, content["company"], 11, "C")
    else:
        _text_at(pdf, left, 30, width, 18, content["company"], 11, "C")
    y = 72
    y = _pair(pdf, left, y, "Employee 員工:", content["name"], content["nickname"])
    if content.get("employee_no"):
        y = _pair(pdf, left, y, "員工編號 Staff No.:", content["employee_no"], "")
    y = _pair(pdf, left, y, "Department 部門:", content["department"], "")
    y += 4
    _text_at(pdf, left, y, width, 16, "Salary Slip 薪酬單", 12, "C", bold=True)
    y += 22
    y = _info_row(pdf, left, mid, right, y, "Position 職位:", content["position"],
                  "Confidential File No.:", content["file_no"])
    y = _info_row(pdf, left, mid, right, y, "Join Date 入職日期:", content["join_date"],
                  "Payment Period 計薪周期:", content["period"])
    y = _leave_grid(pdf, left, mid, right, y + 4, content)
    y = _pay_box(pdf, left, y + 12, right, mid, content)
    y = _totals(pdf, left, y + 6, right, mid, content)
    y = _autopay(pdf, left, y + 3, right, content["pay_date"], content["salary_reference"])
    if allowance_rows(content):
        y = _allowance_box(pdf, left, y + 8, right, mid, content)
        if content["allowance_reference"]:
            y = _autopay(pdf, left, y + 3, right, content["pay_date"], content["allowance_reference"])
    if content.get("bonus_lines"):
        y = _bonus_box(pdf, left, y + 8, right, mid, content["bonus_lines"])
    y = _detail_box(pdf, left, y + 10, right, content)
    pdf.set_text_color(0, 0, 0)
    _text_at(pdf, left, min(y + 14, 806), width, 12, FOOTER, 7, "C")


def _day_text(days, dates=""):
    text = f"{_days(days)} Day(s)"
    if dates:
        return f"{dates}   {text}"
    return text


def _count(dates):
    text = str(dates or "").strip()
    if not text or text in {"無", "nan"}:
        return 0
    total = 0.0
    for part in re.split(r"[、,，]", text):
        part = part.strip()
        if not part:
            continue
        total += 0.5 if re.search(r"\((?:AM|PM)\)", part, re.I) else 1.0
    return int(total) if total == int(total) else total


def _pair(pdf, left, y, label, value, extra):
    _text_at(pdf, left, y, _LABEL, 13, label, 8, "L")
    _text_at(pdf, left + _LABEL, y, 260, 13, value, 8, "L", fit=True)
    if extra:
        _text_at(pdf, left + _LABEL + 266, y, 100, 13, extra, 8, "L")
    return y + 14


def _info_row(pdf, left, mid, right, y, left_label, left_value, right_label, right_value):
    _text_at(pdf, left, y, _LABEL, 13, left_label, 8, "L")
    _text_at(pdf, left + _LABEL, y, mid - left - _LABEL - 6, 13, left_value, 8, "L", fit=True)
    _text_at(pdf, mid + 5, y, 110, 13, right_label, 8, "L")
    _text_at(pdf, mid + 115, y, right - mid - 120, 13, right_value, 8, "R", fit=True)
    return y + 14


def _cell(pdf, x, y, width, label, value):
    """A label on the left of the cell and its day count on the right."""
    _text_at(pdf, x + 5, y, width - 72, _ROW, label, 8, "L", fit=True)
    _text_at(pdf, x + width - 68, y, 63, _ROW, value, 8, "R")


def _day_numbers(text):
    """3/11、4/11 becomes 3, 4. The leave table only lists days of this month."""
    shown = re.sub(r"(\d{1,2})/\d{1,2}", r"\1", str(text or ""))
    return re.sub(r"\s*[、,，]\s*", ", ", shown)


def _leave_grid(pdf, left, mid, right, y, content):
    taken = _day_numbers(content.get("rest_taken"))
    holidays = _day_numbers(content.get("holiday_dates")) or "無"
    annual = _day_numbers(content.get("annual_dates"))
    sick = _day_numbers(content.get("sick_dates"))
    unpaid = _day_numbers(content.get("unpaid_dates"))
    birthday = _day_numbers(content.get("birthday_dates"))
    title = content.get("holiday_title") or "法定假期 Statutory holiday"
    unused_rest = content.get("unused_rest") or 0
    rows_left = [
        ("上月剩餘例假 Remaining Rest Day:", _day_text(content.get("opening_rest") or 0)),
        ("本月例假 Rest Day:", _day_text(content.get("rest_month") or 0)),
        (f"已放 Taken Rest Day: {taken}" if taken else "已放 Taken Rest Day:", _day_text(_count(taken))),
        ("未使用例假 Unused Rest Day:", _day_text(unused_rest)),
        (f"{title}: {holidays}", _day_text(_count(holidays))),
    ]
    if content.get("owner"):
        rows_left = [("", "")] * 5
    elif content.get("office"):
        rows_left = [rows_left[-1]] + [("", "")] * 4
    unused = content["unused_days"]
    rows_right = [
        (content["unused_label"], unused if isinstance(unused, str) else _day_text(unused)),
        (f"Annual Leave 年假: {annual}" if annual else "Annual Leave 年假:", _day_text(content["annual_taken"])),
        (f"Sick Leave 病假: {sick}" if sick else "Sick Leave 病假:", _day_text(content["sick_days"])),
        (f"NPL 無薪假: {unpaid}" if unpaid else "NPL 無薪假:", _day_text(content["unpaid_days"])),
        (f"Birthday Leave 生日假: {birthday}" if birthday else "Birthday Leave 生日假:", _day_text(content["birthday_days"])),
    ]
    top = y
    for (label_l, value_l), (label_r, value_r) in zip(rows_left, rows_right):
        _cell(pdf, left, y, mid - left, label_l, value_l)
        _cell(pdf, mid, y, right - mid, label_r, value_r)
        y += _ROW
    pdf.rect(left, top, right - left, y - top)
    pdf.line(mid, top, mid, y)
    return y


def _money_at(pdf, x_end, y, sign, amount, size=8, bold=False, height=12):
    """HKD$ and the amount in the same two columns everywhere on the slip."""
    _text_at(pdf, x_end - 118, y, 40, height, f"{sign}HKD$", size, "R", bold=bold)
    _text_at(pdf, x_end - 76, y, 72, height, "" if amount is None else _money(amount), size, "R", bold=bold)


def _note(pdf, x, y, width, text):
    pdf.set_text_color(*_GREY)
    pdf.set_xy(x, y)
    pdf.set_font("slip", size=7)
    pdf.multi_cell(width, 9, text)
    pdf.set_text_color(0, 0, 0)
    return pdf.get_y() + 2


def _pay_box(pdf, left, y, right, mid, content):
    _text_at(pdf, left, y, mid - left, 14, "Payment 收入", 9, "L", bold=True)
    _text_at(pdf, mid + 5, y, right - mid, 14, "Deduction 扣除項目", 9, "L", bold=True)
    y += 15
    top = y
    pay_y = y + 4
    for label, amount, note in content["payments"]:
        _text_at(pdf, left + 5, pay_y, mid - left - 125, 12, label, 8, "L", fit=True)
        _money_at(pdf, mid, pay_y, "", amount)
        pay_y += 13
        if note:
            pay_y = _note(pdf, left + 10, pay_y, mid - left - 20, note)
    cut_y = y + 4
    for kind, label, amount, note in deduction_sequence(content["deductions"], content.get("punch_marks")):
        if kind == "mark":
            _text_at(pdf, mid + 5, cut_y, right - mid - 10, 12, label, 8, "L", fit=True)
            cut_y += 13
            continue
        _text_at(pdf, mid + 5, cut_y, right - mid - 125, 12, label, 8, "L", fit=True)
        _money_at(pdf, right, cut_y, "-", amount)
        cut_y += 13
        if note:
            cut_y = _note(pdf, mid + 10, cut_y, right - mid - 20, note)
    bottom = max(pay_y, cut_y, top + 110) + 6
    pdf.rect(left, top, right - left, bottom - top)
    pdf.line(mid, top, mid, bottom)
    return bottom


def _totals(pdf, left, y, right, mid, content):
    rate_left = mid - 60
    rows = [("Subtotal 小計", "", "", content["subtotal"])]
    if content["mpf_employee"] or content["mpf_employer"]:
        rows.append(("Employee MPF 強積金僱員供款", "5%" if content["mpf_employee"] else "", "-", content["mpf_employee"]))
        rows.append(("Employer MPF 強積金僱主供款", "5%" if content["mpf_employer"] else "", "+", content["mpf_employer"]))
    top = y
    for label, rate, sign, amount in rows:
        _text_at(pdf, left + 5, y, rate_left - left - 10, _ROW, label, 8, "L")
        if rate:
            _text_at(pdf, rate_left, y, mid - rate_left, _ROW, rate, 8, "C")
        _money_at(pdf, right, y, sign, amount, height=_ROW)
        pdf.line(left, y + _ROW, right, y + _ROW)
        y += _ROW
    height = 20
    _text_at(pdf, left + 5, y, rate_left - left - 10, height, "Total 總收入", 11, "L", bold=True)
    _money_at(pdf, right, y, "", content["total"], size=11, bold=True, height=height)
    y += height
    pdf.rect(left, top, right - left, y - top)
    pdf.line(rate_left, top, rate_left, y - height)
    pdf.line(mid, top, mid, y - height)
    return y


def _autopay(pdf, left, y, right, pay_date, reference):
    when = pay_date or ""
    number = reference or ""
    if not when and not number:
        return y
    _text_at(
        pdf, left, y, right - left, 12,
        f"By Auto Pay 經自動轉賬 {when}  交易編號：{number}", 8, "L", bold=True,
    )
    return y + 14


def _detail_box(pdf, left, y, right, content):
    lines = [line for line in content.get("details") or [] if line]
    if not lines:
        return y
    top = y
    _text_at(pdf, left + 5, y + 2, right - left - 10, 12, "Others 其他", 8, "L", bold=True)
    y += 15
    pdf.set_font("slip", size=7)
    for line in lines:
        pdf.set_xy(left + 5, y)
        pdf.multi_cell(right - left - 10, 10, line)
        y = pdf.get_y()
        if y > 770:
            break
    y += 4
    pdf.rect(left, top, right - left, y - top)
    return y


def _allowance_box(pdf, left, y, right, mid, content):
    rows = allowance_rows(content)
    if not rows:
        return y
    top = y
    _text_at(pdf, left + 5, y, mid - left, _ROW, "Allowance 津貼", 8, "L", bold=True)
    y += _ROW
    pdf.line(left, y, right, y)
    total = 0.0
    for label, amount, note in rows:
        _text_at(pdf, left + 5, y, mid - left - 10, _ROW, label, 8, "L")
        if note:
            pdf.set_text_color(*_GREY)
            _text_at(pdf, mid + 5, y, right - mid - 130, _ROW, note, 7, "L", fit=True)
            pdf.set_text_color(0, 0, 0)
        _money_at(pdf, right, y, "", amount, height=_ROW)
        total += amount
        y += _ROW
    pdf.line(left, y, right, y)
    _text_at(pdf, left + 5, y, mid - left - 10, 18, "Total 總收入", 10, "L", bold=True)
    _money_at(pdf, right, y, "", total, size=10, bold=True, height=18)
    y += 18
    pdf.rect(left, top, right - left, y - top)
    return y


def _bonus_box(pdf, left, y, right, mid, lines):
    """Old-slip layout: the first two months on the left, the third month and the total on the right."""
    _text_at(pdf, left, y, right - left, 12, "*Breakdown of Bonus 獎金明細", 8, "L", bold=True)
    y += 13
    months, overall = lines[:-1], lines[-1]
    cells = [
        (months[0] if len(months) > 0 else None, months[2] if len(months) > 2 else None),
        (months[1] if len(months) > 1 else None, None),
        (None, overall),
    ]
    top = y
    for left_item, right_item in cells:
        for x, width, item in ((left, mid - left, left_item), (mid, right - mid, right_item)):
            if item is None:
                continue
            label, amount = item
            _text_at(pdf, x + 5, y, width - 90, _ROW, label, 8, "L", fit=True)
            _text_at(pdf, x + width - 85, y, 30, _ROW, "HKD$", 8, "R")
            _text_at(pdf, x + width - 55, y, 50, _ROW, "" if amount is None else _money(amount), 8, "R")
        y += _ROW
        pdf.line(left, y, right, y)
    pdf.rect(left, top, right - left, y - top)
    pdf.line(mid, top, mid, y)
    return y


def _text_at(pdf, x, y, width, height, text, size, align, fit=False, bold=False):
    shown = "" if text is None else str(text)
    if fit and shown:
        pdf.set_font("slip", size=size)
        while size > 6 and pdf.get_string_width(shown) > width - 1:
            size -= 0.4
            pdf.set_font("slip", size=size)
    pdf.set_font("slip", size=size)
    pdf.set_xy(x, y)
    if not bold:
        pdf.cell(width, height, shown, align=align)
        return
    with pdf.local_context(text_mode="FILL_STROKE", line_width=0.25):
        pdf.cell(width, height, shown, align=align)
