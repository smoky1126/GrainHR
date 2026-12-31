"""Roster copies: missing file, two files, a missing month sheet, and a good file."""

import os
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.pop("PAYROLL_HOME", None)
os.environ.pop("PAYROLL_DEMO", None)

from openpyxl import Workbook, load_workbook

from payroll.core.config import ROSTER_SOURCES, parse_month, scratch_dir
from payroll.attendance.rosters import RosterProblem, copy_rosters


def _fill(source, sheet="10月", skip=None, extra=None, bad_sheet=None):
    for folder, pattern, shop in ROSTER_SOURCES:
        if skip and shop == skip:
            continue
        file_name = pattern.format(year=2026, mon="Oct")
        sheets = ["Sheet1"] if shop == bad_sheet else [sheet]
        _book(source / shop / f"{file_name}.xlsx", sheets)
        if shop == extra:
            _book(source / shop / f"{file_name} (1).xlsx", sheets)


def _book(path, sheets):
    path.parent.mkdir(parents=True, exist_ok=True)
    book = Workbook()
    book.active.title = sheets[0]
    for name in sheets[1:]:
        book.create_sheet(name)
    book.save(path)


def main():
    info = parse_month("2026-10")
    root = scratch_dir("rosters")
    try:
        source = root / "copies"
        destination = root / "month"
        _fill(source)
        (source / "_copied_at.txt").write_text("Copied test\n", encoding="utf-8")
        saved = copy_rosters(info, source=source, destination=destination)
        if len(saved) != len(ROSTER_SOURCES):
            raise SystemExit(f"expected {len(ROSTER_SOURCES)} rosters, copied {len(saved)}")
        _folder, pattern, shop = ROSTER_SOURCES[0]
        file_name = pattern.format(year=2026, mon="Oct")
        if not (destination / shop / f"{file_name}.xlsx").exists():
            raise SystemExit("a good roster was not copied")
        copied = (destination / shop / f"{file_name}.xlsx").read_bytes()
        original = (source / shop / f"{file_name}.xlsx").read_bytes()
        if copied != original:
            raise SystemExit("the copied roster bytes changed")
        from payroll.core.excel_io import copy_file
        again = root / "again.xlsx"
        real_copy2 = shutil.copy2

        def refuse_attributes(source_file, target_file, *args, **kwargs):
            raise OSError(5, "Input/output error")

        shutil.copy2 = refuse_attributes
        try:
            copy_file(source / shop / f"{file_name}.xlsx", again)
        finally:
            shutil.copy2 = real_copy2
        if again.read_bytes() != original:
            raise SystemExit("a Drive-style copy should still keep the workbook bytes")

        missing = root / "missing"
        _fill(missing, skip=shop)
        try:
            copy_rosters(info, source=missing, destination=root / "missing_out")
        except RosterProblem as error:
            text = str(error)
            if shop not in text or file_name not in text:
                raise SystemExit(f"missing file was not named:\n{error}")
            if (root / "missing_out").exists():
                raise SystemExit("a failed copy should not write roster files")
        else:
            raise SystemExit("a missing roster should stop the copy")

        doubled = root / "doubled"
        _fill(doubled, extra=shop)
        extra_path = doubled / shop / f"{file_name} (1).xlsx"
        extra_book = load_workbook(extra_path)
        extra_book.create_sheet("newer")
        extra_book.save(extra_path)
        moment = time.time()
        os.utime(doubled / shop / f"{file_name}.xlsx", (moment, moment))
        os.utime(extra_path, (moment + 30, moment + 30))
        copy_rosters(info, source=doubled, destination=root / "doubled_out")
        chosen = load_workbook(root / "doubled_out" / shop / f"{file_name}.xlsx", read_only=True)
        try:
            if "newer" not in chosen.sheetnames:
                raise SystemExit("two roster files should copy the newest")
        finally:
            chosen.close()

        loose = root / "loose"
        _fill(loose, skip=shop)
        loose_file = loose / f"{file_name}.xlsx"
        _book(loose_file, ["10月"])
        if (loose / shop).exists():
            shutil.rmtree(loose / shop)
        saved = copy_rosters(info, source=loose, destination=root / "loose_out")
        if not (root / "loose_out" / shop / f"{file_name}.xlsx").exists():
            raise SystemExit("a roster left in the inbox, not a shop folder, was missed")
        if len(saved) != len(ROSTER_SOURCES):
            raise SystemExit(f"loose inbox copied {len(saved)}")

        spaced = root / "spaced"
        spaced.mkdir()
        _book(spaced / "Office_BG_roaster_2026_Oct.xlsx", ["10月"])
        from payroll.attendance.rosters import _matches
        found = _matches(spaced, "Office BG roaster_2026_Oct")
        if len(found) != 1:
            raise SystemExit(f"spaces and underscores should match, got {found}")

        wrong_sheet = root / "sheet"
        _fill(wrong_sheet, bad_sheet=shop)
        try:
            copy_rosters(info, source=wrong_sheet, destination=root / "sheet_out")
        except RosterProblem as error:
            if "沒有工作表 10月" not in str(error):
                raise SystemExit(f"missing month sheet was not reported:\n{error}")
        else:
            raise SystemExit("a roster with no month sheet should stop the copy")

        from payroll.ingest.worker import _past_dates_wiped
        old_rows = [{"shop": "S1", "date": f"2026-12-{d:02d}", "name": "A", "roster": "07:00-16:30"} for d in range(1, 28)]
        partial_rows = [r for r in old_rows if r["date"] <= "2026-12-13"]
        dropped = _past_dates_wiped(old_rows, partial_rows, "S1", "2026-12-31")
        if len(dropped) != 14:
            raise SystemExit(f"Expected 14 wiped past dates detected, got {dropped}")
        single_edit = [r for r in old_rows if r["date"] != "2026-12-20"]
        if _past_dates_wiped(old_rows, single_edit, "S1", "2026-12-31"):
            raise SystemExit("Deleting 1 single past day should not trip mass-wipe guard")
    finally:
        shutil.rmtree(root)
    print("roster checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
