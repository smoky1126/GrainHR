"""Adjustment lines live in the local database. Excel on the drive is a copy the worker writes."""

import time
from pathlib import Path

import pandas as pd

from payroll.ingest import store


def _excel(path):
    lines = pd.read_excel(path, sheet_name="lines")
    meta = pd.read_excel(path, sheet_name="meta")
    return lines, meta


def load_path(path, month="", book=""):
    """The stored lines. The workbook is imported once, and again after an outside edit."""
    path = Path(path)
    stored = store.load_adjustments(path)
    excel_time = f"{path.stat().st_mtime:.6f}" if path.exists() else ""
    if stored is not None and (
        not excel_time or float(excel_time) <= float(stored[2]) + 1 or store.adjustment_pending(path)
    ):
        return stored[0], stored[1]
    if not path.exists():
        return pd.DataFrame(), pd.DataFrame([{"pay_date": "", "salary_reference": "", "allowance_reference": ""}])
    lines, meta = _excel(path)
    store.save_adjustments(path, month, book, lines, meta, dirty=False, updated_at=excel_time)
    return lines, meta


def load(info):
    return load_path(info["adjustments"], info.get("key", ""), info.get("book", "bg"))


def save(info, lines, meta):
    """Keep the edit locally and let the worker copy the workbook out."""
    store.save_adjustments(
        info["adjustments"], info.get("key", ""), info.get("book", "bg"), lines, meta, dirty=True,
    )
