"""Honest 3-tier provenance receipts and fallback telemetry tests.

Covers SW07 / #3366 (`REV81-D3-E4-S09`):
1. Strict honesty invariants on ``KernelExecutionReceipt`` and ``MojoEnvironmentProbe``:
   ``hardware_accelerated=True`` is rejected unless ``engine/active_engine == 'mojo_cabi'``
   and ``native_cdll_verified=True``.
2. Default host (Windows/non-Mojo) probe emits truthful ``tier='python_ref'``,
   ``hardware_accelerated=False``, ``native_cdll_verified=False``, and non-empty
   ``fallback_reason``.
3. JSONL fallback telemetry written to ``.ops/sovereign/kernel_provenance.jsonl``.
4. Read-only ``fractalpus.doctor`` drop-in cell ``sovereign.mojo_provenance``.
"""

from __future__ import annotations

import json
from pathlib import Path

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
