"""Hybrid Vertex AI Retail Roster Scheduler + Deterministic Python Hard-Rule Validator.

Combines:
- Vertex AI (`gemini-helium` global, auto-fallback to `gemini-4-hydrogen`) for global 5-shop
  reasoning, cross-shop borrowing, weekly AM<->PM rotation, and Mom's Cantonese instructions.
- Deterministic Python validator that catches double-booking, locked-cell modifications,
  mid-streak AM<->PM continuity flips (including Sun->Mon), invalid shops/times, coverage gaps,
  and >6 consecutive workdays — with automatic 1-pass repair before preview.
- Non-blocking background job queue so Streamlit / Cloudflare / iOS Safari never time out.
"""

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
import json
import threading
import time
import uuid

from payroll.core.settings import actor, shop_label
from payroll.hiring.vertex import IMAGE_MIMES, call_vertex_ai, prepare_inline_part
from payroll.roster.history import build_staff_profiles, load_historical_shifts, week_holiday_context
from payroll.roster.solver import solve_retail_schedule
from payroll.roster.solver_production import (
    _early_slots_for_day as _prod_early_slots,
    _is_early_slot as _prod_is_early_slot,
    solve_production_schedule,
)
from payroll.roster.store import (
    LEAVE_CODES,
    append_week_feedback_history,
    bulk_upsert_shifts,
    clear_week_shifts,
    is_leave_text,
    load_avoid_pairs,
    load_shifts,
    load_shop_rules,
    load_week_feedback_history,
    normalize_shift_text,
    pool_shops,
    shift_hours,
    shift_ot_delta,
    shift_polarity,
)

_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="grainhr-roster-ai")
_LOCK = threading.Lock()
_JOBS = {}
_JOB_TTL_SECONDS = 1800


def _expected_min_headcount(rule, day_type):
    if day_type == "PH":
        return int(rule.get("min_ph") or rule.get("min_sun") or 2)
    if day_type == "Sat":
        return int(rule.get("min_sat") or 2)
    if day_type == "Sun":
        return int(rule.get("min_sun") or 2)
    return int(rule.get("min_weekday") or 2)


def build_locked_cells(existing_shifts, *, keep_existing_work=True, keep_regular_rest=True, pt_emps=None, flexible_pt=False):
    """Build dict {(employee_no, work_date): shift_dict} that AI must preserve verbatim.

    - Special leaves (`年假`, `病假`, `勞工假`, `生日假`, `無薪假`) are ALWAYS locked.
    - Manually entered PT shifts (`emp in pt_emps` and `note != 'ai'`) are locked when `flexible_pt=False`,
      or passed via `extract_pt_offers()` as flexible availability when `flexible_pt=True`.
    - Regular `休假` is locked when `keep_regular_rest=True` (unless tagged `note == 'ai'` from a prior AI run
      while `keep_existing_work=False`).
    - Other working shifts are locked when `keep_existing_work=True`.
    """
    pt_set = set(pt_emps or ())
    locked = {}
    for row in existing_shifts or []:
        emp = str(row.get("employee_no") or "").strip()
        iso = str(row.get("work_date") or "").strip()[:10]
        txt = str(row.get("shift_text") or "").strip()
        if not emp or not iso or not txt:
            continue
        note = str(row.get("note") or "").strip()
        is_leave = is_leave_text(txt)
        is_regular_rest = is_leave and ("休假" in txt)
        if is_leave and not is_regular_rest:
            should_lock = True
        elif is_regular_rest:
            should_lock = keep_existing_work or (keep_regular_rest and note != "ai")
        elif emp in pt_set and note != "ai":
            should_lock = not flexible_pt
        else:
            should_lock = keep_existing_work
        if should_lock:
            locked[(emp, iso)] = {
                "employee_no": emp,
                "work_date": iso,
                "shop_code": str(row.get("shop_code") or "").strip(),
                "shift_text": normalize_shift_text(txt),
                "split_shop": str(row.get("split_shop") or "").strip(),
                "split_end": str(row.get("split_end") or "").strip(),
                "note": note,
            }
    return locked


def extract_pt_offers(existing_shifts, pt_emps):
    """Extract manually entered PT shifts (`note != 'ai'`) as flexible PT availability offers."""
    pt_set = set(pt_emps or ())
    offers = []
    for row in existing_shifts or []:
        emp = str(row.get("employee_no") or "").strip()
        iso = str(row.get("work_date") or "").strip()[:10]
        txt = normalize_shift_text(row.get("shift_text") or "")
        note = str(row.get("note") or "").strip()
        if not emp or emp not in pt_set or not iso or not txt or is_leave_text(txt) or note == "ai":
            continue
        offers.append({
            "employee_no": emp,
            "work_date": iso,
            "shop_code": str(row.get("shop_code") or "").strip(),
            "shift_text": txt,
        })
    return offers


def validate_schedule(
    generated_shifts,
    *,
    week_dates,
    staff_profiles,
    locked_cells,
    shop_rules,
    holiday_ctx=None,
):
    """Deterministic Python validator for a generated 7-day retail schedule.

    Returns dict with:
    - `critical`: list[str] (hard rule violations that trigger an automatic repair retry)
    - `warnings`: list[str] (soft advisories shown cleanly to the scheduler)
    - `clean_shifts`: normalized list of shift dicts
    - `staff_deltas`: per-employee deterministic post-week OT & rest projection
    - `daily_coverage`: {(shop_code, iso): {count, am, pm, long, min_target}}
    """
    critical = []
    warnings = []
    valid_isos = {d.isoformat() for d in week_dates}
    valid_shops = set(shop_rules.keys())
    by_emp = {p["employee_no"]: p for p in staff_profiles}
    day_types = {d["date"]: d["day_type"] for d in (holiday_ctx or {}).get("days", [])}
    if not day_types:
        for d in week_dates:
            day_types[d.isoformat()] = "Sat" if d.weekday() == 5 else ("Sun" if d.weekday() == 6 else "Weekday")

    seen_keys = set()
    by_emp_date = {}
    clean_shifts = []

    for raw in generated_shifts or []:
        if not isinstance(raw, dict):
            continue
        emp = str(raw.get("employee_no") or "").strip()
        iso = str(raw.get("work_date") or "").strip()[:10]
        txt = normalize_shift_text(raw.get("shift_text") or "")
        shop = str(raw.get("shop_code") or "").strip()
        split_shop = str(raw.get("split_shop") or "").strip()
        split_end = str(raw.get("split_end") or "").strip()
        note = str(raw.get("note") or "").strip()

        if not emp or iso not in valid_isos:
            continue
        if emp not in by_emp:
            critical.append(f"未知員工編號 {emp}（{iso}），只可使用在職名單內的員工。")
            continue
        if (emp, iso) in seen_keys:
            critical.append(f"重複排班：{by_emp[emp]['display_name']}（{emp}）在 {iso} 被排了超過 1 個班次。")
            continue
        seen_keys.add((emp, iso))

        person = by_emp[emp]
        if not txt:
            continue

        if is_leave_text(txt):
            shop = person["home_shop"] or shop
            split_shop = ""
            split_end = ""
        else:
            if shop not in valid_shops:
                critical.append(f"無效分店代碼：{by_emp[emp]['display_name']}（{iso}）分店 '{shop}' 不在零售分店名單內。")
                continue
            if split_shop and split_shop not in valid_shops:
                critical.append(f"無效半日轉店代碼：{by_emp[emp]['display_name']}（{iso}）'{split_shop}'。")
                split_shop = ""
                split_end = ""
            if shift_hours(txt, split_end) <= 0:
                critical.append(f"無效班次時間：{by_emp[emp]['display_name']}（{iso}）'{txt}' 無法解析。")
                continue

        entry = {
            "employee_no": emp,
            "roster_name": person["roster_name"],
            "pool": "retail",
            "home_shop": person["home_shop"] or shop,
            "work_date": iso,
            "shop_code": shop,
            "shift_text": txt,
            "split_shop": split_shop,
            "split_end": split_end,
            "note": note,
        }
        clean_shifts.append(entry)
        by_emp_date[(emp, iso)] = entry

    # 1. Locked-cell preservation check
    for (emp, iso), expected in (locked_cells or {}).items():
        if iso not in valid_isos or emp not in by_emp:
            continue
        got = by_emp_date.get((emp, iso))
        exp_txt = normalize_shift_text(expected.get("shift_text") or "")
        exp_shop = str(expected.get("shop_code") or "").strip()
        if not got:
            critical.append(f"遺漏已鎖定班格：{by_emp[emp]['display_name']} {iso} 原為「{exp_txt}」，不可刪除。")
        elif normalize_shift_text(got["shift_text"]) != exp_txt or (
            not is_leave_text(exp_txt) and exp_shop and got["shop_code"] != exp_shop
        ):
            critical.append(
                f"改動了已鎖定班格：{by_emp[emp]['display_name']} {iso} 原為「{exp_txt}」（{exp_shop}），不可更改為「{got['shift_text']}」。"
            )

    # 2. Per-employee streak continuity (AM <-> PM flip without rest), max consecutive workdays, OT & rest projection
    staff_deltas = {}
    ordered_isos = [d.isoformat() for d in week_dates]

    for person in staff_profiles:
        emp = person["employee_no"]
        prev = person.get("prev_streak_end") or {}
        streak_days = int(prev.get("consecutive_days") or 0)
        cur_pol = str(prev.get("last_polarity") or "")
        max_streak_seen = streak_days

        wk_work = 0
        wk_rest = 0
        wk_leave = 0
        wk_hours = 0.0
        wk_ot_delta = 0.0
        wk_pols = defaultdict(int)

        for iso in ordered_isos:
            row = by_emp_date.get((emp, iso))
            txt = row["shift_text"] if row else ""
            if not txt or is_leave_text(txt):
                streak_days = 0
                cur_pol = ""
                if txt:
                    if "休假" in txt:
                        wk_rest += 1
                    else:
                        wk_leave += 1
                continue

            wk_work += 1
            hrs = shift_hours(txt, row.get("split_end") or "")
            wk_hours = round(wk_hours + hrs, 2)
            if not person["is_pt"]:
                wk_ot_delta = round(
                    wk_ot_delta
                    + shift_ot_delta(
                        txt,
                        shop_code=row["shop_code"],
                        split_end=row.get("split_end") or "",
                        rules_by_shop=shop_rules,
                    ),
                    2,
                )

            pol = shift_polarity(txt, row.get("split_end") or "")
            if pol in {"AM", "PM"}:
                wk_pols[pol] += 1
                # AM -> PM is allowed (~18h rest); ONLY PM -> AM without a rest day is forbidden (too tiring)!
                if streak_days > 0 and cur_pol == "PM" and pol == "AM":
                    # Only flag if not caused by a locked shift override
                    if (emp, iso) not in (locked_cells or {}):
                        critical.append(
                            f"違反夜轉早連更規則：{person['display_name']}（{emp}）連續返工未經休假，在 {iso} 由夜更（PM）轉為早更（AM，{txt}），休息時間不足。"
                        )
                cur_pol = pol

            streak_days += 1
            if streak_days > max_streak_seen:
                max_streak_seen = streak_days

        if max_streak_seen > 6:
            warnings.append(f"連續返工偏長：{person['display_name']} 連返 {max_streak_seen} 日（建議不超過 6 日）。")

        bal = person.get("balance") or {}
        base_ot = float(bal.get("ot_balance") or 0.0)
        base_rest = bal.get("rest_remaining")
        proj_ot = round(base_ot + wk_ot_delta, 2) if not person["is_pt"] else 0.0
        proj_rest = round(float(base_rest) - wk_rest, 1) if (not person["is_pt"] and base_rest is not None) else None

        staff_deltas[emp] = {
            "display_name": person["display_name"],
            "is_pt": person["is_pt"],
            "week_work_days": wk_work,
            "week_rest_days": wk_rest,
            "week_leave_days": wk_leave,
            "week_hours": wk_hours,
            "week_ot_delta": wk_ot_delta,
            "ot_before": base_ot,
            "ot_after": proj_ot,
            "rest_before": base_rest,
            "rest_after": proj_rest,
            "dominant_polarity": "AM" if wk_pols["AM"] > wk_pols["PM"] else ("PM" if wk_pols["PM"] > wk_pols["AM"] else ("MIXED" if wk_pols else "")),
        }

    # 3. Per-shop daily coverage check
    def _req_pm(rule_d, d_type):
        if d_type == "PH":
            sl = rule_d.get("ph_slots") or rule_d.get("sun_slots") or rule_d.get("sat_slots") or rule_d.get("weekday_slots") or []
        elif d_type == "Sat":
            sl = rule_d.get("sat_slots") or rule_d.get("weekday_slots") or []
        elif d_type == "Sun":
            sl = rule_d.get("sun_slots") or rule_d.get("sat_slots") or rule_d.get("weekday_slots") or []
        else:
            sl = rule_d.get("weekday_slots") or []
        pm_c = 0
        for item in sl:
            role = str(item.get("role") or "").strip().lower()
            pol = "AM" if role == "am" else ("PM" if role == "pm" else ("LONG" if role == "long" else (shift_polarity(item.get("time") or "") or "AM")))
            if pol in {"PM", "LONG"}:
                pm_c += 1
        return max(1, pm_c)

    daily_coverage = {}
    for code, rule in shop_rules.items():
        for iso in ordered_isos:
            dt = day_types.get(iso, "Weekday")
            daily_coverage[(code, iso)] = {
                "count": 0,
                "am": 0,
                "pm": 0,
                "long": 0,
                "min_target": _expected_min_headcount(rule, dt),
                "min_pm": _req_pm(rule, dt),
            }

    for entry in clean_shifts:
        if is_leave_text(entry["shift_text"]):
            continue
        key = (entry["shop_code"], entry["work_date"])
        if key in daily_coverage:
            bucket = daily_coverage[key]
            bucket["count"] += 1
            # If this shift splits away to another shop mid-day, only its first leg covers Shop A
            pol = (
                shift_polarity(entry["shift_text"], "")
                if entry.get("split_shop")
                else shift_polarity(entry["shift_text"], entry.get("split_end") or "")
            )
            if pol == "AM":
                bucket["am"] += 1
            elif pol == "PM":
                bucket["pm"] += 1
            elif pol == "LONG":
                bucket["long"] += 1
        if entry.get("split_shop"):
            skey = (entry["split_shop"], entry["work_date"])
            if skey in daily_coverage:
                daily_coverage[skey]["count"] += 1
                daily_coverage[skey]["pm"] += 1

    active_ft_total = sum(1 for p in staff_profiles if not p["is_pt"])
    for (code, iso), cov in sorted(daily_coverage.items()):
        lbl = shop_label(code) or code
        if cov["count"] == 0:
            critical.append(f"空店警告：{lbl} 在 {iso} 完全無人上班。")
        else:
            if cov["am"] + cov["long"] == 0:
                critical.append(f"缺開門早更：{lbl} 在 {iso} 沒有早更同事開門。")
            closers = cov["pm"] + cov["long"]
            if closers == 0:
                critical.append(f"缺收舖夜更：{lbl} 在 {iso} 沒有夜更同事收舖。")
            elif closers < cov["min_pm"] and active_ft_total >= cov["min_pm"] + 2:
                critical.append(f"夜更人手不足：{lbl} 在 {iso} 只有 {closers} 人收舖（需要 {cov['min_pm']} 人夜更／長更）。")
            if cov["count"] < cov["min_target"]:
                warnings.append(f"人手偏少：{lbl} 在 {iso} 只有 {cov['count']} 人（目標 {cov['min_target']} 人）。")

    return {
        "critical": critical,
        "warnings": warnings,
        "clean_shifts": clean_shifts,
        "staff_deltas": staff_deltas,
        "daily_coverage": daily_coverage,
    }


def _enforce_locked_cells(clean_shifts, locked_cells, staff_profiles):
    """Guarantee locked cells are present verbatim in the final output list."""
    by_emp = {p["employee_no"]: p for p in staff_profiles}
    by_key = {(s["employee_no"], s["work_date"]): s for s in clean_shifts}
    for (emp, iso), exp in (locked_cells or {}).items():
        person = by_emp.get(emp)
        if not person:
            continue
        by_key[(emp, iso)] = {
            "employee_no": emp,
            "roster_name": person["roster_name"],
            "pool": "retail",
            "home_shop": person["home_shop"] or exp.get("shop_code") or "",
            "work_date": iso,
            "shop_code": exp.get("shop_code") or person["home_shop"] or "",
            "shift_text": normalize_shift_text(exp.get("shift_text") or ""),
            "split_shop": str(exp.get("split_shop") or "").strip(),
            "split_end": str(exp.get("split_end") or "").strip(),
            "note": str(exp.get("note") or "").strip(),
        }
    return sorted(by_key.values(), key=lambda s: (s["work_date"], s["shop_code"], s["employee_no"]))


def _apply_patch_edits(base_shifts, edits, clear_cells, *, week_dates, staff_profiles, shop_rules, pool="retail"):
    """Apply incremental AI edits & cell clears onto `base_shifts`, preserving all untouched cells verbatim.

    Returns (updated_shifts, changed_count).
    """
    by_emp = {p["employee_no"]: p for p in staff_profiles}
    valid_isos = {d.isoformat() for d in week_dates}
    by_key = {}
    for row in base_shifts or []:
        emp = str(row.get("employee_no") or "").strip()
        iso = str(row.get("work_date") or "").strip()[:10]
        txt = normalize_shift_text(row.get("shift_text") or "")
        if emp in by_emp and iso in valid_isos and txt:
            p = by_emp[emp]
            by_key[(emp, iso)] = {
                "employee_no": emp,
                "roster_name": p["roster_name"],
                "pool": pool,
                "home_shop": p["home_shop"] or str(row.get("shop_code") or ""),
                "work_date": iso,
                "shop_code": p["home_shop"] if is_leave_text(txt) else str(row.get("shop_code") or p["home_shop"]),
                "shift_text": txt,
                "split_shop": "" if is_leave_text(txt) else str(row.get("split_shop") or "").strip(),
                "split_end": "" if is_leave_text(txt) else str(row.get("split_end") or "").strip(),
                "note": str(row.get("note") or "").strip(),
            }

    changed_keys = set()
    for item in clear_cells or []:
        if not isinstance(item, dict):
            continue
        emp = str(item.get("employee_no") or "").strip()
        iso = str(item.get("work_date") or "").strip()[:10]
        if (emp, iso) in by_key:
            by_key.pop((emp, iso), None)
            changed_keys.add((emp, iso))

    for item in edits or []:
        if not isinstance(item, dict):
            continue
        emp = str(item.get("employee_no") or "").strip()
        iso = str(item.get("work_date") or "").strip()[:10]
        txt = normalize_shift_text(item.get("shift_text") or "")
        if emp not in by_emp or iso not in valid_isos or not txt:
            continue
        p = by_emp[emp]
        prev = by_key.get((emp, iso))
        if is_leave_text(txt):
            new_row = {
                "employee_no": emp,
                "roster_name": p["roster_name"],
                "pool": pool,
                "home_shop": p["home_shop"],
                "work_date": iso,
                "shop_code": p["home_shop"],
                "shift_text": txt,
                "split_shop": "",
                "split_end": "",
                "note": "" if ("休假" not in txt) else "ai",
            }
        else:
            sc = str(item.get("shop_code") or p["home_shop"] or "").strip()
            if sc not in shop_rules:
                continue
            sp_shop = str(item.get("split_shop") or "").strip()
            sp_end = str(item.get("split_end") or "").strip()
            if sp_shop and sp_shop not in shop_rules:
                sp_shop, sp_end = "", ""
            if shift_hours(txt, sp_end) <= 0:
                continue
            new_row = {
                "employee_no": emp,
                "roster_name": p["roster_name"],
                "pool": pool,
                "home_shop": p["home_shop"] or sc,
                "work_date": iso,
                "shop_code": sc,
                "shift_text": txt,
                "split_shop": sp_shop,
                "split_end": sp_end,
                "note": "" if p["is_pt"] else "ai",
            }
        if (
            prev is None
            or prev["shop_code"] != new_row["shop_code"]
            or prev["shift_text"] != new_row["shift_text"]
            or prev.get("split_shop", "") != new_row.get("split_shop", "")
            or prev.get("split_end", "") != new_row.get("split_end", "")
        ):
            changed_keys.add((emp, iso))
        by_key[(emp, iso)] = new_row

    out = sorted(by_key.values(), key=lambda s: (s["work_date"], s["shop_code"], s["employee_no"]))
    return out, len(changed_keys)


def refine_schedule_with_ai(
    existing_shifts,
    *,
    week_dates,
    staff_profiles,
    shop_rules,
    holiday_ctx,
    pool="retail",
    user_instructions="",
    reference_images=None,
    feedback_history=None,
    cfg=None,
    transport=None,
    progress_cb=None,
):
    """Incrementally refine an existing weekly schedule using Gemini (text + optional photos + feedback history)
    with deterministic Python validation and 1 automatic self-repair turn if any hard rule is violated."""
    def _stage(msg):
        if callable(progress_cb):
            progress_cb(msg)

    pool_norm = "production" if str(pool or "").lower() == "production" else "retail"
    validator = validate_production_schedule if pool_norm == "production" else validate_schedule
    by_emp = {p["employee_no"]: p for p in staff_profiles}
    ordered_isos = [d.isoformat() for d in week_dates]

    inline_parts = []
    allowed_img_mimes = IMAGE_MIMES | {"application/pdf"}
    for idx, item in enumerate(reference_images or []):
        raw = item.get("bytes") if isinstance(item, dict) else None
        if not raw:
            continue
        fname = str((item.get("filename") if isinstance(item, dict) else "") or f"roster_{idx + 1}.jpg")
        mime = str((item.get("mime_type") if isinstance(item, dict) else "") or "")
        inline_parts.append(
            prepare_inline_part(raw, fname, mime, allowed_mimes=allowed_img_mimes, max_image_edge=3000)
        )

    def _schedule_matrix(shifts_list):
        m = {}
        for row in shifts_list or []:
            emp = str(row.get("employee_no") or "").strip()
            iso = str(row.get("work_date") or "").strip()[:10]
            txt = normalize_shift_text(row.get("shift_text") or "")
            if emp not in by_emp or iso not in ordered_isos or not txt:
                continue
            if is_leave_text(txt):
                m.setdefault(emp, {})[iso[5:]] = txt
            else:
                sc = str(row.get("shop_code") or "").strip()
                tag = f"{sc}:" if sc and sc != by_emp[emp].get("home_shop") else ""
                sp = f"/{row['split_shop']}-{row.get('split_end') or ''}" if row.get("split_shop") else ""
                m.setdefault(emp, {})[iso[5:]] = f"{tag}{txt}{sp}"
        return m

    special_leaves = [
        f"{r['employee_no']}@{r['work_date']}:{r['shift_text']}"
        for r in (existing_shifts or [])
        if r.get("shift_text") and is_leave_text(r["shift_text"]) and ("休假" not in r["shift_text"])
    ]
    shops_compact = {}
    for sc, rule in shop_rules.items():
        shops_compact[sc] = {
            "label": shop_label(sc) or sc,
            "short_token": sc.split("_")[0],
            "min_weekday": rule.get("min_weekday", 2),
            "min_sat": rule.get("min_sat", 2),
            "min_sun": rule.get("min_sun", 2),
            "min_ph": rule.get("min_ph", rule.get("min_sun", 2)),
            "weekday_slots": [sl.get("time") for sl in (rule.get("weekday_slots") or []) if sl.get("time")],
            "sat_slots": [sl.get("time") for sl in (rule.get("sat_slots") or []) if sl.get("time")],
            "sun_slots": [sl.get("time") for sl in (rule.get("sun_slots") or []) if sl.get("time")],
        }
    staff_compact = [
        {
            "employee_no": p["employee_no"],
            "name": p["display_name"],
            "roster_name": p["roster_name"],
            "is_pt": p["is_pt"],
            "home_shop": p["home_shop"],
            "cross_shop_history": p.get("cross_shop_history") or [],
            "is_recent_newcomer": bool(p.get("is_recent_newcomer", False)),
            "trained_polarities": p.get("trained_polarities") or ["AM", "PM"],
            "prev_streak_end": p.get("prev_streak_end") or {},
            "rest_remaining": (p.get("balance") or {}).get("rest_remaining"),
            "ot_balance": (p.get("balance") or {}).get("ot_balance"),
        }
        for p in staff_profiles
    ]

    base_payload = {
        "pool": pool_norm,
        "dates": [{"date": d["date"], "weekday": d["weekday_zh"], "day_type": d["day_type"], "label": d["label"]} for d in holiday_ctx["days"]],
        "shops": shops_compact,
        "staff": staff_compact,
        "avoid_pairs": [list(pair) for pair in load_avoid_pairs(pool_norm)],
        "locked_special_leaves": special_leaves,
        "previous_rounds": [
            {
                "round": h.get("round"),
                "ts": h.get("ts", ""),
                "note": h.get("note", ""),
                "changes": (h.get("changes_zh") or [])[:10],
            }
            for h in (feedback_history or [])[-6:]
        ],
        "current_schedule": _schedule_matrix(existing_shifts),
        "new_instructions": str(user_instructions or "").strip(),
    }

    _stage("步驟 1/2：Google AI (gemini-helium) 正根據上輪更表、修正紀錄及新意見進行精準微調…")
    res1 = call_vertex_ai(
        system_instruction=INCREMENTAL_REFINE_SYSTEM,
        user_prompt=json.dumps(base_payload, ensure_ascii=False),
        inline_parts=inline_parts or None,
        expect_json=True,
        temperature=0.05 if inline_parts else 0.15,
        max_output_tokens=16384,
        thinking_budget=4096 if inline_parts else 2048,
        thinking_level="MEDIUM" if inline_parts else "LOW",
        cfg=cfg,
        transport=transport,
    )
    parsed1 = res1.get("parsed") or {}
    model_used = res1.get("model") or "gemini-helium"
    all_summaries = [str(x).strip() for x in (parsed1.get("changes_summary_zh") or []) if str(x).strip()]
    unclear_items = _normalize_unclear_items(parsed1.get("unclear_items"))
    verdict_zh = str(parsed1.get("verdict_zh") or "").strip()

    patched_shifts, changed_cnt = _apply_patch_edits(
        existing_shifts,
        parsed1.get("edits") or [],
        parsed1.get("clear_cells") or [],
        week_dates=week_dates,
        staff_profiles=staff_profiles,
        shop_rules=shop_rules,
        pool=pool_norm,
    )
    # Treat every explicit manager-requested edit from Turn 1 as boss-locked so neither the validator's
    # PM->AM check nor an automatic repair pass can ever revert or overpower the boss's decision!
    patched_by_key = {(s["employee_no"], s["work_date"]): s for s in patched_shifts}
    boss_locked = {}
    boss_cleared = set()
    for item in parsed1.get("edits") or []:
        if isinstance(item, dict):
            k = (str(item.get("employee_no") or "").strip(), str(item.get("work_date") or "").strip()[:10])
            if k in patched_by_key:
                boss_locked[k] = dict(patched_by_key[k])
    for item in parsed1.get("clear_cells") or []:
        if isinstance(item, dict):
            k = (str(item.get("employee_no") or "").strip(), str(item.get("work_date") or "").strip()[:10])
            if k[0] and k[1]:
                boss_cleared.add(k)

    val = validator(
        patched_shifts,
        week_dates=week_dates,
        staff_profiles=staff_profiles,
        locked_cells=boss_locked,
        shop_rules=shop_rules,
        holiday_ctx=holiday_ctx,
    )

    retried = False
    if val["critical"]:
        _stage("步驟 2/2：偵測到人手／連更衝突，正自動請 AI 最小幅度補位修復（保留主管全部指定修改）…")
        repair_payload = dict(base_payload)
        repair_payload["current_schedule"] = _schedule_matrix(patched_shifts)
        repair_payload["boss_locked_cells"] = [
            f"{e}@{d}:{r['shop_code']}:{r['shift_text']}" for (e, d), r in sorted(boss_locked.items())
        ]
        repair_payload["repair_required_violations"] = val["critical"]
        repair_payload["new_instructions"] = (
            "Your previous incremental edits produced these hard-rule violations. "
            "Fix ONLY these violations by adjusting OTHER non-boss cells. "
            "NEVER modify or revert any cell listed in `boss_locked_cells` (the manager's explicit decisions overpower all rules)."
        )
        try:
            res2 = call_vertex_ai(
                system_instruction=INCREMENTAL_REFINE_SYSTEM,
                user_prompt=json.dumps(repair_payload, ensure_ascii=False),
                expect_json=True,
                temperature=0.1,
                max_output_tokens=16384,
                thinking_budget=2048,
                thinking_level="LOW",
                cfg=cfg,
                transport=transport,
            )
            parsed2 = res2.get("parsed") or {}
            # Strip any repair edits that attempt to touch boss_locked / boss_cleared cells
            safe_rep_edits = [
                it for it in (parsed2.get("edits") or [])
                if isinstance(it, dict)
                and (str(it.get("employee_no") or "").strip(), str(it.get("work_date") or "").strip()[:10]) not in boss_locked
                and (str(it.get("employee_no") or "").strip(), str(it.get("work_date") or "").strip()[:10]) not in boss_cleared
            ]
            safe_rep_clears = [
                it for it in (parsed2.get("clear_cells") or [])
                if isinstance(it, dict)
                and (str(it.get("employee_no") or "").strip(), str(it.get("work_date") or "").strip()[:10]) not in boss_locked
            ]
            repaired_shifts, extra_cnt = _apply_patch_edits(
                patched_shifts,
                safe_rep_edits,
                safe_rep_clears,
                week_dates=week_dates,
                staff_profiles=staff_profiles,
                shop_rules=shop_rules,
                pool=pool_norm,
            )
            val2 = validator(
                repaired_shifts,
                week_dates=week_dates,
                staff_profiles=staff_profiles,
                locked_cells=boss_locked,
                shop_rules=shop_rules,
                holiday_ctx=holiday_ctx,
            )
            if len(val2["critical"]) < len(val["critical"]) or (
                len(val2["critical"]) == len(val["critical"]) and len(val2["warnings"]) < len(val["warnings"])
            ):
                patched_shifts = repaired_shifts
                val = val2
                changed_cnt += extra_cnt
                retried = True
                for s_ln in (parsed2.get("changes_summary_zh") or []):
                    s_clean = str(s_ln).strip()
                    if s_clean and s_clean not in all_summaries:
                        all_summaries.append(s_clean)
                if parsed2.get("verdict_zh"):
                    verdict_zh = str(parsed2["verdict_zh"]).strip()
        except Exception:
            pass

    return {
        "shifts": patched_shifts,
        "validation": val,
        "model": f"Gemini Incremental Refine ({model_used}) + Python Validator",
        "retried": retried,
        "changed_cell_count": changed_cnt,
        "changes_summary_zh": all_summaries,
        "unclear_items": unclear_items,
        "verdict_zh": verdict_zh,
    }


NOTE_PARSER_SYSTEM = """You translate a Hong Kong bakery scheduler's Cantonese/Chinese weekly notes into compact JSON scheduling constraints.
Use ONLY employee_no values from `staff`, shop_code values from `shops`, and ISO dates from `dates`.
Return STRICT JSON ONLY:
{
  "force_off": [{"employee_no": "R001", "work_date": "2026-12-30", "leave": "休假"}],
  "force_shift": [{"employee_no": "R002", "work_date": "2026-12-31", "shop_code": "S1_Retail", "shift_text": "08:15-17:45"}],
  "pt_available": [{"employee_no": "RPT013", "work_date": "2026-12-28", "shop_code": "S2_Retail", "shift_text": "15:45-21:45"}],
  "pt_exact_schedule": ["RPT013"],
  "extra_headcount": [{"shop_code": "S1_Retail", "work_date": "2027-01-01", "delta": 1}],
  "prefer_extra_off": ["R015"],
  "avoid_pairs": [["R001", "R002"]],
  "notes_parsed_zh": ["簡短確認已讀懂的特別要求"]
}
Rules:
- If a note says a PT staff is unavailable on a specific day, put them in `force_off`.
- If a note reports a PT staff's available shifts for the week (e.g. "兼職甲可返一二四 08:30-21:15"), put those shifts in `pt_available` (flexible — solver prefers using all helpful offers and skips truly redundant overlaps) AND add their employee_no to `pt_exact_schedule` so no extra days are auto-added. Use `force_shift` only when the user explicitly insists a PT MUST work that shift.
- Omit empty arrays or keep them []."""

IMAGE_MODIFICATION_SYSTEM = """You are an expert Hong Kong bakery roster operations assistant reading one or more uploaded photos/screenshots/PDFs of a weekly shift roster that a manager marked up with handwritten edits, pen circles, arrows, strikeouts, highlights, or margin notes (often on top of an earlier printed/exported roster version).

Use ONLY `employee_no` values from `staff`, `shop_code` values from `shops`, and ISO dates from `dates`.
Match staff names flexibly by Chinese full name, English nickname, or `roster_name`. Match shop tokens (e.g. short shop codes or Chinese shop labels) back to the exact `shop_code` in `shops`.
Normalize shift times to `HH:MM-HH:MM` (24h format, e.g. `08:15-17:45`, `12:15-21:45`, `06:00-15:30`). For half-day splits across two shops (e.g. `09:45-15:45 / S2 -21:45`), set `shop_code` to the first shop, `shift_text` to the first leg (`09:45-15:45`), `split_shop` to the second shop's `shop_code`, and `split_end` to `21:45`.
Normalize leave labels to standard Chinese tokens (`休假`, `年假`, `病假`, `勞工假`, `生日假`, `無薪假`, `補假`).

MODE BEHAVIOR (check `mode` in the user payload):
1. When `mode == "rebalance"`:
   - Carefully inspect ALL handwritten annotations, red/blue/black pen marks, crossed-out cells, arrows, circled changes, margin notes, and any differences the user asked to follow in `user_instructions`.
   - Extract EVERY explicit adjustment or override requested into `force_off`, `force_shift` (with `shop_code`, `shift_text`, optional `split_shop`/`split_end`), `clear_cells` (for crossed-out PT or deleted cells), `pt_available`, `extra_headcount`, `prefer_extra_off`, and `avoid_pairs`.
   - Leave `full_shifts` empty (`[]`) in `rebalance` mode so the solver preserves all marked overrides and automatically balances the remaining un-marked cells.
2. When `mode == "exact_image"`:
   - Transcribe the ENTIRE visible roster table from the uploaded image(s)/PDF(s), APPLYING all handwritten edits, strikeouts, arrows, and margin corrections on top of the printed text so `full_shifts` represents the exact final schedule intended by the manager for every staff row visible in the image(s).
   - If a cell in the image was crossed out / left blank (especially for PT staff), include it in `clear_cells`.
   - Do NOT invent cells for stores or staff that are NOT visible in the uploaded image(s).

Always fill `image_changes_zh` with clear, concise Hong Kong Traditional Chinese bullet strings summarizing every handwritten edit / adjustment you clearly recognized from the image(s) (mentioning staff name, date `MM-DD`, and the exact new shift/shop/leave), so the scheduler can verify accuracy at a glance!

CRITICAL BOSS-OVERRIDE RULE (HIGHEST PRIORITY):
- The manager (boss) OVERPOWERS ALL scheduling rules. Every explicit shift, shop transfer, leave, or deletion she wrote on the uploaded photo(s) or in `user_instructions` MUST be extracted verbatim — even if it breaks cross-shop history, polarity lock, newcomer training lock, `PM -> AM` turnaround, consecutive workday limits, avoid-pairs, or daily headcount targets!
- NEVER refuse, omit, or "correct" a clear change the manager explicitly wrote.

CRITICAL ANTI-GUESSING RULE (VERY IMPORTANT):
- Read the uploaded table systematically ROW BY ROW and COLUMN BY COLUMN (verify the exact date column header and staff row name before recording any edit!).
- NEVER blindly guess blurry, illegible, ambiguous, partially cropped, or conflicting handwriting, arrows, or strikeouts!
- If ANY mark or cell is unclear or could mean more than one thing, DO NOT include a guessed edit for it in `force_off` / `force_shift` / `full_shifts` / `clear_cells`. Instead, add an entry to `unclear_items` explaining clearly what you see and asking the user a specific Cantonese question!

Return STRICT JSON ONLY:
{
  "force_off": [{"employee_no": "R001", "work_date": "2026-12-30", "leave": "休假"}],
  "force_shift": [{"employee_no": "R002", "work_date": "2026-12-31", "shop_code": "S1_Retail", "shift_text": "08:15-17:45", "split_shop": "", "split_end": ""}],
  "clear_cells": [{"employee_no": "RPT001", "work_date": "2027-01-03"}],
  "full_shifts": [{"employee_no": "R002", "work_date": "2026-12-28", "shop_code": "S1_Retail", "shift_text": "08:15-17:45", "split_shop": "", "split_end": ""}],
  "pt_available": [],
  "pt_exact_schedule": [],
  "extra_headcount": [],
  "prefer_extra_off": [],
  "avoid_pairs": [],
  "unclear_items": [
    {"staff_label": "員工姓名", "work_date": "2026-12-31", "what_ai_saw": "簡述圖片上睇到但唔確定嘅筆跡或箭嘴", "question_zh": "請向用戶發問嘅具體問題（廣東話）"}
  ],
  "image_changes_zh": ["簡短列出從圖片清晰識別到的每一項修改"],
  "notes_parsed_zh": ["如同時有文字備註，簡短列出已讀懂的要求"]
}"""

INCREMENTAL_REFINE_SYSTEM = """You are an expert Hong Kong bakery roster scheduler performing an INCREMENTAL MODIFICATION on an EXISTING weekly roster (`current_schedule`) based on the manager's latest feedback (`new_instructions` and/or uploaded marked-up roster photos/PDFs) AND all earlier feedback rounds (`previous_rounds`).

CORE PRINCIPLE — BOSS OVERRIDE + MINIMAL TARGETED EDITS (DO NOT RESHUFFLE FROM SCRATCH!):
- BOSS OVERRIDE (HIGHEST PRIORITY): The manager is the boss and OVERPOWERS ALL scheduling rules! Every explicit shift, shop transfer, leave, or deletion she requested (in `new_instructions` or marked on uploaded photos) MUST be applied verbatim — even if it overrides cross-shop history, polarity locks, newcomer training locks, `PM -> AM` rules, streak limits, avoid-pairs, locked special leaves, or daily headcount targets. NEVER refuse, dilute, or revert a cell she explicitly asked for!
- Preserve EVERY cell of `current_schedule` that is NOT affected by the manager's new feedback or knock-on coverage fixes.
- Remember all constraints and fixes from `previous_rounds` so you NEVER undo what the manager already corrected in earlier iterations!
- After applying the manager's exact changes verbatim, make ONLY the minimum necessary knock-on adjustments on OTHER non-boss cells so operational rules stay as healthy as possible:
  1. Every shop meets its daily minimum headcount, >= 1 AM opener (for retail) or required early 06:00 slots (for production), and required PM closers.
  2. Retail ONLY: Avoid creating a Night -> Morning (`PM -> AM`) turnaround on non-boss cells (`AM -> PM` IS allowed).
  3. On non-boss knock-on moves, keep staff within their `home_shop` or `cross_shop_history` (and allowed polarities).
  4. Never modify `locked_special_leaves` (年假/病假/勞工假/生日假) or `boss_locked_cells` unless the manager explicitly asked to change them.
  5. Keep consecutive workdays <= 6 whenever possible, keep multi-day rests consecutive when practical, and respect soft `avoid_pairs`.
  6. Never schedule inactive/unreported PT staff unless the manager explicitly asks.

Use ONLY `employee_no` from `staff`, `shop_code` from `shops`, and ISO dates from `dates`.
Normalize working shifts to `HH:MM-HH:MM` (24h). For half-day splits across two shops, set `shop_code` to shop 1, `shift_text` to leg 1, `split_shop` to shop 2, `split_end` to final end time. For leave, use standard labels (`休假`, `年假`, `病假`, `勞工假`, `生日假`, `無薪假`).

Output ONLY the cells that CHANGE in `edits` (plus any removed cells in `clear_cells`). Do NOT output unchanged cells!

CRITICAL ANTI-GUESSING RULE (WHEN READING UPLOADED PHOTOS OR AMBIGUOUS NOTES):
- Verify the exact staff row name and date column header for every single handwritten mark, arrow, or strikeout.
- NEVER blindly guess blurry, illegible, ambiguous, or conflicting marks on an uploaded image!
- Put every unclear/ambiguous item into `unclear_items` with a clear Cantonese question explaining what you see and what needs confirmation, and do NOT guess an edit for that cell.

Return STRICT JSON ONLY:
{
  "edits": [
    {"employee_no": "R001", "work_date": "2026-12-30", "shop_code": "S1_Retail", "shift_text": "休假", "split_shop": "", "split_end": "", "reason_zh": "按主管意見改休假"}
  ],
  "clear_cells": [{"employee_no": "RPT001", "work_date": "2027-01-03"}],
  "unclear_items": [
    {"staff_label": "員工姓名", "work_date": "2026-12-31", "what_ai_saw": "簡述圖片上唔確定嘅筆跡", "question_zh": "請問該格應該點排？"}
  ],
  "changes_summary_zh": [
    "簡短清晰列出今輪改動了哪幾格（員工、日期、新班次及原因）"
  ],
  "verdict_zh": "1-2句總結今輪微調結果（如有唔確定嘅位置，清楚提醒用戶先確認）。"
}"""

OPTIMALITY_REVIEW_SYSTEM = """You are a senior Hong Kong retail bakery operations director reviewing a proposed 7-day 5-shop roster generated by a deterministic solver.
Your job is to evaluate whether the schedule is OPTIMAL in real-world operations and suggest up to 6 targeted, high-value tweaks ONLY if they clearly improve the schedule WITHOUT breaking hard rules.

PRIORITY HIERARCHY TO JUDGE BY:
1. Store manpower & opening/closing coverage first (every shop meets weekday/Sat/Sun/PH targets; full-day or half-day cross-shop subs are welcome).
2. Shift continuity (Morning -> Night / AM -> PM is allowed with ~18h rest, but NEVER flip Night -> Morning / PM -> AM mid-streak without a rest day!) & fair weekly rest (ideally >=1 rest day per FT staff, grouping double rest days consecutively whenever possible).
3. Once manpower is satisfied: smooth OT compensation (keeping exact opening/closing hours), fair consecutive double days off (max 2 auto rest days/week spread evenly across local staff — give priority to colleagues who did NOT have double rest days or annual leave last week, avoid giving recent newcomers (<1 month employed) double days off, and ONLY grant 3 days off when ALL stores smoothly meet daily manpower targets and other local staff are not stuck at 1 rest day), and weekly AM<->PM rotation.

HARD RULES FOR ANY `recommended_tweaks`:
- NEVER modify any cell listed in `locked_cells`.
- NEVER move an employee to a shop outside their `home` or recent `cross_shop_history` (or assign a polarity outside their `cross_shop_polarities`, e.g. PM-only visitors must never open AM at a visited store!).
- NEVER assign an untrained polarity to a recent newcomer (`is_recent_newcomer` must stay within `trained_polarities`) or give them double rest days.
- NEVER schedule unreported/inactive PT staff (`recent_work_days == 0`).
- NEVER create a Night -> Morning (`PM -> AM`) mid-streak flip without a rest day, or leave a shop below its minimum headcount. (Morning -> Night `AM -> PM` IS allowed.)
- Respect soft `avoid_pairs` (same shop on opposite AM/PM shifts is fine; avoid same-shop + same-shift overlap unless manpower requires it).
- If `remaining_issues` is non-empty (e.g. a 7-day work streak warning or coverage gap), PRIORITIZE outputting `recommended_tweaks` that cleanly resolve those issues BEFORE the schedule is shown to the user! Partial-hour / half-day split transfers (`split_shop` + `split_end`, e.g. 4-5.5h at Shop A then 5-5.5h closing Shop B) are welcome for eligible travelers.
- Otherwise only include a tweak if it genuinely makes the schedule noticeably better (e.g. smarter cross-shop swap among eligible travelers, grouping 2 rest days consecutively, or a cleaner OT comp). If already optimal, return `"recommended_tweaks": []`.

OUTPUT STRICT JSON ONLY (concise Traditional Chinese / Hong Kong Cantonese):
{
  "optimality_score": 90,
  "verdict_zh": "2-3句專業總評：這份更表是否已達最優化、人手與補鐘平衡如何。",
  "strengths_zh": ["做得好的重點1", "做得好的重點2"],
  "suggestions_zh": ["若經理手動微調可考慮的實務建議（如無可留空）"],
  "recommended_tweaks": [
    {"employee_no": "R001", "work_date": "2026-12-30", "shop_code": "S1_Retail", "shift_text": "休假", "reason": "簡短原因"}
  ]
}"""


def parse_cantonese_notes_with_ai(
    user_instructions,
    *,
    week_dates,
    staff_profiles,
    shop_rules,
    holiday_ctx,
    feedback_history=None,
    cfg=None,
    transport=None,
):
    """Use Vertex AI (fast ~1.5s call) to parse Mom's Cantonese notes into structured solver constraints."""
    text = str(user_instructions or "").strip()
    if not text:
        return {}, "python-solver"

    compact_payload = {
        "dates": [{"date": d["date"], "weekday": d["weekday_zh"], "label": d["label"]} for d in holiday_ctx["days"]],
        "shops": [{"shop_code": c, "label": shop_label(c) or c} for c in shop_rules],
        "staff": [
            {
                "employee_no": p["employee_no"],
                "name": p["display_name"],
                "is_pt": p["is_pt"],
                "home_shop": p["home_shop"],
            }
            for p in staff_profiles
        ],
        "previous_rounds": [
            {"round": h.get("round"), "note": h.get("note", ""), "changes": (h.get("changes_zh") or [])[:8]}
            for h in (feedback_history or [])[-5:]
        ],
        "user_instructions": text,
    }
    res = call_vertex_ai(
        system_instruction=NOTE_PARSER_SYSTEM,
        user_prompt=json.dumps(compact_payload, ensure_ascii=False),
        expect_json=True,
        temperature=0.1,
        max_output_tokens=16384,
        thinking_budget=1024,
        thinking_level="LOW",
        cfg=cfg,
        transport=transport,
    )
    parsed = res.get("parsed") or {}
    return parsed, res.get("model") or "gemini-helium"


def parse_roster_images_with_ai(
    reference_images,
    *,
    week_dates,
    staff_profiles,
    shop_rules,
    holiday_ctx,
    current_shifts=None,
    user_instructions="",
    feedback_history=None,
    image_mode="rebalance",
    pool="retail",
    cfg=None,
    transport=None,
):
    """Use multimodal Vertex AI (Gemini Vision) to read marked-up roster photos/PDFs and extract edits."""
    inline_parts = []
    allowed_img_mimes = IMAGE_MIMES | {"application/pdf"}
    for idx, item in enumerate(reference_images or []):
        raw = item.get("bytes") if isinstance(item, dict) else None
        if not raw:
            continue
        fname = str((item.get("filename") if isinstance(item, dict) else "") or f"roster_{idx + 1}.jpg")
        mime = str((item.get("mime_type") if isinstance(item, dict) else "") or "")
        inline_parts.append(
            prepare_inline_part(
                raw,
                fname,
                mime,
                allowed_mimes=allowed_img_mimes,
                max_image_edge=3000,
            )
        )
    if not inline_parts:
        return {}, "python-solver"

    by_emp = {p["employee_no"]: p for p in staff_profiles}
    cur_matrix = {}
    for row in current_shifts or []:
        emp = str(row.get("employee_no") or "").strip()
        iso = str(row.get("work_date") or "").strip()[:10]
        txt = normalize_shift_text(row.get("shift_text") or "")
        if not emp or emp not in by_emp or not iso or not txt:
            continue
        if is_leave_text(txt):
            val = txt
        else:
            sc = str(row.get("shop_code") or "").strip()
            tag = f"{sc}:" if sc and sc != by_emp[emp].get("home_shop") else ""
            sp = f"/{row['split_shop']}-{row.get('split_end') or ''}" if row.get("split_shop") else ""
            val = f"{tag}{txt}{sp}"
        cur_matrix.setdefault(emp, {})[iso[5:]] = val

    compact_payload = {
        "mode": "exact_image" if image_mode == "exact_image" else "rebalance",
        "pool": str(pool or "retail"),
        "dates": [{"date": d["date"], "weekday": d["weekday_zh"], "label": d["label"]} for d in holiday_ctx["days"]],
        "shops": [
            {
                "shop_code": c,
                "label": shop_label(c) or c,
                "short_token": c.split("_")[0],
            }
            for c in shop_rules
        ],
        "staff": [
            {
                "employee_no": p["employee_no"],
                "name": p["display_name"],
                "roster_name": p["roster_name"],
                "is_pt": p["is_pt"],
                "home_shop": p["home_shop"],
            }
            for p in staff_profiles
        ],
        "current_schedule": cur_matrix,
        "previous_rounds": [
            {"round": h.get("round"), "note": h.get("note", ""), "changes": (h.get("changes_zh") or [])[:8]}
            for h in (feedback_history or [])[-5:]
        ],
        "user_instructions": str(user_instructions or "").strip(),
    }
    res = call_vertex_ai(
        system_instruction=IMAGE_MODIFICATION_SYSTEM,
        user_prompt=json.dumps(compact_payload, ensure_ascii=False),
        inline_parts=inline_parts,
        expect_json=True,
        temperature=0.05,
        max_output_tokens=16384,
        thinking_budget=4096,
        thinking_level="MEDIUM",
        cfg=cfg,
        transport=transport,
    )
    parsed = res.get("parsed") or {}
    return parsed, res.get("model") or "gemini-helium"


def _normalize_unclear_items(raw_items):
    out = []
    for it in raw_items or []:
        if isinstance(it, str) and it.strip():
            out.append({"staff_label": "", "work_date": "", "what_ai_saw": "", "question_zh": it.strip()})
        elif isinstance(it, dict):
            q = str(it.get("question_zh") or it.get("question") or "").strip()
            saw = str(it.get("what_ai_saw") or it.get("detail") or "").strip()
            if not q and not saw:
                continue
            out.append({
                "staff_label": str(it.get("staff_label") or it.get("employee_no") or "").strip(),
                "work_date": str(it.get("work_date") or "").strip()[:10],
                "what_ai_saw": saw,
                "question_zh": q or f"請確認：{saw}",
            })
    return out


def _apply_image_overrides_to_locked(locked_cells, constraints, staff_profiles, shop_rules, week_dates, *, pt_offers=None):
    """Sync explicit image overrides (`clear_cells`, `force_off`, `force_shift`) into locked_cells & pt_offers
    so manager marks from the uploaded photo are never reverted by earlier DB cells."""
    by_emp = {p["employee_no"]: p for p in staff_profiles}
    valid_isos = {d.isoformat() for d in week_dates}
    updated_locked = dict(locked_cells or {})
    blocked_pt_keys = set()

    for item in constraints.get("clear_cells") or []:
        if not isinstance(item, dict):
            continue
        emp = str(item.get("employee_no") or "").strip()
        iso = str(item.get("work_date") or "").strip()[:10]
        if emp in by_emp and iso in valid_isos:
            updated_locked.pop((emp, iso), None)
            blocked_pt_keys.add((emp, iso))

    for item in constraints.get("force_off") or []:
        if not isinstance(item, dict):
            continue
        item["override"] = True
        emp = str(item.get("employee_no") or "").strip()
        iso = str(item.get("work_date") or "").strip()[:10]
        if emp in by_emp and iso in valid_isos:
            blocked_pt_keys.add((emp, iso))
            if by_emp[emp]["is_pt"]:
                updated_locked.pop((emp, iso), None)
            else:
                leave_txt = str(item.get("leave") or "休假").strip()
                if not is_leave_text(leave_txt):
                    leave_txt = "休假"
                updated_locked[(emp, iso)] = {
                    "employee_no": emp,
                    "work_date": iso,
                    "shop_code": by_emp[emp]["home_shop"],
                    "shift_text": leave_txt,
                    "split_shop": "",
                    "split_end": "",
                    "note": "",
                }

    for item in constraints.get("force_shift") or []:
        if not isinstance(item, dict):
            continue
        item["override"] = True
        emp = str(item.get("employee_no") or "").strip()
        iso = str(item.get("work_date") or "").strip()[:10]
        sc = str(item.get("shop_code") or "").strip()
        stxt = normalize_shift_text(item.get("shift_text") or "")
        sp_shop = str(item.get("split_shop") or "").strip()
        sp_end = str(item.get("split_end") or "").strip()
        if sp_shop and sp_shop not in shop_rules:
            sp_shop, sp_end = "", ""
        if emp in by_emp and iso in valid_isos and sc in shop_rules and shift_hours(stxt, sp_end) > 0:
            blocked_pt_keys.add((emp, iso))
            updated_locked[(emp, iso)] = {
                "employee_no": emp,
                "work_date": iso,
                "shop_code": sc,
                "shift_text": stxt,
                "split_shop": sp_shop,
                "split_end": sp_end,
                "note": "",
            }

    filtered_pt = [
        off for off in (pt_offers or [])
        if (off.get("employee_no"), off.get("work_date")) not in blocked_pt_keys
    ]
    return updated_locked, filtered_pt


def _build_exact_image_shifts(parsed, existing_week, *, week_dates, staff_profiles, shop_rules, pool="retail"):
    """Build exact shift list from an uploaded roster photo (`image_mode == 'exact_image'`),
    preserving cells for any staff/dates not shown in the photo while applying all visible shifts & marks."""
    by_emp = {p["employee_no"]: p for p in staff_profiles}
    valid_isos = {d.isoformat() for d in week_dates}
    by_key = {}
    for row in existing_week or []:
        emp = str(row.get("employee_no") or "").strip()
        iso = str(row.get("work_date") or "").strip()[:10]
        txt = normalize_shift_text(row.get("shift_text") or "")
        if emp in by_emp and iso in valid_isos and txt:
            p = by_emp[emp]
            by_key[(emp, iso)] = {
                "employee_no": emp,
                "roster_name": p["roster_name"],
                "pool": pool,
                "home_shop": p["home_shop"] or str(row.get("shop_code") or ""),
                "work_date": iso,
                "shop_code": p["home_shop"] if is_leave_text(txt) else str(row.get("shop_code") or p["home_shop"]),
                "shift_text": txt,
                "split_shop": "" if is_leave_text(txt) else str(row.get("split_shop") or "").strip(),
                "split_end": "" if is_leave_text(txt) else str(row.get("split_end") or "").strip(),
                "note": str(row.get("note") or "").strip(),
            }

    for item in parsed.get("clear_cells") or []:
        if not isinstance(item, dict):
            continue
        emp = str(item.get("employee_no") or "").strip()
        iso = str(item.get("work_date") or "").strip()[:10]
        by_key.pop((emp, iso), None)

    def _put_row(emp, iso, sc, txt, sp_shop="", sp_end=""):
        if emp not in by_emp or iso not in valid_isos or not txt:
            return
        p = by_emp[emp]
        stxt = normalize_shift_text(txt)
        if is_leave_text(stxt):
            by_key[(emp, iso)] = {
                "employee_no": emp,
                "roster_name": p["roster_name"],
                "pool": pool,
                "home_shop": p["home_shop"],
                "work_date": iso,
                "shop_code": p["home_shop"],
                "shift_text": stxt,
                "split_shop": "",
                "split_end": "",
                "note": "" if ("休假" not in stxt) else "ai",
            }
            return
        target_sc = sc if sc in shop_rules else p["home_shop"]
        if target_sc not in shop_rules:
            return
        if sp_shop and sp_shop not in shop_rules:
            sp_shop, sp_end = "", ""
        if shift_hours(stxt, sp_end) <= 0:
            return
        by_key[(emp, iso)] = {
            "employee_no": emp,
            "roster_name": p["roster_name"],
            "pool": pool,
            "home_shop": p["home_shop"] or target_sc,
            "work_date": iso,
            "shop_code": target_sc,
            "shift_text": stxt,
            "split_shop": sp_shop,
            "split_end": sp_end,
            "note": "" if p["is_pt"] else "ai",
        }

    for item in parsed.get("full_shifts") or []:
        if isinstance(item, dict):
            _put_row(
                str(item.get("employee_no") or "").strip(),
                str(item.get("work_date") or "").strip()[:10],
                str(item.get("shop_code") or "").strip(),
                str(item.get("shift_text") or "").strip(),
                str(item.get("split_shop") or "").strip(),
                str(item.get("split_end") or "").strip(),
            )
    for item in parsed.get("force_off") or []:
        if isinstance(item, dict):
            emp = str(item.get("employee_no") or "").strip()
            iso = str(item.get("work_date") or "").strip()[:10]
            if emp in by_emp and by_emp[emp]["is_pt"]:
                by_key.pop((emp, iso), None)
            else:
                leave_txt = str(item.get("leave") or "休假").strip()
                if not is_leave_text(leave_txt):
                    leave_txt = "休假"
                _put_row(emp, iso, "", leave_txt)
    for item in parsed.get("force_shift") or []:
        if isinstance(item, dict):
            _put_row(
                str(item.get("employee_no") or "").strip(),
                str(item.get("work_date") or "").strip()[:10],
                str(item.get("shop_code") or "").strip(),
                str(item.get("shift_text") or "").strip(),
                str(item.get("split_shop") or "").strip(),
                str(item.get("split_end") or "").strip(),
            )

    return sorted(by_key.values(), key=lambda s: (s["work_date"], s["shop_code"], s["employee_no"]))


def _apply_patch_edits(base_shifts, edits, clear_cells, *, week_dates, staff_profiles, shop_rules, pool="retail"):
    """Apply incremental AI edits & cell clears onto `base_shifts`, preserving all untouched cells verbatim.

    Returns (updated_shifts, changed_count).
    """
    by_emp = {p["employee_no"]: p for p in staff_profiles}
    valid_isos = {d.isoformat() for d in week_dates}
    by_key = {}
    for row in base_shifts or []:
        emp = str(row.get("employee_no") or "").strip()
        iso = str(row.get("work_date") or "").strip()[:10]
        txt = normalize_shift_text(row.get("shift_text") or "")
        if emp in by_emp and iso in valid_isos and txt:
            p = by_emp[emp]
            by_key[(emp, iso)] = {
                "employee_no": emp,
                "roster_name": p["roster_name"],
                "pool": pool,
                "home_shop": p["home_shop"] or str(row.get("shop_code") or ""),
                "work_date": iso,
                "shop_code": p["home_shop"] if is_leave_text(txt) else str(row.get("shop_code") or p["home_shop"]),
                "shift_text": txt,
                "split_shop": "" if is_leave_text(txt) else str(row.get("split_shop") or "").strip(),
                "split_end": "" if is_leave_text(txt) else str(row.get("split_end") or "").strip(),
                "note": str(row.get("note") or "").strip(),
            }

    changed_keys = set()
    for item in clear_cells or []:
        if not isinstance(item, dict):
            continue
        emp = str(item.get("employee_no") or "").strip()
        iso = str(item.get("work_date") or "").strip()[:10]
        if (emp, iso) in by_key:
            by_key.pop((emp, iso), None)
            changed_keys.add((emp, iso))

    for item in edits or []:
        if not isinstance(item, dict):
            continue
        emp = str(item.get("employee_no") or "").strip()
        iso = str(item.get("work_date") or "").strip()[:10]
        txt = normalize_shift_text(item.get("shift_text") or "")
        if emp not in by_emp or iso not in valid_isos or not txt:
            continue
        p = by_emp[emp]
        prev = by_key.get((emp, iso))
        if is_leave_text(txt):
            new_row = {
                "employee_no": emp,
                "roster_name": p["roster_name"],
                "pool": pool,
                "home_shop": p["home_shop"],
                "work_date": iso,
                "shop_code": p["home_shop"],
                "shift_text": txt,
                "split_shop": "",
                "split_end": "",
                "note": "" if ("休假" not in txt) else "ai",
            }
        else:
            sc = str(item.get("shop_code") or p["home_shop"] or "").strip()
            if sc not in shop_rules:
                continue
            sp_shop = str(item.get("split_shop") or "").strip()
            sp_end = str(item.get("split_end") or "").strip()
            if sp_shop and sp_shop not in shop_rules:
                sp_shop, sp_end = "", ""
            if shift_hours(txt, sp_end) <= 0:
                continue
            new_row = {
                "employee_no": emp,
                "roster_name": p["roster_name"],
                "pool": pool,
                "home_shop": p["home_shop"] or sc,
                "work_date": iso,
                "shop_code": sc,
                "shift_text": txt,
                "split_shop": sp_shop,
                "split_end": sp_end,
                "note": "" if p["is_pt"] else "ai",
            }
        if (
            prev is None
            or prev["shop_code"] != new_row["shop_code"]
            or prev["shift_text"] != new_row["shift_text"]
            or prev.get("split_shop", "") != new_row.get("split_shop", "")
            or prev.get("split_end", "") != new_row.get("split_end", "")
        ):
            changed_keys.add((emp, iso))
        by_key[(emp, iso)] = new_row

    out = sorted(by_key.values(), key=lambda s: (s["work_date"], s["shop_code"], s["employee_no"]))
    return out, len(changed_keys)


def refine_schedule_with_ai(
    existing_shifts,
    *,
    week_dates,
    staff_profiles,
    shop_rules,
    holiday_ctx,
    pool="retail",
    user_instructions="",
    reference_images=None,
    feedback_history=None,
    cfg=None,
    transport=None,
    progress_cb=None,
):
    """Incrementally refine an existing weekly schedule using Gemini (text + optional photos + feedback history)
    with deterministic Python validation and 1 automatic self-repair turn if any hard rule is violated."""
    def _stage(msg):
        if callable(progress_cb):
            progress_cb(msg)

    pool_norm = "production" if str(pool or "").lower() == "production" else "retail"
    validator = validate_production_schedule if pool_norm == "production" else validate_schedule
    by_emp = {p["employee_no"]: p for p in staff_profiles}
    ordered_isos = [d.isoformat() for d in week_dates]

    inline_parts = []
    allowed_img_mimes = IMAGE_MIMES | {"application/pdf"}
    for idx, item in enumerate(reference_images or []):
        raw = item.get("bytes") if isinstance(item, dict) else None
        if not raw:
            continue
        fname = str((item.get("filename") if isinstance(item, dict) else "") or f"roster_{idx + 1}.jpg")
        mime = str((item.get("mime_type") if isinstance(item, dict) else "") or "")
        inline_parts.append(
            prepare_inline_part(raw, fname, mime, allowed_mimes=allowed_img_mimes, max_image_edge=3000)
        )

    def _schedule_matrix(shifts_list):
        m = {}
        for row in shifts_list or []:
            emp = str(row.get("employee_no") or "").strip()
            iso = str(row.get("work_date") or "").strip()[:10]
            txt = normalize_shift_text(row.get("shift_text") or "")
            if emp not in by_emp or iso not in ordered_isos or not txt:
                continue
            if is_leave_text(txt):
                m.setdefault(emp, {})[iso[5:]] = txt
            else:
                sc = str(row.get("shop_code") or "").strip()
                tag = f"{sc}:" if sc and sc != by_emp[emp].get("home_shop") else ""
                sp = f"/{row['split_shop']}-{row.get('split_end') or ''}" if row.get("split_shop") else ""
                m.setdefault(emp, {})[iso[5:]] = f"{tag}{txt}{sp}"
        return m

    special_leaves = [
        f"{r['employee_no']}@{r['work_date']}:{r['shift_text']}"
        for r in (existing_shifts or [])
        if r.get("shift_text") and is_leave_text(r["shift_text"]) and ("休假" not in r["shift_text"])
    ]
    shops_compact = {}
    for sc, rule in shop_rules.items():
        shops_compact[sc] = {
            "label": shop_label(sc) or sc,
            "short_token": sc.split("_")[0],
            "min_weekday": rule.get("min_weekday", 2),
            "min_sat": rule.get("min_sat", 2),
            "min_sun": rule.get("min_sun", 2),
            "min_ph": rule.get("min_ph", rule.get("min_sun", 2)),
            "weekday_slots": [sl.get("time") for sl in (rule.get("weekday_slots") or []) if sl.get("time")],
            "sat_slots": [sl.get("time") for sl in (rule.get("sat_slots") or []) if sl.get("time")],
            "sun_slots": [sl.get("time") for sl in (rule.get("sun_slots") or []) if sl.get("time")],
        }
    staff_compact = [
        {
            "employee_no": p["employee_no"],
            "name": p["display_name"],
            "roster_name": p["roster_name"],
            "is_pt": p["is_pt"],
            "home_shop": p["home_shop"],
            "cross_shop_history": p.get("cross_shop_history") or [],
            "is_recent_newcomer": bool(p.get("is_recent_newcomer", False)),
            "trained_polarities": p.get("trained_polarities") or ["AM", "PM"],
            "prev_streak_end": p.get("prev_streak_end") or {},
            "rest_remaining": (p.get("balance") or {}).get("rest_remaining"),
            "ot_balance": (p.get("balance") or {}).get("ot_balance"),
        }
        for p in staff_profiles
    ]

    base_payload = {
        "pool": pool_norm,
        "dates": [{"date": d["date"], "weekday": d["weekday_zh"], "day_type": d["day_type"], "label": d["label"]} for d in holiday_ctx["days"]],
        "shops": shops_compact,
        "staff": staff_compact,
        "avoid_pairs": [list(pair) for pair in load_avoid_pairs(pool_norm)],
        "locked_special_leaves": special_leaves,
        "previous_rounds": [
            {
                "round": h.get("round"),
                "ts": h.get("ts", ""),
                "note": h.get("note", ""),
                "changes": (h.get("changes_zh") or [])[:10],
            }
            for h in (feedback_history or [])[-6:]
        ],
        "current_schedule": _schedule_matrix(existing_shifts),
        "new_instructions": str(user_instructions or "").strip(),
    }

    _stage("步驟 1/2：Google AI (gemini-helium) 正根據上輪更表、修正紀錄及新意見進行精準微調…")
    res1 = call_vertex_ai(
        system_instruction=INCREMENTAL_REFINE_SYSTEM,
        user_prompt=json.dumps(base_payload, ensure_ascii=False),
        inline_parts=inline_parts or None,
        expect_json=True,
        temperature=0.05 if inline_parts else 0.15,
        max_output_tokens=16384,
        thinking_budget=4096 if inline_parts else 2048,
        thinking_level="MEDIUM" if inline_parts else "LOW",
        cfg=cfg,
        transport=transport,
    )
    parsed1 = res1.get("parsed") or {}
    model_used = res1.get("model") or "gemini-helium"
    all_summaries = [str(x).strip() for x in (parsed1.get("changes_summary_zh") or []) if str(x).strip()]
    unclear_items = _normalize_unclear_items(parsed1.get("unclear_items"))
    verdict_zh = str(parsed1.get("verdict_zh") or "").strip()

    patched_shifts, changed_cnt = _apply_patch_edits(
        existing_shifts,
        parsed1.get("edits") or [],
        parsed1.get("clear_cells") or [],
        week_dates=week_dates,
        staff_profiles=staff_profiles,
        shop_rules=shop_rules,
        pool=pool_norm,
    )
    # Treat every explicit manager-requested edit from Turn 1 as boss-locked so neither the validator's
    # PM->AM check nor an automatic repair pass can ever revert or overpower the boss's decision!
    patched_by_key = {(s["employee_no"], s["work_date"]): s for s in patched_shifts}
    boss_locked = {}
    boss_cleared = set()
    for item in parsed1.get("edits") or []:
        if isinstance(item, dict):
            k = (str(item.get("employee_no") or "").strip(), str(item.get("work_date") or "").strip()[:10])
            if k in patched_by_key:
                boss_locked[k] = dict(patched_by_key[k])
    for item in parsed1.get("clear_cells") or []:
        if isinstance(item, dict):
            k = (str(item.get("employee_no") or "").strip(), str(item.get("work_date") or "").strip()[:10])
            if k[0] and k[1]:
                boss_cleared.add(k)

    val = validator(
        patched_shifts,
        week_dates=week_dates,
        staff_profiles=staff_profiles,
        locked_cells=boss_locked,
        shop_rules=shop_rules,
        holiday_ctx=holiday_ctx,
    )

    retried = False
    if val["critical"]:
        _stage("步驟 2/2：偵測到人手／連更衝突，正自動請 AI 最小幅度補位修復（保留主管全部指定修改）…")
        repair_payload = dict(base_payload)
        repair_payload["current_schedule"] = _schedule_matrix(patched_shifts)
        repair_payload["boss_locked_cells"] = [
            f"{e}@{d}:{r['shop_code']}:{r['shift_text']}" for (e, d), r in sorted(boss_locked.items())
        ]
        repair_payload["repair_required_violations"] = val["critical"]
        repair_payload["new_instructions"] = (
            "Your previous incremental edits produced these hard-rule violations. "
            "Fix ONLY these violations by adjusting OTHER non-boss cells. "
            "NEVER modify or revert any cell listed in `boss_locked_cells` (the manager's explicit decisions overpower all rules)."
        )
        try:
            res2 = call_vertex_ai(
                system_instruction=INCREMENTAL_REFINE_SYSTEM,
                user_prompt=json.dumps(repair_payload, ensure_ascii=False),
                expect_json=True,
                temperature=0.1,
                max_output_tokens=16384,
                thinking_budget=2048,
                thinking_level="LOW",
                cfg=cfg,
                transport=transport,
            )
            parsed2 = res2.get("parsed") or {}
            # Strip any repair edits that attempt to touch boss_locked / boss_cleared cells
            safe_rep_edits = [
                it for it in (parsed2.get("edits") or [])
                if isinstance(it, dict)
                and (str(it.get("employee_no") or "").strip(), str(it.get("work_date") or "").strip()[:10]) not in boss_locked
                and (str(it.get("employee_no") or "").strip(), str(it.get("work_date") or "").strip()[:10]) not in boss_cleared
            ]
            safe_rep_clears = [
                it for it in (parsed2.get("clear_cells") or [])
                if isinstance(it, dict)
                and (str(it.get("employee_no") or "").strip(), str(it.get("work_date") or "").strip()[:10]) not in boss_locked
            ]
            repaired_shifts, extra_cnt = _apply_patch_edits(
                patched_shifts,
                safe_rep_edits,
                safe_rep_clears,
                week_dates=week_dates,
                staff_profiles=staff_profiles,
                shop_rules=shop_rules,
                pool=pool_norm,
            )
            val2 = validator(
                repaired_shifts,
                week_dates=week_dates,
                staff_profiles=staff_profiles,
                locked_cells=boss_locked,
                shop_rules=shop_rules,
                holiday_ctx=holiday_ctx,
            )
            if len(val2["critical"]) < len(val["critical"]) or (
                len(val2["critical"]) == len(val["critical"]) and len(val2["warnings"]) < len(val["warnings"])
            ):
                patched_shifts = repaired_shifts
                val = val2
                changed_cnt += extra_cnt
                retried = True
                for s_ln in (parsed2.get("changes_summary_zh") or []):
                    s_clean = str(s_ln).strip()
                    if s_clean and s_clean not in all_summaries:
                        all_summaries.append(s_clean)
                if parsed2.get("verdict_zh"):
                    verdict_zh = str(parsed2["verdict_zh"]).strip()
        except Exception:
            pass

    return {
        "shifts": patched_shifts,
        "validation": val,
        "model": f"Gemini Incremental Refine ({model_used}) + Python Validator",
        "retried": retried,
        "changed_cell_count": changed_cnt,
        "changes_summary_zh": all_summaries,
        "unclear_items": unclear_items,
        "verdict_zh": verdict_zh,
    }


def review_schedule_with_ai(
    shifts,
    *,
    week_dates,
    staff_profiles,
    locked_cells,
    shop_rules,
    holiday_ctx,
    validation,
    user_instructions="",
    cfg=None,
    transport=None,
):
    """Stage 3: Fast Google AI optimality audit (~3-5s) + Python-verified safe auto-tweaks."""
    # Build ultra-compact per-staff schedule matrix (1 short string per staff = ~400 input tokens total!)
    ordered_isos = [d.isoformat() for d in week_dates]
    by_emp_date = {(s["employee_no"], s["work_date"]): s for s in shifts}
    staff_rows = []
    for p in staff_profiles:
        emp = p["employee_no"]
        delta = (validation.get("staff_deltas") or {}).get(emp) or {}
        bal = p.get("balance") or {}
        days_compact = {}
        for iso in ordered_isos:
            s = by_emp_date.get((emp, iso))
            if not s:
                continue
            if is_leave_text(s["shift_text"]):
                days_compact[iso[5:]] = s["shift_text"]
            else:
                tag = f"{s['shop_code']}:" if s["shop_code"] != p["home_shop"] else ""
                split = f"/{s['split_shop']}-{s['split_end']}" if s.get("split_shop") else ""
                days_compact[iso[5:]] = f"{tag}{s['shift_text']}{split}"
        staff_rows.append(
            {
                "emp": emp,
                "name": p["display_name"],
                "pt": p["is_pt"],
                "home": p["home_shop"],
                "cross_shop_history": p.get("cross_shop_history") or [],
                "recent_work_days": p.get("recent_work_days", 0),
                "last_pol": p["last_week_polarity"],
                "prev_week_off_days": p.get("prev_week_off_days", 0),
                "prev_week_had_double_or_al": bool(p.get("prev_week_had_double_or_al", False)),
                "is_recent_newcomer": bool(p.get("is_recent_newcomer", False)),
                "leave_date": str(p.get("leave_date") or ""),
                "trained_polarities": p.get("trained_polarities") or ["AM", "PM"],
                "cross_shop_polarities": {
                    k: (v.get("allowed_polarities") or [])
                    for k, v in (p.get("cross_shop_patterns") or {}).items()
                },
                "ot_before_after": [delta.get("ot_before", 0), delta.get("ot_after", 0)],
                "rest_before_after": [bal.get("rest_remaining"), delta.get("rest_after")],
                "week": days_compact,
            }
        )

    cov_compact = {}
    for (sc, iso), cov in sorted((validation.get("daily_coverage") or {}).items()):
        cov_compact.setdefault(sc, {})[iso[5:]] = f"{cov['count']}/{cov['min_target']}"

    payload = {
        "dates": [{"date": d["date"], "label": d["label"]} for d in holiday_ctx["days"]],
        "shop_coverage": cov_compact,
        "locked_cells": [f"{emp}@{iso}:{c['shift_text']}" for (emp, iso), c in (locked_cells or {}).items()],
        "avoid_same_shift_pairs": [list(pair) for pair in load_avoid_pairs("retail")],
        "remaining_issues": [*(validation.get("critical") or []), *(validation.get("warnings") or [])],
        "user_instructions": str(user_instructions or "").strip(),
        "schedule": staff_rows,
    }
    res = call_vertex_ai(
        system_instruction=OPTIMALITY_REVIEW_SYSTEM,
        user_prompt=json.dumps(payload, ensure_ascii=False),
        expect_json=True,
        temperature=0.2,
        max_output_tokens=16384,
        thinking_budget=1024,
        thinking_level="LOW",
        cfg=cfg,
        transport=transport,
    )
    parsed = res.get("parsed") or {}
    return parsed, res.get("model") or "gemini-helium"


def _apply_safe_ai_tweaks(
    shifts,
    tweaks,
    *,
    week_dates,
    staff_profiles,
    locked_cells,
    shop_rules,
    holiday_ctx,
    baseline_val,
):
    """Apply each AI-recommended tweak ONLY if Python validation proves zero hard-rule regressions."""
    by_emp = {p["employee_no"]: p for p in staff_profiles}
    valid_isos = {d.isoformat() for d in week_dates}
    current = [dict(s) for s in shifts]
    base_crit = len(baseline_val.get("critical") or [])
    base_warn = len(baseline_val.get("warnings") or [])
    applied_notes = []
    rejected_notes = []

    for tw in (tweaks or [])[:6]:
        if not isinstance(tw, dict):
            continue
        emp = str(tw.get("employee_no") or "").strip()
        iso = str(tw.get("work_date") or "").strip()[:10]
        sc = str(tw.get("shop_code") or "").strip()
        stxt = normalize_shift_text(tw.get("shift_text") or "")
        reason = str(tw.get("reason") or "").strip()
        if emp not in by_emp or iso not in valid_isos or not stxt:
            continue
        if (emp, iso) in (locked_cells or {}):
            rejected_notes.append(f"{by_emp[emp]['display_name']} {iso[5:]}（已鎖定，跳過）")
            continue
        if not is_leave_text(stxt) and (sc not in shop_rules or shift_hours(stxt) <= 0):
            continue
        p = by_emp[emp]
        if not is_leave_text(stxt):
            allowed_shops = {p["home_shop"], *(p.get("cross_shop_history") or [])}
            if sc not in allowed_shops:
                rejected_notes.append(f"{p['display_name']} {iso[5:]} → {shop_label(sc) or sc}（近兩月未曾調去該店，已保留原方案）")
                continue
            tw_pol = shift_polarity(stxt, str(tw.get("split_end") or "").strip())
            if p.get("is_recent_newcomer"):
                trained = set(p.get("trained_polarities") or [])
                if trained and (tw_pol == "LONG" or tw_pol not in trained):
                    rejected_notes.append(f"{p['display_name']} {iso[5:]}（入職未滿一個月，暫未學習該更份，已保留原方案）")
                    continue
            if sc != p["home_shop"]:
                pat_tw = (p.get("cross_shop_patterns") or {}).get(sc) or {}
                allowed_p = set(pat_tw.get("allowed_polarities") or [])
                if allowed_p and tw_pol in {"AM", "PM"} and tw_pol not in allowed_p and "LONG" not in allowed_p:
                    rejected_notes.append(f"{p['display_name']} {iso[5:]} → {shop_label(sc) or sc}（過往未於該店負責此更份，已保留原方案）")
                    continue
            if p["is_pt"] and p.get("recent_work_days", 1) == 0:
                rejected_notes.append(f"{p['display_name']}（近期無排班紀錄，已跳過）")
                continue

        trial = [dict(s) for s in current if not (s["employee_no"] == emp and s["work_date"] == iso)]
        trial.append(
            {
                "employee_no": emp,
                "roster_name": p["roster_name"],
                "pool": "retail",
                "home_shop": p["home_shop"] or sc,
                "work_date": iso,
                "shop_code": p["home_shop"] if is_leave_text(stxt) else sc,
                "shift_text": stxt,
                "split_shop": str(tw.get("split_shop") or "").strip() if not is_leave_text(stxt) else "",
                "split_end": str(tw.get("split_end") or "").strip() if not is_leave_text(stxt) else "",
                "note": "ai",
            }
        )
        trial_val = validate_schedule(
            trial,
            week_dates=week_dates,
            staff_profiles=staff_profiles,
            locked_cells=locked_cells,
            shop_rules=shop_rules,
            holiday_ctx=holiday_ctx,
        )
        if len(trial_val["critical"]) <= base_crit and len(trial_val["warnings"]) <= base_warn:
            current = trial
            base_crit = len(trial_val["critical"])
            base_warn = len(trial_val["warnings"])
            applied_notes.append(
                f"{p['display_name']} {iso[5:]} → {stxt}" + (f"（{reason}）" if reason else "")
            )
        else:
            rejected_notes.append(f"{p['display_name']} {iso[5:]} → {stxt}（會影響人手或連更規則，已保留原方案）")

    current.sort(key=lambda s: (s["work_date"], s["shop_code"], s["employee_no"]))
    return current, applied_notes, rejected_notes


def run_retail_ai_schedule(
    week_dates,
    people,
    *,
    staff_df=None,
    user_instructions="",
    reference_images=None,
    image_mode="rebalance",
    refine_existing=False,
    feedback_history=None,
    keep_existing_work=True,
    keep_regular_rest=True,
    selected_shops=None,
    exclude_employees=None,
    auto_fill_pt=False,
    flexible_pt=False,
    shop_rules=None,
    enable_ai_review=True,
    cfg=None,
    transport=None,
    progress_cb=None,
):
    """Execute 3-stage Hybrid Retail Scheduling:
    1. Stage 1 (if Cantonese notes provided): Fast Google AI note parser (~1.5s).
    2. Stage 2: Instant 6ms Deterministic Python multi-shop solver (100% hard-rule compliant).
    3. Stage 3: Fast Google AI optimality review (~3-5s) + Python-validated safe auto-tweaks.
    """
    def _stage(msg):
        if callable(progress_cb):
            progress_cb(msg)

    _stage("步驟 1/3：讀取所選分店規矩、歷史班表與系統休假／補鐘結餘…")
    retail_shops = pool_shops("retail")
    all_shop_codes = [c for c, _ in retail_shops]
    if selected_shops is not None:
        wanted = [c for c in all_shop_codes if c in set(selected_shops)]
        if not wanted:
            raise ValueError("請至少選擇 1 間要排班的分店。")
        shop_codes = wanted
    else:
        shop_codes = all_shop_codes

    if shop_rules is None:
        shop_rules = load_shop_rules("retail", shop_codes=shop_codes)
    else:
        shop_rules = {k: v for k, v in shop_rules.items() if k in set(shop_codes)}

    selected_set = set(shop_rules.keys())
    excluded_set = {str(e).strip() for e in (exclude_employees or []) if str(e).strip()}
    excluded_names = [
        p["display_name"] for p in people
        if p.get("pool") == "retail" and p.get("employee_no") in excluded_set
    ]
    retail_people = [
        p for p in people
        if p.get("pool") == "retail"
        and p.get("employee_no") not in excluded_set
        and (selected_shops is None or p.get("home_shop") in selected_set)
    ]
    if not retail_people:
        raise ValueError("所選分店目前沒有在職的零售部同事，無法進行排班。")

    selected_emps = {p["employee_no"] for p in retail_people}
    # Include excluded employees in apply_selected_emps so applying a Plan B cleanly clears their shifts for that week
    apply_selected_emps = sorted(selected_emps | excluded_set)
    pt_emps = {p["employee_no"] for p in retail_people if p.get("is_pt")}
    existing_week = [
        r for r in load_shifts(week_dates[0].isoformat(), week_dates[-1].isoformat(), pool="retail")
        if r.get("employee_no") in selected_emps
    ]
    locked_cells = build_locked_cells(
        existing_week,
        keep_existing_work=keep_existing_work,
        keep_regular_rest=keep_regular_rest,
        pt_emps=pt_emps,
        flexible_pt=flexible_pt,
    )
    grid_pt_offers = extract_pt_offers(existing_week, pt_emps) if flexible_pt else []
    hist_shifts = load_historical_shifts(retail_people, pool="retail", up_to_date=week_dates[0] - timedelta(days=1))
    profiles = build_staff_profiles(
        retail_people,
        week_dates,
        staff_df=staff_df,
        rules_by_shop=shop_rules,
        historical_shifts=hist_shifts,
    )
    # Trim each staff's cross_shop_history to the selected shops so excluded shops stay completely untouched
    for p in profiles:
        p["cross_shop_history"] = [s for s in (p.get("cross_shop_history") or []) if s in selected_set]
    holiday_ctx = week_holiday_context(week_dates, historical_shifts=hist_shifts, pool="retail")

    constraints = {}
    ai_model_used = ""
    ai_warnings = []
    image_changes_zh = []
    unclear_items_img = []
    notes_clean = str(user_instructions or "").strip()
    has_images = bool([x for x in (reference_images or []) if isinstance(x, dict) and x.get("bytes")])
    img_mode_norm = "exact_image" if image_mode == "exact_image" else "rebalance"

    # Incremental refinement mode: modify the EXISTING schedule minimally using feedback history + new notes/photos
    # instead of throwing away previous iterations and solving from scratch!
    if refine_existing and existing_week and (not has_images or img_mode_norm != "exact_image"):
        ref_out = refine_schedule_with_ai(
            existing_week,
            week_dates=week_dates,
            staff_profiles=profiles,
            shop_rules=shop_rules,
            holiday_ctx=holiday_ctx,
            pool="retail",
            user_instructions=notes_clean,
            reference_images=reference_images if has_images else None,
            feedback_history=feedback_history,
            cfg=cfg,
            transport=transport,
            progress_cb=_stage,
        )
        ref_val = ref_out["validation"]
        chg_list = ref_out.get("changes_summary_zh") or []
        chg_cnt = int(ref_out.get("changed_cell_count") or 0)
        unclear_list = ref_out.get("unclear_items") or []
        return {
            "pool": "retail",
            "week_start": week_dates[0].isoformat(),
            "week_end": week_dates[-1].isoformat(),
            "selected_shops": list(shop_rules.keys()),
            "selected_employees": apply_selected_emps,
            "excluded_employees": sorted(excluded_set),
            "excluded_names": excluded_names,
            "shifts": ref_out["shifts"],
            "plan_b": None,
            "locked_count": 0,
            "model": ref_out["model"],
            "retried": bool(ref_out.get("retried")),
            "refine_mode": True,
            "changed_cell_count": chg_cnt,
            "image_mode": img_mode_norm if has_images else "",
            "image_changes_zh": chg_list,
            "unclear_items": unclear_list,
            "needs_clarification": bool(unclear_list),
            "summary_zh": (
                ref_out.get("verdict_zh")
                or f"已基於原更表精準微調 {chg_cnt} 格（其餘已確認班次全部保留，唔會成張重洗）。"
            ),
            "ot_adjustments_summary": [],
            "rest_balance_summary": [],
            "cross_shop_summary": [],
            "pt_usage_summary": "",
            "ai_review": None,
            "ai_warnings": ai_warnings,
            "critical_violations": ref_val["critical"],
            "warnings": ref_val["warnings"],
            "staff_deltas": ref_val["staff_deltas"],
            "daily_coverage": {f"{k[0]}|{k[1]}": v for k, v in ref_val["daily_coverage"].items()},
            "holiday_days": holiday_ctx["days"],
        }

    if has_images:
        _stage("步驟 1/3：Google AI (gemini-helium) 正在細閱你上載的更表圖片與手寫標註…")
        constraints, ai_model_used = parse_roster_images_with_ai(
            reference_images,
            week_dates=week_dates,
            staff_profiles=profiles,
            shop_rules=shop_rules,
            holiday_ctx=holiday_ctx,
            current_shifts=existing_week,
            user_instructions=notes_clean,
            feedback_history=feedback_history,
            image_mode=img_mode_norm,
            pool="retail",
            cfg=cfg,
            transport=transport,
        )
        image_changes_zh = [
            str(x).strip() for x in (constraints.get("image_changes_zh") or []) if str(x).strip()
        ]
        unclear_items_img = _normalize_unclear_items(constraints.get("unclear_items"))
        if img_mode_norm == "exact_image":
            _stage("步驟 2/2：按圖片版本直接匯入並以 Python 規則引擎驗證人手與連更…")
            final_shifts = _build_exact_image_shifts(
                constraints,
                existing_week,
                week_dates=week_dates,
                staff_profiles=profiles,
                shop_rules=shop_rules,
                pool="retail",
            )
            final_val = validate_schedule(
                final_shifts,
                week_dates=week_dates,
                staff_profiles=profiles,
                locked_cells={},
                shop_rules=shop_rules,
                holiday_ctx=holiday_ctx,
            )
            chg_cnt = len(image_changes_zh)
            return {
                "pool": "retail",
                "week_start": week_dates[0].isoformat(),
                "week_end": week_dates[-1].isoformat(),
                "selected_shops": list(shop_rules.keys()),
                "selected_employees": apply_selected_emps,
                "excluded_employees": sorted(excluded_set),
                "excluded_names": excluded_names,
                "shifts": final_shifts,
                "plan_b": None,
                "locked_count": 0,
                "model": f"Gemini Vision ({ai_model_used}) + Python Validator",
                "retried": False,
                "image_mode": "exact_image",
                "image_changes_zh": image_changes_zh,
                "unclear_items": unclear_items_img,
                "needs_clarification": bool(unclear_items_img),
                "summary_zh": (
                    f"已按上載的圖片版本（連手寫標註，共識別 {chg_cnt} 項修改）直接匯入 {len(final_shifts)} 格班次，未自動重排其餘格子。"
                    if chg_cnt
                    else f"已按上載的圖片版本直接匯入 {len(final_shifts)} 格班次，未自動重排其餘格子。"
                ),
                "ot_adjustments_summary": [],
                "rest_balance_summary": [],
                "cross_shop_summary": [],
                "pt_usage_summary": "",
                "ai_review": None,
                "ai_warnings": ai_warnings,
                "critical_violations": final_val["critical"],
                "warnings": final_val["warnings"],
                "staff_deltas": final_val["staff_deltas"],
                "daily_coverage": {f"{k[0]}|{k[1]}": v for k, v in final_val["daily_coverage"].items()},
                "holiday_days": holiday_ctx["days"],
            }
        locked_cells, grid_pt_offers = _apply_image_overrides_to_locked(
            locked_cells,
            constraints,
            profiles,
            shop_rules,
            week_dates,
            pt_offers=grid_pt_offers,
        )
    elif notes_clean:
        _stage("步驟 1/3：Google AI (gemini-helium) 正在讀懂你的特別要求…")
        try:
            constraints, ai_model_used = parse_cantonese_notes_with_ai(
                notes_clean,
                week_dates=week_dates,
                staff_profiles=profiles,
                shop_rules=shop_rules,
                holiday_ctx=holiday_ctx,
                feedback_history=feedback_history,
                cfg=cfg,
                transport=transport,
            )
        except Exception as exc:
            ai_warnings.append(f"AI 讀取特別要求時失敗（{exc}），已先按 5 店規矩完成基礎排班。")

    _stage("步驟 2/3：Python 引擎高速計算所選分店最佳排班（人手優先 → 連更輪換 → 跨店支援 → 公平雙休／補鐘）…")
    constraints = dict(constraints or {})
    constraints["auto_fill_pt"] = bool(auto_fill_pt)
    merged_avoid = list(load_avoid_pairs("retail"))
    for pair in constraints.get("avoid_pairs") or []:
        if isinstance(pair, (list, tuple)) and len(pair) == 2:
            a, b = str(pair[0]).strip(), str(pair[1]).strip()
            if a and b and a != b:
                key = tuple(sorted((a, b)))
                if key not in merged_avoid:
                    merged_avoid.append(key)
    if merged_avoid:
        constraints["avoid_pairs"] = merged_avoid
    if grid_pt_offers:
        merged_offers = list(constraints.get("pt_available") or [])
        merged_offers.extend(grid_pt_offers)
        constraints["pt_available"] = merged_offers
    solved = solve_retail_schedule(
        week_dates=week_dates,
        staff_profiles=profiles,
        locked_cells=locked_cells,
        shop_rules=shop_rules,
        holiday_ctx=holiday_ctx,
        constraints=constraints,
    )

    final_shifts = _enforce_locked_cells(solved["shifts"], locked_cells, profiles)
    final_val = validate_schedule(
        final_shifts,
        week_dates=week_dates,
        staff_profiles=profiles,
        locked_cells=locked_cells,
        shop_rules=shop_rules,
        holiday_ctx=holiday_ctx,
    )

    ai_review = None
    applied_tweaks = []
    if enable_ai_review:
        _stage("步驟 3/3：請 Google AI (gemini-helium) 覆核排班是否最優化並檢查可改進位…")
        try:
            review_raw, rev_model = review_schedule_with_ai(
                final_shifts,
                week_dates=week_dates,
                staff_profiles=profiles,
                locked_cells=locked_cells,
                shop_rules=shop_rules,
                holiday_ctx=holiday_ctx,
                validation=final_val,
                user_instructions=notes_clean,
                cfg=cfg,
                transport=transport,
            )
            ai_model_used = rev_model or ai_model_used
            tweaks = review_raw.get("recommended_tweaks") or []
            if tweaks:
                final_shifts, applied_tweaks, rejected_tweaks = _apply_safe_ai_tweaks(
                    final_shifts,
                    tweaks,
                    week_dates=week_dates,
                    staff_profiles=profiles,
                    locked_cells=locked_cells,
                    shop_rules=shop_rules,
                    holiday_ctx=holiday_ctx,
                    baseline_val=final_val,
                )
                if applied_tweaks:
                    final_shifts = _enforce_locked_cells(final_shifts, locked_cells, profiles)
                    final_val = validate_schedule(
                        final_shifts,
                        week_dates=week_dates,
                        staff_profiles=profiles,
                        locked_cells=locked_cells,
                        shop_rules=shop_rules,
                        holiday_ctx=holiday_ctx,
                    )
            else:
                rejected_tweaks = []

            score = review_raw.get("optimality_score")
            try:
                score = max(0, min(100, int(round(float(score))))) if score is not None else None
            except (TypeError, ValueError):
                score = None

            ai_review = {
                "score": score,
                "verdict_zh": str(review_raw.get("verdict_zh") or "").strip(),
                "strengths_zh": [str(x).strip() for x in (review_raw.get("strengths_zh") or []) if str(x).strip()],
                "suggestions_zh": [str(x).strip() for x in (review_raw.get("suggestions_zh") or []) if str(x).strip()],
                "applied_tweaks": applied_tweaks,
                "rejected_tweaks": rejected_tweaks,
            }
        except Exception as exc:
            ai_warnings.append(f"AI 最優化覆核暫時未能連線（{exc}），以下已為 Python 規則引擎驗證通過的完整排班。")

    model_label = f"Python Solver + {ai_model_used}" if ai_model_used else "Python Solver"

    plan_b_prefix = (
        f"【Plan B 預演：暫時不計 {'、'.join(excluded_names)}】"
        if excluded_names
        else ""
    )

    # Auto-build an instant Plan B whenever any recent newcomer (< 1 month employed by join_date) is in scope!
    # Zero extra AI API latency (~50ms deterministic solver) so Mom & Andrew get Plan A + Plan B in one click.
    auto_plan_b = None
    if not excluded_set:
        newcomer_profiles = [p for p in profiles if not p["is_pt"] and p.get("is_recent_newcomer")]
        newcomer_set = {p["employee_no"] for p in newcomer_profiles}
        if newcomer_set and len([p for p in profiles if not p["is_pt"] and p["employee_no"] not in newcomer_set]) >= 1:
            pb_profiles = [p for p in profiles if p["employee_no"] not in newcomer_set]
            pb_locked = {k: v for k, v in locked_cells.items() if k[0] not in newcomer_set}
            pb_solved = solve_retail_schedule(
                week_dates=week_dates,
                staff_profiles=pb_profiles,
                locked_cells=pb_locked,
                shop_rules=shop_rules,
                holiday_ctx=holiday_ctx,
                constraints=constraints,
            )
            pb_shifts = _enforce_locked_cells(pb_solved["shifts"], pb_locked, pb_profiles)
            pb_val = validate_schedule(
                pb_shifts,
                week_dates=week_dates,
                staff_profiles=pb_profiles,
                locked_cells=pb_locked,
                shop_rules=shop_rules,
                holiday_ctx=holiday_ctx,
            )
            pb_names = [p["display_name"] for p in newcomer_profiles]
            auto_plan_b = {
                "week_start": week_dates[0].isoformat(),
                "week_end": week_dates[-1].isoformat(),
                "selected_shops": list(shop_rules.keys()),
                "selected_employees": apply_selected_emps,
                "excluded_employees": sorted(newcomer_set),
                "excluded_names": pb_names,
                "shifts": pb_shifts,
                "summary_zh": f"【Plan B 備案：不計未滿一個月新人 {'、'.join(pb_names)}】" + (pb_solved.get("summary_zh") or ""),
                "cross_shop_summary": pb_solved.get("cross_shop_summary") or [],
                "pt_usage_summary": pb_solved.get("pt_usage_summary") or "",
                "critical_violations": pb_val["critical"],
                "warnings": pb_val["warnings"],
            }

    return {
        "week_start": week_dates[0].isoformat(),
        "week_end": week_dates[-1].isoformat(),
        "selected_shops": list(shop_rules.keys()),
        "selected_employees": apply_selected_emps,
        "excluded_employees": sorted(excluded_set),
        "excluded_names": excluded_names,
        "shifts": final_shifts,
        "plan_b": auto_plan_b,
        "locked_count": len(locked_cells),
        "model": model_label,
        "retried": bool(applied_tweaks),
        "image_mode": img_mode_norm if has_images else "",
        "image_changes_zh": image_changes_zh,
        "unclear_items": unclear_items_img,
        "needs_clarification": bool(unclear_items_img),
        "summary_zh": plan_b_prefix + (solved.get("summary_zh") or ""),
        "ot_adjustments_summary": solved.get("ot_adjustments_summary") or [],
        "rest_balance_summary": solved.get("rest_balance_summary") or [],
        "cross_shop_summary": solved.get("cross_shop_summary") or [],
        "pt_usage_summary": solved.get("pt_usage_summary") or "",
        "ai_review": ai_review,
        "ai_warnings": ai_warnings,
        "critical_violations": final_val["critical"],
        "warnings": final_val["warnings"],
        "staff_deltas": final_val["staff_deltas"],
        "daily_coverage": {f"{k[0]}|{k[1]}": v for k, v in final_val["daily_coverage"].items()},
        "holiday_days": holiday_ctx["days"],
    }


def default_ai_shops(pool="retail"):
    """Default shops managed by AI scheduler for `pool`.

    For production, strictly targets the retail-attached shop bakeries (excludes central `3F_*` teams).
    """
    shops = [c for c, _ in pool_shops(pool)]
    if str(pool or "").strip().lower() == "production":
        filtered = [c for c in shops if not c.startswith("3F_")]
        return filtered or shops
    return shops


def validate_production_schedule(
    generated_shifts,
    *,
    week_dates,
    staff_profiles,
    locked_cells,
    shop_rules,
    holiday_ctx=None,
):
    """Deterministic Python validator for a 7-day production bakery schedule.

    Checks zero double-booking, locked-cell preservation, daily floor headcounts (`min_*`),
    weekday early-bake (`06:00`) coverage, <= 6 consecutive workdays, and seniority pairing warnings.
    """
    critical = []
    warnings = []
    valid_isos = {d.isoformat() for d in week_dates}
    valid_shops = set(shop_rules.keys())
    by_emp = {p["employee_no"]: p for p in staff_profiles}
    day_types = {d["date"]: d["day_type"] for d in (holiday_ctx or {}).get("days", [])}
    if not day_types:
        for d in week_dates:
            day_types[d.isoformat()] = "Sat" if d.weekday() == 5 else ("Sun" if d.weekday() == 6 else "Weekday")

    seen_keys = set()
    by_emp_date = {}
    clean_shifts = []

    for raw in generated_shifts or []:
        if not isinstance(raw, dict):
            continue
        emp = str(raw.get("employee_no") or "").strip()
        iso = str(raw.get("work_date") or "").strip()[:10]
        txt = normalize_shift_text(raw.get("shift_text") or "")
        shop = str(raw.get("shop_code") or "").strip()
        note = str(raw.get("note") or "").strip()

        if not emp or iso not in valid_isos:
            continue
        if emp not in by_emp:
            critical.append(f"未知員工編號 {emp}（{iso}），只可使用在職名單內的員工。")
            continue
        if (emp, iso) in seen_keys:
            critical.append(f"重複排班：{by_emp[emp]['display_name']}（{emp}）在 {iso} 被排了超過 1 個班次。")
            continue
        seen_keys.add((emp, iso))

        person = by_emp[emp]
        if not txt:
            continue

        if is_leave_text(txt):
            shop = person["home_shop"] or shop
        else:
            if shop not in valid_shops:
                critical.append(f"無效分店代碼：{person['display_name']}（{iso}）分店 '{shop}' 不在已選餅房名單內。")
                continue
            if shift_hours(txt) <= 0:
                critical.append(f"無效班次時間：{person['display_name']}（{iso}）'{txt}' 無法解析。")
                continue

        entry = {
            "employee_no": emp,
            "roster_name": person["roster_name"],
            "pool": "production",
            "home_shop": person["home_shop"] or shop,
            "work_date": iso,
            "shop_code": shop,
            "shift_text": txt,
            "split_shop": "",
            "split_end": "",
            "note": note,
        }
        clean_shifts.append(entry)
        by_emp_date[(emp, iso)] = entry

    # 1. Locked-cell preservation check
    for (emp, iso), expected in (locked_cells or {}).items():
        if iso not in valid_isos or emp not in by_emp:
            continue
        got = by_emp_date.get((emp, iso))
        exp_txt = normalize_shift_text(expected.get("shift_text") or "")
        exp_shop = str(expected.get("shop_code") or "").strip()
        if not got:
            critical.append(f"遺漏已鎖定班格：{by_emp[emp]['display_name']} {iso} 原為「{exp_txt}」，不可刪除。")
        elif normalize_shift_text(got["shift_text"]) != exp_txt or (
            not is_leave_text(exp_txt) and exp_shop and got["shop_code"] != exp_shop
        ):
            critical.append(
                f"改動了已鎖定班格：{by_emp[emp]['display_name']} {iso} 原為「{exp_txt}」（{exp_shop}），不可更改為「{got['shift_text']}」。"
            )

    # 2. Per-employee streak & rest/OT deltas
    staff_deltas = {}
    ordered_isos = [d.isoformat() for d in week_dates]
    for person in staff_profiles:
        emp = person["employee_no"]
        prev = person.get("prev_streak_end") or {}
        streak_days = int(prev.get("consecutive_days") or 0)
        max_streak_seen = streak_days
        wk_work = 0
        wk_rest = 0
        wk_leave = 0
        wk_hours = 0.0
        wk_ot_delta = 0.0

        for iso in ordered_isos:
            row = by_emp_date.get((emp, iso))
            txt = row["shift_text"] if row else ""
            if not txt or is_leave_text(txt):
                streak_days = 0
                if txt:
                    if "休假" in txt:
                        wk_rest += 1
                    else:
                        wk_leave += 1
                continue
            wk_work += 1
            hrs = shift_hours(txt)
            wk_hours = round(wk_hours + hrs, 2)
            if not person["is_pt"]:
                wk_ot_delta = round(
                    wk_ot_delta + shift_ot_delta(txt, shop_code=row["shop_code"], rules_by_shop=shop_rules),
                    2,
                )
            streak_days += 1
            if streak_days > max_streak_seen:
                max_streak_seen = streak_days

        if max_streak_seen > 6:
            warnings.append(f"連續返工偏長：{person['display_name']} 連返 {max_streak_seen} 日（建議不超過 6 日）。")

        bal = person.get("balance") or {}
        base_ot = float(bal.get("ot_balance") or 0.0)
        base_rest = bal.get("rest_remaining")
        proj_ot = round(base_ot + wk_ot_delta, 2) if not person["is_pt"] else 0.0
        proj_rest = round(float(base_rest) - wk_rest, 1) if (not person["is_pt"] and base_rest is not None) else None

        staff_deltas[emp] = {
            "display_name": person["display_name"],
            "is_pt": person["is_pt"],
            "week_work_days": wk_work,
            "week_rest_days": wk_rest,
            "week_leave_days": wk_leave,
            "week_hours": wk_hours,
            "week_ot_delta": wk_ot_delta,
            "ot_before": base_ot,
            "ot_after": proj_ot,
            "rest_before": base_rest,
            "rest_after": proj_rest,
            "dominant_polarity": "AM" if wk_work else "",
        }

    # 3. Per-shop daily coverage, early-06:00 slots & seniority check
    daily_coverage = {}
    for iso in ordered_isos:
        dtype = day_types.get(iso, "Weekday")
        for sc, rule in shop_rules.items():
            min_t = _expected_min_headcount(rule, dtype)
            req_early = len(_prod_early_slots(rule, dtype))
            w_rows = [
                r for r in clean_shifts
                if r["work_date"] == iso and not is_leave_text(r["shift_text"]) and r["shop_code"] == sc
            ]
            cnt = len(w_rows)
            early_cnt = sum(1 for r in w_rows if _prod_is_early_slot({"time": r["shift_text"]}))
            senior_cnt = sum(1 for r in w_rows if by_emp[r["employee_no"]].get("is_senior_baker"))
            daily_coverage[(sc, iso)] = {
                "count": cnt,
                "early": early_cnt,
                "senior": senior_cnt,
                "am": cnt,
                "pm": 0,
                "long": 0,
                "min_target": min_t,
                "req_early": req_early,
            }
            lbl = shop_label(sc) or sc
            if cnt < min_t:
                critical.append(f"人手不足：{lbl} 在 {iso} 只有 {cnt} 人（最少需 {min_t} 人）。")
            if req_early > 0 and early_cnt == 0 and cnt > 0:
                warnings.append(f"欠早開爐更：{lbl} 在 {iso} 未排 06:00 早更（平日建議 {req_early} 位）。")
            if cnt > 0 and senior_cnt == 0:
                warnings.append(f"全初級當值：{lbl} 在 {iso} 暫無資深／中級或師傅當值，建議按需要微調。")

    return {
        "critical": critical,
        "warnings": warnings,
        "clean_shifts": clean_shifts,
        "staff_deltas": staff_deltas,
        "daily_coverage": daily_coverage,
    }


def _apply_safe_production_tweaks(
    shifts,
    tweaks,
    *,
    week_dates,
    staff_profiles,
    locked_cells,
    shop_rules,
    holiday_ctx,
    baseline_val,
):
    """Apply AI review tweaks for production only if they preserve locked cells, travel rules, and floors."""
    by_emp = {p["employee_no"]: p for p in staff_profiles}
    valid_isos = {d.isoformat() for d in week_dates}
    valid_shops = set(shop_rules.keys())
    current = [dict(s) for s in shifts]
    base_crit = len(baseline_val["critical"])
    base_warn = len(baseline_val["warnings"])
    applied_notes = []
    rejected_notes = []

    for tw in tweaks or []:
        if not isinstance(tw, dict):
            continue
        emp = str(tw.get("employee_no") or "").strip()
        iso = str(tw.get("work_date") or "").strip()[:10]
        sc = str(tw.get("shop_code") or "").strip()
        stxt = normalize_shift_text(tw.get("shift_text") or "")
        reason = str(tw.get("reason_zh") or "").strip()
        if emp not in by_emp or iso not in valid_isos or not stxt:
            continue
        if (emp, iso) in (locked_cells or {}):
            rejected_notes.append(f"{by_emp[emp]['display_name']} {iso[5:]}（已鎖定格，未改動）")
            continue
        p = by_emp[emp]
        if not is_leave_text(stxt):
            if sc not in valid_shops or shift_hours(stxt) <= 0:
                continue
            if sc != p["home_shop"] and sc not in (p.get("cross_shop_history") or []):
                rejected_notes.append(f"{p['display_name']} {iso[5:]} → {shop_label(sc) or sc}（過往無該店支援紀錄，已保留原方案）")
                continue

        trial = [dict(s) for s in current if not (s["employee_no"] == emp and s["work_date"] == iso)]
        trial.append({
            "employee_no": emp,
            "roster_name": p["roster_name"],
            "pool": "production",
            "home_shop": p["home_shop"] or sc,
            "work_date": iso,
            "shop_code": p["home_shop"] if is_leave_text(stxt) else sc,
            "shift_text": stxt,
            "split_shop": "",
            "split_end": "",
            "note": "ai",
        })
        trial_val = validate_production_schedule(
            trial,
            week_dates=week_dates,
            staff_profiles=staff_profiles,
            locked_cells=locked_cells,
            shop_rules=shop_rules,
            holiday_ctx=holiday_ctx,
        )
        if len(trial_val["critical"]) <= base_crit and len(trial_val["warnings"]) <= base_warn:
            current = trial
            base_crit = len(trial_val["critical"])
            base_warn = len(trial_val["warnings"])
            applied_notes.append(f"{p['display_name']} {iso[5:]} → {stxt}" + (f"（{reason}）" if reason else ""))
        else:
            rejected_notes.append(f"{p['display_name']} {iso[5:]} → {stxt}（會影響人手或早更配置，已保留原方案）")

    current.sort(key=lambda s: (s["work_date"], s["shop_code"], s["employee_no"]))
    return current, applied_notes, rejected_notes


def run_production_ai_schedule(
    week_dates,
    people,
    *,
    staff_df=None,
    user_instructions="",
    reference_images=None,
    image_mode="rebalance",
    refine_existing=False,
    feedback_history=None,
    keep_existing_work=True,
    keep_regular_rest=True,
    selected_shops=None,
    exclude_employees=None,
    shop_rules=None,
    enable_ai_review=True,
    cfg=None,
    transport=None,
    progress_cb=None,
):
    """Execute 3-stage Hybrid Production Bakery Scheduling (4 shop bakeries only; 3F untouched)."""
    def _stage(msg):
        if callable(progress_cb):
            progress_cb(msg)

    _stage("步驟 1/3：讀取門市餅房規矩、歷史班表、師傅職級與系統休假結餘…")
    default_shops = default_ai_shops("production")
    all_prod_shops = [c for c, _ in pool_shops("production")]
    if selected_shops is not None:
        wanted = [c for c in all_prod_shops if c in set(selected_shops)]
        if not wanted:
            raise ValueError("請至少選擇 1 間要排班的生產分店。")
        shop_codes = wanted
    else:
        shop_codes = default_shops

    if shop_rules is None:
        shop_rules = load_shop_rules("production", shop_codes=shop_codes)
    else:
        shop_rules = {k: v for k, v in shop_rules.items() if k in set(shop_codes)}

    selected_set = set(shop_rules.keys())
    excluded_set = {str(e).strip() for e in (exclude_employees or []) if str(e).strip()}
    excluded_names = [
        p["display_name"] for p in people
        if p.get("pool") == "production" and p.get("employee_no") in excluded_set
    ]
    prod_people = [
        p for p in people
        if p.get("pool") == "production"
        and p.get("employee_no") not in excluded_set
        and p.get("home_shop") in selected_set
    ]
    if not prod_people:
        raise ValueError("所選生產分店目前沒有在職同事，無法進行排班。")

    selected_emps = {p["employee_no"] for p in prod_people}
    existing_week = [
        r for r in load_shifts(week_dates[0].isoformat(), week_dates[-1].isoformat(), pool="production")
        if r.get("employee_no") in selected_emps
    ]
    locked_cells = build_locked_cells(
        existing_week,
        keep_existing_work=keep_existing_work,
        keep_regular_rest=keep_regular_rest,
    )
    hist_shifts = load_historical_shifts(prod_people, pool="production", up_to_date=week_dates[0] - timedelta(days=1))
    profiles = build_staff_profiles(
        prod_people,
        week_dates,
        pool="production",
        staff_df=staff_df,
        rules_by_shop=shop_rules,
        historical_shifts=hist_shifts,
    )
    for p in profiles:
        p["cross_shop_history"] = [s for s in (p.get("cross_shop_history") or []) if s in selected_set]
    holiday_ctx = week_holiday_context(week_dates, historical_shifts=hist_shifts, pool="production")

    constraints = {}
    ai_model_used = ""
    ai_warnings = []
    image_changes_zh = []
    unclear_items_img = []
    notes_clean = str(user_instructions or "").strip()
    has_images = bool([x for x in (reference_images or []) if isinstance(x, dict) and x.get("bytes")])
    img_mode_norm = "exact_image" if image_mode == "exact_image" else "rebalance"

    if refine_existing and existing_week and (not has_images or img_mode_norm != "exact_image"):
        ref_out = refine_schedule_with_ai(
            existing_week,
            week_dates=week_dates,
            staff_profiles=profiles,
            shop_rules=shop_rules,
            holiday_ctx=holiday_ctx,
            pool="production",
            user_instructions=notes_clean,
            reference_images=reference_images if has_images else None,
            feedback_history=feedback_history,
            cfg=cfg,
            transport=transport,
            progress_cb=_stage,
        )
        ref_val = ref_out["validation"]
        chg_list = ref_out.get("changes_summary_zh") or []
        chg_cnt = int(ref_out.get("changed_cell_count") or 0)
        unclear_list = ref_out.get("unclear_items") or []
        return {
            "pool": "production",
            "week_start": week_dates[0].isoformat(),
            "week_end": week_dates[-1].isoformat(),
            "selected_shops": list(shop_rules.keys()),
            "selected_employees": sorted(selected_emps | excluded_set),
            "excluded_employees": sorted(excluded_set),
            "excluded_names": excluded_names,
            "skipped_inactive": [],
            "shifts": ref_out["shifts"],
            "plan_b": None,
            "locked_count": 0,
            "model": ref_out["model"],
            "retried": bool(ref_out.get("retried")),
            "refine_mode": True,
            "changed_cell_count": chg_cnt,
            "image_mode": img_mode_norm if has_images else "",
            "image_changes_zh": chg_list,
            "unclear_items": unclear_list,
            "needs_clarification": bool(unclear_list),
            "summary_zh": (
                ref_out.get("verdict_zh")
                or f"已基於原餅房更表精準微調 {chg_cnt} 格（其餘已確認班次全部保留，唔會成張重洗）。"
            ),
            "ot_adjustments_summary": [],
            "rest_balance_summary": [],
            "cross_shop_summary": [],
            "pt_usage_summary": "",
            "ai_review": None,
            "ai_warnings": ai_warnings,
            "critical_violations": ref_val["critical"],
            "warnings": ref_val["warnings"],
            "staff_deltas": ref_val["staff_deltas"],
            "daily_coverage": {f"{k[0]}|{k[1]}": v for k, v in ref_val["daily_coverage"].items()},
            "holiday_days": holiday_ctx["days"],
        }

    if has_images:
        _stage("步驟 1/3：Google AI (gemini-helium) 正在細閱你上載的餅房更表圖片與手寫標註…")
        constraints, ai_model_used = parse_roster_images_with_ai(
            reference_images,
            week_dates=week_dates,
            staff_profiles=profiles,
            shop_rules=shop_rules,
            holiday_ctx=holiday_ctx,
            current_shifts=existing_week,
            user_instructions=notes_clean,
            feedback_history=feedback_history,
            image_mode=img_mode_norm,
            pool="production",
            cfg=cfg,
            transport=transport,
        )
        image_changes_zh = [
            str(x).strip() for x in (constraints.get("image_changes_zh") or []) if str(x).strip()
        ]
        unclear_items_img = _normalize_unclear_items(constraints.get("unclear_items"))
        if img_mode_norm == "exact_image":
            _stage("步驟 2/2：按圖片版本直接匯入並以 Python 規則引擎驗證各餅房人手與早更…")
            final_shifts = _build_exact_image_shifts(
                constraints,
                existing_week,
                week_dates=week_dates,
                staff_profiles=profiles,
                shop_rules=shop_rules,
                pool="production",
            )
            final_val = validate_production_schedule(
                final_shifts,
                week_dates=week_dates,
                staff_profiles=profiles,
                locked_cells={},
                shop_rules=shop_rules,
                holiday_ctx=holiday_ctx,
            )
            chg_cnt = len(image_changes_zh)
            return {
                "pool": "production",
                "week_start": week_dates[0].isoformat(),
                "week_end": week_dates[-1].isoformat(),
                "selected_shops": list(shop_rules.keys()),
                "selected_employees": sorted(selected_emps | excluded_set),
                "excluded_employees": sorted(excluded_set),
                "excluded_names": excluded_names,
                "skipped_inactive": [],
                "shifts": final_shifts,
                "plan_b": None,
                "locked_count": 0,
                "model": f"Gemini Vision ({ai_model_used}) + Python Validator",
                "retried": False,
                "image_mode": "exact_image",
                "image_changes_zh": image_changes_zh,
                "unclear_items": unclear_items_img,
                "needs_clarification": bool(unclear_items_img),
                "summary_zh": (
                    f"已按上載的圖片版本（連手寫標註，共識別 {chg_cnt} 項修改）直接匯入 {len(final_shifts)} 格餅房班次，未自動重排其餘格子。"
                    if chg_cnt
                    else f"已按上載的圖片版本直接匯入 {len(final_shifts)} 格餅房班次，未自動重排其餘格子。"
                ),
                "ot_adjustments_summary": [],
                "rest_balance_summary": [],
                "cross_shop_summary": [],
                "pt_usage_summary": "",
                "ai_review": None,
                "ai_warnings": ai_warnings,
                "critical_violations": final_val["critical"],
                "warnings": final_val["warnings"],
                "staff_deltas": final_val["staff_deltas"],
                "daily_coverage": {f"{k[0]}|{k[1]}": v for k, v in final_val["daily_coverage"].items()},
                "holiday_days": holiday_ctx["days"],
            }
        locked_cells, _ = _apply_image_overrides_to_locked(
            locked_cells,
            constraints,
            profiles,
            shop_rules,
            week_dates,
        )
    elif notes_clean:
        _stage("步驟 1/3：Google AI (gemini-helium) 正在讀懂你的特別要求…")
        try:
            constraints, ai_model_used = parse_cantonese_notes_with_ai(
                notes_clean,
                week_dates=week_dates,
                staff_profiles=profiles,
                shop_rules=shop_rules,
                holiday_ctx=holiday_ctx,
                feedback_history=feedback_history,
                cfg=cfg,
                transport=transport,
            )
        except Exception as exc:
            ai_warnings.append(f"AI 讀取特別要求時失敗（{exc}），已先按門市餅房規矩完成基礎排班。")

    _stage("步驟 2/3：Python 引擎高速計算門市餅房排班（每日下限 → 06:00早開爐 → 資深配對 → 跨店流動 → 公平休假）…")
    constraints = dict(constraints or {})
    merged_avoid = list(load_avoid_pairs("production"))
    for pair in constraints.get("avoid_pairs") or []:
        if isinstance(pair, (list, tuple)) and len(pair) == 2:
            a, b = str(pair[0]).strip(), str(pair[1]).strip()
            if a and b and a != b:
                key = tuple(sorted((a, b)))
                if key not in merged_avoid:
                    merged_avoid.append(key)
    if merged_avoid:
        constraints["avoid_pairs"] = merged_avoid

    solved = solve_production_schedule(
        week_dates=week_dates,
        staff_profiles=profiles,
        locked_cells=locked_cells,
        shop_rules=shop_rules,
        holiday_ctx=holiday_ctx,
        constraints=constraints,
    )
    skipped_inactive = solved.get("skipped_inactive") or []
    skipped_set = {x["employee_no"] for x in skipped_inactive}
    active_profiles = [p for p in profiles if p["employee_no"] not in skipped_set]
    active_locked = {k: v for k, v in locked_cells.items() if k[0] not in skipped_set}
    apply_selected_emps = sorted({p["employee_no"] for p in active_profiles} | excluded_set)

    final_shifts = _enforce_locked_cells(solved["shifts"], active_locked, active_profiles)
    for row in final_shifts:
        row["pool"] = "production"
    final_val = validate_production_schedule(
        final_shifts,
        week_dates=week_dates,
        staff_profiles=active_profiles,
        locked_cells=active_locked,
        shop_rules=shop_rules,
        holiday_ctx=holiday_ctx,
    )

    ai_review = None
    applied_tweaks = []
    if enable_ai_review:
        _stage("步驟 3/3：請 Google AI (gemini-helium) 覆核門市餅房排班是否最優化…")
        try:
            review_raw, rev_model = review_schedule_with_ai(
                final_shifts,
                week_dates=week_dates,
                staff_profiles=active_profiles,
                locked_cells=active_locked,
                shop_rules=shop_rules,
                holiday_ctx=holiday_ctx,
                validation=final_val,
                user_instructions=notes_clean,
                cfg=cfg,
                transport=transport,
            )
            ai_model_used = rev_model or ai_model_used
            tweaks = review_raw.get("recommended_tweaks") or []
            if tweaks:
                final_shifts, applied_tweaks, rejected_tweaks = _apply_safe_production_tweaks(
                    final_shifts,
                    tweaks,
                    week_dates=week_dates,
                    staff_profiles=active_profiles,
                    locked_cells=active_locked,
                    shop_rules=shop_rules,
                    holiday_ctx=holiday_ctx,
                    baseline_val=final_val,
                )
                if applied_tweaks:
                    final_shifts = _enforce_locked_cells(final_shifts, active_locked, active_profiles)
                    for row in final_shifts:
                        row["pool"] = "production"
                    final_val = validate_production_schedule(
                        final_shifts,
                        week_dates=week_dates,
                        staff_profiles=active_profiles,
                        locked_cells=active_locked,
                        shop_rules=shop_rules,
                        holiday_ctx=holiday_ctx,
                    )
            else:
                rejected_tweaks = []
            score = review_raw.get("optimality_score")
            try:
                score = max(0, min(100, int(round(float(score))))) if score is not None else None
            except (TypeError, ValueError):
                score = None
            ai_review = {
                "score": score,
                "verdict_zh": str(review_raw.get("verdict_zh") or "").strip(),
                "strengths_zh": [str(x).strip() for x in (review_raw.get("strengths_zh") or []) if str(x).strip()],
                "suggestions_zh": [str(x).strip() for x in (review_raw.get("suggestions_zh") or []) if str(x).strip()],
                "applied_tweaks": applied_tweaks,
                "rejected_tweaks": rejected_tweaks,
            }
        except Exception as exc:
            ai_warnings.append(f"AI 最優化覆核暫時未能連線（{exc}），以下已為 Python 規則引擎驗證通過的完整排班。")

    model_label = f"Python Production Solver + {ai_model_used}" if ai_model_used else "Python Production Solver"
    plan_b_prefix = f"【Plan B 預演：暫時不計 {'、'.join(excluded_names)}】" if excluded_names else ""

    auto_plan_b = None
    if not excluded_set:
        newcomer_profiles = [p for p in active_profiles if not p["is_pt"] and p.get("is_recent_newcomer")]
        newcomer_set = {p["employee_no"] for p in newcomer_profiles}
        if newcomer_set and len([p for p in active_profiles if not p["is_pt"] and p["employee_no"] not in newcomer_set]) >= 1:
            pb_profiles = [p for p in active_profiles if p["employee_no"] not in newcomer_set]
            pb_locked = {k: v for k, v in active_locked.items() if k[0] not in newcomer_set}
            pb_solved = solve_production_schedule(
                week_dates=week_dates,
                staff_profiles=pb_profiles,
                locked_cells=pb_locked,
                shop_rules=shop_rules,
                holiday_ctx=holiday_ctx,
                constraints=constraints,
            )
            pb_shifts = _enforce_locked_cells(pb_solved["shifts"], pb_locked, pb_profiles)
            for row in pb_shifts:
                row["pool"] = "production"
            pb_val = validate_production_schedule(
                pb_shifts,
                week_dates=week_dates,
                staff_profiles=pb_profiles,
                locked_cells=pb_locked,
                shop_rules=shop_rules,
                holiday_ctx=holiday_ctx,
            )
            pb_names = [p["display_name"] for p in newcomer_profiles]
            auto_plan_b = {
                "pool": "production",
                "week_start": week_dates[0].isoformat(),
                "week_end": week_dates[-1].isoformat(),
                "selected_shops": list(shop_rules.keys()),
                "selected_employees": apply_selected_emps,
                "excluded_employees": sorted(newcomer_set),
                "excluded_names": pb_names,
                "shifts": pb_shifts,
                "summary_zh": f"【Plan B 備案：不計未滿一個月新人 {'、'.join(pb_names)}】" + (pb_solved.get("summary_zh") or ""),
                "cross_shop_summary": pb_solved.get("cross_shop_summary") or [],
                "pt_usage_summary": "",
                "critical_violations": pb_val["critical"],
                "warnings": pb_val["warnings"],
            }

    return {
        "pool": "production",
        "week_start": week_dates[0].isoformat(),
        "week_end": week_dates[-1].isoformat(),
        "selected_shops": list(shop_rules.keys()),
        "selected_employees": apply_selected_emps,
        "excluded_employees": sorted(excluded_set),
        "excluded_names": excluded_names,
        "skipped_inactive": skipped_inactive,
        "shifts": final_shifts,
        "plan_b": auto_plan_b,
        "locked_count": len(active_locked),
        "model": model_label,
        "retried": bool(applied_tweaks),
        "image_mode": img_mode_norm if has_images else "",
        "image_changes_zh": image_changes_zh,
        "unclear_items": unclear_items_img,
        "needs_clarification": bool(unclear_items_img),
        "summary_zh": plan_b_prefix + (solved.get("summary_zh") or ""),
        "ot_adjustments_summary": solved.get("ot_adjustments_summary") or [],
        "rest_balance_summary": solved.get("rest_balance_summary") or [],
        "cross_shop_summary": solved.get("cross_shop_summary") or [],
        "pt_usage_summary": "",
        "ai_review": ai_review,
        "ai_warnings": ai_warnings,
        "critical_violations": final_val["critical"],
        "warnings": final_val["warnings"],
        "staff_deltas": final_val["staff_deltas"],
        "daily_coverage": {f"{k[0]}|{k[1]}": v for k, v in final_val["daily_coverage"].items()},
        "holiday_days": holiday_ctx["days"],
    }


def apply_ai_schedule(result, *, who=""):
    """Write an approved AI schedule preview atomically into local SQLite roster.db.

    Clears stale shifts ONLY for `selected_employees` in that week before writing the new schedule
    (so excluded shops such as 3F central kitchen / pastry are never touched).
    """
    shifts = (result or {}).get("shifts") or []
    if not shifts:
        return 0
    pool = str((result or {}).get("pool") or shifts[0].get("pool") or "retail").strip() or "retail"
    locked_existing = {}
    w_start = (result or {}).get("week_start") or ""
    w_end = (result or {}).get("week_end") or ""
    if w_start and w_end:
        for row in load_shifts(w_start, w_end, pool=pool):
            locked_existing[(row["employee_no"], row["work_date"])] = row
        sel_emps = (result or {}).get("selected_employees") or sorted({s["employee_no"] for s in shifts})
        clear_week_shifts(w_start, w_end, employee_nos=sel_emps)
    tagged = []
    for s in shifts:
        item = dict(s)
        item["pool"] = pool
        prev = locked_existing.get((item.get("employee_no"), item.get("work_date")))
        is_same_manual = (
            prev is not None
            and str(prev.get("note") or "").strip() != "ai"
            and normalize_shift_text(prev.get("shift_text") or "") == normalize_shift_text(item.get("shift_text") or "")
        )
        if str(item.get("note") or "").strip() == "pt-offer":
            item["note"] = ""
        elif not is_same_manual and not str(item.get("note") or "").strip():
            item["note"] = "ai"
        tagged.append(item)
    return bulk_upsert_shifts(tagged, who=who or actor() or "ai-roster")


def _prune_jobs_locked():
    cutoff = time.time() - _JOB_TTL_SECONDS
    stale = [jid for jid, it in _JOBS.items() if it.get("status") != "running" and it.get("updated_at", 0) < cutoff]
    for jid in stale:
        _JOBS.pop(jid, None)


def submit_roster_ai_job(
    week_dates,
    people,
    *,
    pool="retail",
    staff_df=None,
    user_instructions="",
    reference_images=None,
    image_mode="rebalance",
    refine_existing=False,
    feedback_history=None,
    note_storage_key="",
    keep_existing_work=True,
    keep_regular_rest=True,
    selected_shops=None,
    exclude_employees=None,
    auto_fill_pt=False,
    flexible_pt=True,
    auto_apply=True,
    shop_rules=None,
    cfg=None,
    transport=None,
):
    """Queue a non-blocking AI scheduling job (retail or production) and return its task_id."""
    task_id = uuid.uuid4().hex[:12]
    now = time.time()
    pool_norm = str(pool or "retail").strip().lower()
    with _LOCK:
        _prune_jobs_locked()
        _JOBS[task_id] = {
            "id": task_id,
            "pool": pool_norm,
            "week_start": week_dates[0].isoformat(),
            "status": "running",
            "stage": "啟動 AI 排班任務…",
            "result": None,
            "error": "",
            "started_at": now,
            "updated_at": now,
        }

    def _on_progress(msg):
        with _LOCK:
            if task_id in _JOBS:
                _JOBS[task_id]["stage"] = str(msg)
                _JOBS[task_id]["updated_at"] = time.time()

    def _worker():
        try:
            hist_key = str(note_storage_key or (f"production:{week_dates[0].isoformat()}" if pool_norm == "production" else week_dates[0].isoformat()))
            hist_ctx = list(feedback_history) if feedback_history is not None else load_week_feedback_history(hist_key)
            if pool_norm == "production":
                res = run_production_ai_schedule(
                    week_dates,
                    people,
                    staff_df=staff_df,
                    user_instructions=user_instructions,
                    reference_images=reference_images,
                    image_mode=image_mode,
                    refine_existing=refine_existing,
                    feedback_history=hist_ctx,
                    keep_existing_work=keep_existing_work,
                    keep_regular_rest=keep_regular_rest,
                    selected_shops=selected_shops,
                    exclude_employees=exclude_employees,
                    shop_rules=shop_rules,
                    cfg=cfg,
                    transport=transport,
                    progress_cb=_on_progress,
                )
            else:
                res = run_retail_ai_schedule(
                    week_dates,
                    people,
                    staff_df=staff_df,
                    user_instructions=user_instructions,
                    reference_images=reference_images,
                    image_mode=image_mode,
                    refine_existing=refine_existing,
                    feedback_history=hist_ctx,
                    keep_existing_work=keep_existing_work,
                    keep_regular_rest=keep_regular_rest,
                    selected_shops=selected_shops,
                    exclude_employees=exclude_employees,
                    auto_fill_pt=auto_fill_pt,
                    flexible_pt=flexible_pt,
                    shop_rules=shop_rules,
                    cfg=cfg,
                    transport=transport,
                    progress_cb=_on_progress,
                )
            has_img_in_job = bool([x for x in (reference_images or []) if isinstance(x, dict) and x.get("bytes")])
            must_confirm = bool(res.get("needs_clarification")) or has_img_in_job
            res["pending_confirmation"] = must_confirm
            if auto_apply and not (res.get("excluded_employees") or []) and not must_confirm:
                _on_progress("正在自動套用到下星期更表…")
                applied_cnt = apply_ai_schedule(res)
                res["auto_applied"] = True
                res["applied_count"] = int(applied_cnt)
                # Persist this round's feedback + changes so future iterations never forget earlier adjustments!
                img_cnt = len([x for x in (reference_images or []) if isinstance(x, dict) and x.get("bytes")])
                note_txt = str(user_instructions or "").strip()
                chg_zh = list(res.get("image_changes_zh") or [])
                if note_txt or img_cnt or chg_zh:
                    try:
                        append_week_feedback_history(
                            hist_key,
                            {
                                "mode": "refine" if res.get("refine_mode") else (res.get("image_mode") or "solve"),
                                "note": note_txt[:300],
                                "image_count": img_cnt,
                                "changes_zh": chg_zh[:12],
                            },
                        )
                    except Exception:
                        pass
            else:
                res["auto_applied"] = False
                res["applied_count"] = 0
                res["note_storage_key"] = hist_key
                res["user_instructions"] = str(user_instructions or "").strip()
                res["image_count"] = len([x for x in (reference_images or []) if isinstance(x, dict) and x.get("bytes")])
            with _LOCK:
                if task_id in _JOBS:
                    _JOBS[task_id].update(status="done", stage="完成", result=res, error="", updated_at=time.time())
        except Exception as exc:
            with _LOCK:
                if task_id in _JOBS:
                    _JOBS[task_id].update(status="error", stage="失敗", error=str(exc), updated_at=time.time())

    _EXECUTOR.submit(_worker)
    return task_id


def get_roster_ai_job(task_id):
    with _LOCK:
        item = _JOBS.get(task_id)
        return dict(item) if item else None


def clear_roster_ai_job(task_id):
    with _LOCK:
        _JOBS.pop(task_id, None)


def wait_for_roster_ai_job(task_id, timeout=10.0):
    deadline = time.time() + float(timeout)
    while time.time() < deadline:
        info = get_roster_ai_job(task_id)
        if not info or info["status"] != "running":
            return info
        time.sleep(0.02)
    return get_roster_ai_job(task_id)
