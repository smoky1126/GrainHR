"""Hong Kong eMPF Contribution Bulk Upload (Standard Template v1.5.1) generator."""

from calendar import monthrange
from datetime import date, timedelta
from io import BytesIO
from pathlib import Path
import re

import openpyxl
import pandas as pd

from payroll.core.config import home, parse_month
from payroll.core.money import MPF_MAX_INCOME, MPF_MIN_INCOME, MPF_RATE, round_money
from payroll.staff.staff import _as_date, _text

TERMINATION_REASONS = (
    "RESIGN",
    "RETIRE",
    "EARLY_RETIRE",
    "DEATH",
    "ILL_HEALTH",
    "TOTAL_INCAP",
    "REDUNDANCY",
    "LAID_OFF",
    "DISMIS",
    "SUM_DISMISS",
    "CONTRACT_END",
)

_COMPOUND_SURNAMES = (
    "歐陽", "欧阳", "司徒", "諸葛", "诸葛", "上官", "司馬", "司马",
    "東方", "东方", "獨孤", "独孤", "令狐", "慕容", "皇甫", "尉遲",
    "尉迟", "長孫", "长孙", "夏侯", "軒轅", "轩辕", "公孫", "公孙",
    "南宮", "南宫", "宇文", "鮮于", "鲜于",
)

_FALLBACK_HEADERS = {
    1: "User Remarks",
    2: "Scheme Registration No.",
    3: "Employer Account No.",
    4: "Payroll Group ID",
    5: "Department Code",
    6: "Payroll Contribution Period Start Date",
    7: "Payroll Contribution Period End Date",
    8: "Contribution Day",
    9: "Employee Account Type",
    10: "ID Type",
    11: "ID No.",
    12: "Date of Employment",
    13: "Member's Status",
    14: "Member Account No.",
    15: "Staff No.",
    16: "Member Contribution Period Start Date",
    17: "Member Contribution Period End Date",
    18: "No. of Working Days",
    19: "Working Period Start Date",
    20: "Working Period End Date",
    21: "Relevant Income",
    22: "Basic Salary",
    23: "Employer's Mandatory Contributions",
    24: "Employee's Mandatory Contributions",
    25: "Employer's Voluntary Contributions",
    26: "Employer's Voluntary Contributions 2",
    27: "Employee's Voluntary Contributions",
    28: "Employer's Surcharges",
    29: "Employee's Surcharges",
    30: "Total Amount",
    31: "Gender",
    32: "Surname (English)",
    33: "Given Name (English)",
    34: "Surname (Chinese)",
    35: "Given Name (Chinese)",
    36: "Date of Joining the Scheme",
    37: "Date of Birth",
    38: "Member Class",
    39: "Commencement Date for Vesting Entitlement",
    40: "Employee Type",
    41: "Previous Date of Employment",
    42: "Visa Issue Date",
    43: "Email Address",
    44: "Mobile No. (Country Code)",
    45: "Mobile No.",
    46: "Last Date of Employment",
    47: "Reason of Termination",
    48: "Long Service Payment/Severance Payment",
}


def template_path():
    """Location of the blank official eMPF Standard Template v1.5.1 on the data drive."""
    return home() / "data" / "templates" / "empf_template_v1_5_1.xlsx"


EMPF_MEMBER_COLUMNS = ["employee_no", "hkid", "mpf_join_date", "member_account_no", "note"]


def empf_members_path():
    """Separate MPF-only member record overrides (never alters HR 員工總表 join dates)."""
    return home() / "data" / "empf_members.xlsx"


def load_empf_members_frame(path=None):
    """Load raw empf_members.xlsx as a clean string DataFrame for the in-app override editor."""
    from payroll.core.excel_io import read_excel

    target = Path(path) if path else empf_members_path()
    if not target.is_file():
        return pd.DataFrame(columns=EMPF_MEMBER_COLUMNS)
    try:
        frame = read_excel(target, dtype=str)
    except Exception:
        return pd.DataFrame(columns=EMPF_MEMBER_COLUMNS)
    out = pd.DataFrame()
    for col in EMPF_MEMBER_COLUMNS:
        if col in frame.columns:
            out[col] = frame[col].map(_text)
        else:
            out[col] = ""
    return out


def save_empf_members_frame(frame, path=None):
    """Save edited MPF-only overrides to data/empf_members.xlsx (drops fully blank rows)."""
    from payroll.core.excel_io import save_excel

    target = Path(path) if path else empf_members_path()
    rows = []
    for rec in frame.to_dict("records") if frame is not None else []:
        cleaned = {col: _text(rec.get(col)) for col in EMPF_MEMBER_COLUMNS}
        if cleaned["hkid"]:
            cleaned["hkid"] = clean_hkid(cleaned["hkid"])
        if cleaned["member_account_no"]:
            cleaned["member_account_no"] = re.sub(r"\D", "", cleaned["member_account_no"])
        if cleaned["mpf_join_date"]:
            parsed = _as_date(cleaned["mpf_join_date"])
            if parsed is not None:
                cleaned["mpf_join_date"] = parsed.isoformat()
        if any(cleaned.values()):
            rows.append(cleaned)
    out = pd.DataFrame(rows, columns=EMPF_MEMBER_COLUMNS)
    return save_excel(target, out)


def load_empf_members(path=None):
    """Load MPF-registered join dates & member account numbers from data/empf_members.xlsx.

    Returns (by_emp, by_hkid) mapping to {'mpf_join_date': date|None, 'member_account_no': str}.
    """
    frame = load_empf_members_frame(path)
    by_emp, by_hkid = {}, {}
    if frame.empty:
        return by_emp, by_hkid
    for _, rec in frame.iterrows():
        emp = _text(rec.get("employee_no"))
        hkid = clean_hkid(rec.get("hkid"))
        mpf_join = _as_date(rec.get("mpf_join_date"))
        acct = re.sub(r"\D", "", _text(rec.get("member_account_no")))
        if not (emp or hkid) or (mpf_join is None and not acct and not (emp and hkid)):
            continue
        entry = {"mpf_join_date": mpf_join, "member_account_no": acct, "hkid": hkid}
        if emp:
            by_emp[emp] = entry
        if hkid:
            by_hkid[hkid] = entry
    return by_emp, by_hkid


def clean_hkid(value):
    """Strip spaces and brackets from an HKID/Passport number (e.g. 'V126789(0)' -> 'V1267890')."""
    text = re.sub(r"[\s()（）\-]", "", _text(value)).upper()
    return text


def id_type_for(id_no):
    """'HKID' for standard Hong Kong IDs (1-2 letters + 6 digits + check char), else 'PASSPORT'."""
    cleaned = clean_hkid(id_no)
    if not cleaned:
        return "HKID"
    if re.fullmatch(r"[A-Z]{1,2}\d{6}[0-9A]", cleaned):
        return "HKID"
    return "PASSPORT"


def clean_staff_no(value):
    """eMPF Staff No. accepts letters and digits only (no symbols)."""
    raw = _text(value)
    if raw.startswith("未入檔"):
        return ""
    cleaned = re.sub(r"[^A-Za-z0-9]", "", raw)
    return cleaned[:20]


def clean_gender(value):
    text = _text(value).upper()
    if text in {"M", "MALE", "男"}:
        return "M"
    if text in {"F", "FEMALE", "女"}:
        return "F"
    return ""


def split_english_name(name):
    """Split English name into (surname, given_name), stripping brackets/nicknames/commas."""
    raw = _text(name)
    raw = re.sub(r"\([^)]*\)", " ", raw)
    raw = re.sub(r"[^A-Za-z\s'\-.]", " ", raw)
    parts = [part.strip(" .") for part in raw.split() if part.strip(" .")]
    if not parts:
        return "", ""
    if len(parts) == 1:
        return parts[0][:100], ""
    return parts[0][:100], " ".join(parts[1:])[:100]


def split_chinese_name(name):
    """Split Chinese name into (surname, given_name), respecting common 2-char surnames."""
    raw = "".join(re.findall(r"[\u4e00-\u9fff]", _text(name)))
    if not raw:
        return "", ""
    if len(raw) == 1:
        return raw, ""
    for prefix in _COMPOUND_SURNAMES:
        if raw.startswith(prefix) and len(raw) > len(prefix):
            return prefix, raw[len(prefix):]
    return raw[0], raw[1:]


def clean_mobile(phone):
    """Return (country_code, number) suitable for eMPF New Member columns."""
    digits = re.sub(r"\D", "", _text(phone))
    if not digits:
        return "", ""
    if len(digits) == 8:
        return "852", digits
    if digits.startswith("852") and len(digits) == 11:
        return "852", digits[3:]
    if digits.startswith("86") and len(digits) == 13:
        return "86", digits[2:]
    return "N/A", digits[:15]


def _yyyymmdd(value):
    day = value if isinstance(value, date) else _as_date(value)
    if day is None:
        return ""
    return day.strftime("%Y%m%d")


def _month_bounds(year, month):
    last_day = monthrange(int(year), int(month))[1]
    return date(int(year), int(month), 1), date(int(year), int(month), last_day)


def _iter_months(start_year, start_month, end_year, end_month):
    y, m = int(start_year), int(start_month)
    while (y, m) <= (int(end_year), int(end_month)):
        yield y, m
        m += 1
        if m > 12:
            m = 1
            y += 1


def _calc_mpf(relevant_income, employee_exempt=False):
    """Compute (employer_mc, employee_mc) under HK MPF rules ($7,100 min / $30,000 cap / 5%)."""
    income = max(0.0, float(relevant_income or 0))
    capped = min(income, float(MPF_MAX_INCOME))
    er = round_money(capped * float(MPF_RATE)) if income > 0 else 0.0
    if employee_exempt:
        return er, None
    ee = round_money(capped * float(MPF_RATE)) if income >= float(MPF_MIN_INCOME) else 0.0
    return er, ee


def _employee_exempt_for_period(join_date, period_start, period_end):
    """HK MPF rule: Employee MC is exempt for first 30 days AND the incomplete payroll period containing day 30."""
    if join_date is None:
        return False
    day_30 = join_date + timedelta(days=29)
    # Employee MC starts on the first complete payroll period beginning AFTER day 30.
    return period_start <= day_30


def _prior_month_income(year, month, employee_no, is_part_time, staff):
    """Try to look up an employee's prior-month income when enrolling at the 60-day mark."""
    key = f"{year}-{month:02d}"
    try:
        prior_info = parse_month(key)
    except Exception:
        return None
    if not prior_info["folder"].exists():
        return None
    if is_part_time:
        try:
            from payroll.pay.part_time import build_pt
            pt = build_pt(prior_info, staff)
            for row in pt:
                if _text(row.get("employee_no")) == employee_no:
                    return round_money(float(row.get("salary") or 0))
        except Exception:
            return None
        return None
    # Full-time: check saved payroll_draft.xlsx or issued slips
    draft_path = prior_info["folder"] / "payroll_draft.xlsx"
    if draft_path.exists():
        try:
            xl = pd.ExcelFile(draft_path)
            for sheet in xl.sheet_names:
                frame = pd.read_excel(draft_path, sheet_name=sheet)
                if "employee_no" not in frame.columns:
                    continue
                hit = frame[frame["employee_no"].astype(str).str.strip() == employee_no]
                if len(hit):
                    r = hit.iloc[0]
                    net = float(r.get("net") or 0)
                    ee = float(r.get("mpf_employee") or 0)
                    return round_money(max(0.0, net + ee))
        except Exception:
            return None
    return None


def _ft_relevant_income(row):
    """Exact MPF relevant income from a payroll draft row (matches pricing.py)."""
    if "mpf_income" in row and pd.notna(row.get("mpf_income")):
        return round_money(max(0.0, float(row.get("mpf_income") or 0)))
    net = float(row.get("net") or 0)
    ee = float(row.get("mpf_employee") or 0)
    return round_money(max(0.0, net + ee))


def _new_member_fields(record, join_date):
    gender = clean_gender(record.get("gender")) if record is not None else ""
    en_sur, en_giv = split_english_name(record.get("name_en") if record is not None else "")
    zh_sur, zh_giv = split_chinese_name(record.get("name_zh") if record is not None else "")
    dob = _yyyymmdd(record.get("birth_date")) if record is not None else ""
    email = _text(record.get("email")) if record is not None else ""
    cc, mobile = clean_mobile(record.get("phone") if record is not None else "")
    return {
        "gender": gender,
        "en_surname": en_sur,
        "en_given": en_giv,
        "zh_surname": zh_sur,
        "zh_given": zh_giv,
        "join_scheme_date": _yyyymmdd(join_date),
        "dob": dob,
        "employee_type": "NEW",
        "email": email,
        "mobile_cc": cc,
        "mobile_no": mobile,
    }


def _make_row(
    *,
    cfg,
    period_start,
    period_end,
    member_start,
    member_end,
    employee_no,
    display_name,
    source_label,
    id_no,
    join_date,
    status,
    relevant_income,
    er_mc,
    ee_mc,
    include=True,
    new_fields=None,
    leave_date=None,
    term_reason="",
    lsp_sp="",
    member_account_no="",
    note="",
):
    cleaned_id = clean_hkid(id_no)
    er_val = round_money(float(er_mc or 0))
    ee_val = None if ee_mc is None else round_money(float(ee_mc or 0))
    total = round_money(er_val + (ee_val or 0.0))
    nf = new_fields or {}
    return {
        "include": bool(include),
        "remark": f"{employee_no} {display_name}".strip(),
        "source": source_label,
        "scheme_no": _text(cfg.get("scheme_no")),
        "employer_account": re.sub(r"\D", "", _text(cfg.get("employer_account"))),
        "payroll_group": _text(cfg.get("payroll_group")),
        "period_start": _yyyymmdd(period_start),
        "period_end": _yyyymmdd(period_end),
        "account_type": "REE",
        "id_type": id_type_for(cleaned_id),
        "id_no": cleaned_id,
        "employment_date": _yyyymmdd(join_date),
        "status": status,
        "member_account_no": re.sub(r"\D", "", _text(member_account_no)),
        "staff_no": clean_staff_no(employee_no),
        "member_start": _yyyymmdd(member_start),
        "member_end": _yyyymmdd(member_end),
        "relevant_income": round_money(float(relevant_income or 0)),
        "er_mc": er_val,
        "ee_mc": ee_val,
        "total": total,
        "gender": nf.get("gender", ""),
        "en_surname": nf.get("en_surname", ""),
        "en_given": nf.get("en_given", ""),
        "zh_surname": nf.get("zh_surname", ""),
        "zh_given": nf.get("zh_given", ""),
        "join_scheme_date": nf.get("join_scheme_date", ""),
        "dob": nf.get("dob", ""),
        "employee_type": nf.get("employee_type", ""),
        "email": nf.get("email", ""),
        "mobile_cc": nf.get("mobile_cc", ""),
        "mobile_no": nf.get("mobile_no", ""),
        "last_date": _yyyymmdd(leave_date) if status == "T" else "",
        "term_reason": term_reason if status == "T" else "",
        "lsp_sp": lsp_sp if status == "T" else "",
        "note": note,
    }


def validate_empf_rows(rows):
    """Return list of human-readable Chinese validation warnings for included rows."""
    warnings = []
    for row in rows:
        if not row.get("include", True):
            continue
        who = row.get("remark") or row.get("staff_no") or "未知員工"
        if not _text(row.get("scheme_no")):
            warnings.append(f"{who}：缺少計劃註冊編號（Scheme Registration No.）")
        if not _text(row.get("employer_account")):
            warnings.append(f"{who}：缺少僱主帳戶號碼（Employer Account No.）")
        if not clean_hkid(row.get("id_no")):
            warnings.append(f"{who}：缺少身份證／護照號碼（ID No.）")
        status = _text(row.get("status"))
        if status in {"N", "T"} and not _text(row.get("employment_date")):
            warnings.append(f"{who}：狀態為 {status}，必須填寫受僱日期")
        if status == "N":
            if not _text(row.get("gender")):
                warnings.append(f"{who}（新成員）：缺少性別")
            if not (_text(row.get("en_surname")) or _text(row.get("zh_surname"))):
                warnings.append(f"{who}（新成員）：缺少英文或中文姓氏")
            if not _text(row.get("dob")):
                warnings.append(f"{who}（新成員）：缺少出生日期")
            if not _text(row.get("mobile_no")):
                warnings.append(f"{who}（新成員）：缺少手機號碼")
        if status == "T":
            if not _text(row.get("last_date")):
                warnings.append(f"{who}（離職）：缺少最後受僱日期")
            if not _text(row.get("term_reason")):
                warnings.append(f"{who}（離職）：缺少離職理由")
    return warnings


def build_empf_rows(info, company_key, cfg, draft, pt_rows, staff, members_path=None):
    """Build eMPF submission rows plus deferred (<60d) and exempt-leaver lists for one employer.

    Follows HK 60-day rule (eMPF Scenario 3):
    - Employed < 60 days by month end and still active -> deferred until 60th-day month.
    - Left before reaching 60 days -> exempt (excluded).
    - Reaches 60th day within this month -> enrolled as status 'N' with back-month rows from join month.
    - Terminated in this month (and employed >= 60 days) -> status 'T' with termination details.
    - Otherwise -> status 'E' (Existing).
    - MPF-registered join date / account overrides in data/empf_members.xlsx take precedence over HR join_date.
    """
    year, month = int(info["year"]), int(info["month"])
    period_start, period_end = _month_bounds(year, month)
    include_books = [str(b) for b in (cfg.get("include_books") or [company_key])]
    include_pt = [str(c) for c in (cfg.get("include_pt_companies") or [])]
    mpf_by_emp, mpf_by_hkid = load_empf_members(members_path)

    by_no = {}
    if staff is not None and not staff.empty:
        for _, rec in staff.iterrows():
            emp = _text(rec.get("employee_no"))
            if emp:
                by_no[emp] = rec

    rows = []
    deferred = []
    exempt_leavers = []
    seen_employees = set()

    def _classify_and_append(
        *, emp, display_name, source_label, is_pt, relevant_income, er_mc, ee_mc, default_include=True,
    ):
        rec = by_no.get(emp)
        join_date = _as_date(rec.get("join_date")) if rec is not None else None
        leave_date = _as_date(rec.get("leave_date")) if rec is not None else None
        id_no = _text(rec.get("hkid")) if rec is not None else ""
        mpf_rec = mpf_by_emp.get(emp) or mpf_by_hkid.get(clean_hkid(id_no)) or {}
        if not id_no:
            id_no = mpf_rec.get("hkid") or ""
        mpf_join_date = mpf_rec.get("mpf_join_date") or join_date
        mpf_acct = mpf_rec.get("member_account_no") or ""
        mpf_override_note = "沿用 MPF 登記受僱日" if mpf_rec.get("mpf_join_date") else ""
        if emp and emp in seen_employees:
            return
        if emp:
            seen_employees.add(emp)

        # Left before this month
        if leave_date is not None and leave_date < period_start:
            return

        # Left during this month
        leaving_now = leave_date is not None and period_start <= leave_date <= period_end
        if leaving_now:
            if join_date is not None and (leave_date - join_date).days + 1 < 60:
                exempt_leavers.append(
                    f"{emp} {display_name}（{join_date.isoformat()} – {leave_date.isoformat()}，受僱不足 60 日）"
                )
                return
            rows.append(_make_row(
                cfg=cfg,
                period_start=period_start,
                period_end=period_end,
                member_start=period_start,
                member_end=period_end,
                employee_no=emp,
                display_name=display_name,
                source_label=source_label,
                id_no=id_no,
                join_date=mpf_join_date,
                status="T",
                relevant_income=relevant_income,
                er_mc=er_mc,
                ee_mc=ee_mc,
                include=True,
                leave_date=leave_date,
                term_reason="RESIGN",
                lsp_sp="",
                member_account_no=mpf_acct,
                note=mpf_override_note,
            ))
            return

        # Check 60-day threshold for active employees with a known join_date
        if join_date is not None:
            day_60 = join_date + timedelta(days=59)
            if day_60 > period_end:
                deferred.append(
                    f"{emp} {display_name}（入職 {join_date.isoformat()}，滿 60 日：{day_60.isoformat()}）"
                )
                return
            if period_start <= day_60 <= period_end:
                # Reaches 60th day this month -> Status N with back-month rows (Scenario 3)
                new_fields = _new_member_fields(rec, join_date)
                for y, m in _iter_months(join_date.year, join_date.month, year, month):
                    ms, me = _month_bounds(y, m)
                    if (y, m) == (year, month):
                        inc = relevant_income
                        exempt_ee = _employee_exempt_for_period(join_date, ms, me)
                        er_m, ee_m = _calc_mpf(inc, employee_exempt=exempt_ee)
                        note_text = "本月滿 60 日首次登記"
                    else:
                        found_inc = _prior_month_income(y, m, emp, is_pt, staff)
                        inc = found_inc if found_inc is not None else 0.0
                        exempt_ee = _employee_exempt_for_period(join_date, ms, me)
                        er_m, ee_m = _calc_mpf(inc, employee_exempt=exempt_ee)
                        note_text = (
                            f"補供 {y}年{m}月（自動讀取）"
                            if found_inc is not None
                            else f"補供 {y}年{m}月（請填該月有關入息）"
                        )
                    rows.append(_make_row(
                        cfg=cfg,
                        period_start=period_start,
                        period_end=period_end,
                        member_start=ms,
                        member_end=me,
                        employee_no=emp,
                        display_name=display_name,
                        source_label=source_label,
                        id_no=id_no,
                        join_date=join_date,
                        status="N",
                        relevant_income=inc,
                        er_mc=er_m,
                        ee_mc=ee_m,
                        include=True,
                        new_fields=new_fields,
                        note=note_text,
                    ))
                return

        # Existing member (E)
        rows.append(_make_row(
            cfg=cfg,
            period_start=period_start,
            period_end=period_end,
            member_start=period_start,
            member_end=period_end,
            employee_no=emp,
            display_name=display_name,
            source_label=source_label,
            id_no=id_no,
            join_date=mpf_join_date,
            status="E",
            relevant_income=relevant_income,
            er_mc=er_mc,
            ee_mc=ee_mc,
            include=default_include,
            member_account_no=mpf_acct,
        ))

    # 1. Full-time rows (from draft — include early-paid leavers who left during this month!)
    if draft is not None and not draft.empty and "book" in draft.columns:
        ft = draft[draft["book"].astype(str).isin(include_books)]
        for _, r in ft.iterrows():
            scheme = _text(r.get("scheme"))
            if scheme != "mpf":
                continue
            emp = _text(r.get("employee_no"))
            rec = by_no.get(emp)
            leave_d = _as_date(rec.get("leave_date")) if rec is not None else None
            left_this_month = leave_d is not None and period_start <= leave_d <= period_end
            if not bool(r.get("pay_this")) and not left_this_month:
                continue
            name = _text(r.get("name_zh")) or _text(r.get("slip_name")) or emp
            inc = _ft_relevant_income(r)
            er_mc = round_money(float(r.get("mpf_employer") or 0))
            ee_mc = round_money(float(r.get("mpf_employee") or 0))
            book_code = _text(r.get("book"))
            _classify_and_append(
                emp=emp,
                display_name=name,
                source_label="寫字樓" if book_code == "admin" else "全職",
                is_pt=False,
                relevant_income=inc,
                er_mc=er_mc,
                ee_mc=ee_mc,
                default_include=True,
            )

    # 2. Part-time rows (from pt_rows)
    for r in pt_rows or []:
        if _text(r.get("company")) not in include_pt:
            continue
        if _text(r.get("scheme")) != "mpf":
            continue
        emp = _text(r.get("employee_no"))
        name = _text(r.get("name_zh")) or _text(r.get("name_en")) or emp
        sal = round_money(float(r.get("salary") or 0))
        er_mc = round_money(float(r.get("employer_mpf") or 0))
        ee_mc = round_money(float(r.get("employee_mpf") or 0))
        _classify_and_append(
            emp=emp,
            display_name=name,
            source_label="兼職",
            is_pt=True,
            relevant_income=sal,
            er_mc=er_mc,
            ee_mc=ee_mc,
            default_include=sal > 0,
        )

    rows.sort(key=lambda item: ({"T": 0, "N": 1, "E": 2}.get(item["status"], 9), item["staff_no"], item["member_start"]))
    return rows, deferred, exempt_leavers


def _as_int_or_str(value):
    text = _text(value)
    if not text:
        return None
    if text.isdigit():
        return int(text)
    return text


def _write_cell(ws, row_idx, col_idx, value, num_fmt=None):
    cell = ws.cell(row_idx, col_idx)
    if value is None or value == "":
        cell.value = None
        return
    cell.value = value
    if num_fmt:
        cell.number_format = num_fmt


def write_empf_workbook(rows, tpl_path=None):
    """Write included rows to a Standard eMPF v1.5.1 workbook and return raw .xlsx bytes."""
    chosen_tpl = Path(tpl_path) if tpl_path else template_path()
    if chosen_tpl.is_file():
        wb = openpyxl.load_workbook(chosen_tpl)
        ws = wb["Template"]
        start_row = 10
        if ws.max_row >= start_row:
            ws.delete_rows(start_row, ws.max_row - start_row + 1)
    else:
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Template"
        ws.cell(1, 1, "Version 版本 1.5")
        for col_idx, label in _FALLBACK_HEADERS.items():
            ws.cell(8, col_idx, label)
        start_row = 10

    active_rows = [row for row in rows if row.get("include", True)]
    for offset, row in enumerate(active_rows):
        r = start_row + offset
        status = _text(row.get("status"))
        er_val = round_money(float(row.get("er_mc") or 0))
        raw_ee = row.get("ee_mc")
        ee_val = None if (raw_ee is None or (isinstance(raw_ee, float) and pd.isna(raw_ee)) or str(raw_ee).strip() == "") else round_money(float(raw_ee))
        total_val = round_money(er_val + (ee_val or 0.0))

        # A..M General Information
        _write_cell(ws, r, 1, _text(row.get("remark")), "@")
        _write_cell(ws, r, 2, _text(row.get("scheme_no")), "@")
        _write_cell(ws, r, 3, _as_int_or_str(row.get("employer_account")), "0")
        _write_cell(ws, r, 4, _text(row.get("payroll_group")), "@")
        _write_cell(ws, r, 5, None)
        _write_cell(ws, r, 6, _as_int_or_str(row.get("period_start")), "0")
        _write_cell(ws, r, 7, _as_int_or_str(row.get("period_end")), "0")
        _write_cell(ws, r, 8, None)
        _write_cell(ws, r, 9, _text(row.get("account_type")) or "REE", "@")
        _write_cell(ws, r, 10, _text(row.get("id_type")) or "HKID", "@")
        _write_cell(ws, r, 11, clean_hkid(row.get("id_no")), "@")
        # eMPF v1.5 Scenario 22: omit Date of Employment for status 'E' so eMPF matches by ID Type + ID No.
        emp_date = _as_int_or_str(row.get("employment_date")) if status in {"N", "T"} else None
        _write_cell(ws, r, 12, emp_date, "0")
        _write_cell(ws, r, 13, status, "@")

        # N..AD Member Contribution Data
        _write_cell(ws, r, 14, _as_int_or_str(row.get("member_account_no")) if status != "N" else None, "0")
        _write_cell(ws, r, 15, clean_staff_no(row.get("staff_no")), "@")
        _write_cell(ws, r, 16, _as_int_or_str(row.get("member_start")), "0")
        _write_cell(ws, r, 17, _as_int_or_str(row.get("member_end")), "0")
        _write_cell(ws, r, 21, round_money(float(row.get("relevant_income") or 0)), "0.00")
        _write_cell(ws, r, 22, None)
        _write_cell(ws, r, 23, er_val, "0.00")
        _write_cell(ws, r, 24, ee_val, "0.00")
        # Voluntary & surcharges MUST remain blank when unused
        for col in (25, 26, 27, 28, 29):
            _write_cell(ws, r, col, None)
        _write_cell(ws, r, 30, total_val, "0.00")

        # AE..AS New Member Data (N only)
        if status == "N":
            _write_cell(ws, r, 31, _text(row.get("gender")), "@")
            _write_cell(ws, r, 32, _text(row.get("en_surname")), "@")
            _write_cell(ws, r, 33, _text(row.get("en_given")), "@")
            _write_cell(ws, r, 34, _text(row.get("zh_surname")), "@")
            _write_cell(ws, r, 35, _text(row.get("zh_given")), "@")
            _write_cell(ws, r, 36, _as_int_or_str(row.get("join_scheme_date")), "0")
            _write_cell(ws, r, 37, _as_int_or_str(row.get("dob")), "0")
            _write_cell(ws, r, 40, _text(row.get("employee_type")) or "NEW", "@")
            _write_cell(ws, r, 43, _text(row.get("email")) or None, "@")
            _write_cell(ws, r, 44, _text(row.get("mobile_cc")) or None, "@")
            _write_cell(ws, r, 45, _as_int_or_str(row.get("mobile_no")), "0")

        # AT..AV Termination Data (T only)
        if status == "T":
            _write_cell(ws, r, 46, _as_int_or_str(row.get("last_date")), "0")
            _write_cell(ws, r, 47, _text(row.get("term_reason")) or "RESIGN", "@")
            _write_cell(ws, r, 48, _text(row.get("lsp_sp")) or None, "@")

    out = BytesIO()
    wb.save(out)
    wb.close()
    return out.getvalue()
