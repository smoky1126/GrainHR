"""Day-by-day 5-shop manpower fill passes (Passes A through F) for the retail roster solver."""

from payroll.roster.solver_helpers import (
    _can_work_polarity,
    _ft_time_for_slot,
    _min_for_day,
    _newcomer_polarity_allowed,
    _required_pm_for_day,
    _slot_polarity,
    _slots_for_day,
    _streak_state_before,
    _travel_polarity_allowed,
)
from payroll.roster.store import (
    is_leave_text,
    normalize_shift_text,
    shift_ot_delta,
    shift_polarity,
)


def _mins_of(hhmm):
    h, m = hhmm.split(":", 1)
    return int(h) * 60 + int(m)


def _fmt_mins(total_m):
    total_m = total_m % (24 * 60)
    return f"{total_m // 60:02d}:{total_m % 60:02d}"


def _shop_pm_count(ctx, iso, sc_code):
    cnt = 0
    for (_e, _d), _r in ctx.assign.items():
        if _d != iso or is_leave_text(_r["shift_text"]):
            continue
        if _r["shop_code"] == sc_code and not _r.get("split_shop"):
            if shift_polarity(_r["shift_text"], "") in {"PM", "LONG"}:
                cnt += 1
        elif _r.get("split_shop") == sc_code:
            if shift_polarity(_r["shift_text"], _r.get("split_end") or "") in {"PM", "LONG"}:
                cnt += 1
    return cnt


def _eligible_ft(
    ctx,
    idx,
    iso,
    dtype,
    shop_open_slots,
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
    for p in ctx.ft_profiles:
        emp = p["employee_no"]
        if (emp, iso) in ctx.departed_cells:
            continue
        existing = ctx.assign.get((emp, iso))
        if existing:
            if not allow_recall_rest:
                continue
            if (emp, iso) in ctx.hard_locked or not is_leave_text(existing["shift_text"]):
                continue
        emp_home = ctx.home_on(emp, iso)
        if not allow_cross and emp_home != sc:
            continue
        if allow_cross and emp_home == sc:
            continue
        if allow_cross and require_travel_history and sc not in (p.get("cross_shop_history") or []) and sc != p.get("home_shop"):
            continue
        if not _newcomer_polarity_allowed(p, slot_pol):
            continue
        if allow_cross and require_travel_history and sc != p.get("home_shop") and not _travel_polarity_allowed(p, sc, slot_pol):
            continue
        # Never borrow a staff member out of a home shop that is itself below min_target today
        if allow_cross:
            h_sc = emp_home
            if h_sc in ctx.shop_rules:
                h_min = max(1, _min_for_day(ctx.shop_rules[h_sc], dtype) + ctx.extra_need.get((h_sc, iso), 0))
                h_cur = sum(
                    1 for (_e, _d), _r in ctx.assign.items()
                    if _d == iso and not is_leave_text(_r["shift_text"]) and _r["shop_code"] == h_sc
                )
                if h_cur < h_min:
                    continue
        if not _can_work_polarity(emp, idx, slot_pol, ctx.ordered_isos, ctx.assign, p.get("prev_streak_end"), max_streak=max_streak):
            continue

        # Score candidate (lower = better fit)
        score = 0.0
        before_days, before_pol = _streak_state_before(emp, idx, ctx.ordered_isos, ctx.assign, p.get("prev_streak_end"))
        eff_target = before_pol if (before_days > 0 and before_pol in {"AM", "PM"}) else ctx.target_pol.get(emp, "AM")
        if slot_pol in {"AM", "PM"} and eff_target != slot_pol:
            score += 12.0 if (before_days > 0 and before_pol == "AM" and slot_pol == "PM") else 4.0
        if allow_recall_rest:
            score += before_days * 3.0
        if allow_cross:
            if sc in (p.get("cross_shop_history") or []):
                pat = (p.get("cross_shop_patterns") or {}).get(sc) or {}
                freq = int(pat.get("recent_count") or 0)
                score -= 2.5 + min(freq, 15) * 0.25
                if int(pat.get("split_count") or 0) > int(pat.get("full_count") or 0):
                    score += 1.5
            home_still_needs = len(shop_open_slots.get(p["home_shop"], []))
            score += home_still_needs * 4.0
            home_ft_size = sum(1 for x in ctx.ft_profiles if x["home_shop"] == p["home_shop"])
            score -= home_ft_size * 0.8
            if ctx.avoid_partners_at(emp, p["home_shop"], iso, slot_pol):
                score -= 2.5
        for _pid, _p_pol in ctx.avoid_partners_at(emp, sc, iso, slot_pol):
            score += 8.0
        score += ctx.ft_work_count[emp] * 0.4
        rem = float((p.get("balance") or {}).get("rest_remaining") or 0.0)
        score += rem * 0.15
        pw_tier = int(p.get("prev_week_fairness_tier") or 0)
        pw_offs = int(p.get("prev_week_off_days") or 0)
        if not allow_recall_rest and not allow_cross:
            score -= pw_tier * 0.75 + min(pw_offs, 4) * 0.2
            if p.get("is_recent_newcomer"):
                score -= 4.0
        if slot_time:
            sl_ot = shift_ot_delta(slot_time, shop_code=sc, rules_by_shop=ctx.shop_rules)
            cur_ot = ctx.refresh_ot_live(emp)
            if sl_ot > 0.25:
                score += cur_ot * 1.1
            elif sl_ot < -0.25:
                score -= max(0.0, cur_ot) * 1.1
                if cur_ot < -0.5:
                    score += abs(cur_ot) * 0.8
        prev_day_iso = ctx.ordered_isos[idx - 1] if idx > 0 else ""
        is_ml = (p.get("balance") or {}).get("scheme") == "rent"
        is_newcomer = bool(p.get("is_recent_newcomer"))
        if (
            not allow_recall_rest
            and not is_ml
            and not is_newcomer
            and prev_day_iso
            and prev_day_iso in ctx.planned_rest[emp]
            and len(ctx.planned_rest[emp]) == 1
            and (rem - len(ctx.planned_rest[emp])) >= 1.0
        ):
            score += 3.0 if pw_tier == 0 else (2.2 if pw_tier == 1 else 1.2)
        if not allow_cross and (p.get("cross_shop_history") or []):
            score += 0.8
        cands.append((score, emp))
    cands.sort()
    return cands


def _run_pass_e_surplus(ctx, idx, iso, dtype):
    """Pass E (Priority 3 — Surplus FT staff): allocate surplus rest days, holiday-cover swaps, or home shifts."""
    assign = ctx.assign
    by_emp = ctx.by_emp
    shop_rules = ctx.shop_rules
    ordered_isos = ctx.ordered_isos
    planned_rest = ctx.planned_rest
    hard_locked = ctx.hard_locked
    constraints = ctx.constraints

    unassigned_ft = [
        p for p in ctx.ft_profiles
        if (p["employee_no"], iso) not in assign and (p["employee_no"], iso) not in ctx.departed_cells
    ]
    prev_iso = ordered_isos[idx - 1] if idx > 0 else ""
    for p in sorted(
        unassigned_ft,
        key=lambda x: (
            0 if x["employee_no"] in set(constraints.get("prefer_extra_off") or []) else 1,
            1 if (x.get("balance") or {}).get("scheme") == "rent" else 0,
            1 if x.get("leave_date") else 0,
            len(planned_rest[x["employee_no"]]),
            int(x.get("prev_week_fairness_tier") or 0),
            int(x.get("prev_week_off_days") or 0),
            0 if (prev_iso and prev_iso in planned_rest[x["employee_no"]]) else 1,
            -float((x.get("balance") or {}).get("rest_remaining") or 0.0),
        ),
    ):
        emp = p["employee_no"]
        home = ctx.home_on(emp, iso)
        bal = p.get("balance") or {}
        rem = float(bal.get("rest_remaining") or 0.0)
        is_mainland = bal.get("scheme") == "rent"
        already_rest = len(planned_rest[emp])
        rem_after = rem - already_rest
        is_newcomer = bool(p.get("is_recent_newcomer"))
        my_fair_key = (int(p.get("prev_week_fairness_tier") or 0), int(p.get("prev_week_off_days") or 0))
        if is_newcomer:
            allow_extra_off = (already_rest == 0)
        elif is_mainland:
            allow_extra_off = (already_rest == 0) or (already_rest == 1 and rem_after >= 2.0)
        else:
            allow_extra_off = (already_rest == 0) or (already_rest == 1 and rem_after >= 1.0)
        if emp in set(constraints.get("prefer_extra_off") or []) and already_rest < 3:
            allow_extra_off = True

        # Fairness + Consecutive-Rest yield check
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
                ctx.put(emp, iso, home, t_shift)
                ctx.ft_work_count[emp] += 1
                ctx.put(t_emp, iso, by_emp[t_emp]["home_shop"], "休假")
                planned_rest[t_emp].add(iso)
                ctx.ft_work_count[t_emp] = max(0, ctx.ft_work_count[t_emp] - 1)
                continue

        if allow_extra_off:
            ctx.put(emp, iso, home, "休假")
            planned_rest[emp].add(iso)
            continue

        # Surplus holiday-cover swap (HOME SHOP FIRST — only cross-shop if necessary)
        subbed_for_holiday = False
        best_swap = None
        # Step 1: Same-shop swap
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

        # Step 2: Cross-shop holiday-cover swap
        home_min_today = max(1, _min_for_day(shop_rules.get(home, {}), dtype) + ctx.extra_need.get((home, iso), 0))
        home_cur_today = sum(
            1 for (_oe, _od), _oe_r in assign.items()
            if _od == iso and not is_leave_text(_oe_r["shift_text"])
            and (_oe_r["shop_code"] == home or _oe_r.get("split_shop") == home)
        )
        home_is_full = home_cur_today >= home_min_today

        def _has_reverse_visitor_today(from_sc, to_sc, *, exclude_emp=None):
            if not from_sc or not to_sc or from_sc == to_sc:
                return False
            for (oe, od), orow in assign.items():
                if od != iso or oe == exclude_emp or is_leave_text(orow.get("shift_text") or ""):
                    continue
                if ctx.home_on(oe, iso) == to_sc and (orow.get("shop_code") == from_sc or orow.get("split_shop") == from_sc):
                    return True
            return False

        def _cross_holiday_target_score(traveler_p, target_sc, t_emp, t_entry, *, allow_second_rest):
            if _has_reverse_visitor_today(ctx.home_on(traveler_p.get("employee_no"), iso), target_sc, exclude_emp=traveler_p.get("employee_no")):
                return None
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
            target_bridge = None
            if (
                not _newcomer_polarity_allowed(traveler_p, t_pol)
                or not _travel_polarity_allowed(traveler_p, target_sc, t_pol)
                or not _can_work_polarity(tr_id, idx, t_pol, ordered_isos, assign, traveler_p.get("prev_streak_end"), max_streak=6)
            ):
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
                ctx.put(tb_emp, iso, target_sc, t_shift)
                ctx.put(emp, iso, target_sc, tb_shift)
            else:
                ctx.put(emp, iso, target_sc, t_shift)
            ctx.ft_work_count[emp] += 1
            ctx.put(t_emp, iso, by_emp[t_emp]["home_shop"], "休假")
            planned_rest[t_emp].add(iso)
            ctx.ft_work_count[t_emp] = max(0, ctx.ft_work_count[t_emp] - 1)
            subbed_for_holiday = True
        if subbed_for_holiday:
            continue

        # Step 2b (2-Step Home-to-Traveler Swap when home is ALREADY full & `emp` is a non-traveler)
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
                    ctx.put(m_emp, iso, home, tr_shift)
                    ctx.put(emp, iso, home, m_shift)
                else:
                    ctx.put(emp, iso, home, tr_shift)
                ctx.ft_work_count[emp] += 1
                if t_bridge is not None:
                    tb_emp, tb_shift = t_bridge
                    ctx.put(tb_emp, iso, target_sc, t_shift)
                    ctx.put(tr_emp, iso, target_sc, tb_shift)
                else:
                    ctx.put(tr_emp, iso, target_sc, t_shift)
                ctx.put(t_emp, iso, by_emp[t_emp]["home_shop"], "休假")
                planned_rest[t_emp].add(iso)
                ctx.ft_work_count[t_emp] = max(0, ctx.ft_work_count[t_emp] - 1)
                continue

        # Step 2c (Redundancy Overflow Rebalance)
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
                w_pol = ctx.target_pol.get(tr_id, "PM")
                for sl in sorted(cand_sl, key=lambda s: 0 if _slot_polarity(s) == w_pol else 1):
                    spol = _slot_polarity(sl)
                    if not _newcomer_polarity_allowed(traveler_p, spol) or not _travel_polarity_allowed(traveler_p, target_sc, spol):
                        continue
                    ft_t = _ft_time_for_slot(t_rule, dtype, sl)
                    if _can_work_polarity(tr_id, idx, spol, ordered_isos, assign, traveler_p.get("prev_streak_end"), max_streak=6):
                        return ft_t
                return ""

            rebalanced = False
            if travel_targets:
                best_re = None
                for target_sc in travel_targets:
                    if target_sc not in shop_rules or target_sc == home:
                        continue
                    if _has_reverse_visitor_today(home, target_sc, exclude_emp=emp):
                        continue
                    t_min = max(1, _min_for_day(shop_rules[target_sc], dtype) + ctx.extra_need.get((target_sc, iso), 0))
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
                    ctx.put(emp, iso, best_re[1], best_re[2])
                    ctx.ft_work_count[emp] += 1
                    rebalanced = True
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
                        if _has_reverse_visitor_today(home, target_sc, exclude_emp=tr_emp):
                            continue
                        t_min = max(1, _min_for_day(shop_rules[target_sc], dtype) + ctx.extra_need.get((target_sc, iso), 0))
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
                    ctx.put(emp, iso, home, tr_shift)
                    ctx.ft_work_count[emp] += 1
                    ctx.put(tr_emp, iso, target_sc, ft_t)
                    rebalanced = True
            if rebalanced:
                continue

        # Fallback: assign a helpful shift at home shop (never stacking a 2nd AM onto a 1-AM shop)
        home_slots = _slots_for_day(shop_rules.get(home, {}), dtype)
        max_am_home = max(1, sum(1 for sl in home_slots if _slot_polarity(sl) == "AM"))
        cur_am_home = sum(
            1 for (_oe, _od), _oe_r in assign.items()
            if _od == iso and _oe_r["shop_code"] == home and not is_leave_text(_oe_r["shift_text"])
            and shift_polarity(_oe_r["shift_text"], "" if _oe_r.get("split_shop") else (_oe_r.get("split_end") or "")) == "AM"
        )
        want_pol = ctx.target_pol.get(emp, "AM")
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
            ctx.put(emp, iso, home, picked_time)
            ctx.ft_work_count[emp] += 1
        else:
            ctx.put(emp, iso, home, "休假")
            planned_rest[emp].add(iso)


def _run_pass_f_open_close(ctx, idx, iso, dtype, shop_open_slots):
    """Pass F (Open/Close Emergency Guarantee): Ensure EVERY shop has >=1 AM opener AND >=req_pm PM closers."""
    assign = ctx.assign
    by_emp = ctx.by_emp
    shop_rules = ctx.shop_rules
    ordered_isos = ctx.ordered_isos
    planned_rest = ctx.planned_rest
    hard_locked = ctx.hard_locked

    for sc in ctx.shop_codes:
        workers = [
            e for (oe, od), e in assign.items()
            if od == iso and not is_leave_text(e["shift_text"]) and (e["shop_code"] == sc or e.get("split_shop") == sc)
        ]
        am_cnt = sum(
            1 for e in workers
            if e["shop_code"] == sc and shift_polarity(e["shift_text"], "" if e.get("split_shop") else (e.get("split_end") or "")) in {"AM", "LONG"}
        )
        pm_cnt = _shop_pm_count(ctx, iso, sc)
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
            is_zero_emergency = (mpol == "AM" and am_cnt == 0) or (mpol == "PM" and _shop_pm_count(ctx, iso, sc) == 0)
            filled = False
            tiers_to_try = (0, 1, 2) if is_zero_emergency else (0,)
            for tier in tiers_to_try:
                if filled:
                    break
                for donor_sc in ctx.shop_codes:
                    if donor_sc == sc or filled:
                        continue
                    d_min = max(1, _min_for_day(shop_rules[donor_sc], dtype) + ctx.extra_need.get((donor_sc, iso), 0))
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
                        ctx.put(d_emp, iso, sc, target_time)
                        filled = True
                        break
            if not filled:
                # Try 1b: 2-step strict-traveler backfill swap BEFORE sending a non-traveler
                for p_tr in ctx.ft_profiles:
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
                        c for c in _eligible_ft(ctx, idx, iso, dtype, shop_open_slots, donor_sc, donor_pol, allow_cross=False, allow_recall_rest=True, max_streak=6)
                        if c[1] != tr_emp
                    ]
                    if backfill:
                        bf_emp = backfill[0][1]
                        planned_rest[bf_emp].discard(iso)
                        ctx.put(bf_emp, iso, donor_sc, saved_tr["shift_text"])
                        ctx.ft_work_count[bf_emp] += 1
                        ctx.put(tr_emp, iso, sc, target_time)
                        if not planned_rest[bf_emp] and idx <= 5:
                            bf_home = by_emp[bf_emp]["home_shop"]
                            prev_c = int((by_emp[bf_emp].get("prev_streak_end") or {}).get("consecutive_days") or 0)
                            start_rep = idx + 1 if (prev_c + idx + 1) >= 5 else min(6, idx + 2)
                            rep_iso = ctx.pick_replacement_rest_day(bf_emp, start_rep)
                            if rep_iso:
                                ctx.put(bf_emp, rep_iso, bf_home, "休假")
                                planned_rest[bf_emp].add(rep_iso)
                        filled = True
                    else:
                        assign[(tr_emp, iso)] = saved_tr
            if not filled:
                # Try 2: Recall a non-locked rest day
                cands = (
                    _eligible_ft(ctx, idx, iso, dtype, shop_open_slots, sc, mpol, allow_cross=False, allow_recall_rest=True, max_streak=6, slot_time=target_time)
                    or _eligible_ft(ctx, idx, iso, dtype, shop_open_slots, sc, mpol, allow_cross=True, require_travel_history=True, allow_recall_rest=True, max_streak=6, slot_time=target_time)
                    or _eligible_ft(ctx, idx, iso, dtype, shop_open_slots, sc, mpol, allow_cross=False, allow_recall_rest=True, max_streak=7, slot_time=target_time)
                    or _eligible_ft(ctx, idx, iso, dtype, shop_open_slots, sc, mpol, allow_cross=True, require_travel_history=True, allow_recall_rest=True, max_streak=7, slot_time=target_time)
                )
                if not cands and is_zero_emergency:
                    cands = (
                        [c for c in _eligible_ft(ctx, idx, iso, dtype, shop_open_slots, sc, mpol, allow_cross=True, require_travel_history=False, allow_recall_rest=True, max_streak=6, slot_time=target_time) if by_emp[c[1]].get("cross_shop_history")]
                        or _eligible_ft(ctx, idx, iso, dtype, shop_open_slots, sc, mpol, allow_cross=True, require_travel_history=False, allow_recall_rest=True, max_streak=6, slot_time=target_time)
                        or _eligible_ft(ctx, idx, iso, dtype, shop_open_slots, sc, mpol, allow_cross=True, require_travel_history=False, allow_recall_rest=True, max_streak=7, slot_time=target_time)
                    )
                if cands:
                    chosen = cands[0][1]
                    planned_rest[chosen].discard(iso)
                    ctx.put(chosen, iso, sc, target_time)
                    ctx.ft_work_count[chosen] += 1
                    filled = True
            if not filled and mpol == "PM":
                # Try 3 & Try 4: Full-day LONG fallback
                long_slot = next((sl for sl in day_slots if _slot_polarity(sl) == "LONG"), None)
                if long_slot:
                    long_time = normalize_shift_text(long_slot["time"])
                else:
                    am_s = next((normalize_shift_text(sl["time"]).split("-")[0] for sl in day_slots if _slot_polarity(sl) == "AM" and "-" in normalize_shift_text(sl["time"])), "08:30")
                    pm_e = normalize_shift_text(target_time).split("-")[1] if "-" in normalize_shift_text(target_time) else "21:15"
                    long_time = f"{am_s}-{pm_e}"
                long_cands = (
                    _eligible_ft(ctx, idx, iso, dtype, shop_open_slots, sc, "LONG", allow_cross=False, allow_recall_rest=True, max_streak=6, slot_time=long_time)
                    or _eligible_ft(ctx, idx, iso, dtype, shop_open_slots, sc, "LONG", allow_cross=True, require_travel_history=True, allow_recall_rest=True, max_streak=6, slot_time=long_time)
                    or _eligible_ft(ctx, idx, iso, dtype, shop_open_slots, sc, "LONG", allow_cross=False, allow_recall_rest=True, max_streak=7, slot_time=long_time)
                    or _eligible_ft(ctx, idx, iso, dtype, shop_open_slots, sc, "LONG", allow_cross=True, require_travel_history=True, allow_recall_rest=True, max_streak=7, slot_time=long_time)
                )
                if long_cands:
                    chosen = long_cands[0][1]
                    planned_rest[chosen].discard(iso)
                    ctx.put(chosen, iso, sc, long_time)
                    ctx.ft_work_count[chosen] += 1
                    filled = True
                else:
                    pm_end_t = normalize_shift_text(target_time).split("-")[1] if "-" in normalize_shift_text(target_time) else "21:15"
                    am_workers_here = [
                        e for (oe, od), e in assign.items()
                        if od == iso and e["shop_code"] == sc and not e.get("split_shop")
                        and not is_leave_text(e["shift_text"]) and (oe, iso) not in hard_locked
                        and not by_emp[oe]["is_pt"]
                        and shift_polarity(e["shift_text"], "") == "AM"
                        and "-" in normalize_shift_text(e["shift_text"])
                    ]
                    am_workers_here.sort(key=lambda e: ctx.refresh_ot_live(e["employee_no"]))
                    if am_workers_here:
                        ext = am_workers_here[0]
                        st_t = normalize_shift_text(ext["shift_text"]).split("-")[0]
                        ext["shift_text"] = f"{st_t}-{pm_end_t}"
                        ctx.refresh_ot_live(ext["employee_no"])
                        filled = True


def fill_daily_schedules(ctx):
    """Run Passes A -> B -> C -> C2 -> D -> E -> F day-by-day across all retail shops."""
    assign = ctx.assign
    by_emp = ctx.by_emp
    shop_rules = ctx.shop_rules
    ordered_isos = ctx.ordered_isos
    planned_rest = ctx.planned_rest
    hard_locked = ctx.hard_locked

    for idx, iso in enumerate(ordered_isos):
        dtype = ctx.day_types.get(iso, "Weekday")

        # Determine unfilled slots per shop today (subtracting already-assigned locked & PT workers)
        shop_open_slots = {}
        for sc in ctx.shop_codes:
            rule = shop_rules[sc]
            base_slots = _slots_for_day(rule, dtype)
            min_target = max(1, _min_for_day(rule, dtype) + ctx.extra_need.get((sc, iso), 0))

            slots = list(base_slots)
            while len(slots) < min_target:
                slots.append({"role": "pm", "time": slots[-1]["time"] if slots else "11:45-21:15"})

            already = [
                e for (emp, d), e in assign.items()
                if d == iso and not is_leave_text(e["shift_text"]) and e["shop_code"] == sc
            ]
            remaining = list(slots)
            for e in already:
                epol = shift_polarity(e["shift_text"], e.get("split_end") or "")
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

            shop_open_slots[sc] = remaining

        # Pass A: Fill mandatory slots with HOME FT staff first (tightest shops first)
        ordered_shops = sorted(ctx.shop_codes, key=lambda c: sum(1 for p in ctx.ft_profiles if p["home_shop"] == c))
        for sc in ordered_shops:
            still_open = []
            for sl in shop_open_slots[sc]:
                spol = _slot_polarity(sl)
                ft_time = _ft_time_for_slot(shop_rules[sc], dtype, sl)
                cands = _eligible_ft(ctx, idx, iso, dtype, shop_open_slots, sc, spol, allow_cross=False, slot_time=ft_time)
                if cands:
                    chosen = cands[0][1]
                    ctx.put(chosen, iso, sc, ft_time)
                    ctx.ft_work_count[chosen] += 1
                    ctx.refresh_ot_live(chosen)
                else:
                    still_open.append(sl)
            shop_open_slots[sc] = still_open

        # Pass B: Fill remaining open slots using CROSS-SHOP FT staff (recent travelers ONLY)
        for sc in ordered_shops:
            min_target = max(1, _min_for_day(shop_rules[sc], dtype) + ctx.extra_need.get((sc, iso), 0))
            req_pm = _required_pm_for_day(shop_rules[sc], dtype)
            cur_count = sum(
                1 for (emp, d), e in assign.items()
                if d == iso and not is_leave_text(e["shift_text"])
                and (e["shop_code"] == sc or e.get("split_shop") == sc)
            )
            cur_pm = _shop_pm_count(ctx, iso, sc)
            still_open = []
            for sl in shop_open_slots[sc]:
                spol = _slot_polarity(sl)
                need_pm_slot = spol in {"PM", "LONG"} and cur_pm < req_pm
                if cur_count >= min_target and not need_pm_slot:
                    still_open.append(sl)
                    continue
                ft_time = _ft_time_for_slot(shop_rules[sc], dtype, sl)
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
                        for p_sp in ctx.ft_profiles
                    )
                    if has_proven_split_avail:
                        still_open.append(sl)
                        continue
                cands = _eligible_ft(ctx, idx, iso, dtype, shop_open_slots, sc, spol, allow_cross=True, require_travel_history=True, slot_time=ft_time)
                if cands:
                    chosen = cands[0][1]
                    ctx.put(chosen, iso, sc, ft_time)
                    ctx.ft_work_count[chosen] += 1
                    ctx.refresh_ot_live(chosen)
                    cur_count += 1
                    if spol in {"PM", "LONG"}:
                        cur_pm += 1
                    continue
                swapped = False
                for p in ctx.ft_profiles:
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
                    donor_min = max(1, _min_for_day(shop_rules[donor_sc], dtype) + ctx.extra_need.get((donor_sc, iso), 0))
                    donor_cnt = sum(
                        1 for (_e, _d), _r in assign.items()
                        if _d == iso and not is_leave_text(_r["shift_text"]) and _r["shop_code"] == donor_sc
                    )
                    saved_donor_entry = assign.pop((emp, iso))
                    ok_pol = _can_work_polarity(emp, idx, spol, ordered_isos, assign, p.get("prev_streak_end"), max_streak=6)
                    if not ok_pol:
                        assign[(emp, iso)] = saved_donor_entry
                        continue
                    if donor_cnt > donor_min:
                        ctx.put(emp, iso, sc, ft_time)
                        cur_count += 1
                        if spol in {"PM", "LONG"}:
                            cur_pm += 1
                        swapped = True
                        break
                    donor_pol = shift_polarity(saved_donor_entry["shift_text"])
                    repl = [c for c in _eligible_ft(ctx, idx, iso, dtype, shop_open_slots, donor_sc, donor_pol, allow_cross=False) if c[1] != emp]
                    if not repl:
                        repl = [
                            c for c in _eligible_ft(ctx, idx, iso, dtype, shop_open_slots, donor_sc, donor_pol, allow_cross=True, require_travel_history=True)
                            if c[1] != emp and by_emp[c[1]]["home_shop"] != sc
                        ]
                    if repl:
                        rep_emp = repl[0][1]
                        ctx.put(rep_emp, iso, donor_sc, saved_donor_entry["shift_text"])
                        ctx.ft_work_count[rep_emp] += 1
                        ctx.put(emp, iso, sc, ft_time)
                        cur_count += 1
                        if spol in {"PM", "LONG"}:
                            cur_pm += 1
                        swapped = True
                        break
                    pt_repl = [
                        pt_p["employee_no"]
                        for pt_p in ctx.active_pt_profiles
                        if pt_p["home_shop"] == donor_sc
                        and (pt_p["employee_no"], iso) not in assign
                        and (pt_p["employee_no"], iso) not in ctx.pt_blocked
                        and ctx.pt_days_used[pt_p["employee_no"]] < 5
                    ]
                    if pt_repl:
                        rep_pt = pt_repl[0]
                        ctx.put(rep_pt, iso, donor_sc, saved_donor_entry["shift_text"])
                        ctx.pt_days_used[rep_pt] += 1
                        ctx.put(emp, iso, sc, ft_time)
                        cur_count += 1
                        if spol in {"PM", "LONG"}:
                            cur_pm += 1
                        swapped = True
                        break
                    assign[(emp, iso)] = saved_donor_entry
                if not swapped:
                    still_open.append(sl)
            shop_open_slots[sc] = still_open

        # Pass C: Standby reported PT offers first, then active PT staff
        for sc in ctx.shop_codes:
            still_open = []
            for sl in shop_open_slots[sc]:
                standby_list = [o for o in ctx.pt_standby.get((sc, iso), []) if (o["employee_no"], iso) not in assign]
                if standby_list:
                    spol = _slot_polarity(sl)
                    standby_list.sort(key=lambda o: (0 if shift_polarity(o["shift_text"]) == spol else 1, ctx.pt_days_used[o["employee_no"]]))
                    picked_off = standby_list[0]
                    ctx.put(picked_off["employee_no"], iso, sc, picked_off["shift_text"], note="pt-offer")
                    ctx.pt_days_used[picked_off["employee_no"]] += 1
                    continue
                pt_cands = []
                for p in ctx.active_pt_profiles:
                    emp = p["employee_no"]
                    if (emp, iso) in assign or (emp, iso) in ctx.pt_blocked:
                        continue
                    if p["home_shop"] != sc and sc not in (p.get("cross_shop_history") or []):
                        continue
                    if ctx.pt_days_used[emp] >= 5:
                        continue
                    s_score = (0 if p["home_shop"] == sc else 3) + ctx.pt_days_used[emp] * 0.5
                    pt_cands.append((s_score, emp))
                pt_cands.sort()
                if pt_cands:
                    chosen = pt_cands[0][1]
                    ctx.put(chosen, iso, sc, sl["time"])
                    ctx.pt_days_used[chosen] += 1
                else:
                    still_open.append(sl)
            shop_open_slots[sc] = still_open

        # Pass C2 (Partial-Hour / Half-Day Split-Shift Transfer)
        for sc in ctx.shop_codes:
            min_target = max(1, _min_for_day(shop_rules[sc], dtype) + ctx.extra_need.get((sc, iso), 0))
            req_pm = _required_pm_for_day(shop_rules[sc], dtype)
            cur_count = sum(
                1 for (emp, d), e in assign.items()
                if d == iso and not is_leave_text(e["shift_text"])
                and (e["shop_code"] == sc or e.get("split_shop") == sc)
            )
            cur_pm = _shop_pm_count(ctx, iso, sc)
            still_open = []
            for sl in shop_open_slots[sc]:
                spol = _slot_polarity(sl)
                need_pm_slot = spol in {"PM", "LONG"} and cur_pm < req_pm
                if spol not in {"PM", "LONG"} or (cur_count >= min_target and not need_pm_slot):
                    still_open.append(sl)
                    continue
                sl_time = normalize_shift_text(sl.get("time") or "")
                if "-" not in sl_time:
                    still_open.append(sl)
                    continue
                _t_start_s, t_end_s = sl_time.split("-", 1)
                t_end_m = _mins_of(t_end_s)
                best_split = None
                for p in ctx.ft_profiles:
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

                    # Tier 0: Proven historical split timings for (donor_sc -> sc)
                    for sp in (pat.get("typical_splits") or []):
                        if sp.get("from_shop") != donor_sc:
                            continue
                        hist_first = normalize_shift_text(sp.get("first_leg") or "")
                        hist_end = str(sp.get("split_end") or "").strip()
                        if "-" not in hist_first or not hist_end:
                            continue
                        hf_start_s, hf_end_s = hist_first.split("-", 1)
                        if shift_polarity(hist_first, "") not in {"AM", "LONG"} and other_am < 1:
                            continue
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
                            0,
                            abs(span_h - 9.5),
                            -freq,
                            -int(sp.get("count") or 0),
                            -len(donor_workers),
                        )
                        if best_split is None or score < best_split[0]:
                            best_split = (score, emp, donor_sc, hist_first, hist_end)

                    # Tier 1: Generic mid-shift split preserving emp's current start time at donor_sc
                    total_span_h = (t_end_m - d_start_m) / 60.0
                    if 7.5 <= total_span_h <= 11.0:
                        if d_start_m >= 11 * 60:
                            split_m = min(d_end_m - 240, max(d_start_m + 210, 15 * 60 + 45))
                        else:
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
                                    1,
                                    abs(total_span_h - 9.5),
                                    -freq,
                                    0,
                                    -len(donor_workers),
                                )
                                if best_split is None or score < best_split[0]:
                                    best_split = (score, emp, donor_sc, first_txt, t_end_s)

                if best_split is not None:
                    _sc_v, emp, donor_sc, first_shift, split_end = best_split
                    ctx.put(emp, iso, donor_sc, first_shift, split_shop=sc, split_end=split_end)
                    cur_count += 1
                    if spol in {"PM", "LONG"}:
                        cur_pm += 1
                else:
                    still_open.append(sl)
            shop_open_slots[sc] = still_open

        # Pass D (Priority 1 guarantee): Recall non-locked rest day if still below min_target or req_pm
        for sc in ctx.shop_codes:
            min_target = max(1, _min_for_day(shop_rules[sc], dtype) + ctx.extra_need.get((sc, iso), 0))
            req_pm = _required_pm_for_day(shop_rules[sc], dtype)
            cur_count = sum(
                1 for (emp, d), e in assign.items()
                if d == iso and not is_leave_text(e["shift_text"])
                and (e["shop_code"] == sc or e.get("split_shop") == sc)
            )
            cur_pm = _shop_pm_count(ctx, iso, sc)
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
                    _eligible_ft(ctx, idx, iso, dtype, shop_open_slots, sc, spol, allow_cross=False, allow_recall_rest=True, max_streak=6, slot_time=ft_time)
                    or _eligible_ft(ctx, idx, iso, dtype, shop_open_slots, sc, spol, allow_cross=True, require_travel_history=True, allow_recall_rest=True, max_streak=6, slot_time=ft_time)
                )
                if not cands:
                    swapped_d = False
                    for p_tr in ctx.ft_profiles:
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
                            c for c in _eligible_ft(ctx, idx, iso, dtype, shop_open_slots, donor_sc, donor_pol, allow_cross=False, allow_recall_rest=True, max_streak=6, slot_time=saved_tr["shift_text"])
                            if c[1] != tr_emp
                        ]
                        if backfill:
                            bf_emp = backfill[0][1]
                            planned_rest[bf_emp].discard(iso)
                            ctx.put(bf_emp, iso, donor_sc, saved_tr["shift_text"])
                            ctx.ft_work_count[bf_emp] += 1
                            ctx.put(tr_emp, iso, sc, ft_time)
                            cur_count += 1
                            if spol in {"PM", "LONG"}:
                                cur_pm += 1
                            if not planned_rest[bf_emp] and idx <= 5:
                                bf_home = by_emp[bf_emp]["home_shop"]
                                prev_c = int((by_emp[bf_emp].get("prev_streak_end") or {}).get("consecutive_days") or 0)
                                start_rep = idx + 1 if (prev_c + idx + 1) >= 5 else min(6, idx + 2)
                                rep_iso = ctx.pick_replacement_rest_day(bf_emp, start_rep)
                                if rep_iso:
                                    ctx.put(bf_emp, rep_iso, bf_home, "休假")
                                    planned_rest[bf_emp].add(rep_iso)
                            swapped_d = True
                            break
                        assign[(tr_emp, iso)] = saved_tr
                    if swapped_d:
                        continue
                    cands = (
                        _eligible_ft(ctx, idx, iso, dtype, shop_open_slots, sc, spol, allow_cross=False, allow_recall_rest=True, max_streak=7, slot_time=ft_time)
                        or _eligible_ft(ctx, idx, iso, dtype, shop_open_slots, sc, spol, allow_cross=True, require_travel_history=True, allow_recall_rest=True, max_streak=7, slot_time=ft_time)
                    )
                if not cands:
                    remaining_after_d.append(sl)
                    continue
                chosen = cands[0][1]
                planned_rest[chosen].discard(iso)
                ctx.put(chosen, iso, sc, ft_time)
                ctx.ft_work_count[chosen] += 1
                cur_count += 1
                if spol in {"PM", "LONG"}:
                    cur_pm += 1
                if not planned_rest[chosen] and idx <= 5:
                    c_home = by_emp[chosen]["home_shop"]
                    prev_c = int((by_emp[chosen].get("prev_streak_end") or {}).get("consecutive_days") or 0)
                    start_rep = idx + 1 if (prev_c + idx + 1) >= 5 else min(6, idx + 2)
                    rep_iso = ctx.pick_replacement_rest_day(chosen, start_rep)
                    if rep_iso:
                        ctx.put(chosen, rep_iso, c_home, "休假")
                        planned_rest[chosen].add(rep_iso)
            shop_open_slots[sc] = remaining_after_d

        # Pass E: Surplus FT staff (rest days, swaps, or home shifts)
        _run_pass_e_surplus(ctx, idx, iso, dtype)

        # Pass F: Open/Close emergency guarantee
        _run_pass_f_open_close(ctx, idx, iso, dtype, shop_open_slots)
