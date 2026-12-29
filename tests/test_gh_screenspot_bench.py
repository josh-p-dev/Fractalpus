"""Behavioral & E2E tests for the ScreenSpot-Pro / OSWorld visual grounding benchmark suite."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from benchmarks.screenspot import (
    ACTION_CLICK,
    ACTION_DRAG,
    ACTION_TYPE,
    PROVENANCE_SYNTHETIC_OFFLINE,
    TIER_COARSE_TO_FINE_ZOOM,
    build_screenspot_suite,
    compute_percentile,
    compute_receipt_sha256,
    project_logical_to_physical,
    project_physical_to_logical,
    run_screenspot_benchmark,
    scale_point,
    verify_redaction,
)
from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.commands import discover_commands, get_command_spec
from fractalpus.ghost_hands.grounding_cascade import (
    TIER_0_AXTREE,
    TIER_1_VISUAL_LOCAL,
    TIER_2_HOSTED_JEV,
    GroundingReceipt,
    decode_image_rgb,
    parse_dense_ui_regions,
)


def test_fixture_generation_pure_stdlib_and_dpi_scaling() -> None:
    suite_a = build_screenspot_suite(resolution_profile="compact", dpi_scales=(1.0, 1.5, 2.0), seed=2086)
    suite_b = build_screenspot_suite(resolution_profile="compact", dpi_scales=(1.0, 1.5, 2.0), seed=2086)

    assert len(suite_a) == len(suite_b)
    assert len(suite_a) >= 12

    categories = {t.category for t in suite_a}
    assert {"ide_toolbar", "zero_axtree", "cad_canvas", "spreadsheet", "redacted_dialog"}.issubset(categories)

    actions = {t.action for t in suite_a}
    assert {ACTION_CLICK, ACTION_DRAG, ACTION_TYPE}.issubset(actions)

    for task_a, task_b in zip(suite_a, suite_b, strict=True):
        # Deterministic reproducible image hashes
        assert task_a.image_sha256 == task_b.image_sha256
        assert task_a.image_png.startswith(b"\x89PNG\r\n\x1a\n")
        w, h, rgb = decode_image_rgb(task_a.image_png)
        assert (w, h) == task_a.physical_size
        assert len(rgb) == w * h * 3
        # Dense small widgets <= 24px logical
        assert task_a.widget_logical_size <= 24


def test_multi_dpi_coordinate_projection_round_trip() -> None:
    logical = (24, 16, 20, 22)
    for dpi in (1.0, 1.5, 2.0):
        phys = project_logical_to_physical(logical, dpi)
        assert phys[2] == int(round(logical[2] * dpi))
        assert phys[3] == int(round(logical[3] * dpi))
        back = project_physical_to_logical(phys, dpi)
        assert back == logical

    assert scale_point((10, 20), 1.5) == (15, 30)
    assert scale_point((10, 20), 2.0) == (20, 40)

    with pytest.raises(ValueError):
        project_logical_to_physical(logical, 0.0)


def test_percentile_math() -> None:
    assert compute_percentile([], 50.0) == 0.0
    assert compute_percentile([42.0], 95.0) == 42.0
    vals = [10.0, 20.0, 30.0, 40.0, 50.0]
    assert compute_percentile(vals, 50.0) == pytest.approx(30.0)
    assert compute_percentile(vals, 95.0) == pytest.approx(48.0)
    assert compute_percentile(vals, 0.0) == pytest.approx(10.0)
    assert compute_percentile(vals, 100.0) == pytest.approx(50.0)


def test_sensitive_region_redaction_verification() -> None:
    suite = build_screenspot_suite(resolution_profile="compact", dpi_scales=(1.0,))
    redacted_tasks = [t for t in suite if t.sensitive_regions]
    assert len(redacted_tasks) == 1
    task = redacted_tasks[0]
    assert verify_redaction(task.image_png, task.sensitive_regions) is True
    # Invalid zero-area region must fail closed
    assert verify_redaction(task.image_png, ((0, 0, 0, 0),)) is False


def test_benchmark_cascade_hit_rate_cost_and_receipt_integrity() -> None:
    report = run_screenspot_benchmark(
        resolution_profile="compact",
        dpi_scales=(1.0, 1.5, 2.0),
        live_jev=False,
        seed=2086,
    )
    assert report.provenance == PROVENANCE_SYNTHETIC_OFFLINE
    assert report.live_verified is False
    assert report.model_id == HOSTED_JEV_MODEL_ID
    assert report.endpoint == HOSTED_JEV_ENDPOINT
    assert report.overall_hit_at_1 >= 0.85
    assert report.overall_center_in_bbox_rate >= 0.85
    assert report.overall_p95_ms >= report.overall_p50_ms >= 0.0
    assert report.drag_tasks_total == 3
    assert report.redaction_checks_total == 3
    assert report.redaction_checks_passed == 3

    # Verify all three cascade tiers exercised
    assert TIER_0_AXTREE in report.per_tier
    assert TIER_1_VISUAL_LOCAL in report.per_tier
    assert TIER_2_HOSTED_JEV in report.per_tier

    # Cost strictly matches ledger formula on Tier-2 calls
    tier2_tokens = report.per_tier[TIER_2_HOSTED_JEV].tokens_used
    expected_cost = estimate_hosted_jev_cost_usd(tier2_tokens, 0) or 0.0
    assert report.total_estimated_cost_usd == pytest.approx(expected_cost, rel=1e-6, abs=1e-10)

    # Canonical SHA-256 verification and tamper detection
    payload = report.to_dict(include_receipt_sha256=False)
    assert compute_receipt_sha256(payload) == report.receipt_sha256
    tampered = dict(payload)
    tampered["overall_hit_at_1"] = 0.0
    assert compute_receipt_sha256(tampered) != report.receipt_sha256


def test_unkeyed_live_jev_falls_back_honestly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    report = run_screenspot_benchmark(
        resolution_profile="compact",
        dpi_scales=(1.0,),
        live_jev=True,
    )
    assert report.live_verified is False
    assert report.provenance == PROVENANCE_SYNTHETIC_OFFLINE
    assert report.warning is not None
    assert "JEV_API_KEY" in report.warning


def test_pluggable_som_and_zoom_hooks() -> None:
    som_calls: list[str] = []
    zoom_calls: list[str] = []

    def som_hook(image_bytes: bytes, target):
        som_calls.append(target.target_id)
        return parse_dense_ui_regions(image_bytes, min_box_px=6, edge_threshold=24)

    def zoom_hook(image_bytes: bytes, target, coarse_bbox):
        del image_bytes
        zoom_calls.append(target.target_id)
        if coarse_bbox is None:
            return None
        return GroundingReceipt(
            tier_used=TIER_COARSE_TO_FINE_ZOOM,
            latency_ms=1.5,
            hit=True,
            confidence=0.97,
            bbox=coarse_bbox,
            center=(coarse_bbox[0] + coarse_bbox[2] // 2, coarse_bbox[1] + coarse_bbox[3] // 2),
        )

    report = run_screenspot_benchmark(
        resolution_profile="compact",
        dpi_scales=(1.0,),
        som_hook=som_hook,
        zoom_hook=zoom_hook,
        enable_zoom=True,
    )
    assert len(som_calls) > 0
    assert len(zoom_calls) > 0
    assert TIER_COARSE_TO_FINE_ZOOM in report.per_tier
    assert report.per_tier[TIER_COARSE_TO_FINE_ZOOM].hit_at_1 == 1.0


def test_cli_cell_discovery_and_runner_subprocess(tmp_path: Path) -> None:
    discover_commands(reload=True)
    spec = get_command_spec("gh-screenspot")
    assert spec is not None
    assert spec.group == "ghost_hands"

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    spec.register_parser(sub)
    out_file = tmp_path / "screenspot_receipt.json"
    args = parser.parse_args(
        ["gh-screenspot", "--mode", "synthetic", "--dpi", "1.0", "--output", str(out_file)]
    )
    assert spec.handler is not None
    rc = spec.handler(args)
    assert rc == 0
    assert out_file.is_file()
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert data["provenance"] == PROVENANCE_SYNTHETIC_OFFLINE
    assert data["live_verified"] is False
    assert compute_receipt_sha256(data) == data["receipt_sha256"]

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "benchmarks.screenspot.runner",
            "--mode",
            "synthetic",
            "--dpi",
            "1.0",
            "--format",
            "markdown",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "ScreenSpot-Pro / OSWorld Benchmark Report" in proc.stdout
    assert "Receipt SHA-256:" in proc.stdout
