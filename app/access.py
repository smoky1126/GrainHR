"""The signed-in role, and whether this person may see office pay."""

from payroll.core.access import can_see_pay, visible_books
from payroll.core.labels import BOOKS
from payroll.core.settings import allowed_shops_for, role_for, users


def current_role():
    from app.auth import active_user
    return role_for(active_user())


def allowed_shops():
    from app.auth import active_user
    return allowed_shops_for(active_user())


def managed_roster_shops():
    """Unique shop_codes assigned to any `roster_manager` user in company.toml (in config order)."""
    found = []
    seen = set()
    for _who, row in (users() or {}).items():
        if not isinstance(row, dict) or str(row.get("role") or "").strip() != "roster_manager":
            continue
        raw = row.get("shops")
        shops = [raw.strip()] if isinstance(raw, str) and raw.strip() else (list(raw) if isinstance(raw, (list, tuple)) else [])
        for code in shops:
            sc = str(code or "").strip()
            if sc and sc not in seen:
                seen.add(sc)
                found.append(sc)
    return found


def active_manager_view_shop(role=None):
    """Target managed shop when an Admin/HR user switches into the exact zero-sidebar Manager View.

    Supports both the 1-click toggle (`st.session_state['roster-mgr-preview-shop']`) and a
    bookmarkable URL parameter (`?mode=3f` or `?mode=manager`). Strictly restricted to shops
    that actually have a `roster_manager` configured in company.toml.
    """
    import streamlit as st

    eff_role = current_role() if role is None else role
    if eff_role not in {"admin", "hr"}:
        return ""
    managed = managed_roster_shops()
    if not managed:
        return ""

    chosen = str(st.session_state.get("roster-mgr-preview-shop") or "").strip()
    if chosen in managed:
        return chosen
    if chosen:
        st.session_state.pop("roster-mgr-preview-shop", None)

    q_mode = str(st.query_params.get("mode", "") or "").strip()
    if not q_mode:
        return ""
    low = q_mode.lower()
    target = ""
    if low in {"manager", "mgr", "1", "true", "on"}:
        target = managed[0]
    else:
        for sc in managed:
            sc_low = sc.lower()
            if low == sc_low or sc_low.startswith(low + "_") or sc_low.split("_")[0] == low:
                target = sc
                break
    if target:
        st.session_state["roster-mgr-preview-shop"] = target
    return target


def see_pay(book_or_group):
    return can_see_pay(book_or_group, current_role())


def books():
    return visible_books(BOOKS, current_role())
