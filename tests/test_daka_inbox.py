"""File a DAKA export by month. No network."""

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from payroll.core.config import parse_month, scratch_dir
from payroll.attendance.daka import load_daka
from payroll.daka.daka_inbox import OFFLINE, export_now, file_inbox, pull_from_server

# Never read the real inboxes. A failed pull calls file_inbox() with no folder.
_PIN = ROOT / "_tmp" / "daka-tests-company.toml"
_PIN.parent.mkdir(parents=True, exist_ok=True)
_PIN.write_text("private = false\n[paths]\nroster_copies = \"\"\ndaka_inbox = \"\"\n", encoding="utf-8")
os.environ["PAYROLL_COMPANY"] = str(_PIN)
from payroll.core import settings as _settings
_settings._loaded["path"] = None
_settings._loaded["stamp"] = None
_settings._loaded["data"] = None

HEADER = "姓名,日期,上班,上班位置,下班,下班位置,上班,上班位置,下班,下班位置\n"


def _csv(folder, name, body):
    path = folder / name
    path.write_text(HEADER + body, encoding="utf-8")
    return path


class _Result:
    def __init__(self, code, out=""):
        self.returncode = code
        self.stdout = out
        self.stderr = "down"


def test_split_merge_and_paid_month():
    home = scratch_dir("daka-inbox")
    os.environ["PAYROLL_HOME"] = str(home)
    try:
        inbox = home / "daka_inbox"
        inbox.mkdir()
        _csv(
            inbox, "span.csv",
            "甲,2026-10-25,09:00,North,18:00,North,,,,\n"
            "乙,2026-10-26,10:00,South,19:00,South,,,,\n"
            "甲,2026-11-03,09:05,North,18:00,North,,,,\n",
        )
        file_inbox(inbox)
        october = parse_month("2026-10")["daka"]
        november = parse_month("2026-11")["daka"]
        october_text = october.read_text(encoding="utf-8-sig")
        if october_text.splitlines()[0] != HEADER.strip():
            raise SystemExit(f"header changed: {october_text.splitlines()[0]}")
        if "2026-11-03" in october_text or "2026-10-25" not in october_text:
            raise SystemExit("October file has the wrong days")
        if "2026-11-03" not in november.read_text(encoding="utf-8-sig"):
            raise SystemExit("November file is missing")
        punches = load_daka(october)
        if punches[("甲", "2026-10-25")]["in"] != "9:00":
            raise SystemExit(f"load_daka {punches.get(('甲', '2026-10-25'))}")
        _csv(inbox, "again.csv", "甲,2026-10-25,09:30,North,18:10,North,,,,\n")
        file_inbox(inbox)
        again = october.read_text(encoding="utf-8-sig")
        if "09:30" not in again or "乙" not in again or again.splitlines()[0] != HEADER.strip():
            raise SystemExit("merge did not replace one row and keep the other")
        paid = parse_month("2026-10")
        (paid["output"] / "payslips.docx").write_bytes(b"paid")
        _csv(inbox, "late.csv", "甲,2026-10-27,09:00,North,18:00,North,,,,\n丙,2026-11-04,09:00,North,18:00,North,,,,\n")
        filed = file_inbox(inbox)
        if "2026-10" not in filed["skipped"] or "2026-10-27" in october.read_text(encoding="utf-8-sig"):
            raise SystemExit(f"paid month was not skipped {filed}")
        if "2026-11-04" not in november.read_text(encoding="utf-8-sig"):
            raise SystemExit("November row from a mixed file was dropped")
        left = list(inbox.glob("*.csv")) + list((inbox / "_已處理").glob("*.csv"))
        if left:
            raise SystemExit(f"old exports were kept: {left}")
    finally:
        os.environ.pop("PAYROLL_HOME", None)


def test_pull_failure_does_not_raise():
    home = scratch_dir("daka-pull")
    os.environ["PAYROLL_HOME"] = str(home)
    try:
        message = pull_from_server(run=lambda _args: _Result(1))
        if message != OFFLINE:
            raise SystemExit(f"message {message}")
        status = json.loads((home / "daka_inbox" / "_狀態.json").read_text(encoding="utf-8"))
        if status.get("ok") is False:
            raise SystemExit(f"status {status}")
    finally:
        os.environ.pop("PAYROLL_HOME", None)


def _use_company(home, text):
    path = home / "company.toml"
    path.write_text(text, encoding="utf-8")
    os.environ["PAYROLL_COMPANY"] = str(path)
    from payroll.core import settings
    settings._loaded["path"] = None
    settings._loaded["stamp"] = None
    settings._loaded["data"] = None
    return settings


def _restore_company():
    os.environ["PAYROLL_COMPANY"] = str(_PIN)
    from payroll.core import settings
    settings._loaded["path"] = None
    settings._loaded["stamp"] = None
    settings._loaded["data"] = None


def test_export_now_offline_keeps_shared_status():
    home = scratch_dir("daka-export")
    os.environ["PAYROLL_HOME"] = str(home)
    _use_company(home, "private = false\n[paths]\nroster_copies = \"\"\ndaka_inbox = \"\"\n")
    try:
        message = export_now(run=lambda _args: _Result(255))
        if "已請伺服器匯出" not in message:
            raise SystemExit(f"message {message}")
        requests = list((home / "daka_inbox").glob("_request_*.txt"))
        if not requests:
            raise SystemExit("the offline PC did not leave a request file")
        status_file = home / "daka_inbox" / "_狀態.json"
        if status_file.exists() and json.loads(status_file.read_text(encoding="utf-8")).get("ok") is False:
            raise SystemExit("an offline PC marked the shared status failed")
    finally:
        os.environ.pop("PAYROLL_HOME", None)
        _restore_company()


def test_a_second_inbox_is_filed():
    home = scratch_dir("daka-two")
    os.environ["PAYROLL_HOME"] = str(home)
    other = home / "other_inbox"
    other.mkdir()
    _use_company(
        home,
        "private = false\n[paths]\ndaka_inbox = ['" + str(other) + "']\n",
    )
    try:
        _csv(other, "extra.csv", "甲,2026-11-08,09:00,North,18:00,North,,,,\n")
        filed = file_inbox()
        text = parse_month("2026-11")["daka"].read_text(encoding="utf-8-sig")
        if "2026-11-08" not in text or "2026-11" not in filed["updated"]:
            raise SystemExit(f"second inbox was not filed {filed}")
        if list(other.glob("*.csv")):
            raise SystemExit("the second inbox kept the export")
    finally:
        os.environ.pop("PAYROLL_HOME", None)
        _restore_company()


def test_empty_rows_after_leaving_are_ignored():
    from datetime import date
    home = scratch_dir("daka-left")
    path = home / "daka.csv"
    path.write_text(
        "姓名,编号,日期,上班,下班\n"
        "走了,B999,2026-12-02,,\n"
        "走了,B999,2026-12-03,09:00,18:00\n"
        "當日,B998,2026-12-01,,\n",
        encoding="utf-8",
    )
    from payroll.attendance import daka as daka_mod
    original = daka_mod._departed
    daka_mod._departed = lambda: ({"B999": date(2026, 12, 1), "B998": date(2026, 12, 1)}, {})
    try:
        punches = load_daka(path)
    finally:
        daka_mod._departed = original
    if ("走了", "2026-12-02") in punches or "走了" not in punches.get("__names__", ()):
        raise SystemExit(f"empty row after leaving was kept, or the real punch was dropped: {punches}")
    if punches.get(("走了", "2026-12-03"), {}).get("in") != "9:00":
        raise SystemExit("a punch after the leave date should stay")
    if ("當日", "2026-12-01") not in punches:
        raise SystemExit("an empty row on the leave date should stay")


def test_old_exports_are_skipped():
    home = scratch_dir("daka-backlog")
    os.environ["PAYROLL_HOME"] = str(home)
    try:
        inbox = home / "daka_inbox"
        inbox.mkdir()
        _csv(inbox, "daka_share_20261121_090000.csv", "甲,2026-11-03,09:00,North,18:00,North,,,,\n")
        _csv(inbox, "daka_share_20261121_170000.csv", "乙,2026-11-04,09:00,North,18:00,North,,,,\n")
        _csv(inbox, "daka_share_20261121_170500.csv", "丙,2026-11-05,09:00,North,18:00,North,,,,\n")
        _csv(inbox, "phone.csv", "丁,2026-11-06,09:00,North,18:00,North,,,,\n")
        file_inbox(inbox)
        text = parse_month("2026-11")["daka"].read_text(encoding="utf-8-sig")
        if "2026-11-03" in text:
            raise SystemExit("an export older than the latest run was filed")
        for day in ("2026-11-04", "2026-11-05", "2026-11-06"):
            if day not in text:
                raise SystemExit(f"{day} from the latest run or the phone was dropped")
    finally:
        os.environ.pop("PAYROLL_HOME", None)


def test_a_long_daka_note_does_not_stop_the_inbox():
    home = scratch_dir("daka-long")
    os.environ["PAYROLL_HOME"] = str(home)
    try:
        inbox = home / "daka_inbox"
        inbox.mkdir()
        _csv(inbox, "long.csv", '甲,2026-11-03,09:00,North,18:00,"' + ("x" * 200000) + '",,,,\n')
        file_inbox(inbox)
        text = parse_month("2026-11")["daka"].read_text(encoding="utf-8-sig")
        if "2026-11-03" not in text:
            raise SystemExit("a long punch note stopped the inbox")
    finally:
        os.environ.pop("PAYROLL_HOME", None)


def test_english_daka_export_is_filed_and_merged():
    home = scratch_dir("daka-english")
    os.environ["PAYROLL_HOME"] = str(home)
    try:
        inbox = home / "daka_inbox"
        inbox.mkdir()
        english_header = (
            "Name,Custom ID,Username,Date,Weekday,Shift Name,Scheduled In,In,In Place,In Location,Notes,"
            "Scheduled Out,Out,Out Place,Out Location,Notes,In,In Place,Out,Out Place\n"
        )
        (inbox / "english_first.csv").write_text(
            english_header
            + '"Alex","E001","u1","2026/12/2","W","","","8:46","ShopA","","","18:00","18:10","ShopA","","","","","",""\n',
            encoding="utf-8-sig",
        )
        filed = file_inbox(inbox)
        if "2026-12" not in filed["updated"] or filed["skipped"]:
            raise SystemExit(f"english export was not filed: {filed}")
        december = parse_month("2026-12")["daka"]
        first_line = december.read_text(encoding="utf-8-sig").splitlines()[0]
        if "姓名" not in first_line or "日期" not in first_line or "编号" not in first_line:
            raise SystemExit(f"english header was not translated: {first_line}")
        punches = load_daka(december)
        if punches.get(("Alex", "2026-12-02"), {}).get("in") != "8:46":
            raise SystemExit(f"load_daka missed english punch: {punches}")
        # Merge a Chinese export first, then an English update on top of it
        _csv(inbox, "zh.csv", "乙,2026-11-05,09:00,North,18:00,North,,,,\n")
        file_inbox(inbox)
        (inbox / "en_merge.csv").write_text(
            english_header
            + '"乙","E002","u2","2026/11/5","T","","","9:15","North","","","18:00","18:05","North","","","","","",""\n'
            + '"丙","E003","u3","2026/11/5","T","","","8:50","South","","","18:00","18:00","South","","","","","",""\n',
            encoding="utf-8-sig",
        )
        file_inbox(inbox)
        november = parse_month("2026-11")["daka"]
        nov_punches = load_daka(november)
        if nov_punches.get(("乙", "2026-11-05"), {}).get("in") != "9:15":
            raise SystemExit(f"english merge did not update existing row: {nov_punches}")
        if nov_punches.get(("丙", "2026-11-05"), {}).get("in") != "8:50":
            raise SystemExit(f"english merge dropped new row: {nov_punches}")
    finally:
        os.environ.pop("PAYROLL_HOME", None)


if __name__ == "__main__":
    test_split_merge_and_paid_month()
    test_old_exports_are_skipped()
    test_pull_failure_does_not_raise()
    test_export_now_offline_keeps_shared_status()
    test_a_second_inbox_is_filed()
    test_empty_rows_after_leaving_are_ignored()
    test_a_long_daka_note_does_not_stop_the_inbox()
    test_english_daka_export_is_filed_and_merged()
    print("daka inbox ok")
