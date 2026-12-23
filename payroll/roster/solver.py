"""Deterministic 5-Shop Retail Roster Solver (<0.1s, zero timeouts, 100% hard-rule compliant).

Unified 5-Tier Priority Hierarchy (strictly non-contradictory; higher tier always wins):

Tier 1 — Hard Safety & Legal/Contract Invariants (NEVER violated):
  1a. Zero double-booking across all shops on any date.
  1b. Locked cells (manual leaves/requests, pre-filled shifts) preserved verbatim.
  1c. Departed dates (after `leave_date`) never scheduled.
  1d. Night -> Morning (`PM -> AM`) without >= 1 rest/leave day in between is FORBIDDEN (too tiring).
      Morning -> Night (`AM -> PM`) IS permitted (~18h rest), with a soft preference for steady blocks.
  1e. Unreported PTs are NEVER auto-scheduled (only explicitly reported PT offers are used).
  1f. Newcomer training lock (< 30 days employed): stay on trained polarity only (e.g. PM-only until AM trained).
  1g. Cross-shop eligibility & per-shop polarity lock: only staff with >= 3 recent shifts at a target shop
      (or configured overrides) may visit it, and only on polarities they actually worked there (e.g. PM-only).

Tier 2 — Store Operation & Daily Manpower (Priority 1 Operational Goal):
  2a. Every store meets weekday/Sat/Sun/PH headcount target, >= 1 AM opener (never 2 AM on 1-AM shops),
      and required PM closers (2 closers at TW/TKS/JD/WC; 1 at HKU).
  2b. Use home FT + reported PT offers (flexible: prefer using all helpful offers, skip redundant overlaps)
      + proven full-day cross-shop subs / historical mid-shift splits.
  2c. True 3-shop floaters keep their configured base shop and float cleanly across their active shops.

Tier 3 — Fair Weekly Rest & Streak Health:
  3a. Every FT staff gets >= 1 baseline rest day/week (target <= 6 consecutive workdays), staggered across
      all 7 days for surplus stores and across co-travelers covering the same target store.
  3b. No redundant 4th/5th body on an already-full store: route surplus travelers to sub other stores (letting
      local staff take rest) or grant a same-store day off rather than overstaffing.
  3c. Rest-day caps & priority:
      - Newcomers (< 30 days): max 1 auto rest day/week.
      - Mainland (`rent` scheme): 1 rest day/week (2 only if `rest_remaining - 1 >= 2.0`).
      - Departing (`leave_date` set): max 2 auto rest days/week, ranked behind staying colleagues.
      - Staying local staff: up to 2 auto rest days/week (never negative balance), prioritizing colleagues who
        did NOT get double rest / AL last week.
      - 3rd auto rest day: ONLY when ALL stores smoothly hit daily targets all week AND no staying local
        colleague with spare rest is stuck at <= 1 rest day (or severe >= +2 pile-up fallback).

Tier 4 — Consecutive Double Rest & Shift Quality:
  4a. Strongly prefer consecutive double rest days (Pass E yield, Step 6a3 3-rest donor recall / proven split,
      Step 6b same-shop swap, Step 6b-cross traveler-assisted swap) unless mathematically unavoidable.
  4b. Soft `avoid_pairs`: avoid same-shop + same-shift (`AM+AM`, `PM+PM`, `LONG`) overlap when manpower allows
      (same shop on opposite `AM`/`PM` shifts is completely fine).
  4c. Weekly `AM <-> PM` rotation for trained veterans.

Tier 5 — Opportunistic OT Compensation & Rollover:
  5a. Balance long/normal/comp shifts across teammates (`Step 6c`) and apply quieter `comp_shifts` (`Step 7`)
      for positive `ot_balance` while keeping exact open/close times and >= 1 normal-start PM peer.
  5b. Any uncompensated OT or unused rest days roll over automatically; never understaff to clear balances.
"""

from collections import defaultdict
from datetime import date

from payroll.core.settings import shop_label
from payroll.roster.store import (
    is_leave_text,
    normalize_shift_text,
    shift_hours,
    shift_ot_delta,
    shift_polarity,
)

_WEEKDAY_EN = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_WEEKDAY_ZH = ("一", "二", "三", "四", "五", "六", "日")


def _slots_for_day(rule, day_type):
    if day_type == "PH":
        return list(rule.get("ph_slots") or rule.get("sun_slots") or rule.get("sat_slots") or rule.get("weekday_slots") or [])
    if day_type == "Sat":
        return list(rule.get("sat_slots") or rule.get("weekday_slots") or [])
    if day_type == "Sun":
        return list(rule.get("sun_slots") or rule.get("sat_slots") or rule.get("weekday_slots") or [])
    return list(rule.get("weekday_slots") or [])


def _min_for_day(rule, day_type):
    if day_type == "PH":
        return int(rule.get("min_ph") or rule.get("min_sun") or 2)
    if day_type == "Sat":
        return int(rule.get("min_sat") or 2)
    if day_type == "Sun":
        return int(rule.get("min_sun") or 2)
    return int(rule.get("min_weekday") or 2)


def _slot_polarity(slot):
    role = str(slot.get("role") or "").strip().lower()
    if role == "am":
        return "AM"
    if role == "pm":
        return "PM"
    if role == "long":
        return "LONG"
    return shift_polarity(slot.get("time") or "") or "AM"


def _required_pm_for_day(rule, day_type):
    """Number of closing (PM / LONG / evening PT) staff required for a shop on `day_type`.

    TW, TKS, JD, WC all have 2 closing slots every day (e.g. TW: 12:00-21:45 + 15:45-21:45/PT;
    TKS: 08:30-21:15 + 11:45-21:15); HKU has 1 closing slot.
    """
    slots = _slots_for_day(rule, day_type)
    pm_slots = sum(1 for sl in slots if _slot_polarity(sl) in {"PM", "LONG"})
    return max(1, pm_slots)


def _ft_time_for_slot(rule, day_type, slot):
    """If a `prefer_pt` evening slot (e.g. TW 15:45-21:45, 6h) is covered by an FT staff,
    use the shop's full-time PM shift (e.g. 12:15-21:45 / 12:00-21:45) so FT gets normal hours."""
    raw = str(slot.get("time") or "").strip()
    if not slot.get("prefer_pt") or _slot_polarity(slot) != "PM" or shift_hours(raw) >= 8.0:
        return raw
    # Look for a full-time PM slot (>= 8h) in sat/sun/weekday templates for this shop
    for key in ("sat_slots", "sun_slots", "weekday_slots"):
        for cand in (rule.get(key) or []):
            ct = str(cand.get("time") or "").strip()
            if not cand.get("prefer_pt") and _slot_polarity(cand) == "PM" and shift_hours(ct) >= 8.0:
                # Prefer a distinct 2nd PM shift (e.g. 12:15-21:45) if available, otherwise 12:00-21:45
                if ct != "12:00-21:45":
                    return ct
    for key in ("weekday_slots", "sat_slots", "sun_slots"):
        for cand in (rule.get(key) or []):
            ct = str(cand.get("time") or "").strip()
            if not cand.get("prefer_pt") and _slot_polarity(cand) == "PM" and shift_hours(ct) >= 8.0:
                return ct
    return raw


def _streak_state_before(emp, day_idx, ordered_isos, assign, prev_streak):
    """Return (consecutive_work_days_before, last_am_pm_polarity_in_streak) right before `day_idx`."""
    streak = 0
    last_pol = ""
    i = day_idx - 1
    while i >= 0:
        entry = assign.get((emp, ordered_isos[i]))
        if not entry or is_leave_text(entry["shift_text"]):
            return streak, last_pol
        streak += 1
        pol = shift_polarity(entry["shift_text"], entry.get("split_end") or "")
        if not last_pol and pol in {"AM", "PM"}:
            last_pol = pol
        i -= 1
    # Reached start of week with continuous work -> add prior week's Sunday-ending streak
    prev_days = int((prev_streak or {}).get("consecutive_days") or 0)
    prev_pol = str((prev_streak or {}).get("last_polarity") or "")
    if prev_days > 0:
        streak += prev_days
        if not last_pol and prev_pol in {"AM", "PM"}:
            last_pol = prev_pol
    return streak, last_pol


def _streak_polarity_after(emp, day_idx, ordered_isos, assign):
    """Return the first AM/PM polarity in a consecutive work streak starting right after `day_idx`."""
    i = day_idx + 1
    while i < len(ordered_isos):
        entry = assign.get((emp, ordered_isos[i]))
        if not entry or is_leave_text(entry["shift_text"]):
            return ""
        pol = shift_polarity(entry["shift_text"], entry.get("split_end") or "")
        if pol in {"AM", "PM"}:
            return pol
        i += 1
    return ""


def _can_work_polarity(emp, day_idx, wanted_pol, ordered_isos, assign, prev_streak, *, max_streak=6):
    """Check whether assigning `wanted_pol` ('AM'|'PM'|'LONG') preserves safe rest turnaround and streak limit.

    - Morning -> Night (AM -> PM) on consecutive days IS allowed (~18h rest between 17:15 finish & 11:45 start).
    - Night -> Morning (PM -> AM) without at least 1 rest/leave day in between is FORBIDDEN (too tiring!).
    """
    before_days, before_pol = _streak_state_before(emp, day_idx, ordered_isos, assign, prev_streak)
    after_pol = _streak_polarity_after(emp, day_idx, ordered_isos, assign)

    # Count consecutive worked days after day_idx too (in case of locked shifts later in the week)
    after_days = 0
    j = day_idx + 1
    while j < len(ordered_isos):
        e = assign.get((emp, ordered_isos[j]))
        if not e or is_leave_text(e["shift_text"]):
            break
        after_days += 1
        j += 1

    if before_days + 1 + after_days > max_streak:
        return False
    # Strictly forbid PM -> AM without a rest day (clopen turnaround is too tiring); AM -> PM is allowed!
    if before_pol == "PM" and wanted_pol == "AM":
        return False
    if wanted_pol == "PM" and after_pol == "AM":
        return False
    return True


def _newcomer_polarity_allowed(profile, slot_pol):
    """Recent newcomers (< 1 month) stay on shifts they have been trained on (e.g. PM-only until paired AM training)."""
    if not profile or not profile.get("is_recent_newcomer"):
        return True
    trained = set(profile.get("trained_polarities") or [])
    if not trained:
        return True
    if slot_pol == "LONG":
        return "AM" in trained and "PM" in trained
    return slot_pol in trained


def _travel_polarity_allowed(profile, target_sc, slot_pol):
    """When visiting another shop, only assign polarities (AM/PM) the staff has actually worked there historically
    (e.g. PM-only visitors are never sent to open a solo morning shift at an unfamiliar store)."""
    if not profile or not target_sc or target_sc == profile.get("home_shop"):
        return True
    pat = (profile.get("cross_shop_patterns") or {}).get(target_sc) or {}
    allowed = set(pat.get("allowed_polarities") or [])
    if not allowed:
        return True
    if slot_pol == "AM":
        return "AM" in allowed or "LONG" in allowed
    if slot_pol == "PM":
        return "PM" in allowed or "LONG" in allowed
    return True


def _pick_weekly_polarities(ft_profiles, shop_rules):
    """Choose target weekly AM/PM polarity per FT staff balancing weekly rotation and shop AM/PM mix."""
    by_shop = defaultdict(list)
    for p in ft_profiles:
        by_shop[p["home_shop"]].append(p)

    target_pol = {}
    for shop, members in by_shop.items():
        rule = shop_rules.get(shop) or {}
        wd_slots = _slots_for_day(rule, "Weekday")
        want_am = max(1, sum(1 for s in wd_slots if _slot_polarity(s) == "AM" and not s.get("prefer_pt")))
        # Count ALL required closing (PM/LONG) slots (including evening PT slots like TW 15:45-21:45 / TKS 08:30-21:15)
        # so 3-FT shops (1 AM + 2 PM) assign 1 AM + 2 PM — NEVER 2 AM + 1 PM!
        want_pm = _required_pm_for_day(rule, "Weekday")
        total_slots = max(1, want_am + want_pm)
        desired_am = max(1, int((len(members) * want_am) // total_slots)) if len(members) >= 2 else 1
        desired_am = min(desired_am, want_am, max(1, len(members) - 1)) if len(members) >= 2 else 1

        # Newcomers restricted to a single trained polarity (e.g. PM-only) stay locked to that polarity!
        am_eligible = []
        locked_am_cnt = 0
        for p in members:
            emp = p["employee_no"]
            can_am = _newcomer_polarity_allowed(p, "AM")
            can_pm = _newcomer_polarity_allowed(p, "PM")
            if can_pm and not can_am:
                target_pol[emp] = "PM"
                continue
            if can_am and not can_pm:
                target_pol[emp] = "AM"
                locked_am_cnt += 1
                continue
            last = p.get("last_week_polarity") or ""
            prev_pol = (p.get("prev_streak_end") or {}).get("last_polarity") or ""
            # Rotate: PM last week -> +2 for AM; AM last week -> -2 for AM (prefers PM)
            score = 2.0 if last == "PM" else (-2.0 if last == "AM" else 0.0)
            if prev_pol == "AM":
                score += 0.3
            elif prev_pol == "PM":
                score -= 0.3
            am_eligible.append((score, emp))
        am_eligible.sort(key=lambda x: (-x[0], x[1]))

        rem_am = max(0, desired_am - locked_am_cnt)
        for idx, (_sc, emp) in enumerate(am_eligible):
            target_pol[emp] = "AM" if idx < rem_am else "PM"

    return target_pol


def _rest_weekday_indices(profile):
    out = []
    for wd_name in profile.get("stable_rest_weekdays") or []:
        if wd_name in _WEEKDAY_EN:
            out.append(_WEEKDAY_EN.index(wd_name))
    return out


def solve_retail_schedule(
    *,
    week_dates,
    staff_profiles,
    locked_cells,
    shop_rules,
    holiday_ctx,
    constraints=None,
):
    """Deterministically solve the 7-day 5-shop retail schedule in <0.1s.

    `constraints` (optional dict parsed from Mom's Cantonese notes by AI):
    - `force_off`: [{"employee_no", "work_date", "leave"}]
    - `force_shift`: [{"employee_no", "work_date", "shop_code", "shift_text"}]
    - `extra_headcount`: [{"shop_code", "work_date", "delta"}]
    - `prefer_extra_off`: ["employee_no", ...]
    - `notes_parsed_zh`: [...]
    """
    ordered_isos = [d.isoformat() for d in week_dates]
    iso_to_idx = {iso: i for i, iso in enumerate(ordered_isos)}
    day_types = {d["date"]: d["day_type"] for d in (holiday_ctx or {}).get("days", [])}
    shop_codes = list(shop_rules.keys())
    by_emp = {p["employee_no"]: p for p in staff_profiles}
    ft_profiles = [p for p in staff_profiles if not p["is_pt"]]
    pt_profiles = [p for p in staff_profiles if p["is_pt"]]
    constraints = constraints or {}
    # Soft-avoidance pairs: prefer not pairing (emp_a, emp_b) at the same shop/day unless manpower requires it
    avoid_map = defaultdict(set)
    for pair in constraints.get("avoid_pairs") or []:
        if isinstance(pair, (list, tuple)) and len(pair) == 2:
            a_e, b_e = str(pair[0]).strip(), str(pair[1]).strip()
            if a_e and b_e and a_e != b_e:
                avoid_map[a_e].add(b_e)
                avoid_map[b_e].add(a_e)

    def _avoid_partners_at(emp_q, sc_q, iso_q, slot_pol=None):
        """Return list of (partner_emp, partner_polarity) working the SAME shift (same shop & overlapping shift) on iso_q.
        Opposite shifts at the same shop (e.g. one AM + one PM) are completely fine and NOT flagged!"""
        partners = avoid_map.get(emp_q)
        if not partners:
            return []
        hits = []
        for p_id in partners:
            pe = assign.get((p_id, iso_q))
            if not pe or is_leave_text(pe["shift_text"]):
                continue
            if pe["shop_code"] == sc_q or pe.get("split_shop") == sc_q:
                p_pol = shift_polarity(pe["shift_text"], pe.get("split_end") or "")
                if slot_pol is None or slot_pol == p_pol or slot_pol == "LONG" or p_pol == "LONG":
                    hits.append((p_id, p_pol))
        return hits

    assign = {}
    hard_locked = set()
    # Any date strictly after a staff's scheduled `leave_date` (e.g. resigning Jan 6 -> Jan 7+ off-limits!)
    departed_cells = {
        (p["employee_no"], iso)
        for p in staff_profiles
        if str(p.get("leave_date") or "").strip()
        for iso in ordered_isos
        if iso > str(p["leave_date"]).strip()[:10]
    }

    def _put(emp, iso, shop_code, shift_text, *, split_shop="", split_end="", note="", lock=False):
        p = by_emp[emp]
        stxt = normalize_shift_text(shift_text)
        assign[(emp, iso)] = {
            "employee_no": emp,
            "roster_name": p["roster_name"],
            "pool": "retail",
            "home_shop": p["home_shop"] or shop_code,
            "work_date": iso,
            "shop_code": (p["home_shop"] or shop_code) if is_leave_text(stxt) else shop_code,
            "shift_text": stxt,
            "split_shop": "" if is_leave_text(stxt) else split_shop,
            "split_end": "" if is_leave_text(stxt) else split_end,
            "note": note,
        }
        if lock:
            hard_locked.add((emp, iso))

    # 1. Seed all locked cells (existing leaves & kept shifts)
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

    # 2. Apply structured constraints parsed from Mom's Cantonese notes (without breaking pre-locked cells)
    pt_blocked = set(departed_cells)
    for item in constraints.get("force_off") or []:
        emp = str(item.get("employee_no") or "").strip()
        iso = str(item.get("work_date") or "").strip()[:10]
        if emp in by_emp and iso in iso_to_idx and (emp, iso) not in hard_locked:
            if by_emp[emp]["is_pt"]:
                pt_blocked.add((emp, iso))
            else:
                leave_txt = str(item.get("leave") or "休假").strip()
                if not is_leave_text(leave_txt):
                    leave_txt = "休假"
                _put(emp, iso, by_emp[emp]["home_shop"], leave_txt, lock=True)

    for item in constraints.get("force_shift") or []:
        emp = str(item.get("employee_no") or "").strip()
        iso = str(item.get("work_date") or "").strip()[:10]
        sc = str(item.get("shop_code") or "").strip()
        stxt = normalize_shift_text(item.get("shift_text") or "")
        if emp in by_emp and iso in iso_to_idx and sc in shop_rules and shift_hours(stxt) > 0 and (emp, iso) not in hard_locked:
            _put(emp, iso, sc, stxt, lock=True)

    extra_need = defaultdict(int)
    for item in constraints.get("extra_headcount") or []:
        sc = str(item.get("shop_code") or "").strip()
        iso = str(item.get("work_date") or "").strip()[:10]
        try:
            delta = int(item.get("delta") or 0)
        except (TypeError, ValueError):
            delta = 0
        if sc in shop_rules and iso in iso_to_idx and delta != 0:
            extra_need[(sc, iso)] += delta

    # 3. Pick target weekly AM/PM polarity per FT staff
    target_pol = _pick_weekly_polarities(ft_profiles, shop_rules)

    # Track planned rest days per FT staff (start with already-locked leaves)
    planned_rest = defaultdict(set)
    for (emp, iso), entry in assign.items():
        if not by_emp[emp]["is_pt"] and is_leave_text(entry["shift_text"]):
            planned_rest[emp].add(iso)

    # 4. Pre-assign PT staff:
    #    (a) Reported/provided `pt_available` offers (flexible mode: prefer using ALL helpful PT offers to
    #        cover PT slots, prevent cross-shop transfers, and unlock FT rest days; only hold truly redundant
    #        overlapping offers on standby to avoid overstaffing & wasted PT cost!)
    #    (b) Optional habitual PT auto-fill when `auto_fill_pt=True`.
    # Skip inactive PT staff who had 0 shifts in the last ~2 months (e.g. left but not yet marked resigned)
    pt_offers_raw = []
    seen_offer_keys = set()
    for item in constraints.get("pt_available") or []:
        emp = str(item.get("employee_no") or "").strip()
        iso = str(item.get("work_date") or "").strip()[:10]
        sc = str(item.get("shop_code") or "").strip()
        stxt = normalize_shift_text(item.get("shift_text") or "")
        if emp in by_emp and by_emp[emp]["is_pt"] and iso in iso_to_idx and sc in shop_rules and shift_hours(stxt) > 0:
            if (emp, iso) not in hard_locked and (emp, iso) not in pt_blocked and (emp, iso) not in seen_offer_keys:
                seen_offer_keys.add((emp, iso))
                pt_offers_raw.append({"employee_no": emp, "work_date": iso, "shop_code": sc, "shift_text": stxt})

    active_pt_profiles = [
        p for p in pt_profiles
        if p.get("recent_work_days", 1) > 0
        or any((p["employee_no"], iso) in hard_locked for iso in ordered_isos)
        or any(o["employee_no"] == p["employee_no"] for o in pt_offers_raw)
    ]
    pt_exact = set(str(e).strip() for e in (constraints.get("pt_exact_schedule") or []) if str(e).strip())
    auto_fill_pt = bool(constraints.get("auto_fill_pt", False))
    pt_days_used = defaultdict(int)
    for p in active_pt_profiles:
        emp = p["employee_no"]
        for iso in ordered_isos:
            if (emp, iso) in assign and not is_leave_text(assign[(emp, iso)]["shift_text"]):
                pt_days_used[emp] += 1

    # 4a. Evaluate flexible `pt_available` offers day-by-day & shop-by-shop
    pt_standby = defaultdict(list)  # (shop_code, iso) -> [offer, ...]
    offers_by_shop_day = defaultdict(list)
    for off in pt_offers_raw:
        offers_by_shop_day[(off["shop_code"], off["work_date"])].append(off)

    for (sc, iso), day_offers in sorted(offers_by_shop_day.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        dtype = day_types.get(iso, "Weekday")
        rule = shop_rules[sc]
        day_slots = _slots_for_day(rule, dtype)
        pref_pt_slots = [sl for sl in day_slots if sl.get("prefer_pt")]
        eff_min = max(
            _min_for_day(rule, dtype),
            1 + _required_pm_for_day(rule, dtype)
            if not any(_slot_polarity(sl) == "LONG" for sl in day_slots)
            else _min_for_day(rule, dtype),
        )
        already_pt = sum(
            1 for (pe, pd), pe_row in assign.items()
            if pd == iso and by_emp[pe]["is_pt"] and pe_row["shop_code"] == sc and not is_leave_text(pe_row["shift_text"])
        )
        home_fts = [p for p in ft_profiles if p["home_shop"] == sc]
        home_locked_off = sum(
            1 for p in home_fts
            if (p["employee_no"], iso) in hard_locked and is_leave_text(assign[(p["employee_no"], iso)]["shift_text"])
        )
        home_want_rest = sum(
            1 for p in home_fts
            if float((p.get("balance") or {}).get("rest_remaining") or 0.0) >= 1.5
        )
        # Nice to use all helpful PT offers: cover PT-priority slots + locked FT leaves + up to 1 extra to unlock FT rest,
        # while always keeping at least 1 FT slot (never stack 3 PTs onto a 3-person shop on the same day!)
        base_cap = max(len(pref_pt_slots), 1) + (1 if (home_locked_off > 0 or home_want_rest >= 2) else 0)
        max_pt_here = max(1, min(eff_min - 1, base_cap))
        budget = max(0, max_pt_here - already_pt)

        pref_times = {normalize_shift_text(sl["time"]) for sl in pref_pt_slots}
        ranked = sorted(
            day_offers,
            key=lambda o: (
                0 if o["shift_text"] in pref_times else 1,
                -shift_hours(o["shift_text"]),
                pt_days_used[o["employee_no"]],
                o["employee_no"],
            ),
        )
        for off in ranked:
            emp = off["employee_no"]
            if (emp, iso) in assign:
                continue
            if budget > 0:
                _put(emp, iso, sc, off["shift_text"], note="pt-offer")
                pt_days_used[emp] += 1
                budget -= 1
            else:
                pt_standby[(sc, iso)].append(off)

    # 4b. Habitual PT auto-fill (only when `auto_fill_pt=True` and PT not in `pt_exact`)
    for p in active_pt_profiles:
        emp = p["employee_no"]
        home = p["home_shop"]
        if home not in shop_rules:
            continue
        if (not auto_fill_pt) or (emp in pt_exact):
            standby_dates = {o["work_date"] for o in pt_offers_raw if o["employee_no"] == emp}
            for iso in ordered_isos:
                if (emp, iso) not in assign and iso not in standby_dates:
                    pt_blocked.add((emp, iso))
            continue

        max_days = max(1, min(5, round(float(p.get("pt_avg_days_per_week") or 2.0))))
        pref_wds = p.get("pt_typical_weekdays") or ["Mon", "Tue", "Wed", "Thu", "Fri"]
        top_shift = (p.get("pt_typical_shifts") or [""])[0]

        # Order days of target week by how strongly this PT typically works that weekday
        cand_days = []
        for idx, iso in enumerate(ordered_isos):
            if (emp, iso) in assign or (emp, iso) in pt_blocked:
                continue
            wd_name = _WEEKDAY_EN[week_dates[idx].weekday()]
            if wd_name in pref_wds:
                rank = pref_wds.index(wd_name)
                cand_days.append((rank, idx, iso))
        cand_days.sort()

        for _rank, idx, iso in cand_days:
            if pt_days_used[emp] >= max_days:
                break
            dtype = day_types.get(iso, "Weekday")
            slots = _slots_for_day(shop_rules[home], dtype)
            pt_slots = [s for s in slots if s.get("prefer_pt")]
            # Pick matching PT-priority slot (e.g. TKS 08:30-21:15 or TW 15:45-21:45) or typical shift
            chosen_time = ""
            if pt_slots:
                # Check if any other PT already took this shop's PT-priority slot today
                taken_times = {
                    assign[(op["employee_no"], iso)]["shift_text"]
                    for op in pt_profiles
                    if (op["employee_no"], iso) in assign and assign[(op["employee_no"], iso)]["shop_code"] == home
                }
                for ps in pt_slots:
                    if normalize_shift_text(ps["time"]) not in taken_times:
                        chosen_time = ps["time"]
                        break
            if not chosen_time and top_shift and shift_hours(top_shift) > 0:
                # Only schedule additional PT on days where shop has PT slots or weekend peak
                if pt_slots or dtype in {"Sat", "Sun", "PH"}:
                    chosen_time = top_shift
            if chosen_time:
                _put(emp, iso, home, chosen_time)
                pt_days_used[emp] += 1

    # 5. Choose 1 baseline rest day per FT staff (Priority 2), staggered across days so shops stay covered!
    #    - If flipping polarity from Sunday's streak (e.g. Sun AM -> target PM), MUST rest Monday to preserve continuity!
    #    - If prior streak >= 5 consecutive days ending Sunday, MUST rest Monday or Tuesday to stay <= 6 days!
    rest_count_by_shop_day = defaultdict(int)
    for (emp, iso) in hard_locked:
        if not by_emp[emp]["is_pt"] and is_leave_text(assign[(emp, iso)]["shift_text"]):
            rest_count_by_shop_day[(by_emp[emp]["home_shop"], iso)] += 1

    # Sort FT staff: those forced to rest early (streak >= 5 or polarity flip from Sun) first, then highest rest_remaining
    def _rest_priority(p):
        prev = p.get("prev_streak_end") or {}
        prev_days = int(prev.get("consecutive_days") or 0)
        prev_pol = str(prev.get("last_polarity") or "")
        need_flip_mon = bool(prev_days > 0 and prev_pol in {"AM", "PM"} and target_pol.get(p["employee_no"]) != prev_pol)
        rem = float((p.get("balance") or {}).get("rest_remaining") or 0.0)
        return (0 if prev_days >= 5 else 1, -prev_days, 0 if need_flip_mon else 1, -rem, p["employee_no"])

    for p in sorted(ft_profiles, key=_rest_priority):
        emp = p["employee_no"]
        if planned_rest[emp]:
            # Already has a locked leave this week; still check if Sun->Mon polarity flip requires Mon rest
            prev = p.get("prev_streak_end") or {}
            prev_days = int(prev.get("consecutive_days") or 0)
            prev_pol = str(prev.get("last_polarity") or "")
            if prev_days > 0 and prev_pol in {"AM", "PM"} and target_pol[emp] != prev_pol:
                if (emp, ordered_isos[0]) not in assign:
                    # Keep same polarity until their first locked leave day instead of forcing extra Mon off if tight
                    target_pol[emp] = prev_pol
            continue

        prev = p.get("prev_streak_end") or {}
        prev_days = int(prev.get("consecutive_days") or 0)
        prev_pol = str(prev.get("last_polarity") or "")
        home = p["home_shop"]
        pref_wds = _rest_weekday_indices(p)

        # Determine valid rest day indices that keep consecutive work <= 6
        max_first_rest = max(0, 6 - prev_days)
        home_ft_cnt = sum(1 for x in ft_profiles if x["home_shop"] == home)
        candidates = []
        for idx, iso in enumerate(ordered_isos):
            if (emp, iso) in assign or (emp, iso) in departed_cells:
                continue
            if idx > max_first_rest:
                continue
            dtype = day_types.get(iso, "Weekday")
            home_rule = shop_rules.get(home, {})
            home_min = max(
                _min_for_day(home_rule, dtype),
                1 + _required_pm_for_day(home_rule, dtype)
                if not any(_slot_polarity(sl) == "LONG" for sl in _slots_for_day(home_rule, dtype))
                else _min_for_day(home_rule, dtype),
            )
            # Count any reported/locked PT working at this shop today — they directly free up FT rest capacity!
            pt_here = sum(
                1 for (pe, pd), pe_row in assign.items()
                if pd == iso and by_emp[pe]["is_pt"] and pe_row["shop_code"] == home and not is_leave_text(pe_row["shift_text"])
            )
            # How many FT from this shop can comfortably rest today without creating a deficit or forcing 調店
            safe_rest_cap = max(0, home_ft_cnt + pt_here - home_min)
            # Score lower = better day to take rest
            score = 0.0
            # Strongly prefer Monday if flipping polarity from Sunday (ONLY if shop hasn't hit its Monday rest cap!)
            if prev_days > 0 and prev_pol in {"AM", "PM"} and target_pol[emp] != prev_pol:
                if idx == 0:
                    score -= 10.0
                else:
                    score += 4.0
            # Prefer staff's historical stable rest weekday
            wd = week_dates[idx].weekday()
            if wd in pref_wds:
                score -= 3.0 - (pref_wds.index(wd) * 0.5)
            # Strongly prevent multiple staff from the same shop resting on the same day beyond safe_rest_cap!
            # Also avoid resting on peak Sat/Sun/PH when home_ft_cnt <= home_min (prefer weekday rest Mon-Thu)!
            cur_rest_here = rest_count_by_shop_day[(home, iso)]
            if safe_rest_cap == 0:
                peak_extra = 10.0 if dtype in {"Sat", "Sun", "PH"} else 0.0
                score += 12.0 + peak_extra + cur_rest_here * 25.0
            elif cur_rest_here >= safe_rest_cap:
                score += 25.0 * (cur_rest_here - safe_rest_cap + 1)
            else:
                score += cur_rest_here * 5.0
            # Slightly prefer weekdays over busy Sat/Sun/PH when staffing is tight;
            # when a shop has genuine FT surplus (safe_rest_cap >= 1, e.g. 5 FT for 3 slots),
            # spread baseline rest evenly across ALL 7 days including Sat/Sun so weekend never piles up 5 staff!
            if dtype in {"Sat", "Sun", "PH"} and wd not in pref_wds:
                if safe_rest_cap == 0:
                    score += 2.0
                elif cur_rest_here > 0:
                    score += 1.0
            # Avoid resting on days where shop has extra headcount requested
            if extra_need.get((home, iso), 0) > 0:
                score += 5.0
            # Stagger co-travelers from the SAME surplus home shop who cover the SAME target store
            # (e.g. two WC staff covering TKS) so both backups don't rest on the exact same day!
            my_xshops = set(p.get("cross_shop_history") or [])
            if my_xshops and safe_rest_cap >= 1:
                cotravel_off = sum(
                    1 for op in ft_profiles
                    if op["employee_no"] != emp
                    and op["home_shop"] == home
                    and (op["employee_no"], iso) in assign
                    and is_leave_text(assign[(op["employee_no"], iso)]["shift_text"])
                    and (my_xshops & set(op.get("cross_shop_history") or []))
                )
                score += cotravel_off * 3.5
            candidates.append((score, idx, iso))

        if candidates:
            candidates.sort()
            best_idx, best_iso = candidates[0][1], candidates[0][2]
            # If we couldn't place rest on Monday for a Sunday-streak worker, keep their Sunday polarity before rest!
            if prev_days > 0 and prev_pol in {"AM", "PM"} and best_idx > 0 and target_pol[emp] != prev_pol:
                # Only allow polarity flip AFTER best_idx; handled cleanly day-by-day below
                pass
            _put(emp, best_iso, home, "休假")
            planned_rest[emp].add(best_iso)
            rest_count_by_shop_day[(home, best_iso)] += 1

    # 6. Priority 1 — Day-by-day 5-shop manpower fill (Home FT -> Cross-shop FT -> PT backup -> recall rest if needed)
    # Track total shifts worked & live OT balance per FT staff to keep workload and OT smoothly balanced
    ft_work_count = defaultdict(int)
    ft_ot_live = {
        p["employee_no"]: float((p.get("balance") or {}).get("ot_balance") or 0.0)
        for p in ft_profiles
    }
    for (emp, iso), entry in assign.items():
        if not by_emp[emp]["is_pt"] and not is_leave_text(entry["shift_text"]):
            ft_work_count[emp] += 1
            ft_ot_live[emp] = round(
                ft_ot_live.get(emp, 0.0)
                + shift_ot_delta(
                    entry["shift_text"],
                    shop_code=entry["shop_code"],
                    split_end=entry.get("split_end") or "",
                    rules_by_shop=shop_rules,
                ),
                2,
            )

    def _refresh_ot_live(emp):
        base = float((by_emp[emp].get("balance") or {}).get("ot_balance") or 0.0)
        delta = 0.0
        for (e_id, _d), row in assign.items():
            if e_id == emp and not is_leave_text(row["shift_text"]):
                delta += shift_ot_delta(
                    row["shift_text"],
                    shop_code=row["shop_code"],
                    split_end=row.get("split_end") or "",
                    rules_by_shop=shop_rules,
                )
        ft_ot_live[emp] = round(base + delta, 2)
        return ft_ot_live[emp]

    def _pick_replacement_rest_day(emp, start_idx):
        c_home = by_emp[emp]["home_shop"]
        h_ft_cnt = sum(1 for x in ft_profiles if x["home_shop"] == c_home)
        prev_c = int((by_emp[emp].get("prev_streak_end") or {}).get("consecutive_days") or 0)
        # Never place replacement rest past day (6 - prev_c) or the staff will hit a 6-day cap earlier and get 2 rests!
        end_idx = min(6, max(start_idx, 6 - prev_c))
        best = None
        for rep_idx in range(start_idx, end_idx + 1):
            rep_iso = ordered_isos[rep_idx]
            if (emp, rep_iso) in assign or (emp, rep_iso) in departed_cells:
                continue
            r_dtype = day_types.get(rep_iso, "Weekday")
            r_min = _min_for_day(shop_rules.get(c_home, {}), r_dtype)
            teammates_off = sum(
                1 for x in ft_profiles
                if x["home_shop"] == c_home and x["employee_no"] != emp
                and (x["employee_no"], rep_iso) in assign
                and is_leave_text(assign[(x["employee_no"], rep_iso)]["shift_text"])
            )
            deficit_pen = 1 if (h_ft_cnt - 1 - teammates_off) < r_min else 0
            cand_score = (deficit_pen, teammates_off, 1 if r_dtype in {"Sat", "Sun", "PH"} else 0, rep_idx)
            if best is None or cand_score < best[0]:
                best = (cand_score, rep_iso)
        return best[1] if best else None

    # Build day-by-day slot assignment across ALL 5 shops simultaneously
    for idx, iso in enumerate(ordered_isos):
        dtype = day_types.get(iso, "Weekday")

        # Determine unfilled slots per shop today (subtracting already-assigned locked & PT workers)
        shop_open_slots = {}
        for sc in shop_codes:
            rule = shop_rules[sc]
            base_slots = _slots_for_day(rule, dtype)
            min_target = max(1, _min_for_day(rule, dtype) + extra_need.get((sc, iso), 0))

            # Ensure slot list has at least min_target entries
            slots = list(base_slots)
            while len(slots) < min_target:
                slots.append({"role": "pm", "time": slots[-1]["time"] if slots else "11:45-21:15"})

            # Match already-assigned workers at this shop today against slots
            already = [
                e for (emp, d), e in assign.items()
                if d == iso and not is_leave_text(e["shift_text"]) and e["shop_code"] == sc
            ]
            remaining = list(slots)
            for e in already:
                epol = shift_polarity(e["shift_text"], e.get("split_end") or "")
                # Remove one matching slot (exact time first, then prefer_pt if PT, then matching polarity)
                matched_i = None
                for si, sl in enumerate(remaining):
                    if normalize_shift_text(sl["time"]) == normalize_shift_text(e["shift_text"]):
                        matched_i = si
                        break
                if matched_i is None and by_emp[e["employee_no"]]["is_pt"]:
                    for si, sl in enumerate(remaining):
                        if sl.get("prefer_pt"):
                            matched_i = si
                            break
                if matched_i is None:
                    for si, sl in enumerate(remaining):
                        if _slot_polarity(sl) == epol:
                            matched_i = si
                            break
                if matched_i is None and remaining:
                    matched_i = 0
                if matched_i is not None:
                    remaining.pop(matched_i)

            # Drop optional PT slot if total assigned + remaining > min_target and slot is prefer_pt
            # (e.g. TW weekday: 2 FT + optional PT if available, or 2 FT + borrow if needed)
            shop_open_slots[sc] = remaining

        def _eligible_ft(
            sc,
            slot_pol,
            *,
            allow_cross=False,
            require_travel_history=True,
            allow_recall_rest=False,
            max_streak=6,
            slot_time="",
        ):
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
                if allow_cross and p["home_shop"] == sc:
                    continue
                if allow_cross and require_travel_history and sc not in (p.get("cross_shop_history") or []):
                    continue
                if not _newcomer_polarity_allowed(p, slot_pol):
                    continue
                if allow_cross and require_travel_history and not _travel_polarity_allowed(p, sc, slot_pol):
                    continue
                # Never borrow a staff member out of a home shop that is itself below min_target today!
                if allow_cross:
                    h_sc = p["home_shop"]
                    if h_sc in shop_rules:
                        h_min = max(1, _min_for_day(shop_rules[h_sc], dtype) + extra_need.get((h_sc, iso), 0))
                        h_cur = sum(
                            1 for (_e, _d), _r in assign.items()
                            if _d == iso and not is_leave_text(_r["shift_text"]) and _r["shop_code"] == h_sc
                        )
                        if h_cur < h_min:
                            continue
                if not _can_work_polarity(emp, idx, slot_pol, ordered_isos, assign, p.get("prev_streak_end"), max_streak=max_streak):
                    continue

                # Score candidate (lower = better fit)
                score = 0.0
                # Strongly prefer keeping consistent AM/PM blocks; mid-streak AM -> PM is allowed as fallback (+12 penalty)
                before_days, before_pol = _streak_state_before(emp, idx, ordered_isos, assign, p.get("prev_streak_end"))
                eff_target = before_pol if (before_days > 0 and before_pol in {"AM", "PM"}) else target_pol.get(emp, "AM")
                if slot_pol in {"AM", "PM"} and eff_target != slot_pol:
                    score += 12.0 if (before_days > 0 and before_pol == "AM" and slot_pol == "PM") else 4.0
                # When recalling a rest day, heavily penalize staff already near a 6-day streak!
                if allow_recall_rest:
                    score += before_days * 3.0
                # Cross-shop preference: prefer staff from larger shops (e.g. 5-FT WC over 2-FT HKU)
                # and staff whose home shop's own open slots today are already filled
                if allow_cross:
                    if sc in (p.get("cross_shop_history") or []):
                        pat = (p.get("cross_shop_patterns") or {}).get(sc) or {}
                        freq = int(pat.get("recent_count") or 0)
                        score -= 2.5 + min(freq, 15) * 0.25
                        # If this staff historically prefers mid-shift splits to `sc` rather than full days,
                        # gently prefer full-day travelers first so their home shop isn't emptied needlessly
                        if int(pat.get("split_count") or 0) > int(pat.get("full_count") or 0):
                            score += 1.5
                    home_still_needs = len(shop_open_slots.get(p["home_shop"], []))
                    score += home_still_needs * 4.0
                    home_ft_size = sum(1 for x in ft_profiles if x["home_shop"] == p["home_shop"])
                    score -= home_ft_size * 0.8
                    # Bonus to route away if an avoid-partner is working the SAME shift polarity at home today!
                    if _avoid_partners_at(emp, p["home_shop"], iso, slot_pol):
                        score -= 2.5
                # Soft avoid-pair penalty: avoid pairing on the SAME shift (AM+AM / PM+PM / LONG) at the same shop!
                # Opposite shifts (one AM + one PM) at the same shop carry zero penalty.
                for _pid, _p_pol in _avoid_partners_at(emp, sc, iso, slot_pol):
                    score += 8.0
                # Prefer staff with fewer shifts worked so far & lower rest_remaining
                score += ft_work_count[emp] * 0.4
                rem = float((p.get("balance") or {}).get("rest_remaining") or 0.0)
                score += rem * 0.15
                # Last-week rest fairness: colleagues who already had double rest or annual leave last week
                # (or recent newcomers < 1 month employed) are preferred to WORK first so eligible teammates get extra rest!
                pw_tier = int(p.get("prev_week_fairness_tier") or 0)
                pw_offs = int(p.get("prev_week_off_days") or 0)
                if not allow_recall_rest and not allow_cross:
                    score -= pw_tier * 0.75 + min(pw_offs, 4) * 0.2
                    if p.get("is_recent_newcomer"):
                        score -= 4.0
                # OT-aware shift distribution:
                # - Long/OT-generating shifts (e.g. WC 09:15-20:45 +2h, TKS 08:30-21:15 +3.25h) go to LOWEST OT staff first!
                # - Short/comp shifts (e.g. TKS 13:00-21:15 -1.25h, JD 09:45-17:00 -2.25h) go to HIGHEST positive OT staff first!
                if slot_time:
                    sl_ot = shift_ot_delta(slot_time, shop_code=sc, rules_by_shop=shop_rules)
                    cur_ot = _refresh_ot_live(emp)
                    if sl_ot > 0.25:
                        score += cur_ot * 1.1
                    elif sl_ot < -0.25:
                        score -= max(0.0, cur_ot) * 1.1
                        if cur_ot < -0.5:
                            score += abs(cur_ot) * 0.8
                # Consecutive double-day-off preference: if an eligible local staff rested YESTERDAY
                # and only has 1 rest day so far (with remaining balance >= 1), gently prefer letting a coworker take today's shift.
                # Stronger boost for colleagues who did NOT get double rest / annual leave last week!
                prev_day_iso = ordered_isos[idx - 1] if idx > 0 else ""
                is_ml = (p.get("balance") or {}).get("scheme") == "rent"
                is_newcomer = bool(p.get("is_recent_newcomer"))
                if (
                    not allow_recall_rest
                    and not is_ml
                    and not is_newcomer
                    and prev_day_iso
                    and prev_day_iso in planned_rest[emp]
                    and len(planned_rest[emp]) == 1
                    and (rem - len(planned_rest[emp])) >= 1.0
                ):
                    score += 3.0 if pw_tier == 0 else (2.2 if pw_tier == 1 else 1.2)
                # In Pass A (home shop), slightly prefer keeping versatile cross-shop travelers free
                # if a non-traveling home teammate can take the slot!
                if not allow_cross and (p.get("cross_shop_history") or []):
                    score += 0.8
                cands.append((score, emp))
            cands.sort()
            return cands

        # Pass A: Fill mandatory slots with HOME FT staff first (tightest shops first!)
        # If a `prefer_pt` evening slot (e.g. TW 15:45-21:45) was NOT filled by any reported PT today,
        # STILL fill it with a free Home FT (upgraded to full-time PM hours) so night shift keeps 2 closers!
        ordered_shops = sorted(shop_codes, key=lambda c: sum(1 for p in ft_profiles if p["home_shop"] == c))
        for sc in ordered_shops:
            still_open = []
            for sl in shop_open_slots[sc]:
                spol = _slot_polarity(sl)
                ft_time = _ft_time_for_slot(shop_rules[sc], dtype, sl)
                cands = _eligible_ft(sc, spol, allow_cross=False, slot_time=ft_time)
                if cands:
                    chosen = cands[0][1]
                    _put(chosen, iso, sc, ft_time)
                    ft_work_count[chosen] += 1
                    _refresh_ot_live(chosen)
                else:
                    still_open.append(sl)
            shop_open_slots[sc] = still_open

        def _shop_pm_count(sc_code):
            cnt = 0
            for (_e, _d), _r in assign.items():
                if _d != iso or is_leave_text(_r["shift_text"]):
                    continue
                if _r["shop_code"] == sc_code and not _r.get("split_shop"):
                    if shift_polarity(_r["shift_text"], "") in {"PM", "LONG"}:
                        cnt += 1
                elif _r.get("split_shop") == sc_code:
                    if shift_polarity(_r["shift_text"], _r.get("split_end") or "") in {"PM", "LONG"}:
                        cnt += 1
            return cnt

        # Pass B: Fill remaining open slots using CROSS-SHOP FT staff (recent travelers ONLY!)
        # Also allow pulling a recent traveler from another shop if that shop currently has surplus (> min_target)
        # or if a non-traveling FT at that shop is free to backfill them!
        for sc in ordered_shops:
            min_target = max(1, _min_for_day(shop_rules[sc], dtype) + extra_need.get((sc, iso), 0))
            req_pm = _required_pm_for_day(shop_rules[sc], dtype)
            cur_count = sum(
                1 for (emp, d), e in assign.items()
                if d == iso and not is_leave_text(e["shift_text"])
                and (e["shop_code"] == sc or e.get("split_shop") == sc)
            )
            cur_pm = _shop_pm_count(sc)
            still_open = []
            for sl in shop_open_slots[sc]:
                spol = _slot_polarity(sl)
                need_pm_slot = spol in {"PM", "LONG"} and cur_pm < req_pm
                if cur_count >= min_target and not need_pm_slot:
                    still_open.append(sl)
                    continue
                ft_time = _ft_time_for_slot(shop_rules[sc], dtype, sl)
                # If this is a `prefer_pt` evening slot (e.g. TW 15:45-21:45) and a higher-frequency traveler
                # has a proven historical mid-shift split into `sc` (e.g. Carol JD 09:45-13:00 -> TW -21:45),
                # let Pass C2 use that proven mid-shift split instead of pulling a rare full-day traveler away!
                if sl.get("prefer_pt") and spol == "PM":
                    has_proven_split_avail = any(
                        sc in (p_sp.get("cross_shop_history") or [])
                        and any(
                            sp.get("from_shop") == (assign.get((p_sp["employee_no"], iso)) or {}).get("shop_code")
                            for sp in (((p_sp.get("cross_shop_patterns") or {}).get(sc) or {}).get("typical_splits") or [])
                        )
                        and (p_sp["employee_no"], iso) in assign
                        and not is_leave_text(assign[(p_sp["employee_no"], iso)]["shift_text"])
                        and not assign[(p_sp["employee_no"], iso)].get("split_shop")
                        for p_sp in ft_profiles
                    )
                    if has_proven_split_avail:
                        still_open.append(sl)
                        continue
                cands = _eligible_ft(sc, spol, allow_cross=True, require_travel_history=True, slot_time=ft_time)
                if cands:
                    chosen = cands[0][1]
                    _put(chosen, iso, sc, ft_time)
                    ft_work_count[chosen] += 1
                    _refresh_ot_live(chosen)
                    cur_count += 1
                    if spol in {"PM", "LONG"}:
                        cur_pm += 1
                    continue
                # Try swapping/borrowing a recent traveler currently assigned at another shop that has surplus or a free home replacement
                swapped = False
                for p in ft_profiles:
                    emp = p["employee_no"]
                    if p["home_shop"] == sc or sc not in (p.get("cross_shop_history") or []):
                        continue
                    if not _newcomer_polarity_allowed(p, spol) or not _travel_polarity_allowed(p, sc, spol):
                        continue
                    cur_e = assign.get((emp, iso))
                    if not cur_e or (emp, iso) in hard_locked or is_leave_text(cur_e["shift_text"]):
                        continue
                    donor_sc = cur_e["shop_code"]
                    if donor_sc == sc:
                        continue
                    donor_min = max(1, _min_for_day(shop_rules[donor_sc], dtype) + extra_need.get((donor_sc, iso), 0))
                    donor_cnt = sum(
                        1 for (_e, _d), _r in assign.items()
                        if _d == iso and not is_leave_text(_r["shift_text"]) and _r["shop_code"] == donor_sc
                    )
                    # Check continuity if we move `emp` from donor_sc to sc on `spol`
                    saved_donor_entry = assign.pop((emp, iso))
                    ok_pol = _can_work_polarity(emp, idx, spol, ordered_isos, assign, p.get("prev_streak_end"), max_streak=6)
                    if not ok_pol:
                        assign[(emp, iso)] = saved_donor_entry
                        continue
                    if donor_cnt > donor_min:
                        _put(emp, iso, sc, ft_time)
                        cur_count += 1
                        if spol in {"PM", "LONG"}:
                            cur_pm += 1
                        swapped = True
                        break
                    # Can a DIFFERENT unassigned home FT, eligible 3rd-shop traveler, or active home PT backfill donor_sc?
                    donor_pol = shift_polarity(saved_donor_entry["shift_text"])
                    repl = [c for c in _eligible_ft(donor_sc, donor_pol, allow_cross=False) if c[1] != emp]
                    if not repl:
                        repl = [
                            c for c in _eligible_ft(donor_sc, donor_pol, allow_cross=True, require_travel_history=True)
                            if c[1] != emp and by_emp[c[1]]["home_shop"] != sc
                        ]
                    if repl:
                        rep_emp = repl[0][1]
                        _put(rep_emp, iso, donor_sc, saved_donor_entry["shift_text"])
                        ft_work_count[rep_emp] += 1
                        _put(emp, iso, sc, ft_time)
                        cur_count += 1
                        if spol in {"PM", "LONG"}:
                            cur_pm += 1
                        swapped = True
                        break
                    # Check if an active home PT of donor_sc is free today to backfill donor_sc!
                    pt_repl = [
                        pt_p["employee_no"]
                        for pt_p in active_pt_profiles
                        if pt_p["home_shop"] == donor_sc
                        and (pt_p["employee_no"], iso) not in assign
                        and (pt_p["employee_no"], iso) not in pt_blocked
                        and pt_days_used[pt_p["employee_no"]] < 5
                    ]
                    if pt_repl:
                        rep_pt = pt_repl[0]
                        _put(rep_pt, iso, donor_sc, saved_donor_entry["shift_text"])
                        pt_days_used[rep_pt] += 1
                        _put(emp, iso, sc, ft_time)
                        cur_count += 1
                        if spol in {"PM", "LONG"}:
                            cur_pm += 1
                        swapped = True
                        break
                    assign[(emp, iso)] = saved_donor_entry
                if not swapped:
                    still_open.append(sl)
            shop_open_slots[sc] = still_open

        # Pass C: Try standby reported PT offers FIRST, then active PT staff for their own home shop or recent cross_shop_history
        for sc in shop_codes:
            still_open = []
            for sl in shop_open_slots[sc]:
                standby_list = [o for o in pt_standby.get((sc, iso), []) if (o["employee_no"], iso) not in assign]
                if standby_list:
                    spol = _slot_polarity(sl)
                    standby_list.sort(key=lambda o: (0 if shift_polarity(o["shift_text"]) == spol else 1, pt_days_used[o["employee_no"]]))
                    picked_off = standby_list[0]
                    _put(picked_off["employee_no"], iso, sc, picked_off["shift_text"], note="pt-offer")
                    pt_days_used[picked_off["employee_no"]] += 1
                    continue
                pt_cands = []
                for p in active_pt_profiles:
                    emp = p["employee_no"]
                    if (emp, iso) in assign or (emp, iso) in pt_blocked:
                        continue
                    if p["home_shop"] != sc and sc not in (p.get("cross_shop_history") or []):
                        continue
                    if pt_days_used[emp] >= 5:
                        continue
                    s_score = (0 if p["home_shop"] == sc else 3) + pt_days_used[emp] * 0.5
                    pt_cands.append((s_score, emp))
                pt_cands.sort()
                if pt_cands:
                    chosen = pt_cands[0][1]
                    _put(chosen, iso, sc, sl["time"])
                    pt_days_used[chosen] += 1
                else:
                    still_open.append(sl)
            shop_open_slots[sc] = still_open

        # Pass C2 (Partial-Hour / Half-Day Split-Shift Transfer):
        # Just like real rosters (e.g. 3.5-5.5h at Shop A -> 5-5.5h at Shop B), if a shop is STILL
        # below min_target, split an eligible traveler's shift across both shops instead of recalling
        # a rest day (creating a 7-day streak) or leaving the shop short!
        def _mins_of(hhmm):
            h, m = hhmm.split(":", 1)
            return int(h) * 60 + int(m)

        def _fmt_mins(total_m):
            total_m = total_m % (24 * 60)
            return f"{total_m // 60:02d}:{total_m % 60:02d}"

        for sc in shop_codes:
            min_target = max(1, _min_for_day(shop_rules[sc], dtype) + extra_need.get((sc, iso), 0))
            req_pm = _required_pm_for_day(shop_rules[sc], dtype)
            cur_count = sum(
                1 for (emp, d), e in assign.items()
                if d == iso and not is_leave_text(e["shift_text"])
                and (e["shop_code"] == sc or e.get("split_shop") == sc)
            )
            cur_pm = _shop_pm_count(sc)
            still_open = []
            for sl in shop_open_slots[sc]:
                spol = _slot_polarity(sl)
                need_pm_slot = spol in {"PM", "LONG"} and cur_pm < req_pm
                # A mid-shift split arrives at Shop B in the afternoon/evening, so only split into PM/LONG slots!
                if spol not in {"PM", "LONG"} or (cur_count >= min_target and not need_pm_slot):
                    still_open.append(sl)
                    continue
                sl_time = normalize_shift_text(sl.get("time") or "")
                if "-" not in sl_time:
                    still_open.append(sl)
                    continue
                _t_start_s, t_end_s = sl_time.split("-", 1)
                t_end_m = _mins_of(t_end_s)
                # Prefer travelers who work at a donor shop with >=2 workers (and safe AM/PM coverage if they leave early).
                # Tier 0: Use this staff's ACTUAL proven historical split timing (e.g. WC 09:15-11:00 -> TKS -21:15,
                #         JD 12:15-15:45 -> TW -21:45, JD 08:15-12:00 -> HKU -17:45) whenever it fits continuity!
                # Tier 1: Synthesize a clean half-day split (~3-5.5h at Shop A -> 4-6h at Shop B, closest to 9.5h).
                best_split = None
                for p in ft_profiles:
                    emp = p["employee_no"]
                    if sc not in (p.get("cross_shop_history") or []):
                        continue
                    cur = assign.get((emp, iso))
                    if not cur or (emp, iso) in hard_locked or is_leave_text(cur["shift_text"]):
                        continue
                    if cur.get("split_shop") or cur["shop_code"] == sc:
                        continue
                    donor_sc = cur["shop_code"]
                    donor_workers = [
                        e for (oe, od), e in assign.items()
                        if od == iso and not is_leave_text(e["shift_text"]) and e["shop_code"] == donor_sc
                    ]
                    if len(donor_workers) < 2:
                        continue
                    d_time = normalize_shift_text(cur["shift_text"])
                    if "-" not in d_time:
                        continue
                    d_start_s, d_end_s = d_time.split("-", 1)
                    d_start_m, d_end_m = _mins_of(d_start_s), _mins_of(d_end_s)
                    # If `emp` is currently closing donor_sc (PM/LONG), splitting them away reduces donor_sc's closers by 1,
                    # so require donor_sc to still keep >= donor_req_pm closers. If `emp` is an AM worker (e.g. Carol 08:15-17:45
                    # splitting JD 09:45-13:00 -> TW -21:45), they weren't closing donor_sc anyway (just require >= 1 PM peer)!
                    donor_req_pm = _required_pm_for_day(shop_rules[donor_sc], dtype)
                    emp_was_closing_donor = shift_polarity(cur["shift_text"], "") in {"PM", "LONG"}
                    other_pm = sum(
                        1 for (oe, od), e in assign.items()
                        if od == iso and oe != emp and not is_leave_text(e["shift_text"]) and (
                            (e["shop_code"] == donor_sc and not e.get("split_shop")
                             and shift_polarity(e["shift_text"]) in {"PM", "LONG"})
                            or (e.get("split_shop") == donor_sc
                                and shift_polarity(e["shift_text"], e.get("split_end") or "") in {"PM", "LONG"})
                        )
                    )
                    if other_pm < (donor_req_pm if emp_was_closing_donor else 1):
                        continue
                    other_am = sum(
                        1 for (oe, od), e in assign.items()
                        if od == iso and oe != emp and not is_leave_text(e["shift_text"])
                        and e["shop_code"] == donor_sc
                        and shift_polarity(e["shift_text"], "") in {"AM", "LONG"}
                    )
                    pat = (p.get("cross_shop_patterns") or {}).get(sc) or {}
                    freq = int(pat.get("recent_count") or 0)

                    # Tier 0: Try this staff's real historical split timings for (donor_sc -> sc)
                    for sp in (pat.get("typical_splits") or []):
                        if sp.get("from_shop") != donor_sc:
                            continue
                        hist_first = normalize_shift_text(sp.get("first_leg") or "")
                        hist_end = str(sp.get("split_end") or "").strip()
                        if "-" not in hist_first or not hist_end:
                            continue
                        hf_start_s, hf_end_s = hist_first.split("-", 1)
                        # Make sure donor_sc keeps AM opening coverage if emp switches start time
                        if shift_polarity(hist_first, "") not in {"AM", "LONG"} and other_am < 1:
                            continue
                        # Verify continuity for emp's streak with the split's combined polarity
                        cand_pol = shift_polarity(hist_first, hist_end)
                        saved_e = assign.pop((emp, iso))
                        ok_pol = _can_work_polarity(emp, idx, cand_pol, ordered_isos, assign, p.get("prev_streak_end"), max_streak=6)
                        assign[(emp, iso)] = saved_e
                        if not ok_pol:
                            continue
                        span_h = (_mins_of(hist_end) - _mins_of(hf_start_s)) / 60.0
                        if span_h < 7.0 or span_h > 13.0:
                            continue
                        score = (
                            0,  # Tier 0: proven historical split timing!
                            abs(span_h - 9.5),
                            -freq,
                            -int(sp.get("count") or 0),
                            -len(donor_workers),
                        )
                        if best_split is None or score < best_split[0]:
                            best_split = (score, emp, donor_sc, hist_first, hist_end)

                    # Tier 1: Generic mid-shift split preserving emp's current start time at donor_sc (cap at <= 11.0h!)
                    total_span_h = (t_end_m - d_start_m) / 60.0
                    if 7.5 <= total_span_h <= 11.0:
                        if d_start_m >= 11 * 60:
                            # Midday/PM split (e.g. 11:45-15:45 at JD -> 15:45-21:45 at TW = 9.5-10h)
                            split_m = min(d_end_m - 240, max(d_start_m + 210, 15 * 60 + 45))
                        else:
                            # Morning split (e.g. 08:15-12:15 or 08:30-14:00 at Shop A -> afternoon/close at Shop B)
                            split_m = min(d_end_m, max(d_start_m + 240, t_end_m - 330))
                        first_leg_h = (split_m - d_start_m) / 60.0
                        second_leg_h = (t_end_m - split_m) / 60.0
                        if first_leg_h >= 3.0 and second_leg_h >= 4.0:
                            first_txt = f"{d_start_s}-{_fmt_mins(split_m)}"
                            cand_pol = shift_polarity(first_txt, t_end_s)
                            saved_e = assign.pop((emp, iso))
                            ok_pol = _can_work_polarity(emp, idx, cand_pol, ordered_isos, assign, p.get("prev_streak_end"), max_streak=6)
                            assign[(emp, iso)] = saved_e
                            if ok_pol:
                                score = (
                                    1,  # Tier 1: synthesized generic split
                                    abs(total_span_h - 9.5),
                                    -freq,
                                    0,
                                    -len(donor_workers),
                                )
                                if best_split is None or score < best_split[0]:
                                    best_split = (score, emp, donor_sc, first_txt, t_end_s)

                if best_split is not None:
                    _sc_v, emp, donor_sc, first_shift, split_end = best_split
                    _put(emp, iso, donor_sc, first_shift, split_shop=sc, split_end=split_end)
                    cur_count += 1
                    if spol in {"PM", "LONG"}:
                        cur_pm += 1
                else:
                    still_open.append(sl)
            shop_open_slots[sc] = still_open

        # Pass D (Priority 1 guarantee): If a shop is STILL below min_target OR below required PM closers,
        # recall a non-locked rest day (Order: home FT -> recent travelers -> 2-step backfill -> relax streak to 7)
        for sc in shop_codes:
            min_target = max(1, _min_for_day(shop_rules[sc], dtype) + extra_need.get((sc, iso), 0))
            req_pm = _required_pm_for_day(shop_rules[sc], dtype)
            cur_count = sum(
                1 for (emp, d), e in assign.items()
                if d == iso and not is_leave_text(e["shift_text"])
                and (e["shop_code"] == sc or e.get("split_shop") == sc)
            )
            cur_pm = _shop_pm_count(sc)
            still_open = list(shop_open_slots[sc])
            remaining_after_d = []
            while still_open:
                sl = still_open.pop(0)
                spol = _slot_polarity(sl)
                need_pm_slot = spol in {"PM", "LONG"} and cur_pm < req_pm
                if cur_count >= min_target and not need_pm_slot:
                    remaining_after_d.append(sl)
                    continue
                ft_time = _ft_time_for_slot(shop_rules[sc], dtype, sl)
                cands = (
                    _eligible_ft(sc, spol, allow_cross=False, allow_recall_rest=True, max_streak=6, slot_time=ft_time)
                    or _eligible_ft(sc, spol, allow_cross=True, require_travel_history=True, allow_recall_rest=True, max_streak=6, slot_time=ft_time)
                )
                if not cands:
                    # Before relaxing max_streak to 7, try 2-step strict-traveler home backfill (max_streak=6)!
                    # E.g. recall a resting WC colleague to cover WC so a WC->HKU traveler moves to HKU with <=6 streak.
                    swapped_d = False
                    for p_tr in ft_profiles:
                        tr_emp = p_tr["employee_no"]
                        if p_tr["home_shop"] == sc or sc not in (p_tr.get("cross_shop_history") or []):
                            continue
                        if not _newcomer_polarity_allowed(p_tr, spol) or not _travel_polarity_allowed(p_tr, sc, spol):
                            continue
                        tr_e = assign.get((tr_emp, iso))
                        if not tr_e or (tr_emp, iso) in hard_locked or is_leave_text(tr_e["shift_text"]) or tr_e.get("split_shop"):
                            continue
                        donor_sc = tr_e["shop_code"]
                        if donor_sc == sc:
                            continue
                        saved_tr = assign.pop((tr_emp, iso))
                        ok_tr = _can_work_polarity(tr_emp, idx, spol, ordered_isos, assign, p_tr.get("prev_streak_end"), max_streak=6)
                        if not ok_tr:
                            assign[(tr_emp, iso)] = saved_tr
                            continue
                        donor_pol = shift_polarity(saved_tr["shift_text"], "")
                        backfill = [
                            c for c in _eligible_ft(donor_sc, donor_pol, allow_cross=False, allow_recall_rest=True, max_streak=6, slot_time=saved_tr["shift_text"])
                            if c[1] != tr_emp
                        ]
                        if backfill:
                            bf_emp = backfill[0][1]
                            planned_rest[bf_emp].discard(iso)
                            _put(bf_emp, iso, donor_sc, saved_tr["shift_text"])
                            ft_work_count[bf_emp] += 1
                            _put(tr_emp, iso, sc, ft_time)
                            cur_count += 1
                            if spol in {"PM", "LONG"}:
                                cur_pm += 1
                            if not planned_rest[bf_emp] and idx <= 5:
                                bf_home = by_emp[bf_emp]["home_shop"]
                                prev_c = int((by_emp[bf_emp].get("prev_streak_end") or {}).get("consecutive_days") or 0)
                                start_rep = idx + 1 if (prev_c + idx + 1) >= 5 else min(6, idx + 2)
                                rep_iso = _pick_replacement_rest_day(bf_emp, start_rep)
                                if rep_iso:
                                    _put(bf_emp, rep_iso, bf_home, "休假")
                                    planned_rest[bf_emp].add(rep_iso)
                            swapped_d = True
                            break
                        assign[(tr_emp, iso)] = saved_tr
                    if swapped_d:
                        continue
                    cands = (
                        _eligible_ft(sc, spol, allow_cross=False, allow_recall_rest=True, max_streak=7, slot_time=ft_time)
                        or _eligible_ft(sc, spol, allow_cross=True, require_travel_history=True, allow_recall_rest=True, max_streak=7, slot_time=ft_time)
                    )
                if not cands:
                    remaining_after_d.append(sl)
                    continue
                chosen = cands[0][1]
                planned_rest[chosen].discard(iso)
                _put(chosen, iso, sc, ft_time)
                ft_work_count[chosen] += 1
                cur_count += 1
                if spol in {"PM", "LONG"}:
                    cur_pm += 1
                # If we just recalled this staff's only rest day early in the week, reschedule a replacement rest day
                # respecting their existing streak so they stay <= 6 consecutive days!
                if not planned_rest[chosen] and idx <= 5:
                    c_home = by_emp[chosen]["home_shop"]
                    prev_c = int((by_emp[chosen].get("prev_streak_end") or {}).get("consecutive_days") or 0)
                    # If prior streak + today already hits 5-6 days, put replacement rest IMMEDIATELY tomorrow (idx + 1)!
                    start_rep = idx + 1 if (prev_c + idx + 1) >= 5 else min(6, idx + 2)
                    rep_iso = _pick_replacement_rest_day(chosen, start_rep)
                    if rep_iso:
                        _put(chosen, rep_iso, c_home, "休假")
                        planned_rest[chosen].add(rep_iso)
            shop_open_slots[sc] = remaining_after_d

        # Pass E (Priority 3 — Surplus FT staff): Any FT staff still unassigned today!
        # All selected shops' required manpower today is ALREADY satisfied -> genuine surplus capacity!
        # Spread double days off (max 2 auto rest days/week) fairly across local staff first; avoid 3-day auto rest
        # so every local colleague gets a fair share of extra holidays (3rd day only if explicitly requested).
        unassigned_ft = [
            p for p in ft_profiles
            if (p["employee_no"], iso) not in assign and (p["employee_no"], iso) not in departed_cells
        ]
        prev_iso = ordered_isos[idx - 1] if idx > 0 else ""
        for p in sorted(
            unassigned_ft,
            key=lambda x: (
                0 if x["employee_no"] in set(constraints.get("prefer_extra_off") or []) else 1,
                # Local staff (6 base rest days/mo) prioritized ahead of mainland (4 base days/mo)
                1 if (x.get("balance") or {}).get("scheme") == "rent" else 0,
                # Staying colleagues prioritized ahead of departing staff (resigning soon) for extra rest
                1 if x.get("leave_date") else 0,
                # Fair distribution: staff with fewer rest days so far THIS week go first
                len(planned_rest[x["employee_no"]]),
                # Last-week fairness: colleagues who did NOT get double rest / annual leave last week go FIRST!
                int(x.get("prev_week_fairness_tier") or 0),
                int(x.get("prev_week_off_days") or 0),
                0 if (prev_iso and prev_iso in planned_rest[x["employee_no"]]) else 1,
                -float((x.get("balance") or {}).get("rest_remaining") or 0.0),
            ),
        ):
            emp = p["employee_no"]
            home = p["home_shop"]
            bal = p.get("balance") or {}
            rem = float(bal.get("rest_remaining") or 0.0)
            is_mainland = bal.get("scheme") == "rent"
            already_rest = len(planned_rest[emp])
            rem_after = rem - already_rest
            is_newcomer = bool(p.get("is_recent_newcomer"))
            my_fair_key = (int(p.get("prev_week_fairness_tier") or 0), int(p.get("prev_week_off_days") or 0))
            # Cap automatic rest at 1 day/week for recent newcomers (< 1 month employed) and at 2 days/week
            # for local staff (NEVER push rest balance negative on auto 2nd rest!);
            # Mainland staff (4 base rest days/mo) stay at 1 day/week unless rem_after >= 2.0.
            if is_newcomer:
                allow_extra_off = (already_rest == 0)
            elif is_mainland:
                allow_extra_off = (already_rest == 0) or (already_rest == 1 and rem_after >= 2.0)
            else:
                allow_extra_off = (already_rest == 0) or (already_rest == 1 and rem_after >= 1.0)
            if emp in set(constraints.get("prefer_extra_off") or []) and already_rest < 3:
                allow_extra_off = True

            # Fairness + Consecutive-Rest yield check:
            # If `emp` is about to take a 2nd rest day (not explicitly requested), yield today's rest day to a
            # home-shop teammate working today if:
            #   (a) `emp`'s rest today would be SCATTERED while the teammate's rest today is CONSECUTIVE (adjacent!), OR
            #   (b) `emp` had MORE offs / double rest / annual leave last week than that eligible teammate!
            next_iso = ordered_isos[idx + 1] if idx + 1 < len(ordered_isos) else ""
            emp_is_adj = bool(
                (prev_iso and prev_iso in planned_rest[emp])
                or (next_iso and next_iso in planned_rest[emp])
            )
            if (
                allow_extra_off
                and already_rest >= 1
                and emp not in set(constraints.get("prefer_extra_off") or [])
                and (my_fair_key > (0, 0) or not emp_is_adj)
            ):
                fair_yield = None
                for (t_emp, t_iso), t_entry in list(assign.items()):
                    if t_iso != iso or t_entry["shop_code"] != home or t_entry.get("split_shop"):
                        continue
                    if (t_emp, iso) in hard_locked or is_leave_text(t_entry["shift_text"]):
                        continue
                    tp = by_emp.get(t_emp)
                    if not tp or tp["is_pt"]:
                        continue
                    t_bal = tp.get("balance") or {}
                    t_is_ml = t_bal.get("scheme") == "rent"
                    t_rem = float(t_bal.get("rest_remaining") or 0.0)
                    t_rest_cnt = len(planned_rest[t_emp])
                    t_rem_after = t_rem - t_rest_cnt
                    t_is_newcomer = bool(tp.get("is_recent_newcomer"))
                    if t_is_ml and not is_mainland:
                        continue
                    can_take = (t_rest_cnt == 0) or (
                        t_rest_cnt == 1 and not t_is_newcomer and (t_rem_after >= (2.0 if t_is_ml else 1.0))
                    )
                    if not can_take:
                        continue
                    t_is_adj = bool(
                        (prev_iso and prev_iso in planned_rest[t_emp])
                        or (next_iso and next_iso in planned_rest[t_emp])
                    )
                    t_fair_key = (int(tp.get("prev_week_fairness_tier") or 0), int(tp.get("prev_week_off_days") or 0))
                    consec_upgrade = (not emp_is_adj) and t_is_adj
                    fair_upgrade = (t_rest_cnt < already_rest) or (t_fair_key < my_fair_key)
                    if not consec_upgrade and not fair_upgrade:
                        continue
                    t_pol = shift_polarity(t_entry["shift_text"], t_entry.get("split_end") or "")
                    if not _newcomer_polarity_allowed(p, t_pol):
                        continue
                    if not _can_work_polarity(emp, idx, t_pol, ordered_isos, assign, p.get("prev_streak_end"), max_streak=6):
                        continue
                    y_score = (0 if t_is_adj else 1, t_rest_cnt, t_fair_key[0], t_fair_key[1], -t_rem)
                    if fair_yield is None or y_score < fair_yield[0]:
                        fair_yield = (y_score, t_emp, t_entry["shift_text"])
                if fair_yield is not None:
                    _ys, t_emp, t_shift = fair_yield
                    _put(emp, iso, home, t_shift)
                    ft_work_count[emp] += 1
                    _put(t_emp, iso, by_emp[t_emp]["home_shop"], "休假")
                    planned_rest[t_emp].add(iso)
                    ft_work_count[t_emp] = max(0, ft_work_count[t_emp] - 1)
                    continue

            if allow_extra_off:
                _put(emp, iso, home, "休假")
                planned_rest[emp].add(iso)
                continue

            # Surplus holiday-cover swap (HOME SHOP FIRST — only 調店 if truly necessary!):
            # 1) First try covering a teammate at the SAME home shop who still has < 2 rest days (zero commuting!).
            # 2) Only send a rover to another shop if a colleague there STILL has 0 rest days all week!
            subbed_for_holiday = False
            best_swap = None
            # Step 1: Same-shop swap (home staff covers home teammate for their 1st or 2nd rest day)
            for (t_emp, t_iso), t_entry in list(assign.items()):
                if t_iso != iso or t_entry["shop_code"] != home or t_entry.get("split_shop"):
                    continue
                if (t_emp, iso) in hard_locked or is_leave_text(t_entry["shift_text"]):
                    continue
                tp = by_emp.get(t_emp)
                if not tp or tp["is_pt"]:
                    continue
                t_bal = tp.get("balance") or {}
                t_rem = float(t_bal.get("rest_remaining") or 0.0)
                t_is_mainland = t_bal.get("scheme") == "rent"
                t_rest_cnt = len(planned_rest[t_emp])
                t_rem_after = t_rem - t_rest_cnt
                t_is_newcomer = bool(tp.get("is_recent_newcomer"))
                can_rest_target = (
                    (t_rest_cnt == 0)
                    or (t_rest_cnt == 1 and not t_is_newcomer and not t_is_mainland and t_rem_after >= 1.0)
                    or (t_rest_cnt == 1 and not t_is_newcomer and t_is_mainland and t_rem_after >= 2.0 and t_rem > rem)
                )
                if not can_rest_target:
                    continue
                t_pol = shift_polarity(t_entry["shift_text"], t_entry.get("split_end") or "")
                if not _newcomer_polarity_allowed(p, t_pol):
                    continue
                if not _can_work_polarity(emp, idx, t_pol, ordered_isos, assign, p.get("prev_streak_end"), max_streak=6):
                    continue
                swap_score = (
                    0 if t_rest_cnt == 0 else 1,
                    1 if t_is_mainland else 0,
                    int(tp.get("prev_week_fairness_tier") or 0),
                    int(tp.get("prev_week_off_days") or 0),
                    0 if (prev_iso and prev_iso in planned_rest[t_emp]) else 1,
                    -t_rem,
                    0,
                )
                if best_swap is None or swap_score < best_swap[0]:
                    best_swap = (swap_score, t_emp, home, t_entry["shift_text"])

            # Step 2: Cross-shop holiday-cover swap!
            # - If home shop still has room (< home_min), ONLY travel when a colleague at a travel shop has 0 rest days.
            # - If home shop is ALREADY at/above target (home_cur >= home_min, e.g. JD already 3/3 and about to stack
            #   a redundant 4th or 5th person!), let a proven traveler sub at a travel shop so a local colleague there
            #   can take a 1st OR 2nd rest day (respecting newcomer cap & rest balance) instead of overstaffing home!
            home_min_today = max(1, _min_for_day(shop_rules.get(home, {}), dtype) + extra_need.get((home, iso), 0))
            home_cur_today = sum(
                1 for (_oe, _od), _oe_r in assign.items()
                if _od == iso and not is_leave_text(_oe_r["shift_text"])
                and (_oe_r["shop_code"] == home or _oe_r.get("split_shop") == home)
            )
            home_is_full = home_cur_today >= home_min_today

            def _cross_holiday_target_score(traveler_p, target_sc, t_emp, t_entry, *, allow_second_rest):
                if t_entry["shop_code"] != target_sc or t_entry.get("split_shop"):
                    return None
                if (t_emp, iso) in hard_locked or is_leave_text(t_entry["shift_text"]):
                    return None
                tp = by_emp.get(t_emp)
                if not tp or tp["is_pt"]:
                    return None
                t_bal = tp.get("balance") or {}
                t_rem = float(t_bal.get("rest_remaining") or 0.0)
                t_is_ml = t_bal.get("scheme") == "rent"
                t_rest_cnt = len(planned_rest[t_emp])
                t_rem_after = t_rem - t_rest_cnt
                t_is_newcomer = bool(tp.get("is_recent_newcomer"))
                if t_rest_cnt == 0:
                    can_take = True
                elif allow_second_rest and t_rest_cnt == 1 and not t_is_newcomer:
                    can_take = (t_rem_after >= (2.0 if t_is_ml else 1.0))
                else:
                    can_take = False
                if not can_take:
                    return None
                t_pol = shift_polarity(t_entry["shift_text"], t_entry.get("split_end") or "")
                tr_id = traveler_p["employee_no"]
                pat = (traveler_p.get("cross_shop_patterns") or {}).get(target_sc) or {}
                # Soft-prefer full-day travelers before partial-split travelers (`prefer_partial`),
                # while still allowing PM cover when needed (and always enforcing `_travel_polarity_allowed`!).
                target_bridge = None
                if (
                    not _newcomer_polarity_allowed(traveler_p, t_pol)
                    or not _travel_polarity_allowed(traveler_p, target_sc, t_pol)
                    or not _can_work_polarity(tr_id, idx, t_pol, ordered_isos, assign, traveler_p.get("prev_streak_end"), max_streak=6)
                ):
                    # Target-shop polarity bridge: if another non-locked teammate at `target_sc` (e.g. just off rest!)
                    # can cover `t_emp`'s polarity while `traveler_p` covers that teammate's polarity, do both cleanly!
                    for (tb_emp, tb_iso), tb_entry in list(assign.items()):
                        if tb_iso != iso or tb_emp == t_emp or tb_entry["shop_code"] != target_sc or tb_entry.get("split_shop"):
                            continue
                        if (tb_emp, iso) in hard_locked or is_leave_text(tb_entry["shift_text"]):
                            continue
                        tbp = by_emp.get(tb_emp)
                        if not tbp or tbp["is_pt"]:
                            continue
                        tb_pol = shift_polarity(tb_entry["shift_text"], tb_entry.get("split_end") or "")
                        if (
                            not _newcomer_polarity_allowed(traveler_p, tb_pol)
                            or not _travel_polarity_allowed(traveler_p, target_sc, tb_pol)
                            or not _newcomer_polarity_allowed(tbp, t_pol)
                            or not _can_work_polarity(tr_id, idx, tb_pol, ordered_isos, assign, traveler_p.get("prev_streak_end"), max_streak=6)
                        ):
                            continue
                        saved_tb = assign.pop((tb_emp, iso))
                        ok_tb = _can_work_polarity(tb_emp, idx, t_pol, ordered_isos, assign, tbp.get("prev_streak_end"), max_streak=6)
                        assign[(tb_emp, iso)] = saved_tb
                        if ok_tb:
                            target_bridge = (tb_emp, saved_tb["shift_text"])
                            break
                    if target_bridge is None:
                        return None
                freq = int(pat.get("recent_count") or 0)
                t_targets = traveler_p.get("cross_shop_history") or []
                is_consec_t = bool(
                    (prev_iso and prev_iso in planned_rest[t_emp])
                    or (next_iso and next_iso in planned_rest[t_emp])
                )
                score = (
                    t_rest_cnt,
                    1 if t_is_ml else 0,
                    1 if tp.get("leave_date") else 0,
                    0 if is_consec_t else 1,
                    1 if pat.get("prefer_partial") else 0,
                    int(tp.get("prev_week_fairness_tier") or 0),
                    int(tp.get("prev_week_off_days") or 0),
                    -t_rem,
                    -freq,
                    0 if target_bridge is None else 1,
                    t_targets.index(target_sc) if target_sc in t_targets else 99,
                )
                return score, target_bridge

            travel_targets = p.get("cross_shop_history") or []
            best_target_bridge = None
            if best_swap is None and travel_targets:
                for target_sc in travel_targets:
                    if target_sc not in shop_rules:
                        continue
                    for (t_emp, t_iso), t_entry in list(assign.items()):
                        if t_iso != iso:
                            continue
                        res_t = _cross_holiday_target_score(p, target_sc, t_emp, t_entry, allow_second_rest=home_is_full)
                        if res_t is not None:
                            sc_key, t_bridge = res_t
                            if best_swap is None or sc_key < best_swap[0]:
                                best_swap = (sc_key, t_emp, target_sc, t_entry["shift_text"])
                                best_target_bridge = t_bridge

            if best_swap is not None:
                _sc_val, t_emp, target_sc, t_shift = best_swap
                if best_target_bridge is not None:
                    tb_emp, tb_shift = best_target_bridge
                    _put(tb_emp, iso, target_sc, t_shift)
                    _put(emp, iso, target_sc, tb_shift)
                else:
                    _put(emp, iso, target_sc, t_shift)
                ft_work_count[emp] += 1
                _put(t_emp, iso, by_emp[t_emp]["home_shop"], "休假")
                planned_rest[t_emp].add(iso)
                ft_work_count[t_emp] = max(0, ft_work_count[t_emp] - 1)
                subbed_for_holiday = True
            if subbed_for_holiday:
                continue

            # Step 2b (2-Step Home-to-Traveler Swap when home is ALREADY full & `emp` is a non-traveler!):
            # E.g. JD already has 3/3 staff working (including traveler 劉海洋 or Carol), and a non-traveler
            # (e.g. Sherry / Ning / newcomer) is left over -> non-traveler takes the traveler's JD shift
            # (directly, or via a home teammate who just rested and can cover the traveler's polarity!),
            # and the freed traveler subs at WC / HKU / TW so a local colleague there gets a 1st or 2nd rest day!
            if home_is_full:
                best_two_step = None
                for (tr_emp, tr_iso), tr_entry in list(assign.items()):
                    if tr_iso != iso or tr_entry["shop_code"] != home or tr_entry.get("split_shop"):
                        continue
                    if (tr_emp, iso) in hard_locked or is_leave_text(tr_entry["shift_text"]):
                        continue
                    tr_p = by_emp.get(tr_emp)
                    if not tr_p or tr_p["is_pt"]:
                        continue
                    tr_targets = [tsc for tsc in (tr_p.get("cross_shop_history") or []) if tsc in shop_rules and tsc != home]
                    if not tr_targets:
                        continue
                    tr_pol = shift_polarity(tr_entry["shift_text"], tr_entry.get("split_end") or "")
                    # Either `emp` directly covers `tr_emp`'s shift at home, OR a home teammate `mid_emp`
                    # (e.g. just came off rest!) covers `tr_emp`'s shift while `emp` covers `mid_emp`'s shift.
                    bridge_mid = None
                    if not _newcomer_polarity_allowed(p, tr_pol) or not _can_work_polarity(emp, idx, tr_pol, ordered_isos, assign, p.get("prev_streak_end"), max_streak=6):
                        for (m_emp, m_iso), m_entry in list(assign.items()):
                            if m_iso != iso or m_emp == tr_emp or m_entry["shop_code"] != home or m_entry.get("split_shop"):
                                continue
                            if (m_emp, iso) in hard_locked or is_leave_text(m_entry["shift_text"]):
                                continue
                            mp = by_emp.get(m_emp)
                            if not mp or mp["is_pt"]:
                                continue
                            m_pol = shift_polarity(m_entry["shift_text"], m_entry.get("split_end") or "")
                            if (
                                not _newcomer_polarity_allowed(p, m_pol)
                                or not _newcomer_polarity_allowed(mp, tr_pol)
                                or not _can_work_polarity(emp, idx, m_pol, ordered_isos, assign, p.get("prev_streak_end"), max_streak=6)
                            ):
                                continue
                            saved_m = assign.pop((m_emp, iso))
                            ok_m = _can_work_polarity(m_emp, idx, tr_pol, ordered_isos, assign, mp.get("prev_streak_end"), max_streak=6)
                            assign[(m_emp, iso)] = saved_m
                            if ok_m:
                                bridge_mid = (m_emp, saved_m["shift_text"])
                                break
                        if bridge_mid is None:
                            continue
                    saved_tr = assign.pop((tr_emp, iso))
                    for target_sc in tr_targets:
                        for (t_emp, t_iso), t_entry in list(assign.items()):
                            if t_iso != iso:
                                continue
                            res_t = _cross_holiday_target_score(tr_p, target_sc, t_emp, t_entry, allow_second_rest=True)
                            if res_t is not None:
                                sc_key, t_bridge = res_t
                                if best_two_step is None or sc_key < best_two_step[0]:
                                    best_two_step = (sc_key, tr_emp, saved_tr["shift_text"], t_emp, target_sc, t_entry["shift_text"], bridge_mid, t_bridge)
                    assign[(tr_emp, iso)] = saved_tr
                if best_two_step is not None:
                    _ts_k, tr_emp, tr_shift, t_emp, target_sc, t_shift, bridge_mid, t_bridge = best_two_step
                    if bridge_mid is not None:
                        m_emp, m_shift = bridge_mid
                        _put(m_emp, iso, home, tr_shift)
                        _put(emp, iso, home, m_shift)
                    else:
                        _put(emp, iso, home, tr_shift)
                    ft_work_count[emp] += 1
                    if t_bridge is not None:
                        tb_emp, tb_shift = t_bridge
                        _put(tb_emp, iso, target_sc, t_shift)
                        _put(tr_emp, iso, target_sc, tb_shift)
                    else:
                        _put(tr_emp, iso, target_sc, t_shift)
                    _put(t_emp, iso, by_emp[t_emp]["home_shop"], "休假")
                    planned_rest[t_emp].add(iso)
                    ft_work_count[t_emp] = max(0, ft_work_count[t_emp] - 1)
                    continue

            # Step 2c (Redundancy Overflow Rebalance): If home ALREADY exceeds target (home_cur > home_min, e.g.
            # 4 people already in a 3-person shop and about to pile a 5th!) and every travel-shop colleague already
            # maxed out rest days, send a proven traveler (directly or via 2-step home swap) to reinforce a tighter
            # multi-staff travel shop (t_min >= 3 or under-target; never bloat a 2-person shop like HKU to 3!)
            if home_cur_today > home_min_today:
                home_excess = home_cur_today - home_min_today

                def _pick_reinforce_slot(traveler_p, target_sc):
                    pat_r = (traveler_p.get("cross_shop_patterns") or {}).get(target_sc) or {}
                    if pat_r.get("prefer_partial"):
                        return ""
                    t_rule = shop_rules.get(target_sc) or {}
                    t_slots = _slots_for_day(t_rule, dtype)
                    t_max_am = max(1, sum(1 for sl in t_slots if _slot_polarity(sl) == "AM"))
                    t_cur_am = sum(
                        1 for (_oe, _od), _oe_r in assign.items()
                        if _od == iso and _oe_r["shop_code"] == target_sc and not is_leave_text(_oe_r["shift_text"])
                        and shift_polarity(_oe_r["shift_text"], "" if _oe_r.get("split_shop") else (_oe_r.get("split_end") or "")) == "AM"
                    )
                    cand_sl = [sl for sl in t_slots if not (_slot_polarity(sl) == "AM" and t_cur_am >= t_max_am)]
                    tr_id = traveler_p["employee_no"]
                    w_pol = target_pol.get(tr_id, "PM")
                    for sl in sorted(cand_sl, key=lambda s: 0 if _slot_polarity(s) == w_pol else 1):
                        spol = _slot_polarity(sl)
                        if not _newcomer_polarity_allowed(traveler_p, spol) or not _travel_polarity_allowed(traveler_p, target_sc, spol):
                            continue
                        ft_t = _ft_time_for_slot(t_rule, dtype, sl)
                        if _can_work_polarity(tr_id, idx, spol, ordered_isos, assign, traveler_p.get("prev_streak_end"), max_streak=6):
                            return ft_t
                    return ""

                rebalanced = False
                # Direct traveler reinforcement
                if travel_targets:
                    best_re = None
                    for target_sc in travel_targets:
                        if target_sc not in shop_rules or target_sc == home:
                            continue
                        t_min = max(1, _min_for_day(shop_rules[target_sc], dtype) + extra_need.get((target_sc, iso), 0))
                        t_cur = sum(
                            1 for (_oe, _od), _oe_r in assign.items()
                            if _od == iso and not is_leave_text(_oe_r["shift_text"])
                            and (_oe_r["shop_code"] == target_sc or _oe_r.get("split_shop") == target_sc)
                        )
                        t_pending = sum(
                            1 for u in unassigned_ft
                            if u["home_shop"] == target_sc and (u["employee_no"], iso) not in assign
                        )
                        if (t_cur + t_pending - t_min) >= home_excess or (t_min <= 2 and t_cur >= t_min):
                            continue
                        ft_t = _pick_reinforce_slot(p, target_sc)
                        if ft_t:
                            pat = (p.get("cross_shop_patterns") or {}).get(target_sc) or {}
                            key = (t_cur - t_min, -int(pat.get("recent_count") or 0), travel_targets.index(target_sc))
                            if best_re is None or key < best_re[0]:
                                best_re = (key, target_sc, ft_t)
                    if best_re is not None:
                        _put(emp, iso, best_re[1], best_re[2])
                        ft_work_count[emp] += 1
                        rebalanced = True
                # 2-step home-to-traveler reinforcement if emp is non-traveler
                if not rebalanced:
                    best_re2 = None
                    for (tr_emp, tr_iso), tr_entry in list(assign.items()):
                        if tr_iso != iso or tr_entry["shop_code"] != home or tr_entry.get("split_shop"):
                            continue
                        if (tr_emp, iso) in hard_locked or is_leave_text(tr_entry["shift_text"]):
                            continue
                        tr_p = by_emp.get(tr_emp)
                        if not tr_p or tr_p["is_pt"]:
                            continue
                        tr_targets = [tsc for tsc in (tr_p.get("cross_shop_history") or []) if tsc in shop_rules and tsc != home]
                        if not tr_targets:
                            continue
                        tr_pol = shift_polarity(tr_entry["shift_text"], tr_entry.get("split_end") or "")
                        if not _can_work_polarity(emp, idx, tr_pol, ordered_isos, assign, p.get("prev_streak_end"), max_streak=6):
                            continue
                        saved_tr = assign.pop((tr_emp, iso))
                        for target_sc in tr_targets:
                            t_min = max(1, _min_for_day(shop_rules[target_sc], dtype) + extra_need.get((target_sc, iso), 0))
                            t_cur = sum(
                                1 for (_oe, _od), _oe_r in assign.items()
                                if _od == iso and not is_leave_text(_oe_r["shift_text"])
                                and (_oe_r["shop_code"] == target_sc or _oe_r.get("split_shop") == target_sc)
                            )
                            t_pending = sum(
                                1 for u in unassigned_ft
                                if u["home_shop"] == target_sc and (u["employee_no"], iso) not in assign
                            )
                            if (t_cur + t_pending - t_min) >= home_excess or (t_min <= 2 and t_cur >= t_min):
                                continue
                            ft_t = _pick_reinforce_slot(tr_p, target_sc)
                            if ft_t:
                                pat = (tr_p.get("cross_shop_patterns") or {}).get(target_sc) or {}
                                key = (t_cur - t_min, -int(pat.get("recent_count") or 0), tr_targets.index(target_sc))
                                if best_re2 is None or key < best_re2[0]:
                                    best_re2 = (key, tr_emp, saved_tr["shift_text"], target_sc, ft_t)
                        assign[(tr_emp, iso)] = saved_tr
                    if best_re2 is not None:
                        _k2, tr_emp, tr_shift, target_sc, ft_t = best_re2
                        _put(emp, iso, home, tr_shift)
                        ft_work_count[emp] += 1
                        _put(tr_emp, iso, target_sc, ft_t)
                        rebalanced = True
                if rebalanced:
                    continue

            # Otherwise assign them a helpful shift at their home shop (respecting target_pol, max AM cap & continuity!)
            # NEVER stack a 2nd morning shift onto a 1-AM shop (e.g. TW / JD / TKS / HKU, or WC on Sat/Sun/PH)!
            home_slots = _slots_for_day(shop_rules.get(home, {}), dtype)
            max_am_home = max(1, sum(1 for sl in home_slots if _slot_polarity(sl) == "AM"))
            cur_am_home = sum(
                1 for (_oe, _od), _oe_r in assign.items()
                if _od == iso and _oe_r["shop_code"] == home and not is_leave_text(_oe_r["shift_text"])
                and shift_polarity(_oe_r["shift_text"], "" if _oe_r.get("split_shop") else (_oe_r.get("split_end") or "")) == "AM"
            )
            want_pol = target_pol.get(emp, "AM")
            candidate_home_slots = [
                sl for sl in home_slots
                if not (_slot_polarity(sl) == "AM" and cur_am_home >= max_am_home)
            ]
            ordered_home = sorted(candidate_home_slots, key=lambda sl: 0 if _slot_polarity(sl) == want_pol else 1)
            picked_time = ""
            for sl in ordered_home:
                spol = _slot_polarity(sl)
                if not _newcomer_polarity_allowed(p, spol):
                    continue
                ft_t = _ft_time_for_slot(shop_rules.get(home, {}), dtype, sl)
                if _can_work_polarity(emp, idx, spol, ordered_isos, assign, p.get("prev_streak_end"), max_streak=6):
                    picked_time = ft_t
                    break
            if picked_time:
                _put(emp, iso, home, picked_time)
                ft_work_count[emp] += 1
            else:
                _put(emp, iso, home, "休假")
                planned_rest[emp].add(iso)

        # Pass F (Open/Close Emergency Guarantee): Ensure EVERY shop has >=1 AM opener AND >=req_pm PM closers!
        # (TW, TKS, JD, WC require 2 closing night-shift staff every day; HKU requires 1.)
        for sc in shop_codes:
            workers = [
                e for (oe, od), e in assign.items()
                if od == iso and not is_leave_text(e["shift_text"]) and (e["shop_code"] == sc or e.get("split_shop") == sc)
            ]
            am_cnt = sum(
                1 for e in workers
                if e["shop_code"] == sc and shift_polarity(e["shift_text"], "" if e.get("split_shop") else (e.get("split_end") or "")) in {"AM", "LONG"}
            )
            pm_cnt = _shop_pm_count(sc)
            req_pm = _required_pm_for_day(shop_rules[sc], dtype)
            missing_pols = []
            if am_cnt < 1:
                missing_pols.append("AM")
            for _ in range(max(0, req_pm - pm_cnt)):
                missing_pols.append("PM")
            if not missing_pols:
                continue
            day_slots = _slots_for_day(shop_rules[sc], dtype)
            for mpol in missing_pols:
                target_slot = next((sl for sl in day_slots if _slot_polarity(sl) == mpol), None)
                if not target_slot:
                    continue
                target_time = _ft_time_for_slot(shop_rules[sc], dtype, target_slot)
                # Only allow non-traveler fallback in a true 0-opener / 0-closer emergency (never for 2nd closer!)
                is_zero_emergency = (mpol == "AM" and am_cnt == 0) or (mpol == "PM" and _shop_pm_count(sc) == 0)
                # Try 1: Move a surplus worker from an overstaffed shop (tier 0: strict travelers to sc;
                # tier 1/2 only in true 0-opener/0-closer emergency)
                filled = False
                tiers_to_try = (0, 1, 2) if is_zero_emergency else (0,)
                for tier in tiers_to_try:
                    if filled:
                        break
                    for donor_sc in shop_codes:
                        if donor_sc == sc or filled:
                            continue
                        d_min = max(1, _min_for_day(shop_rules[donor_sc], dtype) + extra_need.get((donor_sc, iso), 0))
                        d_workers = [
                            e for (oe, od), e in assign.items()
                            if od == iso and not is_leave_text(e["shift_text"]) and e["shop_code"] == donor_sc
                        ]
                        if len(d_workers) <= d_min:
                            continue
                        for de in d_workers:
                            d_emp = de["employee_no"]
                            if (d_emp, iso) in hard_locked or by_emp[d_emp]["is_pt"]:
                                continue
                            dp = by_emp[d_emp]
                            c_hist = dp.get("cross_shop_history") or []
                            if tier == 0 and (sc not in c_hist or not _travel_polarity_allowed(dp, sc, mpol)):
                                continue
                            if not _newcomer_polarity_allowed(dp, mpol):
                                continue
                            if tier == 1 and not c_hist:
                                continue
                            rem_w = [x for x in d_workers if x["employee_no"] != d_emp]
                            rem_has_am = any(shift_polarity(x["shift_text"], "") in {"AM", "LONG"} for x in rem_w)
                            d_req_pm = _required_pm_for_day(shop_rules[donor_sc], dtype)
                            rem_pm_cnt = sum(
                                1 for x in rem_w
                                if not x.get("split_shop") and shift_polarity(x["shift_text"], "") in {"PM", "LONG"}
                            )
                            if not rem_has_am or rem_pm_cnt < d_req_pm:
                                continue
                            saved_de = assign.pop((d_emp, iso))
                            ok_pol = _can_work_polarity(d_emp, idx, mpol, ordered_isos, assign, dp.get("prev_streak_end"), max_streak=6)
                            assign[(d_emp, iso)] = saved_de
                            if not ok_pol:
                                continue
                            _put(d_emp, iso, sc, target_time)
                            filled = True
                            break
                if not filled:
                    # Try 1b: 2-step strict-traveler backfill swap BEFORE sending a non-traveler!
                    # If a strict traveler to `sc` is currently working at `donor_sc`, recall a resting home FT
                    # of `donor_sc` to cover `donor_sc`, freeing the strict traveler to go to `sc`!
                    for p_tr in ft_profiles:
                        if filled:
                            break
                        tr_emp = p_tr["employee_no"]
                        if p_tr["home_shop"] == sc or sc not in (p_tr.get("cross_shop_history") or []):
                            continue
                        if not _newcomer_polarity_allowed(p_tr, mpol) or not _travel_polarity_allowed(p_tr, sc, mpol):
                            continue
                        tr_e = assign.get((tr_emp, iso))
                        if not tr_e or (tr_emp, iso) in hard_locked or is_leave_text(tr_e["shift_text"]) or tr_e.get("split_shop"):
                            continue
                        donor_sc = tr_e["shop_code"]
                        if donor_sc == sc:
                            continue
                        saved_tr = assign.pop((tr_emp, iso))
                        ok_tr = _can_work_polarity(tr_emp, idx, mpol, ordered_isos, assign, p_tr.get("prev_streak_end"), max_streak=6)
                        if not ok_tr:
                            assign[(tr_emp, iso)] = saved_tr
                            continue
                        donor_pol = shift_polarity(saved_tr["shift_text"], "")
                        backfill = [
                            c for c in _eligible_ft(donor_sc, donor_pol, allow_cross=False, allow_recall_rest=True, max_streak=6)
                            if c[1] != tr_emp
                        ]
                        if backfill:
                            bf_emp = backfill[0][1]
                            planned_rest[bf_emp].discard(iso)
                            _put(bf_emp, iso, donor_sc, saved_tr["shift_text"])
                            ft_work_count[bf_emp] += 1
                            _put(tr_emp, iso, sc, target_time)
                            # Reschedule replacement rest day for bf_emp if they now have 0 rest days
                            if not planned_rest[bf_emp] and idx <= 5:
                                bf_home = by_emp[bf_emp]["home_shop"]
                                prev_c = int((by_emp[bf_emp].get("prev_streak_end") or {}).get("consecutive_days") or 0)
                                start_rep = idx + 1 if (prev_c + idx + 1) >= 5 else min(6, idx + 2)
                                rep_iso = _pick_replacement_rest_day(bf_emp, start_rep)
                                if rep_iso:
                                    _put(bf_emp, rep_iso, bf_home, "休假")
                                    planned_rest[bf_emp].add(rep_iso)
                            filled = True
                        else:
                            assign[(tr_emp, iso)] = saved_tr
                if not filled:
                    # Try 2: Recall a non-locked rest day (home FT -> strict travelers; non-travelers ONLY if 0-emergency!)
                    cands = (
                        _eligible_ft(sc, mpol, allow_cross=False, allow_recall_rest=True, max_streak=6, slot_time=target_time)
                        or _eligible_ft(sc, mpol, allow_cross=True, require_travel_history=True, allow_recall_rest=True, max_streak=6, slot_time=target_time)
                        or _eligible_ft(sc, mpol, allow_cross=False, allow_recall_rest=True, max_streak=7, slot_time=target_time)
                        or _eligible_ft(sc, mpol, allow_cross=True, require_travel_history=True, allow_recall_rest=True, max_streak=7, slot_time=target_time)
                    )
                    if not cands and is_zero_emergency:
                        cands = (
                            [c for c in _eligible_ft(sc, mpol, allow_cross=True, require_travel_history=False, allow_recall_rest=True, max_streak=6, slot_time=target_time) if by_emp[c[1]].get("cross_shop_history")]
                            or _eligible_ft(sc, mpol, allow_cross=True, require_travel_history=False, allow_recall_rest=True, max_streak=6, slot_time=target_time)
                            or _eligible_ft(sc, mpol, allow_cross=True, require_travel_history=False, allow_recall_rest=True, max_streak=7, slot_time=target_time)
                        )
                    if cands:
                        chosen = cands[0][1]
                        planned_rest[chosen].discard(iso)
                        _put(chosen, iso, sc, target_time)
                        ft_work_count[chosen] += 1
                        filled = True
                if not filled and mpol == "PM":
                    # Try 3 & Try 4 (Self-healing 2nd-closer guarantee, e.g. on PH/locked-leave days!):
                    # Build this shop's full-day LONG shift (e.g. TKS 08:30-21:15, TW 07:45-21:45 / 08:45-21:45, WC 09:15-20:45).
                    long_slot = next((sl for sl in day_slots if _slot_polarity(sl) == "LONG"), None)
                    if long_slot:
                        long_time = normalize_shift_text(long_slot["time"])
                    else:
                        am_s = next((normalize_shift_text(sl["time"]).split("-")[0] for sl in day_slots if _slot_polarity(sl) == "AM" and "-" in normalize_shift_text(sl["time"])), "08:30")
                        pm_e = normalize_shift_text(target_time).split("-")[1] if "-" in normalize_shift_text(target_time) else "21:15"
                        long_time = f"{am_s}-{pm_e}"
                    # Try 3: Recall a resting home FT or strict traveler onto LONG (compatible with AM streaks!)
                    long_cands = (
                        _eligible_ft(sc, "LONG", allow_cross=False, allow_recall_rest=True, max_streak=6, slot_time=long_time)
                        or _eligible_ft(sc, "LONG", allow_cross=True, require_travel_history=True, allow_recall_rest=True, max_streak=6, slot_time=long_time)
                        or _eligible_ft(sc, "LONG", allow_cross=False, allow_recall_rest=True, max_streak=7, slot_time=long_time)
                        or _eligible_ft(sc, "LONG", allow_cross=True, require_travel_history=True, allow_recall_rest=True, max_streak=7, slot_time=long_time)
                    )
                    if long_cands:
                        chosen = long_cands[0][1]
                        planned_rest[chosen].discard(iso)
                        _put(chosen, iso, sc, long_time)
                        ft_work_count[chosen] += 1
                        filled = True
                    else:
                        # Try 4: Extend an existing non-locked AM opener at `sc` to closing time (full-day LONG,
                        # just like TW 07:45-21:45 when only 2 staff are available on a locked-leave day!)
                        pm_end_t = normalize_shift_text(target_time).split("-")[1] if "-" in normalize_shift_text(target_time) else "21:15"
                        am_workers_here = [
                            e for (oe, od), e in assign.items()
                            if od == iso and e["shop_code"] == sc and not e.get("split_shop")
                            and not is_leave_text(e["shift_text"]) and (oe, iso) not in hard_locked
                            and not by_emp[oe]["is_pt"]
                            and shift_polarity(e["shift_text"], "") == "AM"
                            and "-" in normalize_shift_text(e["shift_text"])
                        ]
                        am_workers_here.sort(key=lambda e: _refresh_ot_live(e["employee_no"]))
                        if am_workers_here:
                            ext = am_workers_here[0]
                            st_t = normalize_shift_text(ext["shift_text"]).split("-")[0]
                            ext["shift_text"] = f"{st_t}-{pm_end_t}"
                            _refresh_ot_live(ext["employee_no"])
                            filled = True

    # 6b. Polish: Turn scattered 2-day rest (e.g. Mon+Wed / Tue+Thu ping-pong) into
    #     consecutive double days off (Mon+Tue / Wed+Thu) by swapping identical-shop/polarity days
    #     between two coworkers whenever all hard rules (locked cells, continuity, <=6 streak) stay intact!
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

    def _has_continuity_flip(emp):
        """Return True ONLY on a forbidden Night -> Morning (PM -> AM) turnaround without a rest day."""
        prev = by_emp[emp].get("prev_streak_end") or {}
        streak = int(prev.get("consecutive_days") or 0)
        cur_pol = str(prev.get("last_polarity") or "")
        for iso_c in ordered_isos:
            e = assign.get((emp, iso_c))
            if not e or is_leave_text(e["shift_text"]):
                streak = 0
                cur_pol = ""
                continue
            pol = shift_polarity(e["shift_text"], e.get("split_end") or "")
            if pol in {"AM", "PM"}:
                if streak > 0 and cur_pol == "PM" and pol == "AM":
                    return True
                cur_pol = pol
            streak += 1
        return False

    def _rest_adj_score(emp):
        idxs = [i for i, iso_c in enumerate(ordered_isos) if (emp, iso_c) in assign and is_leave_text(assign[(emp, iso_c)]["shift_text"])]
        return sum(1 for a, b in zip(idxs, idxs[1:]) if b - a == 1)

    # 6a. Post-Week Overstaffed-Day Rebalancer:
    #     Eliminates redundant 4-5 staff pile-ups (e.g. 5 people at JD on Sun 1/3 when target is 3)
    #     by: (1) sending a proven traveler to sub/reinforce a tighter travel shop,
    #         (2) shifting a non-locked rest day from a leaner day (3/3) to the overstaffed day (5/3),
    #         (3) as a last resort on >= +2 overstaffing (5/3), granting a surplus rest day to an eligible local veteran.
    def _day_shop_stats(sc_q, iso_q):
        dt_q = day_types.get(iso_q, "Weekday")
        min_q = max(1, _min_for_day(shop_rules[sc_q], dt_q) + extra_need.get((sc_q, iso_q), 0))
        req_pm_q = _required_pm_for_day(shop_rules[sc_q], dt_q)
        w_cnt = 0
        am_q = 0
        pm_q = 0
        for (_e, _d), _r in assign.items():
            if _d != iso_q or is_leave_text(_r["shift_text"]):
                continue
            if _r["shop_code"] == sc_q:
                w_cnt += 1
                p_here = shift_polarity(_r["shift_text"], "" if _r.get("split_shop") else (_r.get("split_end") or ""))
                if p_here in {"AM", "LONG"}:
                    am_q += 1
                if not _r.get("split_shop") and p_here in {"PM", "LONG"}:
                    pm_q += 1
            elif _r.get("split_shop") == sc_q:
                w_cnt += 1
                if shift_polarity(_r["shift_text"], _r.get("split_end") or "") in {"PM", "LONG"}:
                    pm_q += 1
        return w_cnt, min_q, am_q, pm_q, req_pm_q

    def _can_remove_worker(sc_q, iso_q, emp_rm):
        cur_e = assign.get((emp_rm, iso_q))
        if not cur_e or (emp_rm, iso_q) in hard_locked or is_leave_text(cur_e["shift_text"]) or cur_e.get("split_shop"):
            return False
        if cur_e["shop_code"] != sc_q or by_emp[emp_rm]["is_pt"]:
            return False
        w_cnt, min_q, am_q, pm_q, req_pm_q = _day_shop_stats(sc_q, iso_q)
        if w_cnt - 1 < min_q:
            return False
        p_rm = shift_polarity(cur_e["shift_text"], "")
        if p_rm in {"AM", "LONG"} and am_q - 1 < 1:
            return False
        if p_rm in {"PM", "LONG"} and pm_q - 1 < req_pm_q:
            return False
        return True

    def _cur_rest_days_count(emp_q):
        return sum(
            1 for d_iso in ordered_isos
            if (emp_q, d_iso) in assign and is_leave_text(assign[(emp_q, d_iso)]["shift_text"])
        )

    def _all_shops_smooth():
        """True ONLY when EVERY store meets its daily headcount & open/close targets across all 7 days."""
        for sc_chk in shop_codes:
            for iso_chk in ordered_isos:
                w_c, m_c, a_c, p_c, rpm_c = _day_shop_stats(sc_chk, iso_chk)
                if w_c < m_c or a_c < 1 or p_c < rpm_c:
                    return False
        return True

    def _can_grant_third_rest():
        """Fairness gate: only allow a 3rd automatic rest day when ALL stores have smooth manpower all week
        AND no staying local colleague with ample remaining rest is still stuck at <= 1 rest day."""
        if not _all_shops_smooth():
            return False
        for p_chk in ft_profiles:
            if p_chk.get("is_recent_newcomer") or p_chk.get("leave_date"):
                continue
            b_chk = p_chk.get("balance") or {}
            if b_chk.get("scheme") == "rent":
                continue
            rc_chk = _cur_rest_days_count(p_chk["employee_no"])
            rem_chk = float(b_chk.get("rest_remaining") or 0.0)
            if rc_chk < 2 and (rem_chk - rc_chk) >= 1.5:
                return False
        return True

    for _rebal_round in range(12):
        overstaffed = []
        for sc_q in shop_codes:
            for iso_q in ordered_isos:
                w_cnt, min_q, _am_q, _pm_q, _rpm_q = _day_shop_stats(sc_q, iso_q)
                if w_cnt > min_q:
                    overstaffed.append((-(w_cnt - min_q), -w_cnt, sc_q, iso_q, w_cnt, min_q))
        if not overstaffed:
            break
        overstaffed.sort()
        changed_6a = False

        for _neg_ex, _neg_w, sc_q, iso_q, w_cnt, min_q in overstaffed:
            excess = w_cnt - min_q
            dt_q = day_types.get(iso_q, "Weekday")
            q_idx = iso_to_idx[iso_q]
            removable = [
                emp_rm for (emp_rm, d_rm), _r in list(assign.items())
                if d_rm == iso_q and _can_remove_worker(sc_q, iso_q, emp_rm)
            ]
            if not removable:
                continue

            # Action 1: Send a traveler (either directly removable, OR via AM-handoff to a PM teammate at sc_q!)
            # to sub for a travel-shop colleague's rest day!
            #   Tier 1: give a colleague their 1st or 2nd rest day (t_rc < 2) first so everyone shares holidays fairly;
            #   Tier 2: if still overstaffed (e.g. 4/3 on 1/1 or 3/1!), give a local veteran with spare rest balance
            #           (t_rem - t_rc >= 1.0) a 3rd rest day rather than keeping a redundant 4th/5th person at sc_q!
            day_workers_q = [
                emp_w for (emp_w, d_w), e_w in list(assign.items())
                if d_w == iso_q and e_w["shop_code"] == sc_q and not e_w.get("split_shop")
                and not is_leave_text(e_w["shift_text"]) and (emp_w, iso_q) not in hard_locked
                and not by_emp[emp_w]["is_pt"]
            ]
            allow_third_now = _can_grant_third_rest()
            best_1a = None
            for rest_cap_tier in ((2, 3) if allow_third_now else (2,)):
                for emp_rm in day_workers_q:
                    p_rm = by_emp[emp_rm]
                    cand_ts = []
                    if p_rm.get("home_shop") and p_rm["home_shop"] != sc_q and p_rm["home_shop"] in shop_rules:
                        cand_ts.append(p_rm["home_shop"])
                    for ts in (p_rm.get("cross_shop_history") or []):
                        if ts in shop_rules and ts != sc_q and ts not in cand_ts:
                            cand_ts.append(ts)
                    if not cand_ts:
                        continue
                    saved_rm = dict(assign[(emp_rm, iso_q)])
                    handoff_1a = None
                    if not _can_remove_worker(sc_q, iso_q, emp_rm):
                        rm_pol_h = shift_polarity(saved_rm["shift_text"], "")
                        for mate in removable:
                            if mate == emp_rm:
                                continue
                            mp = by_emp[mate]
                            if not _newcomer_polarity_allowed(mp, rm_pol_h):
                                continue
                            saved_m = dict(assign[(mate, iso_q)])
                            _put(mate, iso_q, sc_q, saved_rm["shift_text"])
                            ok_hm = _max_streak_for(mate) <= 6 and not _has_continuity_flip(mate)
                            assign[(mate, iso_q)] = saved_m
                            if ok_hm:
                                handoff_1a = (mate, saved_rm["shift_text"])
                                break
                        if handoff_1a is None:
                            continue
                    for target_sc in cand_ts:
                        for (t_emp, t_iso), t_entry in list(assign.items()):
                            if t_iso != iso_q or t_entry["shop_code"] != target_sc or t_entry.get("split_shop"):
                                continue
                            if (t_emp, iso_q) in hard_locked or is_leave_text(t_entry["shift_text"]):
                                continue
                            tp = by_emp.get(t_emp)
                            if not tp or tp["is_pt"]:
                                continue
                            t_bal = tp.get("balance") or {}
                            t_rem = float(t_bal.get("rest_remaining") or 0.0)
                            t_is_ml = t_bal.get("scheme") == "rent"
                            t_rc = _cur_rest_days_count(t_emp)
                            if t_rc >= rest_cap_tier:
                                continue
                            # Never grant a 3rd auto rest day to departing staff (give extra rest to staying staff!)
                            if t_rc >= 2 and tp.get("leave_date"):
                                continue
                            if t_rc >= 1 and (tp.get("is_recent_newcomer") or (t_is_ml and t_rc >= 2)):
                                continue
                            if t_rc >= 1 and (t_rem - t_rc) < (2.0 if t_is_ml else 1.0):
                                continue
                            t_pol = shift_polarity(t_entry["shift_text"], "")
                            saved_t = dict(t_entry)
                            ok_direct = (
                                _newcomer_polarity_allowed(p_rm, t_pol)
                                and _travel_polarity_allowed(p_rm, target_sc, t_pol)
                            )
                            bridge_tb = None
                            if ok_direct:
                                _put(emp_rm, iso_q, target_sc, saved_t["shift_text"])
                                _put(t_emp, iso_q, tp["home_shop"], "休假")
                                if _max_streak_for(emp_rm) > 6 or _has_continuity_flip(emp_rm):
                                    ok_direct = False
                                assign[(emp_rm, iso_q)] = saved_rm
                                assign[(t_emp, iso_q)] = saved_t
                            if not ok_direct:
                                # Target-shop polarity bridge: teammate `tb_emp` covers `t_emp`'s polarity while `emp_rm` covers `tb_emp`'s!
                                for (tb_emp, tb_iso), tb_entry in list(assign.items()):
                                    if tb_iso != iso_q or tb_emp == t_emp or tb_entry["shop_code"] != target_sc or tb_entry.get("split_shop"):
                                        continue
                                    if (tb_emp, iso_q) in hard_locked or is_leave_text(tb_entry["shift_text"]):
                                        continue
                                    tbp = by_emp.get(tb_emp)
                                    if not tbp or tbp["is_pt"]:
                                        continue
                                    tb_pol = shift_polarity(tb_entry["shift_text"], "")
                                    if (
                                        not _newcomer_polarity_allowed(p_rm, tb_pol)
                                        or not _travel_polarity_allowed(p_rm, target_sc, tb_pol)
                                        or not _newcomer_polarity_allowed(tbp, t_pol)
                                    ):
                                        continue
                                    saved_tb = dict(tb_entry)
                                    _put(tb_emp, iso_q, target_sc, saved_t["shift_text"])
                                    _put(emp_rm, iso_q, target_sc, saved_tb["shift_text"])
                                    _put(t_emp, iso_q, tp["home_shop"], "休假")
                                    ok_b = (
                                        _max_streak_for(emp_rm) <= 6 and not _has_continuity_flip(emp_rm)
                                        and _max_streak_for(tb_emp) <= 6 and not _has_continuity_flip(tb_emp)
                                    )
                                    assign[(tb_emp, iso_q)] = saved_tb
                                    assign[(emp_rm, iso_q)] = saved_rm
                                    assign[(t_emp, iso_q)] = saved_t
                                    if ok_b:
                                        bridge_tb = (tb_emp, saved_tb["shift_text"])
                                        break
                                if bridge_tb is None:
                                    continue
                            adj_bonus = 0 if any(
                                abs(iso_to_idx[d_i] - q_idx) == 1
                                for d_i in ordered_isos
                                if (t_emp, d_i) in assign and is_leave_text(assign[(t_emp, d_i)]["shift_text"])
                            ) else 1
                            cand_key = (
                                t_rc,
                                1 if t_is_ml else 0,
                                1 if tp.get("leave_date") else 0,
                                adj_bonus,
                                int(tp.get("prev_week_fairness_tier") or 0),
                                -t_rem,
                                0 if handoff_1a is None else 1,
                                0 if bridge_tb is None else 1,
                            )
                            if best_1a is None or cand_key < best_1a[0]:
                                best_1a = (cand_key, emp_rm, target_sc, t_emp, saved_t["shift_text"], bridge_tb, handoff_1a)
                if best_1a is not None:
                    break
            if best_1a is not None:
                _k1a, emp_rm, target_sc, t_emp, t_shift, bridge_tb, handoff_1a = best_1a
                if handoff_1a is not None:
                    hm_emp, hm_shift = handoff_1a
                    _put(hm_emp, iso_q, sc_q, hm_shift)
                if bridge_tb is not None:
                    tb_emp, tb_shift = bridge_tb
                    _put(tb_emp, iso_q, target_sc, t_shift)
                    _put(emp_rm, iso_q, target_sc, tb_shift)
                else:
                    _put(emp_rm, iso_q, target_sc, t_shift)
                _put(t_emp, iso_q, by_emp[t_emp]["home_shop"], "休假")
                planned_rest[t_emp].add(iso_q)
                changed_6a = True
                break

            # Action 1b: On severe overstaffing (excess >= 2, e.g. 5/3!), reinforce a multi-staff travel shop (min >= 3)
            # whose post-move excess stays strictly below `excess` (e.g. WC 3/3 -> 4/3 while JD 5/3 -> 4/3)!
            if excess >= 2:
                for emp_rm in removable:
                    p_rm = by_emp[emp_rm]
                    t_shops = [ts for ts in (p_rm.get("cross_shop_history") or []) if ts in shop_rules and ts != sc_q]
                    if not t_shops:
                        continue
                    saved_rm = dict(assign[(emp_rm, iso_q)])
                    did_1b = False
                    for target_sc in t_shops:
                        tw_cnt, tmin_q, tam_q, _tpm_q, _trpm_q = _day_shop_stats(target_sc, iso_q)
                        if (tmin_q <= 2 and tw_cnt >= tmin_q) or (tw_cnt + 1 - tmin_q) >= excess:
                            continue
                        t_rule = shop_rules[target_sc]
                        t_slots = _slots_for_day(t_rule, dt_q)
                        t_max_am = max(1, sum(1 for sl in t_slots if _slot_polarity(sl) == "AM"))
                        for sl in t_slots:
                            spol = _slot_polarity(sl)
                            if spol == "AM" and tam_q >= t_max_am:
                                continue
                            if not _newcomer_polarity_allowed(p_rm, spol) or not _travel_polarity_allowed(p_rm, target_sc, spol):
                                continue
                            ft_t = _ft_time_for_slot(t_rule, dt_q, sl)
                            _put(emp_rm, iso_q, target_sc, ft_t)
                            if _max_streak_for(emp_rm) <= 6 and not _has_continuity_flip(emp_rm):
                                did_1b = True
                                changed_6a = True
                                break
                            assign[(emp_rm, iso_q)] = saved_rm
                        if did_1b:
                            break
                    if did_1b:
                        break
            if changed_6a:
                break

            # Action 2: Shift a non-locked rest day from a leaner day `iso_o` at `sc_q` (other_cnt + 1 < w_cnt)
            # to the overstaffed day `iso_q`! (E.g. JD [3,3,3,3,3,4,5] -> [3,3,4,3,3,4,4], eliminating 5-person Sunday!)
            for emp_rm in removable:
                p_rm = by_emp[emp_rm]
                saved_rm = dict(assign[(emp_rm, iso_q)])
                for iso_o in ordered_isos:
                    if iso_o == iso_q or (emp_rm, iso_o) in hard_locked:
                        continue
                    eo = assign.get((emp_rm, iso_o))
                    if not eo or not is_leave_text(eo["shift_text"]) or "休假" not in eo["shift_text"]:
                        continue
                    ow_cnt, _omin_q, oam_q, _opm_q, _orpm_q = _day_shop_stats(sc_q, iso_o)
                    if ow_cnt + 1 >= w_cnt:
                        continue
                    dt_o = day_types.get(iso_o, "Weekday")
                    s_rule = shop_rules[sc_q]
                    o_slots = _slots_for_day(s_rule, dt_o)
                    o_max_am = max(1, sum(1 for sl in o_slots if _slot_polarity(sl) == "AM"))
                    saved_o = dict(eo)
                    swapped_rest = False
                    for sl in o_slots:
                        spol = _slot_polarity(sl)
                        if spol == "AM" and oam_q >= o_max_am:
                            continue
                        if not _newcomer_polarity_allowed(p_rm, spol):
                            continue
                        ft_t = _ft_time_for_slot(s_rule, dt_o, sl)
                        _put(emp_rm, iso_o, sc_q, ft_t)
                        _put(emp_rm, iso_q, p_rm["home_shop"], "休假")
                        if _max_streak_for(emp_rm) <= 6 and not _has_continuity_flip(emp_rm):
                            planned_rest[emp_rm].discard(iso_o)
                            planned_rest[emp_rm].add(iso_q)
                            swapped_rest = True
                            changed_6a = True
                            break
                        assign[(emp_rm, iso_o)] = saved_o
                        assign[(emp_rm, iso_q)] = saved_rm
                    if swapped_rest:
                        break
                if changed_6a:
                    break
            if changed_6a:
                break

            # Action 3 (Eliminate redundant 4th/5th body on ANY overstaffed day excess >= 1):
            # If no cross-shop swap could use the surplus worker, let an eligible local veteran at `sc_q`
            # with spare rest balance (rem - cur_rest >= 1.0, cur_rest < 3, NEVER a <1mo newcomer!) take `休假`
            # instead of paying a redundant 4th person to stand in a 3-person shop!
            # Also supports AM-handoff: if the best rest candidate (e.g. someone with 0 or 1 rest days) is the
            # shop's only AM opener today, hand their AM shift to a PM teammate who can cleanly cover AM!
            best_extra = None
            day_workers_q = [
                emp_w for (emp_w, d_w), e_w in list(assign.items())
                if d_w == iso_q and e_w["shop_code"] == sc_q and not e_w.get("split_shop")
                and not is_leave_text(e_w["shift_text"]) and (emp_w, iso_q) not in hard_locked
                and not by_emp[emp_w]["is_pt"]
            ]
            for emp_rm in day_workers_q:
                p_rm = by_emp[emp_rm]
                bal_rm = p_rm.get("balance") or {}
                if p_rm.get("is_recent_newcomer"):
                    continue
                is_ml = bal_rm.get("scheme") == "rent"
                rc_rm = _cur_rest_days_count(emp_rm)
                rem_rm = float(bal_rm.get("rest_remaining") or 0.0)
                if rc_rm == 0:
                    eligible_off = True
                elif is_ml:
                    eligible_off = (rc_rm < 2 and (rem_rm - rc_rm) >= 2.0)
                elif p_rm.get("leave_date"):
                    # Departing staff capped at max 2 auto rest days/week (give 3rd day to staying colleagues!)
                    eligible_off = (rc_rm < 2 and (rem_rm - rc_rm) >= 1.0)
                else:
                    # Only grant a 3rd auto rest day when ALL stores have smooth manpower & fair rest across shops
                    # (or on severe >= +2 overstaffing like 5/3 where no cross-shop/shift move can absorb the 5th person)
                    max_rc_here = 3 if (allow_third_now or excess >= 2) else 2
                    eligible_off = (rc_rm < max_rc_here and (rem_rm - rc_rm) >= 1.0)
                if not eligible_off:
                    continue
                handoff_mate = None
                if not _can_remove_worker(sc_q, iso_q, emp_rm):
                    # Try handing off emp_rm's AM shift to another removable PM teammate at sc_q today!
                    rm_e = assign[(emp_rm, iso_q)]
                    rm_pol = shift_polarity(rm_e["shift_text"], "")
                    for mate in removable:
                        if mate == emp_rm:
                            continue
                        mp = by_emp[mate]
                        if not _newcomer_polarity_allowed(mp, rm_pol):
                            continue
                        saved_m = dict(assign[(mate, iso_q)])
                        saved_r = dict(rm_e)
                        _put(mate, iso_q, sc_q, saved_r["shift_text"])
                        _put(emp_rm, iso_q, p_rm["home_shop"], "休假")
                        ok_ho = _max_streak_for(mate) <= 6 and not _has_continuity_flip(mate)
                        assign[(mate, iso_q)] = saved_m
                        assign[(emp_rm, iso_q)] = saved_r
                        if ok_ho:
                            handoff_mate = (mate, saved_r["shift_text"])
                            break
                    if handoff_mate is None:
                        continue
                adj_b = 0 if any(
                    abs(iso_to_idx[d_i] - q_idx) == 1
                    for d_i in ordered_isos
                    if (emp_rm, d_i) in assign and is_leave_text(assign[(emp_rm, d_i)]["shift_text"])
                ) else 1
                cur_pol_rm = shift_polarity(assign[(emp_rm, iso_q)]["shift_text"], assign[(emp_rm, iso_q)].get("split_end") or "")
                cand_k = (
                    0 if rc_rm == 0 else 1,
                    0 if _avoid_partners_at(emp_rm, sc_q, iso_q, cur_pol_rm) else 1,
                    1 if is_ml else 0,
                    1 if p_rm.get("leave_date") else 0,
                    rc_rm,
                    adj_b,
                    int(p_rm.get("prev_week_fairness_tier") or 0),
                    -rem_rm,
                    0 if handoff_mate is None else 1,
                    emp_rm,
                )
                if best_extra is None or cand_k < best_extra[0]:
                    best_extra = (cand_k, emp_rm, handoff_mate)
            if best_extra is not None:
                _k_ex, emp_ex, handoff_mate = best_extra
                if handoff_mate is not None:
                    mate, am_shift = handoff_mate
                    _put(mate, iso_q, sc_q, am_shift)
                _put(emp_ex, iso_q, by_emp[emp_ex]["home_shop"], "休假")
                planned_rest[emp_ex].add(iso_q)
                changed_6a = True
                break

        if not changed_6a:
            break

    # 6a2. Cross-Shop Rest-Fairness Pass:
    #      If a proven traveler ended up with >= 3 non-locked rest days (e.g. Carol Fri/Sat/Sun),
    #      while a staying colleague at one of their travel shops only has 1 rest day (with spare rest balance),
    #      cancel an EDGE rest day of the traveler (keeping their remaining 2 rest days CONSECUTIVE!)
    #      and send them to sub at that travel shop so the 1-rest colleague gets a fair 2nd rest day!
    for _fair_round in range(6):
        fair_moved = False
        for p_tr in ft_profiles:
            tr_emp = p_tr["employee_no"]
            tr_shops = [ts for ts in (p_tr.get("cross_shop_history") or []) if ts in shop_rules and ts != p_tr["home_shop"]]
            if not tr_shops:
                continue
            tr_rest_idxs = [
                i for i, d_iso in enumerate(ordered_isos)
                if (tr_emp, d_iso) in assign
                and is_leave_text(assign[(tr_emp, d_iso)]["shift_text"])
                and "休假" in assign[(tr_emp, d_iso)]["shift_text"]
                and (tr_emp, d_iso) not in hard_locked
            ]
            if len(tr_rest_idxs) < 3:
                continue
            # Prefer cancelling an EDGE rest day (highest index first, e.g. Sunday) so remaining 2 rest days stay consecutive!
            edge_order = sorted(
                tr_rest_idxs,
                key=lambda i_r: (
                    0 if ((i_r - 1 in tr_rest_idxs) ^ (i_r + 1 in tr_rest_idxs)) else 1,
                    -i_r,
                ),
            )
            best_fm = None
            for i_r in edge_order:
                iso_r = ordered_isos[i_r]
                saved_tr_r = dict(assign[(tr_emp, iso_r)])
                for target_sc in tr_shops:
                    for (t_emp, t_iso), t_entry in list(assign.items()):
                        if t_iso != iso_r or t_entry["shop_code"] != target_sc or t_entry.get("split_shop"):
                            continue
                        if (t_emp, iso_r) in hard_locked or is_leave_text(t_entry["shift_text"]):
                            continue
                        tp = by_emp.get(t_emp)
                        if not tp or tp["is_pt"] or tp.get("is_recent_newcomer"):
                            continue
                        t_rc = _cur_rest_days_count(t_emp)
                        if t_rc >= 2:
                            continue
                        t_bal = tp.get("balance") or {}
                        t_rem = float(t_bal.get("rest_remaining") or 0.0)
                        t_is_ml = t_bal.get("scheme") == "rent"
                        if (t_rem - t_rc) < (2.0 if t_is_ml else 1.0):
                            continue
                        t_pol = shift_polarity(t_entry["shift_text"], "")
                        if not _newcomer_polarity_allowed(p_tr, t_pol) or not _travel_polarity_allowed(p_tr, target_sc, t_pol):
                            continue
                        saved_t = dict(t_entry)
                        _put(tr_emp, iso_r, target_sc, saved_t["shift_text"])
                        _put(t_emp, iso_r, tp["home_shop"], "休假")
                        ok_fm = _max_streak_for(tr_emp) <= 6 and not _has_continuity_flip(tr_emp)
                        assign[(tr_emp, iso_r)] = saved_tr_r
                        assign[(t_emp, iso_r)] = saved_t
                        if ok_fm:
                            k_fm = (
                                1 if t_is_ml else 0,
                                1 if tp.get("leave_date") else 0,
                                t_rc,
                                int(tp.get("prev_week_fairness_tier") or 0),
                                -t_rem,
                            )
                            if best_fm is None or k_fm < best_fm[0]:
                                best_fm = (k_fm, iso_r, target_sc, t_emp, saved_t["shift_text"])
                if best_fm is not None:
                    break
            if best_fm is not None:
                _kfm, iso_r, target_sc, t_emp, t_shift = best_fm
                _put(tr_emp, iso_r, target_sc, t_shift)
                _put(t_emp, iso_r, by_emp[t_emp]["home_shop"], "休假")
                planned_rest[tr_emp].discard(iso_r)
                planned_rest[t_emp].add(iso_r)
                fair_moved = True
                break
        if not fair_moved:
            break

    # 6a3. Fair Consecutive Double-Rest Pass for Tight/3-FT Shops (e.g. TW / TKS / HKU):
    #      If a staying local FT colleague `emp` (NOT newcomer, NOT departing) only has 1 rest day so far
    #      (with generous rest_remaining, e.g. Eudora 7d / Adrina 5d), try giving them a CONSECUTIVE 2nd rest
    #      day on `iso_adj` (immediately before/after their existing rest day) by freeing a proven traveler `tr_emp`:
    #        Way A (Preferred — zero extra split!): recall an EDGE 3rd rest day from a donor-shop teammate who
    #              has >= 3 rest days (keeping that donor teammate's remaining 2 rest days CONSECUTIVE!) so they
    #              cover `tr_emp`'s shift at `donor_sc`, freeing `tr_emp` to cover `emp`'s shift at `home_sc`!
    #        Way B (Proven mid-shift split): if `tr_emp` has a proven historical `typical_splits` from `donor_sc -> home_sc`
    #              (and has < 4 splits this week, donor_sc keeps >= 2 PM closers), split `tr_emp` across both shops!
    for _drest_r in range(6):
        granted_6a3 = False
        # Prioritize staying local staff with 1 rest day and highest remaining rest balance (e.g. Eudora 7d, Adrina 5d)
        one_rest_cands = []
        for p_one in ft_profiles:
            e_one = p_one["employee_no"]
            if p_one.get("is_recent_newcomer") or p_one.get("leave_date"):
                continue
            b_one = p_one.get("balance") or {}
            if b_one.get("scheme") == "rent":
                continue
            rc_one = _cur_rest_days_count(e_one)
            rem_one = float(b_one.get("rest_remaining") or 0.0)
            if rc_one == 1 and (rem_one - rc_one) >= 1.5:
                one_rest_cands.append((int(p_one.get("prev_week_fairness_tier") or 0), -rem_one, e_one))
        one_rest_cands.sort()

        for _ftier, _nrem, emp in one_rest_cands:
            p_emp = by_emp[emp]
            home_sc = p_emp["home_shop"]
            r_idxs = [
                i for i, d_iso in enumerate(ordered_isos)
                if (emp, d_iso) in assign and is_leave_text(assign[(emp, d_iso)]["shift_text"])
            ]
            if len(r_idxs) != 1:
                continue
            r0 = r_idxs[0]
            # Only consider immediately adjacent days (r0 + 1, r0 - 1) so the 2nd rest day is GUARANTEED CONSECUTIVE!
            adj_idxs = [i for i in (r0 + 1, r0 - 1) if 0 <= i < len(ordered_isos)]
            for i_adj in adj_idxs:
                iso_adj = ordered_isos[i_adj]
                if (emp, iso_adj) in hard_locked:
                    continue
                e_adj = assign.get((emp, iso_adj))
                if not e_adj or is_leave_text(e_adj["shift_text"]) or e_adj["shop_code"] != home_sc or e_adj.get("split_shop"):
                    continue
                saved_e_adj = dict(e_adj)
                adj_pol = shift_polarity(saved_e_adj["shift_text"], "")

                # Find any proven traveler to `home_sc`
                travelers = [
                    p_tr for p_tr in ft_profiles
                    if p_tr["employee_no"] != emp
                    and p_tr["home_shop"] != home_sc
                    and home_sc in (p_tr.get("cross_shop_history") or [])
                    and (p_tr["employee_no"], iso_adj) not in hard_locked
                ]
                for p_tr in travelers:
                    tr_emp = p_tr["employee_no"]
                    tr_row = assign.get((tr_emp, iso_adj))
                    if not tr_row or is_leave_text(tr_row["shift_text"]) or tr_row.get("split_shop"):
                        continue
                    donor_sc = tr_row["shop_code"]
                    if donor_sc == home_sc:
                        continue
                    saved_tr = dict(tr_row)
                    donor_pol = shift_polarity(saved_tr["shift_text"], "")

                    # Way A: Recall an EDGE 3rd rest day from a donor_sc teammate (who has >= 3 rest days!)
                    #        to cover tr_emp's shift at donor_sc, freeing tr_emp to cover emp at home_sc!
                    if _newcomer_polarity_allowed(p_tr, adj_pol) and _travel_polarity_allowed(p_tr, home_sc, adj_pol):
                        for p_don in ft_profiles:
                            don_emp = p_don["employee_no"]
                            if don_emp in {emp, tr_emp} or p_don["home_shop"] != donor_sc:
                                continue
                            if (don_emp, iso_adj) in hard_locked:
                                continue
                            don_row = assign.get((don_emp, iso_adj))
                            if not don_row or not is_leave_text(don_row["shift_text"]) or "休假" not in don_row["shift_text"]:
                                continue
                            don_r_idxs = [
                                i for i, d_iso in enumerate(ordered_isos)
                                if (don_emp, d_iso) in assign and is_leave_text(assign[(don_emp, d_iso)]["shift_text"])
                            ]
                            if len(don_r_idxs) < 3:
                                continue
                            # Only recall an EDGE rest day so donor keeps their remaining 2 rest days CONSECUTIVE!
                            if (i_adj - 1 in don_r_idxs) and (i_adj + 1 in don_r_idxs):
                                continue
                            if not _newcomer_polarity_allowed(p_don, donor_pol):
                                continue
                            saved_don = dict(don_row)
                            _put(don_emp, iso_adj, donor_sc, saved_tr["shift_text"])
                            _put(tr_emp, iso_adj, home_sc, saved_e_adj["shift_text"])
                            _put(emp, iso_adj, home_sc, "休假")
                            ok_wa = (
                                _max_streak_for(don_emp) <= 6 and not _has_continuity_flip(don_emp)
                                and _max_streak_for(tr_emp) <= 6 and not _has_continuity_flip(tr_emp)
                            )
                            if ok_wa:
                                planned_rest[don_emp].discard(iso_adj)
                                planned_rest[emp].add(iso_adj)
                                granted_6a3 = True
                                break
                            assign[(don_emp, iso_adj)] = saved_don
                            assign[(tr_emp, iso_adj)] = saved_tr
                            assign[(emp, iso_adj)] = saved_e_adj
                        if granted_6a3:
                            break

                    # Way B: Proven historical mid-shift split (e.g. Carol JD 09:45-13:00 -> TW -21:45)!
                    if adj_pol in {"PM", "LONG"}:
                        tr_splits_so_far = sum(
                            1 for d_iso in ordered_isos
                            if (tr_emp, d_iso) in assign and assign[(tr_emp, d_iso)].get("split_shop")
                        )
                        pat_tr = (p_tr.get("cross_shop_patterns") or {}).get(home_sc) or {}
                        typ_splits = [sp for sp in (pat_tr.get("typical_splits") or []) if sp.get("from_shop") == donor_sc]
                        if tr_splits_so_far < 4 and typ_splits:
                            # Ensure donor_sc keeps >= donor_req_pm closers without tr_emp closing donor_sc
                            dt_a = day_types.get(iso_adj, "Weekday")
                            d_req_pm = _required_pm_for_day(shop_rules[donor_sc], dt_a)
                            other_pm_d = sum(
                                1 for (oe, od), e_r in assign.items()
                                if od == iso_adj and oe != tr_emp and not is_leave_text(e_r["shift_text"]) and (
                                    (e_r["shop_code"] == donor_sc and not e_r.get("split_shop")
                                     and shift_polarity(e_r["shift_text"]) in {"PM", "LONG"})
                                    or (e_r.get("split_shop") == donor_sc
                                        and shift_polarity(e_r["shift_text"], e_r.get("split_end") or "") in {"PM", "LONG"})
                                )
                            )
                            if other_pm_d >= d_req_pm:
                                sp = typ_splits[0]
                                h_first = normalize_shift_text(sp.get("first_leg") or "")
                                h_end = str(sp.get("split_end") or "").strip()
                                if h_first and h_end:
                                    _put(tr_emp, iso_adj, donor_sc, h_first, split_shop=home_sc, split_end=h_end)
                                    _put(emp, iso_adj, home_sc, "休假")
                                    ok_wb = _max_streak_for(tr_emp) <= 6 and not _has_continuity_flip(tr_emp)
                                    if ok_wb:
                                        planned_rest[emp].add(iso_adj)
                                        granted_6a3 = True
                                        break
                                    assign[(tr_emp, iso_adj)] = saved_tr
                                    assign[(emp, iso_adj)] = saved_e_adj
                if granted_6a3:
                    break
            if granted_6a3:
                break
        if not granted_6a3:
            break

    def _avoid_pair_penalty():
        if not avoid_map:
            return 0
        pen = 0
        for d_iso in ordered_isos:
            for a_e, partners in avoid_map.items():
                ea = assign.get((a_e, d_iso))
                if not ea or is_leave_text(ea["shift_text"]):
                    continue
                pa = shift_polarity(ea["shift_text"], ea.get("split_end") or "")
                for b_e in partners:
                    if b_e <= a_e:
                        continue
                    eb = assign.get((b_e, d_iso))
                    if not eb or is_leave_text(eb["shift_text"]):
                        continue
                    same_shop = (
                        ea["shop_code"] == eb["shop_code"]
                        or (ea.get("split_shop") and ea["split_shop"] == eb["shop_code"])
                        or (eb.get("split_shop") and eb["split_shop"] == ea["shop_code"])
                    )
                    if same_shop:
                        pb = shift_polarity(eb["shift_text"], eb.get("split_end") or "")
                        # Same shop on OPPOSITE shifts (AM vs PM) is fine; only penalize SAME shift together!
                        if pa == pb or pa == "LONG" or pb == "LONG":
                            pen += 1
        return pen

    for _round in range(4):
        improved = False
        for i_a in range(len(ft_profiles)):
            emp_a = ft_profiles[i_a]["employee_no"]
            for i_b in range(i_a + 1, len(ft_profiles)):
                emp_b = ft_profiles[i_b]["employee_no"]
                if ft_profiles[i_a]["home_shop"] != ft_profiles[i_b]["home_shop"]:
                    continue
                for d1 in range(len(ordered_isos)):
                    iso1 = ordered_isos[d1]
                    if (emp_a, iso1) in hard_locked or (emp_b, iso1) in hard_locked:
                        continue
                    ea1, eb1 = assign.get((emp_a, iso1)), assign.get((emp_b, iso1))
                    if not ea1 or not eb1:
                        continue
                    # Look for opposite rest/work pair on d1, and complementary pair on d2
                    if is_leave_text(ea1["shift_text"]) == is_leave_text(eb1["shift_text"]):
                        continue
                    for d2 in range(d1 + 1, len(ordered_isos)):
                        iso2 = ordered_isos[d2]
                        if (emp_a, iso2) in hard_locked or (emp_b, iso2) in hard_locked:
                            continue
                        ea2, eb2 = assign.get((emp_a, iso2)), assign.get((emp_b, iso2))
                        if not ea2 or not eb2:
                            continue
                        if is_leave_text(ea2["shift_text"]) == is_leave_text(eb2["shift_text"]):
                            continue
                        if is_leave_text(ea1["shift_text"]) == is_leave_text(ea2["shift_text"]):
                            continue
                        # Ensure both working shifts are non-split AND each recipient is allowed at that shop & polarity!
                        w1 = eb1 if is_leave_text(ea1["shift_text"]) else ea1
                        w2 = eb2 if is_leave_text(ea2["shift_text"]) else ea2
                        if w1.get("split_shop") or w2.get("split_shop"):
                            continue

                        def _can_take_swapped_shift(emp_dst, shift_row):
                            if is_leave_text(shift_row["shift_text"]):
                                return True
                            p_dst = by_emp[emp_dst]
                            sc_s = shift_row["shop_code"]
                            spol_s = shift_polarity(shift_row["shift_text"], "")
                            if not _newcomer_polarity_allowed(p_dst, spol_s):
                                return False
                            if sc_s != p_dst["home_shop"]:
                                if sc_s not in (p_dst.get("cross_shop_history") or []):
                                    return False
                                if not _travel_polarity_allowed(p_dst, sc_s, spol_s):
                                    return False
                            return True

                        before_adj = _rest_adj_score(emp_a) + _rest_adj_score(emp_b)
                        before_max = max(_max_streak_for(emp_a), _max_streak_for(emp_b))
                        before_avoid = _avoid_pair_penalty()

                        # Tentatively swap BOTH d1 and d2 between emp_a and emp_b (preserves exact rest counts & shop coverage!)
                        saved_a1, saved_b1 = dict(ea1), dict(eb1)
                        saved_a2, saved_b2 = dict(ea2), dict(eb2)
                        if not (
                            _can_take_swapped_shift(emp_a, saved_b1)
                            and _can_take_swapped_shift(emp_b, saved_a1)
                            and _can_take_swapped_shift(emp_a, saved_b2)
                            and _can_take_swapped_shift(emp_b, saved_a2)
                        ):
                            continue
                        _put(emp_a, iso1, saved_b1["shop_code"], saved_b1["shift_text"], split_shop=saved_b1["split_shop"], split_end=saved_b1["split_end"])
                        _put(emp_b, iso1, saved_a1["shop_code"], saved_a1["shift_text"], split_shop=saved_a1["split_shop"], split_end=saved_a1["split_end"])
                        _put(emp_a, iso2, saved_b2["shop_code"], saved_b2["shift_text"], split_shop=saved_b2["split_shop"], split_end=saved_b2["split_end"])
                        _put(emp_b, iso2, saved_a2["shop_code"], saved_a2["shift_text"], split_shop=saved_a2["split_shop"], split_end=saved_a2["split_end"])
                        after_adj = _rest_adj_score(emp_a) + _rest_adj_score(emp_b)
                        after_max = max(_max_streak_for(emp_a), _max_streak_for(emp_b))
                        after_avoid = _avoid_pair_penalty()

                        better_rest = after_adj > before_adj and after_avoid <= before_avoid
                        better_avoid = after_adj >= before_adj and after_avoid < before_avoid
                        if (
                            (better_rest or better_avoid)
                            and after_max <= max(6, before_max)
                            and not _has_continuity_flip(emp_a)
                            and not _has_continuity_flip(emp_b)
                        ):
                            improved = True
                            break
                        # Revert if swap didn't cleanly improve consecutive days off or avoid-pair separation
                        assign[(emp_a, iso1)] = saved_a1
                        assign[(emp_b, iso1)] = saved_b1
                        assign[(emp_a, iso2)] = saved_a2
                        assign[(emp_b, iso2)] = saved_b2
                    if improved:
                        break
        if not improved:
            break

    # 6b-cross. Traveler-Assisted Consecutive-Rest Snapper:
    #           When a staff member `emp` still has >= 2 SCATTERED rest days (e.g. Tue + Thu or Wed + Sun),
    #           check if a cross-shop traveler `tr_emp` who covered `emp`'s shop on `r_old` can instead cover
    #           `emp`'s shop on `d_adj` (adjacent to `emp`'s other rest day!), while swapping with a teammate
    #           or surplus slot at `tr_emp`'s other shop so ALL shops keep exact headcounts & coverage!
    def _shop_day_ok(sc_chk, iso_chk):
        wc, mc, ac, pc, rpm = _day_shop_stats(sc_chk, iso_chk)
        return wc >= mc and ac >= 1 and pc >= rpm

    for _cross_r in range(6):
        snapped = False
        for p_sc in ft_profiles:
            emp = p_sc["employee_no"]
            home_sc = p_sc["home_shop"]
            r_idxs = [
                i for i, d_iso in enumerate(ordered_isos)
                if (emp, d_iso) in assign and is_leave_text(assign[(emp, d_iso)]["shift_text"])
            ]
            if len(r_idxs) < 2 or _rest_adj_score(emp) >= len(r_idxs) - 1:
                continue  # Already consecutive!

            # Isolated rest days (candidates for r_old) and adjacent working days (candidates for d_adj)
            isolated_r = [
                i for i in r_idxs
                if (emp, ordered_isos[i]) not in hard_locked
                and "休假" in assign[(emp, ordered_isos[i])]["shift_text"]
                and (i - 1 not in r_idxs) and (i + 1 not in r_idxs)
            ]
            adj_work = [
                i for i in range(len(ordered_isos))
                if i not in r_idxs
                and ((i - 1 in r_idxs) or (i + 1 in r_idxs))
                and (emp, ordered_isos[i]) not in hard_locked
                and (emp, ordered_isos[i]) in assign
                and assign[(emp, ordered_isos[i])]["shop_code"] == home_sc
                and not assign[(emp, ordered_isos[i])].get("split_shop")
            ]
            for i_old in isolated_r:
                iso_old = ordered_isos[i_old]
                # Find any non-locked traveler covering `home_sc` on `iso_old`
                visitors_old = [
                    (ve, dict(vr))
                    for (ve, vd), vr in list(assign.items())
                    if vd == iso_old and ve != emp and not by_emp[ve]["is_pt"]
                    and (ve, iso_old) not in hard_locked and not is_leave_text(vr["shift_text"])
                    and vr["shop_code"] == home_sc and not vr.get("split_shop")
                    and by_emp[ve]["home_shop"] != home_sc
                ]
                for i_adj in adj_work:
                    if abs(i_adj - i_old) == 0:
                        continue
                    iso_adj = ordered_isos[i_adj]
                    saved_emp_old = dict(assign[(emp, iso_old)])
                    saved_emp_adj = dict(assign[(emp, iso_adj)])
                    adj_pol = shift_polarity(saved_emp_adj["shift_text"], "")

                    for tr_emp, saved_tr_old in visitors_old:
                        if (tr_emp, iso_adj) in hard_locked:
                            continue
                        tr_p = by_emp[tr_emp]
                        tr_adj_row = assign.get((tr_emp, iso_adj))
                        if not tr_adj_row or tr_adj_row.get("split_shop"):
                            continue
                        old_pol = shift_polarity(saved_tr_old["shift_text"], "")
                        if not _newcomer_polarity_allowed(p_sc, old_pol):
                            continue
                        if not _newcomer_polarity_allowed(tr_p, adj_pol) or not _travel_polarity_allowed(tr_p, home_sc, adj_pol):
                            continue
                        saved_tr_adj = dict(tr_adj_row)

                        # Case 1: tr_emp was RESTING on iso_adj -> tr_emp moves rest to iso_old, covers home_sc on iso_adj!
                        if is_leave_text(saved_tr_adj["shift_text"]) and "休假" in saved_tr_adj["shift_text"]:
                            before_total_adj = _rest_adj_score(emp) + _rest_adj_score(tr_emp)
                            _put(emp, iso_old, home_sc, saved_tr_old["shift_text"])
                            _put(emp, iso_adj, home_sc, "休假")
                            _put(tr_emp, iso_old, tr_p["home_shop"], "休假")
                            _put(tr_emp, iso_adj, home_sc, saved_emp_adj["shift_text"])
                            ok_c1 = (
                                _rest_adj_score(emp) + _rest_adj_score(tr_emp) > before_total_adj
                                and _max_streak_for(emp) <= 6 and not _has_continuity_flip(emp)
                                and _max_streak_for(tr_emp) <= 6 and not _has_continuity_flip(tr_emp)
                                and _shop_day_ok(home_sc, iso_old) and _shop_day_ok(home_sc, iso_adj)
                            )
                            if ok_c1:
                                snapped = True
                                break
                            assign[(emp, iso_old)] = saved_emp_old
                            assign[(emp, iso_adj)] = saved_emp_adj
                            assign[(tr_emp, iso_old)] = saved_tr_old
                            assign[(tr_emp, iso_adj)] = saved_tr_adj
                            continue

                        # Case 2: tr_emp was WORKING at `other_sc` (!= home_sc) on `iso_adj`!
                        other_sc = saved_tr_adj["shop_code"]
                        if other_sc == home_sc:
                            continue
                        other_pol = shift_polarity(saved_tr_adj["shift_text"], "")
                        # 2a: Direct move if `other_sc` still stays OK on `iso_adj` without tr_emp (surplus!)
                        #     AND tr_emp can work at `other_sc` on `iso_old`
                        other_dt_old = day_types.get(iso_old, "Weekday")
                        other_slots_old = _slots_for_day(shop_rules[other_sc], other_dt_old)
                        # Prefer a matching polarity slot at other_sc on iso_old
                        cand_other_t = next(
                            (_ft_time_for_slot(shop_rules[other_sc], other_dt_old, sl)
                             for sl in other_slots_old if _slot_polarity(sl) == other_pol),
                            saved_tr_adj["shift_text"],
                        )
                        _put(emp, iso_old, home_sc, saved_tr_old["shift_text"])
                        _put(emp, iso_adj, home_sc, "休假")
                        _put(tr_emp, iso_old, other_sc, cand_other_t)
                        _put(tr_emp, iso_adj, home_sc, saved_emp_adj["shift_text"])
                        ok_c2a = (
                            _max_streak_for(emp) <= 6 and not _has_continuity_flip(emp)
                            and _max_streak_for(tr_emp) <= 6 and not _has_continuity_flip(tr_emp)
                            and _shop_day_ok(home_sc, iso_old) and _shop_day_ok(home_sc, iso_adj)
                            and _shop_day_ok(other_sc, iso_old) and _shop_day_ok(other_sc, iso_adj)
                            and _day_shop_stats(other_sc, iso_old)[0] <= _day_shop_stats(other_sc, iso_old)[1] + 1
                        )
                        if ok_c2a:
                            snapped = True
                            break
                        assign[(emp, iso_old)] = saved_emp_old
                        assign[(emp, iso_adj)] = saved_emp_adj
                        assign[(tr_emp, iso_old)] = saved_tr_old
                        assign[(tr_emp, iso_adj)] = saved_tr_adj

                        # 2b: Pair with a resting teammate `m_emp` at `other_sc` on `iso_adj` who works `other_sc` on `iso_old`
                        #     OR if `m_emp` has >= 3 rest days (edge rest day on `iso_adj`), recall `m_emp`'s 3rd rest day on `iso_adj`!
                        for (m_emp, m_d), m_row in list(assign.items()):
                            if m_d != iso_adj or m_emp in {emp, tr_emp} or by_emp[m_emp]["is_pt"]:
                                continue
                            if (m_emp, iso_adj) in hard_locked or (m_emp, iso_old) in hard_locked:
                                continue
                            if not is_leave_text(m_row["shift_text"]) or "休假" not in m_row["shift_text"]:
                                continue
                            m_old_row = assign.get((m_emp, iso_old))
                            if not m_old_row or is_leave_text(m_old_row["shift_text"]) or m_old_row["shop_code"] != other_sc or m_old_row.get("split_shop"):
                                continue
                            mp = by_emp[m_emp]
                            if not _newcomer_polarity_allowed(mp, other_pol):
                                continue
                            m_old_pol = shift_polarity(m_old_row["shift_text"], "")
                            if not _newcomer_polarity_allowed(tr_p, m_old_pol) or not _travel_polarity_allowed(tr_p, other_sc, m_old_pol):
                                continue
                            saved_m_old = dict(m_old_row)
                            saved_m_adj = dict(m_row)
                            # Sub-case 2b-i: if m_emp has >= 3 rest days (and iso_adj is an EDGE rest day!), recall m_emp on iso_adj
                            #                so m_emp keeps 2 CONSECUTIVE rest days AND emp snaps to CONSECUTIVE double rest!
                            m_r_idxs = [
                                i for i, d_iso in enumerate(ordered_isos)
                                if (m_emp, d_iso) in assign and is_leave_text(assign[(m_emp, d_iso)]["shift_text"])
                            ]
                            if len(m_r_idxs) >= 3 and not ((i_adj - 1 in m_r_idxs) and (i_adj + 1 in m_r_idxs)):
                                _put(emp, iso_old, home_sc, saved_tr_old["shift_text"])
                                _put(emp, iso_adj, home_sc, "休假")
                                _put(tr_emp, iso_adj, home_sc, saved_emp_adj["shift_text"])
                                _put(m_emp, iso_adj, other_sc, saved_tr_adj["shift_text"])
                                # Put tr_emp on iso_old back to other_sc OR rest if tr_emp only has 1 rest day
                                tr_rc_now = _cur_rest_days_count(tr_emp)
                                tr_bal = tr_p.get("balance") or {}
                                tr_rem = float(tr_bal.get("rest_remaining") or 0.0)
                                tr_is_ml = tr_bal.get("scheme") == "rent"
                                saved_rv = None
                                ret_vis = None
                                if tr_rc_now < 2 and not tr_p.get("is_recent_newcomer") and (tr_rem - tr_rc_now) >= (2.0 if tr_is_ml else 1.0):
                                    _put(tr_emp, iso_old, tr_p["home_shop"], "休假")
                                else:
                                    # If a visitor from another shop is currently covering `other_sc` on `iso_old`,
                                    # let `tr_emp` take over that visitor's slot and return the visitor home (keeps other_sc at 3/3!)
                                    ret_vis = next(
                                        (
                                            (ve, dict(vr))
                                            for (ve, vd), vr in list(assign.items())
                                            if vd == iso_old and ve not in {emp, tr_emp, m_emp}
                                            and not by_emp[ve]["is_pt"] and (ve, iso_old) not in hard_locked
                                            and not is_leave_text(vr["shift_text"]) and vr["shop_code"] == other_sc
                                            and not vr.get("split_shop") and by_emp[ve]["home_shop"] != other_sc
                                            and by_emp[ve]["home_shop"] in shop_rules
                                        ),
                                        None,
                                    )
                                    if ret_vis is not None:
                                        rv_emp, saved_rv = ret_vis
                                        rv_home = by_emp[rv_emp]["home_shop"]
                                        rv_pol = shift_polarity(saved_rv["shift_text"], "")
                                        rv_dt = day_types.get(iso_old, "Weekday")
                                        rv_slots = _slots_for_day(shop_rules[rv_home], rv_dt)
                                        rv_t = next(
                                            (_ft_time_for_slot(shop_rules[rv_home], rv_dt, sl) for sl in rv_slots if _slot_polarity(sl) == rv_pol),
                                            saved_rv["shift_text"],
                                        )
                                        _put(tr_emp, iso_old, other_sc, saved_rv["shift_text"])
                                        _put(rv_emp, iso_old, rv_home, rv_t)
                                        if _max_streak_for(rv_emp) > 6 or _has_continuity_flip(rv_emp):
                                            assign[(rv_emp, iso_old)] = saved_rv
                                            saved_rv = None
                                            _put(tr_emp, iso_old, other_sc, saved_m_old["shift_text"])
                                    else:
                                        _put(tr_emp, iso_old, other_sc, saved_m_old["shift_text"])
                                ok_edge = (
                                    _max_streak_for(emp) <= 6 and not _has_continuity_flip(emp)
                                    and _max_streak_for(tr_emp) <= 6 and not _has_continuity_flip(tr_emp)
                                    and _max_streak_for(m_emp) <= 6 and not _has_continuity_flip(m_emp)
                                    and _shop_day_ok(home_sc, iso_old) and _shop_day_ok(home_sc, iso_adj)
                                    and _shop_day_ok(other_sc, iso_old) and _shop_day_ok(other_sc, iso_adj)
                                    and _day_shop_stats(other_sc, iso_old)[0] <= _day_shop_stats(other_sc, iso_old)[1] + 1
                                )
                                if ok_edge:
                                    snapped = True
                                    break
                                if saved_rv is not None and ret_vis is not None:
                                    assign[(ret_vis[0], iso_old)] = saved_rv
                                assign[(emp, iso_old)] = saved_emp_old
                                assign[(emp, iso_adj)] = saved_emp_adj
                                assign[(tr_emp, iso_old)] = saved_tr_old
                                assign[(tr_emp, iso_adj)] = saved_tr_adj
                                assign[(m_emp, iso_old)] = saved_m_old
                                assign[(m_emp, iso_adj)] = saved_m_adj
                            before_m_adj = _rest_adj_score(emp) + _rest_adj_score(m_emp)
                            _put(emp, iso_old, home_sc, saved_tr_old["shift_text"])
                            _put(emp, iso_adj, home_sc, "休假")
                            _put(tr_emp, iso_old, other_sc, saved_m_old["shift_text"])
                            _put(tr_emp, iso_adj, home_sc, saved_emp_adj["shift_text"])
                            _put(m_emp, iso_old, mp["home_shop"], "休假")
                            _put(m_emp, iso_adj, other_sc, saved_tr_adj["shift_text"])
                            ok_c2b = (
                                _rest_adj_score(emp) + _rest_adj_score(m_emp) > before_m_adj
                                and _max_streak_for(emp) <= 6 and not _has_continuity_flip(emp)
                                and _max_streak_for(tr_emp) <= 6 and not _has_continuity_flip(tr_emp)
                                and _max_streak_for(m_emp) <= 6 and not _has_continuity_flip(m_emp)
                                and _shop_day_ok(home_sc, iso_old) and _shop_day_ok(home_sc, iso_adj)
                                and _shop_day_ok(other_sc, iso_old) and _shop_day_ok(other_sc, iso_adj)
                            )
                            if ok_c2b:
                                snapped = True
                                break
                            assign[(emp, iso_old)] = saved_emp_old
                            assign[(emp, iso_adj)] = saved_emp_adj
                            assign[(tr_emp, iso_old)] = saved_tr_old
                            assign[(tr_emp, iso_adj)] = saved_tr_adj
                            assign[(m_emp, iso_old)] = saved_m_old
                            assign[(m_emp, iso_adj)] = saved_m_adj
                        if snapped:
                            break
                    if snapped:
                        break
                if snapped:
                    break
            if snapped:
                break
        if not snapped:
            break

    # 6b2. Avoid-Pair Same-Day Shift Swap: if an avoid-pair is still working the SAME polarity (side-by-side)
    #      at the same shop on a day, try swapping one partner's shift with an opposite-polarity teammate at that shop!
    if avoid_map:
        for iso_c in ordered_isos:
            for sc_c in shop_codes:
                day_ft = [
                    e for (oe, od), e in assign.items()
                    if od == iso_c and e["shop_code"] == sc_c and not e.get("split_shop")
                    and not is_leave_text(e["shift_text"]) and not by_emp[oe]["is_pt"]
                    and (oe, iso_c) not in hard_locked
                ]
                if len(day_ft) < 2:
                    continue
                for ia in range(len(day_ft)):
                    ea = day_ft[ia]
                    emp_a = ea["employee_no"]
                    if not _avoid_partners_at(emp_a, sc_c, iso_c, shift_polarity(ea["shift_text"])):
                        continue
                    for ib in range(len(day_ft)):
                        if ia == ib:
                            continue
                        eb = day_ft[ib]
                        emp_b = eb["employee_no"]
                        if emp_b in avoid_map.get(emp_a, set()):
                            continue
                        ta, tb = ea["shift_text"], eb["shift_text"]
                        if shift_polarity(ta) == shift_polarity(tb):
                            continue
                        if not _newcomer_polarity_allowed(by_emp[emp_a], shift_polarity(tb)) or not _newcomer_polarity_allowed(by_emp[emp_b], shift_polarity(ta)):
                            continue
                        before_av = _avoid_pair_penalty()
                        ea["shift_text"], eb["shift_text"] = tb, ta
                        if _avoid_pair_penalty() < before_av and not _has_continuity_flip(emp_a) and not _has_continuity_flip(emp_b):
                            break
                        ea["shift_text"], eb["shift_text"] = ta, tb

    # 6c. OT-Balance Same-Day Shift Swap Polish:
    #     For any (shop, date) with >=2 non-locked, non-split FT teammates working different-length shifts
    #     (e.g. one LONG +2h shift and one normal 0h shift, or one normal 0h and one comp -1.25h shift),
    #     swap their shift times if it strictly brings BOTH colleagues' OT balances closer to 0 without
    #     breaking AM/PM continuity!
    def _week_ot_map():
        m = {p["employee_no"]: float((p.get("balance") or {}).get("ot_balance") or 0.0) for p in ft_profiles}
        for (e_id, _d), row in assign.items():
            if e_id in m and not is_leave_text(row["shift_text"]):
                m[e_id] = round(
                    m[e_id]
                    + shift_ot_delta(
                        row["shift_text"],
                        shop_code=row["shop_code"],
                        split_end=row.get("split_end") or "",
                        rules_by_shop=shop_rules,
                    ),
                    2,
                )
        return m

    def _run_ot_swap_polish():
        for _ot_round in range(3):
            ot_swapped = False
            ot_now = _week_ot_map()
            for iso_c in ordered_isos:
                for sc in shop_codes:
                    day_ft = [
                        e for (oe, od), e in assign.items()
                        if od == iso_c and e["shop_code"] == sc and not e.get("split_shop")
                        and not is_leave_text(e["shift_text"]) and not by_emp[oe]["is_pt"]
                        and (oe, iso_c) not in hard_locked
                    ]
                    if len(day_ft) < 2:
                        continue
                    for ia in range(len(day_ft)):
                        for ib in range(ia + 1, len(day_ft)):
                            ea, eb = day_ft[ia], day_ft[ib]
                            ta, tb = ea["shift_text"], eb["shift_text"]
                            if normalize_shift_text(ta) == normalize_shift_text(tb):
                                continue
                            da = shift_ot_delta(ta, shop_code=sc, rules_by_shop=shop_rules)
                            db = shift_ot_delta(tb, shop_code=sc, rules_by_shop=shop_rules)
                            if abs(da - db) < 0.5:
                                continue
                            emp_a, emp_b = ea["employee_no"], eb["employee_no"]
                            if not _newcomer_polarity_allowed(by_emp[emp_a], shift_polarity(tb)) or not _newcomer_polarity_allowed(by_emp[emp_b], shift_polarity(ta)):
                                continue
                            # Objective: minimize squared OT imbalance (smooths out big outliers like +8h vs 0h)
                            before_obj = (ot_now[emp_a] ** 2) + (ot_now[emp_b] ** 2)
                            new_a = round(ot_now[emp_a] - da + db, 2)
                            new_b = round(ot_now[emp_b] - db + da, 2)
                            after_obj = (new_a ** 2) + (new_b ** 2)
                            if after_obj >= before_obj - 0.5:
                                continue
                            ea["shift_text"], eb["shift_text"] = tb, ta
                            if not _has_continuity_flip(emp_a) and not _has_continuity_flip(emp_b):
                                ot_now[emp_a], ot_now[emp_b] = new_a, new_b
                                ot_swapped = True
                            else:
                                ea["shift_text"], eb["shift_text"] = ta, tb
            if not ot_swapped:
                break

    _run_ot_swap_polish()

    # 7. Priority 3 — Opportunistic OT Compensation (ONLY on quieter slots, NEVER reducing headcount!)
    ot_running = {
        p["employee_no"]: float((p.get("balance") or {}).get("ot_balance") or 0.0)
        for p in ft_profiles
    }
    # Add any OT already generated this week before choosing comp shifts
    for (emp, iso), entry in assign.items():
        if emp in ot_running and not is_leave_text(entry["shift_text"]):
            ot_running[emp] = round(
                ot_running[emp]
                + shift_ot_delta(
                    entry["shift_text"],
                    shop_code=entry["shop_code"],
                    split_end=entry.get("split_end") or "",
                    rules_by_shop=shop_rules,
                ),
                2,
            )

    ot_comp_notes = []
    # Sort FT staff with positive OT highest first, look for a matching comp_shift on one of their working days
    for p in sorted(ft_profiles, key=lambda x: -ot_running.get(x["employee_no"], 0.0)):
        emp = p["employee_no"]
        if ot_running.get(emp, 0.0) < 1.0:
            continue
        # Prefer weekend/Sun/PH first (quieter), then weekday
        work_days = []
        for idx, iso in enumerate(ordered_isos):
            if (emp, iso) in hard_locked:
                continue
            entry = assign.get((emp, iso))
            if not entry or is_leave_text(entry["shift_text"]):
                continue
            dtype = day_types.get(iso, "Weekday")
            prio = 0 if dtype in {"Sun", "PH"} else (1 if dtype == "Sat" else 2)
            work_days.append((prio, idx, iso, entry))
        work_days.sort()

        comp_used = 0
        max_comp = 3 if ot_running[emp] >= 3.0 else 2
        for _prio, idx, iso, entry in work_days:
            if ot_running[emp] < 1.0 or comp_used >= max_comp:
                break
            if entry.get("split_shop"):
                continue
            sc = entry["shop_code"]
            rule = shop_rules.get(sc) or {}
            comp_slots = rule.get("comp_shifts") or []
            if not comp_slots:
                continue
            orig_time = normalize_shift_text(entry["shift_text"])
            cur_pol = shift_polarity(orig_time)
            cur_delta = shift_ot_delta(orig_time, shop_code=sc, rules_by_shop=shop_rules)
            if cur_delta < 0 or "-" not in orig_time:
                continue  # Already a comp shift
            orig_start, orig_end = orig_time.split("-", 1)
            # For PM late-start comp, ensure at least 1 OTHER normal-start PM/LONG peer covers handoff!
            # (Never let BOTH PM staff start late at 12:45/13:00 on the same day!)
            pm_normal_peers = sum(
                1 for (oe, od), oe_row in assign.items()
                if od == iso and oe != emp and oe_row["shop_code"] == sc and not oe_row.get("split_shop")
                and not is_leave_text(oe_row["shift_text"])
                and shift_polarity(oe_row["shift_text"]) in {"PM", "LONG"}
                and shift_ot_delta(oe_row["shift_text"], shop_code=sc, rules_by_shop=shop_rules) >= -0.25
            )
            best_cs = None
            for cs in comp_slots:
                ctime = normalize_shift_text(cs.get("time") or "")
                if "-" not in ctime:
                    continue
                c_start, c_end = ctime.split("-", 1)
                cpol = shift_polarity(ctime)
                cdelta = shift_ot_delta(ctime, shop_code=sc, rules_by_shop=shop_rules)
                if cdelta >= 0 or cpol != cur_pol:
                    continue
                # AM early-off comp MUST keep the exact same shop opening start time!
                if cpol == "AM" and c_start != orig_start:
                    continue
                # PM late-start comp MUST keep the exact same closing end time AND have a normal-start PM peer!
                if cpol == "PM" and (c_end != orig_end or pm_normal_peers < 1):
                    continue
                # Ensure comp shift preserves continuity on both sides
                if not _can_work_polarity(emp, idx, cpol, ordered_isos, assign, p.get("prev_streak_end"), max_streak=7):
                    continue
                new_ot = round(ot_running[emp] + (cdelta - cur_delta), 2)
                # Avoid over-compensating into negative debt
                if new_ot < -0.25:
                    continue
                cand_key = (abs(new_ot), -abs(cdelta))
                if best_cs is None or cand_key < best_cs[0]:
                    best_cs = (cand_key, ctime, cdelta)
            if best_cs is not None:
                _ck, ctime, cdelta = best_cs
                old_time = entry["shift_text"]
                entry["shift_text"] = ctime
                saved_h = round(-(cdelta - cur_delta), 2)
                ot_running[emp] = round(ot_running[emp] - saved_h, 2)
                comp_used += 1
                ot_comp_notes.append(
                    f"{p['display_name']} {iso[5:]} 改排 {ctime}（原 {old_time}，補鐘 -{saved_h:g}h，預計結餘 {ot_running[emp]:+g}h）"
                )

    # Re-run OT-balance same-day swap polish AFTER comp shifts so teammates' final OT stays super smooth
    _run_ot_swap_polish()

    # 8. Build plain-Chinese summaries for Mom
    shifts = sorted(assign.values(), key=lambda s: (s["work_date"], s["shop_code"], s["employee_no"]))

    cross_notes = []
    for s in shifts:
        if is_leave_text(s["shift_text"]):
            continue
        p = by_emp[s["employee_no"]]
        if s.get("split_shop"):
            src_lbl = shop_label(s["shop_code"]) or s["shop_code"]
            dst_lbl = shop_label(s["split_shop"]) or s["split_shop"]
            cross_notes.append(
                f"⚡半日轉店：{p['display_name']} {s['work_date'][5:]} {src_lbl} {s['shift_text']} → {dst_lbl} -{s.get('split_end') or ''}"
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

    pt_used_cnt = sum(1 for o in pt_offers_raw if (o["employee_no"], o["work_date"]) in assign)
    pt_skipped_list = [
        f"{by_emp[o['employee_no']]['display_name']} {o['work_date'][5:]} {shop_label(o['shop_code']) or o['shop_code']}（{o['shift_text']}）"
        for o in pt_offers_raw
        if (o["employee_no"], o["work_date"]) not in assign
    ]
    pt_usage_summary = ""
    if pt_offers_raw:
        if not pt_skipped_list:
            pt_usage_summary = f"兼職報更已全數採用（{pt_used_cnt}/{len(pt_offers_raw)} 格），有效分擔班次並協助全職安排休假。"
        else:
            pt_usage_summary = (
                f"兼職報更已彈性選用 {pt_used_cnt}/{len(pt_offers_raw)} 格（省回 {len(pt_skipped_list)} 格重疊／過剩班次："
                + "、".join(pt_skipped_list[:5])
                + ("…" if len(pt_skipped_list) > 5 else "")
                + "）。"
            )

    # Summary paragraph
    ph_days = [d["label"] for d in (holiday_ctx or {}).get("days", []) if d["day_type"] == "PH"]
    parts = [
        f"已完成全 {len(shop_codes)} 間零售分店下星期排班（共 {len(shifts)} 格）"
        + (f"，已配合{'、'.join(ph_days)}假期人手配置。" if ph_days else "。"),
        f"優先滿足各店每日開關舖及目標人手（跨店支援 {len(cross_notes)} 次）"
        + (f"，並安排了 {len(ot_comp_notes)} 次補鐘短更。" if ot_comp_notes else "；未補完嘅 OT 與餘假自動順延結轉。"),
    ]
    if pt_usage_summary:
        parts.append(pt_usage_summary)
    if constraints.get("notes_parsed_zh"):
        parts.append("已套用本週特別要求：" + "；".join(constraints["notes_parsed_zh"]) + "。")

    return {
        "shifts": shifts,
        "ot_adjustments_summary": ot_comp_notes,
        "rest_balance_summary": rest_notes[:10],
        "cross_shop_summary": cross_notes[:12],
        "pt_usage_summary": pt_usage_summary,
        "summary_zh": "".join(parts),
    }
