import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pandas as pd

from app.context import _blocked
from app.state import problem_people
from payroll.pay.payroll import owner_rows


def _draft(owner_value):
    return pd.DataFrame([
        {
            "staff_id": "S1", "slip_name": "老闆", "book": "bg", "review": "遲到 20 分鐘",
            "ot_suggest": "27/11 1小時", "ot_text": "", "approved": "", "pay_this": True,
            "owner_pay": owner_value,
        },
        {
            "staff_id": "S2", "slip_name": "同事", "book": "bg", "review": "遲到 20 分鐘",
            "ot_suggest": "", "ot_text": "", "approved": "", "pay_this": True,
            "owner_pay": False,
        },
    ])


def main():
    for stored in (True, "True", 1, "1"):
        draft = _draft(stored)
        listed = set(problem_people(draft)["staff_id"])
        if listed != {"S2"}:
            raise SystemExit(f"owner_pay={stored!r}: 審核 lists {sorted(listed)}, expected only S2")
        blocked = set(_blocked(draft, "bg")["staff_id"])
        if blocked != {"S2"}:
            raise SystemExit(f"owner_pay={stored!r}: 出糧 waits for {sorted(blocked)}, expected only S2")
    for stored in (False, "False", 0, "", float("nan"), None):
        if owner_rows(_draft(stored)).iloc[0]:
            raise SystemExit(f"owner_pay={stored!r} was read as an owner")
    old = _draft(True).drop(columns=["owner_pay"])
    if set(problem_people(old)["staff_id"]) != {"S1", "S2"}:
        raise SystemExit("a draft saved before owner_pay existed should still list everyone")
    print("owner pay ok")


if __name__ == "__main__":
    main()
