"""Behavioral tests for clean no-op telemetry emission (P0-2 #6620)."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.comms.auto_push import handle_auto_push_event
from fractalpus.infra.resilience import CircuitConfig, CircuitRegistry, ErrorClass
from fractalpus.smartscripts.ledger_bridge import summarize_capability_ledger


def _read_ledger_rows(ops_dir: Path) -> list[dict]:
    ledger_path = ops_dir / "capability_ledger.jsonl"
    if not ledger_path.is_file():
        return []
    rows = []
    for line in ledger_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def test_auto_push_noop_emits_outcome_noop_and_is_suppressed(tmp_path: Path, monkeypatch) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    res = handle_auto_push_event(
        {
            "hook_event_name": "PostToolUse",
            "tool_name": "read_file",
            "tool_input": {"path": "README.md"},
            "conversation_id": "cid-noop-test",
        },
        ops_dir=ops_dir,
    )
    assert res["ok"] is True
    assert res["triggered"] is False
    assert res["duplicate_suppressed"] is False

    rows = _read_ledger_rows(ops_dir)
    auto_push_rows = [r for r in rows if r.get("organ_id") == "fractalpus.comms.auto_push"]
    assert auto_push_rows, "expected auto_push telemetry row"
    assert all(r.get("detail", {}).get("outcome") == "noop" for r in auto_push_rows)

    summary = summarize_capability_ledger(ops_dir / "capability_ledger.jsonl")
    assert summary.get("effective", 0) == 0


def test_auto_push_real_trigger_is_not_noop(tmp_path: Path, monkeypatch) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    done_file = tmp_path / "DONE.json"
    done_file.write_text(json.dumps({"status": "completed", "summary": "done"}), encoding="utf-8")

    res = handle_auto_push_event(
        {
            "hook_event_name": "PostToolUse",
            "tool_name": "write_file",
            "tool_input": {"path": str(done_file)},
            "conversation_id": "cid-trigger-test",
        },
        ops_dir=ops_dir,
        transport=lambda env: {"ok": True},
    )
    assert res["ok"] is True
    assert res["triggered"] is True

    rows = _read_ledger_rows(ops_dir)
    auto_push_rows = [r for r in rows if r.get("organ_id") == "fractalpus.comms.auto_push"]
    assert auto_push_rows
    assert any(r.get("detail", {}).get("outcome") != "noop" for r in auto_push_rows)


def test_resilience_noop_acquire_and_success_emit_outcome_noop(tmp_path: Path, monkeypatch) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    reg = CircuitRegistry()
    reg.register("test_svc", CircuitConfig(failure_threshold=2, timeout_s=1.0))

    permit = reg.acquire("test_svc")
    reg.record_success("test_svc", permit=permit)

    rows = _read_ledger_rows(ops_dir)
    acq_rows = [
        r for r in rows
        if r.get("organ_id") == "fractalpus.infra.resilience"
        and r.get("detail", {}).get("action") == "acquire_permit"
    ]
    succ_rows = [
        r for r in rows
        if r.get("organ_id") == "fractalpus.infra.resilience"
        and r.get("detail", {}).get("action") == "record_success"
    ]
    assert acq_rows and all(r.get("detail", {}).get("outcome") == "noop" for r in acq_rows)
    assert succ_rows and all(r.get("detail", {}).get("outcome") == "noop" for r in succ_rows)


def test_resilience_real_failure_is_not_noop(tmp_path: Path, monkeypatch) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    reg = CircuitRegistry()
    reg.register("fail_svc", CircuitConfig(failure_threshold=1, timeout_s=10.0))
    reg.record_failure("fail_svc", ErrorClass.TRANSIENT)

    rows = _read_ledger_rows(ops_dir)
    fail_rows = [
        r for r in rows
        if r.get("organ_id") == "fractalpus.infra.resilience"
        and r.get("detail", {}).get("action") == "record_failure"
    ]
    assert fail_rows
    assert all(r.get("detail", {}).get("outcome") != "noop" for r in fail_rows)
