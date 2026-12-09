"""Safe, section-scoped writers for editable blocks in company.toml.

Mirrors payroll.core.aliases: never touches secrets, users, paths, or unrelated sections.
"""

import re
from pathlib import Path

from payroll.core.settings import load

_MONTH_KEY = re.compile(r"^\d{4}-\d{2}$")


def _company_path():
    path = Path(load()["_path"])
    if path.name != "company.toml":
        raise SystemExit("設定只寫入 company.toml。請先建立公司設定。")
    return path


def _quote(text):
    escaped = str(text).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _format_value(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return f"{value:g}"
    return _quote(value)


def _replace_section(path, header, lines_out):
    """Replace one [section] table in company.toml, preserving all other lines."""
    text = path.read_text(encoding="utf-8")
    newline = "\r\n" if "\r\n" in text else "\n"
    kept = []
    skipping = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            skipping = stripped == header
            if skipping:
                continue
        if skipping:
            continue
        kept.append(line)
    while kept and not kept[-1].strip():
        kept.pop()
    if lines_out:
        kept.extend(["", header, *lines_out])
    path.write_text(newline.join(kept) + newline, encoding="utf-8")
    load.cache_clear()


def save_rules(updates):
    """Persist numeric/policy rule overrides under [rules] in company.toml."""
    from payroll.core.settings import DEFAULT_RULES, rules

    path = _company_path()
    merged = rules()
    for key, value in (updates or {}).items():
        if key not in DEFAULT_RULES:
            continue
        default = DEFAULT_RULES[key]
        if isinstance(default, int):
            val = int(round(float(value)))
            if val < 0:
                raise SystemExit(f"{key} 不可小於 0。")
            merged[key] = val
        elif isinstance(default, float):
            val = float(value)
            if val <= 0:
                raise SystemExit(f"{key} 必須大於 0。")
            merged[key] = val
    # Only write non-default overrides if user wants, or write full [rules] cleanly for clarity.
    body = [f"{key} = {_format_value(merged[key])}" for key in DEFAULT_RULES]
    _replace_section(path, "[rules]", body)
    return merged


def save_pt_max_hours(mapping):
    """Persist per-shop / per-staff part-time daily hour caps under [pt_rules.max_daily_hours]."""
    path = _company_path()
    cleaned = {}
    for key, value in (mapping or {}).items():
        token = str(key or "").strip()
        if not token:
            continue
        try:
            hours = float(value)
        except (TypeError, ValueError) as error:
            raise SystemExit(f"無效時數上限：{token} = {value}") from error
        if hours <= 0 or hours > 24:
            raise SystemExit(f"{token} 時數上限必須介乎 0.5 至 24 小時。")
        cleaned[token] = hours
    body = [f"{_quote(k)} = {_format_value(v)}" for k, v in sorted(cleaned.items())]
    _replace_section(path, "[pt_rules.max_daily_hours]", body)
    return cleaned


def set_issued_through(month_key):
    """Update [history] issued_through in company.toml while preserving sibling keys."""
    key = str(month_key or "").strip()
    if key and not _MONTH_KEY.match(key):
        raise SystemExit("月份格式必須為 YYYY-MM（例如 2026-11）。")
    path = _company_path()
    current = dict(load().get("history") or {})
    current["issued_through"] = key
    body = [f"{k} = {_format_value(v)}" for k, v in current.items()]
    _replace_section(path, "[history]", body)
    return key
