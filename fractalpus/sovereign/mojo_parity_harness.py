# wiring-exempt: reason=SW07 #3366 parity harness companion to mojo_kernel_bridge.py; consumed by tests/test_mojo_honest_fallback_receipts.py and post-merge D3-E4 wiring expiry=2027-03-31
"""Zero-NaN C-ABI differential parity harness for ``SovereignKernelABI v1``.

Verifies numerical parity and honesty-ladder provenance across the three
priority numerical kernels:
  - ``fp_mojo_ppr_step_f64``
  - ``fp_mojo_batch_cosine_f32``
  - ``fp_mojo_batch_brier_evalue_f64``

Pure Python 3.10+ stdlib only. Extends the canonical
``fractalpus.sovereign.mojo_kernel_bridge`` without duplicating kernel math.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import math
from pathlib import Path
from typing import Any

from fractalpus.sovereign.mojo_kernel_bridge import (
    EngineKind,
    MojoEnvironmentProbe,
    SovereignKernelBridge,
    append_provenance_event,
)

PARITY_KERNELS: tuple[str, ...] = (
    "fp_mojo_ppr_step_f64",
    "fp_mojo_batch_cosine_f32",
    "fp_mojo_batch_brier_evalue_f64",
)


@dataclass(frozen=True)
class KernelParityResult:
    """Differential parity verdict for a single ``SovereignKernelABI v1`` kernel."""

    symbol: str
    operation: str
    reference_tier: EngineKind
    candidate_tier: EngineKind
    hardware_accelerated: bool
    native_cdll_verified: bool
    fallback_reason: str | None
    cases_checked: int
    max_abs_err: float
    nan_or_inf_count: int
    passed: bool
    mismatches: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "operation": self.operation,
            "reference_tier": self.reference_tier,
            "candidate_tier": self.candidate_tier,
            "hardware_accelerated": self.hardware_accelerated,
            "native_cdll_verified": self.native_cdll_verified,
            "fallback_reason": self.fallback_reason,
            "cases_checked": self.cases_checked,
            "max_abs_err": self.max_abs_err,
            "nan_or_inf_count": self.nan_or_inf_count,
            "passed": self.passed,
            "mismatches": list(self.mismatches),
        }


@dataclass(frozen=True)
class ParityHarnessReport:
    """Aggregate report from ``run_cabi_differential_parity``."""

    all_passed: bool
    results: tuple[KernelParityResult, ...]
    probe: MojoEnvironmentProbe
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "all_passed": self.all_passed,
            "timestamp_utc": self.timestamp_utc,
            "probe": self.probe.to_dict(),
            "results": [item.to_dict() for item in self.results],
        }


def _check_sequence_parity(
    label: str,
    ref_vals: tuple[float, ...],
    cand_vals: tuple[float, ...],
    atol: float,
    mismatches: list[str],
) -> tuple[float, int]:
    """Compare two float sequences, tracking max abs error and non-finite count."""
    max_err = 0.0
    bad_finite = 0
    if len(ref_vals) != len(cand_vals):
        mismatches.append(f"{label}: length mismatch ref={len(ref_vals)} cand={len(cand_vals)}")
        return max_err, bad_finite
    for idx, (r_val, c_val) in enumerate(zip(ref_vals, cand_vals)):
        if not math.isfinite(r_val) or not math.isfinite(c_val):
            bad_finite += 1
            mismatches.append(f"{label}[{idx}]: non-finite ref={r_val!r} cand={c_val!r}")
            continue
        err = abs(r_val - c_val)
        if err > max_err:
            max_err = err
        if err > atol:
            mismatches.append(
                f"{label}[{idx}]: abs_err={err:.3e} > atol={atol:.3e} (ref={r_val!r}, cand={c_val!r})"
            )
    return max_err, bad_finite


def _check_scalar_parity(
    label: str,
    ref_val: float,
    cand_val: float,
    atol: float,
    mismatches: list[str],
) -> tuple[float, int]:
    if not math.isfinite(ref_val) or not math.isfinite(cand_val):
        mismatches.append(f"{label}: non-finite ref={ref_val!r} cand={cand_val!r}")
        return 0.0, 1
    err = abs(ref_val - cand_val)
    if err > atol:
        mismatches.append(
            f"{label}: abs_err={err:.3e} > atol={atol:.3e} (ref={ref_val!r}, cand={cand_val!r})"
        )
    return err, 0


def _make_python_ref_bridge() -> SovereignKernelBridge:
    """Create a guaranteed pure-Python reference bridge ignoring any host shared library."""
    return SovereignKernelBridge(library_path=Path("__nonexistent_fp_mojo_ref__.so"))


def _check_ppr_step_parity(
    ref_bridge: SovereignKernelBridge,
    cand_bridge: SovereignKernelBridge,
    atol_f64: float,
    telemetry_path: Path | None,
) -> KernelParityResult:
    cases: tuple[tuple[str, dict[str, Any]], ...] = (
        (
            "empty_graph",
            {
                "num_nodes": 0,
                "row_ptr": (0,),
                "col_idx": (),
                "weights": (),
                "rank_in": (),
                "teleport": (),
                "alpha": 0.85,
            },
        ),
        (
            "single_dangling",
            {
                "num_nodes": 1,
                "row_ptr": (0, 0),
                "col_idx": (),
                "weights": (),
                "rank_in": (1.0,),
                "teleport": (1.0,),
                "alpha": 0.85,
            },
        ),
        (
            "three_node_dangling",
            {
                "num_nodes": 3,
                "row_ptr": (0, 2, 3, 3),
                "col_idx": (1, 2, 2),
                "weights": (0.5, 0.5, 1.0),
                "rank_in": (0.5, 0.3, 0.2),
                "teleport": (0.7, 0.2, 0.1),
                "alpha": 0.85,
            },
        ),
        (
            "four_node_cycle_alpha_half",
            {
                "num_nodes": 4,
                "row_ptr": (0, 1, 2, 3, 4),
                "col_idx": (1, 2, 3, 0),
                "weights": (1.0, 1.0, 1.0, 1.0),
                "rank_in": (0.25, 0.25, 0.25, 0.25),
                "teleport": (0.4, 0.3, 0.2, 0.1),
                "alpha": 0.5,
            },
        ),
        (
            "alpha_zero_teleport_only",
            {
                "num_nodes": 2,
                "row_ptr": (0, 1, 2),
                "col_idx": (1, 0),
                "weights": (1.0, 1.0),
                "rank_in": (0.9, 0.1),
                "teleport": (0.2, 0.8),
                "alpha": 0.0,
            },
        ),
        (
            "alpha_one_pure_walk",
            {
                "num_nodes": 3,
                "row_ptr": (0, 1, 2, 3),
                "col_idx": (1, 2, 0),
                "weights": (1.0, 1.0, 1.0),
                "rank_in": (1.0, 0.0, 0.0),
                "teleport": (1.0 / 3.0, 1.0 / 3.0, 1.0 / 3.0),
                "alpha": 1.0,
            },
        ),
    )
    mismatches: list[str] = []
    max_err = 0.0
    bad_finite = 0
    last_ref_tier: EngineKind = "python_ref"
    last_receipt = None

    for name, kwargs in cases:
        ref_res = ref_bridge.ppr_step(**kwargs)
        cand_res = cand_bridge.ppr_step(**kwargs)
        last_ref_tier = ref_res.receipt.tier
        last_receipt = cand_res.receipt
        if telemetry_path is not None:
            append_provenance_event(cand_res.receipt, telemetry_path=telemetry_path)
        e_vec, f_vec = _check_sequence_parity(
            f"{name}.rank_out", ref_res.rank_out, cand_res.rank_out, atol_f64, mismatches
        )
        e_l1, f_l1 = _check_scalar_parity(
            f"{name}.l1_delta", ref_res.l1_delta, cand_res.l1_delta, atol_f64, mismatches
        )
        max_err = max(max_err, e_vec, e_l1)
        bad_finite += f_vec + f_l1

    assert last_receipt is not None
    return KernelParityResult(
        symbol="fp_mojo_ppr_step_f64",
        operation="ppr_step",
        reference_tier=last_ref_tier,
        candidate_tier=last_receipt.tier,
        hardware_accelerated=last_receipt.hardware_accelerated,
        native_cdll_verified=last_receipt.native_cdll_verified,
        fallback_reason=last_receipt.fallback_reason,
        cases_checked=len(cases),
        max_abs_err=max_err,
        nan_or_inf_count=bad_finite,
        passed=(not mismatches and bad_finite == 0),
        mismatches=tuple(mismatches),
    )


def _check_batch_cosine_parity(
    ref_bridge: SovereignKernelBridge,
    cand_bridge: SovereignKernelBridge,
    atol_f32: float,
    telemetry_path: Path | None,
) -> KernelParityResult:
    cases: tuple[tuple[str, tuple[float, ...], Any], ...] = (
        ("empty_corpus", (1.0, 2.0), ()),
        ("zero_query", (0.0, 0.0, 0.0), ((1.0, 2.0, 3.0), (0.0, 0.0, 0.0))),
        (
            "unit_and_zero_rows",
            (1.0, 0.0, 0.0),
            ((0.0, 1.0, 0.0), (3.0, 0.0, 0.0), (-2.0, 0.0, 0.0), (0.0, 0.0, 0.0)),
        ),
        (
            "flat_corpus",
            (0.25, -0.5, 0.75, 1.0),
            (0.25, -0.5, 0.75, 1.0, -0.25, 0.5, -0.75, -1.0, 1.0, 1.0, 0.0, 0.0),
        ),
        (
            "small_and_large_scale",
            (1e-4, -2e-4, 3e-4),
            ((1e4, -2e4, 3e4), (1e-4, 2e-4, 3e-4)),
        ),
    )
    mismatches: list[str] = []
    max_err = 0.0
    bad_finite = 0
    last_ref_tier: EngineKind = "python_ref"
    last_receipt = None

    for name, query, corpus in cases:
        ref_res = ref_bridge.batch_cosine(query, corpus)
        cand_res = cand_bridge.batch_cosine(query, corpus)
        last_ref_tier = ref_res.receipt.tier
        last_receipt = cand_res.receipt
        if telemetry_path is not None:
            append_provenance_event(cand_res.receipt, telemetry_path=telemetry_path)
        e_vec, f_vec = _check_sequence_parity(
            f"{name}.scores", ref_res.scores, cand_res.scores, atol_f32, mismatches
        )
        max_err = max(max_err, e_vec)
        bad_finite += f_vec

    assert last_receipt is not None
    return KernelParityResult(
        symbol="fp_mojo_batch_cosine_f32",
        operation="batch_cosine",
        reference_tier=last_ref_tier,
        candidate_tier=last_receipt.tier,
        hardware_accelerated=last_receipt.hardware_accelerated,
        native_cdll_verified=last_receipt.native_cdll_verified,
        fallback_reason=last_receipt.fallback_reason,
        cases_checked=len(cases),
        max_abs_err=max_err,
        nan_or_inf_count=bad_finite,
        passed=(not mismatches and bad_finite == 0),
        mismatches=tuple(mismatches),
    )


def _check_batch_brier_parity(
    ref_bridge: SovereignKernelBridge,
    cand_bridge: SovereignKernelBridge,
    atol_f64: float,
    telemetry_path: Path | None,
) -> KernelParityResult:
    cases: tuple[tuple[str, dict[str, Any]], ...] = (
        ("empty_batch", {"probs": (), "outcomes": (), "baseline_probs": None}),
        (
            "default_baseline",
            {"probs": (0.1, 0.5, 0.9), "outcomes": (0.0, 1.0, 1.0), "baseline_probs": None},
        ),
        (
            "extreme_prob_clamping",
            {"probs": (0.0, 1.0, -0.5, 1.5), "outcomes": (1.0, 0.0, 0.0, 1.0), "baseline_probs": (0.0, 1.0, 0.2, 0.8)},
        ),
        (
            "mixed_custom_baseline",
            {"probs": (0.2, 0.35, 0.65, 0.88), "outcomes": (0.0, 1.0, 0.0, 1.0), "baseline_probs": (0.5, 0.4, 0.3, 0.6)},
        ),
    )
    mismatches: list[str] = []
    max_err = 0.0
    bad_finite = 0
    last_ref_tier: EngineKind = "python_ref"
    last_receipt = None

    for name, kwargs in cases:
        ref_res = ref_bridge.batch_brier_evalue(**kwargs)
        cand_res = cand_bridge.batch_brier_evalue(**kwargs)
        last_ref_tier = ref_res.receipt.tier
        last_receipt = cand_res.receipt
        if telemetry_path is not None:
            append_provenance_event(cand_res.receipt, telemetry_path=telemetry_path)
        e_b, f_b = _check_sequence_parity(
            f"{name}.brier_scores", ref_res.brier_scores, cand_res.brier_scores, atol_f64, mismatches
        )
        e_e, f_e = _check_sequence_parity(
            f"{name}.evalues", ref_res.evalues, cand_res.evalues, atol_f64, mismatches
        )
        e_m, f_m = _check_scalar_parity(
            f"{name}.mean_brier", ref_res.mean_brier, cand_res.mean_brier, atol_f64, mismatches
        )
        e_l, f_l = _check_scalar_parity(
            f"{name}.log_evalue_sum", ref_res.log_evalue_sum, cand_res.log_evalue_sum, atol_f64, mismatches
        )
        max_err = max(max_err, e_b, e_e, e_m, e_l)
        bad_finite += f_b + f_e + f_m + f_l

    assert last_receipt is not None
    return KernelParityResult(
        symbol="fp_mojo_batch_brier_evalue_f64",
        operation="batch_brier_evalue",
        reference_tier=last_ref_tier,
        candidate_tier=last_receipt.tier,
        hardware_accelerated=last_receipt.hardware_accelerated,
        native_cdll_verified=last_receipt.native_cdll_verified,
        fallback_reason=last_receipt.fallback_reason,
        cases_checked=len(cases),
        max_abs_err=max_err,
        nan_or_inf_count=bad_finite,
        passed=(not mismatches and bad_finite == 0),
        mismatches=tuple(mismatches),
    )


def run_cabi_differential_parity(
    candidate_bridge: SovereignKernelBridge | None = None,
    *,
    reference_bridge: SovereignKernelBridge | None = None,
    atol_f64: float = 1e-12,
    atol_f32: float = 1e-6,
    telemetry_path: str | Path | None = None,
) -> ParityHarnessReport:
    """Run zero-NaN differential parity across the 3 priority numerical kernels."""
    cand = candidate_bridge if candidate_bridge is not None else SovereignKernelBridge()
    ref = reference_bridge if reference_bridge is not None else _make_python_ref_bridge()
    log_path = Path(telemetry_path) if telemetry_path is not None else None

    probe = cand.probe_environment(emit_telemetry=False)
    if log_path is not None:
        append_provenance_event(probe, telemetry_path=log_path)

    results = (
        _check_ppr_step_parity(ref, cand, atol_f64, log_path),
        _check_batch_cosine_parity(ref, cand, atol_f32, log_path),
        _check_batch_brier_parity(ref, cand, atol_f64, log_path),
    )
    return ParityHarnessReport(
        all_passed=all(item.passed for item in results),
        results=results,
        probe=probe,
        timestamp_utc=datetime.now(timezone.utc).isoformat(),
    )


__all__ = [
    "KernelParityResult",
    "PARITY_KERNELS",
    "ParityHarnessReport",
    "run_cabi_differential_parity",
]
