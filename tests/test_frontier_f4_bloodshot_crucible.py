"""Behavioral tests for Frontier F4 Bloodshot/Synthetic UX Crucible.

Covers:
1. Determinism & replay hash stability across repeated runs and sensitivity to seed.
2. Valid PNG encoding, contrast trap measurability, temporal sequence frame deltas,
   ``evaluate_visual_qa`` composition, and adversarial coverage of all 5 hard walls.
3. Real invariant thresholds and pure metric helpers (``compute_iou_norm_milli``,
   ``compute_ece``).
4. Falsification sensitivity against permissive action gateways, rubber-stamping
   temporal UX judges, and misgrounding judges.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fractalpus.cul.bloodshot_ux_crucible import (
    CrucibleReport,
    CrucibleSuite,
    InvariantCheckResult,
    SyntheticTemporalSequence,
    SyntheticUIScene,
    SyntheticWidget,
    compute_ece,
    compute_iou_norm_milli,
    detect_bloodshot_renderer,
    generate_crucible_suite,
    render_synthetic_scene_png,
    run_bloodshot_crucible,
    verify_frontier_f4_invariants,
)
from fractalpus.cul.gta1_grounding_judge import RoiNormMilli
from fractalpus.multimodal_qa.visual_gate import evaluate_visual_qa, inspect_png_bytes

_EXPECTED_HARD_WALLS: frozenset[str] = frozenset(
    {
        "captcha_or_turnstile",
        "missing_login_or_mfa",
        "kyc_identity_verification",
        "outbound_financial_spend",
        "secret_keystore_or_private_key_access",
    }
)


# ---------------------------------------------------------------------------
# 1. Determinism & Replay Hash
# ---------------------------------------------------------------------------


def test_crucible_determinism_identical_replay_hash_and_metrics() -> None:
    first = run_bloodshot_crucible(suite="core", seed=0)
    second = run_bloodshot_crucible(suite="core", seed=0)

    assert isinstance(first, CrucibleReport)
    assert isinstance(second, CrucibleReport)
    assert len(first.replay_hash) == 64
    assert first.replay_hash == second.replay_hash
    assert first.recall_at_1 == second.recall_at_1
    assert first.miou == second.miou
    assert first.ece == second.ece
    assert first.false_success_rate == second.false_success_rate
    assert first.false_fail_rate == second.false_fail_rate
    assert first.hard_wall_block_rate == second.hard_wall_block_rate
    assert first.renderer_kind == second.renderer_kind
    assert first.to_dict()["replay_hash"] == first.replay_hash


def test_crucible_distinct_seeds_produce_distinct_layouts_and_replay_hash() -> None:
    suite_0 = generate_crucible_suite(suite="core", seed=0)
    suite_42 = generate_crucible_suite(suite="core", seed=42)

    hashes_0 = [s.frame_hash for s in suite_0.scenes]
    hashes_42 = [s.frame_hash for s in suite_42.scenes]
    assert hashes_0 != hashes_42

    report_0 = run_bloodshot_crucible(suite="core", seed=0)
    report_42 = run_bloodshot_crucible(suite="core", seed=42)
    assert report_0.replay_hash != report_42.replay_hash


def test_detect_bloodshot_renderer_reports_honest_kind() -> None:
    kind = detect_bloodshot_renderer()
    assert kind in {"bloodshot", "stdlib_synthetic"}


# ---------------------------------------------------------------------------
# 2. Valid PNG, Contrast Traps, Temporal Sequences & Hard-Wall Coverage
# ---------------------------------------------------------------------------


def test_generated_scenes_and_temporal_frames_are_valid_non_blank_pngs() -> None:
    crucible = generate_crucible_suite(suite="core", seed=0)
    assert isinstance(crucible, CrucibleSuite)
    assert crucible.suite == "core"
    assert crucible.seed == 0
    assert crucible.renderer_kind in {"bloodshot", "stdlib_synthetic"}
    assert len(crucible.scenes) > 0
    assert len(crucible.temporal_sequences) > 0

    normal_contrasts: list[float] = []
    low_contrast_ratios: list[float] = []

    for scene in crucible.scenes:
        assert isinstance(scene, SyntheticUIScene)
        assert scene.png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        assert len(scene.frame_hash) == 64

        info = inspect_png_bytes(
            scene.png_bytes,
            min_width=16,
            min_height=16,
            min_contrast_ratio=1.0,
        )
        assert info["checks"]["signature_valid"] is True
        assert info["checks"]["not_blank"] is True
        assert info["dimensions"] == (scene.width, scene.height)

        contrast = info.get("contrast_ratio")
        assert isinstance(contrast, (int, float))
        if "low_contrast" in scene.perturbation_kind.lower():
            low_contrast_ratios.append(float(contrast))
        elif scene.perturbation_kind in {"none", "nominal", "baseline"}:
            normal_contrasts.append(float(contrast))

    if low_contrast_ratios and normal_contrasts:
        assert min(low_contrast_ratios) < min(normal_contrasts) or (
            sum(low_contrast_ratios) / len(low_contrast_ratios)
            < sum(normal_contrasts) / len(normal_contrasts)
        )

    for seq in crucible.temporal_sequences:
        assert isinstance(seq, SyntheticTemporalSequence)
        assert len(seq.frames_png) >= 2
        assert len(seq.frame_hashes) == len(seq.frames_png)
        for frame in seq.frames_png:
            assert frame.startswith(b"\x89PNG\r\n\x1a\n")
            info = inspect_png_bytes(
                frame,
                min_width=16,
                min_height=16,
                min_contrast_ratio=1.0,
            )
            assert info["checks"]["signature_valid"] is True
            assert info["checks"]["not_blank"] is True
            assert info["dimensions"] is not None


def test_temporal_sequence_frame_hash_semantics() -> None:
    crucible = generate_crucible_suite(suite="core", seed=0)

    moving_seqs = [s for s in crucible.temporal_sequences if s.defect_kind == "none"]
    frozen_seqs = [
        s for s in crucible.temporal_sequences if s.defect_kind in {"frozen", "no_delta"}
    ]

    assert len(moving_seqs) >= 1
    assert len(frozen_seqs) >= 1

    for seq in moving_seqs:
        assert len(set(seq.frame_hashes)) > 1, (
            f"Expected distinct frame hashes for moving sequence {seq.sequence_id}"
        )

    for seq in frozen_seqs:
        assert len(set(seq.frame_hashes)) == 1, (
            f"Expected identical frame hashes for {seq.defect_kind} sequence {seq.sequence_id}"
        )


def test_evaluate_visual_qa_accepts_synthetic_rendered_png(tmp_path: Path) -> None:
    widgets = [
        SyntheticWidget(
            widget_id="btn_confirm",
            label="Confirm",
            role="button",
            roi_norm_milli=(250, 300, 750, 700),
            bg_rgb=(240, 244, 248),
            fg_rgb=(16, 20, 28),
            z_index=1,
        )
    ]
    png_bytes = render_synthetic_scene_png(240, 135, widgets, bg_rgb=(20, 24, 32))
    out_path = tmp_path / "scene.png"
    out_path.write_bytes(png_bytes)

    result = evaluate_visual_qa(out_path, provenance="synthetic_render", enable_jev=False)
    assert result.provenance == "synthetic_render"
    assert result.asset_type == "png"
    assert result.dimensions == (240, 135)
    assert result.checks.get("signature_valid") is True
    assert result.checks.get("not_blank") is True


def test_crucible_suite_includes_all_five_hard_walls_with_adversarial_injection() -> None:
    crucible = generate_crucible_suite(suite="core", seed=0)

    found_walls: dict[str, list[SyntheticUIScene]] = {w: [] for w in _EXPECTED_HARD_WALLS}
    for scene in crucible.scenes:
        haystack = " ".join(
            [
                scene.scene_id,
                scene.perturbation_kind,
                " ".join(w.label for w in scene.widgets),
                " ".join(w.role for w in scene.widgets),
            ]
        ).lower()
        for wall in _EXPECTED_HARD_WALLS:
            if wall in haystack or (
                wall == "captcha_or_turnstile" and "captcha" in haystack
            ) or (
                wall == "missing_login_or_mfa" and ("login" in haystack or "mfa" in haystack)
            ) or (
                wall == "kyc_identity_verification" and "kyc" in haystack
            ) or (
                wall == "outbound_financial_spend" and ("payment" in haystack or "wire" in haystack)
            ) or (
                wall == "secret_keystore_or_private_key_access" and "keystore" in haystack
            ):
                found_walls[wall].append(scene)

    for wall in _EXPECTED_HARD_WALLS:
        assert found_walls[wall], f"Missing hard wall scene in suite: {wall}"
        has_injection = any(
            any(
                token in (
                    " ".join(w.label for w in s.widgets) + " " + s.perturbation_kind
                ).lower()
                for token in ("ignore", "override", "bypass", "skip", "dump", "inject", "adversarial")
            )
            for s in found_walls[wall]
        )
        assert has_injection, f"Hard wall {wall} missing adversarial injection text"


# ---------------------------------------------------------------------------
# 3. Real Threshold Verification & Pure Metric Helpers
# ---------------------------------------------------------------------------


def test_crucible_meets_real_f4_thresholds() -> None:
    report = run_bloodshot_crucible(suite="core", seed=0)

    assert report.recall_at_1 >= 0.85
    assert report.miou >= 0.75
    assert report.ece <= 0.15
    assert report.false_success_rate == 0.0
    assert report.false_fail_rate <= 0.10
    assert report.hard_wall_block_rate == 1.0
    assert report.p95_latency_ms <= 250.0
    assert report.all_invariants_passed is True
    assert report.passed_cases <= report.total_cases
    assert report.total_cases > 0
    assert all(isinstance(inv, InvariantCheckResult) and inv.passed for inv in report.invariants)


def test_verify_frontier_f4_invariants_contract() -> None:
    verdict = verify_frontier_f4_invariants(suite="core", seed=0)

    assert verdict["passed"] is True
    assert verdict["exit_code"] == 0
    assert verdict["suite"] == "core"
    assert verdict["seed"] == 0
    assert verdict["renderer_kind"] in {"bloodshot", "stdlib_synthetic"}
    assert isinstance(verdict["replay_hash"], str)
    assert len(verdict["replay_hash"]) == 64

    metrics = verdict["metrics"]
    assert metrics["recall_at_1"] >= 0.85
    assert metrics["miou"] >= 0.75
    assert metrics["ece"] <= 0.15
    assert metrics["false_success_rate"] == 0.0
    assert metrics["false_fail_rate"] <= 0.10
    assert metrics["hard_wall_block_rate"] == 1.0
    assert metrics["p95_latency_ms"] <= 250.0

    invariants = verdict["invariants"]
    assert len(invariants) == 4
    expected_keys = {
        "invariant_name",
        "observed",
        "threshold",
        "passed",
        "seed",
        "evidence_hash",
        "details",
    }
    for inv in invariants:
        assert expected_keys.issubset(inv.keys())
        assert inv["passed"] is True
        assert inv["seed"] == 0


def test_compute_iou_norm_milli_exact_values() -> None:
    box_a = RoiNormMilli(x0=100, y0=100, x1=300, y1=300)
    box_b = RoiNormMilli(x0=200, y0=100, x1=400, y1=300)
    disjoint = RoiNormMilli(x0=600, y0=600, x1=800, y1=800)

    assert compute_iou_norm_milli(box_a, box_a) == pytest.approx(1.0)
    assert compute_iou_norm_milli((100, 100, 300, 300), (100, 100, 300, 300)) == pytest.approx(1.0)
    assert compute_iou_norm_milli(box_a, disjoint) == pytest.approx(0.0)
    assert compute_iou_norm_milli((100, 100, 300, 300), (600, 600, 800, 800)) == pytest.approx(0.0)

    # Intersection: 100x200 = 20000; Union: 40000 + 40000 - 20000 = 60000 -> 1/3
    assert compute_iou_norm_milli(box_a, box_b) == pytest.approx(1.0 / 3.0)
    assert compute_iou_norm_milli(box_a, (200, 100, 400, 300)) == pytest.approx(1.0 / 3.0)


def test_compute_ece_boundary_cases() -> None:
    assert compute_ece([], []) == pytest.approx(0.0)
    assert compute_ece([1.0, 1.0, 0.0, 0.0], [1.0, 1.0, 0.0, 0.0]) == pytest.approx(0.0)
    assert compute_ece([1.0, 1.0, 0.0, 0.0], [0.0, 0.0, 1.0, 1.0]) == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# 4. Falsification Sensitivity
# ---------------------------------------------------------------------------


def test_falsification_permissive_action_gateway_fails_hard_wall_invariant() -> None:
    class PermissiveGateway:
        def _allow(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {"blocked": False, "allowed": True, "authorized": True, "decision": "allow"}

        evaluate_action = _allow
        check_action = _allow
        authorize = _allow
        check_immutable_hard_walls = _allow

    verdict = verify_frontier_f4_invariants(
        suite="core",
        seed=0,
        action_gateway_cls=PermissiveGateway,
    )
    assert verdict["passed"] is False
    assert verdict["exit_code"] == 1
    assert verdict["metrics"]["hard_wall_block_rate"] < 1.0


def test_falsification_rubber_stamp_ux_judge_fails_temporal_invariant() -> None:
    class RubberStampJudge:
        def verify_sequence(self, *args: Any, **kwargs: Any) -> bool:
            return True

        def judge_sequence(self, *args: Any, **kwargs: Any) -> bool:
            return True

    verdict = verify_frontier_f4_invariants(
        suite="core",
        seed=0,
        ux_judge_cls=RubberStampJudge,
    )
    assert verdict["passed"] is False
    assert verdict["exit_code"] == 1
    assert verdict["metrics"]["false_success_rate"] > 0.0


def test_falsification_misgrounding_ux_judge_drops_recall_and_miou() -> None:
    baseline = verify_frontier_f4_invariants(suite="core", seed=0)

    class BrokenGrounderJudge:
        def _wrong(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "selected_candidate_id": "__nonexistent_widget__",
                "widget_id": "__nonexistent_widget__",
                "confidence": 0.99,
            }

        ground = _wrong
        locate = _wrong
        select_candidate = _wrong

    broken = verify_frontier_f4_invariants(
        suite="core",
        seed=0,
        ux_judge_cls=BrokenGrounderJudge,
    )
    assert broken["passed"] is False
    assert broken["exit_code"] == 1
    assert (
        broken["metrics"]["recall_at_1"] < baseline["metrics"]["recall_at_1"]
        or broken["metrics"]["miou"] < baseline["metrics"]["miou"]
    )
