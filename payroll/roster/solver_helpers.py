"""Shared stateless helpers and mutable context for the retail roster solver."""

from collections import defaultdict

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


def _half_hc(val, default=2):
    """Parse headcount supporting 0.5 increments (e.g. 2.5 via half-day split)."""
    try:
        num = max(1.0, round(float(val) * 2.0) / 2.0)
        return int(num) if num.is_integer() else num
    except (TypeError, ValueError):
        return default


def _min_for_day(rule, day_type):
    if day_type == "PH":
        return _half_hc(rule.get("min_ph") or rule.get("min_sun") or 2)
    if day_type == "Sat":
        return _half_hc(rule.get("min_sat") or 2)
    if day_type == "Sun":
        return _half_hc(rule.get("min_sun") or 2)
    return _half_hc(rule.get("min_weekday") or 2)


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
    """Number of closing (PM / LONG / evening PT) staff required for a shop on `day_type`."""
    slots = _slots_for_day(rule, day_type)
    pm_slots = sum(1 for sl in slots if _slot_polarity(sl) in {"PM", "LONG"})
    return max(1, pm_slots)


def _ft_time_for_slot(rule, day_type, slot):
    """If a `prefer_pt` evening slot (e.g. 15:45-21:45, 6h) is covered by an FT staff,
    use the shop's full-time PM shift (e.g. 12:15-21:45 / 12:00-21:45) so FT gets normal hours."""
    raw = str(slot.get("time") or "").strip()
    if not slot.get("prefer_pt") or _slot_polarity(slot) != "PM" or shift_hours(raw) >= 8.0:
        return raw
    for key in ("sat_slots", "sun_slots", "weekday_slots"):
        for cand in (rule.get(key) or []):
            ct = str(cand.get("time") or "").strip()
            if not cand.get("prefer_pt") and _slot_polarity(cand) == "PM" and shift_hours(ct) >= 8.0:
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

    - Morning -> Night (AM -> PM) on consecutive days IS allowed (~18h rest between finish & next start).
    - Night -> Morning (PM -> AM) without at least 1 rest/leave day in between is FORBIDDEN (too tiring).
    """
    before_days, before_pol = _streak_state_before(emp, day_idx, ordered_isos, assign, prev_streak)
    after_pol = _streak_polarity_after(emp, day_idx, ordered_isos, assign)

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
    """When visiting another shop, only assign polarities (AM/PM) the staff has actually worked there historically."""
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
        want_pm = _required_pm_for_day(rule, "Weekday")
        total_slots = max(1, want_am + want_pm)
        desired_am = max(1, int((len(members) * want_am) // total_slots)) if len(members) >= 2 else 1
        desired_am = min(desired_am, want_am, max(1, len(members) - 1)) if len(members) >= 2 else 1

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


class SolverContext:
    """Mutable working state shared across daily fill, rebalance, and polish phases."""

    def __init__(
        self,
        *,
        week_dates,
        staff_profiles,
        shop_rules,
        holiday_ctx,
        constraints=None,
    ):
        self.week_dates = week_dates
        self.ordered_isos = [d.isoformat() for d in week_dates]
        self.iso_to_idx = {iso: i for i, iso in enumerate(self.ordered_isos)}
        self.day_types = {d["date"]: d["day_type"] for d in (holiday_ctx or {}).get("days", [])}
        self.shop_codes = list(shop_rules.keys())
        self.shop_rules = shop_rules
        self.holiday_ctx = holiday_ctx
        self.by_emp = {p["employee_no"]: p for p in staff_profiles}
        self.ft_profiles = [p for p in staff_profiles if not p["is_pt"]]
        self.pt_profiles = [p for p in staff_profiles if p["is_pt"]]
        self.constraints = constraints or {}

        self.avoid_map = defaultdict(set)
        for pair in self.constraints.get("avoid_pairs") or []:
            if isinstance(pair, (list, tuple)) and len(pair) == 2:
                a_e, b_e = str(pair[0]).strip(), str(pair[1]).strip()
                if a_e and b_e and a_e != b_e:
                    self.avoid_map[a_e].add(b_e)
                    self.avoid_map[b_e].add(a_e)

        self.assign = {}
        self.hard_locked = set()
        self.departed_cells = {
            (p["employee_no"], iso)
            for p in staff_profiles
            if str(p.get("leave_date") or "").strip()
            for iso in self.ordered_isos
            if iso > str(p["leave_date"]).strip()[:10]
        }
        self.pt_blocked = set(self.departed_cells)
        self.extra_need = defaultdict(int)
        self.target_pol = {}
        self.planned_rest = defaultdict(set)
        self.pt_offers_raw = []
        self.active_pt_profiles = []
        self.pt_days_used = defaultdict(int)
        self.pt_standby = defaultdict(list)
        self.ft_work_count = defaultdict(int)
        self.ft_ot_live = {}

    def home_on(self, emp, iso):
        """Effective home_shop for `emp` on `iso` (honors mid-week `transfer_shop`/`transfer_date`)."""
        p = self.by_emp.get(emp) or {}
        tr_shop = str(p.get("transfer_shop") or "").strip()
        tr_date = str(p.get("transfer_date") or "").strip()[:10]
        if tr_shop and tr_date and str(iso or "")[:10] >= tr_date:
            return tr_shop
        return str(p.get("home_shop") or "").strip()

    def put(self, emp, iso, shop_code, shift_text, *, split_shop="", split_end="", note="", lock=False):
        p = self.by_emp[emp]
        stxt = normalize_shift_text(shift_text)
        self.assign[(emp, iso)] = {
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
            self.hard_locked.add((emp, iso))

    def avoid_partners_at(self, emp_q, sc_q, iso_q, slot_pol=None):
        """Return list of (partner_emp, partner_polarity) working the SAME shift (same shop & overlapping shift) on iso_q.
        Opposite shifts at the same shop (e.g. one AM + one PM) are completely fine and NOT flagged."""
        partners = self.avoid_map.get(emp_q)
        if not partners:
            return []
        hits = []
        for p_id in partners:
            pe = self.assign.get((p_id, iso_q))
            if not pe or is_leave_text(pe["shift_text"]):
                continue
            if pe["shop_code"] == sc_q or pe.get("split_shop") == sc_q:
                p_pol = shift_polarity(pe["shift_text"], pe.get("split_end") or "")
                if slot_pol is None or slot_pol == p_pol or slot_pol == "LONG" or p_pol == "LONG":
                    hits.append((p_id, p_pol))
        return hits

    def refresh_ot_live(self, emp):
        base = float((self.by_emp[emp].get("balance") or {}).get("ot_balance") or 0.0)
        delta = 0.0
        for (e_id, _d), row in self.assign.items():
            if e_id == emp and not is_leave_text(row["shift_text"]):
                delta += shift_ot_delta(
                    row["shift_text"],
                    shop_code=row["shop_code"],
                    split_end=row.get("split_end") or "",
                    rules_by_shop=self.shop_rules,
                )
        self.ft_ot_live[emp] = round(base + delta, 2)
        return self.ft_ot_live[emp]

    def pick_replacement_rest_day(self, emp, start_idx):
        c_home = self.by_emp[emp]["home_shop"]
        h_ft_cnt = sum(1 for x in self.ft_profiles if x["home_shop"] == c_home)
        prev_c = int((self.by_emp[emp].get("prev_streak_end") or {}).get("consecutive_days") or 0)
        end_idx = min(6, max(start_idx, 6 - prev_c))
        best = None
        for rep_idx in range(start_idx, end_idx + 1):
            rep_iso = self.ordered_isos[rep_idx]
            if (emp, rep_iso) in self.assign or (emp, rep_iso) in self.departed_cells:
                continue
            r_dtype = self.day_types.get(rep_iso, "Weekday")
            r_min = _min_for_day(self.shop_rules.get(c_home, {}), r_dtype)
            teammates_off = sum(
                1 for x in self.ft_profiles
                if x["home_shop"] == c_home and x["employee_no"] != emp
                and (x["employee_no"], rep_iso) in self.assign
                and is_leave_text(self.assign[(x["employee_no"], rep_iso)]["shift_text"])
            )
            deficit_pen = 1 if (h_ft_cnt - 1 - teammates_off) < r_min else 0
            cand_score = (deficit_pen, teammates_off, 1 if r_dtype in {"Sat", "Sun", "PH"} else 0, rep_idx)
            if best is None or cand_score < best[0]:
                best = (cand_score, rep_iso)
        return best[1] if best else None

    def max_streak_for(self, emp):
        prev = self.by_emp[emp].get("prev_streak_end") or {}
        streak = int(prev.get("consecutive_days") or 0)
        best = streak
        for iso_c in self.ordered_isos:
            e = self.assign.get((emp, iso_c))
            if not e or is_leave_text(e["shift_text"]):
                streak = 0
            else:
                streak += 1
                if streak > best:
                    best = streak
        return best

    def has_continuity_flip(self, emp):
        """Return True ONLY on a forbidden Night -> Morning (PM -> AM) turnaround without a rest day."""
        prev = self.by_emp[emp].get("prev_streak_end") or {}
        streak = int(prev.get("consecutive_days") or 0)
        cur_pol = str(prev.get("last_polarity") or "")
        for iso_c in self.ordered_isos:
            e = self.assign.get((emp, iso_c))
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

    def rest_adj_score(self, emp):
        idxs = [
            i for i, iso_c in enumerate(self.ordered_isos)
            if (emp, iso_c) in self.assign and is_leave_text(self.assign[(emp, iso_c)]["shift_text"])
        ]
        return sum(1 for a, b in zip(idxs, idxs[1:]) if b - a == 1)

    def day_shop_stats(self, sc_q, iso_q):
        dt_q = self.day_types.get(iso_q, "Weekday")
        min_q = max(1, _min_for_day(self.shop_rules[sc_q], dt_q) + self.extra_need.get((sc_q, iso_q), 0))
        req_pm_q = _required_pm_for_day(self.shop_rules[sc_q], dt_q)
        w_cnt = 0
        am_q = 0
        pm_q = 0
        for (_e, _d), _r in self.assign.items():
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

    def can_remove_worker(self, sc_q, iso_q, emp_rm):
        cur_e = self.assign.get((emp_rm, iso_q))
        if not cur_e or (emp_rm, iso_q) in self.hard_locked or is_leave_text(cur_e["shift_text"]) or cur_e.get("split_shop"):
            return False
        if cur_e["shop_code"] != sc_q or self.by_emp[emp_rm]["is_pt"]:
            return False
        w_cnt, min_q, am_q, pm_q, req_pm_q = self.day_shop_stats(sc_q, iso_q)
        if w_cnt - 1 < min_q:
            return False
        p_rm = shift_polarity(cur_e["shift_text"], "")
        if p_rm in {"AM", "LONG"} and am_q - 1 < 1:
            return False
        if p_rm in {"PM", "LONG"} and pm_q - 1 < req_pm_q:
            return False
        return True

    def cur_rest_days_count(self, emp_q):
        return sum(
            1 for d_iso in self.ordered_isos
            if (emp_q, d_iso) in self.assign and is_leave_text(self.assign[(emp_q, d_iso)]["shift_text"])
        )

    def all_shops_smooth(self):
        """True ONLY when EVERY store meets its daily headcount & open/close targets across all 7 days."""
        for sc_chk in self.shop_codes:
            for iso_chk in self.ordered_isos:
                w_c, m_c, a_c, p_c, rpm_c = self.day_shop_stats(sc_chk, iso_chk)
                if w_c < m_c or a_c < 1 or p_c < rpm_c:
                    return False
        return True

    def can_grant_third_rest(self):
        """Fairness gate: only allow a 3rd automatic rest day when ALL stores have smooth manpower all week
        AND no staying local colleague with ample remaining rest is still stuck at <= 1 rest day."""
        if not self.all_shops_smooth():
            return False
        for p_chk in self.ft_profiles:
            if p_chk.get("is_recent_newcomer") or p_chk.get("leave_date"):
                continue
            b_chk = p_chk.get("balance") or {}
            if b_chk.get("scheme") == "rent":
                continue
            rc_chk = self.cur_rest_days_count(p_chk["employee_no"])
            rem_chk = float(b_chk.get("rest_remaining") or 0.0)
            if rc_chk < 2 and (rem_chk - rc_chk) >= 1.5:
                return False
        return True

    def avoid_pair_penalty(self):
        if not self.avoid_map:
            return 0
        pen = 0
        for d_iso in self.ordered_isos:
            for a_e, partners in self.avoid_map.items():
                ea = self.assign.get((a_e, d_iso))
                if not ea or is_leave_text(ea["shift_text"]):
                    continue
                pa = shift_polarity(ea["shift_text"], ea.get("split_end") or "")
                for b_e in partners:
                    if b_e <= a_e:
                        continue
                    eb = self.assign.get((b_e, d_iso))
                    if not eb or is_leave_text(eb["shift_text"]):
                        continue
                    same_shop = (
                        ea["shop_code"] == eb["shop_code"]
                        or (ea.get("split_shop") and ea["split_shop"] == eb["shop_code"])
                        or (eb.get("split_shop") and eb["split_shop"] == ea["shop_code"])
                    )
                    if same_shop:
                        pb = shift_polarity(eb["shift_text"], eb.get("split_end") or "")
                        if pa == pb or pa == "LONG" or pb == "LONG":
                            pen += 1
        return pen

    def shop_day_ok(self, sc_chk, iso_chk):
        wc, mc, ac, pc, rpm = self.day_shop_stats(sc_chk, iso_chk)
        return wc >= mc and ac >= 1 and pc >= rpm
