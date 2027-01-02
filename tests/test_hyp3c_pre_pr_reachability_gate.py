"""Tests for HYP-3C (#9614): pre-PR AST reachability gate SmartScript cell."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.smartscripts import fleet_dispatch_cell
from fractalpus.smartscripts.pre_pr_reachability_cell import (
    REACHABILITY_SCRIPT_REL,
    run_pre_pr_reachability_gate,
)
from fractalpus.smartscripts.runtime import SmartScriptExecutionReceipt
from fractalpus.smartscripts.unified_dispatcher import UnifiedDispatchReceipt


def _make_fake_repo(tmp_path: Path, *, with_script: bool = True) -> Path:
    if with_script:
        script = tmp_path / REACHABILITY_SCRIPT_REL
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("# synthetic placeholder\n", encoding="utf-8")
    return tmp_path


class _DummyRuntime:
    def __init__(self, **kwargs: Any) -> None:
        self.called = False

    def run(self, skill_id: str, inputs: dict[str, Any], **kwargs: Any) -> SmartScriptExecutionReceipt:
        self.called = True
        return SmartScriptExecutionReceipt(
            receipt_id="rec-1",
            timestamp_utc="2027-01-01T00:00:00+00:00",
            skill_id=skill_id,
            version=1,
            workflow_name=skill_id,
            execution_mode="compiled",
            hit_or_miss="hit",
            success=True,
            outputs={"ok": True},
        )


class _DummyDispatcher:
    def __init__(self, **kwargs: Any) -> None:
        self.called = False

    def run(self, pack_id: str, inputs: dict[str, Any] | None = None, **kwargs: Any) -> UnifiedDispatchReceipt:
        self.called = True
        return UnifiedDispatchReceipt(
            ok=True,
            skill_id=pack_id,
            requested_id=pack_id,
            pack_format="compiled_skill",
            status="ok",
            output={"ok": True},
        )


def test_pass_case_exit_zero(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path)

    def _runner(cmd: list[str], *, cwd: Path, timeout_seconds: float) -> SimpleNamespace:
        assert "--json" in cmd
        assert "--base" in cmd
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "ok": True,
                    "mode": "diff",
                    "elapsed_ms": 42.5,
                    "reachable_count": 10,
                    "total_modules": 10,
                    "unwired_new_modules": [],
                    "unreachable_modules": ["fractalpus/legacy_unused.py"],
                }
            ),
            stderr="",
        )

    verdict = run_pre_pr_reachability_gate(repo, base_ref="origin/main", runner=_runner)
    assert verdict["ok"] is True
    assert verdict["exit_code"] == 0
    assert verdict["skipped"] is False
    assert verdict["unreachable_modules"] == []
    assert verdict["elapsed_ms"] == 42.5
    assert "PASS" in verdict["raw_summary"]


def test_fail_case_reports_unreachable_and_fails_closed(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path)

    def _runner(cmd: list[str], *, cwd: Path, timeout_seconds: float) -> SimpleNamespace:
        return SimpleNamespace(
            returncode=1,
            stdout=json.dumps(
                {
                    "ok": False,
                    "mode": "diff",
                    "elapsed_ms": 37.2,
                    "unwired_new_modules": ["fractalpus/orphan_cell.py"],
                    "violations": [
                        {
                            "kind": "unwired_module",
                            "path": "fractalpus/orphan_cell.py",
                            "message": "no caller",
                        }
                    ],
                }
            ),
            stderr="",
        )

    verdict = run_pre_pr_reachability_gate(repo, base_ref="origin/main", runner=_runner)
    assert verdict["ok"] is False
    assert verdict["exit_code"] == 1
    assert verdict["skipped"] is False
    assert verdict["unreachable_modules"] == ["fractalpus/orphan_cell.py"]
    assert "FAIL" in verdict["raw_summary"]


def test_skip_when_script_absent(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path, with_script=False)

    verdict = run_pre_pr_reachability_gate(repo)
    assert verdict["ok"] is True
    assert verdict["skipped"] is True
    assert verdict["exit_code"] == 0
    assert verdict["unreachable_modules"] == []
    assert "skipped" in verdict["raw_summary"].lower()


def test_timeout_fails_closed(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path)

    def _runner(cmd: list[str], *, cwd: Path, timeout_seconds: float) -> SimpleNamespace:
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout_seconds)

    verdict = run_pre_pr_reachability_gate(repo, timeout_seconds=1.0, runner=_runner)
    assert verdict["ok"] is False
    assert verdict["exit_code"] == -1
    assert verdict["skipped"] is False
    assert "timed out" in verdict["raw_summary"]


def test_invalid_json_fails_closed(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path)

    def _runner(cmd: list[str], *, cwd: Path, timeout_seconds: float) -> SimpleNamespace:
        return SimpleNamespace(returncode=0, stdout="not-json", stderr="boom")

    verdict = run_pre_pr_reachability_gate(repo, runner=_runner)
    assert verdict["ok"] is False
    assert verdict["skipped"] is False
    assert "invalid JSON" in verdict["raw_summary"]


def test_dispatch_smartscript_fails_closed_on_unreachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = False

    def _fake_gate(repo_root: Any, *, base_ref: str | None = None, **kwargs: Any) -> dict[str, Any]:
        nonlocal called
        called = True
        return {
            "ok": False,
            "elapsed_ms": 12.0,
            "exit_code": 1,
            "unreachable_modules": ["fractalpus/dead_mod.py"],
            "raw_summary": "reachability_gate (diff): FAIL",
            "skipped": False,
        }

    monkeypatch.setattr(fleet_dispatch_cell, "run_pre_pr_reachability_gate", _fake_gate)

    receipt = fleet_dispatch_cell.dispatch_smartscript(
        "pre-pr-verify",
        {"repo_root": str(tmp_path), "base_ref": "origin/main"},
        dispatcher_cls=_DummyDispatcher,
    )
    assert called is True
    assert receipt.ok is False
    assert receipt.error_code == "reachability_gate_failed"
    assert "fractalpus/dead_mod.py" in receipt.error
    assert receipt.output["reachability_gate"]["ok"] is False


def test_dispatch_smartscript_attaches_verdict_on_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fake_gate(repo_root: Any, *, base_ref: str | None = None, **kwargs: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "elapsed_ms": 9.5,
            "exit_code": 0,
            "unreachable_modules": [],
            "raw_summary": "reachability_gate (diff): PASS",
            "skipped": False,
        }

    monkeypatch.setattr(fleet_dispatch_cell, "run_pre_pr_reachability_gate", _fake_gate)

    receipt = fleet_dispatch_cell.dispatch_smartscript(
        "pre-pr-verify",
        {"repo_root": str(tmp_path)},
        dispatcher_cls=_DummyDispatcher,
    )
    assert receipt.ok is True
    assert receipt.output["reachability_gate"]["ok"] is True


def test_run_fleet_script_fails_closed_on_unreachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fake_gate(repo_root: Any, *, base_ref: str | None = None, **kwargs: Any) -> dict[str, Any]:
        return {
            "ok": False,
            "elapsed_ms": 15.0,
            "exit_code": 1,
            "unreachable_modules": ["fractalpus/unwired.py"],
            "raw_summary": "reachability_gate (diff): FAIL",
            "skipped": False,
        }

    monkeypatch.setattr(fleet_dispatch_cell, "run_pre_pr_reachability_gate", _fake_gate)

    receipt = fleet_dispatch_cell.run_fleet_script(
        "pre-pr-verify",
        {"repo_root": str(tmp_path)},
        store_dir=tmp_path / "store",
        materialize_skill_fn=lambda *a, **k: None,
        runtime_cls=_DummyRuntime,
    )
    assert receipt.success is False
    assert receipt.error_details is not None
    assert receipt.error_details["error_code"] == "reachability_gate_failed"
    assert "fractalpus/unwired.py" in receipt.fallback_reason


def test_skip_opt_out_and_dry_run_bypass_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    def _fake_gate(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        raise AssertionError("reachability gate must not be invoked")

    monkeypatch.setattr(fleet_dispatch_cell, "run_pre_pr_reachability_gate", _fake_gate)

    d1 = fleet_dispatch_cell.dispatch_smartscript(
        "pre-pr-verify",
        {"repo_root": str(tmp_path), "skip_reachability_gate": True},
        dispatcher_cls=_DummyDispatcher,
    )
    d2 = fleet_dispatch_cell.dispatch_smartscript(
        "pre-pr-verify",
        {"repo_root": str(tmp_path)},
        dry_run=True,
        dispatcher_cls=_DummyDispatcher,
    )
    r1 = fleet_dispatch_cell.run_fleet_script(
        "pre-pr-verify",
        {"repo_root": str(tmp_path), "skip_reachability_gate": True},
        store_dir=tmp_path / "store",
        materialize_skill_fn=lambda *a, **k: None,
        runtime_cls=_DummyRuntime,
    )
    r2 = fleet_dispatch_cell.run_fleet_script(
        "pre-pr-verify",
        {"repo_root": str(tmp_path)},
        store_dir=tmp_path / "store",
        dry_run=True,
        materialize_skill_fn=lambda *a, **k: None,
        runtime_cls=_DummyRuntime,
    )

    assert d1.ok is True
    assert d2.ok is True
    assert r1.success is True
    assert r2.success is True
    assert calls == 0


def test_live_repo_root_invocation() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    verdict = run_pre_pr_reachability_gate(repo_root, timeout_seconds=30.0)
    assert verdict["ok"] is True
    assert verdict["skipped"] is False
    assert verdict["exit_code"] == 0
    assert isinstance(verdict["elapsed_ms"], float)
    assert verdict["unreachable_modules"] == []
