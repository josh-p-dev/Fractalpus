"""SING-33A (#9882) Strangler-Fig regression & behavioral tests for oracle_gate."""
from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.native_cutover import oracle_gate
from fractalpus.native_cutover.oracle_cells import (
    autopilot_adapter,
    common,
    compiler,
    hooks_adapter,
    parity_s0,
    receipts,
    status_adapter,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
ORACLE_GATE_PATH = REPO_ROOT / "fractalpus" / "native_cutover" / "oracle_gate.py"
ORACLE_CELLS_DIR = REPO_ROOT / "fractalpus" / "native_cutover" / "oracle_cells"

CELL_MODULES = (
    "fractalpus.native_cutover.oracle_cells",
    "fractalpus.native_cutover.oracle_cells.common",
    "fractalpus.native_cutover.oracle_cells.parity_s0",
    "fractalpus.native_cutover.oracle_cells.compiler",
    "fractalpus.native_cutover.oracle_cells.hooks_adapter",
    "fractalpus.native_cutover.oracle_cells.status_adapter",
    "fractalpus.native_cutover.oracle_cells.autopilot_adapter",
    "fractalpus.native_cutover.oracle_cells.receipts",
    "fractalpus.native_cutover.oracle_gate",
)


def test_oracle_gate_loc_under_ceiling() -> None:
    line_count = len(ORACLE_GATE_PATH.read_text(encoding="utf-8").splitlines())
    assert line_count <= 950, f"oracle_gate.py is {line_count} LOC (ceiling 950)"


def test_oracle_gate_reexport_parity() -> None:
    expected_public = (
        "DEFAULT_E_VALUE_THRESHOLD",
        "HOOKS_BUCKET_A_VECTOR_COUNT",
        "NATIVE_TARGETS",
        "SCHEMA_VERSION",
        "BloodAutopilotParetoAdapter",
        "BloodBusCommsParetoAdapter",
        "BloodHooksParetoAdapter",
        "BloodStatusParetoAdapter",
        "CutoverGateSummary",
        "OracleCutoverGate",
        "ParityDiffReceipt",
        "TargetGateReport",
        "compile_native_target",
        "discover_blood_compiler",
        "discover_cutover_oracle_s0_binary",
        "evaluate_shadow_parity_s0",
        "inspect_autopilot_formal_proofs",
    )
    assert set(expected_public).issubset(set(oracle_gate.__all__))
    for name in oracle_gate.__all__:
        assert hasattr(oracle_gate, name), f"Missing __all__ export: {name}"

    assert oracle_gate.BloodHooksParetoAdapter is hooks_adapter.BloodHooksParetoAdapter
    assert oracle_gate.BloodBusCommsParetoAdapter is status_adapter.BloodBusCommsParetoAdapter
    assert oracle_gate.BloodStatusParetoAdapter is status_adapter.BloodStatusParetoAdapter
    assert oracle_gate.BloodAutopilotParetoAdapter is autopilot_adapter.BloodAutopilotParetoAdapter
    assert oracle_gate.inspect_autopilot_formal_proofs is autopilot_adapter.inspect_autopilot_formal_proofs
    assert oracle_gate.ParityDiffReceipt is parity_s0.ParityDiffReceipt
    assert oracle_gate.evaluate_shadow_parity_s0 is parity_s0.evaluate_shadow_parity_s0
    assert oracle_gate.discover_blood_compiler is compiler.discover_blood_compiler
    assert oracle_gate.compile_native_target is compiler.compile_native_target
    assert oracle_gate.TargetGateReport is receipts.TargetGateReport
    assert oracle_gate.CutoverGateSummary is receipts.CutoverGateSummary
    assert oracle_gate.GateThresholds is common.GateThresholds
    assert oracle_gate.ParityVector is common.ParityVector
    assert oracle_gate.NormalizedOutcome is common.NormalizedOutcome


def test_oracle_cells_no_back_imports_to_oracle_gate() -> None:
    cell_files = sorted(ORACLE_CELLS_DIR.glob("*.py"))
    assert len(cell_files) >= 7
    for cell_file in cell_files:
        tree = ast.parse(cell_file.read_text(encoding="utf-8"), filename=str(cell_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.endswith("oracle_gate"), (
                        f"{cell_file.name} imports {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.endswith("oracle_gate"), (
                    f"{cell_file.name} imports from {mod}"
                )


@pytest.mark.parametrize("module_name", CELL_MODULES)
def test_fresh_subprocess_import_zero_cycles(module_name: str) -> None:
    proc = subprocess.run(
        [sys.executable, "-B", "-c", f"import {module_name}"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"Import failed for {module_name}:\n{proc.stderr}"


def test_parity_s0_python_fallback_behavior(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_CUTOVER_ORACLE_S0_BIN", "disabled")
    match_pairs = [
        {
            "vector_id": "v1",
            "baseline_exit_code": 0,
            "baseline_verdict": "allow",
            "baseline_ok": True,
            "candidate_exit_code": 0,
            "candidate_verdict": "allow",
            "candidate_ok": True,
        }
    ]
    r_ok = oracle_gate.evaluate_shadow_parity_s0("hooks", match_pairs)
    assert r_ok.exact_match is True
    assert r_ok.fallback_triggered is False
    assert r_ok.engine == "python_fallback"
    assert len(r_ok.receipt_sha256) == 64

    drift_pairs = [
        {
            "vector_id": "v_bad",
            "baseline_exit_code": 0,
            "baseline_verdict": "deny",
            "baseline_ok": True,
            "candidate_exit_code": 0,
            "candidate_verdict": "allow",
            "candidate_ok": True,
        }
    ]
    r_drift = oracle_gate.evaluate_shadow_parity_s0("hooks", drift_pairs)
    assert r_drift.exact_match is False
    assert r_drift.fallback_triggered is True
    assert r_drift.mismatched_vector_ids == ("v_bad",)

    r_empty = oracle_gate.evaluate_shadow_parity_s0("hooks", [])
    assert r_empty.fallback_triggered is True
    assert r_empty.tripwire_reason == "empty_parity_set"


def test_hooks_adapter_vectors_and_normalization(tmp_path: Path) -> None:
    adapter = oracle_gate.BloodHooksParetoAdapter()
    vectors = adapter.load_vectors(REPO_ROOT)
    assert len(vectors) == oracle_gate.HOOKS_BUCKET_A_VECTOR_COUNT

    deny_vec = next(v for v in vectors if v.expected_decision == "deny")
    out_deny = adapter.normalize(
        0, json.dumps({"decision": "block"}).encode("utf-8"), b"", deny_vec, tmp_path
    )
    assert out_deny.ok is True
    assert out_deny.verdict == "deny"

    out_bad = adapter.normalize(0, b"not-json", b"", deny_vec, tmp_path)
    assert out_bad.ok is False
    assert out_bad.error == "malformed_stdout"

    out_utf8 = adapter.normalize(0, b"\xff\xfe", b"", deny_vec, tmp_path)
    assert out_utf8.ok is False
    assert out_utf8.error == "invalid_utf8_stdout"


def test_status_and_autopilot_adapters_behavioral(tmp_path: Path) -> None:
    bus_adapter = oracle_gate.BloodBusCommsParetoAdapter()
    bus_vecs = bus_adapter.load_vectors(REPO_ROOT)
    assert len(bus_vecs) >= 4
    bus_wd = tmp_path / "bus"
    bus_adapter.prepare_workdir(bus_wd, bus_vecs[0], REPO_ROOT)
    payload = {
        "schema_version": "1.0",
        "read_ms": 12.3,
        "mission": {"title": "T", "state": "active"},
        "progress": {"total": 1, "done": 1, "working": 0, "stuck": 0},
        "lanes": [{"status": "done"}],
        "blockers": [],
    }
    bus_out = bus_adapter.normalize(
        0, json.dumps(payload).encode("utf-8"), b"", bus_vecs[0], bus_wd
    )
    assert bus_out.ok is True
    assert bus_out.verdict["lane_count"] == 1
    assert bus_out.verdict["lane_states"] == {"done": 1}

    ap_adapter = oracle_gate.BloodAutopilotParetoAdapter()
    ap_vecs = ap_adapter.load_vectors(REPO_ROOT)
    assert len(ap_vecs) >= 4
    ap_out = ap_adapter.normalize(
        0,
        json.dumps(
            {
                "scanned_cards": 1,
                "false_reaps": 0,
                "actions": [{"cid": "c1", "action": "skip_post_child_done_grace"}],
            }
        ).encode("utf-8"),
        b"",
        ap_vecs[0],
        tmp_path,
    )
    assert ap_out.ok is True
    assert ap_out.verdict["actions_by_cid"] == {"c1": "skip_waiting_on_active_child"}


def test_compiler_env_override_and_receipt_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_blood = tmp_path / "blood.bin"
    fake_blood.write_bytes(b"ok")
    monkeypatch.setenv("BLOOD_BIN", str(fake_blood))
    assert oracle_gate.discover_blood_compiler(REPO_ROOT) == fake_blood

    gate = oracle_gate.OracleCutoverGate(REPO_ROOT)
    summary = oracle_gate.CutoverGateSummary(
        schema_version=oracle_gate.SCHEMA_VERSION,
        release_tag="v0.0.1-test",
        commit_sha="deadbeef",
        evaluated_utc="2027-01-01T00:00:00Z",
        promoted=False,
        e_value_threshold=oracle_gate.DEFAULT_E_VALUE_THRESHOLD,
        reasons=("no_targets_provided",),
    )
    receipt_path = gate.write_verdict_receipt(summary, tmp_path / "verdict.json")
    verified = gate.load_and_verify_verdict_receipt(receipt_path)
    assert verified["ok"] is True
    assert verified["receipt_sha256"] == summary.receipt_sha256

    tampered = json.loads(receipt_path.read_text(encoding="utf-8"))
    tampered["promoted"] = True
    receipt_path.write_text(json.dumps(tampered), encoding="utf-8")
    bad = gate.load_and_verify_verdict_receipt(receipt_path)
    assert bad["ok"] is False
    assert bad["reason"] == "receipt_sha256_mismatch"

    diag = gate.diagnose_drift_gate({"drifted": True, "drift_types": ["malformed_json"]})
    assert diag["decision"] == "escalate_malformed"
    assert diag["ok"] is False
