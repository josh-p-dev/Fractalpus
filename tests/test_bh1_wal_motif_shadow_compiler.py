"""Behavioral tests for SmartScripts v2.1 WAL motif compiler with shadow-verify receipt."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.smartscripts._primitives import CompilationGateError
from fractalpus.smartscripts.compiler import SmartScriptStep
from fractalpus.smartscripts.compiler import (
    compile_wal_motif_with_shadow_receipt as compiler_compile_wal_motif,
)
from fractalpus.smartscripts.wal_motif_shadow_compiler import (
    WalMotifShadowReceipt,
    compile_wal_motif_with_shadow_receipt,
)


def _sample_steps() -> list[SmartScriptStep]:
    return [
        SmartScriptStep(
            step_index=0,
            step_kind="shell",
            modality="cli",
            action="run_check",
            params={"argv": ["python", "-m", "pytest", "-q"]},
        ),
        SmartScriptStep(
            step_index=1,
            step_kind="verify",
            modality="cli",
            action="verify_output",
            params={"expected": "ok"},
        ),
    ]


def test_matching_shadow_replay_produces_deterministic_receipt() -> None:
    steps = _sample_steps()
    r1 = compile_wal_motif_with_shadow_receipt(
        steps,
        motif_id="wal-sync-check",
        shadow_replay=lambda normalized: normalized,
    )
    r2 = compile_wal_motif_with_shadow_receipt(
        steps,
        motif_id="wal-sync-check",
        shadow_replay=lambda normalized: normalized,
    )

    assert isinstance(r1, WalMotifShadowReceipt)
    assert r1.shadow_verified is True
    assert r1.safety_verified is True
    assert r1.step_count == 2
    assert r1.compiled_digest == r1.shadow_digest
    assert r1.compiled_digest == r2.compiled_digest
    assert r1.receipt_digest == r2.receipt_digest


def test_divergent_shadow_replay_fails_closed() -> None:
    steps = _sample_steps()
    with pytest.raises(CompilationGateError, match="Shadow replay divergence"):
        compile_wal_motif_with_shadow_receipt(
            steps,
            motif_id="wal-diverge",
            shadow_replay=lambda _normalized: [{"step_index": 0, "action": "tampered"}],
        )


def test_unsafe_step_fails_closed() -> None:
    unsafe_step = SmartScriptStep(
        step_index=0,
        step_kind="shell",
        modality="cli",
        action="eval(user_input)",
        params={"shell": True},
    )
    with pytest.raises(CompilationGateError, match="safety validation failed"):
        compile_wal_motif_with_shadow_receipt([unsafe_step], motif_id="wal-unsafe")


def test_atomic_receipt_json_persistence(tmp_path: Path) -> None:
    receipt_file = tmp_path / "receipts" / "wal_motif_receipt.json"
    receipt = compile_wal_motif_with_shadow_receipt(
        _sample_steps(),
        motif_id="wal-persist",
        shadow_replay=lambda normalized: normalized,
        receipt_path=receipt_file,
    )

    assert receipt_file.is_file()
    persisted = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert persisted == receipt.to_dict()
    assert persisted["motif_id"] == "wal-persist"
    assert persisted["shadow_verified"] is True
    assert persisted["safety_verified"] is True


def test_compiler_module_delegation_wiring(tmp_path: Path) -> None:
    receipt_file = tmp_path / "wired_receipt.json"
    receipt = compiler_compile_wal_motif(
        _sample_steps(),
        motif_id="wal-wired",
        shadow_replay=lambda normalized: normalized,
        receipt_path=receipt_file,
    )

    assert isinstance(receipt, WalMotifShadowReceipt)
    assert receipt.motif_id == "wal-wired"
    assert receipt_file.is_file()
    assert json.loads(receipt_file.read_text(encoding="utf-8"))["receipt_digest"] == receipt.receipt_digest
