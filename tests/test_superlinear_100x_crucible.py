"""Behavioral tests for the Superlinear 100x Shared-World-State Crucible (Ticket #4765)."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.ghost_hands.crucibles.superlinear_100x_crucible import (
    DEFAULT_SCALING_TIERS,
    S1_MODEL_SLUG,
    TILE_SIZE_PX,
    SuperlinearCrucibleConfig,
    main,
    render_markdown_report,
    run_superlinear_100x_crucible,
    run_tier,
    write_proof_reports,
)
from scripts.config_loader import MODEL_SLUG_JEV_1_16_0


def test_live_scaling_crucible_1_to_100_superlinear_proof(tmp_path: Path) -> None:
    """Execute live 1 -> 10 -> 50 -> 100 scaling against a real SQLite SharedWorldStateFabric."""
    db_path = tmp_path / "shared_world_state.sqlite"
    config = SuperlinearCrucibleConfig(db_path=db_path)

    report = run_superlinear_100x_crucible(config)

    assert db_path.exists()
    assert db_path.stat().st_size > 0

    assert report.s1_model_slug == MODEL_SLUG_JEV_1_16_0
    assert S1_MODEL_SLUG == MODEL_SLUG_JEV_1_16_0
    assert report.tile_size_px == TILE_SIZE_PX == 64
    assert tuple(tier.agent_count for tier in report.tiers) == DEFAULT_SCALING_TIERS == (1, 10, 50, 100)
    assert report.total_wall_time_ms > 0.0

    verdict = report.verdict
    assert verdict.baseline_tier == 1
    assert verdict.peak_tier == 100
    assert verdict.fresher_proven is True
    assert verdict.faster_proven is True
    assert verdict.cheaper_proven is True
    assert verdict.more_accurate_and_safe_proven is True
    assert verdict.zero_focus_collisions is True
    assert verdict.overall_passed is True
    assert verdict.freshness_improvement_ratio > 1.0
    assert verdict.latency_speedup_ratio > 1.0
    assert verdict.cost_reduction_ratio > 1.0
    assert verdict.accuracy_delta > 0.0

    t1, t10, t50, t100 = report.tiers

    # Superlinear improvement across scaled tiers (10, 50, 100) vs single-agent baseline (1)
    assert t10.median_freshness_age_ms < t1.median_freshness_age_ms
    assert t50.median_freshness_age_ms < t1.median_freshness_age_ms
    assert t100.median_freshness_age_ms < t1.median_freshness_age_ms

    assert t10.median_grounding_latency_ms < t1.median_grounding_latency_ms
    assert t50.median_grounding_latency_ms < t1.median_grounding_latency_ms
    assert t100.median_grounding_latency_ms < t1.median_grounding_latency_ms

    assert t10.per_agent_total_cost_usd < t1.per_agent_total_cost_usd
    assert t50.per_agent_total_cost_usd < t1.per_agent_total_cost_usd
    assert t100.per_agent_total_cost_usd < t1.per_agent_total_cost_usd
    assert t100.per_agent_s1_cost_usd < t1.per_agent_s1_cost_usd
    assert t100.per_agent_s2_cost_usd < t1.per_agent_s2_cost_usd

    assert t10.grounding_accuracy > t1.grounding_accuracy
    assert t50.grounding_accuracy > t1.grounding_accuracy
    assert t100.grounding_accuracy > t1.grounding_accuracy

    # Safety & real SharedWorldStateFabric lease hygiene across every tier
    for tier in report.tiers:
        assert tier.focus_collisions == 0
        assert tier.active_leases_after_run == 0
        assert tier.leases_granted > 0
        assert tier.s1_model_slug == MODEL_SLUG_JEV_1_16_0
        assert tier.atlas_hits + tier.atlas_misses > 0


def test_structured_json_and_markdown_proof_reports(tmp_path: Path) -> None:
    """Verify structured JSON + Markdown proof report emission and schema integrity."""
    db_path = tmp_path / "proof_fabric.sqlite"
    output_dir = tmp_path / "proof_reports"
    report = run_superlinear_100x_crucible(SuperlinearCrucibleConfig(db_path=db_path))

    paths = write_proof_reports(report, output_dir)
    assert set(paths.keys()) == {"json", "markdown"}
    json_path = paths["json"]
    md_path = paths["markdown"]
    assert json_path.exists()
    assert md_path.exists()

    payload = json.loads(json_path.read_text(encoding="utf-8"))
    expected_top_keys = {
        "schema_version",
        "s1_model_slug",
        "tile_size_px",
        "visual_delta_bridge_available",
        "tiers",
        "verdict",
        "total_wall_time_ms",
    }
    assert expected_top_keys.issubset(payload.keys())
    assert payload["s1_model_slug"] == MODEL_SLUG_JEV_1_16_0
    assert payload["tile_size_px"] == 64
    assert len(payload["tiers"]) == 4
    assert payload["verdict"]["overall_passed"] is True
    assert payload["verdict"]["zero_focus_collisions"] is True

    expected_tier_keys = {
        "agent_count",
        "wall_time_ms",
        "median_freshness_age_ms",
        "p95_freshness_age_ms",
        "median_grounding_latency_ms",
        "p95_grounding_latency_ms",
        "per_agent_s1_cost_usd",
        "per_agent_s2_cost_usd",
        "per_agent_total_cost_usd",
        "grounding_accuracy",
        "atlas_hit_rate",
        "atlas_hits",
        "atlas_misses",
        "leases_granted",
        "lease_conflicts",
        "focus_collisions",
        "active_leases_after_run",
        "s1_model_slug",
        "visual_delta_bridge_used",
    }
    for tier_dict in payload["tiers"]:
        assert expected_tier_keys.issubset(tier_dict.keys())
        assert tier_dict["focus_collisions"] == 0

    rendered_md = render_markdown_report(report)
    written_md = md_path.read_text(encoding="utf-8")
    assert written_md == rendered_md
    assert "PASSED" in rendered_md
    assert MODEL_SLUG_JEV_1_16_0 in rendered_md
    for tier_count in ("1", "10", "50", "100"):
        assert tier_count in rendered_md


def test_cli_entrypoint_emits_json_and_proof_files(tmp_path: Path, capsys) -> None:
    """Verify CLI entrypoint runs live tiers, prints valid JSON, and writes report files."""
    db_path = tmp_path / "cli_fabric.sqlite"
    output_dir = tmp_path / "cli_reports"

    exit_code = main(
        [
            "--tiers",
            "1,10,50",
            "--db-path",
            str(db_path),
            "--output-dir",
            str(output_dir),
            "--json",
        ]
    )
    assert exit_code == 0

    captured = capsys.readouterr()
    cli_payload = json.loads(captured.out)
    assert [tier["agent_count"] for tier in cli_payload["tiers"]] == [1, 10, 50]
    assert cli_payload["verdict"]["overall_passed"] is True
    assert cli_payload["verdict"]["zero_focus_collisions"] is True

    written_files = list(output_dir.iterdir())
    suffixes = {p.suffix for p in written_files}
    assert ".json" in suffixes
    assert ".md" in suffixes


def test_run_tier_supports_arbitrary_100_plus_concurrency_without_caps(tmp_path: Path) -> None:
    """Verify 100+ concurrent isolated sessions execute cleanly with zero invented caps."""
    db_path = tmp_path / "tier120_fabric.sqlite"
    config = SuperlinearCrucibleConfig(db_path=db_path, steps_per_agent=4)

    metrics = run_tier(120, config)

    assert metrics.agent_count == 120
    assert metrics.focus_collisions == 0
    assert metrics.active_leases_after_run == 0
    assert metrics.leases_granted >= 120
    assert metrics.atlas_hit_rate > 0.5
    assert metrics.s1_model_slug == MODEL_SLUG_JEV_1_16_0
