"""Tests for capability ledger states, provenance, and SmartScriptRuntime event emission."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from fractalpus.smartscripts._primitives import SkillCondition
from fractalpus.smartscripts import (
    PROVENANCE_LIVE,
    PROVENANCE_SYNTHETIC,
    SmartScriptCompiler,
    SmartScriptRuntime,
    SmartScriptStore,
    TrajectoryRecorder,
)
from fractalpus.smartscripts.recorder import (
    CAPABILITY_LEDGER_STATES,
    emit_capability_ledger_event,
)


def _read_ledger(ledger_path: Path) -> list[dict]:
    if not ledger_path.is_file():
        return []
    return [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _compile_echo_skill(
    tmp_path: Path,
    *,
    skill_id: str = "echo_skill",
    postconditions: list[SkillCondition] | None = None,
) -> tuple[str, SmartScriptStore, SmartScriptRuntime]:
    wal_path = tmp_path / "trajectories.wal.jsonl"
    for _ in range(2):
        with TrajectoryRecorder(
            skill_id,
            wal_path=wal_path,
            inputs={"msg": "hello"},
            provenance=PROVENANCE_LIVE,
        ) as rec:
            rec.run_shell(
                [sys.executable, "-c", "print('hello')"],
                tokens_used=50,
                output_parser=lambda out: {"greeting": out.strip()},
            )
            rec.run_shell(
                [sys.executable, "-c", "print('done')"],
                tokens_used=50,
                output_parser=lambda out: {"status": out.strip()},
            )

    default_preconditions = [
        SkillCondition(
            name="msg_present",
            field_path="inputs.msg",
            operator="equals",
            expected="hello",
        )
    ]
    default_postconditions = [
        SkillCondition(
            name="msg_echoed",
            field_path="inputs.msg",
            operator="equals",
            expected="hello",
        )
    ]
    store_dir = tmp_path / "smartscripts"
    compiler = SmartScriptCompiler(min_verified_runs=2)
    manifest, _ = compiler.compile_from_wal(
        wal_path,
        skill_id,
        out_dir=store_dir,
        preconditions=default_preconditions,
        postconditions=postconditions if postconditions is not None else default_postconditions,
    )
    store = SmartScriptStore(store_dir)
    runtime = SmartScriptRuntime(store_dir=store_dir, ledger_path=tmp_path / "ledger.jsonl")
    return manifest.skill_id, store, runtime


def test_capability_ledger_states_and_emit_event(tmp_path: Path) -> None:
    expected_states = {
        "available",
        "enabled",
        "discovered",
        "selected",
        "invoked",
        "executed",
        "effective",
        "verified",
    }
    assert CAPABILITY_LEDGER_STATES == expected_states
    assert len(CAPABILITY_LEDGER_STATES) == 8

    ledger_path = tmp_path / "ledger.jsonl"
    parent_id = "evt-parent-001"
    for idx, state in enumerate(sorted(CAPABILITY_LEDGER_STATES)):
        prov = PROVENANCE_LIVE if idx % 2 == 0 else PROVENANCE_SYNTHETIC
        record = emit_capability_ledger_event(
            ledger_path,
            capability_id="cap-alpha",
            state=state,
            event_id=f"evt-{idx}",
            execution_id="exec-123",
            parent_event_id=parent_id,
            provenance=prov,
            detail={"step": idx},
        )
        assert record["event_id"] == f"evt-{idx}"
        assert record["execution_id"] == "exec-123"
        assert record["parent_event_id"] == parent_id
        assert record["provenance"] == prov
        assert record["state"] == state

    rows = _read_ledger(ledger_path)
    assert len(rows) == 8
    assert {r["state"] for r in rows} == expected_states

    with pytest.raises(ValueError, match="Invalid capability ledger state"):
        emit_capability_ledger_event(
            ledger_path,
            capability_id="cap-alpha",
            state="bogus_state",
        )

    with pytest.raises(ValueError, match="Invalid provenance"):
        emit_capability_ledger_event(
            ledger_path,
            capability_id="cap-alpha",
            state="available",
            provenance="unknown_source",
        )


def test_runtime_run_emits_exactly_one_invoked_event(tmp_path: Path) -> None:
    compiled_id, _, runtime = _compile_echo_skill(tmp_path, skill_id="single_invoke")
    ledger_path = tmp_path / "run_ledger.jsonl"

    receipt = runtime.run(
        compiled_id,
        {"msg": "hello"},
        execution_id="exec-run-1",
        provenance=PROVENANCE_LIVE,
        ledger_path=ledger_path,
    )
    assert receipt.success is True

    events = _read_ledger(ledger_path)
    invoked = [e for e in events if e["state"] == "invoked"]
    assert len(invoked) == 1
    assert invoked[0]["execution_id"] == "exec-run-1"
    assert invoked[0]["provenance"] == PROVENANCE_LIVE


def test_verify_deterministic_replay_emits_linked_events(tmp_path: Path) -> None:
    compiled_id, _, runtime = _compile_echo_skill(tmp_path, skill_id="replay_skill")
    ledger_path = tmp_path / "replay_ledger.jsonl"

    result = runtime.verify_deterministic_replay(
        compiled_id,
        {"msg": "hello"},
        ledger_path=ledger_path,
    )
    assert result["verified"] is True
    assert result["succeeded"] is True
    assert result["outputs_match"] is True

    events = _read_ledger(ledger_path)
    by_state = {e["state"]: e for e in events}
    assert [e["state"] for e in events].count("invoked") == 1
    assert [e["state"] for e in events].count("executed") == 1
    assert [e["state"] for e in events].count("effective") == 1
    assert [e["state"] for e in events].count("verified") == 1

    exec_id = result["execution_id"]
    for state in ("invoked", "executed", "effective", "verified"):
        assert by_state[state]["execution_id"] == exec_id

    assert by_state["executed"]["parent_event_id"] == by_state["invoked"]["event_id"]
    assert by_state["effective"]["parent_event_id"] == by_state["executed"]["event_id"]
    assert by_state["verified"]["parent_event_id"] == by_state["effective"]["event_id"]


def test_postcondition_failure_does_not_emit_effective_or_verified(tmp_path: Path) -> None:
    failing_postcondition = SkillCondition(
        name="must_match_nonexistent",
        field_path="greeting",
        operator="equals",
        expected="never-matches",
    )
    compiled_id, _, runtime = _compile_echo_skill(
        tmp_path,
        skill_id="postcond_fail_skill",
        postconditions=[failing_postcondition],
    )
    ledger_path = tmp_path / "postcond_ledger.jsonl"

    result = runtime.verify_deterministic_replay(
        compiled_id,
        {"msg": "hello"},
        ledger_path=ledger_path,
    )
    assert result["succeeded"] is False
    assert result["verified"] is False

    events = _read_ledger(ledger_path)
    states = [e["state"] for e in events]
    assert "invoked" in states
    assert "executed" in states
    assert "effective" not in states
    assert "verified" not in states
