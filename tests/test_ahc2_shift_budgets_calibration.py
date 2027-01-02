"""Regression & adversarial tests for AHC-2 calibrated shift_budgets (#9746)."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.autopilot.shift_staleness_watchdog import (
    _FALLBACK_SHIFT_BUDGETS,
    load_shift_budget_thresholds,
    run_shift_staleness_watchdog,
)
from fractalpus.commands.cli_cells._config_defaults import _FALLBACK_DEFAULT_CONFIG
from fractalpus.organ_probes.holdout_arena_shift_budgets import _check_shift_budgets
from fractalpus.polyglot_onboard import DEFAULT_SHIFT_BUDGETS_CONFIG

REPO_ROOT = Path(__file__).resolve().parent.parent

CALIBRATED_SHIFT_BUDGETS: dict[str, Any] = {
    "yellow_steps": 450,
    "red_steps": 700,
    "yellow_turns": 180,
    "red_turns": 280,
    "yellow_age_hours": 1.5,
    "red_age_hours": 2.5,
    "yellow_transcript_mb": 1.2,
    "red_transcript_mb": 2.0,
    "yellow_context_pct": 0.55,
    "red_context_pct": 0.70,
    "pcp_rotation_compactions": 1,
    "red_compactions": 1,
    "context_first_when_tokens_present": False,
}

WATCHDOG_KEYS: tuple[str, ...] = (
    "yellow_age_hours",
    "red_age_hours",
    "pcp_rotation_compactions",
    "red_compactions",
)

OWNED_PATHS: tuple[str, ...] = (
    "fractalpus.config.json",
    "fractalpus/commands/cli_cells/_config_defaults.py",
    "fractalpus/polyglot_onboard.py",
    "fractalpus/autopilot/shift_staleness_watchdog.py",
    "tests/test_ahc2_shift_budgets_calibration.py",
)

_INVENTED_CAP_RE = re.compile(
    r"\b(?:"
    + "HARD_CAP_[A-Z0-9_]+|"
    + "MAX_" + "WORKERS|"
    + "MAX_" + "TABS|"
    + "clamp_[a-z0-9_]*concurrency"
    + r")\b"
)
_HOST_PATH_RE = re.compile(r"(?:[A-Za-z]:\\Users\\|/Users/)")


def _load_shipped_config() -> dict[str, Any]:
    cfg_path = REPO_ROOT / "fractalpus.config.json"
    return json.loads(cfg_path.read_text(encoding="utf-8"))


def _assert_matches_calibrated(mapping: dict[str, Any], label: str) -> None:
    for key, expected in CALIBRATED_SHIFT_BUDGETS.items():
        assert key in mapping, f"{label} missing key {key!r}"
        actual = mapping[key]
        if isinstance(expected, bool):
            assert actual is expected, f"{label}.{key}={actual!r} != {expected!r}"
        else:
            assert actual == expected, f"{label}.{key}={actual!r} != {expected!r}"
            assert not isinstance(actual, bool), f"{label}.{key} must not be bool"


def test_all_four_sources_match_calibrated_shift_budgets() -> None:
    defaults_sb = _FALLBACK_DEFAULT_CONFIG["shift_budgets"]
    onboard_sb = DEFAULT_SHIFT_BUDGETS_CONFIG
    watchdog_sb = _FALLBACK_SHIFT_BUDGETS

    from scripts import config_loader

    loader_sb = config_loader._FALLBACK_DEFAULTS["shift_budgets"]

    _assert_matches_calibrated(defaults_sb, "_config_defaults._FALLBACK_DEFAULT_CONFIG")
    _assert_matches_calibrated(onboard_sb, "polyglot_onboard.DEFAULT_SHIFT_BUDGETS_CONFIG")
    _assert_matches_calibrated(watchdog_sb, "shift_staleness_watchdog._FALLBACK_SHIFT_BUDGETS")
    _assert_matches_calibrated(loader_sb, "config_loader._FALLBACK_DEFAULTS")


def test_watchdog_fallback_thresholds_without_config_file(tmp_path: Path) -> None:
    loaded = load_shift_budget_thresholds(tmp_path)
    for key in WATCHDOG_KEYS:
        assert loaded[key] == CALIBRATED_SHIFT_BUDGETS[key], (
            f"load_shift_budget_thresholds.{key}={loaded[key]!r} "
            f"!= {CALIBRATED_SHIFT_BUDGETS[key]!r}"
        )


def test_holdout_arena_shift_budgets_probe_passes_all_sources() -> None:
    shipped_cfg = _load_shipped_config()
    sources = (
        ("shipped", shipped_cfg),
        ("config_defaults", _FALLBACK_DEFAULT_CONFIG),
        ("polyglot_onboard", {"shift_budgets": DEFAULT_SHIFT_BUDGETS_CONFIG}),
        ("watchdog_fallback", {"shift_budgets": _FALLBACK_SHIFT_BUDGETS}),
    )
    for label, cfg in sources:
        violations = _check_shift_budgets(cfg, label)
        assert violations == [], f"{label} failed _check_shift_budgets: {violations}"


def test_user_override_merges_over_calibrated_defaults(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    override_payload = {
        "shift_budgets": {
            "yellow_age_hours": 3.0,
            "red_compactions": 4,
        }
    }
    (ops_dir / "fractalpus.json").write_text(
        json.dumps(override_payload, indent=2),
        encoding="utf-8",
    )

    merged = load_shift_budget_thresholds(tmp_path)
    assert merged["yellow_age_hours"] == 3.0
    assert merged["red_age_hours"] == 2.5
    assert merged["pcp_rotation_compactions"] == 1
    assert merged["red_compactions"] == 4


def test_watchdog_triggers_on_calibrated_watermarks(tmp_path: Path) -> None:
    now = datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc)
    shifts = [
        {"cid": "shift-green", "level": "l1", "compactions": 0, "age_hours": 1.0},
        {"cid": "shift-yellow-age", "level": "l1", "compactions": 0, "age_hours": 1.5},
        {"cid": "shift-red-age", "level": "l0", "compactions": 0, "age_hours": 2.5},
        {"cid": "shift-red-compact", "level": "l0", "compactions": 1, "age_hours": 0.2},
    ]
    result = run_shift_staleness_watchdog(
        tmp_path,
        shifts=shifts,
        now_utc=now,
        dry_run=True,
    )
    by_cid = {alert["cid"]: alert["severity"] for alert in result["alerts"]}
    assert "shift-green" not in by_cid
    assert by_cid["shift-yellow-age"] == "yellow"
    assert by_cid["shift-red-age"] == "red"
    assert by_cid["shift-red-compact"] == "red"


def test_owned_files_have_no_invented_caps_or_host_paths() -> None:
    self_rel = "tests/test_ahc2_shift_budgets_calibration.py"
    for rel in OWNED_PATHS:
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        if rel == self_rel:
            continue
        cap_hits = _INVENTED_CAP_RE.findall(text)
        assert not cap_hits, f"{rel} contains invented cap identifiers: {cap_hits}"
        path_hits = _HOST_PATH_RE.findall(text)
        assert not path_hits, f"{rel} contains machine-local host paths: {path_hits}"
