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
      and required PM closers.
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

Module layout:
  - `solver.py`           — Public entry point (`solve_retail_schedule`), setup, PT offers, baseline rest
  - `solver_helpers.py`   — Pure stateless rules/scoring helpers + `SolverContext`
  - `solver_daily.py`     — Day-by-day 5-shop manpower fill (Passes A through F)
  - `solver_rebalance.py` — Post-week overstaffing & cross-shop rest fairness (Steps 6a, 6a2, 6a3)
  - `solver_polish.py`    — Consecutive-rest polish, avoid-pair separation, OT comp, summaries (Steps 6b-8)
"""

from collections import defaultdict

from payroll.roster.solver_daily import fill_daily_schedules
from payroll.roster.solver_helpers import (
    SolverContext,
    _WEEKDAY_EN,
    _min_for_day,
    _pick_weekly_polarities,
    _required_pm_for_day,
    _rest_weekday_indices,
    _slot_polarity,
    _slots_for_day,
)
from payroll.roster.solver_polish import (
    build_schedule_summaries,
    polish_consecutive_rest_and_avoid_pairs,
    polish_ot_and_comp_shifts,
)
from payroll.roster.solver_rebalance import (
    grant_tight_shop_double_rest,
    rebalance_cross_shop_third_rest,
    rebalance_overstaffed_days,
    unwind_bidirectional_cross_swaps,
)
from payroll.roster.store import (
    is_leave_text,
    normalize_shift_text,
    shift_hours,
    shift_ot_delta,
)


def _seed_locked_and_constraints(ctx, locked_cells):
    """Steps 1-2: Seed locked cells and structured constraints (force_off, force_shift, extra_headcount)."""
    by_emp = ctx.by_emp
    iso_to_idx = ctx.iso_to_idx
    shop_rules = ctx.shop_rules
    constraints = ctx.constraints

    for (emp, iso), cell in (locked_cells or {}).items():
        if emp in by_emp and iso in iso_to_idx:
            ctx.put(
                emp,
                iso,
                cell.get("shop_code") or by_emp[emp]["home_shop"],
                cell.get("shift_text") or "",
                split_shop=cell.get("split_shop") or "",
                split_end=cell.get("split_end") or "",
                note=cell.get("note") or "",
                lock=True,
            )

    for item in constraints.get("clear_cells") or []:
        emp = str(item.get("employee_no") or "").strip()
        iso = str(item.get("work_date") or "").strip()[:10]
        if emp in by_emp and iso in iso_to_idx:
            ctx.assign.pop((emp, iso), None)
            ctx.hard_locked.discard((emp, iso))
            if by_emp[emp]["is_pt"]:
                ctx.pt_blocked.add((emp, iso))

    for item in constraints.get("force_off") or []:
        emp = str(item.get("employee_no") or "").strip()
        iso = str(item.get("work_date") or "").strip()[:10]
        can_set = (emp, iso) not in ctx.hard_locked or bool(item.get("override"))
        if emp in by_emp and iso in iso_to_idx and can_set:
            if by_emp[emp]["is_pt"]:
                ctx.assign.pop((emp, iso), None)
                ctx.hard_locked.discard((emp, iso))
                ctx.pt_blocked.add((emp, iso))
            else:
                leave_txt = str(item.get("leave") or "休假").strip()
                if not is_leave_text(leave_txt):
                    leave_txt = "休假"
                ctx.put(emp, iso, by_emp[emp]["home_shop"], leave_txt, lock=True)

    for item in constraints.get("force_shift") or []:
        emp = str(item.get("employee_no") or "").strip()
        iso = str(item.get("work_date") or "").strip()[:10]
        sc = str(item.get("shop_code") or "").strip()
        stxt = normalize_shift_text(item.get("shift_text") or "")
        split_shop = str(item.get("split_shop") or "").strip()
        split_end = str(item.get("split_end") or "").strip()
        if split_shop and split_shop not in shop_rules:
            split_shop, split_end = "", ""
        can_set = (emp, iso) not in ctx.hard_locked or bool(item.get("override"))
        if emp in by_emp and iso in iso_to_idx and sc in shop_rules and shift_hours(stxt, split_end) > 0 and can_set:
            ctx.pt_blocked.discard((emp, iso))
            ctx.departed_cells.discard((emp, iso))
            ctx.put(emp, iso, sc, stxt, split_shop=split_shop, split_end=split_end, lock=True)

    for item in constraints.get("extra_headcount") or []:
        sc = str(item.get("shop_code") or "").strip()
        iso = str(item.get("work_date") or "").strip()[:10]
        try:
            delta = int(item.get("delta") or 0)
        except (TypeError, ValueError):
            delta = 0
        if sc in shop_rules and iso in iso_to_idx and delta != 0:
            ctx.extra_need[(sc, iso)] += delta


def _preassign_pt_offers(ctx):
    """Step 4: Pre-assign reported flexible PT offers and optional habitual PT auto-fill."""
    by_emp = ctx.by_emp
    iso_to_idx = ctx.iso_to_idx
    shop_rules = ctx.shop_rules
    ordered_isos = ctx.ordered_isos
    constraints = ctx.constraints
    assign = ctx.assign

    seen_offer_keys = set()
    for item in constraints.get("pt_available") or []:
        emp = str(item.get("employee_no") or "").strip()
        iso = str(item.get("work_date") or "").strip()[:10]
        sc = str(item.get("shop_code") or "").strip()
        stxt = normalize_shift_text(item.get("shift_text") or "")
        if emp in by_emp and by_emp[emp]["is_pt"] and iso in iso_to_idx and sc in shop_rules and shift_hours(stxt) > 0:
            if (emp, iso) not in ctx.hard_locked and (emp, iso) not in ctx.pt_blocked and (emp, iso) not in seen_offer_keys:
                seen_offer_keys.add((emp, iso))
                ctx.pt_offers_raw.append({"employee_no": emp, "work_date": iso, "shop_code": sc, "shift_text": stxt})

    ctx.active_pt_profiles = [
        p for p in ctx.pt_profiles
        if p.get("recent_work_days", 1) > 0
        or any((p["employee_no"], iso) in ctx.hard_locked for iso in ordered_isos)
        or any(o["employee_no"] == p["employee_no"] for o in ctx.pt_offers_raw)
    ]
    pt_exact = set(str(e).strip() for e in (constraints.get("pt_exact_schedule") or []) if str(e).strip())
    auto_fill_pt = bool(constraints.get("auto_fill_pt", False))
    for p in ctx.active_pt_profiles:
        emp = p["employee_no"]
        for iso in ordered_isos:
            if (emp, iso) in assign and not is_leave_text(assign[(emp, iso)]["shift_text"]):
                ctx.pt_days_used[emp] += 1

    # 4a. Evaluate flexible `pt_available` offers day-by-day & shop-by-shop
    offers_by_shop_day = defaultdict(list)
    for off in ctx.pt_offers_raw:
        offers_by_shop_day[(off["shop_code"], off["work_date"])].append(off)

    for (sc, iso), day_offers in sorted(offers_by_shop_day.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        dtype = ctx.day_types.get(iso, "Weekday")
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
        home_fts = [p for p in ctx.ft_profiles if p["home_shop"] == sc]
        home_locked_off = sum(
            1 for p in home_fts
            if (p["employee_no"], iso) in ctx.hard_locked and is_leave_text(assign[(p["employee_no"], iso)]["shift_text"])
        )
        home_want_rest = sum(
            1 for p in home_fts
            if float((p.get("balance") or {}).get("rest_remaining") or 0.0) >= 1.5
        )
        base_cap = max(len(pref_pt_slots), 1) + (1 if (home_locked_off > 0 or home_want_rest >= 2) else 0)
        max_pt_here = max(1, min(eff_min - 1, base_cap))
        budget = max(0, max_pt_here - already_pt)

        pref_times = {normalize_shift_text(sl["time"]) for sl in pref_pt_slots}
        ranked = sorted(
            day_offers,
            key=lambda o: (
                0 if o["shift_text"] in pref_times else 1,
                -shift_hours(o["shift_text"]),
                ctx.pt_days_used[o["employee_no"]],
                o["employee_no"],
            ),
        )
        for off in ranked:
            emp = off["employee_no"]
            if (emp, iso) in assign:
                continue
            if budget > 0:
                ctx.put(emp, iso, sc, off["shift_text"], note="pt-offer")
                ctx.pt_days_used[emp] += 1
                budget -= 1
            else:
                ctx.pt_standby[(sc, iso)].append(off)

    # 4b. Habitual PT auto-fill (only when `auto_fill_pt=True` and PT not in `pt_exact`)
    for p in ctx.active_pt_profiles:
        emp = p["employee_no"]
        home = p["home_shop"]
        if home not in shop_rules:
            continue
        if (not auto_fill_pt) or (emp in pt_exact):
            standby_dates = {o["work_date"] for o in ctx.pt_offers_raw if o["employee_no"] == emp}
            for iso in ordered_isos:
                if (emp, iso) not in assign and iso not in standby_dates:
                    ctx.pt_blocked.add((emp, iso))
            continue

        max_days = max(1, min(5, round(float(p.get("pt_avg_days_per_week") or 2.0))))
        pref_wds = p.get("pt_typical_weekdays") or ["Mon", "Tue", "Wed", "Thu", "Fri"]
        top_shift = (p.get("pt_typical_shifts") or [""])[0]

        cand_days = []
        for idx, iso in enumerate(ordered_isos):
            if (emp, iso) in assign or (emp, iso) in ctx.pt_blocked:
                continue
            wd_name = _WEEKDAY_EN[ctx.week_dates[idx].weekday()]
            if wd_name in pref_wds:
                rank = pref_wds.index(wd_name)
                cand_days.append((rank, idx, iso))
        cand_days.sort()

        for _rank, idx, iso in cand_days:
            if ctx.pt_days_used[emp] >= max_days:
                break
            dtype = ctx.day_types.get(iso, "Weekday")
            slots = _slots_for_day(shop_rules[home], dtype)
            pt_slots = [s for s in slots if s.get("prefer_pt")]
            chosen_time = ""
            if pt_slots:
                taken_times = {
                    assign[(op["employee_no"], iso)]["shift_text"]
                    for op in ctx.pt_profiles
                    if (op["employee_no"], iso) in assign and assign[(op["employee_no"], iso)]["shop_code"] == home
                }
                for ps in pt_slots:
                    if normalize_shift_text(ps["time"]) not in taken_times:
                        chosen_time = ps["time"]
                        break
            if not chosen_time and top_shift and shift_hours(top_shift) > 0:
                if pt_slots or dtype in {"Sat", "Sun", "PH"}:
                    chosen_time = top_shift
            if chosen_time:
                ctx.put(emp, iso, home, chosen_time)
                ctx.pt_days_used[emp] += 1


def _place_baseline_rest_days(ctx):
    """Step 5: Choose 1 staggered baseline rest day per FT staff so every store stays covered."""
    assign = ctx.assign
    by_emp = ctx.by_emp
    shop_rules = ctx.shop_rules
    ordered_isos = ctx.ordered_isos
    planned_rest = ctx.planned_rest
    target_pol = ctx.target_pol

    rest_count_by_shop_day = defaultdict(int)
    for (emp, iso) in ctx.hard_locked:
        if not by_emp[emp]["is_pt"] and is_leave_text(assign[(emp, iso)]["shift_text"]):
            rest_count_by_shop_day[(by_emp[emp]["home_shop"], iso)] += 1

    def _rest_priority(p):
        prev = p.get("prev_streak_end") or {}
        prev_days = int(prev.get("consecutive_days") or 0)
        prev_pol = str(prev.get("last_polarity") or "")
        need_flip_mon = bool(prev_days > 0 and prev_pol in {"AM", "PM"} and target_pol.get(p["employee_no"]) != prev_pol)
        rem = float((p.get("balance") or {}).get("rest_remaining") or 0.0)
        # Travelers covering a tight high-balance shop (e.g. JD -> TW) pick their weekday rest BEFORE
        # non-traveling teammates take all weekday rest slots, keeping the traveler free on peak days without PT!
        xshops = [s for s in (p.get("cross_shop_history") or []) if s in shop_rules and s != p.get("home_shop")]
        covers_tight_high_bal = any(
            any(
                float((x.get("balance") or {}).get("rest_remaining") or 0.0) >= 4.0
                and not x.get("leave_date")
                and (x.get("balance") or {}).get("scheme") != "rent"
                for x in ctx.ft_profiles
                if x["home_shop"] == tsc
            )
            for tsc in xshops
        )
        return (
            0 if prev_days >= 5 else 1,
            0 if covers_tight_high_bal else 1,
            -prev_days,
            0 if need_flip_mon else 1,
            -rem,
            p["employee_no"],
        )

    for p in sorted(ctx.ft_profiles, key=_rest_priority):
        emp = p["employee_no"]
        if planned_rest[emp]:
            prev = p.get("prev_streak_end") or {}
            prev_days = int(prev.get("consecutive_days") or 0)
            prev_pol = str(prev.get("last_polarity") or "")
            if prev_days > 0 and prev_pol in {"AM", "PM"} and target_pol[emp] != prev_pol:
                if (emp, ordered_isos[0]) not in assign:
                    target_pol[emp] = prev_pol
            continue

        prev = p.get("prev_streak_end") or {}
        prev_days = int(prev.get("consecutive_days") or 0)
        prev_pol = str(prev.get("last_polarity") or "")
        home = p["home_shop"]
        pref_wds = _rest_weekday_indices(p)

        max_first_rest = max(0, 6 - prev_days)
        home_ft_cnt = sum(1 for x in ctx.ft_profiles if x["home_shop"] == home)
        candidates = []
        for idx, iso in enumerate(ordered_isos):
            if (emp, iso) in assign or (emp, iso) in ctx.departed_cells:
                continue
            if idx > max_first_rest:
                continue
            dtype = ctx.day_types.get(iso, "Weekday")
            home_rule = shop_rules.get(home, {})
            home_min = max(
                _min_for_day(home_rule, dtype),
                1 + _required_pm_for_day(home_rule, dtype)
                if not any(_slot_polarity(sl) == "LONG" for sl in _slots_for_day(home_rule, dtype))
                else _min_for_day(home_rule, dtype),
            )
            pt_here = sum(
                1 for (pe, pd), pe_row in assign.items()
                if pd == iso and by_emp[pe]["is_pt"] and pe_row["shop_code"] == home and not is_leave_text(pe_row["shift_text"])
            )
            safe_rest_cap = max(0, home_ft_cnt + pt_here - home_min)
            score = 0.0
            if prev_days > 0 and prev_pol in {"AM", "PM"} and target_pol[emp] != prev_pol:
                if idx == 0:
                    score -= 10.0
                else:
                    score += 4.0
            wd = ctx.week_dates[idx].weekday()
            if wd in pref_wds:
                score -= 3.0 - (pref_wds.index(wd) * 0.5)
            cur_rest_here = rest_count_by_shop_day[(home, iso)]
            if safe_rest_cap == 0:
                peak_extra = 10.0 if dtype in {"Sat", "Sun", "PH"} else 0.0
                score += 12.0 + peak_extra + cur_rest_here * 25.0
            elif cur_rest_here >= safe_rest_cap:
                score += 25.0 * (cur_rest_here - safe_rest_cap + 1)
            else:
                score += cur_rest_here * 5.0
            if dtype in {"Sat", "Sun", "PH"} and wd not in pref_wds:
                if safe_rest_cap == 0:
                    score += 2.0
                elif cur_rest_here > 0:
                    score += 1.0
            if ctx.extra_need.get((home, iso), 0) > 0:
                score += 5.0
            my_xshops = set(p.get("cross_shop_history") or [])
            if my_xshops and safe_rest_cap >= 1:
                cotravel_off = sum(
                    1 for op in ctx.ft_profiles
                    if op["employee_no"] != emp
                    and op["home_shop"] == home
                    and (op["employee_no"], iso) in assign
                    and is_leave_text(assign[(op["employee_no"], iso)]["shift_text"])
                    and (my_xshops & set(op.get("cross_shop_history") or []))
                )
                score += cotravel_off * 3.5
            # Keep a cross-shop traveler available on days when a tight travel shop has NO PT surplus
            # (e.g. Fri/Sat at a 3-FT shop with weekday PTs) so they can sub for high-rest-balance colleagues there!
            if my_xshops:
                for tsc in my_xshops:
                    if tsc not in shop_rules or tsc == home:
                        continue
                    t_rule = shop_rules[tsc]
                    t_ft_cnt = sum(1 for x in ctx.ft_profiles if x["home_shop"] == tsc)
                    t_pt_here = sum(
                        1 for (pe, pd), pe_row in assign.items()
                        if pd == iso and by_emp[pe]["is_pt"] and pe_row["shop_code"] == tsc and not is_leave_text(pe_row["shift_text"])
                    )
                    t_min = _min_for_day(t_rule, dtype)
                    t_high_bal = any(
                        float((x.get("balance") or {}).get("rest_remaining") or 0.0) >= 4.0
                        and not x.get("leave_date")
                        and (x.get("balance") or {}).get("scheme") != "rent"
                        for x in ctx.ft_profiles
                        if x["home_shop"] == tsc
                    )
                    if t_high_bal and (t_ft_cnt + t_pt_here) <= t_min:
                        score += 6.0
            candidates.append((score, idx, iso))

        if candidates:
            candidates.sort()
            best_idx, best_iso = candidates[0][1], candidates[0][2]
            if prev_days > 0 and prev_pol in {"AM", "PM"} and best_idx > 0 and target_pol[emp] != prev_pol:
                pass
            ctx.put(emp, best_iso, home, "休假")
            planned_rest[emp].add(best_iso)
            rest_count_by_shop_day[(home, best_iso)] += 1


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

    `constraints` (optional dict parsed from weekly instructions):
    - `force_off`: [{"employee_no", "work_date", "leave"}]
    - `force_shift`: [{"employee_no", "work_date", "shop_code", "shift_text"}]
    - `extra_headcount`: [{"shop_code", "work_date", "delta"}]
    - `prefer_extra_off`: ["employee_no", ...]
    - `avoid_pairs`: [["emp_a", "emp_b"], ...]
    - `notes_parsed_zh`: [...]
    """
    ctx = SolverContext(
        week_dates=week_dates,
        staff_profiles=staff_profiles,
        shop_rules=shop_rules,
        holiday_ctx=holiday_ctx,
        constraints=constraints,
    )

    # Steps 1-2: Locked cells & structured constraints
    _seed_locked_and_constraints(ctx, locked_cells)

    # Step 3: Target weekly AM/PM polarity per FT staff & initial planned rest
    ctx.target_pol = _pick_weekly_polarities(ctx.ft_profiles, shop_rules)
    for (emp, iso), entry in ctx.assign.items():
        if not ctx.by_emp[emp]["is_pt"] and is_leave_text(entry["shift_text"]):
            ctx.planned_rest[emp].add(iso)

    # Step 4: Pre-assign reported PT offers (& optional auto-fill)
    _preassign_pt_offers(ctx)

    # Step 5: Staggered baseline 1-day rest per FT staff
    _place_baseline_rest_days(ctx)

    # Seed live work counts & OT balances before daily passes
    ctx.ft_ot_live = {
        p["employee_no"]: float((p.get("balance") or {}).get("ot_balance") or 0.0)
        for p in ctx.ft_profiles
    }
    for (emp, _iso), entry in ctx.assign.items():
        if not ctx.by_emp[emp]["is_pt"] and not is_leave_text(entry["shift_text"]):
            ctx.ft_work_count[emp] += 1
            ctx.ft_ot_live[emp] = round(
                ctx.ft_ot_live.get(emp, 0.0)
                + shift_ot_delta(
                    entry["shift_text"],
                    shop_code=entry["shop_code"],
                    split_end=entry.get("split_end") or "",
                    rules_by_shop=shop_rules,
                ),
                2,
            )

    # Step 6: Day-by-day 5-shop manpower fill (Passes A -> F)
    fill_daily_schedules(ctx)

    # Steps 6a, 6a2, 6a3: Post-week overstaffing & fair rest rebalancing
    rebalance_overstaffed_days(ctx)
    rebalance_cross_shop_third_rest(ctx)
    grant_tight_shop_double_rest(ctx)

    # Steps 6b, 6b-cross, 6b2: Consecutive double-rest polish & avoid-pair separation
    polish_consecutive_rest_and_avoid_pairs(ctx)

    # Final cleanup pass: if Step 6b freed a teammate's AM continuity or satisfied all 2nd-rest caps,
    # route any remaining 4/3 overstaffed day (e.g. Sun JD) to give the highest-balance colleague a 3rd rest day!
    rebalance_overstaffed_days(ctx)
    rebalance_cross_shop_third_rest(ctx)

    # Post-rebalance consecutive-rest & avoid-pair polish so any rest day added or transferred
    # during the final cleanup pass is also snapped into consecutive blocks.
    polish_consecutive_rest_and_avoid_pairs(ctx)
    unwind_bidirectional_cross_swaps(ctx)

    # Steps 6c & 7: OT balance swaps & opportunistic comp shifts
    ot_comp_notes = polish_ot_and_comp_shifts(ctx)

    # Step 8: Plain-Chinese summaries & final payload
    return build_schedule_summaries(ctx, ot_comp_notes)
