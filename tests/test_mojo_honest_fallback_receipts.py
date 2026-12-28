"""Honest 3-tier provenance receipts, fallback telemetry, and zero-NaN C-ABI parity tests.

Covers SW07 / #3366 (`REV81-D3-E4-S09`):
1. Strict honesty invariants on ``KernelExecutionReceipt`` and ``MojoEnvironmentProbe``:
   ``hardware_accelerated=True`` is rejected unless ``engine/active_engine == 'mojo_cabi'``
   and ``native_cdll_verified=True``.
2. Default host (Windows/non-Mojo) probe emits truthful ``tier='python_ref'``,
   ``hardware_accelerated=False``, ``native_cdll_verified=False``, and non-empty
   ``fallback_reason``.
3. ``blood_native`` tier reports ``tier='blood_native'``, ``hardware_accelerated=False``,
   and preserves the ``fallback_reason`` explaining why ``mojo_cabi`` was unavailable.
4. JSONL fallback telemetry written to ``.ops/sovereign/kernel_provenance.jsonl``.
5. Zero-NaN differential parity harness (``run_cabi_differential_parity``) across
   ``fp_mojo_ppr_step_f64``, ``fp_mojo_batch_cosine_f32``, and
   ``fp_mojo_batch_brier_evalue_f64`` against default host, ``blood_native``,
   in-process ``ctypes.CFUNCTYPE`` C-ABI adapter, deliberate divergence, and NaN fault.
6. Read-only ``fractalpus.doctor`` drop-in cell ``sovereign.mojo_provenance``.
"""

from __future__ import annotations

import importlib.util
import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.doctor import run_doctor
from fractalpus.sovereign.mojo_kernel_bridge import (
    DEFAULT_PROVENANCE_LOG_RELPATH,
    SOVEREIGN_KERNEL_ABI_VERSION,
    KernelExecutionReceipt,
    MojoEnvironmentProbe,
    SovereignKernelBridge,
    append_provenance_event,
    resolve_provenance_log_path,
)
from fractalpus.sovereign.mojo_parity_harness import (
    PARITY_KERNELS,
    ParityHarnessReport,
    run_cabi_differential_parity,
)
def _load_in_process_cabi() -> type[Any]:
    helper_path = Path(__file__).resolve().parent / "test_mg12_mojo_sovereign_kernel_abi.py"
    spec = importlib.util.spec_from_file_location("_mg12_cabi_helper", helper_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.InProcessSovereignCABI


InProcessSovereignCABI = _load_in_process_cabi()


def test_receipt_and_probe_reject_forged_hardware_accelerated() -> None:
    """hardware_accelerated=True must fail closed unless mojo_cabi + native_cdll_verified."""
    for engine in ("python_ref", "blood_native", "mojo_cabi"):
        with pytest.raises(ValueError, match="hardware_accelerated=True"):
            KernelExecutionReceipt(
                abi_version=SOVEREIGN_KERNEL_ABI_VERSION,
                operation="ppr_step",
                engine=engine,
                hardware_accelerated=True,
                library_path=None,
                fallback_reason="absent",
                elapsed_ms=0.1,
                input_count=1,
                native_cdll_verified=False,
            )

        with pytest.raises(ValueError, match="hardware_accelerated=True"):
            MojoEnvironmentProbe(
                os_name="nt",
                platform="test",
                mojo_on_path=False,
                pixi_on_path=False,
                candidate_library_paths=(),
                loaded_library_path=None,
                loaded_abi_version=None,
                capabilities_mask=0,
                active_engine=engine,
                fallback_reason="absent",
                native_cdll_verified=False,
                hardware_accelerated=True,
            )

    # Valid verified native receipt succeeds and exposes tier=='mojo_cabi'.
    verified = KernelExecutionReceipt(
        abi_version=SOVEREIGN_KERNEL_ABI_VERSION,
        operation="batch_cosine",
        engine="mojo_cabi",
        hardware_accelerated=True,
        library_path="/opt/libfp_mojo_kernel.so",
        fallback_reason=None,
        elapsed_ms=0.05,
        input_count=4,
        native_cdll_verified=True,
    )
    assert verified.tier == "mojo_cabi"
    assert verified.hardware_accelerated is True
    assert verified.native_cdll_verified is True


def test_default_host_probe_and_telemetry_jsonl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Non-Mojo host must emit truthful python_ref fallback telemetry to JSONL."""
    monkeypatch.delenv("FRACTALPUS_MOJO_LIB", raising=False)
    monkeypatch.delenv("FRACTALPUS_MOJO_TELEMETRY", raising=False)

    log_path = resolve_provenance_log_path(tmp_path)
    assert log_path == tmp_path / DEFAULT_PROVENANCE_LOG_RELPATH
    assert DEFAULT_PROVENANCE_LOG_RELPATH == Path(".ops") / "sovereign" / "kernel_provenance.jsonl"

    bridge = SovereignKernelBridge(
        library_path=tmp_path / "missing_libfp_mojo_kernel.dll",
        telemetry_path=log_path,
    )
    probe = bridge.probe_environment()
    assert probe.tier == "python_ref"
    assert probe.active_engine == "python_ref"
    assert probe.hardware_accelerated is False
    assert probe.native_cdll_verified is False
    assert isinstance(probe.fallback_reason, str) and len(probe.fallback_reason.strip()) > 0

    ppr_res = bridge.ppr_step(2, (0, 1, 1), (1,), (1.0,), (0.5, 0.5), (0.5, 0.5), alpha=0.85)
    cos_res = bridge.batch_cosine((1.0, 0.0), ((1.0, 0.0), (0.0, 1.0)))
    brier_res = bridge.batch_brier_evalue((0.8, 0.2), (1.0, 0.0))

    for receipt in (ppr_res.receipt, cos_res.receipt, brier_res.receipt):
        assert receipt.tier == "python_ref"
        assert receipt.hardware_accelerated is False
        assert receipt.native_cdll_verified is False
        assert receipt.fallback_reason

    lines = log_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 4
    records = [json.loads(line) for line in lines]
    assert records[0]["kind"] == "environment_probe"
    assert records[0]["tier"] == "python_ref"
    assert records[0]["hardware_accelerated"] is False
    assert records[0]["native_cdll_verified"] is False
    assert records[0]["fallback_reason"]

    ops = [rec["operation"] for rec in records[1:]]
    assert ops == ["ppr_step", "batch_cosine", "batch_brier_evalue"]
    for rec in records[1:]:
        assert rec["kind"] == "kernel_receipt"
        assert rec["tier"] == "python_ref"
        assert rec["hardware_accelerated"] is False
        assert rec["native_cdll_verified"] is False
        assert rec["fallback_reason"]

    # Explicit append helper works standalone against repo_root.
    written = append_provenance_event(probe, repo_root=tmp_path)
    assert written == log_path


def test_blood_native_tier_provenance_and_parity(tmp_path: Path) -> None:
    """blood_native runner reports tier='blood_native' and never claims hardware_accelerated."""
    ref = SovereignKernelBridge(library_path=tmp_path / "missing_ref.dll")

    def _blood_runner(op: str, payload: dict[str, Any]) -> Any:
        if op == "ppr_step":
            res = ref.ppr_step(
                payload["num_nodes"],
                payload["row_ptr"],
                payload["col_idx"],
                payload["weights"],
                payload["rank_in"],
                payload["teleport"],
                alpha=payload["alpha"],
            )
            return {"rank_out": res.rank_out, "l1_delta": res.l1_delta}
        if op == "batch_cosine":
            res_c = ref.batch_cosine(payload["query"], payload["corpus"])
            return {"scores": res_c.scores}
        if op == "batch_brier_evalue":
            res_b = ref.batch_brier_evalue(
                payload["probs"], payload["outcomes"], payload["baseline_probs"]
            )
            return {
                "brier_scores": res_b.brier_scores,
                "evalues": res_b.evalues,
                "mean_brier": res_b.mean_brier,
                "log_evalue_sum": res_b.log_evalue_sum,
            }
        raise ValueError(f"unsupported op: {op}")

    blood_bridge = SovereignKernelBridge(
        library_path=tmp_path / "missing_blood.dll",
        blood_runner=_blood_runner,
    )
    report = run_cabi_differential_parity(blood_bridge, reference_bridge=ref)
    assert report.all_passed is True
    assert report.probe.tier == "blood_native"
    assert report.probe.hardware_accelerated is False
    assert report.probe.native_cdll_verified is False
    assert report.probe.fallback_reason

    for item in report.results:
        assert item.candidate_tier == "blood_native"
        assert item.reference_tier == "python_ref"
        assert item.hardware_accelerated is False
        assert item.native_cdll_verified is False
        assert item.fallback_reason
        assert item.nan_or_inf_count == 0
        assert item.passed is True


def test_differential_parity_harness_cabi_and_default_host(tmp_path: Path) -> None:
    """Zero-NaN differential parity passes for default host and in-process C-ABI adapter."""
    assert PARITY_KERNELS == (
        "fp_mojo_ppr_step_f64",
        "fp_mojo_batch_cosine_f32",
        "fp_mojo_batch_brier_evalue_f64",
    )

    log_path = tmp_path / ".ops" / "sovereign" / "kernel_provenance.jsonl"
    default_report = run_cabi_differential_parity(
        SovereignKernelBridge(library_path=tmp_path / "absent.so"),
        telemetry_path=log_path,
    )
    assert isinstance(default_report, ParityHarnessReport)
    assert default_report.all_passed is True
    assert tuple(r.symbol for r in default_report.results) == PARITY_KERNELS
    for item in default_report.results:
        assert item.candidate_tier == "python_ref"
        assert item.hardware_accelerated is False
        assert item.native_cdll_verified is False
        assert item.nan_or_inf_count == 0
        assert item.max_abs_err == 0.0
        assert item.passed is True
    assert log_path.is_file()
    assert len(log_path.read_text(encoding="utf-8").strip().splitlines()) > 1

    cabi = InProcessSovereignCABI()
    cabi_bridge = SovereignKernelBridge(cdll=cabi)
    cabi_report = run_cabi_differential_parity(cabi_bridge)
    assert cabi_report.all_passed is True
    assert cabi_report.probe.tier == "mojo_cabi"
    assert cabi_report.probe.hardware_accelerated is False
    assert cabi_report.probe.native_cdll_verified is False
    assert cabi_report.probe.fallback_reason == "injected_test_double_not_native_cdll"
    for item in cabi_report.results:
        assert item.candidate_tier == "mojo_cabi"
        assert item.reference_tier == "python_ref"
        assert item.hardware_accelerated is False
        assert item.native_cdll_verified is False
        assert item.nan_or_inf_count == 0
        assert item.passed is True
    assert cabi.call_counts["fp_mojo_ppr_step_f64"] > 0
    assert cabi.call_counts["fp_mojo_batch_cosine_f32"] > 0
    assert cabi.call_counts["fp_mojo_batch_brier_evalue_f64"] > 0


def test_differential_parity_catches_divergence_and_nan(tmp_path: Path) -> None:
    """Parity harness fails closed on numerical divergence and NaN outputs."""
    ref = SovereignKernelBridge(library_path=tmp_path / "missing_ref.so")

    class _DivergentCABI(InProcessSovereignCABI):
        def _cb_batch_cosine(
            self,
            query: Any,
            dim: int,
            corpus: Any,
            num_vecs: int,
            out_scores: Any,
            out_len: int,
            out_err: Any,
            out_err_len: int,
        ) -> int:
            rc = super()._cb_batch_cosine(
                query, dim, corpus, num_vecs, out_scores, out_len, out_err, out_err_len
            )
            if rc == 0 and num_vecs > 0:
                out_scores[0] = out_scores[0] + 0.25
            return rc

        def _cb_ppr_step(
            self,
            num_nodes: int,
            row_ptr: Any,
            row_ptr_len: int,
            col_idx: Any,
            col_idx_len: int,
            weights: Any,
            weights_len: int,
            rank_in: Any,
            rank_in_len: int,
            teleport: Any,
            teleport_len: int,
            alpha: float,
            rank_out: Any,
            rank_out_len: int,
            out_l1_delta: Any,
            out_l1_len: int,
            out_err: Any,
            out_err_len: int,
        ) -> int:
            rc = super()._cb_ppr_step(
                num_nodes,
                row_ptr,
                row_ptr_len,
                col_idx,
                col_idx_len,
                weights,
                weights_len,
                rank_in,
                rank_in_len,
                teleport,
                teleport_len,
                alpha,
                rank_out,
                rank_out_len,
                out_l1_delta,
                out_l1_len,
                out_err,
                out_err_len,
            )
            if rc == 0 and num_nodes > 0:
                rank_out[0] = math.nan
            return rc

    div_bridge = SovereignKernelBridge(cdll=_DivergentCABI())
    report = run_cabi_differential_parity(div_bridge, reference_bridge=ref)
    assert report.all_passed is False
    by_sym = {r.symbol: r for r in report.results}
    assert by_sym["fp_mojo_ppr_step_f64"].passed is False
    assert by_sym["fp_mojo_ppr_step_f64"].nan_or_inf_count > 0
    assert by_sym["fp_mojo_batch_cosine_f32"].passed is False
    assert by_sym["fp_mojo_batch_cosine_f32"].max_abs_err >= 0.25
    assert by_sym["fp_mojo_batch_brier_evalue_f64"].passed is True


def test_doctor_mojo_provenance_cell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Doctor cell reports honest python_ref fallback without mutating disk."""
    monkeypatch.delenv("FRACTALPUS_MOJO_LIB", raising=False)
    report = run_doctor(repo_root=tmp_path, check="sovereign.mojo_provenance")
    assert report["exit_code"] == 0
    assert len(report["checks"]) == 1
    check = report["checks"][0]
    assert check["id"] == "sovereign.mojo_provenance"
    assert check["status"] == "ok"
    ev = check["evidence"]
    assert ev["tier"] == "python_ref"
    assert ev["active_engine"] == "python_ref"
    assert ev["hardware_accelerated"] is False
    assert ev["native_cdll_verified"] is False
    assert isinstance(ev["fallback_reason"], str) and ev["fallback_reason"].strip()
    assert not (tmp_path / DEFAULT_PROVENANCE_LOG_RELPATH).exists()
