"""Shared cell coercion helpers for text, numbers, and dates."""

from datetime import date

import pandas as pd


def is_blank(value):
    """True when a cell or value is None, NaN/NaT, or whitespace-only."""
    if value is None:
        return True
    try:
        if pd.isna(value):
            return True
    except TypeError:
        pass
    text = str(value).strip()
    return text == "" or text.lower() == "nan"


def as_text(value):
    """Clean cell text; returns '' for None, NaN, or 'nan'."""
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except TypeError:
        pass
    text = str(value).strip()
    return "" if text.lower() == "nan" else text


def as_float(value, default=0.0):
    """Parse a numeric cell value, returning default when blank or unparseable."""
    text = as_text(value)
    if not text:
        return default
    try:
        return float(text)
    except ValueError:
        return default


def as_date(value):
    """Parse an Excel cell, datetime, or ISO/text string into a date (or None)."""
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except TypeError:
        pass
    if hasattr(value, "date") and not isinstance(value, str):
        try:
            return value.date()
        except Exception:
            pass
    text = str(value).strip()
    if text.lower() in {"", "nan", "nat", "none"}:
        return None
    if len(text) >= 10 and text[4] == "-" and text[7] == "-" and (len(text) == 10 or text[10] in " T"):
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            pass
    try:
        parsed = pd.to_datetime(text)
    except Exception:
        return None
    if pd.isna(parsed):
        return None
    return parsed.date()
