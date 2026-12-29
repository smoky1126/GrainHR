"""Post-week overstaffing & fair rest rebalancing passes (Steps 6a, 6a2, 6a3)."""

from payroll.roster.solver_helpers import (
    _ft_time_for_slot,
    _newcomer_polarity_allowed,
    _required_pm_for_day,
    _slot_polarity,
    _slots_for_day,
    _travel_polarity_allowed,
)
from payroll.roster.store import (
    is_leave_text,
    normalize_shift_text,
    shift_polarity,
)


def _has_reverse_visitor(ctx, from_shop, to_shop, iso, *, exclude_emp=None):
    """True if any worker whose home_shop == `to_shop` is already visiting `from_shop` on `iso`."""
    if not from_shop or not to_shop or from_shop == to_shop:
        return False
    for (e_id, e_iso), e_row in ctx.assign.items():
        if e_iso != iso or e_id == exclude_emp:
            continue
        if is_leave_text(e_row.get("shift_text") or ""):
            continue
        ep = ctx.by_emp.get(e_id)
        if not ep or ep.get("home_shop") != to_shop:
            continue
        if e_row.get("shop_code") == from_shop or e_row.get("split_shop") == from_shop:
            return True
    return False


def _try_flip_following_am_to_pm(ctx, emp, start_idx):
    """If placing `emp` on PM at `start_idx - 1` caused a PM->AM flip at `start_idx` (and possibly subsequent days),
    try swapping `emp`'s AM shift(s) with a same-shop non-locked PM teammate on each affected day.
    Returns a dict of saved cells `{(e, iso): old_row}` if successful (leaving the swaps applied), or None on failure.
    """
    assign = ctx.assign
    by_emp = ctx.by_emp
    ordered_isos = ctx.ordered_isos
    hard_locked = ctx.hard_locked
    if not ctx.has_continuity_flip(emp):
        return {}
    saved = {}
    for d_i in range(start_idx, len(ordered_isos)):
        if not ctx.has_continuity_flip(emp):
            return saved
        iso_d = ordered_isos[d_i]
        row = assign.get((emp, iso_d))
        if not row or is_leave_text(row["shift_text"]):
            break
        if (emp, iso_d) in hard_locked or row.get("split_shop"):
            break
        if shift_polarity(row["shift_text"], "") != "AM":
            continue
        sc_d = row["shop_code"]
        swapped_day = False
        for (m_emp, m_iso), m_row in list(assign.items()):
            if m_iso != iso_d or m_emp == emp or by_emp[m_emp]["is_pt"]:
                continue
            if (m_emp, iso_d) in hard_locked or is_leave_text(m_row["shift_text"]) or m_row.get("split_shop"):
                continue
            if m_row["shop_code"] != sc_d:
                continue
            m_pol = shift_polarity(m_row["shift_text"], "")
            if m_pol != "PM":
                continue
            if not _newcomer_polarity_allowed(by_emp[emp], m_pol) or not _newcomer_polarity_allowed(by_emp[m_emp], "AM"):
                continue
            if not _travel_polarity_allowed(by_emp[emp], sc_d, m_pol) or not _travel_polarity_allowed(by_emp[m_emp], sc_d, "AM"):
                continue
            old_e = dict(row)
            old_m = dict(m_row)
            row["shift_text"], m_row["shift_text"] = old_m["shift_text"], old_e["shift_text"]
            if not ctx.has_continuity_flip(m_emp):
                saved.setdefault((emp, iso_d), old_e)
                saved.setdefault((m_emp, iso_d), old_m)
                swapped_day = True
                break
            assign[(emp, iso_d)] = old_e
            assign[(m_emp, iso_d)] = old_m
        if not swapped_day:
            break
    if not ctx.has_continuity_flip(emp):
        return saved
    for k_s, v_s in saved.items():
        assign[k_s] = v_s
    return None


def rebalance_overstaffed_days(ctx):
    """Step 6a: Eliminate redundant overstaffed days via cross-shop cover, rest-day shifts, or surplus rest."""
    assign = ctx.assign
    by_emp = ctx.by_emp
    shop_rules = ctx.shop_rules
    ordered_isos = ctx.ordered_isos
    iso_to_idx = ctx.iso_to_idx
    hard_locked = ctx.hard_locked
    planned_rest = ctx.planned_rest

    for _rebal_round in range(12):
        overstaffed = []
        for sc_q in ctx.shop_codes:
            for iso_q in ordered_isos:
                w_cnt, min_q, _am_q, _pm_q, _rpm_q = ctx.day_shop_stats(sc_q, iso_q)
                if w_cnt > min_q:
                    overstaffed.append((-(w_cnt - min_q), -w_cnt, sc_q, iso_q, w_cnt, min_q))
        if not overstaffed:
            break
        overstaffed.sort()
        changed_6a = False

        for _neg_ex, _neg_w, sc_q, iso_q, w_cnt, min_q in overstaffed:
            excess = w_cnt - min_q
            dt_q = ctx.day_types.get(iso_q, "Weekday")
            q_idx = iso_to_idx[iso_q]
            removable = [
                emp_rm for (emp_rm, d_rm), _r in list(assign.items())
                if d_rm == iso_q and ctx.can_remove_worker(sc_q, iso_q, emp_rm)
            ]
            if not removable:
                continue

            # Action 1: Send a traveler (directly or via AM-handoff) to sub for a travel-shop colleague's rest day
            day_workers_q = [
                emp_w for (emp_w, d_w), e_w in list(assign.items())
                if d_w == iso_q and e_w["shop_code"] == sc_q and not e_w.get("split_shop")
                and not is_leave_text(e_w["shift_text"]) and (emp_w, iso_q) not in hard_locked
                and not by_emp[emp_w]["is_pt"]
            ]
            allow_third_now = ctx.can_grant_third_rest()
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
                    if not ctx.can_remove_worker(sc_q, iso_q, emp_rm):
                        rm_pol_h = shift_polarity(saved_rm["shift_text"], "")
                        for mate in removable:
                            if mate == emp_rm:
                                continue
                            mp = by_emp[mate]
                            if not _newcomer_polarity_allowed(mp, rm_pol_h):
                                continue
                            saved_m = dict(assign[(mate, iso_q)])
                            ctx.put(mate, iso_q, sc_q, saved_rm["shift_text"])
                            ok_hm = ctx.max_streak_for(mate) <= 6 and not ctx.has_continuity_flip(mate)
                            assign[(mate, iso_q)] = saved_m
                            if ok_hm:
                                handoff_1a = (mate, saved_rm["shift_text"])
                                break
                        if handoff_1a is None:
                            continue
                    for target_sc in cand_ts:
                        # Never create a pointless A<->B cross-swap on the same day (e.g. TKS local -> WC while WC staff is already visiting TKS)
                        if p_rm.get("home_shop") == sc_q and _has_reverse_visitor(ctx, sc_q, target_sc, iso_q, exclude_emp=emp_rm):
                            continue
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
                            t_rc = ctx.cur_rest_days_count(t_emp)
                            if t_rc >= rest_cap_tier:
                                continue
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
                            follow_swaps = None
                            if ok_direct:
                                ctx.put(emp_rm, iso_q, target_sc, saved_t["shift_text"])
                                ctx.put(t_emp, iso_q, tp["home_shop"], "休假")
                                if ctx.max_streak_for(emp_rm) > 6:
                                    ok_direct = False
                                elif ctx.has_continuity_flip(emp_rm):
                                    fs = _try_flip_following_am_to_pm(ctx, emp_rm, q_idx + 1)
                                    if fs is None:
                                        ok_direct = False
                                    else:
                                        follow_swaps = {
                                            k: dict(assign[k]) for k in fs
                                        }
                                        for k_s, v_s in fs.items():
                                            assign[k_s] = v_s
                                assign[(emp_rm, iso_q)] = saved_rm
                                assign[(t_emp, iso_q)] = saved_t
                            if not ok_direct:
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
                                    ctx.put(tb_emp, iso_q, target_sc, saved_t["shift_text"])
                                    ctx.put(emp_rm, iso_q, target_sc, saved_tb["shift_text"])
                                    ctx.put(t_emp, iso_q, tp["home_shop"], "休假")
                                    fs_b = None
                                    ok_b = (
                                        ctx.max_streak_for(emp_rm) <= 6
                                        and ctx.max_streak_for(tb_emp) <= 6 and not ctx.has_continuity_flip(tb_emp)
                                    )
                                    if ok_b and ctx.has_continuity_flip(emp_rm):
                                        fs_b = _try_flip_following_am_to_pm(ctx, emp_rm, q_idx + 1)
                                        if fs_b is None:
                                            ok_b = False
                                        else:
                                            follow_swaps = {k: dict(assign[k]) for k in fs_b}
                                            for k_s, v_s in fs_b.items():
                                                assign[k_s] = v_s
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
                                0 if p_rm.get("home_shop") == target_sc else 1,
                                t_rc,
                                adj_bonus if t_rc >= 2 else 0,
                                -(t_rem - t_rc) if t_rc >= 2 else 0.0,
                                1 if t_is_ml else 0,
                                1 if tp.get("leave_date") else 0,
                                adj_bonus,
                                int(tp.get("prev_week_fairness_tier") or 0),
                                -t_rem,
                                0 if handoff_1a is None else 1,
                                0 if bridge_tb is None else 1,
                                0 if follow_swaps is None else 1,
                            )
                            if best_1a is None or cand_key < best_1a[0]:
                                best_1a = (cand_key, emp_rm, target_sc, t_emp, saved_t["shift_text"], bridge_tb, handoff_1a, follow_swaps)
                if best_1a is not None:
                    break
            if best_1a is not None:
                _k1a, emp_rm, target_sc, t_emp, t_shift, bridge_tb, handoff_1a, follow_swaps = best_1a
                if handoff_1a is not None:
                    hm_emp, hm_shift = handoff_1a
                    ctx.put(hm_emp, iso_q, sc_q, hm_shift)
                if bridge_tb is not None:
                    tb_emp, tb_shift = bridge_tb
                    ctx.put(tb_emp, iso_q, target_sc, t_shift)
                    ctx.put(emp_rm, iso_q, target_sc, tb_shift)
                else:
                    ctx.put(emp_rm, iso_q, target_sc, t_shift)
                if follow_swaps:
                    for k_f, v_f in follow_swaps.items():
                        assign[k_f] = v_f
                ctx.put(t_emp, iso_q, by_emp[t_emp]["home_shop"], "休假")
                planned_rest[t_emp].add(iso_q)
                changed_6a = True
                break

            # Action 1b: On severe overstaffing (excess >= 2), reinforce a multi-staff travel shop
            if excess >= 2:
                for emp_rm in removable:
                    p_rm = by_emp[emp_rm]
                    t_shops = [ts for ts in (p_rm.get("cross_shop_history") or []) if ts in shop_rules and ts != sc_q]
                    if not t_shops:
                        continue
                    saved_rm = dict(assign[(emp_rm, iso_q)])
                    did_1b = False
                    for target_sc in t_shops:
                        if p_rm.get("home_shop") == sc_q and _has_reverse_visitor(ctx, sc_q, target_sc, iso_q, exclude_emp=emp_rm):
                            continue
                        tw_cnt, tmin_q, tam_q, _tpm_q, _trpm_q = ctx.day_shop_stats(target_sc, iso_q)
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
                            ctx.put(emp_rm, iso_q, target_sc, ft_t)
                            if ctx.max_streak_for(emp_rm) <= 6 and not ctx.has_continuity_flip(emp_rm):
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

            # Action 2: Shift a non-locked rest day from a leaner day `iso_o` at `sc_q` to `iso_q`
            for emp_rm in removable:
                p_rm = by_emp[emp_rm]
                saved_rm = dict(assign[(emp_rm, iso_q)])
                for iso_o in ordered_isos:
                    if iso_o == iso_q or (emp_rm, iso_o) in hard_locked:
                        continue
                    eo = assign.get((emp_rm, iso_o))
                    if not eo or not is_leave_text(eo["shift_text"]) or "休假" not in eo["shift_text"]:
                        continue
                    ow_cnt, _omin_q, oam_q, _opm_q, _orpm_q = ctx.day_shop_stats(sc_q, iso_o)
                    if ow_cnt + 1 >= w_cnt:
                        continue
                    dt_o = ctx.day_types.get(iso_o, "Weekday")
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
                        ctx.put(emp_rm, iso_o, sc_q, ft_t)
                        ctx.put(emp_rm, iso_q, p_rm["home_shop"], "休假")
                        if ctx.max_streak_for(emp_rm) <= 6 and not ctx.has_continuity_flip(emp_rm):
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

            # Action 3: Grant a surplus rest day to an eligible local veteran at `sc_q` (with AM-handoff if needed)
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
                rc_rm = ctx.cur_rest_days_count(emp_rm)
                rem_rm = float(bal_rm.get("rest_remaining") or 0.0)
                if rc_rm == 0:
                    eligible_off = True
                elif is_ml:
                    eligible_off = (rc_rm < 2 and (rem_rm - rc_rm) >= 2.0)
                elif p_rm.get("leave_date"):
                    eligible_off = (rc_rm < 2 and (rem_rm - rc_rm) >= 1.0)
                else:
                    max_rc_here = 3 if (allow_third_now or excess >= 2) else 2
                    eligible_off = (rc_rm < max_rc_here and (rem_rm - rc_rm) >= 1.0)
                if not eligible_off:
                    continue
                handoff_mate = None
                if not ctx.can_remove_worker(sc_q, iso_q, emp_rm):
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
                        ctx.put(mate, iso_q, sc_q, saved_r["shift_text"])
                        ctx.put(emp_rm, iso_q, p_rm["home_shop"], "休假")
                        ok_ho = ctx.max_streak_for(mate) <= 6 and not ctx.has_continuity_flip(mate)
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
                    0 if ctx.avoid_partners_at(emp_rm, sc_q, iso_q, cur_pol_rm) else 1,
                    1 if is_ml else 0,
                    1 if p_rm.get("leave_date") else 0,
                    rc_rm,
                    adj_b if rc_rm >= 1 else 0,
                    -(rem_rm - rc_rm) if rc_rm >= 2 else 0.0,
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
                    ctx.put(mate, iso_q, sc_q, am_shift)
                ctx.put(emp_ex, iso_q, by_emp[emp_ex]["home_shop"], "休假")
                planned_rest[emp_ex].add(iso_q)
                changed_6a = True
                break

        if not changed_6a:
            break


def rebalance_cross_shop_third_rest(ctx):
    """Step 6a2: Recall a traveler's edge 3rd rest day to grant a 1-rest colleague at a travel shop a 2nd rest."""
    assign = ctx.assign
    by_emp = ctx.by_emp
    shop_rules = ctx.shop_rules
    ordered_isos = ctx.ordered_isos
    hard_locked = ctx.hard_locked
    planned_rest = ctx.planned_rest

    for _fair_round in range(6):
        fair_moved = False
        for p_tr in ctx.ft_profiles:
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
                        t_rc = ctx.cur_rest_days_count(t_emp)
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
                        ctx.put(tr_emp, iso_r, target_sc, saved_t["shift_text"])
                        ctx.put(t_emp, iso_r, tp["home_shop"], "休假")
                        ok_fm = ctx.max_streak_for(tr_emp) <= 6 and not ctx.has_continuity_flip(tr_emp)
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
                ctx.put(tr_emp, iso_r, target_sc, t_shift)
                ctx.put(t_emp, iso_r, by_emp[t_emp]["home_shop"], "休假")
                planned_rest[tr_emp].discard(iso_r)
                planned_rest[t_emp].add(iso_r)
                fair_moved = True
                break
        if not fair_moved:
            break

    # Step 6a2-bal: High-Balance 3rd-Rest Fairness Pass!
    # If ANY non-locked staff member `don_emp` ended up with >= 3 rest days while a staying local colleague
    # `t_emp` at a reachable shop has strictly MORE unused rest balance remaining (t_rem - t_rc >= don_rem - don_rc + 2.0)
    # and < 3 rest days (e.g. TW staff with 7d/5d remaining vs JD staff with 4d), recall `don_emp`'s isolated/edge
    # 3rd rest day (so `don_emp` keeps 2 CONSECUTIVE rest days!) and route a proven traveler to cover `t_emp`'s shift
    # (preferring a day adjacent to `t_emp`'s existing rest day for consecutive rest!).
    for _bal_round in range(6):
        bal_moved = False
        donors = []
        for p_d in ctx.ft_profiles:
            d_emp = p_d["employee_no"]
            d_r_idxs = [
                i for i, d_iso in enumerate(ordered_isos)
                if (d_emp, d_iso) in assign
                and is_leave_text(assign[(d_emp, d_iso)]["shift_text"])
                and "休假" in assign[(d_emp, d_iso)]["shift_text"]
                and (d_emp, d_iso) not in hard_locked
            ]
            if len(d_r_idxs) >= 3:
                d_rem = float((p_d.get("balance") or {}).get("rest_remaining") or 0.0)
                donors.append((d_rem - len(d_r_idxs), d_emp, d_r_idxs))
        donors.sort()

        for d_rem_after, don_emp, d_r_idxs in donors:
            p_don = by_emp[don_emp]
            don_home = p_don["home_shop"]
            # Prefer recalling an isolated rest day first, then an edge rest day (keeps remaining 2 consecutive!)
            recall_order = sorted(
                d_r_idxs,
                key=lambda i_r: (
                    0 if ((i_r - 1 not in d_r_idxs) and (i_r + 1 not in d_r_idxs)) else (
                        1 if ((i_r - 1 in d_r_idxs) ^ (i_r + 1 in d_r_idxs)) else 2
                    ),
                    -i_r,
                ),
            )
            best_bm = None
            for i_r in recall_order:
                iso_r = ordered_isos[i_r]
                saved_don_r = dict(assign[(don_emp, iso_r)])
                # Either `don_emp` themselves is a traveler, OR a proven traveler `tr_emp` working at `don_home`
                # (or resting on another day? here working at `don_home` on `iso_r`!) can hand off their shift to `don_emp`!
                cand_travelers = []
                if any(ts in shop_rules and ts != don_home for ts in (p_don.get("cross_shop_history") or [])):
                    cand_travelers.append((don_emp, None))
                for (tr_e, tr_d), tr_row in list(assign.items()):
                    if tr_d != iso_r or tr_e == don_emp or by_emp[tr_e]["is_pt"]:
                        continue
                    if (tr_e, iso_r) in hard_locked or is_leave_text(tr_row["shift_text"]) or tr_row.get("split_shop"):
                        continue
                    if tr_row["shop_code"] != don_home:
                        continue
                    tr_p = by_emp[tr_e]
                    if any(ts in shop_rules and ts != don_home for ts in (tr_p.get("cross_shop_history") or [])):
                        cand_travelers.append((tr_e, dict(tr_row)))

                for tr_emp, saved_tr_home in cand_travelers:
                    p_tr = by_emp[tr_emp]
                    tr_shops = [ts for ts in (p_tr.get("cross_shop_history") or []) if ts in shop_rules and ts != don_home]
                    if saved_tr_home is not None:
                        don_pol = shift_polarity(saved_tr_home["shift_text"], "")
                        if not _newcomer_polarity_allowed(p_don, don_pol):
                            continue
                    for target_sc in tr_shops:
                        for (t_emp, t_iso), t_entry in list(assign.items()):
                            if t_iso != iso_r or t_entry["shop_code"] != target_sc or t_entry.get("split_shop"):
                                continue
                            if (t_emp, iso_r) in hard_locked or is_leave_text(t_entry["shift_text"]):
                                continue
                            tp = by_emp.get(t_emp)
                            if not tp or tp["is_pt"] or tp.get("is_recent_newcomer") or tp.get("leave_date"):
                                continue
                            t_bal = tp.get("balance") or {}
                            if t_bal.get("scheme") == "rent":
                                continue
                            t_rc = ctx.cur_rest_days_count(t_emp)
                            t_rem = float(t_bal.get("rest_remaining") or 0.0)
                            t_rem_after = t_rem - t_rc
                            if t_rc >= 3 or (t_rem_after < d_rem_after + 2.0):
                                continue
                            t_pol = shift_polarity(t_entry["shift_text"], "")
                            if not _newcomer_polarity_allowed(p_tr, t_pol) or not _travel_polarity_allowed(p_tr, target_sc, t_pol):
                                continue
                            saved_t = dict(t_entry)
                            d_adj_before = ctx.rest_adj_score(don_emp)
                            t_adj_before = ctx.rest_adj_score(t_emp)
                            if saved_tr_home is not None:
                                ctx.put(don_emp, iso_r, don_home, saved_tr_home["shift_text"])
                            ctx.put(tr_emp, iso_r, target_sc, saved_t["shift_text"])
                            ctx.put(t_emp, iso_r, tp["home_shop"], "休假")
                            fs_bm = None
                            ok_bm = (
                                ctx.max_streak_for(don_emp) <= 6
                                and (don_emp == tr_emp or not ctx.has_continuity_flip(don_emp))
                                and ctx.max_streak_for(tr_emp) <= 6
                            )
                            if ok_bm and ctx.has_continuity_flip(tr_emp):
                                fs_bm = _try_flip_following_am_to_pm(ctx, tr_emp, i_r + 1)
                                if fs_bm is None:
                                    ok_bm = False
                            d_adj_after = ctx.rest_adj_score(don_emp)
                            t_adj_after = ctx.rest_adj_score(t_emp)
                            follow_bm = {k: dict(assign[k]) for k in fs_bm} if (ok_bm and fs_bm) else None
                            if fs_bm:
                                for k_s, v_s in fs_bm.items():
                                    assign[k_s] = v_s
                            assign[(don_emp, iso_r)] = saved_don_r
                            if saved_tr_home is not None:
                                assign[(tr_emp, iso_r)] = saved_tr_home
                            assign[(t_emp, iso_r)] = saved_t
                            # Do not break the donor's consecutive rest pair unless target gains consecutive rest!
                            if ok_bm and (d_adj_after < d_adj_before) and (t_adj_after <= t_adj_before):
                                ok_bm = False
                            if ok_bm:
                                k_bm = (
                                    0 if t_adj_after > t_adj_before else 1,
                                    0 if d_adj_after >= d_adj_before else 1,
                                    -t_rem_after,
                                    t_rc,
                                    0 if saved_tr_home is None else 1,
                                    0 if follow_bm is None else 1,
                                    t_emp,
                                )
                                if best_bm is None or k_bm < best_bm[0]:
                                    best_bm = (k_bm, iso_r, don_emp, tr_emp, saved_tr_home, target_sc, t_emp, saved_t["shift_text"], follow_bm)
                if best_bm is not None:
                    break
            if best_bm is not None:
                _kbm, iso_r, don_emp, tr_emp, saved_tr_home, target_sc, t_emp, t_shift, follow_bm = best_bm
                if saved_tr_home is not None:
                    ctx.put(don_emp, iso_r, by_emp[don_emp]["home_shop"], saved_tr_home["shift_text"])
                ctx.put(tr_emp, iso_r, target_sc, t_shift)
                if follow_bm:
                    for k_f, v_f in follow_bm.items():
                        assign[k_f] = v_f
                ctx.put(t_emp, iso_r, by_emp[t_emp]["home_shop"], "休假")
                planned_rest[don_emp].discard(iso_r)
                planned_rest[t_emp].add(iso_r)
                bal_moved = True
                break
        if not bal_moved:
            break


def grant_tight_shop_double_rest(ctx):
    """Step 6a3: Grant a consecutive 2nd rest day to a 1-rest local FT at tight stores via edge 3-rest recall or proven split."""
    assign = ctx.assign
    by_emp = ctx.by_emp
    shop_rules = ctx.shop_rules
    ordered_isos = ctx.ordered_isos
    hard_locked = ctx.hard_locked
    planned_rest = ctx.planned_rest

    for _drest_r in range(6):
        granted_6a3 = False
        one_rest_cands = []
        for p_one in ctx.ft_profiles:
            e_one = p_one["employee_no"]
            if p_one.get("is_recent_newcomer") or p_one.get("leave_date"):
                continue
            b_one = p_one.get("balance") or {}
            if b_one.get("scheme") == "rent":
                continue
            rc_one = ctx.cur_rest_days_count(e_one)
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

                travelers = [
                    p_tr for p_tr in ctx.ft_profiles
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

                    # Way A: Recall an edge 3rd rest day from a donor_sc teammate
                    if _newcomer_polarity_allowed(p_tr, adj_pol) and _travel_polarity_allowed(p_tr, home_sc, adj_pol):
                        for p_don in ctx.ft_profiles:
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
                            if (i_adj - 1 in don_r_idxs) and (i_adj + 1 in don_r_idxs):
                                continue
                            if not _newcomer_polarity_allowed(p_don, donor_pol):
                                continue
                            saved_don = dict(don_row)
                            ctx.put(don_emp, iso_adj, donor_sc, saved_tr["shift_text"])
                            ctx.put(tr_emp, iso_adj, home_sc, saved_e_adj["shift_text"])
                            ctx.put(emp, iso_adj, home_sc, "休假")
                            ok_wa = (
                                ctx.max_streak_for(don_emp) <= 6 and not ctx.has_continuity_flip(don_emp)
                                and ctx.max_streak_for(tr_emp) <= 6 and not ctx.has_continuity_flip(tr_emp)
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

                    # Way B: Proven historical mid-shift split from donor_sc -> home_sc
                    if adj_pol in {"PM", "LONG"}:
                        tr_splits_so_far = sum(
                            1 for d_iso in ordered_isos
                            if (tr_emp, d_iso) in assign and assign[(tr_emp, d_iso)].get("split_shop")
                        )
                        pat_tr = (p_tr.get("cross_shop_patterns") or {}).get(home_sc) or {}
                        typ_splits = [sp for sp in (pat_tr.get("typical_splits") or []) if sp.get("from_shop") == donor_sc]
                        if tr_splits_so_far < 4 and typ_splits:
                            dt_a = ctx.day_types.get(iso_adj, "Weekday")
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
                                    ctx.put(tr_emp, iso_adj, donor_sc, h_first, split_shop=home_sc, split_end=h_end)
                                    ctx.put(emp, iso_adj, home_sc, "休假")
                                    ok_wb = ctx.max_streak_for(tr_emp) <= 6 and not ctx.has_continuity_flip(tr_emp)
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


def unwind_bidirectional_cross_swaps(ctx):
    """Safety pass: eliminate any same-day A->B + B->A bidirectional cross-swap by returning both staff home."""
    assign = ctx.assign
    by_emp = ctx.by_emp
    hard_locked = ctx.hard_locked

    for iso in ctx.ordered_isos:
        for _round in range(6):
            visitors = []
            for (emp, d_iso), row in list(assign.items()):
                if d_iso != iso or (emp, iso) in hard_locked:
                    continue
                if row.get("split_shop") or is_leave_text(row.get("shift_text") or ""):
                    continue
                p = by_emp.get(emp)
                if not p or p.get("is_pt"):
                    continue
                home = p.get("home_shop") or ""
                cur_sc = row.get("shop_code") or ""
                if home and cur_sc and home != cur_sc:
                    visitors.append((emp, home, cur_sc, row))

            unwound = False
            for i in range(len(visitors)):
                emp_a, home_a, sc_a, row_a = visitors[i]
                for j in range(i + 1, len(visitors)):
                    emp_b, home_b, sc_b, row_b = visitors[j]
                    if home_a != sc_b or home_b != sc_a:
                        continue
                    pa, pb = by_emp[emp_a], by_emp[emp_b]
                    sh_a, sh_b = row_a["shift_text"], row_b["shift_text"]
                    pol_a = shift_polarity(sh_a, "")
                    pol_b = shift_polarity(sh_b, "")
                    if not _newcomer_polarity_allowed(pa, pol_b) or not _newcomer_polarity_allowed(pb, pol_a):
                        continue
                    saved_a, saved_b = dict(row_a), dict(row_b)
                    ctx.put(emp_a, iso, home_a, sh_b)
                    ctx.put(emp_b, iso, home_b, sh_a)
                    ok = (
                        ctx.max_streak_for(emp_a) <= 6
                        and ctx.max_streak_for(emp_b) <= 6
                        and not ctx.has_continuity_flip(emp_a)
                        and not ctx.has_continuity_flip(emp_b)
                    )
                    if ok:
                        unwound = True
                        break
                    assign[(emp_a, iso)] = saved_a
                    assign[(emp_b, iso)] = saved_b
                if unwound:
                    break
            if not unwound:
                break
