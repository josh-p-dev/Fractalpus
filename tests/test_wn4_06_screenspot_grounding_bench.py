"""Behavioral tests for WN4-06 ScreenSpot-style GUI grounding benchmark and CLI."""

from __future__ import annotations

import copy
import json
import math
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import pytest

from fractalpus.budget.ledger import estimate_hosted_jev_cost_usd
from fractalpus.commands import CommandSpec, dispatch_passthrough, get_command_spec
from fractalpus.ghost_hands.grounding_cascade import (
    EXECUTION_KIND_LOCAL,
    TIER_0_AXTREE,
    decode_image_rgb,
    redact_sensitive_regions,
)
from fractalpus.ghost_hands.gta1_grounding_judge import (
    MonitorDpiGeometry,
    RoiNormMilli,
    px_box_to_roi_norm_milli,
    roi_norm_milli_to_px_box,
    verify_redacted_regions_black,
)
from fractalpus.ghost_hands.jev_vision_pyramid import load_png_rgb
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError
from fractalpus.ghost_hands.screenspot_grounding_bench import (
    CATEGORIES,
    EXECUTION_KIND_FAIL_CLOSED,
    EXECUTION_KIND_HOSTED_JEV,
    RESOLUTION_MATRIX,
    SMALL_TARGET_AREA_RATIO,
    ScreenSpotTaskResult,
    build_svg_scene_descriptor,
    build_synthetic_task_suite,
    compare_grounding_runs,
    compute_l2_norm_milli,
    compute_percentile,
    compute_report_sha256,
    compute_suite_sha256,
    encode_bmp_24,
    point_in_bbox,
    point_in_roi,
    run_dpi_matrix,
    run_screenspot_bench,
)


def _make_report_with_outcomes(
    hits: list[bool],
    *,
    seed: int = 2086,
    suite: str = "default",
) -> dict[str, Any]:
    """Build a minimal valid benchmark report dictionary with explicit hit/miss vector."""
    n = len(hits)
    tasks = []
    for idx, hit in enumerate(hits):
        tasks.append(
            {
                "task_id": f"task-{idx:03d}",
                "category": "ide",
                "resolution_preset": "1080p",
                "is_small_target": idx % 4 == 0,
                "has_axtree": idx % 2 == 0,
                "hit_px": bool(hit),
                "hit_roi": bool(hit),
                "acc_at_box": bool(hit),
                "l2_norm_milli": 0.0 if hit else 1414.2136,
                "tier_used": TIER_0_AXTREE,
                "execution_kind": EXECUTION_KIND_LOCAL,
                "cost_usd_est": 0.0,
                "latency_ms": 1.0,
                "redaction_verified": True,
            }
        )
    acc = sum(1 for h in hits if h) / n if n else 0.0
    return {
        "schema_version": "cul.screenspot_grounding_bench.v1",
        "suite": suite,
        "seed": seed,
        "tasks_total": n,
        "acc_at_box": acc,
        "latency_p95_ms": 1.0,
        "ok": True,
        "tasks": tasks,
    }


def _find_repo_dir() -> Path:
    """Return the worktree/repo root directory containing this test file."""
    return Path(__file__).resolve().parent.parent


# 1. point_in_bbox & point_in_roi hit/miss/boundary geometry
def test_point_in_bbox_and_roi_geometry() -> None:
    bbox = (10, 20, 30, 40)  # x: [10, 40), y: [20, 60) or inclusive bounds
    assert point_in_bbox((25, 40), bbox) is True
    assert point_in_bbox((10, 20), bbox) is True
    assert point_in_bbox((9, 40), bbox) is False
    assert point_in_bbox((25, 19), bbox) is False
    assert point_in_bbox((41, 40), bbox) is False
    assert point_in_bbox((25, 61), bbox) is False

    roi = RoiNormMilli(100, 200, 400, 600)
    assert point_in_roi((250, 400), roi) is True
    assert point_in_roi((100, 200), roi) is True
    assert point_in_roi((99, 400), roi) is False
    assert point_in_roi((250, 199), roi) is False
    assert point_in_roi((401, 400), roi) is False
    assert point_in_roi((250, 601), roi) is False


# 2. compute_l2_norm_milli exact center, known offset, None miss penalty
def test_compute_l2_norm_milli_math_and_miss_penalty() -> None:
    roi = RoiNormMilli(100, 200, 300, 400)  # center = (200, 300)
    assert compute_l2_norm_milli((200, 300), roi) == pytest.approx(0.0, abs=1e-6)
    # Offset (3, 4) -> distance 5.0
    assert compute_l2_norm_milli((203, 304), roi) == pytest.approx(5.0, abs=1e-6)
    # Offset (-30, 40) -> distance 50.0
    assert compute_l2_norm_milli((170, 340), roi) == pytest.approx(50.0, abs=1e-6)
    # None prediction -> full diagonal penalty sqrt(1000^2 + 1000^2) ~= 1414.2136
    assert compute_l2_norm_milli(None, roi) == pytest.approx(math.hypot(1000.0, 1000.0), abs=0.01)


# 3. HiDPI scaling & round-trip px_box_to_roi_norm_milli <-> roi_norm_milli_to_px_box
@pytest.mark.parametrize("preset_name", ["1080p", "1440p", "4K_150", "4K_200"])
def test_hidpi_resolution_round_trip_bounded_error(preset_name: str) -> None:
    assert preset_name in RESOLUTION_MATRIX
    entry = RESOLUTION_MATRIX[preset_name]
    if isinstance(entry, MonitorDpiGeometry):
        monitor = entry
    elif isinstance(entry, dict):
        monitor = MonitorDpiGeometry(
            monitor_id=preset_name,
            width_px=int(entry.get("width_px", entry.get("width"))),
            height_px=int(entry.get("height_px", entry.get("height"))),
            dpi_scale=float(entry.get("dpi_scale", entry.get("scale", 1.0))),
        )
    else:
        w, h, scale = entry[0], entry[1], entry[2]
        monitor = MonitorDpiGeometry(
            monitor_id=preset_name,
            width_px=int(w),
            height_px=int(h),
            dpi_scale=float(scale),
        )

    phys_box = (
        monitor.width_px // 4,
        monitor.height_px // 3,
        max(16, monitor.width_px // 20),
        max(12, monitor.height_px // 24),
    )
    roi_phys = px_box_to_roi_norm_milli(phys_box, monitor, space="physical", box_format="xywh")
    back_phys = roi_norm_milli_to_px_box(roi_phys, monitor, space="physical", box_format="xywh")
    # 1 milli-unit error bound per edge
    tol_px_x = math.ceil(monitor.width_px / 1000.0) + 1
    tol_px_y = math.ceil(monitor.height_px / 1000.0) + 1
    assert abs(back_phys[0] - phys_box[0]) <= tol_px_x
    assert abs(back_phys[1] - phys_box[1]) <= tol_px_y
    assert abs(back_phys[2] - phys_box[2]) <= 2 * tol_px_x
    assert abs(back_phys[3] - phys_box[3]) <= 2 * tol_px_y

    log_box = (
        monitor.logical_width // 4,
        monitor.logical_height // 3,
        max(16, monitor.logical_width // 20),
        max(12, monitor.logical_height // 24),
    )
    roi_log = px_box_to_roi_norm_milli(log_box, monitor, space="logical", box_format="xywh")
    back_log = roi_norm_milli_to_px_box(roi_log, monitor, space="logical", box_format="xywh")
    tol_log_x = math.ceil(monitor.logical_width / 1000.0) + 2
    tol_log_y = math.ceil(monitor.logical_height / 1000.0) + 2
    assert abs(back_log[0] - log_box[0]) <= tol_log_x
    assert abs(back_log[1] - log_box[1]) <= tol_log_y
    assert abs(back_log[2] - log_box[2]) <= 2 * tol_log_x
    assert abs(back_log[3] - log_box[3]) <= 2 * tol_log_y


# 4. encode_bmp_24 decodes cleanly via decode_image_rgb with exact pixel equality
def test_encode_bmp_24_round_trips_exact_pixels() -> None:
    width, height = 7, 5  # Odd width exercises BMP 4-byte row padding
    pixels = bytearray()
    for y in range(height):
        for x in range(width):
            pixels.extend([(x * 37) % 256, (y * 53) % 256, ((x + y) * 29) % 256])
    raw_rgb = bytes(pixels)
    bmp_bytes = encode_bmp_24(width, height, raw_rgb)
    assert bmp_bytes[:2] == b"BM"
    dec_w, dec_h, dec_rgb = decode_image_rgb(bmp_bytes)
    assert (dec_w, dec_h) == (width, height)
    assert dec_rgb == raw_rgb


# 5. build_svg_scene_descriptor emits well-formed XML with native dimensions & sensitive regions
def test_build_svg_scene_descriptor_well_formed_xml() -> None:
    elements = [
        {"id": "btn-ok", "role": "button", "name": "OK", "bbox": (100, 120, 80, 32)},
        {"id": "input-secret", "role": "textbox", "name": "Password", "bbox": (100, 200, 240, 28)},
    ]
    sensitive = ((100, 200, 240, 28),)
    svg_text = build_svg_scene_descriptor(1920, 1080, elements, sensitive_regions=sensitive)
    root = ET.fromstring(svg_text)
    assert root.tag.endswith("svg")
    assert root.attrib.get("width") == "1920"
    assert root.attrib.get("height") == "1080"
    # Verify sensitive region is represented in the SVG markup
    assert "240" in svg_text and "200" in svg_text


# 6. Synthetic suite coverage: categories, resolutions, small targets, AXTree/zero-AXTree, sensitive regions
def test_synthetic_suite_coverage() -> None:
    tasks = build_synthetic_task_suite(suite="default", seed=2086)
    assert len(tasks) > 0
    seen_categories = {t.category for t in tasks}
    seen_resolutions = {t.resolution_preset for t in tasks}
    assert set(CATEGORIES).issubset(seen_categories)
    assert {"ide", "cad", "browser", "dialog"}.issubset(seen_categories)
    assert {"1080p", "1440p", "4K_150", "4K_200"}.issubset(seen_resolutions)
    assert any(t.is_small_target for t in tasks)
    assert any(t.area_ratio < SMALL_TARGET_AREA_RATIO for t in tasks)
    assert any(bool(t.ax_nodes) for t in tasks)
    assert any(not t.ax_nodes for t in tasks)
    assert any(bool(t.sensitive_regions_px) for t in tasks)


# 7. Small-target recall & category/resolution breakdown metrics on mixed hit/miss custom evaluator
def test_breakdown_metrics_on_mixed_custom_evaluator() -> None:
    tasks = build_synthetic_task_suite(suite="compact", seed=2086)
    assert len(tasks) >= 4
    expected_hits: dict[str, bool] = {}

    def _custom_eval(task: Any) -> ScreenSpotTaskResult:
        # Hit every even-checksum task inside its ground_truth_bbox_px, miss odd.
        hit = (int(sum(ord(c) for c in task.task_id)) % 2) == 0
        expected_hits[task.task_id] = hit
        if hit:
            x, y, w, h = task.ground_truth_bbox_px
            point = (x + w // 2, y + h // 2)
            pred_roi = task.ground_truth_roi.to_tuple()
            l2 = 0.0
        else:
            point = (0, 0)
            pred_roi = (0, 0, 1, 1)
            l2 = 500.0
        base_cost = estimate_hosted_jev_cost_usd(input_tokens=1500, output_tokens=120)
        return ScreenSpotTaskResult(
            task_id=task.task_id,
            category=task.category,
            action=task.action,
            resolution_preset=task.resolution_preset,
            dpi_scale=float(task.monitor.dpi_scale),
            is_small_target=bool(task.is_small_target),
            area_ratio=float(task.area_ratio),
            tier_used=TIER_0_AXTREE,
            execution_kind=EXECUTION_KIND_LOCAL,
            hit_px=hit,
            hit_roi=hit,
            acc_at_box=hit,
            predicted_point_px=point,
            predicted_roi=pred_roi,
            ground_truth_bbox_px=task.ground_truth_bbox_px,
            ground_truth_roi=task.ground_truth_roi.to_tuple(),
            l2_norm_milli=l2,
            latency_ms=1.5,
            cost_usd_est=0.0,
            baseline_hosted_cost_usd_est=base_cost,
            usd_saved_est=base_cost,
            demoted_to_zero_cost=True,
            redaction_verified=True,
            redacted_regions_count=len(task.raster_sensitive_regions),
            canvas_sha256=task.canvas_sha256,
        )

    report = run_screenspot_bench(suite="compact", seed=2086, evaluator=_custom_eval)
    rep_dict = report.to_dict()
    assert rep_dict["tasks_total"] == len(tasks)
    total_expected = sum(1 for h in expected_hits.values() if h)
    assert rep_dict["acc_at_box"] == pytest.approx(total_expected / len(tasks), abs=1e-6)

    small_tasks = [t for t in tasks if t.is_small_target]
    if small_tasks:
        small_hits = sum(1 for t in small_tasks if expected_hits[t.task_id])
        assert rep_dict["small_target_recall"] == pytest.approx(
            small_hits / len(small_tasks), abs=1e-6
        )

    per_cat = rep_dict.get("per_category", {})
    assert len(per_cat) > 0
    per_res = rep_dict.get("per_resolution", {})
    assert len(per_res) > 0


# 8. Modality demotion rate & $0 USD savings vs full hosted Jev vision baseline
def test_modality_demotion_and_cost_savings() -> None:
    report = run_screenspot_bench(suite="compact", seed=2086)
    rep_dict = report.to_dict()
    total = rep_dict["tasks_total"]
    assert total > 0
    assert 0.0 <= rep_dict["modality_demotion_rate"] <= 1.0
    baseline_per_task = estimate_hosted_jev_cost_usd(input_tokens=1500, output_tokens=120)
    assert baseline_per_task > 0.0
    assert rep_dict["baseline_hosted_cost_usd_est"] >= 0.0
    assert rep_dict["total_cost_usd_est"] >= 0.0
    assert rep_dict["usd_saved_est"] == pytest.approx(
        rep_dict["baseline_hosted_cost_usd_est"] - rep_dict["total_cost_usd_est"],
        abs=1e-6,
    )


# 9. compute_percentile p50/p95 math
def test_compute_percentile_math() -> None:
    assert compute_percentile([], 50) == 0.0
    assert compute_percentile([42.0], 50) == pytest.approx(42.0)
    assert compute_percentile([42.0], 95) == pytest.approx(42.0)
    assert compute_percentile([10.0, 20.0, 30.0, 40.0], 50) == pytest.approx(25.0)
    assert compute_percentile([10.0, 20.0, 30.0], 50) == pytest.approx(20.0)
    p95 = compute_percentile([float(i) for i in range(1, 101)], 95)
    assert 94.0 <= p95 <= 96.0


# 10. SHA-256 determinism
def test_sha256_determinism_and_tamper_sensitivity() -> None:
    suite_a = build_synthetic_task_suite(suite="compact", seed=2086)
    suite_b = build_synthetic_task_suite(suite="compact", seed=2086)
    suite_c = build_synthetic_task_suite(suite="compact", seed=2087)

    assert compute_suite_sha256(suite_a) == compute_suite_sha256(suite_b)
    assert compute_suite_sha256(suite_a) != compute_suite_sha256(suite_c)
    assert [t.canvas_sha256 for t in suite_a] == [t.canvas_sha256 for t in suite_b]

    rep_a = run_screenspot_bench(suite="compact", seed=2086).to_dict()
    rep_b = run_screenspot_bench(suite="compact", seed=2086).to_dict()
    assert compute_report_sha256(rep_a) == compute_report_sha256(rep_b)

    tampered = copy.deepcopy(rep_a)
    tampered["acc_at_box"] = 0.0123456
    assert compute_report_sha256(tampered) != compute_report_sha256(rep_a)


# 11. Real default TieredGroundingCascade evaluation (no mocked cascade)
def test_default_cascade_honest_execution_kinds_and_axtree_zero_cost() -> None:
    report = run_screenspot_bench(suite="default", seed=2086)
    rep_dict = report.to_dict()
    allowed_kinds = {
        EXECUTION_KIND_LOCAL,
        EXECUTION_KIND_HOSTED_JEV,
        EXECUTION_KIND_FAIL_CLOSED,
    }
    task_results = rep_dict["tasks"]
    assert len(task_results) > 0
    for tr in task_results:
        assert tr["execution_kind"] in allowed_kinds
        if tr.get("tier_used") == TIER_0_AXTREE:
            assert tr["execution_kind"] == EXECUTION_KIND_LOCAL
            assert tr["cost_usd_est"] == 0.0


# 12. compare_grounding_runs detects real accuracy regression
def test_compare_grounding_runs_detects_regression() -> None:
    base = _make_report_with_outcomes([True] * 40)
    cand = _make_report_with_outcomes([False] * 40)
    res = compare_grounding_runs(base, cand, alpha=0.05, bet_lambda=0.5)
    assert res.decision == "regress"
    assert res.e_value >= 1.0 / 0.05


# 13. compare_grounding_runs passes neutral and improved candidate runs with e_value > 0
def test_compare_grounding_runs_passes_neutral_and_improved() -> None:
    base = _make_report_with_outcomes([True, False] * 15)
    same = _make_report_with_outcomes([True, False] * 15)
    better = _make_report_with_outcomes([True] * 30)

    res_same = compare_grounding_runs(base, same, alpha=0.05, bet_lambda=0.5)
    assert res_same.decision == "pass"
    assert res_same.e_value > 0.0

    res_better = compare_grounding_runs(base, better, alpha=0.05, bet_lambda=0.5)
    assert res_better.decision == "pass"
    assert res_better.e_value > 0.0


# 14. compare_grounding_runs handles small noisy regression as inconclusive
def test_compare_grounding_runs_inconclusive_on_small_noisy_regression() -> None:
    base = _make_report_with_outcomes([True, True, True, True, True])
    cand = _make_report_with_outcomes([True, True, True, True, False])
    res = compare_grounding_runs(base, cand, alpha=0.05, bet_lambda=0.5)
    assert res.decision == "inconclusive"
    assert 0.0 < res.e_value < (1.0 / 0.05)


# 15. compare_grounding_runs rejects invalid alpha and bet_lambda
@pytest.mark.parametrize("bad_alpha", [0, 1, -0.1, float("nan"), float("inf"), True, False])
def test_compare_grounding_runs_rejects_invalid_alpha(bad_alpha: Any) -> None:
    base = _make_report_with_outcomes([True] * 10)
    cand = _make_report_with_outcomes([True] * 10)
    with pytest.raises((ValueError, TypeError)):
        compare_grounding_runs(base, cand, alpha=bad_alpha, bet_lambda=0.5)


@pytest.mark.parametrize("bad_lambda", [0, 1, -0.2, 1.5, float("nan"), True])
def test_compare_grounding_runs_rejects_invalid_bet_lambda(bad_lambda: Any) -> None:
    base = _make_report_with_outcomes([True] * 10)
    cand = _make_report_with_outcomes([True] * 10)
    with pytest.raises((ValueError, TypeError)):
        compare_grounding_runs(base, cand, alpha=0.05, bet_lambda=bad_lambda)


# 16. Hard Privacy Rail: out_dir inside git worktree raises PrivatePathViolationError
def test_privacy_rail_rejects_out_dir_inside_repo() -> None:
    inside = _find_repo_dir() / "_forbidden_screenspot_out"
    with pytest.raises(PrivatePathViolationError):
        run_screenspot_bench(suite="compact", out_dir=inside)


# 17. Hard Privacy Rail: capture_path inside git repo raises PrivatePathViolationError
def test_privacy_rail_rejects_capture_path_inside_repo() -> None:
    inside = _find_repo_dir() / "leak.cul-capture.png"
    with pytest.raises(PrivatePathViolationError):
        run_screenspot_bench(suite="compact", capture_path=inside)


# 18. Hard Privacy Rail: out_dir outside git writes report.json with zero PNG/BMP files
def test_privacy_rail_allows_private_tmp_out_dir_no_images(tmp_path: Path) -> None:
    out_dir = tmp_path / "private_out"
    run_screenspot_bench(suite="compact", seed=2086, out_dir=out_dir)
    report_path = out_dir / "report.json"
    assert report_path.is_file()
    loaded = json.loads(report_path.read_text(encoding="utf-8"))
    assert loaded["suite"] == "compact"
    image_files = list(out_dir.rglob("*.png")) + list(out_dir.rglob("*.bmp"))
    assert image_files == []


# 19. #000000 redaction check on synthetic sensitive regions
def test_redaction_check_blacks_out_sensitive_regions() -> None:
    tasks = build_synthetic_task_suite(suite="default", seed=2086)
    sensitive_tasks = [t for t in tasks if t.raster_sensitive_regions]
    assert len(sensitive_tasks) >= 1
    task = sensitive_tasks[0]

    # Raw PNG sensitive region (at raster_size) must contain non-black pixels
    w, h, rgb = load_png_rgb(task.canvas_png, force_stdlib=True)
    assert (w, h) == task.raster_size
    rx, ry, rw, rh = task.raster_sensitive_regions[0]
    non_black_found = False
    for y in range(max(0, ry), min(h, ry + rh)):
        row_off = y * w * 3
        for x in range(max(0, rx), min(w, rx + rw)):
            px = rgb[row_off + x * 3 : row_off + x * 3 + 3]
            if px != b"\x00\x00\x00":
                non_black_found = True
                break
        if non_black_found:
            break
    assert non_black_found is True

    redacted_png, _count = redact_sensitive_regions(
        task.canvas_png, task.raster_sensitive_regions
    )
    assert verify_redacted_regions_black(redacted_png, task.raster_sensitive_regions) is True

    report = run_screenspot_bench(suite="default", seed=2086)
    rep_dict = report.to_dict()
    assert rep_dict["redaction_checks_total"] >= 1
    assert rep_dict["redaction_checks_passed"] == rep_dict["redaction_checks_total"]


# 20. run_dpi_matrix across 1080p, 1440p, 4K_150, 4K_200
def test_run_dpi_matrix_bounded_round_trip_and_spread() -> None:
    result = run_dpi_matrix(scales=["1080p", "1440p", "4K_150", "4K_200"], seed=2086)
    assert result.round_trip_all_bounded is True
    assert result.acc_at_box_spread <= 1.0
    assert result.ok is True


# 21. CLI drop-in discovery
def test_cli_drop_in_command_spec_discovery() -> None:
    spec = get_command_spec("screenspot-bench")
    assert isinstance(spec, CommandSpec)
    assert spec.name == "screenspot-bench"
    assert spec.passthrough is True
    assert callable(spec.dispatch)


# 22. CLI E2E screenspot-bench run --json emits DecisionContractV1 and DecisionEffectV1
def test_cli_run_json_emits_decision_contract_and_effect() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus", "screenspot-bench", "run", "--suite", "compact", "--json"],
        cwd=str(_find_repo_dir()),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert data["decision_effect"]["schema_version"] == "DecisionEffectV1"


# 23. CLI E2E screenspot-bench run --out-dir <inside_repo> fails closed with exit code 2
def test_cli_run_privacy_violation_exits_2() -> None:
    inside = _find_repo_dir() / "_cli_forbidden_out"
    rc = dispatch_passthrough(
        "screenspot-bench", ["run", "--suite", "compact", "--out-dir", str(inside)]
    )
    assert rc == 2


# 24. CLI E2E screenspot-bench compare exit codes (0 on identical/improved, 1 on regressed)
def test_cli_compare_exit_codes(tmp_path: Path) -> None:
    repo_root = str(_find_repo_dir())
    base_path = tmp_path / "base.json"
    same_path = tmp_path / "same.json"
    better_path = tmp_path / "better.json"
    worse_path = tmp_path / "worse.json"

    base_path.write_text(json.dumps(_make_report_with_outcomes([True, False] * 20)), encoding="utf-8")
    same_path.write_text(json.dumps(_make_report_with_outcomes([True, False] * 20)), encoding="utf-8")
    better_path.write_text(json.dumps(_make_report_with_outcomes([True] * 40)), encoding="utf-8")
    worse_path.write_text(json.dumps(_make_report_with_outcomes([False] * 40)), encoding="utf-8")

    proc_same = subprocess.run(
        [
            sys.executable, "-m", "fractalpus", "screenspot-bench", "compare",
            "--baseline", str(base_path), "--candidate", str(same_path), "--json",
        ],
        cwd=repo_root,
        capture_output=True, text=True, encoding="utf-8", check=False,
    )
    assert proc_same.returncode == 0, proc_same.stderr
    data_same = json.loads(proc_same.stdout)
    assert data_same["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert data_same["decision_effect"]["schema_version"] == "DecisionEffectV1"

    proc_better = subprocess.run(
        [
            sys.executable, "-m", "fractalpus", "screenspot-bench", "compare",
            "--baseline", str(base_path), "--candidate", str(better_path), "--json",
        ],
        cwd=repo_root,
        capture_output=True, text=True, encoding="utf-8", check=False,
    )
    assert proc_better.returncode == 0, proc_better.stderr

    proc_worse = subprocess.run(
        [
            sys.executable, "-m", "fractalpus", "screenspot-bench", "compare",
            "--baseline", str(base_path), "--candidate", str(worse_path), "--json",
        ],
        cwd=repo_root,
        capture_output=True, text=True, encoding="utf-8", check=False,
    )
    assert proc_worse.returncode == 1, proc_worse.stderr
    data_worse = json.loads(proc_worse.stdout)
    assert data_worse["decision"] == "regress"


# 25. CLI E2E screenspot-bench dpi-matrix --scales 1080p,4K_200 --json
def test_cli_dpi_matrix_json() -> None:
    proc = subprocess.run(
        [
            sys.executable, "-m", "fractalpus", "screenspot-bench", "dpi-matrix",
            "--scales", "1080p,4K_200", "--json",
        ],
        cwd=str(_find_repo_dir()),
        capture_output=True, text=True, encoding="utf-8", check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert data["decision_effect"]["schema_version"] == "DecisionEffectV1"
    assert data["round_trip_all_bounded"] is True
