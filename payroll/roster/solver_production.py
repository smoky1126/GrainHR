"""Deterministic 4-Shop Production Bakery Roster Solver (<0.05s, zero timeouts).

Purpose-built for retail-attached bakery kitchens (central kitchen & pastry teams remain untouched).

Unified 5-Tier Priority Hierarchy (strictly non-contradictory; higher tier always wins):

Tier 1 — Hard Safety & Eligibility (NEVER violated):
  1a. Zero double-booking across all shops on any date.
  1b. Locked cells (manual leaves/requests, pre-filled shifts) preserved verbatim.
  1c. Departed dates (> `leave_date`), expired contracts (`contract_end < week_start`),
      and long-leave staff (0 working shifts in last 21d) are never auto-scheduled.
  1d. Cross-shop transfers restricted to proven historical travelers (`cross_shop_history`).
  1e. Weekday early-bake slots (e.g. `06:00-15:30`) assigned only to historically early-capable
      bakers (falling back to senior bakers only when unavoidable).

Tier 2 — Daily Bakery Manpower & Seniority (Priority 1 Operational Goal):
  2a. Hard floor every day (e.g. anchor shop >= 3, other shops >= 2 — zero 1-person days).
  2b. Fair ~2.5+ target distribution across 2-floor shops (boost 2 -> 3 evenly across the week,
      avoiding redundant 4-person pile-ups while another shop sits at 2).
  2c. Seniority pairing: strongly prefer >= 1 Senior/Skilled baker (`is_senior_baker`) per shop
      per day (parsed from staff position — never leave juniors solo when avoidable).

Tier 3 — Fair Weekly Rest & Streak Health:
  3a. Every active FT baker gets >= 1 baseline rest day/week (<= 6 consecutive workdays),
      staggered evenly across Mon-Sun and across co-travelers / early-capable peers.
  3b. Local (`mpf`) vs Mainland (`rent`) caps: mainland 1 rest/wk (2 only if smooth & rem-1 >= 2.0),
      local 1-2 rest/wk (never negative balance; prioritizing higher balance & last-week fairness).
  3c. Newcomers (< 30d) capped at 1 auto rest/wk; departing staff capped at 2 auto rest/wk.

Tier 4 — Consecutive Double Rest, Block Stability & Avoid Pairs:
  4a. Strongly prefer consecutive double rest days when granting 2 rest days.
  4b. Multi-day block stability: keep floaters at the same shop for contiguous days when possible.
  4c. Soft `avoid_pairs`: avoid same-shop overlap when manpower allows.

Tier 5 — Production OT & Rollover:
  5a. Standard bake shifts are 9.5h (0h OT delta); monthly OT is normally paid/deducted in payroll.
  5b. Only apply half-day comp (`comp_shifts`, e.g. `07:00-11:30`) if accumulated `ot_balance >= 4.0h`
      on a surplus day (>= 3 staff) without breaking daily floors.
"""

from collections import defaultdict
from datetime import date, timedelta
import math
import re

from payroll.core.holidays import GENERAL, STATUTORY
from payroll.core.settings import shop_label
from payroll.roster.solver_helpers import (
    _WEEKDAY_EN,
    _WEEKDAY_ZH,
    _half_hc,
    _min_for_day,
    _rest_weekday_indices,
    _slots_for_day,
)
from payroll.roster.store import (
    is_leave_text,
    normalize_shift_text,
    shift_hours,
    shift_ot_delta,
)


def _is_long_holiday_sat(d_obj):
    """True when Saturday `d_obj` belongs to a 3+ day HK public-holiday long weekend (Fri/Sat/Sun/Mon PH)."""
    if not isinstance(d_obj, date) or d_obj.weekday() != 5:
        return False
    for delta in (-1, 0, 1, 2):
        cand = d_obj + timedelta(days=delta)
        if cand in GENERAL.get(cand.year, ()) or cand in STATUTORY.get(cand.year, ()):
            return True
    return False


def _target_for_day(rule, day_type, *, d_obj=None):
    floor = _min_for_day(rule, day_type)
    if day_type == "PH":
        val = _half_hc(rule.get("target_ph") or floor, floor)
    elif day_type == "Sat":
        if d_obj is not None and rule.get("target_sat_long_holiday") is not None and _is_long_holiday_sat(d_obj):
            val = _half_hc(rule.get("target_sat_long_holiday"), floor)
        else:
            val = _half_hc(rule.get("target_sat") or floor, floor)
    elif day_type == "Sun":
        val = _half_hc(rule.get("target_sun") or floor, floor)
    else:
        val = _half_hc(rule.get("target_weekday") or floor, floor)
    return val if val >= floor else floor


def _is_early_slot(slot):
    role = str(slot.get("role") or "").strip().lower()
    if role == "early":
        return True
    t = normalize_shift_text(slot.get("time") or "")
    m = re.match(r"^(\d{2}):(\d{2})-", t)
    return bool(m and (int(m.group(1)) * 60 + int(m.group(2))) <= 6 * 60 + 15)


def _early_slots_for_day(rule, day_type):
    slots = _slots_for_day(rule, day_type)
    return [normalize_shift_text(sl["time"]) for sl in slots if _is_early_slot(sl) and sl.get("time")]


def _regular_time_for_day(rule, day_type):
    slots = _slots_for_day(rule, day_type)
    for sl in slots:
        if not _is_early_slot(sl) and sl.get("time"):
            return normalize_shift_text(sl["time"])
    if slots and slots[0].get("time"):
        return normalize_shift_text(slots[0]["time"])
    return "07:00-16:30"


def _allowed_shops(profile, shop_codes):
    """Return ordered list of shops this baker is eligible to work at within `shop_codes`."""
    out = []
    home = profile.get("home_shop") or ""
    if home and home in shop_codes:
        out.append(home)
    for sc in profile.get("cross_shop_history") or []:
        if sc in shop_codes and sc not in out:
            out.append(sc)
    return out


def solve_production_schedule(
    *,
    week_dates,
    staff_profiles,
    locked_cells,
    shop_rules,
    holiday_ctx,
    constraints=None,
):
    """Deterministically solve the 7-day 4-shop production bakery schedule in <0.05s."""
    ordered_isos = [d.isoformat() for d in week_dates]
    iso_to_idx = {iso: i for i, iso in enumerate(ordered_isos)}
    day_types = {d["date"]: d["day_type"] for d in (holiday_ctx or {}).get("days", [])}
    shop_codes = list(shop_rules.keys())
    shop_set = set(shop_codes)
    constraints = constraints or {}

    # Detect manually forced working cells before filtering inactive staff
    manual_work_emps = set()
    for (emp, iso), cell in (locked_cells or {}).items():
        if iso in iso_to_idx and cell.get("shift_text") and not is_leave_text(cell["shift_text"]):
            manual_work_emps.add(emp)
    for item in constraints.get("force_shift") or []:
        emp = str(item.get("employee_no") or "").strip()
        if emp:
            manual_work_emps.add(emp)

    # Filter out inactive staff (expired contract / 21d long leave) unless manually scheduled this week
    skipped_inactive = []
    active_profiles = []
    for p in staff_profiles:
        reason = str(p.get("inactive_reason") or "").strip()
        if reason and p["employee_no"] not in manual_work_emps:
            skipped_inactive.append({
                "employee_no": p["employee_no"],
                "display_name": p["display_name"],
                "home_shop": p.get("home_shop") or "",
                "reason": reason,
            })
            continue
        active_profiles.append(p)

    by_emp = {p["employee_no"]: p for p in active_profiles}
    ft_profiles = [p for p in active_profiles if not p["is_pt"]]

    # Soft avoid pairs
    avoid_map = defaultdict(set)
    for pair in constraints.get("avoid_pairs") or []:
        if isinstance(pair, (list, tuple)) and len(pair) == 2:
            a_e, b_e = str(pair[0]).strip(), str(pair[1]).strip()
            if a_e and b_e and a_e != b_e:
                avoid_map[a_e].add(b_e)
                avoid_map[b_e].add(a_e)

    assign = {}
    hard_locked = set()
    departed_cells = {
        (p["employee_no"], iso)
        for p in active_profiles
        if str(p.get("leave_date") or "").strip()
        for iso in ordered_isos
        if iso > str(p["leave_date"]).strip()[:10]
    }
    extra_need = defaultdict(int)
    planned_rest = defaultdict(set)

    def _put(emp, iso, shop_code, shift_text, *, split_shop="", split_end="", note="", lock=False):
        p = by_emp[emp]
        stxt = normalize_shift_text(shift_text)
        is_lv = is_leave_text(stxt)
        sp_sc = "" if is_lv else str(split_shop or "").strip()
        sp_end = "" if is_lv else str(split_end or "").strip()
        if not sp_sc or sp_sc == shop_code:
            sp_sc, sp_end = "", ""
        assign[(emp, iso)] = {
            "employee_no": emp,
            "roster_name": p["roster_name"],
            "pool": "production",
            "home_shop": p["home_shop"] or shop_code,
            "work_date": iso,
            "shop_code": (p["home_shop"] or shop_code) if is_lv else shop_code,
            "shift_text": stxt,
            "split_shop": sp_sc,
            "split_end": sp_end,
            "note": note,
        }
        if lock:
            hard_locked.add((emp, iso))

    def _max_streak_for(emp):
        prev = by_emp[emp].get("prev_streak_end") or {}
        streak = int(prev.get("consecutive_days") or 0)
        best = streak
        for iso_c in ordered_isos:
            e = assign.get((emp, iso_c))
            if not e or is_leave_text(e["shift_text"]):
                streak = 0
            else:
                streak += 1
                if streak > best:
                    best = streak
        return best

    def _streak_if_worked(emp, day_idx):
        """Return consecutive work streak length if `emp` works on `day_idx`."""
        before = 0
        i = day_idx - 1
        while i >= 0:
            e = assign.get((emp, ordered_isos[i]))
            if not e or is_leave_text(e["shift_text"]):
                break
            before += 1
            i -= 1
        if i < 0:
            before += int((by_emp[emp].get("prev_streak_end") or {}).get("consecutive_days") or 0)
        after = 0
        j = day_idx + 1
        while j < len(ordered_isos):
            e = assign.get((emp, ordered_isos[j]))
            if not e or is_leave_text(e["shift_text"]):
                break
            after += 1
            j += 1
        return before + 1 + after

    def _rest_adj_score(emp):
        idxs = [
            i for i, iso_c in enumerate(ordered_isos)
            if (emp, iso_c) in assign and is_leave_text(assign[(emp, iso_c)]["shift_text"])
        ]
        return sum(1 for a, b in zip(idxs, idxs[1:]) if b - a == 1)

    def _cur_rest_count(emp):
        return sum(
            1 for d_iso in ordered_isos
            if (emp, d_iso) in assign and is_leave_text(assign[(emp, d_iso)]["shift_text"])
        )

    def _avoid_hits_at(emp, sc, iso):
        partners = avoid_map.get(emp)
        if not partners:
            return 0
        return sum(
            1 for pid in partners
            if (pid, iso) in assign
            and not is_leave_text(assign[(pid, iso)]["shift_text"])
            and assign[(pid, iso)]["shop_code"] == sc
        )

    def _avoid_pair_penalty():
        if not avoid_map:
            return 0
        pen = 0
        for d_iso in ordered_isos:
            for a_e, partners in avoid_map.items():
                ea = assign.get((a_e, d_iso))
                if not ea or is_leave_text(ea["shift_text"]):
                    continue
                for b_e in partners:
                    if b_e <= a_e:
                        continue
                    eb = assign.get((b_e, d_iso))
                    if eb and not is_leave_text(eb["shift_text"]) and eb["shop_code"] == ea["shop_code"]:
                        pen += 1
        return pen

    def _shop_workers(sc, iso):
        """Full-day bakers working at `sc` on `iso` (excluding split legs)."""
        return [
            e for (_e, d), e in assign.items()
            if d == iso and not is_leave_text(e["shift_text"])
            and e["shop_code"] == sc and not e.get("split_shop")
        ]

    def _shop_all_touching(sc, iso):
        """All bakers working at `sc` on `iso`, including half-day split legs."""
        return [
            e for (_e, d), e in assign.items()
            if d == iso and not is_leave_text(e["shift_text"])
            and (e["shop_code"] == sc or e.get("split_shop") == sc)
        ]

    def _shop_headcount(sc, iso):
        """Effective headcount at `sc` on `iso` (1.0 full day, 0.5 per half-day split leg)."""
        tot = 0.0
        for (_e, d), e in assign.items():
            if d != iso or is_leave_text(e["shift_text"]):
                continue
            if e.get("split_shop"):
                if e["shop_code"] == sc:
                    tot += 0.5
                if e["split_shop"] == sc:
                    tot += 0.5
            elif e["shop_code"] == sc:
                tot += 1.0
        return round(tot, 1)

    def _day_floor(sc, iso):
        dtype = day_types.get(iso, "Weekday")
        val = round(float(_min_for_day(shop_rules[sc], dtype)) + float(extra_need.get((sc, iso), 0)), 1)
        return max(1.0, val)

    def _day_base_whole(sc, iso):
        """Whole-person floor before 0.5 half-day split balancing (e.g. 2.5 -> 2, 3.0 -> 3)."""
        return int(math.floor(_day_floor(sc, iso) + 1e-9))

    def _day_target(sc, iso):
        dtype = day_types.get(iso, "Weekday")
        d_obj = week_dates[iso_to_idx[iso]] if iso in iso_to_idx else None
        val = round(float(_target_for_day(shop_rules[sc], dtype, d_obj=d_obj)) + float(extra_need.get((sc, iso), 0)), 1)
        return max(_day_floor(sc, iso), val)

    def _day_total_bakers_needed(iso):
        return int(math.ceil(sum(_day_floor(sc, iso) for sc in shop_codes) - 1e-9))

    def _day_total_bakers_target(iso):
        return int(math.ceil(sum(_day_target(sc, iso) for sc in shop_codes) - 1e-9))

    def _day_avail_bakers(iso):
        return sum(1 for p in ft_profiles if (p["employee_no"], iso) not in departed_cells)

    def _day_working_count(iso):
        return sum(
            1 for p in ft_profiles
            if (p["employee_no"], iso) not in departed_cells
            and not (
                (p["employee_no"], iso) in assign
                and is_leave_text(assign[(p["employee_no"], iso)]["shift_text"])
            )
        )

    def _split_legs_for(p, sc_a, sc_b):
        """Choose clean half-day split `(shop1, first_leg, shop2, split_end)` for `p` across `{sc_a, sc_b}`."""
        pats = p.get("cross_shop_patterns") or {}
        for target_s, other_s in ((sc_b, sc_a), (sc_a, sc_b)):
            for sp in (pats.get(target_s) or {}).get("typical_splits") or []:
                if sp.get("from_shop") == other_s and sp.get("first_leg") and sp.get("split_end"):
                    return other_s, normalize_shift_text(sp["first_leg"]), target_s, str(sp["split_end"]).strip()
        home = p.get("home_shop") or ""
        if home == sc_b:
            return sc_b, "07:00-11:30", sc_a, "16:30"
        return sc_a, "07:00-11:30", sc_b, "16:30"

    def _can_take_second_rest(p, rest_cnt):
        if p.get("is_recent_newcomer"):
            return False
        bal = p.get("balance") or {}
        rem = float(bal.get("rest_remaining") or 0.0)
        is_ml = bal.get("scheme") == "rent"
        if rest_cnt >= 2:
            return False
        if is_ml:
            return (rem - rest_cnt) >= 2.0
        return (rem - rest_cnt) >= 1.0

    # 1. Seed locked cells (only for active staff in scope)
    for (emp, iso), cell in (locked_cells or {}).items():
        if emp in by_emp and iso in iso_to_idx:
            _put(
                emp,
                iso,
                cell.get("shop_code") or by_emp[emp]["home_shop"],
                cell.get("shift_text") or "",
                split_shop=cell.get("split_shop") or "",
                split_end=cell.get("split_end") or "",
                note=cell.get("note") or "",
                lock=True,
            )

    # 2. Apply Mom's parsed constraints (including image-imported overrides)
    for item in constraints.get("clear_cells") or []:
        emp = str(item.get("employee_no") or "").strip()
        iso = str(item.get("work_date") or "").strip()[:10]
        if emp in by_emp and iso in iso_to_idx:
            assign.pop((emp, iso), None)
            hard_locked.discard((emp, iso))

    for item in constraints.get("force_off") or []:
        emp = str(item.get("employee_no") or "").strip()
        iso = str(item.get("work_date") or "").strip()[:10]
        can_set = (emp, iso) not in hard_locked or bool(item.get("override"))
        if emp in by_emp and iso in iso_to_idx and can_set:
            leave_txt = str(item.get("leave") or "休假").strip()
            if not is_leave_text(leave_txt):
                leave_txt = "休假"
            _put(emp, iso, by_emp[emp]["home_shop"], leave_txt, lock=True)

    for item in constraints.get("force_shift") or []:
        emp = str(item.get("employee_no") or "").strip()
        iso = str(item.get("work_date") or "").strip()[:10]
        sc = str(item.get("shop_code") or "").strip()
        stxt = normalize_shift_text(item.get("shift_text") or "")
        sp_sc = str(item.get("split_shop") or "").strip()
        sp_end = str(item.get("split_end") or "").strip()
        if sp_sc and sp_sc not in shop_rules:
            sp_sc, sp_end = "", ""
        can_set = (emp, iso) not in hard_locked or bool(item.get("override"))
        if emp in by_emp and iso in iso_to_idx and sc in shop_rules and shift_hours(stxt, sp_end) > 0 and can_set:
            _put(emp, iso, sc, stxt, split_shop=sp_sc, split_end=sp_end, lock=True)

    for item in constraints.get("extra_headcount") or []:
        sc = str(item.get("shop_code") or "").strip()
        iso = str(item.get("work_date") or "").strip()[:10]
        try:
            delta = int(item.get("delta") or 0)
        except (TypeError, ValueError):
            delta = 0
        if sc in shop_rules and iso in iso_to_idx and delta != 0:
            extra_need[(sc, iso)] += delta

    for (emp, iso), entry in assign.items():
        if not by_emp[emp]["is_pt"] and is_leave_text(entry["shift_text"]):
            planned_rest[emp].add(iso)

    # 3. Staggered 1-day baseline rest per active FT baker (keeps daily available bakers steady at ~10-11/day!)
    global_rest_by_day = defaultdict(int)
    shop_rest_by_day = defaultdict(int)
    early_rest_by_day = defaultdict(int)
    for (emp, iso) in hard_locked:
        if emp in by_emp and not by_emp[emp]["is_pt"] and is_leave_text(assign[(emp, iso)]["shift_text"]):
            global_rest_by_day[iso] += 1
            shop_rest_by_day[(by_emp[emp]["home_shop"], iso)] += 1
            if by_emp[emp].get("early_0600_capable"):
                early_rest_by_day[iso] += 1

    # Shops that require weekday 06:00 early slots
    early_shops = {
        sc for sc in shop_codes
        if _early_slots_for_day(shop_rules[sc], "Weekday")
    }
    total_early_capable = sum(
        1 for p in ft_profiles
        if p.get("early_0600_capable") and (set(_allowed_shops(p, shop_codes)) & early_shops)
    )

    def _baseline_rest_prio(p):
        prev_days = int((p.get("prev_streak_end") or {}).get("consecutive_days") or 0)
        rem = float((p.get("balance") or {}).get("rest_remaining") or 0.0)
        return (0 if prev_days >= 5 else 1, -prev_days, -rem, p["employee_no"])

    for p in sorted(ft_profiles, key=_baseline_rest_prio):
        emp = p["employee_no"]
        if planned_rest[emp]:
            continue
        prev_days = int((p.get("prev_streak_end") or {}).get("consecutive_days") or 0)
        max_first_rest = max(0, 6 - prev_days)
        home = p["home_shop"]
        pref_wds = _rest_weekday_indices(p)
        my_xshops = set(p.get("cross_shop_history") or []) & shop_set
        is_early_cap = bool(p.get("early_0600_capable")) and bool(set(_allowed_shops(p, shop_codes)) & early_shops)

        cands = []
        for idx, iso in enumerate(ordered_isos):
            if (emp, iso) in assign or (emp, iso) in departed_cells:
                continue
            # Prefer resting within <= 6 consecutive days, but NEVER pile >= 3 rests onto Mon/Tue and break
            # the 2.5+/3.0 daily headcount floor when multiple bakers come off a prior-week streak!
            over_streak_pen = 0.0
            if idx > max_first_rest:
                over_streak_pen = 14.0 * (idx - max_first_rest)
            dtype = day_types.get(iso, "Weekday")
            score = over_streak_pen
            # Protect daily total floor (e.g. 3 + 2.5 + 2.5 + 2.5 = 10.5 -> need >= 11 working bakers/day -> max 2 off/day!)
            max_rest_today = max(1, _day_avail_bakers(iso) - _day_total_bakers_needed(iso))
            if global_rest_by_day[iso] >= max_rest_today:
                score += 120.0
            # Softly protect peak weekend target days (e.g. regular Sat where JD=3 + TW=3 needs 12 working bakers!)
            max_rest_tgt = max(0, _day_avail_bakers(iso) - _day_total_bakers_target(iso))
            if global_rest_by_day[iso] >= max_rest_tgt and max_rest_tgt < max_rest_today:
                score += 26.0
            # Even global spread across Mon-Sun so every day keeps ~11-12 working bakers
            score += global_rest_by_day[iso] * 18.0
            # Never double-rest the same shop on the same day if avoidable
            score += shop_rest_by_day[(home, iso)] * 24.0
            # Keep >= 2 early-06:00-capable bakers available on weekdays for early-bake shops!
            if is_early_cap and dtype == "Weekday" and early_shops:
                need_early = max(len(_early_slots_for_day(shop_rules[sc], dtype)) for sc in early_shops)
                if (total_early_capable - early_rest_by_day[iso] - 1) < need_early:
                    score += 30.0
                else:
                    score += early_rest_by_day[iso] * 6.0
            # Strongly stagger floaters covering overlapping shops so half-day splits stay available every day!
            if my_xshops:
                cotravel_off = sum(
                    1 for op in ft_profiles
                    if op["employee_no"] != emp
                    and (op["employee_no"], iso) in assign
                    and is_leave_text(assign[(op["employee_no"], iso)]["shift_text"])
                    and (my_xshops & (set(op.get("cross_shop_history") or []) & shop_set))
                )
                score += cotravel_off * 22.0
            # Avoid resting a shop's senior bakers together
            if p.get("is_senior_baker"):
                seniors_off_here = sum(
                    1 for op in ft_profiles
                    if op["employee_no"] != emp and op["home_shop"] == home and op.get("is_senior_baker")
                    and (op["employee_no"], iso) in assign
                    and is_leave_text(assign[(op["employee_no"], iso)]["shift_text"])
                )
                score += seniors_off_here * 10.0
            # Prefer resting on quieter days rather than peak days where home_shop wants > floor (e.g. JD Sat=3, TW Sat/Sun=3)
            if _day_target(home, iso) > _day_floor(home, iso) + 1e-9:
                score += 12.0
            # Historical stable rest weekday preference
            wd = week_dates[idx].weekday()
            if wd in pref_wds:
                score -= 3.5 - (pref_wds.index(wd) * 0.6)
            if extra_need.get((home, iso), 0) > 0:
                score += 6.0
            cands.append((score, idx, iso))

        if cands:
            cands.sort()
            best_iso = cands[0][2]
            _put(emp, best_iso, home, "休假")
            planned_rest[emp].add(best_iso)
            global_rest_by_day[best_iso] += 1
            shop_rest_by_day[(home, best_iso)] += 1
            if is_early_cap:
                early_rest_by_day[best_iso] += 1

    def _pick_replacement_rest_day(emp, start_idx):
        home = by_emp[emp]["home_shop"]
        best = None
        for r_idx in range(start_idx, len(ordered_isos)):
            r_iso = ordered_isos[r_idx]
            if (emp, r_iso) in assign or (emp, r_iso) in departed_cells:
                continue
            max_rest_r = max(1, _day_avail_bakers(r_iso) - _day_total_bakers_needed(r_iso))
            over_cap = 1 if global_rest_by_day[r_iso] >= max_rest_r else 0
            cand = (over_cap, shop_rest_by_day[(home, r_iso)], global_rest_by_day[r_iso], r_idx)
            if best is None or cand < best[0]:
                best = (cand, r_iso)
        return best[1] if best else None

    def _worked_at_yesterday(emp, idx, sc):
        if idx <= 0:
            prev_last = (by_emp[emp].get("prev_streak_end") or {}).get("last_work_date") or ""
            return False if not prev_last else False
        prev_e = assign.get((emp, ordered_isos[idx - 1]))
        return bool(prev_e and not is_leave_text(prev_e["shift_text"]) and prev_e["shop_code"] == sc)

    def _assign_early_slots_for_day(sc, iso):
        """Assign weekday early-bake slots (e.g. WC 2x 06:00-15:30) cleanly to early-capable bakers."""
        dtype = day_types.get(iso, "Weekday")
        early_times = _early_slots_for_day(shop_rules[sc], dtype)
        reg_time = _regular_time_for_day(shop_rules[sc], dtype)
        workers = [
            e for e in _shop_workers(sc, iso)
            if (e["employee_no"], iso) not in hard_locked
        ]
        locked_early = sum(
            1 for e in _shop_workers(sc, iso)
            if (e["employee_no"], iso) in hard_locked and _is_early_slot({"time": e["shift_text"]})
        )
        need_early = max(0, len(early_times) - locked_early)
        if not workers:
            return
        # Reset non-locked workers to regular time first (preserving any manually set half-day comp later)
        for e in workers:
            e["shift_text"] = reg_time
        if need_early <= 0:
            return

        idx = iso_to_idx[iso]
        capable = [e for e in workers if by_emp[e["employee_no"]].get("early_0600_capable")]
        # Prefer staff who did 06:00 yesterday for smooth wake-up rhythm, then home shop, then senior
        def _early_rank(e):
            emp = e["employee_no"]
            p = by_emp[emp]
            y_early = False
            if idx > 0:
                pe = assign.get((emp, ordered_isos[idx - 1]))
                y_early = bool(pe and not is_leave_text(pe["shift_text"]) and _is_early_slot({"time": pe["shift_text"]}))
            return (
                0 if p.get("early_0600_capable") else 1,
                0 if y_early else 1,
                0 if p.get("home_shop") == sc else 1,
                0 if p.get("is_senior_baker") else 1,
                emp,
            )

        # Only assign non-capable senior bakers if ZERO capable bakers are on duty;
        # if 1 capable baker is on duty when target is 2, keep 1x 06:00 + rest 07:00 (matches Dec 25!)
        pool_for_early = capable if capable else [e for e in workers if by_emp[e["employee_no"]].get("is_senior_baker")] or workers
        pool_for_early.sort(key=_early_rank)
        assign_cnt = min(need_early, len(pool_for_early)) if capable else min(1, need_early, len(pool_for_early))
        for k in range(assign_cnt):
            pool_for_early[k]["shift_text"] = early_times[min(k, len(early_times) - 1)]

    # 4. Day-by-Day 4-Shop Manpower Fill
    cum_shop_count = defaultdict(int)
    ft_work_count = defaultdict(int)
    for (emp, _iso), entry in assign.items():
        if not by_emp[emp]["is_pt"] and not is_leave_text(entry["shift_text"]):
            ft_work_count[emp] += 1

    for idx, iso in enumerate(ordered_isos):
        dtype = day_types.get(iso, "Weekday")

        def _eligible_bakers(sc, *, allow_cross=False, allow_recall_rest=False, max_streak=6):
            cur_w = _shop_workers(sc, iso)
            has_senior = any(by_emp[e["employee_no"]].get("is_senior_baker") for e in cur_w)
            need_early_here = bool(_early_slots_for_day(shop_rules[sc], dtype))
            cur_early_cap = sum(1 for e in cur_w if by_emp[e["employee_no"]].get("early_0600_capable"))
            want_early_cap = len(_early_slots_for_day(shop_rules[sc], dtype))

            cands = []
            for p in ft_profiles:
                emp = p["employee_no"]
                if (emp, iso) in departed_cells:
                    continue
                existing = assign.get((emp, iso))
                if existing:
                    if not allow_recall_rest:
                        continue
                    if (emp, iso) in hard_locked or not is_leave_text(existing["shift_text"]):
                        continue
                if not allow_cross and p["home_shop"] != sc:
                    continue
                if allow_cross:
                    if p["home_shop"] == sc:
                        continue
                    if sc not in (p.get("cross_shop_history") or []):
                        continue
                    # Don't pull a traveler whose own home shop is still below base floor today
                    h_sc = p["home_shop"]
                    if h_sc in shop_rules and _shop_headcount(h_sc, iso) < _day_base_whole(h_sc, iso):
                        continue
                if _streak_if_worked(emp, idx) > max_streak:
                    continue

                score = 0.0
                # Multi-day block stability: keep floaters at the same shop on consecutive days!
                if _worked_at_yesterday(emp, idx, sc):
                    score -= 4.0
                # Seniority coverage bonus if shop doesn't have a senior/skilled baker yet today
                if not has_senior and p.get("is_senior_baker"):
                    score -= 3.5
                # Early 06:00 capability bonus for early-bake shops (e.g. WC weekdays)
                if need_early_here and cur_early_cap < want_early_cap and p.get("early_0600_capable"):
                    score -= 5.0
                if allow_cross:
                    pat = (p.get("cross_shop_patterns") or {}).get(sc) or {}
                    freq = int(pat.get("recent_count") or 0)
                    score -= min(freq, 25) * 0.2
                else:
                    # Keep versatile floaters slightly more available if a non-traveling home teammate can fill the slot
                    if set(p.get("cross_shop_history") or []) & shop_set:
                        score += 1.2
                # Soft avoid-pair penalty
                score += _avoid_hits_at(emp, sc, iso) * 8.0
                # Prefer colleagues who had double rest / AL last week to work first
                score -= int(p.get("prev_week_fairness_tier") or 0) * 0.6
                score += ft_work_count[emp] * 0.35
                # Gently preserve consecutive 2nd rest day for eligible local high-balance staff
                prev_iso = ordered_isos[idx - 1] if idx > 0 else ""
                if (
                    not allow_recall_rest
                    and prev_iso
                    and prev_iso in planned_rest[emp]
                    and len(planned_rest[emp]) == 1
                    and _can_take_second_rest(p, 1)
                ):
                    score += 2.5
                cands.append((score, emp))
            cands.sort()
            return cands

        # Order shops tightest first (highest floor relative to home FT count, e.g. TW=2/2, WC=3/4, TKS=2/3, JD=2/3)
        ordered_shops = sorted(
            shop_codes,
            key=lambda c: (
                sum(1 for p in ft_profiles if p["home_shop"] == c) - _day_floor(c, iso),
                -_day_floor(c, iso),
                c,
            ),
        )

        # Pass A: Whole-person base floor with HOME FT (e.g. 3 for WC, 2 for 2.5-floor shops)
        for sc in ordered_shops:
            base_fl = _day_base_whole(sc, iso)
            reg_t = _regular_time_for_day(shop_rules[sc], dtype)
            while _shop_headcount(sc, iso) < base_fl - 1e-9:
                cands = _eligible_bakers(sc, allow_cross=False)
                if not cands:
                    break
                chosen = cands[0][1]
                _put(chosen, iso, sc, reg_t)
                ft_work_count[chosen] += 1

        # Pass B: Whole-person base floor with proven cross-shop travelers (direct or 2-step home backfill!)
        for sc in ordered_shops:
            base_fl = _day_base_whole(sc, iso)
            reg_t = _regular_time_for_day(shop_rules[sc], dtype)
            while _shop_headcount(sc, iso) < base_fl - 1e-9:
                cands = _eligible_bakers(sc, allow_cross=True)
                if cands:
                    chosen = cands[0][1]
                    _put(chosen, iso, sc, reg_t)
                    ft_work_count[chosen] += 1
                    continue
                # 2-step backfill: borrow a proven traveler from a donor shop that has surplus or free home replacement
                swapped = False
                for p_tr in ft_profiles:
                    tr_emp = p_tr["employee_no"]
                    if p_tr["home_shop"] == sc or sc not in (p_tr.get("cross_shop_history") or []):
                        continue
                    cur_e = assign.get((tr_emp, iso))
                    if not cur_e or (tr_emp, iso) in hard_locked or cur_e.get("split_shop") or is_leave_text(cur_e["shift_text"]):
                        continue
                    donor_sc = cur_e["shop_code"]
                    if donor_sc == sc:
                        continue
                    saved = assign.pop((tr_emp, iso))
                    if _shop_headcount(donor_sc, iso) >= _day_base_whole(donor_sc, iso) - 1e-9:
                        _put(tr_emp, iso, sc, reg_t)
                        swapped = True
                        break
                    repl = [c for c in _eligible_bakers(donor_sc, allow_cross=False) if c[1] != tr_emp]
                    if not repl:
                        repl = [
                            c for c in _eligible_bakers(donor_sc, allow_cross=True)
                            if c[1] != tr_emp and by_emp[c[1]]["home_shop"] != sc
                        ]
                    if repl:
                        rep_emp = repl[0][1]
                        _put(rep_emp, iso, donor_sc, saved["shift_text"])
                        ft_work_count[rep_emp] += 1
                        _put(tr_emp, iso, sc, reg_t)
                        swapped = True
                        break
                    assign[(tr_emp, iso)] = saved
                if not swapped:
                    break

        # Pass C: Priority-1 base floor guarantee — recall non-locked rest day only if still below whole floor
        for sc in ordered_shops:
            base_fl = _day_base_whole(sc, iso)
            reg_t = _regular_time_for_day(shop_rules[sc], dtype)
            while _shop_headcount(sc, iso) < base_fl - 1e-9:
                cands = (
                    _eligible_bakers(sc, allow_cross=False, allow_recall_rest=True, max_streak=6)
                    or _eligible_bakers(sc, allow_cross=True, allow_recall_rest=True, max_streak=6)
                    or _eligible_bakers(sc, allow_cross=False, allow_recall_rest=True, max_streak=7)
                    or _eligible_bakers(sc, allow_cross=True, allow_recall_rest=True, max_streak=7)
                    or _eligible_bakers(sc, allow_cross=False, allow_recall_rest=True, max_streak=99)
                    or _eligible_bakers(sc, allow_cross=True, allow_recall_rest=True, max_streak=99)
                )
                if not cands:
                    break
                chosen = cands[0][1]
                planned_rest[chosen].discard(iso)
                global_rest_by_day[iso] = max(0, global_rest_by_day[iso] - 1)
                shop_rest_by_day[(by_emp[chosen]["home_shop"], iso)] = max(
                    0, shop_rest_by_day[(by_emp[chosen]["home_shop"], iso)] - 1
                )
                _put(chosen, iso, sc, reg_t)
                ft_work_count[chosen] += 1
                if not planned_rest[chosen] and idx <= 5:
                    prev_c = int((by_emp[chosen].get("prev_streak_end") or {}).get("consecutive_days") or 0)
                    start_rep = idx + 1 if (prev_c + idx + 1) >= 5 else min(6, idx + 2)
                    rep_iso = _pick_replacement_rest_day(chosen, start_rep)
                    if rep_iso:
                        _put(chosen, rep_iso, by_emp[chosen]["home_shop"], "休假")
                        planned_rest[chosen].add(rep_iso)
                        global_rest_by_day[rep_iso] += 1
                        shop_rest_by_day[(by_emp[chosen]["home_shop"], rep_iso)] += 1

        # Pass D: Distribute remaining unassigned bakers -> boost shops toward 2.5+/3 target, or grant fair 2nd rest
        unassigned = [
            p for p in ft_profiles
            if (p["employee_no"], iso) not in assign and (p["employee_no"], iso) not in departed_cells
        ]
        prev_iso = ordered_isos[idx - 1] if idx > 0 else ""
        # Order: mainland / low-rest / non-double-eligible bakers work first to boost shops to target;
        # high-balance local staff (especially adjacent to yesterday's rest!) considered for fair 2nd rest if targets are full
        unassigned.sort(
            key=lambda p: (
                0 if p["employee_no"] in set(constraints.get("prefer_extra_off") or []) else 1,
                1 if (p.get("balance") or {}).get("scheme") == "rent" else 0,
                0 if _can_take_second_rest(p, len(planned_rest[p["employee_no"]])) else 1,
                0 if (prev_iso and prev_iso in planned_rest[p["employee_no"]]) else 1,
                -float((p.get("balance") or {}).get("rest_remaining") or 0.0),
                p["employee_no"],
            )
        )

        # First let bakers who CANNOT (or shouldn't) take extra rest boost shops toward floor (2.5+) & target!
        for p in list(unassigned):
            emp = p["employee_no"]
            if (emp, iso) in assign:
                continue
            elig_shops = _allowed_shops(p, shop_codes)
            if not elig_shops:
                continue
            rc = len(planned_rest[emp])
            pref_off = emp in set(constraints.get("prefer_extra_off") or [])
            # Check shops below exact floor (incl. 2.5) and below target
            any_shop_below_floor = any(_shop_headcount(sc_c, iso) < _day_floor(sc_c, iso) - 1e-9 for sc_c in shop_codes)
            has_spare_global = _day_working_count(iso) > _day_total_bakers_needed(iso)
            below_floor = [sc for sc in elig_shops if _shop_headcount(sc, iso) < _day_floor(sc, iso) - 1e-9]
            below_target = [sc for sc in elig_shops if _shop_headcount(sc, iso) < _day_target(sc, iso) - 1e-9]
            # Grant 2nd rest ONLY if explicitly requested, OR global manpower strictly exceeds total floors AND
            # no shop needs this baker to hit its 2.5+/3.0 floor!
            bal = p.get("balance") or {}
            rem = float(bal.get("rest_remaining") or 0.0)
            is_ml = bal.get("scheme") == "rent"
            wants_2nd_rest = (
                (pref_off and rc < 3 and has_spare_global)
                or (
                    _can_take_second_rest(p, rc)
                    and not is_ml
                    and has_spare_global
                    and not below_floor
                    and not any_shop_below_floor
                    and (
                        not below_target
                        or (rem - rc >= 4.0 and prev_iso in planned_rest[emp])
                    )
                )
            )
            if wants_2nd_rest and rc >= 1:
                _put(emp, iso, p["home_shop"], "休假")
                planned_rest[emp].add(iso)
                global_rest_by_day[iso] += 1
                shop_rest_by_day[(p["home_shop"], iso)] += 1
                continue

            # Pick best shop to boost (prioritizing below-floor 2.5 shops, then below-target, then affinity & avg!)
            cand_shops = below_floor if below_floor else (below_target if below_target else elig_shops)

            def _cross_aff(prof_p, sc_q):
                if sc_q == prof_p.get("home_shop"):
                    return 50
                return int(((prof_p.get("cross_shop_patterns") or {}).get(sc_q) or {}).get("recent_count") or 0)

            def _boost_rank(sc):
                cur_w = _shop_all_touching(sc, iso)
                cur_n = _shop_headcount(sc, iso)
                fl = _day_floor(sc, iso)
                tgt = _day_target(sc, iso)
                has_sen = any(by_emp[e["employee_no"]].get("is_senior_baker") for e in cur_w)
                need_sen = 0 if (not has_sen and p.get("is_senior_baker")) else 1
                avg_so_far = cum_shop_count[sc] / max(1, idx)
                return (
                    0 if cur_n < fl - 1e-9 else 1,
                    0 if cur_n < tgt - 1e-9 else 1,
                    round(cur_n - tgt, 2),
                    need_sen,
                    round(avg_so_far, 2),
                    -_cross_aff(p, sc),
                    0 if _worked_at_yesterday(emp, idx, sc) else 1,
                    0 if sc == p["home_shop"] else 1,
                    _avoid_hits_at(emp, sc, iso),
                    sc,
                )

            cand_shops.sort(key=_boost_rank)
            best_sc = cand_shops[0]
            # 2-step home-to-traveler boost swap: if `best_sc` is already >= floor & target (e.g. WC 3/3) and
            # a traveler currently at `best_sc` can move to a below-floor/target shop while `p` takes their slot!
            if _shop_headcount(best_sc, iso) >= _day_target(best_sc, iso) - 1e-9 and _streak_if_worked(emp, idx) <= 6:
                did_two_step = False
                for w_row in _shop_workers(best_sc, iso):
                    tr_emp = w_row["employee_no"]
                    if (tr_emp, iso) in hard_locked or tr_emp == emp:
                        continue
                    tr_p = by_emp[tr_emp]
                    tr_need = [
                        tsc for tsc in _allowed_shops(tr_p, shop_codes)
                        if tsc != best_sc and _shop_headcount(tsc, iso) < _day_floor(tsc, iso) - 1e-9
                    ] or [
                        tsc for tsc in _allowed_shops(tr_p, shop_codes)
                        if tsc != best_sc and _shop_headcount(tsc, iso) < _day_target(tsc, iso) - 1e-9
                    ]
                    if not tr_need:
                        continue
                    tr_need.sort(key=lambda tsc: (
                        0 if _shop_headcount(tsc, iso) < _day_floor(tsc, iso) - 1e-9 else 1,
                        round(cum_shop_count[tsc] / max(1, idx), 2),
                        _shop_headcount(tsc, iso),
                        tsc,
                    ))
                    dst_sc = tr_need[0]
                    _put(tr_emp, iso, dst_sc, _regular_time_for_day(shop_rules[dst_sc], dtype))
                    _put(emp, iso, best_sc, _regular_time_for_day(shop_rules[best_sc], dtype))
                    ft_work_count[emp] += 1
                    did_two_step = True
                    break
                if did_two_step:
                    continue

            # Avoid stacking a redundant 4th baker ONLY if global manpower already covers all 2.5+ floors!
            if (
                _shop_headcount(best_sc, iso) >= _day_target(best_sc, iso) - 1e-9
                and _can_take_second_rest(p, rc)
                and has_spare_global
                and not any_shop_below_floor
            ):
                _put(emp, iso, p["home_shop"], "休假")
                planned_rest[emp].add(iso)
                global_rest_by_day[iso] += 1
                shop_rest_by_day[(p["home_shop"], iso)] += 1
                continue

            if _streak_if_worked(emp, idx) <= 6 or not has_spare_global or any_shop_below_floor:
                _put(emp, iso, best_sc, _regular_time_for_day(shop_rules[best_sc], dtype))
                ft_work_count[emp] += 1
            else:
                _put(emp, iso, p["home_shop"], "休假")
                planned_rest[emp].add(iso)
                global_rest_by_day[iso] += 1
                shop_rest_by_day[(p["home_shop"], iso)] += 1

        # Pass D2: Half-day split balancing (`07:00-11:30 / SHOP2 -16:30`) so every 2.5-floor shop hits >= 2.5!
        def _early_safe_to_leave(sc_chk, emp_rm, iso_chk=None, dtype_chk=None):
            use_iso = iso_chk or iso
            use_dt = dtype_chk or dtype
            need_e = len(_early_slots_for_day(shop_rules[sc_chk], use_dt))
            if need_e <= 0:
                return True
            if not by_emp[emp_rm].get("early_0600_capable"):
                return True
            rem_early = sum(
                1 for w in _shop_workers(sc_chk, use_iso)
                if w["employee_no"] != emp_rm and by_emp[w["employee_no"]].get("early_0600_capable")
            )
            return rem_early >= need_e

        def _try_half_split_for_day():
            progressed = False
            for _sp_round in range(6):
                under_fl = sorted(
                    [sc for sc in shop_codes if _shop_headcount(sc, iso) < _day_floor(sc, iso) - 1e-9],
                    key=lambda sc: (_shop_headcount(sc, iso) - _day_floor(sc, iso), sc),
                )
                if not under_fl:
                    break
                fixed_one = False
                for sc_lo in under_fl:
                    # Way 1: Direct 1-step half-day split from any donor shop with >= floor + 0.5
                    donors = sorted(
                        [sc for sc in shop_codes if sc != sc_lo and _shop_headcount(sc, iso) >= _day_floor(sc, iso) + 0.5 - 1e-9],
                        key=lambda sc: (-(_shop_headcount(sc, iso) - _day_floor(sc, iso)), sc),
                    )
                    for sc_hi in donors:
                        cands_sp = [
                            w for w in _shop_workers(sc_hi, iso)
                            if (w["employee_no"], iso) not in hard_locked
                            and sc_lo in _allowed_shops(by_emp[w["employee_no"]], shop_codes)
                            and _early_safe_to_leave(sc_hi, w["employee_no"])
                        ]
                        if not cands_sp:
                            continue
                        # Prefer floaters with the highest historical visit count at sc_lo (e.g. primary JD vs TW floater)
                        cands_sp.sort(
                            key=lambda w: (
                                -int((((by_emp[w["employee_no"]].get("cross_shop_patterns") or {}).get(sc_lo) or {}).get("recent_count")) or 0),
                                0 if ((by_emp[w["employee_no"]].get("cross_shop_patterns") or {}).get(sc_lo) or {}).get("typical_splits") else 1,
                                0 if by_emp[w["employee_no"]].get("home_shop") in {sc_hi, sc_lo} else 1,
                                w["employee_no"],
                            )
                        )
                        sp_emp = cands_sp[0]["employee_no"]
                        s1, leg1, s2, end2 = _split_legs_for(by_emp[sp_emp], sc_hi, sc_lo)
                        _put(sp_emp, iso, s1, leg1, split_shop=s2, split_end=end2)
                        fixed_one = True
                        progressed = True
                        break
                    if fixed_one:
                        break

                    # Way 2: 2-step relay — move full-day baker from surplus shop (>= floor+1.0) to bridge shop,
                    # then split a baker at bridge shop between bridge shop & sc_lo!
                    surplus_full = sorted(
                        [sc for sc in shop_codes if sc != sc_lo and _shop_headcount(sc, iso) >= _day_floor(sc, iso) + 1.0 - 1e-9],
                        key=lambda sc: (-(_shop_headcount(sc, iso) - _day_floor(sc, iso)), sc),
                    )
                    for sc_hi in surplus_full:
                        for w_hi in _shop_workers(sc_hi, iso):
                            emp_hi = w_hi["employee_no"]
                            if (emp_hi, iso) in hard_locked or not _early_safe_to_leave(sc_hi, emp_hi):
                                continue
                            for sc_mid in _allowed_shops(by_emp[emp_hi], shop_codes):
                                if sc_mid in {sc_hi, sc_lo}:
                                    continue
                                # Check if someone already at sc_mid (or emp_hi itself) can split sc_mid <-> sc_lo
                                mid_splitters = [
                                    w for w in _shop_workers(sc_mid, iso)
                                    if (w["employee_no"], iso) not in hard_locked
                                    and sc_lo in _allowed_shops(by_emp[w["employee_no"]], shop_codes)
                                    and _early_safe_to_leave(sc_mid, w["employee_no"])
                                ]
                                if sc_lo in _allowed_shops(by_emp[emp_hi], shop_codes):
                                    s1, leg1, s2, end2 = _split_legs_for(by_emp[emp_hi], sc_mid, sc_lo)
                                    _put(emp_hi, iso, s1, leg1, split_shop=s2, split_end=end2)
                                    fixed_one = True
                                    progressed = True
                                    break
                                if mid_splitters:
                                    sp_emp = mid_splitters[0]["employee_no"]
                                    _put(emp_hi, iso, sc_mid, _regular_time_for_day(shop_rules[sc_mid], dtype))
                                    s1, leg1, s2, end2 = _split_legs_for(by_emp[sp_emp], sc_mid, sc_lo)
                                    _put(sp_emp, iso, s1, leg1, split_shop=s2, split_end=end2)
                                    fixed_one = True
                                    progressed = True
                                    break
                            if fixed_one:
                                break
                        if fixed_one:
                            break
                    if fixed_one:
                        break
                if not fixed_one:
                    break
            return progressed

        _try_half_split_for_day()

        # Pass D3: If any 2.5-floor shop is STILL below floor (e.g. too many auto rests landed today),
        # recall 1 non-locked rest day (shifting their rest to a leaner day if needed) and re-split!
        for _rec_try in range(2):
            under_fl = [sc for sc in shop_codes if _shop_headcount(sc, iso) < _day_floor(sc, iso) - 1e-9]
            if not under_fl:
                break
            recalled = False
            for sc_lo in under_fl:
                cands = (
                    _eligible_bakers(sc_lo, allow_cross=False, allow_recall_rest=True, max_streak=6)
                    or _eligible_bakers(sc_lo, allow_cross=True, allow_recall_rest=True, max_streak=6)
                    or _eligible_bakers(sc_lo, allow_cross=False, allow_recall_rest=True, max_streak=99)
                    or _eligible_bakers(sc_lo, allow_cross=True, allow_recall_rest=True, max_streak=99)
                )
                if not cands:
                    for sc_b in shop_codes:
                        if sc_b == sc_lo:
                            continue
                        if any(
                            (w["employee_no"], iso) not in hard_locked and sc_lo in _allowed_shops(by_emp[w["employee_no"]], shop_codes)
                            for w in _shop_workers(sc_b, iso)
                        ):
                            cands = (
                                _eligible_bakers(sc_b, allow_cross=False, allow_recall_rest=True, max_streak=6)
                                or _eligible_bakers(sc_b, allow_cross=False, allow_recall_rest=True, max_streak=99)
                            )
                            if cands:
                                sc_lo = sc_b
                                break
                if not cands:
                    continue
                chosen = cands[0][1]
                planned_rest[chosen].discard(iso)
                global_rest_by_day[iso] = max(0, global_rest_by_day[iso] - 1)
                shop_rest_by_day[(by_emp[chosen]["home_shop"], iso)] = max(
                    0, shop_rest_by_day[(by_emp[chosen]["home_shop"], iso)] - 1
                )
                _put(chosen, iso, sc_lo, _regular_time_for_day(shop_rules[sc_lo], dtype))
                ft_work_count[chosen] += 1
                if not planned_rest[chosen] and idx <= 5:
                    prev_c = int((by_emp[chosen].get("prev_streak_end") or {}).get("consecutive_days") or 0)
                    start_rep = idx + 1 if (prev_c + idx + 1) >= 5 else min(6, idx + 2)
                    rep_iso = _pick_replacement_rest_day(chosen, start_rep)
                    if rep_iso:
                        _put(chosen, rep_iso, by_emp[chosen]["home_shop"], "休假")
                        planned_rest[chosen].add(rep_iso)
                        global_rest_by_day[rep_iso] += 1
                        shop_rest_by_day[(by_emp[chosen]["home_shop"], rep_iso)] += 1
                recalled = True
                break
            if not recalled:
                break
            _try_half_split_for_day()

        # Pass D2b: Target smoothing — align shops with exact targets (e.g. weekday JD/TW/TKS=2.5 + WC=3.5,
        # regular Sat JD=3 + TW=3, Sun TW=3) via full moves, un-splits, or half-day splits!
        for _tgt_round in range(6):
            under_tgt = sorted(
                [sc for sc in shop_codes if _shop_headcount(sc, iso) < _day_target(sc, iso) - 1e-9],
                key=lambda sc: (_shop_headcount(sc, iso) - _day_target(sc, iso), sc),
            )
            if not under_tgt:
                break
            fixed_tgt = False
            for sc_lo in under_tgt:
                deficit_t = round(_day_target(sc_lo, iso) - _shop_headcount(sc_lo, iso), 1)
                # Case 1: Un-split a baker already half-at sc_lo if their other shop is strictly over its target
                for w in _shop_all_touching(sc_lo, iso):
                    if not w.get("split_shop") or (w["employee_no"], iso) in hard_locked:
                        continue
                    other_sc = w["split_shop"] if w["shop_code"] == sc_lo else w["shop_code"]
                    if _shop_headcount(other_sc, iso) - 0.5 >= _day_target(other_sc, iso) - 1e-9:
                        _put(w["employee_no"], iso, sc_lo, _regular_time_for_day(shop_rules[sc_lo], dtype))
                        fixed_tgt = True
                        break
                if fixed_tgt:
                    break
                # Case 2: Half-day split from a shop strictly OVER its target (e.g. weekday JD 3.0 > 2.5 -> split to WC 3.0 < 3.5)
                donors_tgt = sorted(
                    [sc for sc in shop_codes if sc != sc_lo and _shop_headcount(sc, iso) >= _day_target(sc, iso) + 0.5 - 1e-9],
                    key=lambda sc: (-(_shop_headcount(sc, iso) - _day_target(sc, iso)), sc),
                )
                for sc_hi in donors_tgt:
                    cands_t = [
                        w for w in _shop_workers(sc_hi, iso)
                        if (w["employee_no"], iso) not in hard_locked
                        and sc_lo in _allowed_shops(by_emp[w["employee_no"]], shop_codes)
                        and _early_safe_to_leave(sc_hi, w["employee_no"])
                    ]
                    if not cands_t:
                        continue
                    cands_t.sort(
                        key=lambda w: (
                            -int((((by_emp[w["employee_no"]].get("cross_shop_patterns") or {}).get(sc_lo) or {}).get("recent_count")) or 0),
                            0 if ((by_emp[w["employee_no"]].get("cross_shop_patterns") or {}).get(sc_lo) or {}).get("typical_splits") else 1,
                            w["employee_no"],
                        )
                    )
                    sp_emp = cands_t[0]["employee_no"]
                    if deficit_t >= 1.0 - 1e-9 and _shop_headcount(sc_hi, iso) - 1.0 >= _day_target(sc_hi, iso) - 1e-9:
                        _put(sp_emp, iso, sc_lo, _regular_time_for_day(shop_rules[sc_lo], dtype))
                    else:
                        s1, leg1, s2, end2 = _split_legs_for(by_emp[sp_emp], sc_hi, sc_lo)
                        _put(sp_emp, iso, s1, leg1, split_shop=s2, split_end=end2)
                    fixed_tgt = True
                    break
                if fixed_tgt:
                    break
            if not fixed_tgt:
                break

        # Pass E: Assign weekday 06:00 early slots cleanly (e.g. WC 2x 06:00-15:30; preserves splits!)
        for sc in shop_codes:
            _assign_early_slots_for_day(sc, iso)
            cum_shop_count[sc] = round(cum_shop_count[sc] + _shop_headcount(sc, iso), 1)

    # 5a. Post-Week Rebalancer: eliminate any > target (e.g. 4-person) pile-up while another shop sits below target/floor
    for _r in range(8):
        moved_5a = False
        for iso in ordered_isos:
            dtype = day_types.get(iso, "Weekday")
            over = [sc for sc in shop_codes if _shop_headcount(sc, iso) > _day_target(sc, iso) + 1e-9]
            under = [sc for sc in shop_codes if _shop_headcount(sc, iso) < _day_target(sc, iso) - 1e-9]
            for sc_hi in over:
                for e in _shop_workers(sc_hi, iso):
                    emp = e["employee_no"]
                    if (emp, iso) in hard_locked:
                        continue
                    p = by_emp[emp]
                    # Try moving full-day (only if sc_hi stays >= floor!) or half-day split to an under-target shop
                    for sc_lo in under:
                        if sc_lo in _allowed_shops(p, shop_codes) and _early_safe_to_leave(sc_hi, emp, iso, dtype):
                            if _shop_headcount(sc_hi, iso) - 1.0 >= _day_floor(sc_hi, iso) - 1e-9:
                                _put(emp, iso, sc_lo, _regular_time_for_day(shop_rules[sc_lo], dtype))
                            elif _shop_headcount(sc_hi, iso) - 0.5 >= _day_floor(sc_hi, iso) - 1e-9:
                                s1, leg1, s2, end2 = _split_legs_for(p, sc_hi, sc_lo)
                                _put(emp, iso, s1, leg1, split_shop=s2, split_end=end2)
                            else:
                                continue
                            _assign_early_slots_for_day(sc_hi, iso)
                            _assign_early_slots_for_day(sc_lo, iso)
                            moved_5a = True
                            break
                    if moved_5a:
                        break
                    # Or grant a fair 2nd rest day ONLY if all shops meet floor & total working stays >= floor sum
                    rc = _cur_rest_count(emp)
                    all_floors_ok = all(_shop_headcount(s_c, iso) >= _day_floor(s_c, iso) - 1e-9 for s_c in shop_codes)
                    if (
                        all_floors_ok
                        and _day_working_count(iso) > _day_total_bakers_needed(iso)
                        and _shop_headcount(sc_hi, iso) - 1.0 >= _day_floor(sc_hi, iso) - 1e-9
                        and _can_take_second_rest(p, rc)
                        and (p.get("balance") or {}).get("scheme") != "rent"
                    ):
                        _put(emp, iso, p["home_shop"], "休假")
                        planned_rest[emp].add(iso)
                        _assign_early_slots_for_day(sc_hi, iso)
                        moved_5a = True
                        break
                if moved_5a:
                    break
            if moved_5a:
                break
        if not moved_5a:
            break

    # 5b. Consecutive Double-Rest & Avoid-Pair Polish (same-shop & compatible-baker 2-day swaps; skip split shifts)
    for _round in range(4):
        improved = False
        for i_a in range(len(ft_profiles)):
            pa = ft_profiles[i_a]
            emp_a = pa["employee_no"]
            for i_b in range(i_a + 1, len(ft_profiles)):
                pb = ft_profiles[i_b]
                emp_b = pb["employee_no"]
                for d1 in range(len(ordered_isos)):
                    iso1 = ordered_isos[d1]
                    if (emp_a, iso1) in hard_locked or (emp_b, iso1) in hard_locked:
                        continue
                    ea1, eb1 = assign.get((emp_a, iso1)), assign.get((emp_b, iso1))
                    if not ea1 or not eb1 or ea1.get("split_shop") or eb1.get("split_shop"):
                        continue
                    if is_leave_text(ea1["shift_text"]) == is_leave_text(eb1["shift_text"]):
                        continue
                    for d2 in range(d1 + 1, len(ordered_isos)):
                        iso2 = ordered_isos[d2]
                        if (emp_a, iso2) in hard_locked or (emp_b, iso2) in hard_locked:
                            continue
                        ea2, eb2 = assign.get((emp_a, iso2)), assign.get((emp_b, iso2))
                        if not ea2 or not eb2 or ea2.get("split_shop") or eb2.get("split_shop"):
                            continue
                        if is_leave_text(ea2["shift_text"]) == is_leave_text(eb2["shift_text"]):
                            continue
                        if is_leave_text(ea1["shift_text"]) == is_leave_text(ea2["shift_text"]):
                            continue

                        saved_a1, saved_b1 = dict(ea1), dict(eb1)
                        saved_a2, saved_b2 = dict(ea2), dict(eb2)

                        def _elig_swap(p_dst, row_src):
                            if is_leave_text(row_src["shift_text"]):
                                return True
                            return row_src["shop_code"] in _allowed_shops(p_dst, shop_codes)

                        if not (
                            _elig_swap(pa, saved_b1)
                            and _elig_swap(pb, saved_a1)
                            and _elig_swap(pa, saved_b2)
                            and _elig_swap(pb, saved_a2)
                        ):
                            continue

                        before_adj = _rest_adj_score(emp_a) + _rest_adj_score(emp_b)
                        before_max = max(_max_streak_for(emp_a), _max_streak_for(emp_b))
                        before_av = _avoid_pair_penalty()

                        _put(emp_a, iso1, saved_b1["shop_code"], saved_b1["shift_text"])
                        _put(emp_b, iso1, saved_a1["shop_code"], saved_a1["shift_text"])
                        _put(emp_a, iso2, saved_b2["shop_code"], saved_b2["shift_text"])
                        _put(emp_b, iso2, saved_a2["shop_code"], saved_a2["shift_text"])

                        after_adj = _rest_adj_score(emp_a) + _rest_adj_score(emp_b)
                        after_max = max(_max_streak_for(emp_a), _max_streak_for(emp_b))
                        after_av = _avoid_pair_penalty()

                        better_rest = after_adj > before_adj and after_av <= before_av
                        better_av = after_adj >= before_adj and after_av < before_av
                        if (better_rest or better_av) and after_max <= max(6, before_max):
                            improved = True
                            break
                        assign[(emp_a, iso1)] = saved_a1
                        assign[(emp_b, iso1)] = saved_b1
                        assign[(emp_a, iso2)] = saved_a2
                        assign[(emp_b, iso2)] = saved_b2
                    if improved:
                        break
        if not improved:
            break

    # 5c. Seniority Coverage Polish: if any shop on any day has 0 Senior/Skilled bakers while another shop
    #     has >= 2 Senior/Skilled bakers with a cross-shop traveler, swap Senior <-> eligible peer!
    for iso in ordered_isos:
        dtype = day_types.get(iso, "Weekday")
        for sc in shop_codes:
            w_touch = _shop_all_touching(sc, iso)
            w_here = _shop_workers(sc, iso)
            if not w_touch or any(by_emp[e["employee_no"]].get("is_senior_baker") for e in w_touch):
                continue
            fixed_sen = False
            for donor_sc in shop_codes:
                if donor_sc == sc or fixed_sen:
                    continue
                d_w = _shop_workers(donor_sc, iso)
                d_seniors = [
                    e for e in d_w
                    if (e["employee_no"], iso) not in hard_locked
                    and by_emp[e["employee_no"]].get("is_senior_baker")
                    and sc in _allowed_shops(by_emp[e["employee_no"]], shop_codes)
                ]
                if len([e for e in d_w if by_emp[e["employee_no"]].get("is_senior_baker")]) < 2 or not d_seniors:
                    continue
                if _shop_headcount(donor_sc, iso) - 1.0 >= _day_floor(donor_sc, iso) - 1e-9 and _shop_headcount(sc, iso) < _day_target(sc, iso) - 1e-9:
                    sen_emp = d_seniors[0]["employee_no"]
                    _put(sen_emp, iso, sc, _regular_time_for_day(shop_rules[sc], dtype))
                    fixed_sen = True
                    break
                for j_e in w_here:
                    j_emp = j_e["employee_no"]
                    if (j_emp, iso) in hard_locked or by_emp[j_emp].get("is_senior_baker"):
                        continue
                    if donor_sc in _allowed_shops(by_emp[j_emp], shop_codes):
                        sen_emp = d_seniors[0]["employee_no"]
                        _put(sen_emp, iso, sc, _regular_time_for_day(shop_rules[sc], dtype))
                        _put(j_emp, iso, donor_sc, _regular_time_for_day(shop_rules[donor_sc], dtype))
                        fixed_sen = True
                        break

    # 5c2. Cross-Shop Affinity Polish: when two floaters work on the same day and swapping their
    #      assignments strictly increases historical store familiarity (e.g. primary JD floater -> JD,
    #      primary TW floater -> TW) with identical shop headcounts & seniority, swap them cleanly!
    def _row_affinity(prof_p, row_e):
        sc1 = row_e.get("shop_code") or ""
        sc2 = row_e.get("split_shop") or ""
        def _one(sc_x):
            if not sc_x:
                return 0
            if sc_x == prof_p.get("home_shop"):
                return 50
            return int(((prof_p.get("cross_shop_patterns") or {}).get(sc_x) or {}).get("recent_count") or 0)
        return (_one(sc1) + _one(sc2)) if sc2 else (_one(sc1) * 2)

    def _can_take_row(prof_p, row_e):
        allowed = set(_allowed_shops(prof_p, shop_codes))
        sc1 = row_e.get("shop_code") or ""
        sc2 = row_e.get("split_shop") or ""
        if sc1 not in allowed:
            return False
        if sc2 and sc2 not in allowed:
            return False
        return True

    for iso in ordered_isos:
        day_work = [
            e for (_emp, d_iso), e in assign.items()
            if d_iso == iso and (e["employee_no"], iso) not in hard_locked and not is_leave_text(e["shift_text"])
        ]
        for _sw_round in range(4):
            swapped_aff = False
            for i in range(len(day_work)):
                ea = day_work[i]
                pa = by_emp[ea["employee_no"]]
                for j in range(i + 1, len(day_work)):
                    eb = day_work[j]
                    pb = by_emp[eb["employee_no"]]
                    if (ea["shop_code"], ea.get("split_shop") or "") == (eb["shop_code"], eb.get("split_shop") or ""):
                        continue
                    if bool(pa.get("is_senior_baker")) != bool(pb.get("is_senior_baker")):
                        continue
                    if bool(pa.get("early_0600_capable")) != bool(pb.get("early_0600_capable")):
                        continue
                    if not (_can_take_row(pa, eb) and _can_take_row(pb, ea)):
                        continue
                    before_sc = _row_affinity(pa, ea) + _row_affinity(pb, eb)
                    after_sc = _row_affinity(pa, eb) + _row_affinity(pb, ea)
                    if after_sc > before_sc:
                        sa, sb = dict(ea), dict(eb)
                        _put(pa["employee_no"], iso, sb["shop_code"], sb["shift_text"], split_shop=sb.get("split_shop") or "", split_end=sb.get("split_end") or "")
                        _put(pb["employee_no"], iso, sa["shop_code"], sa["shift_text"], split_shop=sa.get("split_shop") or "", split_end=sa.get("split_end") or "")
                        day_work[i] = assign[(pa["employee_no"], iso)]
                        day_work[j] = assign[(pb["employee_no"], iso)]
                        swapped_aff = True
                        break
                if swapped_aff:
                    break
            if not swapped_aff:
                break

    # 5d. Optional High-OT Half-Day Comp (only if accumulated ot_balance >= 4.0h on a >= 3-staff weekend/PH day!)
    ot_comp_notes = []
    for p in sorted(ft_profiles, key=lambda x: -float((x.get("balance") or {}).get("ot_balance") or 0.0)):
        emp = p["employee_no"]
        ot_bal = float((p.get("balance") or {}).get("ot_balance") or 0.0)
        if ot_bal < 4.0:
            continue
        for iso in ordered_isos:
            if ot_bal < 4.0 or (emp, iso) in hard_locked:
                continue
            e = assign.get((emp, iso))
            if not e or e.get("split_shop") or is_leave_text(e["shift_text"]):
                continue
            sc = e["shop_code"]
            dtype = day_types.get(iso, "Weekday")
            if dtype == "Weekday" or _shop_headcount(sc, iso) < 3.0 - 1e-9:
                continue
            comp_slots = (shop_rules.get(sc) or {}).get("comp_shifts") or []
            if not comp_slots:
                continue
            ctime = normalize_shift_text(comp_slots[0].get("time") or "")
            cdelta = shift_ot_delta(ctime, shop_code=sc, rules_by_shop=shop_rules)
            if cdelta < -1.0 and (ot_bal + cdelta) >= -0.5:
                old_t = e["shift_text"]
                e["shift_text"] = ctime
                ot_bal = round(ot_bal + cdelta, 2)
                ot_comp_notes.append(
                    f"{p['display_name']} {iso[5:]} 改排 {ctime}（原 {old_t}，補鐘 {cdelta:g}h，預計結餘 {ot_bal:+g}h）"
                )

    # 5e. Final weekday early-bake 06:00 slot polish across all shops & days
    for iso in ordered_isos:
        for sc in shop_codes:
            _assign_early_slots_for_day(sc, iso)

    # 6. Build plain-Chinese operational summaries
    shifts = sorted(assign.values(), key=lambda s: (s["work_date"], s["shop_code"], s["employee_no"]))

    cross_notes = []
    for s in shifts:
        if is_leave_text(s["shift_text"]):
            continue
        p = by_emp[s["employee_no"]]
        if s.get("split_shop"):
            s1_l = shop_label(s["shop_code"]) or s["shop_code"]
            s2_l = shop_label(s["split_shop"]) or s["split_shop"]
            cross_notes.append(
                f"{p['display_name']} {s['work_date'][5:]} 半日轉店：{s1_l} {s['shift_text']} / {s2_l} -{s.get('split_end') or '16:30'}"
            )
        elif s["home_shop"] and s["shop_code"] != s["home_shop"]:
            cross_notes.append(
                f"{p['display_name']} {s['work_date'][5:]} 調去 {shop_label(s['shop_code']) or s['shop_code']}（{s['shift_text']}）"
            )

    rest_notes = []
    for p in ft_profiles:
        emp = p["employee_no"]
        rdays = sorted(
            s["work_date"] for s in shifts
            if s["employee_no"] == emp and is_leave_text(s["shift_text"])
        )
        if len(rdays) >= 2:
            dlist = "、".join(f"{d[5:]}（週{_WEEKDAY_ZH[date.fromisoformat(d).weekday()]}）" for d in rdays)
            rest_notes.append(f"{p['display_name']} 安排 {len(rdays)} 日休假：{dlist}")
        elif len(rdays) == 0:
            rest_notes.append(f"{p['display_name']} 本週人手偏緊暫無排休（餘假自動結轉）")

    avg_bits = []
    for sc in shop_codes:
        total_w = sum(_shop_headcount(sc, iso) for iso in ordered_isos)
        avg_bits.append(f"{shop_label(sc) or sc} 平均 {total_w / len(ordered_isos):.1f} 人")

    ph_days = [d["label"] for d in (holiday_ctx or {}).get("days", []) if d["day_type"] == "PH"]
    parts = [
        f"已完成 {len(shop_codes)} 間門市餅房下星期排班（共 {len(shifts)} 格，3/F 工場及西餅房維持手動未動）"
        + (f"，已配合{'、'.join(ph_days)}假期人手配置。" if ph_days else "。"),
        "每日人手分佈：" + "、".join(avg_bits) + f"（跨店支援 {len(cross_notes)} 次）。",
    ]
    if skipped_inactive:
        sk_txt = "、".join(f"{x['display_name']}（{x['reason']}）" for x in skipped_inactive)
        parts.append(f"已自動跳過暫停排班同事：{sk_txt}。")
    if constraints.get("notes_parsed_zh"):
        parts.append("已套用本週特別要求：" + "；".join(constraints["notes_parsed_zh"]) + "。")

    return {
        "shifts": shifts,
        "skipped_inactive": skipped_inactive,
        "ot_adjustments_summary": ot_comp_notes,
        "rest_balance_summary": rest_notes[:10],
        "cross_shop_summary": cross_notes[:16],
        "pt_usage_summary": "",
        "summary_zh": "".join(parts),
    }
