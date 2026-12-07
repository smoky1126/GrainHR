"""Pay figures used by the October 2026 full-time slips."""

import re
from datetime import timedelta

from payroll.core.config import ATTENDANCE_BONUS, MPF_MAX_INCOME, MPF_MIN_INCOME, MPF_RATE


def round_money(value):
    return round(float(value) + 0.0, 2)


def employee_mpf(basic, scheme):
    if scheme != "mpf":
        return 0.0
    basic = float(basic or 0)
    if basic < MPF_MIN_INCOME:
        return 0.0
    return round_money(min(basic, MPF_MAX_INCOME) * MPF_RATE)


def employer_mpf(basic, scheme):
    """HK MPFA: employer pays 5% from Day 1 (including below $7,100), capped at $1,500."""
    if scheme != "mpf":
        return 0.0
    basic = float(basic or 0)
    if basic <= 0:
        return 0.0
    return round_money(min(basic, MPF_MAX_INCOME) * MPF_RATE)


def employee_mpf_exempt(join_date, month_start):
    """HK MPFA contribution holiday for monthly-paid staff:
    exempt during the first 30 days of employment and any incomplete calendar month
    immediately following Day 30.
    """
    if join_date is None or month_start is None:
        return False
    day_30 = join_date + timedelta(days=29)
    return month_start <= day_30


def short_employment_mpf_exempt(join_date, leave_date):
    """HK MPFA 60-day rule: regular employment lasting under 60 calendar days needs no MPF."""
    if join_date is None or leave_date is None:
        return False
    return (leave_date - join_date).days + 1 < 60


def unpaid_amount(basic, days_in_month, unpaid_days):
    days = float(unpaid_days or 0)
    if days == 0:
        return 0.0
    return round_money(float(basic) / float(days_in_month) * days)


def annual_leave_pay(monthly_basic, unused_days):
    """Unused annual leave on a last payment: full monthly salary × 12 / 365 × unused days."""
    days = float(unused_days or 0)
    if days == 0:
        return 0.0
    return round_money(float(monthly_basic or 0) * 12 / 365 * days)


def rest_day_pay(monthly_basic, unused_days):
    """Unused rest day on a last payment: full monthly salary / 30 × unused days."""
    days = float(unused_days or 0)
    if days == 0:
        return 0.0
    return round_money(float(monthly_basic or 0) / 30 * days)


def pay_detected_overtime(choice, leaving, office=False):
    """Pay detected overtime unless it was saved as time off.

    A last payment pays it unless it was saved as time off. Office staff are
    never paid overtime.
    """
    if office:
        return False
    text = str(choice or "").strip().lower()
    if text in {"exchange", "補鐘"}:
        return False
    if text in {"pay", "支薪"}:
        return True
    return bool(leaving)


def rent_amount(basic, unpaid, rate, rent_base):
    rate = float(rate or 0)
    if rate == 0:
        return 0.0
    base = float(basic) - float(unpaid or 0) if rent_base == "after_unpaid" else float(basic)
    return round_money(base * rate)


def mainland_rent(basic, deductions):
    """10% of this month's basic salary after salary deductions.

    Water and electricity are not part of those deductions, and they are not
    part of the 10%.
    """
    base = max(0.0, float(basic or 0) - float(deductions or 0))
    return round_money(base * 0.1)


def overtime_pay(basic, days_in_month, hours):
    """Hours x basic salary / days in the month / 9.5."""
    hours = float(hours or 0)
    days = float(days_in_month or 0)
    if hours == 0 or days == 0:
        return 0.0
    from payroll.core.config import HOUR_STANDARD
    return round_money(float(basic or 0) * hours / (days * HOUR_STANDARD))


def minute_deduction(basic, days_in_month, minutes):
    """Late minutes at the overtime hour: monthly salary / days / 9.5 / 60."""
    minutes = float(minutes or 0)
    if minutes <= 0:
        return 0.0
    return overtime_pay(basic, days_in_month, minutes / 60)


def split_charged_minutes(charged, late_minutes, early_minutes):
    """Split one combined minute deduction into lateness and early leave.

    When the typed total is smaller than the detected minutes, early leave is
    kept whole and the rest is lateness. 14 late and 24 early charged as 38
    stays 14 and 24, not one line of 38.
    """
    charged = int(round(float(charged or 0)))
    late_minutes = int(round(float(late_minutes or 0)))
    early_minutes = int(round(float(early_minutes or 0)))
    if charged <= 0:
        return 0, 0
    if late_minutes < 0:
        late_minutes = 0
    if early_minutes < 0:
        early_minutes = 0
    if late_minutes + early_minutes == charged:
        return late_minutes, early_minutes
    if early_minutes == 0:
        return charged, 0
    if late_minutes == 0:
        return 0, charged
    if charged >= late_minutes + early_minutes:
        return late_minutes, early_minutes
    if early_minutes <= charged:
        return charged - early_minutes, early_minutes
    if late_minutes <= charged:
        return late_minutes, charged - late_minutes
    late = int(round(charged * late_minutes / (late_minutes + early_minutes)))
    return late, charged - late


def minutes_for_pay(book, minutes):
    """Shop and production can deduct exact minutes. Office staff cannot."""
    if str(book or "") == "admin":
        return 0.0
    minutes = float(minutes or 0)
    if minutes != minutes or minutes <= 0:
        return 0.0
    return minutes


LATE_DEDUCT_MINUTES = 15
# Office staff are not paid overtime and are not deducted for lateness.
# A day late by this many minutes or more is shown for a yes or no: print it on the slip, or leave it off.
OFFICE_SLIP_MINUTES = 15
OFFICE_HALF_DAY_MINUTES = 240
BONUS_MONTHS = (3, 6, 9, 12)
LATE_GRACE_MINUTES = 5
# Under 10 minutes is never deducted.
# 10–15 minutes is forgiven when late (>5 min) at most twice in the month,
# and deducted when late more than twice. Above 15 minutes (16+) is always deducted.
PAY_DEDUCT_MINUTES = 10
LATE_FREE_COUNT = 2
# A first clock-in this late is usually the punch after lunch. HR checks CCTV for the real arrival.
CCTV_LATE_MINUTES = 60


def serious_late(text, limit=LATE_DEDUCT_MINUTES):
    """Days late by more than `limit` minutes. Text is like '3/11 23分鐘'."""
    found = []
    for match in re.finditer(r"(\d{1,2}/\d{1,2})\s*(\d+)\s*分鐘", str(text or "")):
        minutes = int(match.group(2))
        if minutes > limit:
            found.append((match.group(1), minutes))
    return found


def bonus_rule_text():
    """One sentence for the page and the Excel report."""
    months = "、".join(str(month) for month in BONUS_MONTHS)
    return (
        f"完整月份沒有遲到超過 {LATE_GRACE_MINUTES} 分鐘、沒有早退、沒有缺勤，就累積 ${int(ATTENDANCE_BONUS)}。"
        f"在 {months} 月一次發放該季三個月的總數，並計入淨薪金。"
        "內地勞工、寫字樓和兼職沒有。"
    )


def attendance_bonus(eligible, late_mins, early_mins, unpaid_days, absent_days, override, month=None):
    """$1,000 earned in a clean full month. Paid out only in a quarter-end month.

    Late by 5 minutes or less still qualifies. `month` is ignored here; the caller
    adds the quarter total in March, June, September and December.
    A value in the adjustments sheet replaces the earned amount.
    """
    del month
    if override is not None and override != "":
        return round_money(override)
    if not eligible:
        return 0.0
    if float(late_mins or 0) > LATE_GRACE_MINUTES or float(early_mins or 0) > 0:
        return 0.0
    if float(unpaid_days or 0) > 0 or float(absent_days or 0) > 0:
        return 0.0
    return float(ATTENDANCE_BONUS)


def net_pay(basic, other_income, ot_pay, rent, unpaid, water, mpf, manual_delta, bonus_paid=0, electricity=0):
    return round_money(
        float(basic or 0)
        + float(other_income or 0)
        + float(ot_pay or 0)
        - float(rent or 0)
        - float(unpaid or 0)
        - float(water or 0)
        - float(electricity or 0)
        - float(mpf or 0)
        + float(manual_delta or 0)
        + float(bonus_paid or 0)
    )


LOCAL_REST_DAYS = 6
LOCAL_REST_FROM = (2026, 11)


def local_rest_fixed(info):
    return bool(info) and (int(info["year"]), int(info["month"])) >= LOCAL_REST_FROM


def rest_days_given(book, scheme, stored, info):
    """Rest days granted this month, before the sick-leave and new-joiner rules.

    Local shop and production staff get 6 from November 2026. Mainland staff keep
    their own number. October 2026 and earlier keep the number on the issued slips.
    """
    try:
        own = float(stored or 0)
    except (TypeError, ValueError):
        own = 0.0
    if own != own:
        own = 0.0
    if book == "admin" or scheme == "rent" or not local_rest_fixed(info):
        return own
    return float(LOCAL_REST_DAYS)


REST_PAYOUT_FROM = (2026, 11)


def rest_payout_applies(info):
    """Leavers are paid unused rest days from November 2026. Earlier leavers were settled by hand."""
    return bool(info) and (int(info["year"]), int(info["month"])) >= REST_PAYOUT_FROM


def unused_rest(opening, entitlement, statutory_days, taken):
    return float(opening or 0) + float(entitlement or 0) + float(statutory_days or 0) - float(taken or 0)
