"""P41-4 (#5242): Superlinear multi-hundred-agent concurrency scaling & Blood S0 coverage tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.world_fabric_telemetry import (
    SuperlinearScalingVerdict,
    compute_headroom_concurrency_curve,
    measure_os_headroom,
    run_superlinear_scaling_harness,
    verify_superlinear_compounding,
)
from fractalpus.telemetry.blood_conversion_audit import (
    audit_blood_conversion,
    pair_blood_coverage_with_scaling,
)


def _write_synthetic_blood_repo(repo_root: Path, *, include_ledger: bool = True) -> Path:
    """Create a minimal synthetic repo with a compiled `.blood` crate and optional ledger."""
    crate_dir = repo_root / "fractalpus-native" / "world_fabric_core"
    crate_dir.mkdir(parents=True, exist_ok=True)
    (crate_dir / "package.blood").write_text(
        'package {\n    name: "world_fabric_core",\n    entry: "src/main.blood",\n}\n',
        encoding="utf-8",
    )
    src_dir = crate_dir / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / "main.blood").write_text("fn main() {}\n", encoding="utf-8")

    # Place a compiled binary artifact so discover_blood_crates marks it compiled.
    bin_dir = crate_dir / "target" / "release"
    bin_dir.mkdir(parents=True, exist_ok=True)
    (bin_dir / "world_fabric_core.exe").write_bytes(b"ELF_OR_PE_SYNTHETIC_BLOOD_BINARY")

    if include_ledger:
        ops_dir = repo_root / ".ops"
        ops_dir.mkdir(parents=True, exist_ok=True)
        events = [
            {
                "kind": "native_blood",
                "capability_id": "native_blood.world_fabric_core",
                "stage": "effective",
                "used_native": True,
                "details": {
                    "target": "world_fabric_core",
                    "native_ms": 2.5,
                    "python_baseline_ms": 25.0,
                    "rss_mb": 14.0,
                    "python_rss_mb": 64.0,
                },
            },
            {
                "kind": "native_blood",
                "capability_id": "native_blood.world_fabric_core",
                "stage": "effective",
                "used_native": True,
                "details": {
                    "target": "world_fabric_core",
                    "native_ms": 3.5,
                    "python_baseline_ms": 27.0,
                    "rss_mb": 16.0,
                    "python_rss_mb": 66.0,
                },
            },
        ]
        (ops_dir / "capability_ledger.jsonl").write_text(
            "\n".join(json.dumps(ev) for ev in events) + "\n",
            encoding="utf-8",
        )

    return repo_root


def test_measure_os_headroom_returns_real_os_metrics() -> None:
    headroom = measure_os_headroom()

    assert isinstance(headroom["ram_total_mb"], (int, float))
    assert headroom["ram_total_mb"] > 0
    assert isinstance(headroom["ram_available_mb"], (int, float))
    assert headroom["ram_available_mb"] > 0
    assert headroom["ram_available_mb"] <= headroom["ram_total_mb"] * 1.05
    assert isinstance(headroom["cpu_count"], int)
    assert headroom["cpu_count"] >= 1
    assert headroom["concurrency_policy"] == "os_headroom_unbounded"
    assert headroom["headroom_source"] == "live_os_probe"
    assert isinstance(headroom["gpu_detected"], bool)
    assert headroom["vram_total_mb"] is None or isinstance(headroom["vram_total_mb"], float)


def test_compute_headroom_concurrency_curve_scales_unbounded() -> None:
    base_headroom = {
        "ram_total_mb": 32768.0,
        "ram_available_mb": 16384.0,
        "cpu_count": 16,
        "gpu_detected": False,
        "vram_total_mb": None,
        "vram_available_mb": None,
    }
    doubled_headroom = {
        "ram_total_mb": 65536.0,
        "ram_available_mb": 32768.0,
        "cpu_count": 32,
        "gpu_detected": False,
        "vram_total_mb": None,
        "vram_available_mb": None,
    }
    large_headroom = {
        "ram_total_mb": 262144.0,
        "ram_available_mb": 196608.0,
        "cpu_count": 512,
        "gpu_detected": False,
        "vram_total_mb": None,
        "vram_available_mb": None,
    }

    base_curve = compute_headroom_concurrency_curve(base_headroom)
    doubled_curve = compute_headroom_concurrency_curve(doubled_headroom)
    large_curve = compute_headroom_concurrency_curve(large_headroom)

    assert base_curve["invented_caps"] is False
    assert base_curve["concurrency_policy"] == "os_headroom_unbounded"
    assert base_curve["ram_governed_seats"] > 0
    assert base_curve["cpu_governed_seats"] > 0
    assert base_curve["sustainable_seats"] == min(
        base_curve["ram_governed_seats"],
        base_curve["cpu_governed_seats"],
    )
    assert base_curve["limiting_resource"] in {"ram", "cpu", "vram"}
    assert isinstance(base_curve["recommended_tiers"], list)
    assert len(base_curve["recommended_tiers"]) >= 1
    assert base_curve["recommended_tiers"] == sorted(set(base_curve["recommended_tiers"]))
    assert max(base_curve["recommended_tiers"]) <= base_curve["sustainable_seats"]

    # Doubling RAM and CPU must scale sustainable seats upward.
    assert doubled_curve["sustainable_seats"] > base_curve["sustainable_seats"]
    assert doubled_curve["ram_governed_seats"] > base_curve["ram_governed_seats"]
    assert doubled_curve["cpu_governed_seats"] > base_curve["cpu_governed_seats"]

    # Large headroom must scale past 5000 seats with zero invented cap.
    assert large_curve["invented_caps"] is False
    assert large_curve["sustainable_seats"] > 5000


def test_verify_superlinear_compounding_passes_and_detects_regressions() -> None:
    good_tiers: list[dict[str, Any]] = [
        {
            "active_seats": 1,
            "zero_dollar_hit_rate": 0.45,
            "effective_cost_per_agent_usd": 0.010,
            "median_state_age_ms": 120.0,
        },
        {
            "active_seats": 10,
            "zero_dollar_hit_rate": 0.78,
            "effective_cost_per_agent_usd": 0.004,
            "median_state_age_ms": 65.0,
        },
        {
            "active_seats": 50,
            "zero_dollar_hit_rate": 0.94,
            "effective_cost_per_agent_usd": 0.001,
            "median_state_age_ms": 30.0,
        },
    ]
    verdict = verify_superlinear_compounding(good_tiers)
    assert isinstance(verdict, SuperlinearScalingVerdict)
    assert verdict.passed is True
    assert verdict.monotonic_hit_rate_improved is True
    assert verdict.monotonic_cost_reduced is True
    assert verdict.latency_or_state_age_reduced is True
    assert verdict.hit_rate_gain > 0.0
    assert verdict.cost_reduction_ratio > 1.0 or verdict.cost_reduction_ratio > 0.0
    assert verdict.peak_seats == 50
    assert verdict.reasons == []

    # Fewer than 2 tiers must fail with descriptive reason.
    single_verdict = verify_superlinear_compounding([good_tiers[0]])
    assert single_verdict.passed is False
    assert len(single_verdict.reasons) >= 1

    # Hit-rate regression must fail with descriptive reason.
    hit_rate_regressed = [
        good_tiers[0],
        {
            "active_seats": 10,
            "zero_dollar_hit_rate": 0.30,
            "effective_cost_per_agent_usd": 0.004,
            "median_state_age_ms": 65.0,
        },
    ]
    hr_verdict = verify_superlinear_compounding(hit_rate_regressed)
    assert hr_verdict.passed is False
    assert hr_verdict.monotonic_hit_rate_improved is False
    assert len(hr_verdict.reasons) >= 1

    # Cost increase must fail with descriptive reason.
    cost_regressed = [
        good_tiers[0],
        {
            "active_seats": 10,
            "zero_dollar_hit_rate": 0.80,
            "effective_cost_per_agent_usd": 0.025,
            "median_state_age_ms": 65.0,
        },
    ]
    cost_verdict = verify_superlinear_compounding(cost_regressed)
    assert cost_verdict.passed is False
    assert cost_verdict.monotonic_cost_reduced is False
    assert len(cost_verdict.reasons) >= 1


def test_run_superlinear_scaling_harness_live_200_seats(tmp_path: Path) -> None:
    out_file = tmp_path / "scaling.json"
    receipt = run_superlinear_scaling_harness(
        tiers=(1, 10, 50, 200),
        ops_per_seat=18,
        output_path=out_file,
    )

    assert receipt["verification_tier"] == "live_verified"
    assert receipt["superlinear_network_effect_verified"] is True

    verdict = receipt["verdict"]
    assert verdict["passed"] is True
    assert verdict["monotonic_hit_rate_improved"] is True
    assert verdict["monotonic_cost_reduced"] is True
    assert verdict["peak_seats"] == 200

    sha = receipt["snapshot_sha256"]
    assert isinstance(sha, str) and len(sha) == 64
    assert all(ch in "0123456789abcdef" for ch in sha.lower())

    assert out_file.is_file()
    persisted = json.loads(out_file.read_text(encoding="utf-8"))
    assert persisted["snapshot_sha256"] == sha
    assert persisted["verification_tier"] == "live_verified"
    assert persisted["verdict"]["passed"] is True


@pytest.mark.parametrize(
    "kwargs",
    [
        {"live_os_probe": False},
        {
            "headroom_override": {
                "ram_total_mb": 32768.0,
                "ram_available_mb": 16384.0,
                "cpu_count": 16,
                "gpu_detected": False,
                "vram_total_mb": None,
                "vram_available_mb": None,
            }
        },
    ],
)
def test_honesty_ladder_downgrades_non_live_harness(kwargs: dict[str, Any]) -> None:
    receipt = run_superlinear_scaling_harness(
        tiers=(1, 10),
        ops_per_seat=8,
        **kwargs,
    )
    assert receipt["verification_tier"] == "unit_verified"


def test_blood_conversion_and_scaling_pairing_live_and_honesty_downgrade(tmp_path: Path) -> None:
    live_repo = _write_synthetic_blood_repo(tmp_path / "live_repo", include_ledger=True)
    audit_report = audit_blood_conversion(live_repo)

    assert audit_report["ledger_present"] is True
    assert audit_report["terminal_event_count"] == 2
    assert audit_report["gate_passed"] is True

    live_scaling = run_superlinear_scaling_harness(
        tiers=(1, 10, 50),
        ops_per_seat=18,
    )
    assert live_scaling["verification_tier"] == "live_verified"

    paired_live = pair_blood_coverage_with_scaling(audit_report, live_scaling)
    assert paired_live["verification_tier"] == "live_verified"
    assert paired_live["paired_ok"] is True
    assert paired_live["honesty_breakdown"]["scaling_verification_tier"] == "live_verified"
    assert paired_live["honesty_breakdown"]["blood_ledger_live"] is True

    blood_cov = paired_live["blood_coverage"]
    assert blood_cov["active_native_hit_rate"] > 0.0
    assert blood_cov["mean_speedup_factor"] is not None
    assert blood_cov["mean_speedup_factor"] > 1.0
    assert blood_cov["mean_rss_savings_mb"] is not None
    assert blood_cov["mean_rss_savings_mb"] > 0.0

    # Downgrade case 1: unit_verified scaling receipt paired with live audit -> unit_verified.
    unit_scaling = run_superlinear_scaling_harness(
        tiers=(1, 10),
        ops_per_seat=8,
        live_os_probe=False,
    )
    assert unit_scaling["verification_tier"] == "unit_verified"
    paired_unit_scaling = pair_blood_coverage_with_scaling(audit_report, unit_scaling)
    assert paired_unit_scaling["verification_tier"] == "unit_verified"

    # Downgrade case 2: live scaling receipt paired with no-ledger audit -> unit_verified.
    no_ledger_repo = _write_synthetic_blood_repo(tmp_path / "no_ledger_repo", include_ledger=False)
    no_ledger_audit = audit_blood_conversion(no_ledger_repo)
    assert no_ledger_audit["ledger_present"] is False
    paired_no_ledger = pair_blood_coverage_with_scaling(no_ledger_audit, live_scaling)
    assert paired_no_ledger["verification_tier"] == "unit_verified"
    assert paired_no_ledger["honesty_breakdown"]["blood_ledger_live"] is False
