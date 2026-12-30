"""Behavioral tests for P58-1 Pure-Blood S0 hook policy & orphan reap evaluators."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bus import reap_orphans
from hooks.guards import plan_contract_gate

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _base_plan_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "target_paths": ["src/app.py"],
        "owned_globs": ["src/**"],
        "work_id": "wave-p58-1",
        "expected_work_id": "wave-p58-1",
        "repo": "acme/example",
        "expected_repo": "acme/example",
        "base_sha": "abcdef123456",
        "current_base_sha": "abcdef123456",
        "now_epoch": 1700000000,
        "expiry_epoch": 1700003600,
        "has_contract": True,
        "contract_valid": True,
    }
    payload.update(overrides)
    return payload


def _base_reap_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "live_state": "IDLE",
        "level": "L3",
        "role": "worker",
        "slot": "worker-1",
        "title": "leaf task",
        "category": "worker",
        "delegation_mode": "tiered",
        "is_sniper": False,
        "pinned": False,
        "protected": False,
        "terminal": False,
        "has_done": True,
        "retired": False,
        "active_worktree": False,
        "worktree_dirty_or_recent": False,
        "now_epoch": 1700001000,
        "rotation_epoch": 0,
        "rotation_grace_seconds": 300,
        "silence_age_seconds": 600,
        "idle_grace_seconds": 180,
    }
    payload.update(overrides)
    return payload


def _assert_plan_receipt_shape(receipt: dict[str, Any], expected_engine: str) -> None:
    assert receipt["ok"] is True
    assert receipt["engine"] == expected_engine
    assert isinstance(receipt["latency_ms"], (int, float))
    assert receipt["latency_ms"] >= 0.0
    assert receipt["decision"] in ("allow", "deny")
    assert isinstance(receipt["reason"], str) and receipt["reason"]
    assert isinstance(receipt["protected_hit"], bool)
    assert isinstance(receipt["architectural"], bool)
    assert isinstance(receipt["out_of_scope"], list)


def _assert_reap_receipt_shape(receipt: dict[str, Any], expected_engine: str) -> None:
    assert receipt["ok"] is True
    assert receipt["engine"] == expected_engine
    assert isinstance(receipt["latency_ms"], (int, float))
    assert receipt["latency_ms"] >= 0.0
    assert isinstance(receipt["eligible"], bool)
    assert isinstance(receipt["skip_reason"], str) and receipt["skip_reason"]
    assert isinstance(receipt["active_worktree_preserved"], bool)


def test_plan_contract_gate_pure_stdlib_isolation() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            "-c",
            "import sys; sys.path.insert(0, '.'); import hooks.guards.plan_contract_gate as g; assert hasattr(g, 'evaluate_hook_policy_s0')",
        ],
        cwd=str(_REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"isolation import failed: {proc.stderr}"


_PLAN_CONTRACT_CASES: list[tuple[str, dict[str, Any], str, str, bool, bool, list[str]]] = [
    (
        "protected_plan_contract",
        _base_plan_payload(target_paths=[".ops/plan_contracts/x.json"]),
        "deny",
        "plan_contract_protected_write",
        True,
        False,
        [],
    ),
    (
        "protected_scope_ledger",
        _base_plan_payload(target_paths=[".ops/scope_ledgers/x.json"]),
        "deny",
        "scope_ledger_protected_write",
        True,
        False,
        [],
    ),
    (
        "protected_gravity_well_log",
        _base_plan_payload(target_paths=[".ops/eval/gravity_well_interventions.jsonl"]),
        "deny",
        "gravity_well_log_protected_write",
        True,
        False,
        [],
    ),
    (
        "architectural_hook_allow",
        _base_plan_payload(
            target_paths=["hooks/guards/plan_contract_gate.py"],
            owned_globs=["hooks/**"],
        ),
        "allow",
        "ok",
        False,
        True,
        [],
    ),
    (
        "architectural_ci_workflow_allow",
        _base_plan_payload(
            target_paths=[".github/workflows/ci.yml"],
            owned_globs=[".github/workflows/*.yml"],
        ),
        "allow",
        "ok",
        False,
        True,
        [],
    ),
    (
        "valid_contract_allow",
        _base_plan_payload(target_paths=["src/app.py"], owned_globs=["src/**"]),
        "allow",
        "ok",
        False,
        False,
        [],
    ),
    (
        "scope_violation_deny",
        _base_plan_payload(target_paths=["src/app.py", "other/mod.py"], owned_globs=["src/**"]),
        "deny",
        "tier2_contract_scope_violation",
        False,
        False,
        ["other/mod.py"],
    ),
    (
        "expired_contract_deny",
        _base_plan_payload(now_epoch=1700004000, expiry_epoch=1700003600),
        "deny",
        "tier2_contract_expired",
        False,
        False,
        [],
    ),
    (
        "work_id_mismatch_deny",
        _base_plan_payload(work_id="wave-other", expected_work_id="wave-p58-1"),
        "deny",
        "tier2_contract_work_id_mismatch",
        False,
        False,
        [],
    ),
    (
        "repo_mismatch_deny",
        _base_plan_payload(repo="other/repo", expected_repo="acme/example"),
        "deny",
        "tier2_contract_repo_mismatch",
        False,
        False,
        [],
    ),
    (
        "base_sha_drift_deny",
        _base_plan_payload(base_sha="1111111", current_base_sha="2222222"),
        "deny",
        "tier2_contract_base_sha_drift",
        False,
        False,
        [],
    ),
    (
        "missing_contract_deny",
        _base_plan_payload(has_contract=False),
        "deny",
        "tier2_contract_missing",
        False,
        False,
        [],
    ),
    (
        "invalid_contract_deny",
        _base_plan_payload(contract_valid=False),
        "deny",
        "tier2_contract_invalid",
        False,
        False,
        [],
    ),
]


@pytest.mark.parametrize(
    ("case_id", "payload", "decision", "reason", "protected_hit", "architectural", "out_of_scope"),
    _PLAN_CONTRACT_CASES,
    ids=[case[0] for case in _PLAN_CONTRACT_CASES],
)
def test_evaluate_hook_policy_s0_python_fallback(
    monkeypatch: pytest.MonkeyPatch,
    case_id: str,
    payload: dict[str, Any],
    decision: str,
    reason: str,
    protected_hit: bool,
    architectural: bool,
    out_of_scope: list[str],
) -> None:
    del case_id
    monkeypatch.setenv("FRACTALPUS_HOOK_POLICY_S0_BIN", "disabled")
    receipt = plan_contract_gate.evaluate_hook_policy_s0(payload, ws_root=_REPO_ROOT)
    _assert_plan_receipt_shape(receipt, "python_fallback")
    assert receipt["decision"] == decision
    assert receipt["reason"] == reason
    assert receipt["protected_hit"] is protected_hit
    assert receipt["architectural"] is architectural
    assert receipt["out_of_scope"] == out_of_scope


@pytest.mark.parametrize(
    ("case_id", "payload", "decision", "reason", "protected_hit", "architectural", "out_of_scope"),
    _PLAN_CONTRACT_CASES,
    ids=[case[0] for case in _PLAN_CONTRACT_CASES],
)
def test_evaluate_hook_policy_s0_blood_parity(
    monkeypatch: pytest.MonkeyPatch,
    case_id: str,
    payload: dict[str, Any],
    decision: str,
    reason: str,
    protected_hit: bool,
    architectural: bool,
    out_of_scope: list[str],
) -> None:
    del case_id, decision, reason, protected_hit, architectural, out_of_scope
    monkeypatch.delenv("FRACTALPUS_HOOK_POLICY_S0_BIN", raising=False)
    bin_path = plan_contract_gate._find_hook_policy_s0_binary(_REPO_ROOT)
    if bin_path is None:
        pytest.skip("compiled hook_policy_s0 binary not present")

    blood_receipt = plan_contract_gate.evaluate_hook_policy_s0(payload, ws_root=_REPO_ROOT)
    _assert_plan_receipt_shape(blood_receipt, "blood_s0")

    monkeypatch.setenv("FRACTALPUS_HOOK_POLICY_S0_BIN", "disabled")
    py_receipt = plan_contract_gate.evaluate_hook_policy_s0(payload, ws_root=_REPO_ROOT)
    _assert_plan_receipt_shape(py_receipt, "python_fallback")

    for field in ("decision", "reason", "protected_hit", "architectural", "out_of_scope"):
        assert blood_receipt[field] == py_receipt[field], f"parity mismatch on {field}"


_ORPHAN_REAP_CASES: list[tuple[str, dict[str, Any], bool, str, bool]] = [
    (
        "active_worktree_preserved",
        _base_reap_payload(active_worktree=True),
        False,
        "active_worktree",
        True,
    ),
    (
        "worktree_dirty_or_recent_preserved",
        _base_reap_payload(worktree_dirty_or_recent=True),
        False,
        "active_worktree",
        True,
    ),
    (
        "running_skipped",
        _base_reap_payload(live_state="RUNNING"),
        False,
        "running",
        False,
    ),
    (
        "unknown_state_skipped",
        _base_reap_payload(live_state="MYSTERY"),
        False,
        "unknown",
        False,
    ),
    (
        "protected_flag_skipped",
        _base_reap_payload(protected=True),
        False,
        "protected",
        False,
    ),
    (
        "protected_cos_skipped",
        _base_reap_payload(role="chief_of_staff", slot="@cos"),
        False,
        "protected_cos",
        False,
    ),
    (
        "rotation_grace_skipped",
        _base_reap_payload(now_epoch=1700001050, rotation_epoch=1700001000, rotation_grace_seconds=300),
        False,
        "rotation_grace",
        False,
    ),
    (
        "idle_grace_skipped",
        _base_reap_payload(
            live_state="IDLE",
            level="L2",
            has_done=False,
            retired=False,
            silence_age_seconds=30,
            idle_grace_seconds=180,
        ),
        False,
        "idle_grace",
        False,
    ),
    (
        "eligible_done_worker",
        _base_reap_payload(live_state="IDLE", level="L3", has_done=True),
        True,
        "eligible",
        False,
    ),
]


@pytest.mark.parametrize(
    ("case_id", "payload", "eligible", "skip_reason", "active_worktree_preserved"),
    _ORPHAN_REAP_CASES,
    ids=[case[0] for case in _ORPHAN_REAP_CASES],
)
def test_evaluate_orphan_reap_s0_python_fallback(
    monkeypatch: pytest.MonkeyPatch,
    case_id: str,
    payload: dict[str, Any],
    eligible: bool,
    skip_reason: str,
    active_worktree_preserved: bool,
) -> None:
    del case_id
    monkeypatch.setenv("FRACTALPUS_HOOK_POLICY_S0_BIN", "disabled")
    receipt = reap_orphans.evaluate_orphan_reap_s0(payload, repo_root=str(_REPO_ROOT))
    _assert_reap_receipt_shape(receipt, "python_fallback")
    assert receipt["eligible"] is eligible
    assert receipt["skip_reason"] == skip_reason
    assert receipt["active_worktree_preserved"] is active_worktree_preserved


@pytest.mark.parametrize(
    ("case_id", "payload", "eligible", "skip_reason", "active_worktree_preserved"),
    _ORPHAN_REAP_CASES,
    ids=[case[0] for case in _ORPHAN_REAP_CASES],
)
def test_evaluate_orphan_reap_s0_blood_parity(
    monkeypatch: pytest.MonkeyPatch,
    case_id: str,
    payload: dict[str, Any],
    eligible: bool,
    skip_reason: str,
    active_worktree_preserved: bool,
) -> None:
    del case_id, eligible, skip_reason, active_worktree_preserved
    monkeypatch.delenv("FRACTALPUS_HOOK_POLICY_S0_BIN", raising=False)
    bin_path = reap_orphans._find_hook_policy_s0_binary(str(_REPO_ROOT))
    if bin_path is None:
        pytest.skip("compiled hook_policy_s0 binary not present")

    blood_receipt = reap_orphans.evaluate_orphan_reap_s0(payload, repo_root=str(_REPO_ROOT))
    _assert_reap_receipt_shape(blood_receipt, "blood_s0")

    monkeypatch.setenv("FRACTALPUS_HOOK_POLICY_S0_BIN", "disabled")
    py_receipt = reap_orphans.evaluate_orphan_reap_s0(payload, repo_root=str(_REPO_ROOT))
    _assert_reap_receipt_shape(py_receipt, "python_fallback")

    for field in ("eligible", "skip_reason", "active_worktree_preserved"):
        assert blood_receipt[field] == py_receipt[field], f"parity mismatch on {field}"
