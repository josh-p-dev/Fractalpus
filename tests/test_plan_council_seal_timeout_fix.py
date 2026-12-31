"""Behavioral tests for plan-council seal timeout and lock-hang fixes (#6203)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.planner_council.contract import _interprocess_file_lock
from fractalpus.planner_council.council import (
    PlannerCouncilEngine,
    _has_git_commit,
    _is_git_repo,
    _read_grounding_bytes,
)


def _valid_a1_payload() -> dict[str, object]:
    return {
        "intent": "Fix unbounded lock and subprocess timeouts in plan-council seal",
        "alternatives_rejected": ["Keep 300s hardcoded timeout (still hangs >6m with LLM rounds)"],
        "invariants": ["All timeouts fail closed with explicit diagnostics"],
        "verification": ["pytest -q tests/test_plan_council_seal_timeout_fix.py"],
        "consumer_wiring_proof": {
            "producer_paths": ["fractalpus/planner_council/council.py"],
            "runtime_callers": ["fractalpus/planner_council/contract.py"],
            "autonomic_trigger": "plan-council seal CLI",
        },
    }


def _valid_a2_payload(verdict: str = "SEALED") -> dict[str, object]:
    out = _valid_a1_payload()
    out["verdict"] = verdict
    out["critique"] = "All timeout and fail-closed invariants verified."
    return out


def test_git_helpers_catch_timeout_expired(tmp_path: Path) -> None:
    timeout_exc = subprocess.TimeoutExpired(cmd=["git"], timeout=0.1)
    with patch("fractalpus.planner_council.council.subprocess.run", side_effect=timeout_exc):
        assert _is_git_repo(tmp_path, timeout_seconds=0.1) is False
        assert _has_git_commit(tmp_path, "0123456789abcdef", timeout_seconds=0.1) is False
        assert _read_grounding_bytes(tmp_path, "a.py", tmp_path / "a.py", "0123456789abcdef", timeout_seconds=0.1) is None


def test_default_astra_runner_timeout_fails_closed(tmp_path: Path) -> None:
    script = tmp_path / "scripts" / "invoke_astra_portable.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("# stub\n", encoding="utf-8")

    engine = PlannerCouncilEngine(
        repo_root=tmp_path,
        allow_live_clients=True,
        astra_timeout_seconds=0.5,
        llm_runner=lambda seat, _sys, _usr: _valid_a1_payload() if seat == "a_1" else _valid_a2_payload(),
    )
    timeout_exc = subprocess.TimeoutExpired(cmd=["python", str(script)], timeout=0.5)
    with patch("fractalpus.planner_council.council.subprocess.run", side_effect=timeout_exc) as mock_run:
        result = engine.run_council(
            work_id="pc-timeout-test",
            repo="josh-p-dev/Fractalpus",
            base_sha="0123456789abcdef0123456789abcdef01234567",
            owned_globs=["hooks/pre_tool.py"],
            intent="Test astra timeout fails closed",
        )

    assert result.ok is False
    assert result.contract is None
    assert any("astra_redteam_timeout" in err for err in result.errors)
    assert mock_run.called
    _, kwargs = mock_run.call_args
    assert kwargs.get("timeout") == 0.5
    if os.name == "nt":
        assert "creationflags" in kwargs


def test_interprocess_file_lock_times_out_fail_closed(tmp_path: Path) -> None:
    lock_path = tmp_path / "scope_test.lock"
    with (
        _interprocess_file_lock(lock_path, timeout_seconds=1.0),
        pytest.raises(TimeoutError, match="interprocess_file_lock_timeout"),
        _interprocess_file_lock(lock_path, timeout_seconds=0.05),
    ):
        pass


def test_interprocess_file_lock_respects_env_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock_path = tmp_path / "scope_env.lock"
    monkeypatch.setenv("FRACTALPUS_PLAN_COUNCIL_LOCK_TIMEOUT_SECONDS", "0.05")
    with (
        _interprocess_file_lock(lock_path),
        pytest.raises(TimeoutError, match="interprocess_file_lock_timeout"),
        _interprocess_file_lock(lock_path),
    ):
        pass


def test_normal_council_seal_succeeds(tmp_path: Path) -> None:
    engine = PlannerCouncilEngine(
        repo_root=tmp_path,
        allow_live_clients=False,
        llm_runner=lambda seat, _sys, _usr: _valid_a1_payload() if seat == "a_1" else _valid_a2_payload(),
        astra_runner=lambda _ctx: {"verdict": "SEALED", "findings": []},
    )
    out_path = tmp_path / "contract.json"
    result = engine.run_council(
        work_id="pc-normal-seal",
        repo="josh-p-dev/Fractalpus",
        base_sha="0123456789abcdef0123456789abcdef01234567",
        owned_globs=["fractalpus/planner_council/council.py"],
        intent="Verify normal seal succeeds",
        output_path=out_path,
    )
    assert result.ok is True
    assert result.contract is not None
    assert out_path.is_file()
