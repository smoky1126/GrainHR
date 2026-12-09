"""Names on the roster or in DAKA that are not linked to a staff record yet."""

from difflib import SequenceMatcher
import re

from payroll.core.names import chinese
from payroll.core.settings import name_aliases


def unmatched_names(roster_names, daka_names, links, aliases=None):
    """Roster names with no employee, then DAKA names that match no roster name."""
    if aliases is None:
        aliases = name_aliases()
    linked_roster = {
        name for name, link in (links or {}).items() if (link or {}).get("employee_no")
    }
    linked_numbers = {
        (link or {}).get("employee_no")
        for link in (links or {}).values()
        if (link or {}).get("employee_no")
    }
    folded = {chinese(name) for name in linked_roster if chinese(name)}
    roster_left = sorted(
        name for name in roster_names
        if name and name not in linked_roster and name not in aliases
    )
    daka_left = []
    for name in sorted({item for item in daka_names if item}):
        if name in linked_roster or (chinese(name) and chinese(name) in folded):
            continue
        target = aliases.get(name, "")
        if target and (target in linked_roster or target in linked_numbers or name in aliases):
            continue
        daka_left.append(name)
    return roster_left, daka_left


def _norm_ascii(text):
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def suggest_matches(source_name, staff_records, shop_hints=None, limit=3):
    """Rank likely staff matches for an unmatched roster/DAKA spelling.

    Returns list of dicts: {'employee_no', 'label', 'score', 'reason'}.
    """
    raw = str(source_name or "").strip()
    if not raw or not staff_records:
        return []
    src_zh = chinese(raw)
    src_en = _norm_ascii(re.sub(r"[\(（]\s*pt\s*[\)）]", "", raw, flags=re.I))
    hint_tokens = {str(h).strip().lower() for h in (shop_hints or []) if str(h or "").strip()}
    scored = []
    for rec in staff_records:
        emp = str(rec.get("employee_no") or "").strip()
        if not emp:
            continue
        zh = str(rec.get("name_zh") or "").strip()
        en = str(rec.get("name_en") or "").strip()
        hint = str(rec.get("roster_hint") or "").strip()
        dept = str(rec.get("department") or "").strip()
        best = 0.0
        reason = ""
        if src_zh and zh:
            c_zh = chinese(zh)
            if c_zh == src_zh:
                best, reason = 1.0, "中文姓名相同"
            elif src_zh in c_zh or c_zh in src_zh:
                ratio = min(len(src_zh), len(c_zh)) / max(len(src_zh), len(c_zh))
                score = 0.72 + 0.25 * ratio
                if score > best:
                    best, reason = score, "中文姓名相近"
            else:
                ratio = SequenceMatcher(None, src_zh, c_zh).ratio()
                if ratio > best:
                    best, reason = ratio, "中文拼寫相近"
        if src_en:
            for field_val, field_label in ((hint, "更表稱呼相近"), (en, "英文姓名相近")):
                cand = _norm_ascii(field_val)
                if not cand:
                    continue
                if cand == src_en:
                    if 0.96 > best:
                        best, reason = 0.96, field_label
                elif src_en in cand.split() or cand in src_en.split():
                    if 0.82 > best:
                        best, reason = 0.82, field_label
                else:
                    ratio = SequenceMatcher(None, src_en, cand).ratio()
                    if ratio > best:
                        best, reason = ratio, field_label
        if best >= 0.40 and hint_tokens and dept:
            dept_low = dept.lower()
            if any(tok in dept_low or dept_low in tok for tok in hint_tokens):
                best = min(1.0, best + 0.08)
                reason = f"{reason}・同店舖" if reason else "同店舖"
        if best >= 0.48:
            name_disp = zh or en or emp
            label = f"{emp} {name_disp}" + (f"（{dept}）" if dept else "")
            scored.append({"employee_no": emp, "label": label, "score": round(best, 3), "reason": reason})
    scored.sort(key=lambda item: (-item["score"], item["employee_no"]))
    return scored[:limit]
