"""Turn attendance facts, the pay table and the adjustments sheet into a payroll draft.

Re-exports the split submodules (notes, segments, pricing, draft) so existing
callers and regression tests keep their import paths unchanged.
"""

from payroll.pay.draft import (
    build_draft as build_draft,
    reprice_ids as reprice_ids,
    write_closing as write_closing,
)
from payroll.pay.notes import (
    CCTV_COVER as CCTV_COVER,
    CCTV_UNSURE as CCTV_UNSURE,
    FORGOT_MINUTES as FORGOT_MINUTES,
    _cover_ot_text as _cover_ot_text,
    _minute_parts as _minute_parts,
    _unpaid_dates as _unpaid_dates,
    absence_text as absence_text,
    cctv_days as cctv_days,
    cctv_text as cctv_text,
    charge_worked as charge_worked,
    clock_review as clock_review,
    cover_items as cover_items,
    cover_outcome as cover_outcome,
    cover_sentence as cover_sentence,
    cover_slip_lines as cover_slip_lines,
    early_charges as early_charges,
    has_unconfirmed_ot as has_unconfirmed_ot,
    late_charges as late_charges,
    no_overtime as no_overtime,
    office_slip_lates as office_slip_lates,
    ot_clock_notes as ot_clock_notes,
    ot_day_rows as ot_day_rows,
    parse_absence_choices as parse_absence_choices,
    parse_cctv as parse_cctv,
    parse_ot_refused as parse_ot_refused,
    parse_worked_time as parse_worked_time,
    payable_late as payable_late,
    refuse_overtime as refuse_overtime,
    review_hours as review_hours,
    slip_ot_lines as slip_ot_lines,
    spend_overtime as spend_overtime,
    suggest_ot as suggest_ot,
    update_worked_time as update_worked_time,
    worked_charges as worked_charges,
    worked_hour_summary as worked_hour_summary,
)
from payroll.pay.pricing import (
    _lookup_balance as _lookup_balance,
    _varying_pay as _varying_pay,
    pay_sheet_rows as pay_sheet_rows,
    pay_sheet_stamp as pay_sheet_stamp,
    price_person as price_person,
)
from payroll.pay.segments import (
    MAINLAND_SHEET as MAINLAND_SHEET,
    UTILITIES_UNTIL as UTILITIES_UNTIL,
    _leaves_in as _leaves_in,
    _link_office as _link_office,
    _roster_spelling as _roster_spelling,
    _window_until as _window_until,
    chosen_charge as chosen_charge,
    final_bonus_paid as final_bonus_paid,
    owner_rows as owner_rows,
    quarter_history as quarter_history,
    salary_segments as salary_segments,
    split_basic as split_basic,
    staff_scheme as staff_scheme,
    utilities_charged as utilities_charged,
)

__all__ = [
    "CCTV_COVER", "CCTV_UNSURE", "FORGOT_MINUTES", "MAINLAND_SHEET", "UTILITIES_UNTIL",
    "absence_text", "build_draft", "cctv_days", "cctv_text", "charge_worked",
    "chosen_charge", "clock_review", "cover_items", "cover_outcome", "cover_sentence",
    "cover_slip_lines", "early_charges", "final_bonus_paid", "has_unconfirmed_ot", "late_charges",
    "no_overtime", "office_slip_lates", "ot_clock_notes", "ot_day_rows", "owner_rows",
    "parse_absence_choices", "parse_cctv", "parse_ot_refused", "parse_worked_time",
    "pay_sheet_rows", "pay_sheet_stamp", "payable_late", "price_person",
    "quarter_history", "refuse_overtime", "reprice_ids", "review_hours",
    "salary_segments", "slip_ot_lines", "spend_overtime", "split_basic",
    "staff_scheme", "suggest_ot", "update_worked_time", "utilities_charged",
    "worked_charges", "worked_hour_summary", "write_closing",
]
