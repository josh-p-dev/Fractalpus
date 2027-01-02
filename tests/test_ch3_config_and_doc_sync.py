"""Regression tests for CH-3 (#8390): config obsolete key removal & doc sync."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_config_removes_obsolete_sniper_max_files() -> None:
    cfg_path = REPO_ROOT / "fractalpus.config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))

    assert cfg.get("schema_version") == "1.0"
    assert "sniper_max_files" not in cfg.get("topology", {})
    assert "sniper_max_files" not in cfg.get("adaptive_topology", {})
    assert cfg.get("shift_budgets", {}).get("context_first_when_tokens_present") is False


def test_config_passes_loader_validation() -> None:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    try:
        import config_loader

        loaded = config_loader.load_config(cwd=REPO_ROOT, plugin_root=REPO_ROOT)
    finally:
        if str(REPO_ROOT / "scripts") in sys.path:
            sys.path.remove(str(REPO_ROOT / "scripts"))

    assert isinstance(loaded, dict)
    assert loaded.get("schema_version") == "1.0"
    assert loaded.get("shift_budgets", {}).get("context_first_when_tokens_present") is False


def _collect_dict_keys(obj: object) -> set[str]:
    keys: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            keys.add(str(k))
            keys.update(_collect_dict_keys(v))
    elif isinstance(obj, list):
        for item in obj:
            keys.update(_collect_dict_keys(item))
    return keys


def test_config_shift_budgets_and_no_nested_sniper_max_files() -> None:
    cfg_path = REPO_ROOT / "fractalpus.config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))

    assert "sniper_max_files" not in _collect_dict_keys(cfg)

    budgets = cfg.get("shift_budgets", {})
    assert isinstance(budgets, dict)
    for key in ("yellow_turns", "red_turns", "yellow_steps", "red_steps", "pcp_rotation_compactions"):
        value = budgets.get(key)
        assert isinstance(value, int) and not isinstance(value, bool) and value > 0
    assert budgets["yellow_turns"] < budgets["red_turns"]
    assert budgets["yellow_steps"] < budgets["red_steps"]
    assert budgets.get("context_first_when_tokens_present") is False


def test_check_public_hygiene_passes_cleanly() -> None:
    proc = subprocess.run(
        [sys.executable, "-B", str(REPO_ROOT / "scripts" / "check_public_hygiene.py")],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert "PASS" in proc.stdout
    assert "sniper_max_files" not in proc.stdout
    assert "[ERROR]" not in proc.stdout
    assert "[FAIL]" not in proc.stdout
