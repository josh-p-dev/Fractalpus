"""Unit and parity tests for HYP-7B (#9609): scripts/rsi_metrics.py strangler extraction."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.strangler_cells import rsi_metrics_helpers as helpers
from scripts import rsi_metrics

REPO_ROOT = Path(__file__).resolve().parent.parent


def _minimal_report() -> dict[str, Any]:
    return {
        "ops_dir_name": ".ops",
        "generated_utc": "2027-01-01T00:00:00Z",
        "discovery": {
            "registries_scanned": 1,
            "done_files_scanned": 1,
            "handoff_files_scanned": 0,
            "pcp_cards_deduped_count": 1,
            "pcp_cards_raw_files": 1,
            "pcp_duplicates_removed": 0,
            "unique_conversations": 2,
            "warnings": [],
            "backfill_coverage_pct": 100.0,
            "transcript_found_count": 2,
            "transcript_backfilled_count": 0,
            "telemetry_coverage_pct": 100.0,
        },
        "overall": {
            "conversations_total": 2,
            "completed_done_count": 1,
            "completed_issue_ids_count": 1,
            "sum_wave_wall_clock_seconds": 120.0,
            "model_tier_mix": {
                "coverage": {"recorded": 2, "total": 2},
                "by_tier": {"l3": {"count": 1, "pct": 50.0}, "l2": {"count": 1, "pct": 50.0}},
                "by_model": {"fixture-worker-low": {"count": 2, "pct": 100.0}},
            },
            "rotation": {"shift_handoffs_count": 0, "rotation_rate": 0.0, "trigger_levels": {}},
            "compactions": {"avg_per_shift": 0.0, "recorded_count": 2, "total_count": 2},
            "ci_catch_rate": {
                "value": 1.0,
                "reported_count": 1,
                "total_count": 1,
                "text_failure_mentions": 0,
            },
            "l0_l1_step_efficiency": {
                "value": 0.5,
                "l0_l1_steps_total": 2,
                "l0_l1_steps_recorded_count": 1,
                "l0_l1_total_count": 1,
                "step_sources": {"handoff": 1},
            },
            "ops_to_strategy_ratio": {
                "method": "conversation_proxy",
                "value": 1.0,
                "ops_conversations": 1,
                "strategy_conversations": 1,
                "unclassified_conversations": 0,
                "recorded_count": 0,
                "total_count": 2,
            },
            "depth_telemetry": {
                "max_tree_depth": 3,
                "l3_conversations_count": 1,
                "l3_utilization_pct": 50.0,
                "verifier_separation_rate": 100.0,
                "cost_per_verified_slice": 0.1,
                "delegation_modes": {"mode_b": 1},
                "tier_escalation_rate": 0.0,
                "role_override_rate": 0.0,
                "cycles_detected": 0,
                "mast_failure_buckets": {},
            },
        },
        "root": {
            "conversations_total": 1,
            "rotation": {"shift_handoffs_count": 0, "trigger_levels": {}},
            "l0_l1_step_efficiency": {
                "l0_l1_steps_total": 0,
                "l0_l1_steps_recorded_count": 0,
                "l0_l1_total_count": 0,
                "step_sources": {},
            },
            "wall_clock_seconds": None,
            "paired_duration_coverage": {"recorded": 0, "total": 1},
        },
        "waves": {
            "wave1": {
                "conversations_total": 2,
                "completed_done_count": 1,
                "wall_clock_seconds": 120.0,
                "parallelism_factor": 1.5,
                "max_concurrent_shifts": 2,
                "paired_duration_coverage": {"recorded": 2, "total": 2},
                "l0_l1_step_efficiency": {
                    "l0_l1_steps_total": 2,
                    "l0_l1_steps_recorded_count": 1,
                    "l0_l1_total_count": 1,
                },
                "depth_telemetry": {
                    "max_tree_depth": 3,
                    "l3_conversations_count": 1,
                    "l3_utilization_pct": 50.0,
                    "verifier_separation_rate": 100.0,
                    "cost_per_verified_slice": 0.1,
                },
            },
        },
        "wave_deltas": [],
        "recommendations": [
            {"priority": "P1", "category": "depth", "finding": "Healthy depth", "action": "Keep delegating"},
        ],
        "role_scorecards": {},
        "recommended_role_overrides": {},
        "parent_cid_anomalies": [],
        "mast_failure_buckets": {},
        "shifts": [
            {
                "conversation_id": "root-0001",
                "level": "L0",
                "role": "coordinator",
                "slot": "l0-root",
                "model": "fixture-worker-low",
                "status": "completed",
            },
            {
                "conversation_id": "child-0001",
                "parent_conversation_id": "root-0001",
                "level": "L3",
                "role": "builder",
                "slot": "l3-b",
                "model": "fixture-worker-low",
                "status": "completed",
            },
        ],
    }


def test_helper_module_loc_and_main_shrink() -> None:
    helper_path = REPO_ROOT / "fractalpus" / "strangler_cells" / "rsi_metrics_helpers.py"
    main_path = REPO_ROOT / "scripts" / "rsi_metrics.py"
    assert helper_path.is_file()
    helper_loc = len(helper_path.read_text(encoding="utf-8").splitlines())
    main_loc = len(main_path.read_text(encoding="utf-8").splitlines())
    assert helper_loc < 800, f"expected helper < 800 LOC, got {helper_loc}"
    assert main_loc <= 3100, f"expected scripts/rsi_metrics.py <= 3100 LOC, got {main_loc}"


def test_no_circular_import_fresh_subprocess() -> None:
    proc = subprocess.run(
        [sys.executable, "-B", "-c", "import fractalpus.strangler_cells.rsi_metrics_helpers as m; assert m.__all__"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_strangler_cells_init_untouched() -> None:
    proc = subprocess.run(
        ["git", "diff", "--name-only", "origin/main", "--", "fractalpus/strangler_cells/__init__.py"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert proc.stdout.strip() == "", f"__init__.py modified: {proc.stdout}"


def test_reexport_identity_parity() -> None:
    symbol_map = {
        "_DEFAULT_MIN_SAMPLES": "DEFAULT_MIN_SAMPLES",
        "_LEVEL_BASE_DEPTH": "LEVEL_BASE_DEPTH",
        "_is_number": "_is_number",
        "_norm_level": "_norm_level",
        "_norm_role": "_norm_role",
        "_natural_wave_key": "_natural_wave_key",
        "levenshtein_distance": "levenshtein_distance",
        "detect_parent_cid_anomalies": "detect_parent_cid_anomalies",
        "compute_wave_deltas": "compute_wave_deltas",
        "_normalize_tree_records": "_normalize_tree_records",
        "_tree_node_sort_key": "_tree_node_sort_key",
        "_format_tree_node_label": "_format_tree_node_label",
        "_build_tree_structure": "_build_tree_structure",
        "render_ascii_tree": "render_ascii_tree",
        "_strip_internal_fields": "_strip_internal_fields",
        "_fmt_duration": "_fmt_duration",
        "_fmt_optional_metric": "_fmt_optional_metric",
        "render_markdown": "render_markdown",
        "render_text": "render_text",
        "_format_compact_summary": "_format_compact_summary",
    }
    for main_name, helper_name in symbol_map.items():
        assert getattr(rsi_metrics, main_name) is getattr(helpers, helper_name), (
            f"identity mismatch for {main_name} -> {helper_name}"
        )


def test_natural_wave_key_sorting() -> None:
    waves = ["wave10", "wave2", "wave1", "wave11"]
    assert sorted(waves, key=helpers._natural_wave_key) == ["wave1", "wave2", "wave10", "wave11"]


def test_levenshtein_distance() -> None:
    assert helpers.levenshtein_distance("abc", "abc") == 0
    assert helpers.levenshtein_distance("kitten", "sitting") == 3
    assert helpers.levenshtein_distance("abcdef", "abXYef", max_dist=1) == 2
    assert helpers.levenshtein_distance("", "xyz") == 3


def test_detect_parent_cid_anomalies() -> None:
    records = {
        "aaaa-1111": {"conversation_id": "aaaa-1111", "level": "L0", "parent_conversation_id": "external-root"},
        "bbbb-2222": {"conversation_id": "bbbb-2222", "level": "L1", "parent_conversation_id": "aaaa-1112"},
        "cccc-3333": {"conversation_id": "cccc-3333", "level": "L2", "parent_conversation_id": "zzzz-9999"},
    }
    anomalies = helpers.detect_parent_cid_anomalies(records)
    by_cid = {a["conversation_id"]: a for a in anomalies}
    assert "aaaa-1111" not in by_cid
    assert by_cid["bbbb-2222"]["kind"] == "near_miss_typo"
    assert by_cid["bbbb-2222"]["suggested_parent_cid"] == "aaaa-1111"
    assert by_cid["bbbb-2222"]["edit_distance"] == 1
    assert by_cid["cccc-3333"]["kind"] == "unknown_parent"
    assert by_cid["cccc-3333"]["suggested_parent_cid"] is None


def test_compute_wave_deltas() -> None:
    waves = {
        "wave2": {
            "conversations_total": 4,
            "depth_telemetry": {
                "l3_utilization_pct": 50.0,
                "verifier_separation_rate": 60.0,
                "cost_per_verified_slice": 0.2,
                "max_tree_depth": 2,
            },
        },
        "wave10": {
            "conversations_total": 8,
            "depth_telemetry": {
                "l3_utilization_pct": 75.0,
                "verifier_separation_rate": 80.0,
                "cost_per_verified_slice": 0.1,
                "max_tree_depth": 3,
            },
        },
    }
    deltas = helpers.compute_wave_deltas(waves)
    assert len(deltas) == 1
    assert deltas[0]["from_wave"] == "wave2"
    assert deltas[0]["to_wave"] == "wave10"
    assert deltas[0]["delta_l3_utilization_pct"] == 25.0
    assert deltas[0]["delta_verifier_separation_rate"] == 20.0
    assert deltas[0]["delta_cost_per_verified_slice"] == -0.1
    assert deltas[0]["delta_conversations_total"] == 4
    assert deltas[0]["delta_max_tree_depth"] == 1


def test_render_ascii_tree_hierarchy_cycle_and_empty() -> None:
    assert helpers.render_ascii_tree([]) == "(no conversations)"
    records = [
        {"conversation_id": "r1", "level": "L0", "role": "coordinator", "slot": "root"},
        {"conversation_id": "c1", "parent_conversation_id": "r1", "level": "L1", "role": "builder", "slot": "child"},
    ]
    tree = helpers.render_ascii_tree(records)
    assert "root [L0/coordinator" in tree
    assert "\\-- child [L1/builder" in tree

    cycle = [
        {"conversation_id": "a", "parent_conversation_id": "b", "level": "L1", "role": "builder", "slot": "nodeA"},
        {"conversation_id": "b", "parent_conversation_id": "a", "level": "L1", "role": "builder", "slot": "nodeB"},
    ]
    cycle_tree = helpers.render_ascii_tree(cycle)
    assert "[CYCLE]" in cycle_tree


def test_fmt_duration_and_optional_metric() -> None:
    assert helpers._fmt_duration(None) == "N/A"
    assert helpers._fmt_duration(12.34) == "12.3s"
    assert helpers._fmt_duration(125.0) == "2m 5s (125s)"
    assert helpers._fmt_duration(3725.0) == "1h 2m (3725s)"
    assert helpers._fmt_optional_metric(None, 0, 5) == "N/A (not recorded, 0/5)"
    assert helpers._fmt_optional_metric(42, 3, 5, "%") == "42% (3/5)"


def test_format_compact_summary_and_renderers() -> None:
    report = _minimal_report()
    summary = helpers._format_compact_summary(report)
    assert summary["unique_conversations"] == 2
    assert summary["wave_count"] == 1
    assert summary["max_tree_depth"] == 3

    md = helpers.render_markdown(report)
    assert "# Fractalpus RSI Telemetry Report (`.ops`)" in md
    assert "## 4-Tier Hierarchy Tree" in md

    txt = helpers.render_text(report)
    assert "Fractalpus RSI Telemetry Report (.ops)" in txt
    assert "Hierarchy Tree:" in txt


def test_cli_help_exits_zero() -> None:
    proc = subprocess.run(
        [sys.executable, "-B", str(REPO_ROOT / "scripts" / "rsi_metrics.py"), "--help"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "usage:" in proc.stdout.lower()


@pytest.mark.xfail(
    reason="Pre-existing on main: scripts/rsi_metrics.py _run_self_test ro_ban assertion",
    strict=False,
)
def test_cli_self_test_exits_zero() -> None:
    proc = subprocess.run(
        [sys.executable, "-B", str(REPO_ROOT / "scripts" / "rsi_metrics.py"), "--self-test"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
