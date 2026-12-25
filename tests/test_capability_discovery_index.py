"""Unit tests for action-time capability index, opt-in trajectory capture, and deterministic replay."""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

import pytest

from fractalpus.capability_discovery import build_action_time_capability_index
from fractalpus.smartscripts.recorder import (
    CAPABILITY_LEDGER_STATES,
    emit_capability_ledger_event,
    is_trajectory_capture_enabled,
)
from fractalpus.smartscripts.compiler import SmartScriptManifest
from fractalpus.smartscripts.runtime import SmartScriptRuntime


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _create_minimal_smartscript(
    store_root: Path,
    skill_id: str = "demo_echo",
    version: int = 1,
    step_kind: str = "python_callable",
    action: str = "echo_fn",
) -> Path:
    skill_dir = store_root / skill_id
    skill_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema_version": "2.0",
        "skill_id": skill_id,
        "workflow_name": skill_id,
        "version": version,
        "enabled": True,
        "inputs_schema": {},
        "preconditions": [],
        "postconditions": [],
        "steps": [
            {
                "step_index": 0,
                "step_kind": step_kind,
                "modality": step_kind,
                "action": action,
                "params": {},
                "expected_exit_code": 0,
                "timeout_s": 10.0,
            }
        ],
    }
    script_filename = f"v{version}_script.py"
    script_path = skill_dir / script_filename
    script_path.write_bytes(b"# minimal deterministic smartscript\n")
    manifest["script_filename"] = script_filename
    manifest["script_sha256"] = hashlib.sha256(script_path.read_bytes()).hexdigest()

    manifest_obj = SmartScriptManifest.from_dict(manifest)
    manifest["manifest_sha256"] = manifest_obj.compute_sha256()
    manifest_path = skill_dir / f"v{version}.manifest.json"
    _write_json(manifest_path, manifest)
    _write_json(
        skill_dir / "active.json",
        {
            "skill_id": skill_id,
            "active_version": version,
            "enabled": True,
            "manifest_sha256": manifest["manifest_sha256"],
        },
    )
    return skill_dir


def test_build_action_time_capability_index_empty_repo(tmp_path: Path) -> None:
    index = build_action_time_capability_index(tmp_path)
    assert index["schema_version"] == "1.0"
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert index["elapsed_ms"] < 50.0
    assert index["smartscripts"] == []
    assert index["capabilities"] == {}
    assert index["decision_hints"] == []
    assert index["ledger_summary"] == {
        "available": 0,
        "discovered": 0,
        "enabled": 0,
        "selected": 0,
        "invoked": 0,
        "executed": 0,
        "verified": 0,
        "effective": 0,
    }


def test_build_action_time_capability_index_populated_and_fast(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    _write_json(
        tmp_path / "fractalpus.config.json",
        {"capabilities": {"smartscripts": True, "old_flag": True}},
    )
    _write_json(
        ops_dir / "fractalpus.json",
        {"capabilities": {"old_flag": False, "replay_verify": True}},
    )

    _create_minimal_smartscript(ops_dir / "smartscripts", skill_id="alpha_skill")
    degraded_dir = ops_dir / "smartscripts" / "beta_degraded"
    degraded_dir.mkdir(parents=True, exist_ok=True)
    _write_json(
        degraded_dir / "active.json",
        {"skill_id": "beta_degraded", "active_version": 1, "degraded": True},
    )

    ledger_path = ops_dir / "capability_ledger.jsonl"
    emit_capability_ledger_event(ledger_path, capability_id="alpha_skill", state="available")
    emit_capability_ledger_event(ledger_path, capability_id="alpha_skill", state="enabled")
    emit_capability_ledger_event(ledger_path, capability_id="alpha_skill", state="invoked")
    emit_capability_ledger_event(ledger_path, capability_id="alpha_skill", state="effective")

    index = build_action_time_capability_index(tmp_path)
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert index["elapsed_ms"] < 50.0

    scripts_by_id = {s["skill_id"]: s for s in index["smartscripts"]}
    assert scripts_by_id["alpha_skill"]["status"] == "enabled"
    assert scripts_by_id["beta_degraded"]["status"] == "degraded"

    assert index["capabilities"] == {
        "smartscripts": True,
        "old_flag": False,
        "replay_verify": True,
    }
    assert index["ledger_summary"] == {
        "available": 1,
        "discovered": 0,
        "enabled": 1,
        "selected": 0,
        "invoked": 1,
        "executed": 0,
        "verified": 0,
        "effective": 1,
    }

    hints = index["decision_hints"]
    assert any("SmartScripts active (1): alpha_skill" in h for h in hints)
    assert any("Degraded SmartScripts (1): beta_degraded" in h for h in hints)
    assert any("Enabled capabilities:" in h for h in hints)
    assert any("available=1, enabled=1, invoked=1, effective=1" in h for h in hints)


def test_is_trajectory_capture_enabled_opt_in_rules(tmp_path: Path) -> None:
    assert is_trajectory_capture_enabled(tmp_path, env={}) is True
    assert is_trajectory_capture_enabled(
        tmp_path, env={"FRACTALPUS_CAPTURE_TRAJECTORIES": "1"}
    ) is True

    _write_json(
        tmp_path / ".ops" / "fractalpus.json",
        {"smartscripts": {"capture_trajectories": True}},
    )
    assert is_trajectory_capture_enabled(tmp_path, env={}) is True
    # Explicit env disable overrides config
    assert is_trajectory_capture_enabled(
        tmp_path, env={"FRACTALPUS_CAPTURE_TRAJECTORIES": "0"}
    ) is False


def test_emit_capability_ledger_event_validates_states(tmp_path: Path) -> None:
    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    assert CAPABILITY_LEDGER_STATES == frozenset(
        {
            "available",
            "discovered",
            "enabled",
            "selected",
            "invoked",
            "executed",
            "verified",
            "effective",
        }
    )

    for state in ("available", "enabled", "invoked", "effective"):
        rec = emit_capability_ledger_event(
            ledger_path,
            capability_id="cap_a",
            state=state,
            detail={"source": "unit_test"},
        )
        assert rec["state"] == state
        assert rec["capability_id"] == "cap_a"

    with pytest.raises(ValueError, match="Invalid capability ledger state"):
        emit_capability_ledger_event(
            ledger_path,
            capability_id="cap_a",
            state="bogus_state",
        )

    lines = ledger_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 4
    states = [json.loads(line)["state"] for line in lines]
    assert states == ["available", "enabled", "invoked", "effective"]


def test_verify_deterministic_replay_and_ledger_distinction(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    store_root = ops_dir / "smartscripts"
    ledger_path = ops_dir / "capability_ledger.jsonl"

    _create_minimal_smartscript(
        store_root,
        skill_id="echo_replay",
        step_kind="python_callable",
        action="echo_fn",
    )

    emit_capability_ledger_event(ledger_path, capability_id="echo_replay", state="available")
    emit_capability_ledger_event(ledger_path, capability_id="echo_replay", state="enabled")

    runtime = SmartScriptRuntime(
        store_dir=store_root,
        callable_registry={"echo_fn": lambda **_: {"status": "ok"}},
        ledger_path=ledger_path,
    )

    result = runtime.verify_deterministic_replay(
        "echo_replay",
        inputs={},
        expected_outputs={},
        ledger_path=ledger_path,
    )
    assert result["skill_id"] == "echo_replay"
    assert result["succeeded"] is True
    assert result["outputs_match"] is True
    assert result["verified"] is True

    # Mismatched expected_outputs should fail verification and not emit 'effective'
    mismatch = runtime.verify_deterministic_replay(
        "echo_replay",
        inputs={},
        expected_outputs={"missing_key": "value"},
        ledger_path=ledger_path,
    )
    assert mismatch["succeeded"] is True
    assert mismatch["outputs_match"] is False
    assert mismatch["verified"] is False

    records = [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    states = [r["state"] for r in records]
    assert set(states) == {"available", "enabled", "invoked", "executed", "verified", "effective"}

    index = build_action_time_capability_index(tmp_path)
    assert index["ledger_summary"]["available"] == 1
    assert index["ledger_summary"]["enabled"] == 1
    assert index["ledger_summary"]["invoked"] >= 2
    assert index["ledger_summary"]["effective"] >= 1
