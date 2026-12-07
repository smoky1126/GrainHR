"""Guardrails for GrainHR's package layering and live settings reload."""

import ast
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _imports_in(path):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.append(node.module)
    return found


def test_payroll_does_not_import_app_or_streamlit():
    bad = []
    for path in sorted((ROOT / "payroll").rglob("*.py")):
        for mod in _imports_in(path):
            if mod == "app" or mod.startswith("app.") or mod == "streamlit" or mod.startswith("streamlit."):
                bad.append((path.relative_to(ROOT).as_posix(), mod))
    assert not bad, f"payroll/ must stay free of app/ and streamlit: {bad}"


def test_payroll_core_does_not_import_higher_payroll_packages():
    bad = []
    for path in sorted((ROOT / "payroll" / "core").rglob("*.py")):
        for mod in _imports_in(path):
            if mod.startswith("payroll.") and not mod.startswith("payroll.core"):
                bad.append((path.relative_to(ROOT).as_posix(), mod))
    assert not bad, f"payroll/core/ must not import higher payroll subpackages: {bad}"


def test_early_pay_and_payout_views_have_no_cycle():
    early_imps = _imports_in(ROOT / "app" / "views" / "early_pay.py")
    assert not any(m == "app.views.payout" or m.startswith("app.views.payout.") for m in early_imps), (
        "app/views/early_pay.py should not import app/views/payout.py"
    )


def test_config_getters_pick_up_company_toml_changes():
    from payroll.core import config, settings

    tmp = config.scratch_dir("arch_config")
    toml_path = tmp / "company.toml"
    old_env = os.environ.get("PAYROLL_COMPANY")
    try:
        toml_path.write_text('[daka]\nserver = "host-a"\nremote = "/srv/a"\n', encoding="utf-8")
        os.environ["PAYROLL_COMPANY"] = str(toml_path)
        settings.load.cache_clear()
        assert config.daka_server() == "host-a"
        assert config.DAKA_REMOTE == "/srv/a"

        toml_path.write_text('[daka]\nserver = "host-b-updated"\nremote = "/srv/b/out"\n', encoding="utf-8")
        settings._stat_hold["at"] = 0.0
        assert config.daka_server() == "host-b-updated"
        assert config.DAKA_REMOTE == "/srv/b/out"
    finally:
        if old_env is None:
            os.environ.pop("PAYROLL_COMPANY", None)
        else:
            os.environ["PAYROLL_COMPANY"] = old_env
        settings.load.cache_clear()


if __name__ == "__main__":
    test_payroll_does_not_import_app_or_streamlit()
    test_payroll_core_does_not_import_higher_payroll_packages()
    test_early_pay_and_payout_views_have_no_cycle()
    test_config_getters_pick_up_company_toml_changes()
    print("architecture ok")
