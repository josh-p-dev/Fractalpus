"""Behavioral tests for Automatic Transmission defaults, onboarding, migration, and JEV key checks."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from fractalpus import polyglot_onboard

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = REPO_ROOT / "fractalpus.config.json"


def _load_script(name: str) -> ModuleType:
    path = REPO_ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_test_script_{name}", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load script module from {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


migrations = _load_script("migrations")
quick_onboard = _load_script("quick_onboard")

EXPECTED_SHIFT_BUDGETS: dict[str, Any] = {
    "yellow_steps": 75,
    "red_steps": 100,
    "yellow_turns": 15,
    "red_turns": 20,
    "yellow_context_pct": 0.25,
    "red_context_pct": 0.4,
    "yellow_age_hours": 1.0,
    "red_age_hours": 2.0,
    "yellow_transcript_mb": 1.0,
    "red_transcript_mb": 2.5,
    "pcp_rotation_compactions": 1,
    "red_compactions": 2,
}
EXPECTED_BY_LEVEL: dict[str, dict[str, int]] = {
    "L0": {"yellow_turns": 50, "red_turns": 60},
    "L1": {"yellow_turns": 15, "red_turns": 20},
    "L2": {"yellow_turns": 15, "red_turns": 20},
    "L3": {"yellow_turns": 15, "red_turns": 20},
}
EXPECTED_GEARS = ("eco", "cruise", "high", "overdrive")


def _assert_autotransmission_contract(cfg: dict[str, Any]) -> None:
    assert cfg["gear_state"]["auto_transmission"] is True
    assert cfg["gear_state"]["default"] == "cruise"
    assert cfg["gear_state"]["min_gear"] == "eco"
    assert cfg["gear_state"]["max_gear"] == "overdrive"
    assert cfg["adaptive_routing"]["mode"] == "active"
    assert cfg["jev"]["enabled"] is True
    assert cfg["jev"]["model"] == "jev-1.16.0"
    assert cfg["jev"]["live_hooks"]["route_model"] is True
    assert cfg["jev"]["live_hooks"]["done_audit"] is True
    assert cfg["models"]["role_overrides"] == {}

    gears = cfg["gears"]
    for gear_name in EXPECTED_GEARS:
        assert gear_name in gears
        assert gears[gear_name]["fanout_cap"] is None

    budgets = cfg["shift_budgets"]
    for key, expected in EXPECTED_SHIFT_BUDGETS.items():
        assert budgets[key] == expected, f"shift_budgets.{key}: {budgets.get(key)!r} != {expected!r}"
    for level, expected_pair in EXPECTED_BY_LEVEL.items():
        assert budgets["by_level"][level] == expected_pair


def _find_hydrogen_paths(node: Any, path: str = "$") -> list[str]:
    if path == "$.banned_models":
        return []
    hits: list[str] = []
    if isinstance(node, str) and "hydrogen" in node.lower():
        hits.append(f"{path}={node!r}")
    elif isinstance(node, dict):
        for k, v in node.items():
            hits.extend(_find_hydrogen_paths(v, f"{path}.{k}"))
    elif isinstance(node, list):
        for idx, item in enumerate(node):
            hits.extend(_find_hydrogen_paths(item, f"{path}[{idx}]"))
    return hits


def test_repo_config_autotransmission_defaults_and_halved_budgets() -> None:
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    _assert_autotransmission_contract(cfg)
    assert _find_hydrogen_paths(cfg) == []


def test_fresh_polyglot_onboard_emits_autotransmission_defaults(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    polyglot_onboard.apply_onboarding(tmp_path)

    ops_cfg_path = tmp_path / ".ops" / "fractalpus.json"
    assert ops_cfg_path.is_file()
    cfg = json.loads(ops_cfg_path.read_text(encoding="utf-8"))

    assert cfg["gear_state"]["auto_transmission"] is True
    assert cfg["adaptive_routing"]["mode"] == "active"
    assert cfg["jev"]["live_hooks"]["route_model"] is True
    assert cfg["models"]["role_overrides"] == {}
    for gear_name in EXPECTED_GEARS:
        assert gear_name in cfg["gears"]
        assert cfg["gears"][gear_name]["fanout_cap"] is None
    for key, expected in EXPECTED_SHIFT_BUDGETS.items():
        assert cfg["shift_budgets"][key] == expected
    for level, expected_pair in EXPECTED_BY_LEVEL.items():
        assert cfg["shift_budgets"]["by_level"][level] == expected_pair
    gi_lines = {ln.strip() for ln in (tmp_path / ".gitignore").read_text(encoding="utf-8").splitlines()}
    assert {".env", "*.local.json", ".ops/captures/"} <= gi_lines
    assert polyglot_onboard.ensure_ghost_hands_gitignore(tmp_path)["updated"] is False


def test_migrate_repo_config_upgrades_defaults_preserves_overrides_and_is_idempotent(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    legacy_cfg: dict[str, Any] = {
        "schema_version": "2.0",
        "org_name": "legacy-demo",
        "models": {
            "role_overrides": {"custom_role": "gemini-4-neon-high"},
        },
        "shift_budgets": {
            "yellow_steps": 160,
            "yellow_turns": 150,
            "yellow_age_hours": 6.5,
            "by_level": {"L0": {"yellow_turns": 300, "red_turns": 450}},
        },
        "gears": {
            "eco": {"fanout_cap": 3},
        },
    }
    cfg_path = ops_dir / "fractalpus.json"
    cfg_path.write_text(json.dumps(legacy_cfg, indent=2) + "\n", encoding="utf-8")

    first = migrations.migrate_repo_config(tmp_path, REPO_ROOT)
    assert first["changed"] is True

    migrated = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert migrated["gear_state"]["auto_transmission"] is True
    assert migrated["adaptive_routing"]["mode"] == "active"
    assert migrated["jev"]["live_hooks"]["route_model"] is True
    assert migrated["shift_budgets"]["yellow_steps"] == 75
    assert migrated["shift_budgets"]["yellow_turns"] == 15
    assert migrated["shift_budgets"]["by_level"]["L0"] == {"yellow_turns": 50, "red_turns": 60}
    assert migrated["gears"]["eco"]["fanout_cap"] is None

    # User customizations MUST be preserved
    assert migrated["models"]["role_overrides"] == {"custom_role": "gemini-4-neon-high"}
    assert migrated["shift_budgets"]["yellow_age_hours"] == 6.5

    second = migrations.migrate_repo_config(tmp_path, REPO_ROOT)
    assert second["changed"] is False


def test_jev_api_key_presence_check_never_leaks_secret(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret = "sk-" + "test-secret-do-not-leak-999"
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")

    monkeypatch.delenv("JEV_API_KEY", raising=False)
    missing_check = polyglot_onboard.check_jev_api_key_presence()
    missing_dry = quick_onboard.quick_onboard_repo(tmp_path, dry_run=True)
    missing_io = capsys.readouterr()
    assert missing_check["configured"] is False
    assert missing_dry["jev_api_key_configured"] is False
    assert secret not in json.dumps(missing_check) + json.dumps(missing_dry) + missing_io.out + missing_io.err

    monkeypatch.setenv("JEV_API_KEY", secret)
    present_check = polyglot_onboard.check_jev_api_key_presence()
    present_dry = quick_onboard.quick_onboard_repo(tmp_path, dry_run=True)
    present_io = capsys.readouterr()
    assert present_check["configured"] is True
    assert present_dry["jev_api_key_configured"] is True
    assert secret not in json.dumps(present_check) + json.dumps(present_dry) + present_io.out + present_io.err
