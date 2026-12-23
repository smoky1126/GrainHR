"""Consecutive-rest polish, avoid-pair separation, OT compensation, and summary builder (Steps 6b-8)."""

from datetime import date

from payroll.core.settings import shop_label
from payroll.roster.solver_helpers import (
    _WEEKDAY_ZH,
    _can_work_polarity,
    _ft_time_for_slot,
    _newcomer_polarity_allowed,
    _slot_polarity,
    _slots_for_day,
    _travel_polarity_allowed,
)
from payroll.roster.store import (
    is_leave_text,
    normalize_shift_text,
    shift_ot_delta,
    shift_polarity,
)


def polish_consecutive_rest_and_avoid_pairs(ctx):
    """Steps 6b, 6b-cross, and 6b2: snap scattered rest days into consecutive pairs & reduce same-shift avoid overlaps."""
    assign = ctx.assign
    by_emp = ctx.by_emp
    shop_rules = ctx.shop_rules
    ordered_isos = ctx.ordered_isos
    hard_locked = ctx.hard_locked
    ft_profiles = ctx.ft_profiles

    # Step 6b: Same-shop coworker 2-day rest/work swap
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

                        before_adj = ctx.rest_adj_score(emp_a) + ctx.rest_adj_score(emp_b)
                        before_max = max(ctx.max_streak_for(emp_a), ctx.max_streak_for(emp_b))
                        before_avoid = ctx.avoid_pair_penalty()

                        saved_a1, saved_b1 = dict(ea1), dict(eb1)
                        saved_a2, saved_b2 = dict(ea2), dict(eb2)
                        if not (
                            _can_take_swapped_shift(emp_a, saved_b1)
                            and _can_take_swapped_shift(emp_b, saved_a1)
                            and _can_take_swapped_shift(emp_a, saved_b2)
                            and _can_take_swapped_shift(emp_b, saved_a2)
                        ):
                            continue
                        ctx.put(emp_a, iso1, saved_b1["shop_code"], saved_b1["shift_text"], split_shop=saved_b1["split_shop"], split_end=saved_b1["split_end"])
                        ctx.put(emp_b, iso1, saved_a1["shop_code"], saved_a1["shift_text"], split_shop=saved_a1["split_shop"], split_end=saved_a1["split_end"])
                        ctx.put(emp_a, iso2, saved_b2["shop_code"], saved_b2["shift_text"], split_shop=saved_b2["split_shop"], split_end=saved_b2["split_end"])
                        ctx.put(emp_b, iso2, saved_a2["shop_code"], saved_a2["shift_text"], split_shop=saved_a2["split_shop"], split_end=saved_a2["split_end"])
                        after_adj = ctx.rest_adj_score(emp_a) + ctx.rest_adj_score(emp_b)
                        after_max = max(ctx.max_streak_for(emp_a), ctx.max_streak_for(emp_b))
                        after_avoid = ctx.avoid_pair_penalty()

                        better_rest = after_adj > before_adj and after_avoid <= before_avoid
                        better_avoid = after_adj >= before_adj and after_avoid < before_avoid
                        if (
                            (better_rest or better_avoid)
                            and after_max <= max(6, before_max)
                            and not ctx.has_continuity_flip(emp_a)
                            and not ctx.has_continuity_flip(emp_b)
                        ):
                            improved = True
                            break
                        assign[(emp_a, iso1)] = saved_a1
                        assign[(emp_b, iso1)] = saved_b1
                        assign[(emp_a, iso2)] = saved_a2
                        assign[(emp_b, iso2)] = saved_b2

                        # Flexible-polarity same-day assist: if swapping (d1, d2) strictly improved consecutive rest
                        # (`after_adj > before_adj`), but failed ONLY because of a PM->AM continuity flip on d1 or d2,
                        # check if exchanging shift times with a non-locked same-shop teammate on d1 or d2 resolves it!
                        if better_rest and after_max <= max(6, before_max):
                            ctx.put(emp_a, iso1, saved_b1["shop_code"], saved_b1["shift_text"], split_shop=saved_b1["split_shop"], split_end=saved_b1["split_end"])
                            ctx.put(emp_b, iso1, saved_a1["shop_code"], saved_a1["shift_text"], split_shop=saved_a1["split_shop"], split_end=saved_a1["split_end"])
                            ctx.put(emp_a, iso2, saved_b2["shop_code"], saved_b2["shift_text"], split_shop=saved_b2["split_shop"], split_end=saved_b2["split_end"])
                            ctx.put(emp_b, iso2, saved_a2["shop_code"], saved_a2["shift_text"], split_shop=saved_a2["split_shop"], split_end=saved_a2["split_end"])
                            fixed_flex = False
                            for fix_iso in (iso1, iso2):
                                if fixed_flex:
                                    break
                                w_emp = emp_a if not is_leave_text(assign[(emp_a, fix_iso)]["shift_text"]) else emp_b
                                w_row = assign[(w_emp, fix_iso)]
                                if w_row.get("split_shop"):
                                    continue
                                sc_f = w_row["shop_code"]
                                for (m_emp, m_d), m_row in list(assign.items()):
                                    if m_d != fix_iso or m_emp in {emp_a, emp_b} or by_emp[m_emp]["is_pt"]:
                                        continue
                                    if (m_emp, fix_iso) in hard_locked or is_leave_text(m_row["shift_text"]) or m_row.get("split_shop"):
                                        continue
                                    if m_row["shop_code"] != sc_f:
                                        continue
                                    if shift_polarity(m_row["shift_text"]) == shift_polarity(w_row["shift_text"]):
                                        continue
                                    if not _can_take_swapped_shift(w_emp, m_row) or not _can_take_swapped_shift(m_emp, w_row):
                                        continue
                                    saved_m = dict(m_row)
                                    saved_w = dict(w_row)
                                    w_row["shift_text"], m_row["shift_text"] = saved_m["shift_text"], saved_w["shift_text"]
                                    if (
                                        not ctx.has_continuity_flip(emp_a)
                                        and not ctx.has_continuity_flip(emp_b)
                                        and not ctx.has_continuity_flip(m_emp)
                                        and ctx.avoid_pair_penalty() <= before_avoid
                                    ):
                                        fixed_flex = True
                                        break
                                    assign[(w_emp, fix_iso)] = saved_w
                                    assign[(m_emp, fix_iso)] = saved_m
                            if fixed_flex:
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

    # Step 6b-repack: Same-shop 1-to-1 rest-block consolidation for shops with scattered weekday/weekend rests!
    # Example: if a 3-FT shop has scattered rest days [Mon:C, Tue:A, Wed:B, Thu:C] (0 consecutive pairs!),
    # test trading a single rest day (d_src, d_dst) between two same-shop colleagues (allowing same-day AM/PM
    # polarity adjustment among that shop's non-locked workers) whenever total consecutive rest pairs strictly rises!
    for _rp_round in range(6):
        repacked = False
        for sc_rp in ctx.shop_codes:
            members = [p["employee_no"] for p in ft_profiles if p["home_shop"] == sc_rp]
            if len(members) < 2:
                continue
            # Only run if at least one member in this shop has >= 2 rest days that aren't consecutive yet!
            has_scattered = any(
                ctx.cur_rest_days_count(e) >= 2 and ctx.rest_adj_score(e) < ctx.cur_rest_days_count(e) - 1
                for e in members
            )
            if not has_scattered:
                continue
            before_shop_adj = sum(ctx.rest_adj_score(e) for e in members)
            before_shop_av = ctx.avoid_pair_penalty()
            before_streaks = {e: ctx.max_streak_for(e) for e in members}
            for ia in range(len(members)):
                ea = members[ia]
                for ib in range(len(members)):
                    if ia == ib:
                        continue
                    eb = members[ib]
                    # Look for d_take (where eb rests & ea works at sc_rp, adjacent to ea's existing rest!)
                    # and d_give (where ea has an isolated rest & eb works at sc_rp) — OR just shift rest
                    # while keeping exact rest counts and exact daily shop headcounts!
                    ea_rests = [
                        i for i, iso_c in enumerate(ordered_isos)
                        if (ea, iso_c) in assign and is_leave_text(assign[(ea, iso_c)]["shift_text"])
                    ]
                    if len(ea_rests) < 2:
                        continue
                    for d_take in range(len(ordered_isos)):
                        if d_take in ea_rests:
                            continue
                        if (d_take - 1 not in ea_rests) and (d_take + 1 not in ea_rests):
                            continue
                        iso_t = ordered_isos[d_take]
                        if (ea, iso_t) in hard_locked or (eb, iso_t) in hard_locked:
                            continue
                        row_ea_t = assign.get((ea, iso_t))
                        row_eb_t = assign.get((eb, iso_t))
                        if not row_ea_t or not row_eb_t or row_ea_t.get("split_shop"):
                            continue
                        if is_leave_text(row_ea_t["shift_text"]) or not (is_leave_text(row_eb_t["shift_text"]) and "休假" in row_eb_t["shift_text"]):
                            continue
                        if row_ea_t["shop_code"] != sc_rp:
                            continue
                        for d_give in ea_rests:
                            if (d_give - 1 in ea_rests) or (d_give + 1 in ea_rests):
                                continue  # Keep already-consecutive rests intact
                            iso_g = ordered_isos[d_give]
                            if (ea, iso_g) in hard_locked or (eb, iso_g) in hard_locked:
                                continue
                            row_ea_g = assign.get((ea, iso_g))
                            row_eb_g = assign.get((eb, iso_g))
                            if not row_ea_g or not row_eb_g or row_eb_g.get("split_shop"):
                                continue
                            if not (is_leave_text(row_ea_g["shift_text"]) and "休假" in row_ea_g["shift_text"]):
                                continue
                            if is_leave_text(row_eb_g["shift_text"]) or row_eb_g["shop_code"] != sc_rp:
                                continue
                            # Snapshot ALL non-locked workers at sc_rp on swap days AND adjacent days
                            # so a PM->AM ripple on d_give+1 or d_take+1 (e.g. Tue AM opener) can also be rebalanced!
                            aff_idxs = sorted({
                                d for d in (d_take, d_give, d_take + 1, d_give + 1, d_take - 1, d_give - 1)
                                if 0 <= d < len(ordered_isos)
                            })
                            aff_isos = [ordered_isos[d] for d in aff_idxs]
                            aff_iso_set = set(aff_isos)
                            snap_cells = {
                                (oe, od): dict(er)
                                for (oe, od), er in assign.items()
                                if od in aff_iso_set and (oe in {ea, eb} or er["shop_code"] == sc_rp)
                            }
                            # Apply rest swap first
                            ctx.put(ea, iso_t, sc_rp, "休假")
                            ctx.put(eb, iso_t, sc_rp, snap_cells[(ea, iso_t)]["shift_text"])
                            ctx.put(eb, iso_g, sc_rp, "休假")
                            ctx.put(ea, iso_g, sc_rp, snap_cells[(eb, iso_g)]["shift_text"])

                            def _fix_day_polarities(target_iso):
                                """If any worker at sc_rp on target_iso has a PM->AM flip, try swapping shift times with a teammate."""
                                w_list = [
                                    (oe, assign[(oe, target_iso)])
                                    for oe in members
                                    if (oe, target_iso) in assign
                                    and not is_leave_text(assign[(oe, target_iso)]["shift_text"])
                                    and assign[(oe, target_iso)]["shop_code"] == sc_rp
                                    and not assign[(oe, target_iso)].get("split_shop")
                                    and (oe, target_iso) not in hard_locked
                                ]
                                if all(not ctx.has_continuity_flip(oe) and _newcomer_polarity_allowed(by_emp[oe], shift_polarity(er["shift_text"])) for oe, er in w_list):
                                    return True
                                if len(w_list) >= 2:
                                    for i1 in range(len(w_list)):
                                        for i2 in range(i1 + 1, len(w_list)):
                                            e1, r1 = w_list[i1]
                                            e2, r2 = w_list[i2]
                                            t1, t2 = r1["shift_text"], r2["shift_text"]
                                            if shift_polarity(t1) == shift_polarity(t2):
                                                continue
                                            r1["shift_text"], r2["shift_text"] = t2, t1
                                            if all(not ctx.has_continuity_flip(oe) and _newcomer_polarity_allowed(by_emp[oe], shift_polarity(er["shift_text"])) for oe, er in w_list):
                                                return True
                                            r1["shift_text"], r2["shift_text"] = t1, t2
                                return False

                            # Try fixing any polarity ripples across affected days (up to 2 passes)
                            ok_pol = True
                            for _fp in range(2):
                                if all(not ctx.has_continuity_flip(e) for e in members):
                                    break
                                for target_iso in aff_isos:
                                    _fix_day_polarities(target_iso)
                            ok_pol = all(
                                not ctx.has_continuity_flip(e)
                                and all(
                                    _newcomer_polarity_allowed(by_emp[e], shift_polarity(assign[(e, d_c)]["shift_text"]))
                                    for d_c in aff_isos
                                    if (e, d_c) in assign and not is_leave_text(assign[(e, d_c)]["shift_text"])
                                )
                                for e in members
                            )
                            after_shop_adj = sum(ctx.rest_adj_score(e) for e in members)
                            ok_rp = (
                                ok_pol
                                and after_shop_adj > before_shop_adj
                                and ctx.avoid_pair_penalty() <= before_shop_av
                                and all(ctx.max_streak_for(e) <= max(6, before_streaks[e]) for e in members)
                                and all(ctx.shop_day_ok(sc_rp, d_c) for d_c in aff_isos)
                            )
                            if ok_rp:
                                repacked = True
                                break
                            for k_s, v_s in snap_cells.items():
                                assign[k_s] = v_s
                        if repacked:
                            break
                    if repacked:
                        break
                if repacked:
                    break
            if repacked:
                break
        if not repacked:
            break

    # Step 6b-cross: Traveler-assisted consecutive-rest snapper
    for _cross_r in range(6):
        snapped = False
        for p_sc in ft_profiles:
            emp = p_sc["employee_no"]
            home_sc = p_sc["home_shop"]
            r_idxs = [
                i for i, d_iso in enumerate(ordered_isos)
                if (emp, d_iso) in assign and is_leave_text(assign[(emp, d_iso)]["shift_text"])
            ]
            if len(r_idxs) < 2 or ctx.rest_adj_score(emp) >= len(r_idxs) - 1:
                continue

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

                        # Case 1: tr_emp was resting on iso_adj
                        if is_leave_text(saved_tr_adj["shift_text"]) and "休假" in saved_tr_adj["shift_text"]:
                            before_total_adj = ctx.rest_adj_score(emp) + ctx.rest_adj_score(tr_emp)
                            ctx.put(emp, iso_old, home_sc, saved_tr_old["shift_text"])
                            ctx.put(emp, iso_adj, home_sc, "休假")
                            ctx.put(tr_emp, iso_old, tr_p["home_shop"], "休假")
                            ctx.put(tr_emp, iso_adj, home_sc, saved_emp_adj["shift_text"])
                            ok_c1 = (
                                ctx.rest_adj_score(emp) + ctx.rest_adj_score(tr_emp) > before_total_adj
                                and ctx.max_streak_for(emp) <= 6 and not ctx.has_continuity_flip(emp)
                                and ctx.max_streak_for(tr_emp) <= 6 and not ctx.has_continuity_flip(tr_emp)
                                and ctx.shop_day_ok(home_sc, iso_old) and ctx.shop_day_ok(home_sc, iso_adj)
                            )
                            if ok_c1:
                                snapped = True
                                break
                            assign[(emp, iso_old)] = saved_emp_old
                            assign[(emp, iso_adj)] = saved_emp_adj
                            assign[(tr_emp, iso_old)] = saved_tr_old
                            assign[(tr_emp, iso_adj)] = saved_tr_adj
                            continue

                        # Case 2: tr_emp was working at `other_sc` (!= home_sc) on `iso_adj`
                        other_sc = saved_tr_adj["shop_code"]
                        if other_sc == home_sc:
                            continue
                        other_pol = shift_polarity(saved_tr_adj["shift_text"], "")
                        other_dt_old = ctx.day_types.get(iso_old, "Weekday")
                        other_slots_old = _slots_for_day(shop_rules[other_sc], other_dt_old)
                        cand_other_t = next(
                            (_ft_time_for_slot(shop_rules[other_sc], other_dt_old, sl)
                             for sl in other_slots_old if _slot_polarity(sl) == other_pol),
                            saved_tr_adj["shift_text"],
                        )
                        ctx.put(emp, iso_old, home_sc, saved_tr_old["shift_text"])
                        ctx.put(emp, iso_adj, home_sc, "休假")
                        ctx.put(tr_emp, iso_old, other_sc, cand_other_t)
                        ctx.put(tr_emp, iso_adj, home_sc, saved_emp_adj["shift_text"])
                        ok_c2a = (
                            ctx.max_streak_for(emp) <= 6 and not ctx.has_continuity_flip(emp)
                            and ctx.max_streak_for(tr_emp) <= 6 and not ctx.has_continuity_flip(tr_emp)
                            and ctx.shop_day_ok(home_sc, iso_old) and ctx.shop_day_ok(home_sc, iso_adj)
                            and ctx.shop_day_ok(other_sc, iso_old) and ctx.shop_day_ok(other_sc, iso_adj)
                            and ctx.day_shop_stats(other_sc, iso_old)[0] <= ctx.day_shop_stats(other_sc, iso_old)[1] + 1
                        )
                        if ok_c2a:
                            snapped = True
                            break
                        assign[(emp, iso_old)] = saved_emp_old
                        assign[(emp, iso_adj)] = saved_emp_adj
                        assign[(tr_emp, iso_old)] = saved_tr_old
                        assign[(tr_emp, iso_adj)] = saved_tr_adj

                        # Case 2b: Pair with a resting teammate `m_emp` at `other_sc` on `iso_adj`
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
                            m_r_idxs = [
                                i for i, d_iso in enumerate(ordered_isos)
                                if (m_emp, d_iso) in assign and is_leave_text(assign[(m_emp, d_iso)]["shift_text"])
                            ]
                            if len(m_r_idxs) >= 3 and not ((i_adj - 1 in m_r_idxs) and (i_adj + 1 in m_r_idxs)):
                                ctx.put(emp, iso_old, home_sc, saved_tr_old["shift_text"])
                                ctx.put(emp, iso_adj, home_sc, "休假")
                                ctx.put(tr_emp, iso_adj, home_sc, saved_emp_adj["shift_text"])
                                ctx.put(m_emp, iso_adj, other_sc, saved_tr_adj["shift_text"])
                                tr_rc_now = ctx.cur_rest_days_count(tr_emp)
                                tr_bal = tr_p.get("balance") or {}
                                tr_rem = float(tr_bal.get("rest_remaining") or 0.0)
                                tr_is_ml = tr_bal.get("scheme") == "rent"
                                saved_rv = None
                                ret_vis = None
                                if tr_rc_now < 2 and not tr_p.get("is_recent_newcomer") and (tr_rem - tr_rc_now) >= (2.0 if tr_is_ml else 1.0):
                                    ctx.put(tr_emp, iso_old, tr_p["home_shop"], "休假")
                                else:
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
                                        rv_dt = ctx.day_types.get(iso_old, "Weekday")
                                        rv_slots = _slots_for_day(shop_rules[rv_home], rv_dt)
                                        rv_t = next(
                                            (_ft_time_for_slot(shop_rules[rv_home], rv_dt, sl) for sl in rv_slots if _slot_polarity(sl) == rv_pol),
                                            saved_rv["shift_text"],
                                        )
                                        ctx.put(tr_emp, iso_old, other_sc, saved_rv["shift_text"])
                                        ctx.put(rv_emp, iso_old, rv_home, rv_t)
                                        if ctx.max_streak_for(rv_emp) > 6 or ctx.has_continuity_flip(rv_emp):
                                            assign[(rv_emp, iso_old)] = saved_rv
                                            saved_rv = None
                                            ctx.put(tr_emp, iso_old, other_sc, saved_m_old["shift_text"])
                                    else:
                                        ctx.put(tr_emp, iso_old, other_sc, saved_m_old["shift_text"])
                                ok_edge = (
                                    ctx.max_streak_for(emp) <= 6 and not ctx.has_continuity_flip(emp)
                                    and ctx.max_streak_for(tr_emp) <= 6 and not ctx.has_continuity_flip(tr_emp)
                                    and ctx.max_streak_for(m_emp) <= 6 and not ctx.has_continuity_flip(m_emp)
                                    and ctx.shop_day_ok(home_sc, iso_old) and ctx.shop_day_ok(home_sc, iso_adj)
                                    and ctx.shop_day_ok(other_sc, iso_old) and ctx.shop_day_ok(other_sc, iso_adj)
                                    and ctx.day_shop_stats(other_sc, iso_old)[0] <= ctx.day_shop_stats(other_sc, iso_old)[1] + 1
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
                            before_m_adj = ctx.rest_adj_score(emp) + ctx.rest_adj_score(m_emp)
                            ctx.put(emp, iso_old, home_sc, saved_tr_old["shift_text"])
                            ctx.put(emp, iso_adj, home_sc, "休假")
                            ctx.put(tr_emp, iso_old, other_sc, saved_m_old["shift_text"])
                            ctx.put(tr_emp, iso_adj, home_sc, saved_emp_adj["shift_text"])
                            ctx.put(m_emp, iso_old, mp["home_shop"], "休假")
                            ctx.put(m_emp, iso_adj, other_sc, saved_tr_adj["shift_text"])
                            ok_c2b = (
                                ctx.rest_adj_score(emp) + ctx.rest_adj_score(m_emp) > before_m_adj
                                and ctx.max_streak_for(emp) <= 6 and not ctx.has_continuity_flip(emp)
                                and ctx.max_streak_for(tr_emp) <= 6 and not ctx.has_continuity_flip(tr_emp)
                                and ctx.max_streak_for(m_emp) <= 6 and not ctx.has_continuity_flip(m_emp)
                                and ctx.shop_day_ok(home_sc, iso_old) and ctx.shop_day_ok(home_sc, iso_adj)
                                and ctx.shop_day_ok(other_sc, iso_old) and ctx.shop_day_ok(other_sc, iso_adj)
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

    # Step 6b-split-prune: Eliminate exhausting 12h mid-shift splits (`split_shop`) that ONLY support
    # an isolated 3rd rest day (`2+1` scattered), turning it into a clean consecutive 2-day rest block
    # and saving ~2h OT on the splitting traveler.
    for p_sp in ft_profiles:
        emp = p_sp["employee_no"]
        home_sc = p_sp["home_shop"]
        r_idxs = [
            i for i, d_iso in enumerate(ordered_isos)
            if (emp, d_iso) in assign and is_leave_text(assign[(emp, d_iso)]["shift_text"])
        ]
        if len(r_idxs) < 3:
            continue
        isolated_r = [
            i for i in r_idxs
            if (emp, ordered_isos[i]) not in hard_locked
            and "休假" in assign[(emp, ordered_isos[i])]["shift_text"]
            and (i - 1 not in r_idxs) and (i + 1 not in r_idxs)
        ]
        for i_old in isolated_r:
            iso_old = ordered_isos[i_old]
            split_vis = next(
                (
                    (ve, dict(vr))
                    for (ve, vd), vr in list(assign.items())
                    if vd == iso_old and ve != emp and not by_emp[ve]["is_pt"]
                    and (ve, iso_old) not in hard_locked
                    and not is_leave_text(vr["shift_text"])
                    and vr.get("split_shop") == home_sc
                ),
                None,
            )
            if split_vis is None:
                continue
            tr_emp, saved_tr = split_vis
            tr_sc = saved_tr["shop_code"]
            saved_emp = dict(assign[(emp, iso_old)])
            dt_old = ctx.day_types.get(iso_old, "Weekday")
            home_slots = _slots_for_day(shop_rules[home_sc], dt_old)
            tr_slots = _slots_for_day(shop_rules[tr_sc], dt_old)
            emp_pm_t = next(
                (_ft_time_for_slot(shop_rules[home_sc], dt_old, sl) for sl in home_slots if _slot_polarity(sl) == "PM"),
                "",
            )
            tr_am_t = next(
                (_ft_time_for_slot(shop_rules[tr_sc], dt_old, sl) for sl in tr_slots if _slot_polarity(sl) == "AM"),
                "",
            )
            if not emp_pm_t or not tr_am_t:
                continue
            if not _newcomer_polarity_allowed(p_sp, "PM") or not _newcomer_polarity_allowed(by_emp[tr_emp], "AM"):
                continue
            ctx.put(emp, iso_old, home_sc, emp_pm_t)
            ctx.put(tr_emp, iso_old, tr_sc, tr_am_t)
            ok_prune = (
                ctx.max_streak_for(emp) <= 6 and not ctx.has_continuity_flip(emp)
                and ctx.max_streak_for(tr_emp) <= 6 and not ctx.has_continuity_flip(tr_emp)
                and ctx.shop_day_ok(home_sc, iso_old) and ctx.shop_day_ok(tr_sc, iso_old)
            )
            if ok_prune:
                ctx.planned_rest[emp].discard(iso_old)
                break
            assign[(emp, iso_old)] = saved_emp
            assign[(tr_emp, iso_old)] = saved_tr

    # Step 6b-split-swap: If a staff member STILL has a scattered rest day `i_old` covered by a
    # `split_shop == home_sc` traveler `tr_emp`, convert that 12h split into a clean full-day visit on
    # `i_adj` (adjacent to `emp`'s other rest) by recalling a 3-rest colleague `don_emp` at `tr_sc`!
    for p_ss in ft_profiles:
        emp = p_ss["employee_no"]
        home_sc = p_ss["home_shop"]
        r_idxs = [
            i for i, d_iso in enumerate(ordered_isos)
            if (emp, d_iso) in assign and is_leave_text(assign[(emp, d_iso)]["shift_text"])
        ]
        if len(r_idxs) < 2 or ctx.rest_adj_score(emp) >= len(r_idxs) - 1:
            continue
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
        moved_ss = False
        for i_old in isolated_r:
            iso_old = ordered_isos[i_old]
            split_vis = next(
                (
                    (ve, dict(vr))
                    for (ve, vd), vr in list(assign.items())
                    if vd == iso_old and ve != emp and not by_emp[ve]["is_pt"]
                    and (ve, iso_old) not in hard_locked
                    and not is_leave_text(vr["shift_text"])
                    and vr.get("split_shop") == home_sc
                ),
                None,
            )
            if split_vis is None:
                continue
            tr_emp, saved_tr_old = split_vis
            tr_sc = saved_tr_old["shop_code"]
            dt_old = ctx.day_types.get(iso_old, "Weekday")
            emp_pm_t = next(
                (_ft_time_for_slot(shop_rules[home_sc], dt_old, sl) for sl in _slots_for_day(shop_rules[home_sc], dt_old) if _slot_polarity(sl) == "PM"),
                "",
            )
            tr_am_t = next(
                (_ft_time_for_slot(shop_rules[tr_sc], dt_old, sl) for sl in _slots_for_day(shop_rules[tr_sc], dt_old) if _slot_polarity(sl) == "AM"),
                "",
            )
            if not emp_pm_t or not tr_am_t:
                continue
            if not _newcomer_polarity_allowed(p_ss, "PM") or not _newcomer_polarity_allowed(by_emp[tr_emp], "AM"):
                continue
            for i_adj in adj_work:
                iso_adj = ordered_isos[i_adj]
                if (tr_emp, iso_adj) in hard_locked:
                    continue
                tr_adj = assign.get((tr_emp, iso_adj))
                emp_adj = assign.get((emp, iso_adj))
                if not tr_adj or not emp_adj or tr_adj.get("split_shop") or is_leave_text(tr_adj["shift_text"]):
                    continue
                if tr_adj["shop_code"] != tr_sc:
                    continue
                adj_pol = shift_polarity(emp_adj["shift_text"], "")
                if not _newcomer_polarity_allowed(by_emp[tr_emp], adj_pol) or not _travel_polarity_allowed(by_emp[tr_emp], home_sc, adj_pol):
                    continue
                # Find a 3-rest colleague at `tr_sc` resting on `iso_adj` who can cover `tr_emp`
                tr_adj_pol = shift_polarity(tr_adj["shift_text"], "")
                for p_don in ft_profiles:
                    don_emp = p_don["employee_no"]
                    if don_emp in {emp, tr_emp} or p_don["home_shop"] != tr_sc:
                        continue
                    if (don_emp, iso_adj) in hard_locked or ctx.cur_rest_days_count(don_emp) < 3:
                        continue
                    don_row = assign.get((don_emp, iso_adj))
                    if not don_row or not (is_leave_text(don_row["shift_text"]) and "休假" in don_row["shift_text"]):
                        continue
                    if not _newcomer_polarity_allowed(p_don, tr_adj_pol):
                        continue
                    snap_ss = {k: dict(v) for k, v in assign.items()}
                    ctx.put(emp, iso_old, home_sc, emp_pm_t)
                    ctx.put(tr_emp, iso_old, tr_sc, tr_am_t)
                    ctx.put(emp, iso_adj, home_sc, "休假")
                    ctx.put(tr_emp, iso_adj, home_sc, emp_adj["shift_text"])
                    ctx.put(don_emp, iso_adj, tr_sc, tr_adj["shift_text"])
                    # If placing tr_emp on PM at iso_adj caused a PM->AM flip on iso_adj+1, try swapping with a teammate
                    if ctx.has_continuity_flip(tr_emp) and i_adj + 1 < len(ordered_isos):
                        iso_nx = ordered_isos[i_adj + 1]
                        r_nx = assign.get((tr_emp, iso_nx))
                        if r_nx and not is_leave_text(r_nx["shift_text"]) and not r_nx.get("split_shop") and (tr_emp, iso_nx) not in hard_locked:
                            for (me, md), mr in list(assign.items()):
                                if md != iso_nx or me == tr_emp or by_emp[me]["is_pt"]:
                                    continue
                                if (me, iso_nx) in hard_locked or is_leave_text(mr["shift_text"]) or mr.get("split_shop"):
                                    continue
                                if mr["shop_code"] != r_nx["shop_code"] or shift_polarity(mr["shift_text"]) != "PM":
                                    continue
                                if not _newcomer_polarity_allowed(by_emp[me], "AM") or not _travel_polarity_allowed(by_emp[me], mr["shop_code"], "AM"):
                                    continue
                                t_a, t_b = r_nx["shift_text"], mr["shift_text"]
                                r_nx["shift_text"], mr["shift_text"] = t_b, t_a
                                if not ctx.has_continuity_flip(tr_emp) and not ctx.has_continuity_flip(me):
                                    break
                                r_nx["shift_text"], mr["shift_text"] = t_a, t_b
                    ok_ss = (
                        ctx.max_streak_for(emp) <= 6 and not ctx.has_continuity_flip(emp)
                        and ctx.max_streak_for(tr_emp) <= 6 and not ctx.has_continuity_flip(tr_emp)
                        and ctx.max_streak_for(don_emp) <= 6 and not ctx.has_continuity_flip(don_emp)
                        and ctx.shop_day_ok(home_sc, iso_old) and ctx.shop_day_ok(home_sc, iso_adj)
                        and ctx.shop_day_ok(tr_sc, iso_old) and ctx.shop_day_ok(tr_sc, iso_adj)
                    )
                    if ok_ss:
                        ctx.planned_rest[emp].discard(iso_old)
                        ctx.planned_rest[emp].add(iso_adj)
                        ctx.planned_rest[don_emp].discard(iso_adj)
                        moved_ss = True
                        break
                    assign.clear()
                    assign.update(snap_ss)
                if moved_ss:
                    break
            if moved_ss:
                break

    # Step 6b-cross-slide: If a staff member STILL has a scattered rest day `i_old` covered by a visitor
    # `tr_emp` from `tr_home`, test sliding `tr_home`'s rest from `i_dst -> i_old` (via a `tr_home` teammate
    # `mate_tr`) so `tr_emp` covers `home_sc` on `i_dst` instead, paired with a same-shop consecutive-rest
    # repack at `home_sc` when needed!
    for _sl_round in range(4):
        slid = False
        for p_sc in ft_profiles:
            emp = p_sc["employee_no"]
            home_sc = p_sc["home_shop"]
            members_h = [p["employee_no"] for p in ft_profiles if p["home_shop"] == home_sc]
            r_idxs = [
                i for i, d_iso in enumerate(ordered_isos)
                if (emp, d_iso) in assign and is_leave_text(assign[(emp, d_iso)]["shift_text"])
            ]
            if len(r_idxs) < 2 or ctx.rest_adj_score(emp) >= len(r_idxs) - 1:
                continue
            isolated_r = [
                i for i in r_idxs
                if (emp, ordered_isos[i]) not in hard_locked
                and "休假" in assign[(emp, ordered_isos[i])]["shift_text"]
                and (i - 1 not in r_idxs) and (i + 1 not in r_idxs)
            ]
            before_h_adj = sum(ctx.rest_adj_score(e) for e in members_h)
            before_av_sl = ctx.avoid_pair_penalty()
            for i_old in isolated_r:
                iso_old = ordered_isos[i_old]
                visitors_old = [
                    (ve, dict(vr))
                    for (ve, vd), vr in list(assign.items())
                    if vd == iso_old and ve != emp and not by_emp[ve]["is_pt"]
                    and (ve, iso_old) not in hard_locked and not is_leave_text(vr["shift_text"])
                    and vr["shop_code"] == home_sc and not vr.get("split_shop")
                    and by_emp[ve]["home_shop"] != home_sc
                ]
                if not visitors_old:
                    continue
                for i_dst in range(len(ordered_isos)):
                    if i_dst == i_old or i_dst in r_idxs:
                        continue
                    iso_dst = ordered_isos[i_dst]
                    if (emp, iso_dst) in hard_locked:
                        continue
                    emp_dst_row = assign.get((emp, iso_dst))
                    if not emp_dst_row or is_leave_text(emp_dst_row["shift_text"]) or emp_dst_row["shop_code"] != home_sc or emp_dst_row.get("split_shop"):
                        continue
                    # Only try `i_dst` if adjacent to `emp`'s other rest OR adjacent to a teammate's rest at `home_sc`
                    adj_self = (i_dst - 1 in r_idxs and i_dst - 1 != i_old) or (i_dst + 1 in r_idxs and i_dst + 1 != i_old)
                    col_adj_emps = [
                        ce for ce in members_h if ce != emp and any(
                            0 <= (i_dst + off) < len(ordered_isos)
                            and (ce, ordered_isos[i_dst + off]) in assign
                            and is_leave_text(assign[(ce, ordered_isos[i_dst + off])]["shift_text"])
                            for off in (-1, 1)
                        )
                    ]
                    if not adj_self and not col_adj_emps:
                        continue

                    dst_pol = shift_polarity(emp_dst_row["shift_text"], "")
                    for tr_emp, saved_tr_old in visitors_old:
                        if (tr_emp, iso_dst) in hard_locked:
                            continue
                        tr_p = by_emp[tr_emp]
                        tr_home = tr_p["home_shop"]
                        tr_dst_row = assign.get((tr_emp, iso_dst))
                        if not tr_dst_row or is_leave_text(tr_dst_row["shift_text"]) or tr_dst_row["shop_code"] != tr_home or tr_dst_row.get("split_shop"):
                            continue
                        old_pol = shift_polarity(saved_tr_old["shift_text"], "")
                        if not _newcomer_polarity_allowed(p_sc, old_pol):
                            continue
                        if not _newcomer_polarity_allowed(tr_p, dst_pol) or not _travel_polarity_allowed(tr_p, home_sc, dst_pol):
                            continue
                        # Find a `tr_home` teammate `mate_tr` resting on `iso_dst` and working at `tr_home` on `iso_old`
                        for p_mt in ft_profiles:
                            mt_emp = p_mt["employee_no"]
                            if mt_emp in {emp, tr_emp} or p_mt["home_shop"] != tr_home:
                                continue
                            if (mt_emp, iso_dst) in hard_locked or (mt_emp, iso_old) in hard_locked:
                                continue
                            mt_dst = assign.get((mt_emp, iso_dst))
                            mt_old = assign.get((mt_emp, iso_old))
                            if not mt_dst or not mt_old or mt_old.get("split_shop"):
                                continue
                            if not (is_leave_text(mt_dst["shift_text"]) and "休假" in mt_dst["shift_text"]):
                                continue
                            if is_leave_text(mt_old["shift_text"]) or mt_old["shop_code"] != tr_home:
                                continue
                            tr_dst_pol = shift_polarity(tr_dst_row["shift_text"], "")
                            mt_old_pol = shift_polarity(mt_old["shift_text"], "")
                            if not _newcomer_polarity_allowed(p_mt, tr_dst_pol) or not _newcomer_polarity_allowed(tr_p, mt_old_pol):
                                continue
                            snap_all = {k: dict(v) for k, v in assign.items()}
                            # Slide tr_home rest (mate_tr: iso_dst -> iso_old) and tr_emp (iso_old@home_sc -> iso_dst@home_sc)
                            ctx.put(mt_emp, iso_dst, tr_home, tr_dst_row["shift_text"])
                            ctx.put(mt_emp, iso_old, tr_home, "休假")
                            ctx.put(tr_emp, iso_old, tr_home, mt_old["shift_text"])
                            ctx.put(tr_emp, iso_dst, home_sc, emp_dst_row["shift_text"])
                            ctx.put(emp, iso_old, home_sc, saved_tr_old["shift_text"])
                            ctx.put(emp, iso_dst, home_sc, "休假")

                            tr_ok = (
                                ctx.max_streak_for(tr_emp) <= 6 and not ctx.has_continuity_flip(tr_emp)
                                and ctx.max_streak_for(mt_emp) <= 6 and not ctx.has_continuity_flip(mt_emp)
                                and ctx.shop_day_ok(tr_home, iso_old) and ctx.shop_day_ok(tr_home, iso_dst)
                            )
                            if not tr_ok:
                                assign.clear()
                                assign.update(snap_all)
                                continue

                            # Check direct win OR 1-step same-shop rest trade with a `home_sc` colleague!
                            def _accept_slide():
                                return (
                                    sum(ctx.rest_adj_score(e) for e in members_h) > before_h_adj
                                    and ctx.avoid_pair_penalty() <= before_av_sl
                                    and all(ctx.max_streak_for(e) <= 6 and not ctx.has_continuity_flip(e) for e in members_h)
                                    and all(ctx.shop_day_ok(home_sc, d_c) for d_c in ordered_isos)
                                )

                            if _accept_slide():
                                slid = True
                                break

                            # Try 1-step same-shop trade between `emp` (now resting on `iso_dst`) and `col` in `col_adj_emps`
                            if not adj_self:
                                emp_other_r = [x for x in r_idxs if x != i_old]
                                for col in col_adj_emps:
                                    col_r = [
                                        ci for ci, dc in enumerate(ordered_isos)
                                        if (col, dc) in assign and is_leave_text(assign[(col, dc)]["shift_text"])
                                        and "休假" in assign[(col, dc)]["shift_text"] and (col, dc) not in hard_locked
                                    ]
                                    for d_take in col_r:
                                        if not any(abs(d_take - er) == 1 for er in emp_other_r):
                                            continue
                                        iso_tk = ordered_isos[d_take]
                                        if (emp, iso_tk) in hard_locked or (col, iso_dst) in hard_locked:
                                            continue
                                        r_emp_tk = assign.get((emp, iso_tk))
                                        r_col_ds = assign.get((col, iso_dst))
                                        if not r_emp_tk or not r_col_ds or r_emp_tk.get("split_shop") or r_col_ds.get("split_shop"):
                                            continue
                                        if is_leave_text(r_emp_tk["shift_text"]) or r_emp_tk["shop_code"] != home_sc:
                                            continue
                                        if is_leave_text(r_col_ds["shift_text"]) or r_col_ds["shop_code"] != home_sc:
                                            continue
                                        snap_mid = {k: dict(v) for k, v in assign.items()}
                                        ctx.put(emp, iso_tk, home_sc, "休假")
                                        ctx.put(col, iso_tk, home_sc, r_emp_tk["shift_text"])
                                        ctx.put(col, iso_dst, home_sc, "休假")
                                        ctx.put(emp, iso_dst, home_sc, r_col_ds["shift_text"])
                                        # Rebalance AM/PM across home_sc days (including visiting FTs!) if a PM->AM ripple appeared
                                        for _fp2 in range(3):
                                            if all(not ctx.has_continuity_flip(e) for e in members_h):
                                                break
                                            for d_fix in ordered_isos:
                                                wl = [
                                                    (oe, er)
                                                    for (oe, od), er in assign.items()
                                                    if od == d_fix and not by_emp[oe]["is_pt"]
                                                    and not is_leave_text(er["shift_text"])
                                                    and er["shop_code"] == home_sc
                                                    and not er.get("split_shop")
                                                    and (oe, d_fix) not in hard_locked
                                                ]
                                                if all(not ctx.has_continuity_flip(oe) for oe, _r in wl):
                                                    continue
                                                for j1 in range(len(wl)):
                                                    fixed_d = False
                                                    for j2 in range(j1 + 1, len(wl)):
                                                        e1, r1 = wl[j1]
                                                        e2, r2 = wl[j2]
                                                        t1, t2 = r1["shift_text"], r2["shift_text"]
                                                        p1, p2 = shift_polarity(t1), shift_polarity(t2)
                                                        if p1 == p2:
                                                            continue
                                                        if not _newcomer_polarity_allowed(by_emp[e1], p2) or not _newcomer_polarity_allowed(by_emp[e2], p1):
                                                            continue
                                                        if not _travel_polarity_allowed(by_emp[e1], home_sc, p2) or not _travel_polarity_allowed(by_emp[e2], home_sc, p1):
                                                            continue
                                                        r1["shift_text"], r2["shift_text"] = t2, t1
                                                        if not ctx.has_continuity_flip(e1) and not ctx.has_continuity_flip(e2):
                                                            fixed_d = True
                                                            break
                                                        r1["shift_text"], r2["shift_text"] = t1, t2
                                                    if fixed_d:
                                                        break
                                            # Also try swapping a home member's PM on d_fix-1 to AM if d_fix has a PM->AM flip
                                            for d_i_f in range(1, len(ordered_isos)):
                                                iso_prev = ordered_isos[d_i_f - 1]
                                                iso_cur = ordered_isos[d_i_f]
                                                flippers = [
                                                    e for e in members_h
                                                    if ctx.has_continuity_flip(e)
                                                    and (e, iso_prev) in assign and not is_leave_text(assign[(e, iso_prev)]["shift_text"])
                                                    and assign[(e, iso_prev)]["shop_code"] == home_sc
                                                    and shift_polarity(assign[(e, iso_prev)]["shift_text"]) == "PM"
                                                    and (e, iso_cur) in assign and not is_leave_text(assign[(e, iso_cur)]["shift_text"])
                                                    and shift_polarity(assign[(e, iso_cur)]["shift_text"]) == "AM"
                                                ]
                                                for e_fl in flippers:
                                                    if (e_fl, iso_prev) in hard_locked or assign[(e_fl, iso_prev)].get("split_shop"):
                                                        continue
                                                    for (oe, od), er in list(assign.items()):
                                                        if od != iso_prev or oe == e_fl or by_emp[oe]["is_pt"]:
                                                            continue
                                                        if (oe, iso_prev) in hard_locked or is_leave_text(er["shift_text"]) or er.get("split_shop"):
                                                            continue
                                                        if er["shop_code"] != home_sc or shift_polarity(er["shift_text"]) != "AM":
                                                            continue
                                                        if not _newcomer_polarity_allowed(by_emp[e_fl], "AM") or not _travel_polarity_allowed(by_emp[oe], home_sc, "PM"):
                                                            continue
                                                        r_fl = assign[(e_fl, iso_prev)]
                                                        t_fl, t_oe = r_fl["shift_text"], er["shift_text"]
                                                        r_fl["shift_text"], er["shift_text"] = t_oe, t_fl
                                                        if not ctx.has_continuity_flip(e_fl) and not ctx.has_continuity_flip(oe):
                                                            break
                                                        r_fl["shift_text"], er["shift_text"] = t_fl, t_oe
                                        if _accept_slide():
                                            slid = True
                                            break
                                        assign.clear()
                                        assign.update(snap_mid)
                                    if slid:
                                        break
                            if slid:
                                break
                            assign.clear()
                            assign.update(snap_all)
                        if slid:
                            break
                    if slid:
                        break
                if slid:
                    break
            if slid:
                break
        if not slid:
            break

    # Step 6b2: Avoid-pair same-day shift swap (separate side-by-side same-shift overlap into opposite AM/PM)
    if ctx.avoid_map:
        for iso_c in ordered_isos:
            for sc_c in ctx.shop_codes:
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
                    if not ctx.avoid_partners_at(emp_a, sc_c, iso_c, shift_polarity(ea["shift_text"])):
                        continue
                    for ib in range(len(day_ft)):
                        if ia == ib:
                            continue
                        eb = day_ft[ib]
                        emp_b = eb["employee_no"]
                        if emp_b in ctx.avoid_map.get(emp_a, set()):
                            continue
                        ta, tb = ea["shift_text"], eb["shift_text"]
                        if shift_polarity(ta) == shift_polarity(tb):
                            continue
                        if not _newcomer_polarity_allowed(by_emp[emp_a], shift_polarity(tb)) or not _newcomer_polarity_allowed(by_emp[emp_b], shift_polarity(ta)):
                            continue
                        before_av = ctx.avoid_pair_penalty()
                        ea["shift_text"], eb["shift_text"] = tb, ta
                        if ctx.avoid_pair_penalty() < before_av and not ctx.has_continuity_flip(emp_a) and not ctx.has_continuity_flip(emp_b):
                            break
                        ea["shift_text"], eb["shift_text"] = ta, tb


def polish_ot_and_comp_shifts(ctx):
    """Steps 6c & 7: Balance OT across teammates and schedule opportunistic comp shifts on quieter days."""
    assign = ctx.assign
    by_emp = ctx.by_emp
    shop_rules = ctx.shop_rules
    ordered_isos = ctx.ordered_isos
    hard_locked = ctx.hard_locked
    ft_profiles = ctx.ft_profiles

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
                for sc in ctx.shop_codes:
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
                            before_obj = (ot_now[emp_a] ** 2) + (ot_now[emp_b] ** 2)
                            new_a = round(ot_now[emp_a] - da + db, 2)
                            new_b = round(ot_now[emp_b] - db + da, 2)
                            after_obj = (new_a ** 2) + (new_b ** 2)
                            if after_obj >= before_obj - 0.5:
                                continue
                            ea["shift_text"], eb["shift_text"] = tb, ta
                            if not ctx.has_continuity_flip(emp_a) and not ctx.has_continuity_flip(emp_b):
                                ot_now[emp_a], ot_now[emp_b] = new_a, new_b
                                ot_swapped = True
                            else:
                                ea["shift_text"], eb["shift_text"] = ta, tb
            if not ot_swapped:
                break

    _run_ot_swap_polish()

    # Step 7: Opportunistic OT compensation shifts
    ot_running = {
        p["employee_no"]: float((p.get("balance") or {}).get("ot_balance") or 0.0)
        for p in ft_profiles
    }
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
    for p in sorted(ft_profiles, key=lambda x: -ot_running.get(x["employee_no"], 0.0)):
        emp = p["employee_no"]
        if ot_running.get(emp, 0.0) < 1.0:
            continue
        work_days = []
        for idx, iso in enumerate(ordered_isos):
            if (emp, iso) in hard_locked:
                continue
            entry = assign.get((emp, iso))
            if not entry or is_leave_text(entry["shift_text"]):
                continue
            dtype = ctx.day_types.get(iso, "Weekday")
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
                continue
            orig_start, orig_end = orig_time.split("-", 1)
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
                if cpol == "AM" and c_start != orig_start:
                    continue
                if cpol == "PM" and (c_end != orig_end or pm_normal_peers < 1):
                    continue
                if not _can_work_polarity(emp, idx, cpol, ordered_isos, assign, p.get("prev_streak_end"), max_streak=7):
                    continue
                new_ot = round(ot_running[emp] + (cdelta - cur_delta), 2)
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

    _run_ot_swap_polish()
    return ot_comp_notes


def build_schedule_summaries(ctx, ot_comp_notes):
    """Step 8: Build plain-Chinese operational summaries and return the final solver result dict."""
    assign = ctx.assign
    by_emp = ctx.by_emp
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
    for p in ctx.ft_profiles:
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

    pt_used_cnt = sum(1 for o in ctx.pt_offers_raw if (o["employee_no"], o["work_date"]) in assign)
    pt_skipped_list = [
        f"{by_emp[o['employee_no']]['display_name']} {o['work_date'][5:]} {shop_label(o['shop_code']) or o['shop_code']}（{o['shift_text']}）"
        for o in ctx.pt_offers_raw
        if (o["employee_no"], o["work_date"]) not in assign
    ]
    pt_usage_summary = ""
    if ctx.pt_offers_raw:
        if not pt_skipped_list:
            pt_usage_summary = f"兼職報更已全數採用（{pt_used_cnt}/{len(ctx.pt_offers_raw)} 格），有效分擔班次並協助全職安排休假。"
        else:
            pt_usage_summary = (
                f"兼職報更已彈性選用 {pt_used_cnt}/{len(ctx.pt_offers_raw)} 格（省回 {len(pt_skipped_list)} 格重疊／過剩班次："
                + "、".join(pt_skipped_list[:5])
                + ("…" if len(pt_skipped_list) > 5 else "")
                + "）。"
            )

    ph_days = [d["label"] for d in (ctx.holiday_ctx or {}).get("days", []) if d["day_type"] == "PH"]
    parts = [
        f"已完成全 {len(ctx.shop_codes)} 間零售分店下星期排班（共 {len(shifts)} 格）"
        + (f"，已配合{'、'.join(ph_days)}假期人手配置。" if ph_days else "。"),
        f"優先滿足各店每日開關舖及目標人手（跨店支援 {len(cross_notes)} 次）"
        + (f"，並安排了 {len(ot_comp_notes)} 次補鐘短更。" if ot_comp_notes else "；未補完嘅 OT 與餘假自動順延結轉。"),
    ]
    if pt_usage_summary:
        parts.append(pt_usage_summary)
    if ctx.constraints.get("notes_parsed_zh"):
        parts.append("已套用本週特別要求：" + "；".join(ctx.constraints["notes_parsed_zh"]) + "。")

    return {
        "shifts": shifts,
        "ot_adjustments_summary": ot_comp_notes,
        "rest_balance_summary": rest_notes[:10],
        "cross_shop_summary": cross_notes[:12],
        "pt_usage_summary": pt_usage_summary,
        "summary_zh": "".join(parts),
    }
