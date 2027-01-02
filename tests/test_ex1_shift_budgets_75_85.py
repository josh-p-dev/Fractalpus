"""Tests for YX-1 (#7705): SSOT 75%/85% Context-First shift budgets & upgrade auto-migration."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.commands.cli_cells._config_defaults import _FALLBACK_DEFAULT_CONFIG
from fractalpus.docs_sync import s0_facts
from fractalpus.organ_probes.holdout_arena_shift_budgets import _check_shift_budgets
from fractalpus.polyglot_onboard import DEFAULT_SHIFT_BUDGETS_CONFIG as POLYGLOT_SB
from hooks import shift_staleness_guard
from scripts import config_loader, migrations, quick_onboard

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_shipped_config() -> dict[str, Any]:
    return json.loads((REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8-sig"))


def test_ssot_shift_budgets_75_85_defaults() -> None:
    shipped = _load_shipped_config()
    sb = shipped["shift_budgets"]
    assert sb["yellow_context_pct"] == 0.75
    assert sb["red_context_pct"] == 0.85
    assert sb["context_first_when_tokens_present"] is True
    assert sb["yellow_turns"] == 600
    assert sb["red_turns"] == 800
    assert sb["yellow_steps"] == 3500
    assert sb["red_steps"] == 4500
    assert sb["yellow_transcript_mb"] == 16.0
    assert sb["red_transcript_mb"] == 24.0
    assert sb["pcp_rotation_compactions"] == 2
    assert sb["red_compactions"] == 3
    assert sb["max_pcp_chars"] == 32768
    assert sb["max_current_chars"] == 16384
    assert sb["max_pins_block_chars"] == 6400
    assert sb["max_single_pin_chars"] == 1600
    assert shipped["graveyard"]["inject_max_chars"] == 16384
    assert shipped["topology"].get("sniper_max_files") is None
    assert "**/implementation_plan.md" in shipped["topology"]["allowed_coordinator_edit_globs"]
    assert "**/walkthrough.md" in shipped["topology"]["allowed_coordinator_edit_globs"]
    assert "**/.gemini/antigravity/brain/**" in shipped["topology"]["allowed_coordinator_edit_globs"]

    cl_sb = config_loader._FALLBACK_DEFAULTS["shift_budgets"]
    assert cl_sb["yellow_context_pct"] == 0.55
    assert cl_sb["red_context_pct"] == 0.70
    assert cl_sb["context_first_when_tokens_present"] is False
    assert config_loader.DEFAULT_OPERATIONAL_CAPS["default_tool_spool_threshold_bytes"] == 65536
    assert config_loader.DEFAULT_OPERATIONAL_CAPS["unbranched_cmd_steps_limit"] == 25

    cli_sb = _FALLBACK_DEFAULT_CONFIG["shift_budgets"]
    assert cli_sb["yellow_context_pct"] == 0.55
    assert cli_sb["red_context_pct"] == 0.70
    assert cli_sb["context_first_when_tokens_present"] is False

    facts_sb = s0_facts._read_config_defaults(REPO_ROOT)["shift_budgets"]
    assert facts_sb["yellow_context_pct"] == 0.75
    assert facts_sb["red_context_pct"] == 0.85


def test_fresh_downstream_onboarding_defaults() -> None:
    for sb in (quick_onboard.DEFAULT_SHIFT_BUDGETS_CONFIG, POLYGLOT_SB):
        if sb is POLYGLOT_SB:
            assert sb["yellow_context_pct"] == 0.55
            assert sb["red_context_pct"] == 0.70
            assert sb["context_first_when_tokens_present"] is False
            assert sb["yellow_turns"] == 180
            assert sb["red_turns"] == 280
            assert sb["yellow_steps"] == 450
            assert sb["red_steps"] == 700
            assert sb["yellow_transcript_mb"] == 1.2
            assert sb["red_transcript_mb"] == 2.0
            assert sb["pcp_rotation_compactions"] == 1
            assert sb["red_compactions"] == 1
        else:
            assert sb["yellow_context_pct"] == 0.75
            assert sb["red_context_pct"] == 0.85
            assert sb["context_first_when_tokens_present"] is True
            assert sb["yellow_turns"] == 600
            assert sb["red_turns"] == 800
            assert sb["yellow_steps"] == 3500
            assert sb["red_steps"] == 4500
            assert sb["yellow_transcript_mb"] == 16.0
            assert sb["red_transcript_mb"] == 24.0
            assert sb["pcp_rotation_compactions"] == 2
            assert sb["red_compactions"] == 3
        assert "by_level" not in sb


def test_migrate_repo_config_upgrades_legacy_defaults_and_is_idempotent(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    cfg_path = ops / "fractalpus.json"
    legacy_cfg = {
        "schema_version": "1.0",
        "shift_budgets": {
            "yellow_context_pct": 0.32,
            "red_context_pct": 0.40,
            "yellow_turns": 15,
            "red_turns": 48,
            "yellow_steps": 900,
            "red_steps": 1050,
            "yellow_transcript_mb": 1.5,
            "red_transcript_mb": 2.5,
            "pcp_rotation_compactions": 1,
            "red_compactions": 1,
            "max_pcp_chars": 8192,
            "max_current_chars": 4096,
            "by_level": {
                "L0": {"yellow_turns": 150, "red_turns": 175, "yellow_steps": 900, "red_steps": 1050},
            },
        },
        "topology": {
            "allowed_coordinator_edit_globs": [".ops/**"],
        },
    }
    cfg_path.write_text(json.dumps(legacy_cfg, indent=2), encoding="utf-8")

    r1 = migrations.migrate_repo_config(tmp_path, REPO_ROOT)
    assert r1["changed"] is True
    migrated = json.loads(cfg_path.read_text(encoding="utf-8"))
    sb = migrated["shift_budgets"]
    assert sb["yellow_context_pct"] == 0.75
    assert sb["red_context_pct"] == 0.85
    assert sb["context_first_when_tokens_present"] is True
    assert sb["yellow_turns"] == 600
    assert sb["red_turns"] == 800
    assert sb["yellow_steps"] == 3500
    assert sb["red_steps"] == 4500
    assert sb["yellow_transcript_mb"] == 16.0
    assert sb["red_transcript_mb"] == 24.0
    assert sb["pcp_rotation_compactions"] == 2
    assert sb["red_compactions"] == 3
    assert sb["max_pcp_chars"] == 32768
    assert sb["max_current_chars"] == 16384
    assert sb["by_level"]["L0"]["yellow_turns"] == 600
    assert "**/implementation_plan.md" in migrated["topology"]["allowed_coordinator_edit_globs"]
    assert "**/walkthrough.md" in migrated["topology"]["allowed_coordinator_edit_globs"]

    # Second run must be a no-op (idempotent)
    r2 = migrations.migrate_repo_config(tmp_path, REPO_ROOT)
    assert r2["changed"] is False


def test_migrate_user_global_config_preserves_custom_overrides(tmp_path: Path) -> None:
    user_cfg = tmp_path / "config.json"
    user_cfg.write_text(
        json.dumps(
            {
                "shift_budgets": {
                    "yellow_context_pct": 0.60,
                    "red_context_pct": 0.90,
                    "yellow_turns": 400,
                    "red_turns": 175,
                    "pcp_rotation_compactions": 1,
                }
            }
        ),
        encoding="utf-8",
    )
    report = migrations.migrate_user_global_config(user_cfg)
    assert report["changed"] is True
    after = json.loads(user_cfg.read_text(encoding="utf-8"))["shift_budgets"]
    # Genuine custom overrides preserved
    assert after["yellow_context_pct"] == 0.60
    assert after["red_context_pct"] == 0.90
    assert after["yellow_turns"] == 400
    # Legacy untouched defaults upgraded
    assert after["red_turns"] == 800
    assert after["pcp_rotation_compactions"] == 2
    assert after["context_first_when_tokens_present"] is True

    # Idempotent re-run
    assert migrations.migrate_user_global_config(user_cfg)["changed"] is False


def test_context_first_and_non_sticky_zone_reeval() -> None:
    cfg = _load_shipped_config()
    cfg["shift_budgets"]["context_first_when_tokens_present"] = True
    thresholds = config_loader.resolve_shift_budgets(cfg=cfg)

    # Active union policy (AHC-1 #9745): high transcript_mb triggers YELLOW even when
    # has_token_total=True and context_first_when_tokens_present=True (no blindspot).
    zone, reasons = shift_staleness_guard.evaluate_staleness(
        initial_num_steps=1200,
        transcript_stats={
            "has_transcript": 1.0,
            "has_token_total": 1.0,
            "real_turns": 300.0,
            "approx_tokens": 300_000.0,
            "size_mb": 18.0,
            "compactions": 0.0,
        },
        thresholds=thresholds,
    )
    assert zone == "yellow", f"expected yellow under active union, got {zone} ({reasons})"
    assert any("transcript=18.0MB >= 16.0MB" in r for r in reasons), reasons

    # 75% context -> yellow
    zone_y, _ = shift_staleness_guard.evaluate_staleness(
        initial_num_steps=100,
        transcript_stats={
            "has_transcript": 1.0,
            "has_token_total": 1.0,
            "real_turns": 50.0,
            "approx_tokens": 750_000.0,
            "size_mb": 1.0,
            "compactions": 0.0,
        },
        thresholds=thresholds,
    )
    assert zone_y == "yellow"

    # 85% context -> red
    zone_r, _ = shift_staleness_guard.evaluate_staleness(
        initial_num_steps=100,
        transcript_stats={
            "has_transcript": 1.0,
            "has_token_total": 1.0,
            "real_turns": 50.0,
            "approx_tokens": 850_000.0,
            "size_mb": 1.0,
            "compactions": 0.0,
        },
        thresholds=thresholds,
    )
    assert zone_r == "red"

    # Non-sticky: dropping back to 40% returns cleanly to green
    zone_back, _ = shift_staleness_guard.evaluate_staleness(
        initial_num_steps=100,
        transcript_stats={
            "has_transcript": 1.0,
            "has_token_total": 1.0,
            "real_turns": 50.0,
            "approx_tokens": 400_000.0,
            "size_mb": 1.0,
            "compactions": 0.0,
        },
        thresholds=thresholds,
    )
    assert zone_back == "green"


def test_holdout_arena_probe_uses_behavioral_invariants() -> None:
    shipped = _load_shipped_config()
    assert _check_shift_budgets(shipped, "shipped") == []

    bad = {"shift_budgets": {"yellow_context_pct": 0.85, "red_context_pct": 0.75}}
    assert _check_shift_budgets(bad, "bad")


def test_resolve_context_window_tokens_dynamic() -> None:
    assert config_loader.resolve_context_window_tokens(config_loader.MODEL_SLUG_GEMINI_4_NEON_XHIGH) >= 1_000_000
    assert config_loader.resolve_context_window_tokens("deepseek/deepseek-v4.1-flash-1214") >= 1_048_576
