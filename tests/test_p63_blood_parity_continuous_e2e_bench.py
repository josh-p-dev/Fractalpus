"""Behavioral tests for Blood *_s0 dynamic discovery, parity receipts, and E2E gating."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.benchmarks import blood_control_crates_parity, continuous_e2e_suite
from fractalpus.benchmarks.blood_control_crates_parity import (
    NATIVE_ROOT,
    DiscoveredS0Crate,
    ParityCaseResult,
    audit_crate_hazards,
    build_s0_parity_summary,
    discover_s0_crates,
    evaluate_parity_cases,
    summarize_latencies,
)
from fractalpus.benchmarks.continuous_e2e_suite import (
    BenchmarkReceipt,
    CostReceipts,
    evaluate_blood_parity_report,
    run_continuous_e2e_benchmark_gate,
    save_benchmark_receipt,
)


def _make_receipt(
    *,
    suite_id: str = "p63-blood-parity-e2e",
    verification_tier: str = "unit_verified",
) -> BenchmarkReceipt:
    return BenchmarkReceipt(
        suite_id=suite_id,
        verification_tier=verification_tier,
        visual_frame_coherence=0.98,
        spectral_audio_health=0.97,
        hardware_input_purity=1.0,
        wall_clock_ms=120.0,
        cost_receipts=CostReceipts(s0_usd=0.0, s1_usd=0.01, s2_usd=0.02),
        hollowing_shortcuts_detected=(),
        capture_paths=(),
        recorded_utc="2026-12-30T00:00:00Z",
    )


def _make_passing_parity_summary(
    *,
    speedups: tuple[float, ...] = (3.5, 5.0),
    discovered_count: int = 2,
) -> dict[str, Any]:
    reports = []
    for idx, speedup in enumerate(speedups):
        blood_lat = summarize_latencies([10.0, 10.0, 10.0])
        py_lat = summarize_latencies([10.0 * speedup, 10.0 * speedup, 10.0 * speedup])
        reports.append(
            evaluate_parity_cases(
                crate_id=f"demo_crate_{idx}_s0",
                crate_dir=f"fractalpus-native/demo_crate_{idx}_s0",
                cases=[
                    ParityCaseResult(case_id="case_ok_a", passed=True, detail="matched"),
                    ParityCaseResult(case_id="case_ok_b", passed=True, detail="matched"),
                ],
                blood_cli_latency=blood_lat,
                python_cli_latency=py_lat,
                hazard_violations=[],
            )
        )
    discovered = [
        DiscoveredS0Crate(
            crate_id=f"demo_crate_{idx}_s0",
            crate_dir=f"fractalpus-native/demo_crate_{idx}_s0",
            package_name=f"demo_crate_{idx}",
            entry="main.blood",
            blood_files=("main.blood",),
            has_package_blood=True,
        )
        for idx in range(discovered_count)
    ]
    return build_s0_parity_summary(reports, discovered_s0_crates=discovered)


class TestDynamicS0Discovery:
    def test_discovers_dropin_crates_and_filters_invalid_dirs(self, tmp_path: Path) -> None:
        native_root = tmp_path / "fractalpus-native"
        native_root.mkdir()

        # Drop-in crate with package.blood metadata and a negative_compile subdir.
        custom_dir = native_root / "custom_dropin_s0"
        custom_dir.mkdir()
        (custom_dir / "package.blood").write_text(
            'package {\n    name: "custom_dropin_pkg",\n    entry: "src/main.blood",\n}\n',
            encoding="utf-8",
        )
        (custom_dir / "main.blood").write_text("fn main() {}\n", encoding="utf-8")
        neg_sub = custom_dir / "negative_compile"
        neg_sub.mkdir()
        (neg_sub / "bad.blood").write_text("let x = std.Unsafe;\n", encoding="utf-8")

        # Second drop-in crate without package.blood (must fall back to dir name).
        fallback_dir = native_root / "fallback_name_s0"
        fallback_dir.mkdir()
        (fallback_dir / "entry.blood").write_text("fn main() {}\n", encoding="utf-8")

        # Non-_s0 directory (must be ignored).
        non_s0 = native_root / "helper_lib"
        non_s0.mkdir()
        (non_s0 / "lib.blood").write_text("fn helper() {}\n", encoding="utf-8")

        # *_s0 directory containing only negative_compile/*.blood (must be ignored).
        only_neg = native_root / "only_negative_s0"
        (only_neg / "negative_compile").mkdir(parents=True)
        (only_neg / "negative_compile" / "fail.blood").write_text("fn bad() {}\n", encoding="utf-8")

        # *_s0 directory with no .blood files (must be ignored).
        empty_s0 = native_root / "empty_s0"
        empty_s0.mkdir()
        (empty_s0 / "README.md").write_text("empty\n", encoding="utf-8")

        discovered = discover_s0_crates(native_root)
        by_id = {c.crate_id: c for c in discovered}

        assert {"custom_dropin_s0", "fallback_name_s0"}.issubset(by_id)
        assert "helper_lib" not in by_id
        assert "only_negative_s0" not in by_id
        assert "empty_s0" not in by_id

        custom = by_id["custom_dropin_s0"]
        assert custom.package_name == "custom_dropin_pkg"
        assert custom.entry == "src/main.blood"
        assert custom.has_package_blood is True
        assert custom.blood_files == ("main.blood", "package.blood")
        assert all("negative_compile" not in f for f in custom.blood_files)
        assert custom.to_dict()["crate_id"] == "custom_dropin_s0"

        fallback = by_id["fallback_name_s0"]
        assert fallback.package_name == "fallback_name_s0"
        assert fallback.entry == ""
        assert fallback.has_package_blood is False
        assert fallback.blood_files == ("entry.blood",)

    def test_discovers_real_repo_s0_crates(self) -> None:
        discovered = discover_s0_crates(NATIVE_ROOT)
        assert len(discovered) >= 1
        for crate in discovered:
            assert crate.crate_id.endswith("_s0")
            assert len(crate.blood_files) >= 1
            assert all(f.endswith(".blood") for f in crate.blood_files)
            assert all("negative_compile" not in f for f in crate.blood_files)


class TestParityMismatchAndHazards:
    def test_evaluate_parity_cases_rejects_mismatch_empty_and_hazards(self) -> None:
        passing_cases = [
            ParityCaseResult(case_id="c1", passed=True),
            ParityCaseResult(case_id="c2", passed=True),
        ]
        ok_report = evaluate_parity_cases("alpha_s0", "fractalpus-native/alpha_s0", passing_cases)
        assert ok_report.all_passed is True
        assert ok_report.cases_total == 2
        assert ok_report.cases_passed == 2

        mismatch_report = evaluate_parity_cases(
            "beta_s0",
            "fractalpus-native/beta_s0",
            [
                ParityCaseResult(case_id="c1", passed=True),
                ParityCaseResult(case_id="c2", passed=False, detail="output diverged"),
            ],
        )
        assert mismatch_report.all_passed is False
        assert mismatch_report.cases_total == 2
        assert mismatch_report.cases_passed == 1

        empty_report = evaluate_parity_cases("empty_s0", "fractalpus-native/empty_s0", [])
        assert empty_report.all_passed is False
        assert empty_report.cases_total == 0

        hazard_report = evaluate_parity_cases(
            "hazard_s0",
            "fractalpus-native/hazard_s0",
            passing_cases,
            hazard_violations=["hazard_s0/main.blood: forbidden std.Unsafe reference"],
        )
        assert hazard_report.all_passed is False
        assert len(hazard_report.hazard_violations) == 1

        summary = build_s0_parity_summary([ok_report, hazard_report])
        assert summary["all_passed"] is False
        assert summary["hazard_violations_total"] == 1
        assert summary["crates_total"] == 2
        assert summary["crates_passed"] == 1

    def test_audit_crate_hazards_catches_unsafe_and_ignores_comments(self, tmp_path: Path) -> None:
        clean_crate = tmp_path / "clean_s0"
        clean_crate.mkdir()
        (clean_crate / "main.blood").write_text(
            "// Do not call std.Unsafe here\nfn main() -> i32 { 0 }\n",
            encoding="utf-8",
        )
        neg_dir = clean_crate / "negative_compile"
        neg_dir.mkdir()
        (neg_dir / "bad_neg.blood").write_text("fn f() { std.Unsafe(); }\n", encoding="utf-8")
        assert audit_crate_hazards(clean_crate) == []

        unsafe_crate = tmp_path / "unsafe_s0"
        unsafe_crate.mkdir()
        (unsafe_crate / "main.blood").write_text(
            "// comment mentioning std.Unsafe\nfn f() { std.Unsafe(); }\n",
            encoding="utf-8",
        )
        violations = audit_crate_hazards(unsafe_crate)
        assert len(violations) == 1
        assert "std.Unsafe" in violations[0]


class TestLatencySpeedupReceipts:
    def test_summarize_latencies_and_summary_json_receipt(self) -> None:
        blood_lat = summarize_latencies([12.0, 10.0, 11.0, 10.5, 20.0])
        py_lat = summarize_latencies([44.0, 40.0, 42.0, 43.0, 50.0])

        assert blood_lat.samples == 5
        assert blood_lat.min_ms == 10.0
        assert blood_lat.p50_ms == 11.0
        assert blood_lat.max_ms == 20.0
        assert blood_lat.p95_ms > blood_lat.p50_ms

        assert py_lat.p50_ms == 43.0

        r1 = evaluate_parity_cases(
            "fast_a_s0",
            "fractalpus-native/fast_a_s0",
            [ParityCaseResult(case_id="a1", passed=True)],
            blood_cli_latency=blood_lat,
            python_cli_latency=py_lat,
        )
        assert r1.cli_speedup_x == round(43.0 / 11.0, 2)

        r2 = evaluate_parity_cases(
            "fast_b_s0",
            "fractalpus-native/fast_b_s0",
            [ParityCaseResult(case_id="b1", passed=True)],
            blood_cli_latency=summarize_latencies([10.0, 10.0, 10.0]),
            python_cli_latency=summarize_latencies([60.0, 60.0, 60.0]),
        )
        assert r2.cli_speedup_x == 6.0

        discovered = [
            DiscoveredS0Crate(
                crate_id="fast_a_s0",
                crate_dir="fractalpus-native/fast_a_s0",
                package_name="fast_a",
                entry="main.blood",
                blood_files=("main.blood",),
                has_package_blood=True,
            ),
            DiscoveredS0Crate(
                crate_id="fast_b_s0",
                crate_dir="fractalpus-native/fast_b_s0",
                package_name="fast_b",
                entry="main.blood",
                blood_files=("main.blood",),
                has_package_blood=True,
            ),
        ]
        summary = build_s0_parity_summary([r1, r2], discovered_s0_crates=discovered)
        assert summary["schema_version"] == "BloodControlCratesParityV1"
        assert summary["all_passed"] is True
        assert summary["discovered_s0_count"] == 2
        assert summary["min_cli_speedup_x"] == r1.cli_speedup_x
        assert summary["median_cli_speedup_x"] == round((r1.cli_speedup_x + r2.cli_speedup_x) / 2.0, 2)
        assert len(summary["reports"]) == 2

        roundtrip = json.loads(json.dumps(summary))
        assert roundtrip["min_cli_speedup_x"] == r1.cli_speedup_x
        assert roundtrip["discovered_s0_count"] == 2


class TestContinuousE2EIntegration:
    def test_passing_dict_and_file_path_reports(self, tmp_path: Path) -> None:
        receipt = _make_receipt()
        summary = _make_passing_parity_summary(speedups=(2.5, 4.0), discovered_count=2)

        report_from_dict = run_continuous_e2e_benchmark_gate(
            receipt,
            repo_root=tmp_path,
            blood_parity=summary,
            min_blood_speedup_x=2.0,
            require_discovered_s0=True,
        )
        assert report_from_dict.passed is True
        assert report_from_dict.verdict == "pass"
        assert "blood_parity" in report_from_dict.details
        assert report_from_dict.axis_deltas["blood_min_cli_speedup_x"] == 2.5

        parity_path = tmp_path / "blood_parity.json"
        parity_path.write_text(json.dumps(summary), encoding="utf-8")
        report_from_path = run_continuous_e2e_benchmark_gate(
            receipt,
            repo_root=tmp_path,
            blood_parity=parity_path,
            min_blood_speedup_x=2.0,
            require_discovered_s0=True,
        )
        assert report_from_path.passed is True
        assert report_from_path.verdict == "pass"
        assert report_from_path.details["blood_parity"]["passed"] is True
        assert report_from_path.axis_deltas["blood_min_cli_speedup_x"] == 2.5

    def test_blocks_parity_mismatch(self, tmp_path: Path) -> None:
        summary = {
            "schema_version": "BloodControlCratesParityV1",
            "all_passed": False,
            "discovered_s0_count": 1,
            "reports": [
                {
                    "crate_id": "mismatch_s0",
                    "cases_total": 3,
                    "cases_passed": 2,
                    "all_passed": False,
                    "cli_speedup_x": 3.0,
                    "hazard_violations": [],
                }
            ],
        }
        eval_res = evaluate_blood_parity_report(summary)
        assert eval_res.passed is False
        assert "mismatch_s0" in eval_res.failed_crates

        gate = run_continuous_e2e_benchmark_gate(
            _make_receipt(), repo_root=tmp_path, blood_parity=summary
        )
        assert gate.passed is False
        assert gate.verdict == "block"
        assert "blood_control_crates_parity" in gate.failed_axes

    def test_blocks_hazard_violation(self, tmp_path: Path) -> None:
        summary = {
            "schema_version": "BloodControlCratesParityV1",
            "all_passed": True,
            "discovered_s0_count": 1,
            "hazard_violations_total": 1,
            "reports": [
                {
                    "crate_id": "hazard_s0",
                    "cases_total": 1,
                    "cases_passed": 1,
                    "all_passed": True,
                    "cli_speedup_x": 4.0,
                    "hazard_violations": ["hazard_s0/main.blood: forbidden std.Unsafe reference"],
                }
            ],
        }
        gate = run_continuous_e2e_benchmark_gate(
            _make_receipt(), repo_root=tmp_path, blood_parity=summary
        )
        assert gate.passed is False
        assert "blood_control_crates_parity" in gate.failed_axes
        assert len(gate.details["blood_parity"]["hazard_violations"]) == 1

    def test_blocks_speedup_regression(self, tmp_path: Path) -> None:
        summary = _make_passing_parity_summary(speedups=(1.2, 3.0), discovered_count=2)
        gate = run_continuous_e2e_benchmark_gate(
            _make_receipt(),
            repo_root=tmp_path,
            blood_parity=summary,
            min_blood_speedup_x=2.0,
        )
        assert gate.passed is False
        assert "blood_control_crates_parity" in gate.failed_axes
        assert gate.axis_deltas["blood_min_cli_speedup_x"] == 1.2

    def test_blocks_when_require_discovered_s0_and_zero_found(self, tmp_path: Path) -> None:
        summary = _make_passing_parity_summary(speedups=(3.0,), discovered_count=0)
        gate = run_continuous_e2e_benchmark_gate(
            _make_receipt(),
            repo_root=tmp_path,
            blood_parity=summary,
            require_discovered_s0=True,
        )
        assert gate.passed is False
        assert "blood_control_crates_parity" in gate.failed_axes


class TestCLIEntrypoints:
    def test_blood_parity_discover_s0_json_cli(self, capsys: Any) -> None:
        rc = blood_control_crates_parity.main(["--discover-s0", "--json"])
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["discovered_s0_count"] >= 1
        assert payload["all_passed"] is True
        assert payload["hazard_violations_total"] == 0

    def test_continuous_e2e_suite_main_pass_and_block(self, tmp_path: Path, capsys: Any) -> None:
        current_path = save_benchmark_receipt(_make_receipt(), tmp_path / "current.json")

        pass_parity_path = tmp_path / "pass_parity.json"
        pass_parity_path.write_text(
            json.dumps(_make_passing_parity_summary(speedups=(2.5,), discovered_count=1)),
            encoding="utf-8",
        )
        rc_pass = continuous_e2e_suite.main(
            [
                "--current",
                str(current_path),
                "--blood-parity",
                str(pass_parity_path),
                "--repo-root",
                str(tmp_path),
                "--json",
            ]
        )
        assert rc_pass == 0
        pass_out = json.loads(capsys.readouterr().out)
        assert pass_out["passed"] is True
        assert pass_out["verdict"] == "pass"

        fail_parity_path = tmp_path / "fail_parity.json"
        fail_parity_path.write_text(
            json.dumps(
                {
                    "schema_version": "BloodControlCratesParityV1",
                    "all_passed": False,
                    "discovered_s0_count": 1,
                    "reports": [
                        {
                            "crate_id": "broken_s0",
                            "cases_total": 2,
                            "cases_passed": 1,
                            "all_passed": False,
                            "cli_speedup_x": 2.0,
                            "hazard_violations": [],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        rc_fail = continuous_e2e_suite.main(
            [
                "--current",
                str(current_path),
                "--blood-parity",
                str(fail_parity_path),
                "--repo-root",
                str(tmp_path),
                "--json",
            ]
        )
        assert rc_fail == 1
        fail_out = json.loads(capsys.readouterr().out)
        assert fail_out["passed"] is False
        assert "blood_control_crates_parity" in fail_out["failed_axes"]
