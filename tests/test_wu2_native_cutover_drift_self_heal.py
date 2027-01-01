"""Behavioral tests for WU-2 (#7306): hooks.json drift detection & self-heal."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.native_cutover.circuit_breaker import (
    CircuitState,
    NativeCircuitBreaker,
)
from fractalpus.native_cutover.manager import NativeCutoverManager
from fractalpus.native_cutover.oracle_gate import OracleCutoverGate


def _make_manager(tmp_path: Path, *, failure_threshold: int = 2) -> NativeCutoverManager:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    return NativeCutoverManager(
        tmp_path,
        install_root=tmp_path / "bin",
        breaker_path=ops_dir / "native_circuit_breaker.json",
        verdict_path=ops_dir / "native_cutover_verdict.json",
        ledger_path=ops_dir / "capability_ledger.jsonl",
        failure_threshold=failure_threshold,
        cooldown_seconds=300.0,
    )


def _write_hooks_json(path: Path, payload: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def _python_fallback_hooks() -> dict:
    return {
        "fractalpus-pre-tool-use": {
            "hooks": [
                {
                    "type": "command",
                    "command": "python ./hooks/pre_tool_use_dispatcher.py",
                }
            ]
        }
    }


def _native_direct_hooks(exe: Path) -> dict:
    return {
        "fractalpus-pre-tool-use": {
            "hooks": [
                {
                    "type": "command",
                    "command": f'"{exe}" pre-tool-use',
                }
            ]
        }
    }


def test_detect_hooks_drift_missing_file(tmp_path: Path) -> None:
    mgr = _make_manager(tmp_path)
    missing = tmp_path / "hooks.json"

    report = mgr.detect_hooks_drift(missing)

    assert report["ok"] is False
    assert report["drifted"] is True
    assert "missing_file" in report["drift_types"]
    assert report["reason"] == "hooks_json_missing"
    assert len(report["receipt_sha256"]) == 64


def test_detect_hooks_drift_malformed_json(tmp_path: Path) -> None:
    mgr = _make_manager(tmp_path)
    hooks_path = tmp_path / "hooks.json"
    hooks_path.write_text("{not valid json", encoding="utf-8")

    report = mgr.detect_hooks_drift(hooks_path)

    assert report["ok"] is False
    assert report["drifted"] is True
    assert "malformed_json" in report["drift_types"]
    assert report["reason"] == "hooks_json_malformed"


def test_detect_hooks_drift_reverted_command_and_missing_entries(tmp_path: Path) -> None:
    mgr = _make_manager(tmp_path)
    hooks_path = _write_hooks_json(tmp_path / "hooks.json", _python_fallback_hooks())

    report = mgr.detect_hooks_drift(
        hooks_path,
        expected_mode="native_direct",
        expected_events=("fractalpus-pre-tool-use", "fractalpus-session-mission"),
    )

    assert report["ok"] is False
    assert report["drifted"] is True
    assert "reverted_command" in report["drift_types"]
    assert "missing_entries" in report["drift_types"]
    assert report["missing_events"] == ["fractalpus-session-mission"]


def test_detect_hooks_drift_stale_cutover_state_when_breaker_open(tmp_path: Path) -> None:
    mgr = _make_manager(tmp_path)
    fake_exe = tmp_path / "bin" / "fractalpus-hooks.exe"
    fake_exe.parent.mkdir(parents=True, exist_ok=True)
    fake_exe.write_bytes(b"MZ-stub")
    hooks_path = _write_hooks_json(tmp_path / "hooks.json", _native_direct_hooks(fake_exe))

    mgr.breaker.trip_open("hooks", "simulated_drift_trip")
    report = mgr.detect_hooks_drift(hooks_path, expected_mode="native_direct")

    assert report["drifted"] is True
    assert "stale_cutover_state" in report["drift_types"]
    assert report["breaker_state"] == "OPEN"


def test_self_heal_hooks_atomic_to_native_direct(tmp_path: Path) -> None:
    mgr = _make_manager(tmp_path)
    fake_exe = tmp_path / "bin" / "fractalpus-hooks.exe"
    fake_exe.parent.mkdir(parents=True, exist_ok=True)
    fake_exe.write_bytes(b"MZ-stub")
    hooks_path = _write_hooks_json(tmp_path / "hooks.json", _python_fallback_hooks())

    result = mgr.self_heal_hooks_to_native_direct(
        hooks_path,
        native_hooks_exe=fake_exe,
        backup_path=tmp_path / "hooks.json.bak",
    )

    assert result["ok"] is True
    assert result["healed"] is True
    assert result["action"] == "healed_to_native_direct"
    assert result["mode"] == "native_direct"
    assert result["backpressure_active"] is False
    assert (tmp_path / "hooks.json.bak").is_file()
    healed_text = hooks_path.read_text(encoding="utf-8")
    assert "fractalpus-hooks.exe" in healed_text
    assert result["breaker_transition"]["state"] == "CLOSED"


def test_circuit_breaker_drift_heal_trip_and_backpressure(tmp_path: Path) -> None:
    cb = NativeCircuitBreaker(
        tmp_path / ".ops" / "cb.json",
        failure_threshold=2,
        cooldown_seconds=300.0,
    )

    tx1 = cb.record_drift_heal_transition("hooks", healed=False, reason="heal_err_1")
    assert tx1["state"] == CircuitState.CLOSED.value
    assert tx1["backpressure_active"] is False
    assert tx1["failure_count"] == 1

    tx2 = cb.record_drift_heal_transition("hooks", healed=False, reason="heal_err_2")
    assert tx2["state"] == CircuitState.OPEN.value
    assert tx2["backpressure_active"] is True
    assert tx2["failure_count"] == 2

    # Healing while OPEN preserves backpressure instead of silently resetting.
    tx3 = cb.record_drift_heal_transition("hooks", healed=True, reason="late_heal")
    assert tx3["state"] == CircuitState.OPEN.value
    assert tx3["backpressure_active"] is True
    assert tx3["reset_applied"] is False

    cb.reset("hooks")
    tx4 = cb.record_drift_heal_transition("hooks", healed=True, reason="post_reset_heal")
    assert tx4["state"] == CircuitState.CLOSED.value
    assert tx4["backpressure_active"] is False
    assert tx4["reset_applied"] is True


def test_oracle_gate_diagnose_drift_gate_decisions(tmp_path: Path) -> None:
    gate = OracleCutoverGate(tmp_path)

    healthy = gate.diagnose_drift_gate({"drifted": False, "drift_types": []})
    assert healthy["decision"] == "noop_healthy"
    assert healthy["ok"] is True

    allow = gate.diagnose_drift_gate(
        {"drifted": True, "drift_types": ["reverted_command"]},
        breaker_state={"state": "CLOSED"},
    )
    assert allow["decision"] == "allow_heal"
    assert allow["ok"] is True

    defer = gate.diagnose_drift_gate(
        {"drifted": True, "drift_types": ["reverted_command"]},
        breaker_state={"state": "OPEN"},
    )
    assert defer["decision"] == "defer_backpressure"
    assert defer["backpressure_active"] is True
    assert defer["ok"] is False

    malformed = gate.diagnose_drift_gate(
        {"drifted": True, "drift_types": ["malformed_json"]},
        breaker_state={"state": "CLOSED"},
    )
    assert malformed["decision"] == "escalate_malformed"
    assert malformed["ok"] is False
    assert len(malformed["receipt_sha256"]) == 64


def test_3gear_diagnosis_offline_defaults_and_injected_hooks(tmp_path: Path) -> None:
    mgr = _make_manager(tmp_path)
    hooks_path = _write_hooks_json(tmp_path / "hooks.json", _python_fallback_hooks())

    offline = mgr.diagnose_hooks_drift_3gear(hooks_path)
    assert offline["drifted"] is True
    assert offline["s0"]["gear"] == "S0"
    assert offline["s1"]["provider"] == "jev-1.16.0"
    assert offline["s1"]["status"] == "skipped_offline"
    assert offline["s1"]["confidence"] is None
    assert offline["s2"]["model"] == "deepseek-v4.1-flash-1214:floor"
    assert offline["s2"]["status"] == "skipped_offline"
    assert offline["overall_action"] == "self_heal_to_native_direct"

    injected = mgr.diagnose_hooks_drift_3gear(
        hooks_path,
        s1_jev_fn=lambda _ctx: {
            "provider": "jev-1.16.0",
            "status": "evaluated",
            "decision": "allow_heal",
            "confidence": 0.97,
            "reason": "safe_drift",
        },
        s2_reasoner_fn=lambda _ctx: {
            "model": "deepseek-v4.1-flash-1214:floor",
            "status": "evaluated",
            "recommended_action": "self_heal_to_native_direct",
            "reason": "deterministic_rewrite_safe",
        },
    )
    assert injected["s1"]["status"] == "evaluated"
    assert injected["s1"]["confidence"] == 0.97
    assert injected["s2"]["status"] == "evaluated"
    assert injected["overall_action"] == "self_heal_to_native_direct"
