"""Behavioral tests for P32-4 Continuous E2E Benchmark Suite and Pre-Cut Gate integration."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.benchmarks.continuous_e2e_suite import (
    BenchmarkReceipt,
    CostReceipts,
    RegressionTolerances,
    evaluate_benchmark_regression,
    load_benchmark_receipt,
    run_continuous_e2e_benchmark_gate,
    save_benchmark_receipt,
    validate_capture_airlock,
    validate_verification_tier,
)
from fractalpus.release_train.precut_hard_gate import (
    PrecutHardGate,
    run_precut_hard_gate,
)


def _make_clean_repo(tmp_path: Path) -> Path:
    """Create a minimal valid repository fixture on disk for pre-cut gate tests."""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)

    (repo / "pyproject.toml").write_text(
        '[project]\n'
        'name = "fractalpus"\n'
        'version = "1.2.3"\n\n'
        "[tool.setuptools.packages.find]\n"
        'include = ["fractalpus*"]\n',
        encoding="utf-8",
    )
    (repo / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "1.2.3"}, indent=2),
        encoding="utf-8",
    )

    pkg_dir = repo / "fractalpus"
    commands_dir = pkg_dir / "commands"
    commands_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "__init__.py").write_text('"""Sample package."""\n', encoding="utf-8")
    (commands_dir / "__init__.py").write_text('"""Sample commands."""\n', encoding="utf-8")
    (commands_dir / "sample_cmd.py").write_text(
        '"""Clean sample command module."""\n\n'
        "from fractalpus.release_train.precut_hard_gate import SCHEMA_VERSION\n\n"
        "def get_schema() -> str:\n"
        "    return SCHEMA_VERSION\n",
        encoding="utf-8",
    )

    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "state.json").write_text(
        json.dumps({"status": "ok", "version": "1.2.3"}),
        encoding="utf-8",
    )
    return repo


def _make_receipt(
    repo_root: Path,
    *,
    suite_id: str = "p32-e2e-suite",
    verification_tier: str = "unit_verified",
    visual_frame_coherence: float = 0.96,
    spectral_audio_health: float = 0.95,
    hardware_input_purity: float = 1.0,
    wall_clock_ms: float = 1000.0,
    s0_usd: float = 0.01,
    s1_usd: float = 0.02,
    s2_usd: float = 0.07,
    hollowing_shortcuts_detected: tuple[str, ...] = (),
    capture_paths: tuple[str, ...] | None = None,
    recorded_utc: str = "2026-12-30T00:00:00Z",
) -> BenchmarkReceipt:
    if capture_paths is None:
        capture_paths = (str(repo_root / ".ops" / "captures" / "frame_001.png"),)
    return BenchmarkReceipt(
        suite_id=suite_id,
        verification_tier=verification_tier,
        visual_frame_coherence=visual_frame_coherence,
        spectral_audio_health=spectral_audio_health,
        hardware_input_purity=hardware_input_purity,
        wall_clock_ms=wall_clock_ms,
        cost_receipts=CostReceipts(s0_usd=s0_usd, s1_usd=s1_usd, s2_usd=s2_usd),
        hollowing_shortcuts_detected=hollowing_shortcuts_detected,
        capture_paths=capture_paths,
        recorded_utc=recorded_utc,
        metadata={"scenario": "continuous_e2e"},
    )


# ---------------------------------------------------------------------------
# 1. Receipt creation, JSON save/load round-trip, and 5-axis aggregation
# ---------------------------------------------------------------------------


def test_receipt_creation_json_roundtrip_and_five_axis_aggregation(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    capture_file = repo / ".ops" / "captures" / "shot.png"

    receipt = BenchmarkReceipt(
        suite_id="p32-roundtrip",
        verification_tier="live_verified",
        visual_frame_coherence=0.94,
        spectral_audio_health=0.91,
        hardware_input_purity=1.0,
        wall_clock_ms=2450.5,
        cost_receipts=CostReceipts(s0_usd=0.005, s1_usd=0.015, s2_usd=0.08),
        hollowing_shortcuts_detected=(),
        capture_paths=(str(capture_file),),
        recorded_utc="2026-12-30T12:00:00Z",
        metadata={"host": "ci-runner"},
    )

    assert receipt.cost_receipts.total_usd == pytest.approx(0.10)

    out_path = repo / ".ops" / "benchmarks" / "receipt.json"
    saved_path = save_benchmark_receipt(receipt, out_path)
    assert saved_path.exists()

    loaded = load_benchmark_receipt(saved_path)
    assert loaded == receipt
    assert loaded.visual_frame_coherence == pytest.approx(0.94)
    assert loaded.spectral_audio_health == pytest.approx(0.91)
    assert loaded.hardware_input_purity == pytest.approx(1.0)
    assert loaded.wall_clock_ms == pytest.approx(2450.5)
    assert loaded.cost_receipts.total_usd == pytest.approx(0.10)
    assert loaded.capture_paths == (str(capture_file),)
    assert loaded.metadata == {"host": "ci-runner"}


def test_cost_receipts_rejects_negative_and_non_finite_values() -> None:
    with pytest.raises(ValueError):
        CostReceipts(s0_usd=-0.01, s1_usd=0.0, s2_usd=0.0)
    with pytest.raises(ValueError):
        CostReceipts(s0_usd=float("nan"), s1_usd=0.0, s2_usd=0.0)
    with pytest.raises(ValueError):
        CostReceipts(s0_usd=0.0, s1_usd=float("inf"), s2_usd=0.0)


# ---------------------------------------------------------------------------
# 2. Regression failure detection on EACH of the 5 axes individually
# ---------------------------------------------------------------------------


def test_regression_blocks_visual_frame_coherence_drop(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    baseline = _make_receipt(repo, visual_frame_coherence=0.96)
    current = _make_receipt(repo, visual_frame_coherence=0.90)

    report = evaluate_benchmark_regression(current, baseline, repo_root=repo)

    assert report.verdict == "block"
    assert report.passed is False
    assert "visual_frame_coherence" in report.failed_axes
    assert report.axis_deltas["visual_frame_coherence"] == pytest.approx(-0.06)
    assert len(report.remediation) > 0


def test_regression_blocks_spectral_audio_health_drop(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    baseline = _make_receipt(repo, spectral_audio_health=0.95)
    current = _make_receipt(repo, spectral_audio_health=0.88)

    report = evaluate_benchmark_regression(current, baseline, repo_root=repo)

    assert report.verdict == "block"
    assert report.passed is False
    assert "spectral_audio_health" in report.failed_axes
    assert report.axis_deltas["spectral_audio_health"] == pytest.approx(-0.07)
    assert len(report.remediation) > 0


def test_regression_blocks_hardware_input_purity_drop(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    baseline = _make_receipt(repo, hardware_input_purity=1.0)
    current = _make_receipt(repo, hardware_input_purity=0.95)

    report = evaluate_benchmark_regression(current, baseline, repo_root=repo)

    assert report.verdict == "block"
    assert report.passed is False
    assert "hardware_input_purity" in report.failed_axes
    assert report.axis_deltas["hardware_input_purity"] == pytest.approx(-0.05)
    assert len(report.remediation) > 0


def test_regression_blocks_canon_law_1_hollowing_shortcuts(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    baseline = _make_receipt(repo, hardware_input_purity=1.0)
    current = _make_receipt(
        repo,
        hardware_input_purity=1.0,
        hollowing_shortcuts_detected=("blender_background_python", "cdp_runtime_evaluate"),
    )

    report = evaluate_benchmark_regression(current, baseline, repo_root=repo)

    assert report.verdict == "block"
    assert report.passed is False
    assert "hardware_input_purity" in report.failed_axes
    assert len(report.remediation) > 0


def test_regression_blocks_wall_clock_ms_increase(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    baseline = _make_receipt(repo, wall_clock_ms=1000.0)
    current = _make_receipt(repo, wall_clock_ms=1250.0)

    report = evaluate_benchmark_regression(current, baseline, repo_root=repo)

    assert report.verdict == "block"
    assert report.passed is False
    assert "wall_clock_ms" in report.failed_axes
    assert report.axis_deltas["wall_clock_ms"] == pytest.approx(250.0)
    assert len(report.remediation) > 0


def test_regression_blocks_cost_total_usd_increase(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    baseline = _make_receipt(repo, s0_usd=0.01, s1_usd=0.02, s2_usd=0.07)
    current = _make_receipt(repo, s0_usd=0.02, s1_usd=0.03, s2_usd=0.10)

    report = evaluate_benchmark_regression(current, baseline, repo_root=repo)

    assert report.verdict == "block"
    assert report.passed is False
    assert "cost_total_usd" in report.failed_axes
    assert report.axis_deltas["cost_total_usd"] == pytest.approx(0.05)
    assert len(report.remediation) > 0


# ---------------------------------------------------------------------------
# 3. Passing non-regression within RegressionTolerances
# ---------------------------------------------------------------------------


def test_non_regression_passes_within_tolerances(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    tolerances = RegressionTolerances(
        visual_frame_coherence_max_drop=0.02,
        spectral_audio_health_max_drop=0.02,
        hardware_input_purity_max_drop=0.0,
        min_hardware_input_purity=1.0,
        wall_clock_ms_max_increase_ratio=0.10,
        cost_usd_max_increase_ratio=0.10,
    )
    baseline = _make_receipt(
        repo,
        visual_frame_coherence=0.96,
        spectral_audio_health=0.95,
        hardware_input_purity=1.0,
        wall_clock_ms=1000.0,
        s0_usd=0.01,
        s1_usd=0.02,
        s2_usd=0.07,
    )
    current = _make_receipt(
        repo,
        visual_frame_coherence=0.95,  # -0.01 <= 0.02
        spectral_audio_health=0.94,   # -0.01 <= 0.02
        hardware_input_purity=1.0,    # 0.0 <= 0.0
        wall_clock_ms=1050.0,         # +5% <= 10%
        s0_usd=0.01,
        s1_usd=0.02,
        s2_usd=0.075,                 # +5% <= 10%
    )

    report = evaluate_benchmark_regression(
        current,
        baseline,
        tolerances=tolerances,
        repo_root=repo,
    )

    assert report.verdict == "pass"
    assert report.passed is True
    assert report.failed_axes == []
    assert report.remediation == []
    assert set(report.axis_deltas) >= {
        "visual_frame_coherence",
        "spectral_audio_health",
        "hardware_input_purity",
        "wall_clock_ms",
        "cost_total_usd",
    }


# ---------------------------------------------------------------------------
# 4. Local capture airlock enforcement
# ---------------------------------------------------------------------------


def test_capture_airlock_allows_ops_and_external_temp_paths(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    external_dir = tmp_path / "external_captures"
    external_dir.mkdir()

    ops_capture = repo / ".ops" / "captures" / "frame.png"
    ext_capture = external_dir / "frame.png"

    result = validate_capture_airlock([ops_capture, ext_capture], repo)

    assert result.passed is True
    assert result.violations == ()
    assert len(result.checked_paths) == 2


def test_capture_airlock_blocks_git_tracked_absolute_and_relative_paths(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    tracked_abs = repo / "assets" / "frame.png"

    result = validate_capture_airlock([tracked_abs, "assets/frame.png"], repo)

    assert result.passed is False
    assert len(result.violations) == 2
    for violation in result.violations:
        assert isinstance(violation, dict)
        assert violation.get("path")
        assert violation.get("reason")


def test_evaluate_regression_blocks_on_capture_airlock_violation(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    baseline = _make_receipt(repo)
    current = _make_receipt(repo, capture_paths=("assets/leaked_frame.png",))

    report = evaluate_benchmark_regression(current, baseline, repo_root=repo)

    assert report.verdict == "block"
    assert report.passed is False
    assert report.airlock.passed is False
    assert len(report.airlock.violations) == 1
    assert len(report.remediation) > 0


# ---------------------------------------------------------------------------
# 5. Honest unit_verified vs live_verified semantics
# ---------------------------------------------------------------------------


def test_verification_tier_semantics_and_fail_closed_unrecognized_tier(
    tmp_path: Path,
) -> None:
    ok_unit, _ = validate_verification_tier("unit_verified", require_live=False)
    assert ok_unit is True

    ok_unit_live, reason_unit_live = validate_verification_tier(
        "unit_verified", require_live=True
    )
    assert ok_unit_live is False
    assert reason_unit_live

    ok_live, _ = validate_verification_tier("live_verified", require_live=True)
    assert ok_live is True

    ok_fake, reason_fake = validate_verification_tier(
        "fake_verified", require_live=False
    )
    assert ok_fake is False
    assert reason_fake

    repo = tmp_path / "repo"
    repo.mkdir()
    baseline = _make_receipt(repo, verification_tier="unit_verified")
    current_unit = _make_receipt(repo, verification_tier="unit_verified")

    # unit_verified passes when require_live=False and is NEVER inflated to live_verified
    unit_report = evaluate_benchmark_regression(
        current_unit, baseline, repo_root=repo, require_live=False
    )
    assert unit_report.verdict == "pass"
    assert unit_report.passed is True
    assert unit_report.verification_tier == "unit_verified"

    # unit_verified is blocked when require_live=True
    live_req_report = evaluate_benchmark_regression(
        current_unit, baseline, repo_root=repo, require_live=True
    )
    assert live_req_report.verdict == "block"
    assert live_req_report.passed is False
    assert live_req_report.verification_tier == "unit_verified"
    assert len(live_req_report.remediation) > 0

    # Unrecognized tier is rejected fail-closed via gate runner
    fake_payload = current_unit.to_dict()
    fake_payload["verification_tier"] = "fake_verified"
    fake_report = run_continuous_e2e_benchmark_gate(
        fake_payload, baseline, repo_root=repo, require_live=False
    )
    assert fake_report.verdict == "block"
    assert fake_report.passed is False
    assert len(fake_report.remediation) > 0


# ---------------------------------------------------------------------------
# 6. Live run_precut_hard_gate and PrecutHardGate runtime integration
# ---------------------------------------------------------------------------


def test_precut_hard_gate_backward_compatibility_without_benchmark_args(
    tmp_path: Path,
) -> None:
    repo = _make_clean_repo(tmp_path)

    report = run_precut_hard_gate(repo, static_only=True)

    assert report.verdict == "pass"
    assert report.passed is True
    assert report.failed_checks == []
    assert set(report.checks) == {
        "wheel_import_purity",
        "packaging_parity",
        "nul_byte_canary",
    }
    assert "continuous_e2e_benchmark" not in report.checks


def test_precut_hard_gate_passes_with_valid_benchmark_receipts(
    tmp_path: Path,
) -> None:
    repo = _make_clean_repo(tmp_path)
    baseline = _make_receipt(repo, verification_tier="live_verified")
    current = _make_receipt(repo, verification_tier="live_verified")

    report = run_precut_hard_gate(
        repo,
        static_only=True,
        benchmark_current=current,
        benchmark_baseline=baseline,
        require_live_benchmark=True,
    )

    assert report.verdict == "pass"
    assert report.passed is True
    assert "continuous_e2e_benchmark" in report.checks
    assert report.checks["continuous_e2e_benchmark"].passed is True
    assert report.checks["continuous_e2e_benchmark"].status == "pass"

    # Also verify PrecutHardGate class integration with saved JSON files
    cur_file = save_benchmark_receipt(current, repo / ".ops" / "cur.json")
    base_file = save_benchmark_receipt(baseline, repo / ".ops" / "base.json")
    gate = PrecutHardGate(
        repo,
        static_only=True,
        benchmark_current=cur_file,
        benchmark_baseline=base_file,
        require_live_benchmark=True,
    )
    class_report = gate.run()
    assert class_report.verdict == "pass"
    assert class_report.passed is True
    assert class_report.checks["continuous_e2e_benchmark"].passed is True


def test_precut_hard_gate_blocks_on_regression_airlock_and_unverified_live(
    tmp_path: Path,
) -> None:
    repo = _make_clean_repo(tmp_path)
    baseline = _make_receipt(repo, verification_tier="live_verified")

    # 1. Regression block
    regressed = _make_receipt(
        repo,
        verification_tier="live_verified",
        visual_frame_coherence=0.80,
    )
    reg_report = run_precut_hard_gate(
        repo,
        static_only=True,
        benchmark_current=regressed,
        benchmark_baseline=baseline,
    )
    assert reg_report.verdict == "block"
    assert reg_report.passed is False
    assert "continuous_e2e_benchmark" in reg_report.failed_checks
    assert len(reg_report.remediation) > 0

    # 2. Airlock violation block
    leaked = _make_receipt(
        repo,
        verification_tier="live_verified",
        capture_paths=("assets/forbidden.png",),
    )
    airlock_report = PrecutHardGate(repo, static_only=True).run(
        benchmark_current=leaked,
        benchmark_baseline=baseline,
    )
    assert airlock_report.verdict == "block"
    assert airlock_report.passed is False
    assert "continuous_e2e_benchmark" in airlock_report.failed_checks
    assert len(airlock_report.remediation) > 0

    # 3. require_live_benchmark=True with unit_verified block
    unit_only = _make_receipt(repo, verification_tier="unit_verified")
    live_report = PrecutHardGate(repo, static_only=True).run(
        benchmark_current=unit_only,
        benchmark_baseline=baseline,
        require_live_benchmark=True,
    )
    assert live_report.verdict == "block"
    assert live_report.passed is False
    assert "continuous_e2e_benchmark" in live_report.failed_checks
    assert len(live_report.remediation) > 0
