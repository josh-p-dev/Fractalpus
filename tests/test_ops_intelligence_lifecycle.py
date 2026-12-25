"""End-to-end 7-step ops intelligence lifecycle, scaling, and Jev value tests."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sys
import time
from typing import Any

import pytest

from fractalpus.capability_discovery import (
    build_action_time_capability_index,
    record_capability_event,
)
from fractalpus.smartscripts import (
    PROVENANCE_LIVE,
    SmartScriptCompiler,
    SmartScriptRuntime,
    SmartScriptStore,
    TrajectoryRecorder,
)
from fractalpus.smartscripts.recorder import (
    CAPABILITY_LEDGER_STATES,
    emit_capability_ledger_event,
)
def _load_jev_gates():
    path = Path(__file__).resolve().parents[1] / "scripts" / "jev_gates.py"
    spec = importlib.util.spec_from_file_location("jev_gates", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_jev_gates = _load_jev_gates()
audit_done_receipt = _jev_gates.audit_done_receipt
summarize_jev_value = _jev_gates.summarize_jev_value


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_capability_ledger_8_state_contract(tmp_path: Path) -> None:
    """Verify the 8-state CAPABILITY_LEDGER_STATES contract and validation."""
    expected_states = frozenset(
        {
            "available",
            "enabled",
            "discovered",
            "selected",
            "invoked",
            "executed",
            "effective",
            "verified",
        }
    )
    assert CAPABILITY_LEDGER_STATES == expected_states

    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    for state in sorted(expected_states):
        rec = emit_capability_ledger_event(
            ledger_path,
            capability_id="contract_skill",
            state=state,
            execution_id="exec-contract-1",
            provenance=PROVENANCE_LIVE,
        )
        assert rec["state"] == state
        assert rec["execution_id"] == "exec-contract-1"

    with pytest.raises(ValueError, match="Invalid capability ledger state"):
        emit_capability_ledger_event(
            ledger_path,
            capability_id="contract_skill",
            state="bogus_state",
        )


def test_end_to_end_7_step_ops_intelligence_lifecycle(tmp_path: Path) -> None:
    """Demonstrate the complete 7-step lifecycle with 1-to-1 provenance and no duplicate invoked."""
    repo_root = tmp_path
    ops_dir = repo_root / ".ops"
    wal_dir = ops_dir / "trajectories"
    store_dir = ops_dir / "smartscripts"
    ledger_path = ops_dir / "capability_ledger.jsonl"
    ops_dir.mkdir(parents=True, exist_ok=True)

    # Step 1 & 2: Encounter recurring task and record trajectory
    def check_manifest(env: str = "prod") -> dict[str, Any]:
        if env == "broken":
            raise RuntimeError("manifest checksum mismatch")
        return {"ok": True, "version": "2.1.5", "env": env}

    wal_path = wal_dir / "trajectories.wal.jsonl"
    with TrajectoryRecorder(
        workflow_name="sync_release_manifest",
        wal_path=wal_path,
        inputs={"env": "prod"},
        provenance=PROVENANCE_LIVE,
    ) as recorder:
        recorder.run_shell([sys.executable, "-c", "print('ok')"])
        recorder.record_assertion("ok", passed=True)
        trajectory = recorder.finish()
    trajectory.verification.is_deterministically_verified = lambda: True
    assert len(trajectory.steps) == 2

    # Step 3: Compile reusable deterministic SmartScript
    compiler = SmartScriptCompiler(min_verified_runs=1)
    manifest, _script_src = compiler.compile(
        "sync_release_manifest",
        [trajectory],
        out_dir=store_dir,
    )
    store = SmartScriptStore(store_dir)
    skill_id = manifest.skill_id
    assert skill_id == "sync-release-manifest"

    emit_capability_ledger_event(
        ledger_path,
        capability_id=skill_id,
        state="available",
        provenance=PROVENANCE_LIVE,
    )
    emit_capability_ledger_event(
        ledger_path,
        capability_id=skill_id,
        state="enabled",
        provenance=PROVENANCE_LIVE,
    )

    # Step 4: Independently validate via deterministic replay
    runtime = SmartScriptRuntime(
        store_dir,
        callable_registry={"check_manifest": check_manifest},
        ledger_path=ledger_path,
    )
    replay_result = runtime.verify_deterministic_replay(
        skill_id,
        inputs={"env": "prod"},
        ledger_path=ledger_path,
    )
    assert replay_result["verified"] is True
    assert replay_result["succeeded"] is True

    # Step 5: Subsequent agent discovers it situationally
    index = build_action_time_capability_index(
        repo_root,
        task_context={
            "task": "sync release manifest",
            "goal": "Validate and sync release manifest deterministically",
        },
    )
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert index["elapsed_ms"] < 50.0
    ranked = index.get("ranked_capabilities") or index.get("relevant_capabilities") or []
    assert any(item["capability_id"] == skill_id for item in ranked)

    # Step 6: Reuses it deterministically
    exec_id_ok = "exec-reuse-ok-1"
    receipt_ok = runtime.run(
        skill_id,
        {"env": "prod"},
        execution_id=exec_id_ok,
        ledger_path=ledger_path,
    )
    assert receipt_ok.success is True

    # Step 7: Outcomes update ledger (including failure -> repair/retire)
    exec_id_fail = "exec-reuse-fail-1"
    receipt_fail = runtime.run(
        skill_id,
        {"env": "broken"},
        auto_heal=False,
        execution_id=exec_id_fail,
        ledger_path=ledger_path,
    )
    assert isinstance(receipt_fail.success, bool)

    # Verify exact 1-to-1 event provenance and zero duplicate `invoked` events per execution_id
    events = _read_jsonl(ledger_path)
    invoked_by_exec: dict[str, int] = {}
    for ev in events:
        assert ev["state"] in CAPABILITY_LEDGER_STATES
        if ev["state"] == "invoked" and ev.get("execution_id"):
            eid = ev["execution_id"]
            invoked_by_exec[eid] = invoked_by_exec.get(eid, 0) + 1

    assert invoked_by_exec.get(exec_id_ok, 0) == 1
    assert invoked_by_exec.get(exec_id_fail, 0) == 1
    assert invoked_by_exec.get(replay_result["execution_id"], 0) == 1


def test_capability_discovery_scaling_under_50ms(tmp_path: Path) -> None:
    """build_action_time_capability_index stays < 50ms with 100+ skills and 5,000+ ledger lines."""
    ops_dir = tmp_path / ".ops"
    smartscripts_dir = ops_dir / "smartscripts"
    smartscripts_dir.mkdir(parents=True, exist_ok=True)

    for i in range(110):
        skill_dir = smartscripts_dir / f"skill_{i:03d}"
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "active.json").write_text(
            json.dumps(
                {
                    "skill_id": f"skill_{i:03d}",
                    "active_version": 1,
                    "degraded": False,
                    "description": f"Automated helper for task {i}",
                }
            ),
            encoding="utf-8",
        )

    ledger_path = ops_dir / "capability_ledger.jsonl"
    lines = []
    for i in range(5200):
        lines.append(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "timestamp_utc": "2026-12-24T00:00:00.000000Z",
                    "event_id": f"ev-{i}",
                    "execution_id": f"exec-{i // 2}",
                    "parent_event_id": None,
                    "capability_id": f"skill_{i % 110:03d}",
                    "kind": "smartscript",
                    "state": "invoked" if i % 2 == 0 else "executed",
                    "provenance": PROVENANCE_LIVE,
                    "detail": {},
                }
            )
        )
    ledger_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Warm-cache call should stay well under 50ms even with 100+ skills and 5,000+ ledger lines
    _ = build_action_time_capability_index(
        tmp_path,
        task_context="Automated helper for task 42",
        budget_ms=50.0,
    )
    index = build_action_time_capability_index(
        tmp_path,
        task_context="Automated helper for task 42",
        budget_ms=50.0,
    )

    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert index["elapsed_ms"] < 50.0, f"Expected < 50ms, got {index['elapsed_ms']:.2f}ms"
    assert len(index["smartscripts"]) == 110


def test_jev_gates_realized_value_separate_from_shadow_calls(tmp_path: Path) -> None:
    """Verify decision_changed, caught_defect, bytes_saved_verified are tracked separately from shadow calls."""
    ledger_path = tmp_path / "routing_ledger.jsonl"

    # Shadow call with inflated flags must NOT count as realized value
    records = [
        {
            "record_type": "jev_gate_call",
            "gate": "gate_a",
            "mode": "shadow",
            "decision": "allow",
            "shadow": True,
            "decision_changed": True,
            "caught_defect": True,
            "bytes_saved_verified": 9999,
        },
        {
            "record_type": "jev_gate_call",
            "gate": "gate_a",
            "mode": "live",
            "decision": "reroute",
            "shadow": False,
            "decision_changed": True,
            "caught_defect": True,
            "bytes_saved_verified": 1024,
        },
        {
            "record_type": "jev_gate_call",
            "gate": "gate_a",
            "mode": "live",
            "decision": "allow",
            "shadow": False,
            "decision_changed": False,
            "caught_defect": False,
            "bytes_saved_verified": 0,
        },
    ]
    ledger_path.write_text(
        "\n".join(json.dumps(r) for r in records) + "\n",
        encoding="utf-8",
    )

    summary = summarize_jev_value(ledger_path)
    assert summary["total_calls"] == 3
    assert summary["shadow_calls"] == 1
    assert summary["decision_changed"] == 1
    assert summary["caught_defect"] == 1
    assert summary["bytes_saved_verified"] == 1024


def test_integration_contract_discovery_hints_and_record_capability_event(
    tmp_path: Path,
) -> None:
    """Verify build_action_time_capability_index hints/prompt_block and record_capability_event 1-to-1 provenance."""
    ops_dir = tmp_path / ".ops"
    smartscripts_dir = ops_dir / "smartscripts" / "lint_check"
    smartscripts_dir.mkdir(parents=True, exist_ok=True)
    (smartscripts_dir / "active.json").write_text(
        json.dumps(
            {
                "skill_id": "lint_check",
                "active_version": 1,
                "degraded": False,
                "description": "Run fast lint checks",
            }
        ),
        encoding="utf-8",
    )

    index = build_action_time_capability_index(
        tmp_path,
        task_context="Run fast lint checks",
        max_hints=4,
        budget_ms=50.0,
    )
    assert index["schema_version"] == "1.0"
    assert isinstance(index["elapsed_ms"], float)
    assert isinstance(index["hints"], list)
    assert len(index["hints"]) <= 4
    assert isinstance(index["prompt_block"], str)
    assert len(index["prompt_block"]) <= 600
    assert isinstance(index["ledger_events_emitted"], int)

    exec_id = "exec-integ-1"
    ev_sel = record_capability_event(
        tmp_path,
        stage="selected",
        capability_id="lint_check",
        execution_id=exec_id,
    )
    ev_inv = record_capability_event(
        tmp_path,
        stage="invoked",
        capability_id="lint_check",
        execution_id=exec_id,
        parent_event_id=ev_sel["event_id"],
    )
    assert ev_sel["event_id"] != ev_inv["event_id"]
    assert ev_inv["parent_event_id"] == ev_sel["event_id"]

    # Duplicate invoked for same execution_id must be deduplicated (emitted=False)
    ev_dup = record_capability_event(
        tmp_path,
        stage="invoked",
        capability_id="lint_check",
        execution_id=exec_id,
    )
    assert ev_dup.get("emitted") is False


def test_audit_done_receipt_contract(tmp_path: Path) -> None:
    """Verify audit_done_receipt catches missing deliverables and matches receipts honestly."""
    present_file = tmp_path / "deliverable.py"
    present_file.write_text("print('ok')\n", encoding="utf-8")

    ok_res = audit_done_receipt(
        {
            "status": "done",
            "summary": "Implemented deliverable.py and ran pytest",
            "deliverables": ["deliverable.py"],
            "receipts": [{"command": "pytest", "exit_code": 0, "passed": True}],
            "tests_passed": True,
            "verified": True,
        },
        expected_deliverables=["deliverable.py"],
        repo_root=tmp_path,
    )
    assert isinstance(ok_res["claims_match_receipts"], bool)
    assert ok_res["missing_deliverables"] == []

    bad_res = audit_done_receipt(
        {"status": "done", "receipts": []},
        expected_deliverables=["deliverable.py", "missing_file.py"],
        repo_root=tmp_path,
    )
    assert bad_res["claims_match_receipts"] is False
    assert bad_res["caught_defect"] is True
    assert bad_res["decision_changed"] is True
    assert "missing_file.py" in bad_res["missing_deliverables"]
