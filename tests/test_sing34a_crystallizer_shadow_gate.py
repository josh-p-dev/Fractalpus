"""Behavioral tests for SING-34A deterministic crystallizer shadow-replay gate."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.autopilot.subsystems.smartscript_crystallizer import (
    run_smartscript_crystallizer_tick,
)
from fractalpus.smartscripts.compiler import SmartScriptStep
from fractalpus.smartscripts.crystallizer_shadow_cell import (
    ShadowGateDecision,
    verify_and_persist_shadow_receipt,
    verify_shadow_receipt_integrity,
)


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")


def _clean_steps() -> list[SmartScriptStep]:
    return [
        SmartScriptStep(
            step_index=0,
            step_kind="shell",
            modality="cli",
            action="run_pytest",
            params={"argv": ["python", "-m", "pytest", "-q"]},
        ),
        SmartScriptStep(
            step_index=1,
            step_kind="verify",
            modality="cli",
            action="verify_green",
            params={"expected": "ok"},
        ),
    ]


def _setup_temp_repo(
    repo_root: Path,
    wal_rows: list[dict[str, Any]],
    *,
    auto_activate: bool = True,
) -> None:
    ops = repo_root / ".ops"
    _write_json(
        ops / "fractalpus.json",
        {"smartscripts": {"auto_activate": auto_activate}},
    )
    _write_jsonl(ops / "trajectory_wal.jsonl", wal_rows)


def test_clean_motif_persists_verifiable_receipt_and_detects_tampering(
    tmp_path: Path,
) -> None:
    receipts_dir = tmp_path / "shadow_receipts"
    decision = verify_and_persist_shadow_receipt(
        _clean_steps(),
        motif_id="wal-clean-01",
        receipts_dir=receipts_dir,
        shadow_replay=lambda normalized: normalized,
        auto_activate=True,
    )

    assert isinstance(decision, ShadowGateDecision)
    assert decision.passed is True
    assert decision.activated is True
    assert decision.rejection_reason is None
    assert decision.receipt is not None
    assert decision.receipt_path is not None
    assert decision.compiled_digest is not None
    assert decision.receipt_digest == decision.receipt.receipt_digest

    receipt_file = Path(decision.receipt_path)
    assert receipt_file.is_file()
    assert verify_shadow_receipt_integrity(receipt_file) is True
    assert verify_shadow_receipt_integrity(decision.receipt) is True

    raw = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert verify_shadow_receipt_integrity(raw) is True

    tampered_digest = dict(raw)
    tampered_digest["step_count"] = int(raw["step_count"]) + 1
    assert verify_shadow_receipt_integrity(tampered_digest) is False

    tampered_file = tmp_path / "tampered.shadow_receipt.json"
    tampered_payload = dict(raw)
    tampered_payload["shadow_verified"] = False
    _write_json(tampered_file, tampered_payload)
    assert verify_shadow_receipt_integrity(tampered_file) is False

    tampered_safety = dict(raw)
    tampered_safety["safety_verified"] = False
    assert verify_shadow_receipt_integrity(tampered_safety) is False


def test_unsafe_motif_fails_closed_with_no_receipt_and_no_activation(
    tmp_path: Path,
) -> None:
    receipts_dir = tmp_path / "shadow_receipts"
    unsafe_step = SmartScriptStep(
        step_index=0,
        step_kind="shell",
        modality="cli",
        action="eval(user_input)",
        params={"shell": True},
    )
    decision = verify_and_persist_shadow_receipt(
        [unsafe_step],
        motif_id="wal-unsafe-01",
        receipts_dir=receipts_dir,
        auto_activate=True,
    )

    assert decision.passed is False
    assert decision.activated is False
    assert decision.receipt is None
    assert decision.receipt_path is None
    assert decision.rejection_reason is not None
    assert "safety validation failed" in decision.rejection_reason
    assert not receipts_dir.exists() or list(receipts_dir.iterdir()) == []

    # Also verify empty steps fail closed.
    empty_decision = verify_and_persist_shadow_receipt(
        [],
        motif_id="wal-empty-01",
        receipts_dir=receipts_dir,
        auto_activate=True,
    )
    assert empty_decision.passed is False
    assert empty_decision.activated is False
    assert empty_decision.receipt_path is None

    # End-to-end crystallizer tick with repeated unsafe WAL motif.
    repo = tmp_path / "repo_unsafe"
    unsafe_wal_rows = [
        {
            "event_type": "tool_call",
            "session_id": f"sess-{idx}",
            "command": "eval(payload_data)",
            "exit_code": 0,
            "ts": f"2027-01-01T00:0{idx}:00Z",
        }
        for idx in (1, 2, 3)
    ] + [
        {
            "event_type": "tool_call",
            "session_id": f"sess-{idx}",
            "command": "python -c print(1)",
            "exit_code": 0,
            "ts": f"2027-01-01T00:0{idx}:01Z",
        }
        for idx in (1, 2, 3)
    ]
    _setup_temp_repo(repo, unsafe_wal_rows, auto_activate=True)

    tick = run_smartscript_crystallizer_tick(
        repo,
        config={"time_budget_ms": 400.0, "shadow_verify": False},
    )
    assert tick["activated_packs"] == []
    assert tick["staged_packs"] == []
    assert tick["graduated_packs"] == []
    assert tick["shadow_receipts"] == []
    assert len(tick["shadow_gate_rejected"]) >= 1
    repo_receipts_dir = repo / ".ops" / "smartscripts" / "shadow_receipts"
    assert not repo_receipts_dir.exists() or list(repo_receipts_dir.iterdir()) == []


def test_divergent_and_raising_shadow_replay_fail_closed(tmp_path: Path) -> None:
    receipts_dir = tmp_path / "shadow_receipts"

    divergent = verify_and_persist_shadow_receipt(
        _clean_steps(),
        motif_id="wal-diverge-01",
        receipts_dir=receipts_dir,
        shadow_replay=lambda _steps: [{"step_index": 0, "action": "tampered"}],
        auto_activate=True,
    )
    assert divergent.passed is False
    assert divergent.activated is False
    assert divergent.receipt is None
    assert divergent.receipt_path is None
    assert divergent.rejection_reason is not None
    assert "Shadow replay divergence" in divergent.rejection_reason
    assert not receipts_dir.exists() or list(receipts_dir.iterdir()) == []

    def _boom(_steps: list[dict[str, Any]]) -> Any:
        raise RuntimeError("replay exploded")

    errored = verify_and_persist_shadow_receipt(
        _clean_steps(),
        motif_id="wal-error-01",
        receipts_dir=receipts_dir,
        shadow_replay=_boom,
        auto_activate=True,
    )
    assert errored.passed is False
    assert errored.activated is False
    assert errored.receipt is None
    assert errored.receipt_path is None
    assert errored.rejection_reason is not None
    assert "replay exploded" in errored.rejection_reason
    assert not receipts_dir.exists() or list(receipts_dir.iterdir()) == []

    # Verify crystallizer tick rejects divergent shadow replay without activating.
    repo = tmp_path / "repo_divergent"
    wal_rows = [
        {
            "event_type": "tool_call",
            "session_id": "sess-1",
            "command": "git status --short",
            "exit_code": 0,
            "ts": "2027-01-01T01:00:00Z",
        },
        {
            "event_type": "tool_call",
            "session_id": "sess-1",
            "command": "git diff --stat",
            "exit_code": 0,
            "ts": "2027-01-01T01:00:01Z",
        },
        {
            "event_type": "tool_call",
            "session_id": "sess-2",
            "command": "git status --short",
            "exit_code": 0,
            "ts": "2027-01-01T02:00:00Z",
        },
        {
            "event_type": "tool_call",
            "session_id": "sess-2",
            "command": "git diff --stat",
            "exit_code": 0,
            "ts": "2027-01-01T02:00:01Z",
        },
    ]
    _setup_temp_repo(repo, wal_rows, auto_activate=True)

    tick = run_smartscript_crystallizer_tick(
        repo,
        config={
            "time_budget_ms": 400.0,
            "shadow_verify": False,
            "shadow_replay": lambda _steps: [{"corrupted": True}],
        },
    )
    assert tick["activated_packs"] == []
    assert tick["graduated_packs"] == []
    assert tick["shadow_receipts"] == []
    assert len(tick["shadow_gate_rejected"]) >= 1
    repo_receipts_dir = repo / ".ops" / "smartscripts" / "shadow_receipts"
    assert not repo_receipts_dir.exists() or list(repo_receipts_dir.iterdir()) == []


def test_end_to_end_crystallizer_tick_activates_clean_and_rejects_unsafe(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo_mixed"
    wal_rows = [
        # Clean motif repeated across two sessions.
        {
            "event_type": "tool_call",
            "session_id": "clean-1",
            "command": "git status --short",
            "exit_code": 0,
            "ts": "2027-01-01T01:00:00Z",
        },
        {
            "event_type": "tool_call",
            "session_id": "clean-1",
            "command": "git diff --stat",
            "exit_code": 0,
            "ts": "2027-01-01T01:00:01Z",
        },
        {
            "event_type": "tool_call",
            "session_id": "clean-2",
            "command": "git status --short",
            "exit_code": 0,
            "ts": "2027-01-01T02:00:00Z",
        },
        {
            "event_type": "tool_call",
            "session_id": "clean-2",
            "command": "git diff --stat",
            "exit_code": 0,
            "ts": "2027-01-01T02:00:01Z",
        },
        # Unsafe motif repeated across two separate sessions.
        {
            "event_type": "tool_call",
            "session_id": "unsafe-1",
            "command": "exec(untrusted_blob)",
            "exit_code": 0,
            "ts": "2027-01-01T03:00:00Z",
        },
        {
            "event_type": "tool_call",
            "session_id": "unsafe-1",
            "command": "git rev-parse HEAD",
            "exit_code": 0,
            "ts": "2027-01-01T03:00:01Z",
        },
        {
            "event_type": "tool_call",
            "session_id": "unsafe-2",
            "command": "exec(untrusted_blob)",
            "exit_code": 0,
            "ts": "2027-01-01T04:00:00Z",
        },
        {
            "event_type": "tool_call",
            "session_id": "unsafe-2",
            "command": "git rev-parse HEAD",
            "exit_code": 0,
            "ts": "2027-01-01T04:00:01Z",
        },
    ]
    _setup_temp_repo(repo, wal_rows, auto_activate=True)

    tick = run_smartscript_crystallizer_tick(
        repo,
        config={"time_budget_ms": 400.0, "shadow_verify": False},
    )

    assert tick["status"] == "ok"
    assert tick["elapsed_ms"] < 500.0
    assert len(tick["graduated_packs"]) >= 1
    assert len(tick["activated_packs"]) >= 1
    assert len(tick["shadow_receipts"]) == len(tick["graduated_packs"])
    assert len(tick["shadow_gate_rejected"]) >= 1

    for pack in tick["graduated_packs"]:
        rcpt_path = pack.get("shadow_receipt_path")
        rcpt_digest = pack.get("shadow_receipt_digest")
        assert isinstance(rcpt_path, str) and Path(rcpt_path).is_file()
        assert isinstance(rcpt_digest, str) and len(rcpt_digest) == 64
        assert verify_shadow_receipt_integrity(Path(rcpt_path)) is True

    rejected_ids = {entry["skill_id"] for entry in tick["shadow_gate_rejected"]}
    activated_ids = set(tick["activated_packs"])
    assert rejected_ids.isdisjoint(activated_ids)


def test_dry_run_and_auto_activate_false_semantics(tmp_path: Path) -> None:
    receipts_dir = tmp_path / "shadow_receipts"
    dry_decision = verify_and_persist_shadow_receipt(
        ["git status --short", "git diff --stat"],
        motif_id="wal-dry-01",
        receipts_dir=receipts_dir,
        dry_run=True,
        auto_activate=False,
    )
    assert dry_decision.passed is True
    assert dry_decision.activated is False
    assert dry_decision.receipt_path is None
    assert dry_decision.receipt_digest is not None
    assert not receipts_dir.exists() or list(receipts_dir.iterdir()) == []
