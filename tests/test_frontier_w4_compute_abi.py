"""Hostile red-team differential parity & benchmark-gating tests for SovereignKernelABI (#4071)."""

from __future__ import annotations

import json
import math
import subprocess
import sys
import time
from typing import Any

import pytest

from fractalpus.frontier.compute_kernel_abi import (
    ABI_VERSION,
    SYMBOL_MANIFEST,
    ScalarReferenceBackend,
    SovereignKernelABI,
    verify_symbols,
)


def test_differential_parity_all_four_kernels_and_dangling_ppr() -> None:
    abi = SovereignKernelABI()
    parity = abi.check_parity()
    assert parity["ok"] is True
    assert parity["max_abs_err"] <= 1e-9
    for kernel_name in SYMBOL_MANIFEST:
        assert parity["per_kernel_max_abs_err"][kernel_name] <= 1e-9

    # Dangling-node PPR must preserve probability mass = 1.0
    adj = [
        [0.0, 2.0, 0.0],
        [0.0, 0.0, 0.0],  # dangling node
        [1.0, 1.0, 0.0],
    ]
    ranks = abi.ppr_step_f64(adj, alpha=0.85, iterations=12)
    assert len(ranks) == 3
    assert math.isclose(sum(ranks), 1.0, rel_tol=0.0, abs_tol=1e-9)
    assert all(r > 0.0 for r in ranks)


def test_hostile_edge_cases_and_nan_inf_rejection() -> None:
    abi = SovereignKernelABI()

    # Empty graph & zero-norm vectors & extreme probabilities & empty scan
    assert abi.ppr_step_f64([]) == []
    assert abi.batch_cosine_f64([0.0, 0.0, 0.0], [[1.0, 2.0, 3.0]]) == [0.0]
    assert abi.batch_cosine_f64([1.0, 2.0], [[0.0, 0.0], [1.0, 2.0]]) == pytest.approx([0.0, 1.0], abs=1e-12)
    assert abi.batch_cosine_f64([1.0, 2.0], []) == []

    brier_extreme = abi.brier_evalue_f64([0.0, 1.0], [0, 1])
    assert math.isfinite(brier_extreme["brier_score"])
    assert math.isfinite(brier_extreme["e_value"])
    assert math.isfinite(brier_extreme["log_wealth"])
    assert brier_extreme["brier_score"] == 0.0

    assert abi.brier_evalue_f64([], [])["count"] == 0
    assert abi.fast_pattern_scan_u8(b"", [b"abc"]) == []
    assert abi.fast_pattern_scan_u8(b"abcdef", []) == []
    assert abi.fast_pattern_scan_u8(b"abcdef", [b""]) == []

    # NaN / Inf rejection across numerical kernels
    with pytest.raises(ValueError):
        abi.ppr_step_f64([[float("nan")]])
    with pytest.raises(ValueError):
        abi.ppr_step_f64([[float("inf")]])
    with pytest.raises(ValueError):
        abi.batch_cosine_f64([float("nan"), 1.0], [[1.0, 1.0]])
    with pytest.raises(ValueError):
        abi.batch_cosine_f64([1.0, 1.0], [[1.0, float("inf")]])
    with pytest.raises(ValueError):
        abi.batch_cosine_f64([1.0, 1.0], [[1.0]])  # dimension mismatch
    with pytest.raises(ValueError):
        abi.brier_evalue_f64([float("nan")], [1])
    with pytest.raises(ValueError):
        abi.brier_evalue_f64([1.5], [1])
    with pytest.raises(ValueError):
        abi.brier_evalue_f64([0.5], [2])


def test_benchmark_gate_rejects_slow_and_inaccurate_candidates() -> None:
    abi = SovereignKernelABI()

    class SlowCandidate(ScalarReferenceBackend):
        backend_kind = "slow_test_candidate"

        def ppr_step_f64(self, *args: Any, **kwargs: Any) -> list[float]:
            time.sleep(0.005)
            return super().ppr_step_f64(*args, **kwargs)

    class InaccurateCandidate(ScalarReferenceBackend):
        backend_kind = "inaccurate_test_candidate"

        def batch_cosine_f64(self, query: Any, candidates: Any) -> list[float]:
            return [v + 0.05 for v in super().batch_cosine_f64(query, candidates)]

    class NanCandidate(ScalarReferenceBackend):
        backend_kind = "nan_test_candidate"

        def ppr_step_f64(self, *args: Any, **kwargs: Any) -> list[float]:
            res = super().ppr_step_f64(*args, **kwargs)
            return [float("nan") for _ in res]

    slow_receipt = abi.benchmark_and_gate(candidate=SlowCandidate(), iterations=1)
    assert slow_receipt.promoted is False
    assert slow_receipt.selected_backend == "stdlib_scalar"
    assert any("latency_regression" in r for r in slow_receipt.rejection_reasons)

    inacc_receipt = abi.benchmark_and_gate(candidate=InaccurateCandidate(), iterations=1)
    assert inacc_receipt.promoted is False
    assert inacc_receipt.selected_backend == "stdlib_scalar"
    assert inacc_receipt.max_abs_err > 1e-9
    assert any("parity_violation" in r for r in inacc_receipt.rejection_reasons)

    nan_receipt = abi.benchmark_and_gate(candidate=NanCandidate(), iterations=1)
    assert nan_receipt.promoted is False
    assert nan_receipt.selected_backend == "stdlib_scalar"
    assert any("parity_violation" in r for r in nan_receipt.rejection_reasons)


def test_symbol_verification_fails_closed_and_honest_provenance() -> None:
    # Missing library path
    missing = verify_symbols("/nonexistent/path/libsovereign_missing.so")
    assert missing.verified is False
    assert missing.abi_version == ABI_VERSION
    assert set(SYMBOL_MANIFEST.keys()).issubset(set(missing.missing_symbols))

    # Partial symbol object (missing 2 required symbols)
    class PartialLib:
        abi_version = ABI_VERSION

        def ppr_step_f64(self) -> None:
            return None

        def batch_cosine_f64(self) -> None:
            return None

    partial = verify_symbols(PartialLib())
    assert partial.verified is False
    assert "brier_evalue_f64" in partial.missing_symbols
    assert "fast_pattern_scan_u8" in partial.missing_symbols

    # ABI version mismatch fails closed even if all 4 symbols exist
    class WrongAbiLib(ScalarReferenceBackend):
        abi_version = "0.0.1"

    wrong_abi = verify_symbols(WrongAbiLib())
    assert wrong_abi.verified is False
    assert len(wrong_abi.mismatched_symbols) >= 1

    # Honest provenance: never claim native_c_abi when probing a nonexistent path
    abi = SovereignKernelABI(lib_path="/nonexistent/libfractalpus_kernels.so")
    assert abi.probe_receipt.backend in ("numpy_simd", "stdlib_scalar")
    assert abi.probe_receipt.backend != "native_c_abi"


def test_cli_verify_and_long_inline_input_json() -> None:
    # Build >300-char inline JSON payload to verify Cross-OS ENAMETOOLONG/OSError guard
    long_haystack = ("marker_001_padding_" * 20) + "beta_token"
    payload = {
        "scan": {
            "haystack": long_haystack,
            "patterns": ["marker_001", "beta_token"],
        }
    }
    raw_json = json.dumps(payload)
    assert len(raw_json) > 300

    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.cli",
            "frontier-compute-abi",
            "verify",
            "--input-json",
            raw_json,
            "--json",
            "--fail-on-violation",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"CLI failed: stdout={proc.stdout} stderr={proc.stderr}"
    parsed = json.loads(proc.stdout)
    assert parsed["ok"] is True
    assert parsed["abi_version"] == ABI_VERSION
    assert parsed["violations"] == []
